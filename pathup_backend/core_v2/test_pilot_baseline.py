from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection
from django.test import TestCase, override_settings
from django.utils import timezone

from .evidence import digest
from .governance import ProjectionWatermark, PublicationCursor, PublishedRelease
from .pilot_baseline import assert_release_parity, sync_active_generation
from .publication import CURSOR


def _empty_manifest(position=0):
    manifest = {
        "schema": 1,
        "position": position,
        "selected_at": "2026-12-01T00:00:00Z",
        "valid_until": None,
        "versions": [],
        "policies": [],
        "counts": {"colleges": 0, "offerings": 0, "fees": 0},
    }
    return manifest, digest(manifest)


def _fake_meili(doc_count=0):
    client = MagicMock()
    index = MagicMock()
    index.primary_key = "id"
    index.get_stats.return_value = SimpleNamespace(number_of_documents=doc_count)
    client.get_index.return_value = index
    client.index.return_value = index
    return client


@override_settings(
    SETTINGS_MODULE="pathup_backend.settings_v2",
    PATHUP_PRIVATE_PILOT=True,
    PILOT_REHEARSAL=True,
    PILOT_ROLE="projector",
    PATHUP_PHASE3A_WEB_ROLE="projector",
    MEILISEARCH_URL="http://127.0.0.1:17701",
    CELERY_TASK_DEFAULT_QUEUE="pathup_v2_test_default",
)
class SyncActiveGenerationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.actor = get_user_model().objects.create(username="pilot-projector-test")

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.addCleanup(patch.stopall)
        patch(
            "core_v2.proposal.principal",
            side_effect=lambda role, _rehearsal: (
                connection.settings_dict["USER"] if role == "projector" else f"other_{role}"
            ),
        ).start()

    def _create_release(self, *, position=1, activated=True, watermarks=("sql", "projection"), valid_until=None):
        now = timezone.now()
        manifest, manifest_hash = _empty_manifest(position)
        release = PublishedRelease.objects.create(
            release_key=uuid4(),
            commit_position=position,
            selection_at=now - timedelta(minutes=5),
            valid_until=valid_until,
            selection_manifest=manifest,
            selection_manifest_ref=f"mysql:cv2_published_release:{position}",
            selection_manifest_hash=manifest_hash,
            policy_versions=[],
            created_by=self.actor,
            created_at=now - timedelta(minutes=5),
            activated_at=(now - timedelta(minutes=1)) if activated else None,
        )
        for consumer in watermarks:
            ProjectionWatermark.objects.create(
                consumer=consumer,
                release=release,
                last_position=position,
                last_success_at=now - timedelta(minutes=1),
            )
        PublicationCursor.objects.update_or_create(
            environment=CURSOR,
            defaults={"last_position": position, "active_release": release, "updated_at": now},
        )
        return release

    def test_requires_projector_process(self):
        with override_settings(PILOT_ROLE="publisher", PATHUP_PHASE3A_WEB_ROLE="publisher"):
            with self.assertRaises(PermissionDenied):
                sync_active_generation()

    def test_returns_none_when_no_active_release(self):
        PublicationCursor.objects.update_or_create(
            environment=CURSOR,
            defaults={"last_position": 0, "active_release": None, "updated_at": timezone.now()},
        )
        self.assertIsNone(sync_active_generation())

    def test_rehydrates_missing_redis_marker_for_active_release(self):
        release = self._create_release(position=12)
        meili = _fake_meili(0)
        patch("core_v2.pilot_baseline.get_meilisearch_client", return_value=meili).start()
        patch("core_v2.generation_effects.get_meilisearch_client", return_value=meili).start()

        with self.assertRaises(ValidationError) as ctx:
            assert_release_parity(release)
        self.assertIn("Redis does not match the current generation.", str(ctx.exception))

        synced = sync_active_generation()
        self.assertEqual(synced.pk, release.pk)
        self.assertEqual(cache.get(f"public_generation:{release.release_key}"), release.selection_manifest_hash)
        assert_release_parity(release)

    def test_rehydrates_empty_position_zero_baseline(self):
        release = self._create_release(position=0)
        meili = _fake_meili(0)
        patch("core_v2.pilot_baseline.get_meilisearch_client", return_value=meili).start()
        patch("core_v2.generation_effects.get_meilisearch_client", return_value=meili).start()

        synced = sync_active_generation()
        self.assertEqual(synced.pk, release.pk)
        self.assertEqual(cache.get(f"public_generation:{release.release_key}"), release.selection_manifest_hash)
        assert_release_parity(release)

    def test_noop_when_parity_already_holds(self):
        release = self._create_release(position=3)
        cache.set(f"public_generation:{release.release_key}", release.selection_manifest_hash, timeout=None)
        meili = _fake_meili(0)
        patch("core_v2.pilot_baseline.get_meilisearch_client", return_value=meili).start()
        sync_mock = patch("core_v2.pilot_baseline.sync_generation").start()

        self.assertEqual(sync_active_generation().pk, release.pk)
        sync_mock.assert_not_called()

    def test_fails_closed_when_projection_watermark_missing_or_expired(self):
        self._create_release(position=4, watermarks=("sql",))
        with self.assertRaises(ValidationError):
            sync_active_generation()

        self._create_release(position=5, valid_until=timezone.now() - timedelta(minutes=1))
        with self.assertRaises(ValidationError):
            sync_active_generation()
