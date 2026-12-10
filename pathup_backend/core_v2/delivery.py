"""Process a gated V2 generation using the existing CMS outbox lease."""

import time

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from cms.models import DeliveryOutboxEvent
from cms.outbox import deliver_outbox_event_detailed

from .governance import ProjectionWatermark, PublicationCursor, PublicationOutboxLink
from .proposal import require_process

EVENT_TYPE = "core_v2_publication"


def _latest_predecessor(link):
    return PublicationOutboxLink.objects.filter(
        consumer=link.consumer, publication__commit_position=link.publication.commit_position - 1,
    ).select_related("event").first()


def _has_processed_predecessor(prior, position):
    if prior is None or prior.event.status != DeliveryOutboxEvent.STATUS_SUCCEEDED:
        return False
    if prior.release_id is None:
        successor = prior.event.payload.get("v2_superseded_by_position")
        return type(successor) is int and successor > position
    return ProjectionWatermark.objects.filter(
        consumer=prior.consumer, release_id=prior.release_id, last_position=position,
    ).exists()


def _apply(event, deadline, apply_generation):
    with transaction.atomic():
        link = PublicationOutboxLink.objects.get(event=event)
        release = link.release
        position = link.publication.commit_position
        if position > 1 and not _has_processed_predecessor(_latest_predecessor(link), position - 1):
            raise RuntimeError("Waiting for the preceding committed publication to be processed.")
        if release is None:
            from .shadow_publication import shadow_enabled
            if shadow_enabled():
                head = PublicationCursor.objects.only("last_position").get(environment="catalog").last_position
                if head > position:
                    current = DeliveryOutboxEvent.objects.select_for_update().get(pk=event.pk)
                    if current.claim_token != event.claim_token:
                        raise RuntimeError("The outbox lease for this publication changed.")
                    current.payload = {**current.payload, "v2_superseded_by_position": head}
                    current.save(update_fields=["payload"])
                    return
            raise RuntimeError("Waiting for the SQL shadow generation to be prepared.")
        if (release.commit_position != position or
                str(release.release_key) != event.payload.get("release_key")):
            raise ValidationError("The event does not resolve to its approved SQL generation.")
        watermark, _ = ProjectionWatermark.objects.select_for_update().get_or_create(
            consumer=link.consumer, release=release, defaults={"last_position": 0},
        )
        if watermark.last_position >= position:
            return
        now = timezone.now()
        if ((release.invalidated_at is None or release.invalidated_at > now)
                and (release.valid_until is None or release.valid_until > now)):
            if time.monotonic() >= deadline:
                raise TimeoutError("V2 outbox deadline expired before generation dispatch.")
            # The adapter receives a fixed generation key and deadline. Repeating its writes
            # must be an absolute replacement or a generation-scoped revalidation.
            apply_generation(release, deadline)
            if time.monotonic() >= deadline:
                raise TimeoutError("V2 outbox deadline expired during generation dispatch.")
        watermark.last_position = position
        watermark.last_success_at = timezone.now()
        watermark.save(update_fields=["last_position", "last_success_at"])


def deliver(event_id, *, apply_generation, initiated_by=None, replay_dead_letter=False):
    require_process("projector")
    if not callable(apply_generation):
        raise ValidationError("A test generation adapter is required.")
    if replay_dead_letter and not getattr(initiated_by, "is_staff", False):
        raise ValidationError("Dead-letter replay requires an operator.")
    if not DeliveryOutboxEvent.objects.filter(pk=event_id, event_type=EVENT_TYPE).exists():
        raise ValidationError("The event is outside the V2 publication outbox.")
    return deliver_outbox_event_detailed(
        event_id, trigger_source="core_v2_operator" if replay_dead_letter else "core_v2_test",
        initiated_by=initiated_by, allow_dead_letter=replay_dead_letter,
        custom_handler=lambda event, deadline: _apply(event, deadline, apply_generation),
    )
