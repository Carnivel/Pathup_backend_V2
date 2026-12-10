from concurrent.futures import ThreadPoolExecutor
from unittest import SkipTest
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.db import connection, connections
from django.test import TransactionTestCase, override_settings

from cms.models import DeliveryOutboxEvent
from .delivery import deliver
from .governance import PublishedRelease, RecordVersion
from .releases import activate, public_release
from .shadow_publication import prepare_for_event
from .test_phase2c import GovernanceFixture


@override_settings(PATHUP_PHASE3A_SHADOW_PUBLICATION=True, SETTINGS_MODULE="pathup_backend.settings_v2")
class ShadowPublicationTests(GovernanceFixture, TransactionTestCase):
    def setUp(self):
        if connection.settings_dict["NAME"] != "test_pathup_db_v2_phase3a_shadow":
            raise SkipTest("Run on the designated disposable shadow rehearsal schema.")
        self.setUpTestData()
        super().setUp()

    def make_publication(self, code):
        target = self.target("stream", fields={"code": code, "title": f"Synthetic {code}"})
        result = self.publish(self.approve(self.stage(target)))
        self.assertTrue(result["release_pending"])
        self.assertTrue(RecordVersion.objects.filter(object__public_key=target["object_key"]).exists())
        return DeliveryOutboxEvent.objects.get(dedupe_key=f"core-v2:{result['position']}")

    def test_ledger_and_outbox_commit_before_shadow_generation_and_activation(self):
        event = self.make_publication("one")
        self.assertIsNone(event.payload["release_key"])
        self.assertFalse(PublishedRelease.objects.exists())
        self.assertIsNone(public_release())
        prepared = prepare_for_event(event.pk, self.publisher)
        self.assertFalse(prepared.replay)
        self.assertEqual(prepare_for_event(event.pk, self.publisher).release.pk, prepared.release.pk)
        self.assertIsNone(public_release())
        applied = []
        self.assertTrue(deliver(event.pk, apply_generation=lambda release, _: applied.append(release.pk))["succeeded"])
        self.assertTrue(deliver(event.pk, apply_generation=lambda release, _: applied.append(release.pk))["succeeded"])
        self.assertEqual(applied, [prepared.release.pk])
        activate(self.publisher, prepared.release.release_key)
        self.assertEqual(public_release().pk, prepared.release.pk)

    def test_newer_head_can_supersede_unprepared_positions_without_stale_effects(self):
        first = self.make_publication("first")
        second = self.make_publication("second")
        with self.assertRaises(ValidationError):
            prepare_for_event(first.pk, self.publisher)
        result = prepare_for_event(second.pk, self.publisher)
        applied = []
        callback = lambda release, _: applied.append(release.commit_position)
        self.assertTrue(deliver(first.pk, apply_generation=callback)["succeeded"])
        first.refresh_from_db()
        self.assertEqual(first.payload["v2_superseded_by_position"], 2)
        self.assertTrue(deliver(second.pk, apply_generation=callback)["succeeded"])
        self.assertEqual(applied, [2])
        activate(self.publisher, result.release.release_key)
        self.assertEqual(public_release().commit_position, 2)

    def test_unactivated_stale_generation_cannot_be_recovered_as_a_rollback(self):
        first = self.make_publication("first")
        result = prepare_for_event(first.pk, self.publisher)
        self.make_publication("second")
        with self.assertRaises(ValidationError):
            activate(self.publisher, result.release.release_key, recovery_reason="Synthetic attempted stale recovery")
        self.assertIsNone(public_release())

    def test_concurrent_commit_discards_an_outdated_shadow_generation(self):
        from .releases import prepare_locked

        event = self.make_publication("old-cursor")

        def commit_from_another_connection():
            try:
                self.make_publication("new-cursor")
            finally:
                connections.close_all()

        def build_and_advance(cursor, actor, selected_at):
            release = prepare_locked(cursor, actor, selected_at)
            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(commit_from_another_connection).result(timeout=8)
            return release

        with patch("core_v2.releases.prepare_locked", side_effect=build_and_advance):
            with self.assertRaisesMessage(ValidationError, "Catalog state changed"):
                prepare_for_event(event.pk, self.publisher)
        self.assertFalse(PublishedRelease.objects.exists())
