import logging
from datetime import timedelta
from django.conf import settings
from django.utils import timezone

logger = logging.getLogger(__name__)

OUTBOX_BACKOFF_SECONDS = [15, 60, 300, 900, 3600]


def schedule_outbox_delivery(outbox_ids: list[int]) -> None:
    """
    Dispatch DeliveryOutboxEvent processing asynchronously via Celery when broker is up,
    falling back safely to immediate inline delivery in sync/dev environments.
    """
    if not outbox_ids:
        return
    try:
        from cms.tasks import process_delivery_outbox_batch
        process_delivery_outbox_batch.delay(outbox_ids)
    except Exception:
        # Broker/worker offline or sync local dev: process best-effort inline so retries still persist
        for oid in outbox_ids:
            try:
                deliver_outbox_event(oid)
            except Exception as exc:
                logger.warning("Inline outbox delivery deferred for event #%s: %s", oid, exc)


def deliver_outbox_event(outbox_id: int) -> bool:
    """
    Execute a single DeliveryOutboxEvent idempotently with backoff and DEAD_LETTER alerting.
    Returns True if delivered, False if scheduled for retry or dead-lettered.
    """
    from django.contrib.auth import get_user_model
    from django.db import transaction
    from cms.models import CMSNotification, DeliveryOutboxEvent
    from colleges.cache_version import bump_core_cache_version
    from colleges.models import College
    from colleges.search_service import format_college_for_search, get_meilisearch_client

    with transaction.atomic():
        ev = DeliveryOutboxEvent.objects.select_for_update().filter(pk=outbox_id).first()
        if not ev or ev.status in (DeliveryOutboxEvent.STATUS_SUCCEEDED, DeliveryOutboxEvent.STATUS_DEAD_LETTER):
            return bool(ev and ev.status == DeliveryOutboxEvent.STATUS_SUCCEEDED)
        ev.status = DeliveryOutboxEvent.STATUS_PROCESSING
        ev.save(update_fields=['status'])

    now = timezone.now()
    payload = ev.payload or {}
    try:
        if ev.event_type == DeliveryOutboxEvent.EVENT_CORE_CACHE_BUMP:
            bump_core_cache_version(payload.get('namespace') or 'colleges_public')

        elif ev.event_type == DeliveryOutboxEvent.EVENT_MEILI_UPSERT:
            college_id = payload.get('college_id')
            college = (
                College.published.select_related('university')
                .prefetch_related('offered_courses__course__degree', 'offered_courses__course__specialization', 'reviews')
                .filter(pk=college_id)
                .first()
            )
            client = get_meilisearch_client()
            if college:
                index = client.get_index('colleges')
                index.add_documents([format_college_for_search(college)])
            elif college_id:
                index = client.get_index('colleges')
                index.delete_document(str(college_id))

        elif ev.event_type == DeliveryOutboxEvent.EVENT_MEILI_DELETE:
            college_id = payload.get('college_id')
            if college_id:
                client = get_meilisearch_client()
                index = client.get_index('colleges')
                index.delete_document(str(college_id))

        elif ev.event_type == DeliveryOutboxEvent.EVENT_SEO_AGGREGATES:
            from colleges.tasks import precompute_seo_aggregates
            precompute_seo_aggregates()

        elif ev.event_type == DeliveryOutboxEvent.EVENT_NEXT_REVALIDATE:
            revalidate_url = (getattr(settings, 'CMS_NEXT_REVALIDATE_URL', '') or '').strip()
            secret = (getattr(settings, 'CMS_REVALIDATE_SECRET', '') or '').strip()
            paths = payload.get('paths') or []
            if revalidate_url and paths:
                import requests
                resp = requests.post(
                    revalidate_url,
                    json={'paths': paths},
                    headers={'X-CMS-Revalidate-Secret': secret},
                    timeout=5,
                )
                resp.raise_for_status()

        ev.status = DeliveryOutboxEvent.STATUS_SUCCEEDED
        ev.processed_at = timezone.now()
        ev.last_error = ''
        ev.save(update_fields=['status', 'processed_at', 'last_error'])
        return True

    except Exception as exc:
        attempts = int(ev.attempts or 0) + 1
        max_att = max(1, int(ev.max_attempts or 5))
        ev.attempts = attempts
        ev.last_error = str(exc)[:1000]
        if attempts >= max_att:
            ev.status = DeliveryOutboxEvent.STATUS_DEAD_LETTER
            ev.next_retry_at = now
            User = get_user_model()
            admins = User.objects.filter(is_active=True, groups__name__in=['CMS_SuperAdmin', 'CMS_Publisher']).distinct()
            for recipient in admins:
                CMSNotification.objects.create(
                    recipient=recipient,
                    category='system',
                    severity='critical',
                    title=f"Delivery Outbox DEAD_LETTER: {ev.event_type}",
                    body=f"Event #{ev.id} failed after {attempts} attempts: {ev.last_error[:240]}",
                    link_path='/studio/dashboard',
                    metadata={'outbox_event_id': ev.id, 'event_type': ev.event_type},
                )
        else:
            delay_idx = min(attempts - 1, len(OUTBOX_BACKOFF_SECONDS) - 1)
            ev.status = DeliveryOutboxEvent.STATUS_FAILED
            ev.next_retry_at = now + timedelta(seconds=OUTBOX_BACKOFF_SECONDS[delay_idx])
        ev.save(update_fields=['status', 'attempts', 'next_retry_at', 'last_error'])
        return False


def sweep_due_outbox_events(limit: int = 100) -> dict:
    """Retry any PENDING or FAILED DeliveryOutboxEvents whose retry window has arrived."""
    from cms.models import DeliveryOutboxEvent

    now = timezone.now()
    due_ids = list(
        DeliveryOutboxEvent.objects.filter(
            status__in=[DeliveryOutboxEvent.STATUS_PENDING, DeliveryOutboxEvent.STATUS_FAILED],
            next_retry_at__lte=now,
        )
        .order_by('next_retry_at', 'id')
        .values_list('id', flat=True)[:limit]
    )
    succeeded = 0
    deferred = 0
    for oid in due_ids:
        if deliver_outbox_event(oid):
            succeeded += 1
        else:
            deferred += 1
    return {'processed': len(due_ids), 'succeeded': succeeded, 'deferred': deferred}
