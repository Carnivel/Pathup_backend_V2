"""Disposable Phase 3A rehearsal for durable shadow release preparation."""

from dataclasses import dataclass
from time import perf_counter

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection, transaction
from django.utils import timezone

from cms.permissions import ROLE_PUBLISHER

from .governance import PublicationCursor, PublicationOutboxLink
from .proposal import authorize_publisher_or_owner, require_process

SCHEMAS = {
    "test_pathup_db_v2_phase3a_app", "test_pathup_db_v2_phase3a_bench",
    "test_pathup_db_v2_phase3a_shadow", "test_pathup_db_v2_phase3a_security",
}


def shadow_enabled():
    if not getattr(settings, "PATHUP_PHASE3A_SHADOW_PUBLICATION", False):
        return False
    if connection.settings_dict["NAME"] not in SCHEMAS and not getattr(settings, "PATHUP_PRIVATE_PILOT", False):
        raise PermissionDenied("Shadow publication requires its designated disposable rehearsal schema.")
    require_process("publisher", "prepare", "projector")
    return True


@dataclass(frozen=True)
class PreparedGeneration:
    release: object
    fence_ms: float
    replay: bool


def prepare_for_event(event_id, actor):
    """Seal the latest pending generation without holding its cursor while rebuilding."""
    from .publication import CURSOR
    from .releases import prepare_locked

    if not shadow_enabled():
        raise PermissionDenied("Shadow publication has not been enabled for this rehearsal.")
    authorize_publisher_or_owner(actor, processes=("publisher", "prepare"))
    if connection.in_atomic_block or not connection.get_autocommit():
        raise ValidationError("A shadow build must start on its own database transaction.")

    # Configure the next transaction, leaving Django's session default untouched.
    with connection.cursor() as cursor:
        cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
    with transaction.atomic():
        link = PublicationOutboxLink.objects.select_related("publication", "release").get(
            event_id=event_id, consumer="projection",
        )
        if link.release_id:
            return PreparedGeneration(link.release, 0, True)
        baseline = PublicationCursor.objects.get(environment=CURSOR)
        if link.publication.commit_position != baseline.last_position:
            raise ValidationError("This publication was superseded before projection preparation.")
        release = prepare_locked(baseline, actor, timezone.now())
        fence_start = perf_counter()
        # A locking read sees the latest committed cursor without granting activation writes to the preparer.
        with connection.cursor() as sql_cursor:
            sql_cursor.execute("SELECT last_position, updated_at FROM cv2_publication_cursor WHERE environment=%s FOR SHARE", (CURSOR,))
            position, updated_at = sql_cursor.fetchone()
        if position != baseline.last_position or updated_at.replace(tzinfo=baseline.updated_at.tzinfo) != baseline.updated_at:
            raise ValidationError("Catalog state changed during shadow preparation. Retry against the latest position.")
        current = PublicationOutboxLink.objects.select_for_update().get(pk=link.pk)
        if current.release_id:
            prepared = current.release
            transaction.set_rollback(True)
            return PreparedGeneration(prepared, 0, True)
        # The link is committed with the sealed SQL generation. Dispatch remains separately gated.
        current.release = release
        current.save(update_fields=["release"])
        from cms.models import DeliveryOutboxEvent
        event = DeliveryOutboxEvent.objects.select_for_update().get(pk=event_id)
        event.payload = {**event.payload, "release_key": str(release.release_key)}
        event.save(update_fields=["payload"])
    return PreparedGeneration(release, (perf_counter() - fence_start) * 1000, False)
