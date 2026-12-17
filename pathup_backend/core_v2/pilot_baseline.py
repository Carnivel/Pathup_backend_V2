"""Rehearse a genuine empty release through the separated pilot processes."""

from time import monotonic

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone
from meilisearch.errors import MeilisearchApiError

from cms.permissions import ROLE_PUBLISHER
from colleges.search_service import get_meilisearch_client

from .evidence import digest
from .generation_effects import generation_index, sync_empty_baseline, sync_generation
from .governance import CatalogPublication, ProjectionWatermark, PublicCollegeProjection, PublicOfferingProjection
from .governance import PublicationCursor, PublishedRelease
from .proposal import authorize, require_process
from .publication import CURSOR
from .releases import _activate, activate, prepare_locked


def _require_pilot(role):
    if not getattr(settings, "PATHUP_PRIVATE_PILOT", False):
        raise ValidationError("The empty baseline is confined to the private pilot.")
    require_process(role)


def _assert_baseline(release):
    manifest = release.selection_manifest
    if (release.commit_position != 0 or manifest.get("position") != 0 or manifest.get("versions") != []
            or release.policy_versions or any(manifest.get("counts", {"missing": 1}).values())
            or digest(manifest) != release.selection_manifest_hash):
        raise ValidationError("Position zero must consist of a sealed empty release.")


def _assert_zero_parity(release):
    _assert_baseline(release)
    assert_release_parity(release, require_delivery=False)


def _assert_sql_parity(release, *, require_delivery=True):
    now = timezone.now()
    if (release.selection_at > now or (release.valid_until and release.valid_until <= now)
            or (release.invalidated_at and release.invalidated_at <= now)
            or release.selection_manifest_hash != digest(release.selection_manifest)):
        raise ValidationError("The private pilot generation is ineligible.")
    if require_delivery and (not release.activated_at or set(ProjectionWatermark.objects.filter(
        release=release, last_position=release.commit_position, consumer__in=("sql", "projection"),
    ).values_list("consumer", flat=True)) != {"sql", "projection"}):
        raise ValidationError("The private pilot SQL and delivery positions do not match.")


def assert_release_parity(release, *, require_delivery=True):
    _assert_sql_parity(release, require_delivery=require_delivery)
    marker = cache.get(f"public_generation:{release.release_key}")
    if marker != release.selection_manifest_hash:
        raise ValidationError("Redis does not match the current generation.")
    client = get_meilisearch_client()
    for kind, model in (("campuses", PublicCollegeProjection), ("offerings", PublicOfferingProjection)):
        index = client.get_index(generation_index(release, kind))
        if model.objects.filter(release=release).count() != index.get_stats().number_of_documents:
            raise ValidationError("The private pilot SQL and search generations do not match.")


def sync_active_generation():
    """Re-hydrate Redis and Meilisearch for the active private-pilot release after a cache restart."""
    _require_pilot("projector")
    cursor = PublicationCursor.objects.select_related("active_release").filter(environment=CURSOR).first()
    if cursor is None or cursor.active_release is None:
        return None
    release = cursor.active_release
    _assert_sql_parity(release, require_delivery=True)
    try:
        assert_release_parity(release)
        return release
    except (ValidationError, MeilisearchApiError):
        pass
    if release.commit_position == 0:
        sync_empty_baseline(release, monotonic() + 60)
    else:
        sync_generation(release, monotonic() + 120)
    assert_release_parity(release)
    return release


def _authorize_initializer(actor, role, operations):
    _require_pilot(role)
    if operations:
        if (not actor.is_active or actor.is_staff or actor.is_superuser or actor.has_usable_password()
                or actor.get_username() != settings.PATHUP_PILOT_OPERATIONS):
            raise PermissionDenied("Empty baseline initialization requires the named offline operations identity.")
    elif settings.PILOT_REHEARSAL:
        authorize(actor, ROLE_PUBLISHER, processes=(role,))
    else:
        raise PermissionDenied("Use the offline operations path for the serving baseline.")


def initialize_cursor(actor, *, operations=False):
    _authorize_initializer(actor, "publisher", operations)
    if CatalogPublication.objects.exists():
        raise ValidationError("Position zero can be initialized only before canonical publication.")
    cursor, _ = PublicationCursor.objects.get_or_create(environment=CURSOR, defaults={
        "last_position": 0, "updated_at": timezone.now(),
    })
    if cursor.last_position != 0 or cursor.active_release_id:
        raise ValidationError("The release cursor already serves a generation.")


@transaction.atomic
def seal(actor, *, operations=False):
    _authorize_initializer(actor, "prepare", operations)
    cursor = PublicationCursor.objects.get(environment=CURSOR)
    if cursor.last_position or cursor.active_release_id or PublishedRelease.objects.exists():
        raise ValidationError("The baseline has already been prepared.")
    release = prepare_locked(cursor, actor, timezone.now())
    _assert_baseline(release)
    return release.release_key


@transaction.atomic
def deliver(release_key):
    _require_pilot("projector")
    release = PublishedRelease.objects.get(release_key=release_key)
    _assert_baseline(release)
    if not ProjectionWatermark.objects.filter(release=release, consumer="sql", last_position=0).exists():
        raise ValidationError("The zero SQL position was not sealed.")
    sync_empty_baseline(release, monotonic() + 60)
    _assert_zero_parity(release)
    ProjectionWatermark.objects.update_or_create(release=release, consumer="projection", defaults={
        "last_position": 0, "last_success_at": timezone.now(),
    })


def _assert_empty_operations(actor, cursor, release):
    _authorize_initializer(actor, "publisher", True)
    if (cursor.last_position or cursor.active_release_id or release.activated_at
            or release.created_by_id != actor.pk or CatalogPublication.objects.exists()):
        raise ValidationError("Offline initialization is allowed only for the first empty generation.")
    _assert_zero_parity(release)


@transaction.atomic
def activate_baseline(actor, release_key, *, recovery_reason=None, operations=False):
    _authorize_initializer(actor, "publisher", operations)
    if operations:
        return _activate(actor, release_key, recovery_reason="Approved empty position-zero bootstrap",
                         empty_operations=True)
    release = PublishedRelease.objects.get(release_key=release_key)
    _assert_zero_parity(release)
    return activate(actor, release_key, recovery_reason=recovery_reason)
