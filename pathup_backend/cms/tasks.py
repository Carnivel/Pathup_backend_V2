import logging
import requests
from celery import shared_task
from django.conf import settings
from django.utils import timezone

from .models import EditorialArticle
from .services import publish_article_revision

logger = logging.getLogger(__name__)


@shared_task(queue=getattr(settings, 'CELERY_TASK_DEFAULT_QUEUE', 'default'))
def publish_scheduled_articles():
    """
    Periodic Celery Beat task promoting SCHEDULED CMS articles whose
    scheduled_publish_at instant (UTC) has been reached.
    """
    now = timezone.now()
    due_articles = EditorialArticle.objects.filter(
        status='SCHEDULED',
        scheduled_publish_at__isnull=False,
        scheduled_publish_at__lte=now,
    ).values_list('id', 'working_revision_id')

    published_count = 0
    for article_id, rev_id in due_articles:
        if not rev_id:
            continue
        try:
            publish_article_revision(
                article_id=article_id,
                revision_id=rev_id,
                publisher=None,
                action_id=f"scheduled-{article_id}-{rev_id}",
                reason='Scheduled publication executed by Celery Beat.',
            )
            published_count += 1
        except Exception as exc:
            logger.error("Failed to publish scheduled CMS article %s (rev %s): %s", article_id, rev_id, exc)

    return f"Published {published_count} scheduled CMS article(s)."


@shared_task(bind=True, queue=getattr(settings, 'CELERY_TASK_DEFAULT_QUEUE', 'default'), autoretry_for=(Exception,), retry_kwargs={'max_retries': 3, 'countdown': 5})
def trigger_next_revalidation(self, slugs: list[str], action: str):
    """
    Notify Next.js on-demand revalidation webhook after CMS publish, rollback, or archive.
    """
    url = getattr(settings, 'CMS_NEXT_REVALIDATE_URL', '')
    secret = getattr(settings, 'CMS_REVALIDATE_SECRET', '')
    if not url or not secret:
        return "CMS Next.js revalidation URL/secret not configured; skipped."

    resp = requests.post(
        url,
        json={'slugs': slugs, 'action': action},
        headers={'X-CMS-Revalidate-Secret': secret, 'Content-Type': 'application/json'},
        timeout=5,
    )
    resp.raise_for_status()
    return f"Revalidated {len(slugs)} slug(s) via Next.js webhook ({resp.status_code})."


@shared_task(queue=getattr(settings, 'CELERY_TASK_DEFAULT_QUEUE', 'default'))
def process_delivery_outbox_batch(outbox_ids: list[int], trigger_source: str = 'auto', initiated_by_id: int | None = None):
    """Deliver bounded transactional DeliveryOutboxEvent IDs inside the batch wall-clock budget."""
    import time
    from django.contrib.auth import get_user_model
    from .outbox import (
        BATCH_WALL_BUDGET_SECONDS,
        FINALIZE_RESERVE_SECONDS,
        HANDLER_DEADLINE_SECONDS,
        MIN_REMAINING_FOR_CLAIM_SECONDS,
        deliver_outbox_event_detailed,
    )

    initiated_by = None
    if initiated_by_id:
        User = get_user_model()
        initiated_by = User.objects.filter(pk=initiated_by_id).first()

    batch_deadline = time.monotonic() + BATCH_WALL_BUDGET_SECONDS
    ok = 0
    for oid in outbox_ids:
        if (batch_deadline - time.monotonic()) < MIN_REMAINING_FOR_CLAIM_SECONDS:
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
        if res.get('succeeded'):
            ok += 1
    return f"Processed {len(outbox_ids)} outbox event(s); succeeded={ok}."


@shared_task(queue=getattr(settings, 'CELERY_TASK_DEFAULT_QUEUE', 'default'))
def sweep_delivery_outbox(limit: int = 25):
    """Periodic Celery Beat recovery sweeper retrying due PENDING/FAILED and expired PROCESSING rows."""
    from .outbox import sweep_due_outbox_events

    res = sweep_due_outbox_events(limit=limit, trigger_source='sweep')
    return (
        f"Swept {res['processed']} due outbox event(s): "
        f"succeeded={res['succeeded']}, deferred={res['deferred']}, stopped_early={res['stopped_early']}."
    )


@shared_task(queue=getattr(settings, 'CELERY_TASK_DEFAULT_QUEUE', 'default'))
def purge_unreferenced_asset_files(grace_days: int = 30):
    """
    Delete replaced/inactive AssetFileVersion disk files ONLY when older than `grace_days`
    AND verified unreferenced across every ArticleRevision, EditorialAsset.current_version,
    and ProposalEvidence.
    """
    from datetime import timedelta
    from .models import ArticleRevision, AssetFileVersion, EditorialAsset, ProposalEvidence

    cutoff = timezone.now() - timedelta(days=grace_days)
    candidates = list(
        AssetFileVersion.objects.filter(is_active=False, replaced_at__isnull=False, replaced_at__lte=cutoff)
        .select_related('asset')
    )
    if not candidates:
        return "No expired AssetFileVersion files eligible for purge."

    pinned_rev_ids = set(
        ArticleRevision.objects.filter(featured_asset_version__isnull=False).values_list('featured_asset_version_id', flat=True)
    )
    for blk_list in ArticleRevision.objects.values_list('body_blocks', flat=True):
        for blk in blk_list or []:
            if isinstance(blk, dict):
                if blk.get('asset_version_id'):
                    pinned_rev_ids.add(blk['asset_version_id'])
                for it in blk.get('items') or []:
                    if isinstance(it, dict) and it.get('asset_version_id'):
                        pinned_rev_ids.add(it['asset_version_id'])

    active_cur_ids = set(
        EditorialAsset.objects.filter(current_version__isnull=False).values_list('current_version_id', flat=True)
    )
    evidence_asset_ids = set(
        ProposalEvidence.objects.filter(captured_asset__isnull=False).values_list('captured_asset_id', flat=True)
    )

    purged = 0
    for ver in candidates:
        if ver.id in pinned_rev_ids or ver.id in active_cur_ids or ver.asset_id in evidence_asset_ids:
            continue
        if ver.file:
            ver.file.delete(save=False)
        ver.delete()
        purged += 1

    return f"Purged {purged} unreferenced replaced AssetFileVersion record(s)."


@shared_task(queue=getattr(settings, 'CELERY_TASK_DEFAULT_QUEUE', 'default'))
def scan_article_links_task(revision_id: int):
    """SSRF-safe Celery scanner inspecting http(s) URLs inside an ArticleRevision's body_blocks."""
    from .blocks import extract_links_from_blocks
    from .link_scanner import ssrf_safe_check_url
    from .models import ArticleRevision

    rev = ArticleRevision.objects.filter(pk=revision_id).first()
    if not rev:
        return "Revision not found."
    urls = extract_links_from_blocks(rev.body_blocks or [])
    results = [ssrf_safe_check_url(u) for u in urls[:30]]
    summary = {
        'scanned_at': timezone.now().isoformat(),
        'total': len(results),
        'broken': sum(1 for r in results if not r.get('ok')),
        'results': results,
    }
    ArticleRevision.objects.filter(pk=rev.pk).update(link_scan_results=summary)
    return f"Scanned {len(results)} link(s) on revision {rev.id}; broken={summary['broken']}."
