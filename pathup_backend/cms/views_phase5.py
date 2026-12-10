import re
import uuid

from django.conf import settings
from django.db import transaction
from django.db.models import Count
from django.utils import timezone
import requests
from rest_framework import status
from rest_framework.response import Response

from colleges.models import College
from colleges.search_service import (
    get_colleges_index_uid,
    acquire_rebuild_lock_token,
    get_meilisearch_client,
    reconcile_stale_search_reindex_jobs,
    release_rebuild_lock_token,
)
from colleges.tasks import run_meilisearch_reindex_job
from .models import (
    DeliveryOutboxEvent,
    SearchReindexJob,
    WebhookDelivery,
    WebhookEndpoint,
)
from .outbox import deliver_outbox_event_detailed, schedule_outbox_delivery, sweep_due_outbox_events
from .permissions import CanManageSEO, CanPublishCMS, IsCMSStaff
from .services import record_audit_log
from .views import StudioBaseAPIView
from .webhooks import (
    WebhookSecurityError,
    encrypt_webhook_secret,
    generate_webhook_secret,
    validate_webhook_destination,
)

EXACT_PUBLIC_REVALIDATE_PATHS = {
    '/',
    '/colleges',
    '/courses',
    '/guides',
    '/compare',
    '/fee-atlas',
    '/predictor',
    '/sitemap.xml',
}
DYNAMIC_PUBLIC_REVALIDATE_PREFIXES = ('/colleges/', '/courses/', '/guides/', '/explore/')
REVALIDATE_SLUG_RE = re.compile(r'^[a-z0-9]+(?:[-_][a-z0-9]+)*$', re.IGNORECASE)
MAX_REVALIDATE_ITEMS = 50


def _validate_revalidate_path(raw_path) -> str | None:
    if not isinstance(raw_path, str):
        return None
    trimmed = raw_path.strip()
    if not trimmed.startswith('/'):
        return None
    if '..' in trimmed or any(ch in trimmed for ch in ('?', '#', '%')) or any(ch.isspace() for ch in trimmed):
        return None

    normalized = re.sub(r'/+', '/', trimmed)
    if len(normalized) > 1 and normalized.endswith('/'):
        normalized = normalized[:-1]

    if normalized in EXACT_PUBLIC_REVALIDATE_PATHS:
        return normalized

    for prefix in DYNAMIC_PUBLIC_REVALIDATE_PREFIXES:
        if normalized.startswith(prefix):
            remainder = normalized[len(prefix):]
            if not remainder or '/' in remainder:
                return None
            if prefix == '/guides/' and remainder.lower() == 'preview':
                return None
            if not REVALIDATE_SLUG_RE.match(remainder):
                return None
            return normalized
    return None


def _serialize_search_job(job: SearchReindexJob) -> dict:
    return {
        'id': job.id,
        'status': job.status,
        'trigger_source': job.trigger_source,
        'index_name': job.index_name,
        'temp_index_name': job.temp_index_name,
        'swap_task_uid': job.swap_task_uid,
        'initiated_by_username': job.initiated_by.username if job.initiated_by else None,
        'total_documents': job.total_documents,
        'indexed_documents': job.indexed_documents,
        'error_message': job.error_message,
        'heartbeat_at': job.heartbeat_at.isoformat() if job.heartbeat_at else None,
        'started_at': job.started_at.isoformat() if job.started_at else None,
        'finished_at': job.finished_at.isoformat() if job.finished_at else None,
        'created_at': job.created_at.isoformat() if job.created_at else None,
    }


class StudioIntegrationOutboxListView(StudioBaseAPIView):
    permission_classes = [IsCMSStaff, CanPublishCMS]

    def get(self, request):
        counts_raw = DeliveryOutboxEvent.objects.values('status').annotate(total=Count('id'))
        counts = {
            DeliveryOutboxEvent.STATUS_PENDING: 0,
            DeliveryOutboxEvent.STATUS_PROCESSING: 0,
            DeliveryOutboxEvent.STATUS_SUCCEEDED: 0,
            DeliveryOutboxEvent.STATUS_FAILED: 0,
            DeliveryOutboxEvent.STATUS_DEAD_LETTER: 0,
        }
        for row in counts_raw:
            counts[row['status']] = row['total']

        qs = DeliveryOutboxEvent.objects.select_related('last_initiated_by').prefetch_related('attempt_logs__initiated_by').all()
        status_filter = (request.query_params.get('status') or '').strip().upper()
        if status_filter in counts:
            qs = qs.filter(status=status_filter)
        event_type_filter = (request.query_params.get('event_type') or '').strip()
        if event_type_filter:
            qs = qs.filter(event_type=event_type_filter)

        try:
            limit = max(1, min(int(request.query_params.get('limit') or 50), 200))
        except (TypeError, ValueError):
            limit = 50

        events = []
        for ev in qs[:limit]:
            attempts = [
                {
                    'attempt_number': att.attempt_number,
                    'trigger_source': att.trigger_source,
                    'initiated_by_username': att.initiated_by.username if att.initiated_by else None,
                    'worker_id': att.worker_id,
                    'started_at': att.started_at.isoformat(),
                    'finished_at': att.finished_at.isoformat(),
                    'status': att.status,
                    'error_message': att.error_message,
                }
                for att in list(ev.attempt_logs.all())[:10]
            ]
            events.append({
                'id': ev.id,
                'event_type': ev.event_type,
                'dedupe_key': ev.dedupe_key,
                'payload': ev.payload,
                'status': ev.status,
                'attempts': ev.attempts,
                'max_attempts': ev.max_attempts,
                'last_error': ev.last_error,
                'next_retry_at': ev.next_retry_at.isoformat() if ev.next_retry_at else None,
                'processing_started_at': ev.processing_started_at.isoformat() if ev.processing_started_at else None,
                'lease_expires_at': ev.lease_expires_at.isoformat() if ev.lease_expires_at else None,
                'last_initiated_by_username': ev.last_initiated_by.username if ev.last_initiated_by else None,
                'created_at': ev.created_at.isoformat() if ev.created_at else None,
                'processed_at': ev.processed_at.isoformat() if ev.processed_at else None,
                'attempt_logs': attempts,
            })

        return Response({'counts': counts, 'events': events})


class StudioIntegrationOutboxRetryEventView(StudioBaseAPIView):
    permission_classes = [IsCMSStaff, CanPublishCMS]

    def post(self, request, event_id: int):
        now = timezone.now()
        with transaction.atomic():
            ev = DeliveryOutboxEvent.objects.select_for_update().filter(pk=event_id).first()
            if not ev:
                return Response({'code': 'not_found', 'message': 'Outbox event not found.'}, status=status.HTTP_404_NOT_FOUND)

            is_active_lease = (
                ev.status == DeliveryOutboxEvent.STATUS_PROCESSING
                and ev.lease_expires_at is not None
                and ev.lease_expires_at > now
            )
            if ev.status == DeliveryOutboxEvent.STATUS_SUCCEEDED or is_active_lease:
                return Response(
                    {
                        'code': 'invalid_state',
                        'message': f"Cannot retry event in status '{ev.status}' while succeeded or actively leased.",
                    },
                    status=status.HTTP_409_CONFLICT,
                )

            prev_status = ev.status
            if ev.status == DeliveryOutboxEvent.STATUS_DEAD_LETTER:
                ev.attempts = 0
            ev.status = DeliveryOutboxEvent.STATUS_PENDING
            ev.next_retry_at = now
            ev.claim_token = ''
            ev.lease_expires_at = None
            ev.last_initiated_by = request.user
            ev.save(update_fields=['status', 'attempts', 'next_retry_at', 'claim_token', 'lease_expires_at', 'last_initiated_by'])

            record_audit_log(
                action='outbox_manual_retry',
                actor=request.user,
                reason=f"Manual retry initiated for DeliveryOutboxEvent #{ev.id}",
                metadata={'outbox_event_id': ev.id, 'previous_status': prev_status, 'event_type': ev.event_type},
            )

        mode = schedule_outbox_delivery([ev.id], trigger_source='manual_retry', initiated_by=request.user)
        ev.refresh_from_db()
        return Response(
            {
                'queued': mode == 'async',
                'mode': mode,
                'event_id': ev.id,
                'status': ev.status,
                'last_error': ev.last_error,
            },
            status=status.HTTP_202_ACCEPTED,
        )


class StudioIntegrationOutboxSweepView(StudioBaseAPIView):
    permission_classes = [IsCMSStaff, CanPublishCMS]

    def post(self, request):
        try:
            limit = max(1, min(int((request.data or {}).get('limit') or 25), 100))
        except (TypeError, ValueError):
            limit = 25

        record_audit_log(
            action='outbox_manual_sweep',
            actor=request.user,
            reason=f"Manual outbox retry sweep initiated (limit={limit})",
            metadata={'limit': limit},
        )
        summary = sweep_due_outbox_events(limit=limit, trigger_source='manual_sweep', initiated_by=request.user)
        return Response({'message': 'Outbox retry sweep finished.', **summary})


class StudioIntegrationOutboxReplayDLQView(StudioBaseAPIView):
    permission_classes = [IsCMSStaff, CanPublishCMS]

    def post(self, request):
        data = request.data or {}
        raw_ids = data.get('event_ids')
        try:
            limit = max(1, min(int(data.get('limit') or 25), 100))
        except (TypeError, ValueError):
            limit = 25

        now = timezone.now()
        with transaction.atomic():
            qs = DeliveryOutboxEvent.objects.select_for_update().filter(status=DeliveryOutboxEvent.STATUS_DEAD_LETTER)
            if isinstance(raw_ids, list) and raw_ids:
                valid_ids = [int(i) for i in raw_ids if str(i).isdigit()][:limit]
                qs = qs.filter(pk__in=valid_ids)
                skipped_count = max(0, len(raw_ids) - qs.count())
            else:
                skipped_count = 0

            targets = list(qs.order_by('id')[:limit])
            target_ids = [ev.id for ev in targets]
            if target_ids:
                DeliveryOutboxEvent.objects.filter(pk__in=target_ids).update(
                    status=DeliveryOutboxEvent.STATUS_PENDING,
                    attempts=0,
                    next_retry_at=now,
                    claim_token='',
                    lease_expires_at=None,
                    last_initiated_by=request.user,
                )
                record_audit_log(
                    action='outbox_dlq_replay',
                    actor=request.user,
                    reason=f"Replayed {len(target_ids)} DEAD_LETTER outbox event(s)",
                    metadata={'event_ids': target_ids, 'count': len(target_ids)},
                )
            remaining_dlq = DeliveryOutboxEvent.objects.filter(status=DeliveryOutboxEvent.STATUS_DEAD_LETTER).count()

        if not target_ids:
            return Response(
                {
                    'queued_count': 0,
                    'skipped_count': skipped_count,
                    'remaining_dead_letters': remaining_dlq,
                    'mode': 'empty',
                },
                status=status.HTTP_200_OK,
            )

        mode = schedule_outbox_delivery(target_ids, trigger_source='manual_dlq_replay', initiated_by=request.user)
        res_payload = {
            'queued_count': len(target_ids),
            'skipped_count': skipped_count,
            'remaining_dead_letters': remaining_dlq,
            'mode': mode,
        }
        if mode == 'inline':
            updated_rows = list(DeliveryOutboxEvent.objects.filter(pk__in=target_ids).values_list('status', flat=True))
            res_payload['results'] = {
                'succeeded': sum(1 for st in updated_rows if st == DeliveryOutboxEvent.STATUS_SUCCEEDED),
                'failed': sum(1 for st in updated_rows if st != DeliveryOutboxEvent.STATUS_SUCCEEDED),
            }
            res_payload['remaining_dead_letters'] = DeliveryOutboxEvent.objects.filter(
                status=DeliveryOutboxEvent.STATUS_DEAD_LETTER
            ).count()
        return Response(res_payload, status=status.HTTP_202_ACCEPTED)


class StudioIntegrationMeilisearchStatusView(StudioBaseAPIView):
    permission_classes = [IsCMSStaff, CanPublishCMS]

    def get(self, request):
        reconcile_stale_search_reindex_jobs()
        published_db_count = College.published.count()
        meili_status = {
            'connected': False,
            'index_exists': False,
            'number_of_documents': 0,
            'is_indexing': False,
            'error': '',
        }
        try:
            client = get_meilisearch_client()
            if client.is_healthy():
                meili_status['connected'] = True
                try:
                    stats = client.get_index(get_colleges_index_uid()).get_stats()
                    meili_status['index_exists'] = True
                    meili_status['number_of_documents'] = (
                        stats.get('numberOfDocuments', 0) if isinstance(stats, dict) else getattr(stats, 'number_of_documents', 0)
                    )
                    meili_status['is_indexing'] = (
                        stats.get('isIndexing', False) if isinstance(stats, dict) else getattr(stats, 'is_indexing', False)
                    )
                except Exception as idx_exc:
                    meili_status['error'] = str(idx_exc)[:300]
        except Exception as exc:
            meili_status['error'] = str(exc)[:300]

        jobs = [_serialize_search_job(j) for j in SearchReindexJob.objects.select_related('initiated_by').all()[:10]]
        return Response({
            'meilisearch': meili_status,
            'published_db_count': published_db_count,
            'jobs': jobs,
        })


class StudioIntegrationMeilisearchReindexView(StudioBaseAPIView):
    permission_classes = [IsCMSStaff, CanPublishCMS]

    def post(self, request):
        reconcile_stale_search_reindex_jobs()
        if SearchReindexJob.objects.filter(
            status__in=[
                SearchReindexJob.STATUS_QUEUED,
                SearchReindexJob.STATUS_RUNNING,
                SearchReindexJob.STATUS_SWAPPING,
            ]
        ).exists():
            return Response(
                {'code': 'rebuild_in_progress', 'message': 'A Meilisearch rebuild job is already queued, running, or swapping.'},
                status=status.HTTP_409_CONFLICT,
            )

        lock_token = acquire_rebuild_lock_token()
        if not lock_token:
            return Response(
                {'code': 'rebuild_locked', 'message': 'Meilisearch rebuild lock is currently held by another process.'},
                status=status.HTTP_409_CONFLICT,
            )

        job = SearchReindexJob.objects.create(
            status=SearchReindexJob.STATUS_QUEUED,
            trigger_source=SearchReindexJob.TRIGGER_STUDIO,
            index_name=get_colleges_index_uid(),
            initiated_by=request.user,
        )
        record_audit_log(
            action='meilisearch_reindex_queued',
            actor=request.user,
            reason=f"Queued Meilisearch atomic rebuild job #{job.id}",
            metadata={'job_id': job.id, 'index_name': job.index_name},
        )

        try:
            run_meilisearch_reindex_job.delay(job.id, lock_token=lock_token)
        except Exception as exc:
            job.status = SearchReindexJob.STATUS_FAILED
            job.finished_at = timezone.now()
            job.error_message = f"Broker dispatch failed: {exc}"[:1000]
            job.save(update_fields=['status', 'finished_at', 'error_message'])
            release_rebuild_lock_token(lock_token)
            return Response(
                {
                    'code': 'broker_unavailable',
                    'message': 'Could not dispatch Meilisearch rebuild job to Celery worker.',
                    'job': _serialize_search_job(job),
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        return Response({'job': _serialize_search_job(job)}, status=status.HTTP_202_ACCEPTED)


class StudioIntegrationRevalidateView(StudioBaseAPIView):
    permission_classes = [IsCMSStaff, CanManageSEO]

    def post(self, request):
        data = request.data or {}
        raw_paths = data.get('paths') if isinstance(data.get('paths'), list) else []
        raw_slugs = data.get('slugs') if isinstance(data.get('slugs'), list) else []

        if len(raw_paths) + len(raw_slugs) == 0:
            return Response(
                {'code': 'validation_error', 'message': 'Provide at least one public path or guide slug.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if len(raw_paths) + len(raw_slugs) > MAX_REVALIDATE_ITEMS:
            return Response(
                {'code': 'validation_error', 'message': f'Maximum {MAX_REVALIDATE_ITEMS} items allowed per request.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        candidates = []
        if raw_slugs:
            candidates.extend(['/guides', '/sitemap.xml'])
            for slug in raw_slugs:
                candidates.append(f"/guides/{str(slug).strip()}" if isinstance(slug, str) and slug.strip() else str(slug or ''))
        candidates.extend(raw_paths)

        valid_paths = []
        rejected_paths = []
        seen = set()
        for raw in candidates:
            clean = _validate_revalidate_path(raw)
            if clean:
                if clean not in seen:
                    seen.add(clean)
                    valid_paths.append(clean)
            else:
                rejected_paths.append(str(raw))

        if not valid_paths:
            return Response(
                {
                    'revalidated': False,
                    'partial': False,
                    'revalidated_paths': [],
                    'rejected_paths': rejected_paths,
                    'message': 'No valid public paths provided.',
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        revalidate_url = (getattr(settings, 'CMS_NEXT_REVALIDATE_URL', '') or '').strip()
        secret = (getattr(settings, 'CMS_REVALIDATE_SECRET', '') or '').strip()
        if not revalidate_url or not secret:
            return Response(
                {'code': 'not_configured', 'message': 'CMS_NEXT_REVALIDATE_URL or CMS_REVALIDATE_SECRET is not configured.'},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        try:
            resp = requests.post(
                revalidate_url,
                json={'paths': valid_paths + rejected_paths},
                headers={'X-CMS-Revalidate-Secret': secret, 'Content-Type': 'application/json'},
                timeout=5,
            )
        except Exception as exc:
            return Response(
                {'code': 'revalidate_unreachable', 'message': f"Next.js revalidate request failed: {exc}"},
                status=status.HTTP_502_BAD_GATEWAY,
            )

        record_audit_log(
            action='manual_next_revalidate',
            actor=request.user,
            reason=f"Manual Next.js cache revalidation for {len(valid_paths)} path(s)",
            metadata={'valid_paths': valid_paths, 'rejected_paths': rejected_paths, 'http_status': resp.status_code},
        )

        body = resp.json() if resp.content else {}
        if resp.status_code == 207 or rejected_paths:
            return Response(
                {
                    'revalidated': False,
                    'partial': True,
                    'revalidated_paths': body.get('revalidated_paths', valid_paths),
                    'rejected_paths': body.get('rejected_paths', rejected_paths),
                },
                status=status.HTTP_207_MULTI_STATUS,
            )
        if resp.status_code != 200:
            return Response(
                {'code': 'revalidate_error', 'message': f"Next.js returned HTTP {resp.status_code}", 'details': body},
                status=status.HTTP_502_BAD_GATEWAY,
            )
        return Response(body, status=status.HTTP_200_OK)


# ─── Milestone 2: Transactional Webhooks ─────────────────────────────────────


def _serialize_webhook_endpoint(ep: WebhookEndpoint, *, include_raw_secret: str | None = None) -> dict:
    payload = {
        'id': ep.id,
        'name': ep.name,
        'url': ep.url,
        'events': ep.events or [],
        'secret_preview': f"whsec_••••{ep.secret_last4 or '****'}",
        'is_active': ep.is_active,
        'created_by_username': ep.created_by.username if ep.created_by else None,
        'created_at': ep.created_at.isoformat() if ep.created_at else None,
        'updated_at': ep.updated_at.isoformat() if ep.updated_at else None,
    }
    if include_raw_secret is not None:
        payload['signing_secret'] = include_raw_secret
    return payload


def _serialize_webhook_delivery(wd: WebhookDelivery) -> dict:
    return {
        'delivery_id': str(wd.delivery_id),
        'endpoint_id': wd.endpoint_id,
        'event_name': wd.event_name,
        'status': wd.status,
        'attempts': wd.attempts,
        'last_status_code': wd.last_status_code,
        'last_error': wd.last_error,
        'created_at': wd.created_at.isoformat() if wd.created_at else None,
        'delivered_at': wd.delivered_at.isoformat() if wd.delivered_at else None,
        'attempt_logs': [
            {
                'attempt_number': att.attempt_number,
                'status_code': att.status_code,
                'success': att.success,
                'resolved_ip': att.resolved_ip,
                'duration_ms': att.duration_ms,
                'response_snippet': att.response_snippet,
                'error_message': att.error_message,
                'attempted_at': att.attempted_at.isoformat(),
            }
            for att in list(wd.attempt_logs.all())[:10]
        ],
    }


def _normalize_webhook_events(raw_events) -> list[str]:
    if not isinstance(raw_events, list):
        return []
    allowed = set(WebhookEndpoint.SUPPORTED_EVENTS)
    return [ev for ev in dict.fromkeys(str(x).strip() for x in raw_events) if ev in allowed]


class StudioIntegrationWebhookListCreateView(StudioBaseAPIView):
    permission_classes = [IsCMSStaff, CanPublishCMS]

    def get(self, request):
        endpoints = list(WebhookEndpoint.objects.select_related('created_by').all())
        recent_deliveries = list(
            WebhookDelivery.objects.prefetch_related('attempt_logs').order_by('-created_at', '-id')[:25]
        )
        return Response({
            'supported_events': list(WebhookEndpoint.SUPPORTED_EVENTS),
            'endpoints': [_serialize_webhook_endpoint(ep) for ep in endpoints],
            'recent_deliveries': [_serialize_webhook_delivery(wd) for wd in recent_deliveries],
        })

    def post(self, request):
        data = request.data or {}
        name = str(data.get('name') or '').strip()[:120]
        url = str(data.get('url') or '').strip()[:500]
        events = _normalize_webhook_events(data.get('events'))
        if not name or not url or not events:
            return Response(
                {'code': 'validation_error', 'message': 'name, valid url, and at least one supported event are required.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            validate_webhook_destination(url)
        except WebhookSecurityError as exc:
            return Response({'code': 'invalid_destination', 'message': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        raw_secret = generate_webhook_secret()
        encrypted = encrypt_webhook_secret(raw_secret)
        ep = WebhookEndpoint.objects.create(
            name=name,
            url=url,
            events=events,
            encrypted_secret=encrypted,
            secret_last4=raw_secret[-4:],
            is_active=bool(data.get('is_active', True)),
            created_by=request.user,
        )
        record_audit_log(
            action='webhook_endpoint_created',
            actor=request.user,
            reason=f"Created WebhookEndpoint #{ep.id} ({ep.name})",
            metadata={'endpoint_id': ep.id, 'events': events},
        )
        return Response(_serialize_webhook_endpoint(ep, include_raw_secret=raw_secret), status=status.HTTP_201_CREATED)


class StudioIntegrationWebhookDetailView(StudioBaseAPIView):
    permission_classes = [IsCMSStaff, CanPublishCMS]

    def patch(self, request, webhook_id: int):
        ep = WebhookEndpoint.objects.filter(pk=webhook_id).first()
        if not ep:
            return Response({'code': 'not_found', 'message': 'Webhook endpoint not found.'}, status=status.HTTP_404_NOT_FOUND)

        data = request.data or {}
        changed_fields = []
        if 'name' in data and str(data['name']).strip():
            ep.name = str(data['name']).strip()[:120]
            changed_fields.append('name')
        if 'url' in data and str(data['url']).strip():
            new_url = str(data['url']).strip()[:500]
            try:
                validate_webhook_destination(new_url)
            except WebhookSecurityError as exc:
                return Response({'code': 'invalid_destination', 'message': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
            ep.url = new_url
            changed_fields.append('url')
        if 'events' in data:
            events = _normalize_webhook_events(data['events'])
            if not events:
                return Response(
                    {'code': 'validation_error', 'message': 'At least one supported webhook event is required.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            ep.events = events
            changed_fields.append('events')
        if 'is_active' in data:
            ep.is_active = bool(data['is_active'])
            changed_fields.append('is_active')

        if changed_fields:
            ep.save(update_fields=[*changed_fields, 'updated_at'])
            record_audit_log(
                action='webhook_endpoint_updated',
                actor=request.user,
                reason=f"Updated WebhookEndpoint #{ep.id}",
                metadata={'endpoint_id': ep.id, 'changed_fields': changed_fields},
            )
        return Response(_serialize_webhook_endpoint(ep))

    def delete(self, request, webhook_id: int):
        ep = WebhookEndpoint.objects.filter(pk=webhook_id).first()
        if not ep:
            return Response({'code': 'not_found', 'message': 'Webhook endpoint not found.'}, status=status.HTTP_404_NOT_FOUND)
        ep_id = ep.id
        ep_name = ep.name
        ep.delete()
        record_audit_log(
            action='webhook_endpoint_deleted',
            actor=request.user,
            reason=f"Deleted WebhookEndpoint #{ep_id} ({ep_name})",
            metadata={'endpoint_id': ep_id},
        )
        return Response(status=status.HTTP_204_NO_CONTENT)


class StudioIntegrationWebhookRotateSecretView(StudioBaseAPIView):
    permission_classes = [IsCMSStaff, CanPublishCMS]

    def post(self, request, webhook_id: int):
        ep = WebhookEndpoint.objects.filter(pk=webhook_id).first()
        if not ep:
            return Response({'code': 'not_found', 'message': 'Webhook endpoint not found.'}, status=status.HTTP_404_NOT_FOUND)

        raw_secret = generate_webhook_secret()
        ep.encrypted_secret = encrypt_webhook_secret(raw_secret)
        ep.secret_last4 = raw_secret[-4:]
        ep.save(update_fields=['encrypted_secret', 'secret_last4', 'updated_at'])
        record_audit_log(
            action='webhook_secret_rotated',
            actor=request.user,
            reason=f"Rotated signing secret for WebhookEndpoint #{ep.id}",
            metadata={'endpoint_id': ep.id, 'secret_last4': ep.secret_last4},
        )
        return Response(_serialize_webhook_endpoint(ep, include_raw_secret=raw_secret))


class StudioIntegrationWebhookTestView(StudioBaseAPIView):
    permission_classes = [IsCMSStaff, CanPublishCMS]

    def post(self, request, webhook_id: int):
        ep = WebhookEndpoint.objects.filter(pk=webhook_id).first()
        if not ep:
            return Response({'code': 'not_found', 'message': 'Webhook endpoint not found.'}, status=status.HTTP_404_NOT_FOUND)

        now = timezone.now()
        source_key = f"webhook.test:{ep.id}:{uuid.uuid4().hex[:12]}"
        with transaction.atomic():
            outbox_ev = DeliveryOutboxEvent.objects.create(
                event_type=DeliveryOutboxEvent.EVENT_WEBHOOK_DISPATCH,
                dedupe_key=f"wh:{ep.id}:{source_key}"[:160],
                payload={'event_name': WebhookEndpoint.EVENT_TEST, 'endpoint_id': ep.id},
                status=DeliveryOutboxEvent.STATUS_PENDING,
                next_retry_at=now,
                last_initiated_by=request.user,
            )
            wd = WebhookDelivery.objects.create(
                endpoint=ep,
                source_event_key=source_key,
                outbox_event=outbox_ev,
                event_name=WebhookEndpoint.EVENT_TEST,
                payload={'test': True, 'endpoint_id': ep.id, 'initiated_by': request.user.username},
                status=DeliveryOutboxEvent.STATUS_PENDING,
            )
        deliver_outbox_event_detailed(outbox_ev.id, trigger_source='manual_retry', initiated_by=request.user)
        wd.refresh_from_db()
        return Response(_serialize_webhook_delivery(wd))


class StudioIntegrationWebhookDeliveriesView(StudioBaseAPIView):
    permission_classes = [IsCMSStaff, CanPublishCMS]

    def get(self, request, webhook_id: int):
        ep = WebhookEndpoint.objects.filter(pk=webhook_id).first()
        if not ep:
            return Response({'code': 'not_found', 'message': 'Webhook endpoint not found.'}, status=status.HTTP_404_NOT_FOUND)
        deliveries = list(
            WebhookDelivery.objects.filter(endpoint=ep).prefetch_related('attempt_logs').order_by('-created_at', '-id')[:50]
        )
        return Response({
            'endpoint': _serialize_webhook_endpoint(ep),
            'deliveries': [_serialize_webhook_delivery(wd) for wd in deliveries],
        })


class StudioIntegrationWebhookDeliveryRetryView(StudioBaseAPIView):
    permission_classes = [IsCMSStaff, CanPublishCMS]

    def post(self, request, delivery_id):
        now = timezone.now()
        with transaction.atomic():
            wd = (
                WebhookDelivery.objects.select_for_update()
                .select_related('outbox_event')
                .filter(delivery_id=delivery_id)
                .first()
            )
            if not wd:
                return Response({'code': 'not_found', 'message': 'Webhook delivery not found.'}, status=status.HTTP_404_NOT_FOUND)
            ob = wd.outbox_event
            is_active_lease = (
                ob.status == DeliveryOutboxEvent.STATUS_PROCESSING
                and ob.lease_expires_at is not None
                and ob.lease_expires_at > now
            )
            if wd.status == DeliveryOutboxEvent.STATUS_SUCCEEDED or is_active_lease:
                return Response(
                    {'code': 'invalid_state', 'message': f"Cannot retry delivery in status '{wd.status}'."},
                    status=status.HTTP_409_CONFLICT,
                )
            if ob.status == DeliveryOutboxEvent.STATUS_DEAD_LETTER:
                ob.attempts = 0
            ob.status = DeliveryOutboxEvent.STATUS_PENDING
            ob.next_retry_at = now
            ob.claim_token = ''
            ob.lease_expires_at = None
            ob.last_initiated_by = request.user
            ob.save(update_fields=['status', 'attempts', 'next_retry_at', 'claim_token', 'lease_expires_at', 'last_initiated_by'])

            wd.status = DeliveryOutboxEvent.STATUS_PENDING
            wd.save(update_fields=['status'])
            record_audit_log(
                action='webhook_delivery_manual_retry',
                actor=request.user,
                reason=f"Manual retry for WebhookDelivery {wd.delivery_id}",
                metadata={'delivery_id': str(wd.delivery_id), 'endpoint_id': wd.endpoint_id},
            )

        mode = schedule_outbox_delivery([ob.id], trigger_source='manual_retry', initiated_by=request.user)
        wd.refresh_from_db()
        return Response(
            {
                'queued': mode == 'async',
                'mode': mode,
                'delivery': _serialize_webhook_delivery(wd),
            },
            status=status.HTTP_202_ACCEPTED,
        )
