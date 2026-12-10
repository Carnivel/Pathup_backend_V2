from datetime import timedelta
import logging
import socket
import time
import uuid

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

logger = logging.getLogger(__name__)

OUTBOX_BACKOFF_SECONDS = [15, 60, 300, 900, 3600]
OUTBOX_LEASE_SECONDS = 60
HANDLER_DEADLINE_SECONDS = 25.0
FINALIZE_RESERVE_SECONDS = 5.0
MIN_REMAINING_FOR_CLAIM_SECONDS = 35.0
BATCH_WALL_BUDGET_SECONDS = 90.0
OUTBOX_WORKER_BATCH_SIZE = 25


class OutboxDeadlineExceeded(TimeoutError):
    """Raised when a DeliveryOutboxEvent handler exhausts its whole-handler deadline."""


def _remaining_seconds(deadline: float, stage: str = '') -> float:
    rem = deadline - time.monotonic()
    if rem <= 0:
        raise OutboxDeadlineExceeded(
            f"Outbox handler deadline exceeded{f' before {stage}' if stage else ''}."
        )
    return rem


def schedule_outbox_delivery(outbox_ids: list[int], *, trigger_source: str = 'auto', initiated_by=None) -> str:
    """
    Dispatch DeliveryOutboxEvent processing in bounded 25-event chunks via Celery when broker is up,
    falling back safely to inline delivery in sync/dev environments.
    """
    if not outbox_ids:
        return 'empty'
    initiated_by_id = getattr(initiated_by, 'id', None)
    try:
        from cms.tasks import process_delivery_outbox_batch
        for idx in range(0, len(outbox_ids), OUTBOX_WORKER_BATCH_SIZE):
            process_delivery_outbox_batch.delay(
                outbox_ids[idx:idx + OUTBOX_WORKER_BATCH_SIZE],
                trigger_source=trigger_source,
                initiated_by_id=initiated_by_id,
            )
        return 'async'
    except Exception:
        for oid in outbox_ids:
            try:
                deliver_outbox_event_detailed(
                    oid,
                    trigger_source=trigger_source,
                    initiated_by=initiated_by,
                )
            except Exception as exc:
                logger.warning("Inline outbox delivery deferred for event #%s: %s", oid, exc)
        return 'inline'


def _claim_outbox_event(outbox_id: int, *, initiated_by=None, allow_dead_letter: bool = False,
                        lease_seconds: int = OUTBOX_LEASE_SECONDS, allow_v2: bool = False):
    from cms.models import DeliveryOutboxEvent

    now = timezone.now()
    claim_token = uuid.uuid4().hex
    lease_until = now + timedelta(seconds=max(1, int(lease_seconds)))

    with transaction.atomic():
        events = DeliveryOutboxEvent.objects.select_for_update(skip_locked=True).filter(pk=outbox_id)
        if not allow_v2:
            events = events.exclude(event_type='core_v2_publication')
        ev = events.first()
        if not ev:
            return None, 'skipped_locked', now

        is_due_retry = ev.status in (DeliveryOutboxEvent.STATUS_PENDING, DeliveryOutboxEvent.STATUS_FAILED) and ev.next_retry_at <= now
        is_expired_processing = ev.status == DeliveryOutboxEvent.STATUS_PROCESSING and (
            ev.lease_expires_at is None or ev.lease_expires_at <= now
        )
        is_manual_dlq = allow_dead_letter and ev.status == DeliveryOutboxEvent.STATUS_DEAD_LETTER

        if not (is_due_retry or is_expired_processing or is_manual_dlq):
            if ev.status == DeliveryOutboxEvent.STATUS_SUCCEEDED:
                return ev, 'already_succeeded', now
            return ev, 'skipped_locked', now

        ev.status = DeliveryOutboxEvent.STATUS_PROCESSING
        ev.claim_token = claim_token
        ev.processing_started_at = now
        ev.lease_expires_at = lease_until
        update_fields = ['status', 'claim_token', 'processing_started_at', 'lease_expires_at']
        if initiated_by is not None:
            ev.last_initiated_by = initiated_by
            update_fields.append('last_initiated_by')
        ev.save(update_fields=update_fields)
        return ev, claim_token, now


def _execute_outbox_payload(ev, *, deadline: float, custom_handler=None):
    from cms.models import DeliveryOutboxEvent
    from colleges.cache_version import bump_core_cache_version
    from colleges.models import College
    from colleges.search_service import (
        get_colleges_index_uid,
        acquire_meili_write_swap_lock,
        format_college_for_search,
        get_meilisearch_client,
    )

    if callable(custom_handler):
        custom_handler(ev, deadline)
        return

    payload = ev.payload or {}
    if ev.event_type == DeliveryOutboxEvent.EVENT_CORE_CACHE_BUMP:
        _remaining_seconds(deadline, 'cache_bump')
        bump_core_cache_version(payload.get('namespace') or 'colleges_public')

    elif ev.event_type == DeliveryOutboxEvent.EVENT_MEILI_UPSERT:
        college_id = payload.get('college_id')
        rem = _remaining_seconds(deadline, 'meili_upsert_db')
        college = (
            College.published.select_related('university')
            .prefetch_related('offered_courses__course__degree', 'offered_courses__course__specialization', 'reviews')
            .filter(pk=college_id)
            .first()
        )
        client = get_meilisearch_client()
        rem = _remaining_seconds(deadline, 'meili_upsert_lock')
        with acquire_meili_write_swap_lock(wait_timeout=min(10.0, rem)) as lock_handle:
            lock_handle.ensure_owned()
            index = client.get_index(get_colleges_index_uid())
            if college:
                task = index.add_documents([format_college_for_search(college)])
            elif college_id:
                task = index.delete_document(str(college_id))
            else:
                task = None
            if task is not None:
                uid = task.get('taskUid') if isinstance(task, dict) else getattr(task, 'task_uid', None)
                if uid is not None:
                    rem = _remaining_seconds(deadline, 'meili_upsert_wait')
                    client.wait_for_task(uid, timeout_in_ms=max(500, int(min(8.0, rem) * 1000)))

    elif ev.event_type == DeliveryOutboxEvent.EVENT_MEILI_DELETE:
        college_id = payload.get('college_id')
        if college_id:
            client = get_meilisearch_client()
            rem = _remaining_seconds(deadline, 'meili_delete_lock')
            with acquire_meili_write_swap_lock(wait_timeout=min(10.0, rem)) as lock_handle:
                lock_handle.ensure_owned()
                index = client.get_index(get_colleges_index_uid())
                task = index.delete_document(str(college_id))
                uid = task.get('taskUid') if isinstance(task, dict) else getattr(task, 'task_uid', None)
                if uid is not None:
                    rem = _remaining_seconds(deadline, 'meili_delete_wait')
                    client.wait_for_task(uid, timeout_in_ms=max(500, int(min(8.0, rem) * 1000)))

    elif ev.event_type == DeliveryOutboxEvent.EVENT_SEO_AGGREGATES:
        _remaining_seconds(deadline, 'seo_aggregates')
        from colleges.tasks import precompute_seo_aggregates
        precompute_seo_aggregates()

    elif ev.event_type == DeliveryOutboxEvent.EVENT_NEXT_REVALIDATE:
        revalidate_url = (getattr(settings, 'CMS_NEXT_REVALIDATE_URL', '') or '').strip()
        secret = (getattr(settings, 'CMS_REVALIDATE_SECRET', '') or '').strip()
        paths = payload.get('paths') or []
        slugs = payload.get('slugs') or []
        if revalidate_url and (paths or slugs):
            import requests
            rem = _remaining_seconds(deadline, 'next_revalidate_http')
            req_body = {}
            if paths:
                req_body['paths'] = paths
            if slugs:
                req_body['slugs'] = slugs
            resp = requests.post(
                revalidate_url,
                json=req_body,
                headers={'X-CMS-Revalidate-Secret': secret},
                timeout=min(5.0, max(0.5, rem)),
            )
            if resp.status_code != 200:
                body_preview = (resp.text or '')[:400]
                raise ValueError(f"Next.js revalidate returned HTTP {resp.status_code}: {body_preview}")
            data = resp.json() if resp.content else {}
            rejected = data.get('rejected_paths') or []
            if rejected:
                raise ValueError(f"Next.js revalidate rejected path(s): {rejected}")

    elif ev.event_type == DeliveryOutboxEvent.EVENT_WEBHOOK_DISPATCH:
        from cms.webhooks import deliver_webhook_for_outbox
        deliver_webhook_for_outbox(ev, deadline=deadline)


def deliver_outbox_event_detailed(
    outbox_id: int,
    *,
    trigger_source: str = 'auto',
    initiated_by=None,
    allow_dead_letter: bool = False,
    handler_deadline: float | None = None,
    lease_seconds: int = OUTBOX_LEASE_SECONDS,
    custom_handler=None,
) -> dict:
    """
    Claim, execute within bounded deadline, and finalize a single DeliveryOutboxEvent
    only while still holding a valid unexpired claim_token.
    """
    from django.contrib.auth import get_user_model
    from cms.models import CMSNotification, DeliveryOutboxAttempt, DeliveryOutboxEvent

    ev, claim_result, claim_started_at = _claim_outbox_event(
        outbox_id,
        initiated_by=initiated_by,
        allow_dead_letter=allow_dead_letter,
        lease_seconds=lease_seconds,
        allow_v2=callable(custom_handler),
    )
    if ev is None or claim_result in ('already_succeeded', 'skipped_locked'):
        outcome = 'already_succeeded' if claim_result == 'already_succeeded' else 'skipped_locked'
        return {'outcome': outcome, 'succeeded': outcome == 'already_succeeded'}

    claim_token = claim_result
    deadline = handler_deadline if handler_deadline is not None else (time.monotonic() + HANDLER_DEADLINE_SECONDS)
    worker_id = socket.gethostname()

    try:
        _execute_outbox_payload(ev, deadline=deadline, custom_handler=custom_handler)
        _remaining_seconds(deadline, 'finalization')
        fin_now = timezone.now()

        with transaction.atomic():
            updated = DeliveryOutboxEvent.objects.filter(
                pk=ev.id,
                claim_token=claim_token,
                status=DeliveryOutboxEvent.STATUS_PROCESSING,
                lease_expires_at__gt=fin_now,
            ).update(
                status=DeliveryOutboxEvent.STATUS_SUCCEEDED,
                processed_at=fin_now,
                last_error='',
                claim_token='',
                lease_expires_at=None,
            )
            if updated != 1:
                logger.warning("Stale outbox worker lost lease/claim before SUCCEEDED on event #%s.", ev.id)
                return {'outcome': 'stale_claim', 'succeeded': False}

            DeliveryOutboxAttempt.objects.create(
                outbox_event_id=ev.id,
                attempt_number=int(ev.attempts or 0) + 1,
                trigger_source=trigger_source,
                initiated_by=initiated_by,
                worker_id=worker_id,
                started_at=claim_started_at,
                finished_at=fin_now,
                status=DeliveryOutboxEvent.STATUS_SUCCEEDED,
                error_message='',
            )
        return {'outcome': 'succeeded', 'succeeded': True}

    except Exception as exc:
        fin_now = timezone.now()
        attempts = int(ev.attempts or 0) + 1
        max_att = max(1, int(ev.max_attempts or 5))
        err_msg = str(exc)[:1000]
        if attempts >= max_att:
            new_status = DeliveryOutboxEvent.STATUS_DEAD_LETTER
            next_retry = fin_now
        else:
            delay_idx = min(attempts - 1, len(OUTBOX_BACKOFF_SECONDS) - 1)
            new_status = DeliveryOutboxEvent.STATUS_FAILED
            next_retry = fin_now + timedelta(seconds=OUTBOX_BACKOFF_SECONDS[delay_idx])

        with transaction.atomic():
            updated = DeliveryOutboxEvent.objects.filter(
                pk=ev.id,
                claim_token=claim_token,
                status=DeliveryOutboxEvent.STATUS_PROCESSING,
                lease_expires_at__gt=fin_now,
            ).update(
                status=new_status,
                attempts=attempts,
                next_retry_at=next_retry,
                last_error=err_msg,
                claim_token='',
                lease_expires_at=None,
            )
            if updated != 1:
                logger.warning("Stale outbox worker lost lease/claim before %s on event #%s.", new_status, ev.id)
                return {'outcome': 'stale_claim', 'succeeded': False}

            DeliveryOutboxAttempt.objects.create(
                outbox_event_id=ev.id,
                attempt_number=attempts,
                trigger_source=trigger_source,
                initiated_by=initiated_by,
                worker_id=worker_id,
                started_at=claim_started_at,
                finished_at=fin_now,
                status=new_status,
                error_message=err_msg,
            )
            if new_status == DeliveryOutboxEvent.STATUS_DEAD_LETTER:
                User = get_user_model()
                admins = User.objects.filter(is_active=True, groups__name__in=['CMS_SuperAdmin', 'CMS_Publisher']).distinct()
                for recipient in admins:
                    CMSNotification.objects.create(
                        recipient=recipient,
                        category='system',
                        severity='critical',
                        title=f"Delivery Outbox DEAD_LETTER: {ev.event_type}",
                        body=f"Event #{ev.id} failed after {attempts} attempts: {err_msg[:240]}",
                        link_path='/studio/integrations',
                        metadata={'outbox_event_id': ev.id, 'event_type': ev.event_type},
                    )
        outcome = 'dead_letter' if new_status == DeliveryOutboxEvent.STATUS_DEAD_LETTER else 'failed'
        return {'outcome': outcome, 'succeeded': False}


def deliver_outbox_event(outbox_id: int) -> bool:
    """Backwards-compatible boolean wrapper for deliver_outbox_event_detailed."""
    res = deliver_outbox_event_detailed(outbox_id)
    return bool(res.get('succeeded'))


def sweep_due_outbox_events(
    limit: int = OUTBOX_WORKER_BATCH_SIZE,
    *,
    trigger_source: str = 'sweep',
    initiated_by=None,
    batch_budget_seconds: float = BATCH_WALL_BUDGET_SECONDS,
    min_remaining_seconds: float = MIN_REMAINING_FOR_CLAIM_SECONDS,
) -> dict:
    """
    Retry due PENDING/FAILED events AND abandoned PROCESSING rows (expired or null lease)
    while respecting the overall batch wall-clock deadline.
    """
    from cms.models import DeliveryOutboxEvent

    now = timezone.now()
    bounded_limit = max(1, min(int(limit or OUTBOX_WORKER_BATCH_SIZE), 100))
    due_filter = Q(
        status__in=[DeliveryOutboxEvent.STATUS_PENDING, DeliveryOutboxEvent.STATUS_FAILED],
        next_retry_at__lte=now,
    ) | Q(
        status=DeliveryOutboxEvent.STATUS_PROCESSING,
        lease_expires_at__lte=now,
    ) | Q(
        status=DeliveryOutboxEvent.STATUS_PROCESSING,
        lease_expires_at__isnull=True,
    )
    due_ids = list(
        DeliveryOutboxEvent.objects.filter(due_filter).exclude(event_type='core_v2_publication')
        .order_by('next_retry_at', 'id')
        .values_list('id', flat=True)[:bounded_limit + 1]
    )
    has_more = len(due_ids) > bounded_limit
    due_ids = due_ids[:bounded_limit]

    batch_deadline = time.monotonic() + float(batch_budget_seconds)
    processed = 0
    succeeded = 0
    failed = 0
    dead_lettered = 0
    skipped_locked = 0
    stale_claim = 0
    stopped_early = False

    for oid in due_ids:
        remaining = batch_deadline - time.monotonic()
        if remaining < min_remaining_seconds:
            stopped_early = True
            has_more = True
            break

        per_event_deadline = min(
            time.monotonic() + HANDLER_DEADLINE_SECONDS,
            batch_deadline - FINALIZE_RESERVE_SECONDS,
        )
        res = deliver_outbox_event_detailed(
            oid,
            trigger_source=trigger_source,
            initiated_by=initiated_by,
            handler_deadline=per_event_deadline,
        )
        outcome = res['outcome']
        if outcome in ('skipped_locked', 'already_succeeded'):
            skipped_locked += 1
            continue
        processed += 1
        if outcome == 'succeeded':
            succeeded += 1
        elif outcome == 'dead_letter':
            dead_lettered += 1
        elif outcome == 'stale_claim':
            stale_claim += 1
        else:
            failed += 1

    deferred = failed + dead_lettered + stale_claim
    return {
        'processed': processed,
        'succeeded': succeeded,
        'failed': failed,
        'dead_lettered': dead_lettered,
        'deferred': deferred,
        'skipped_locked': skipped_locked,
        'stale_claim': stale_claim,
        'stopped_early': stopped_early,
        'has_more': has_more,
    }
