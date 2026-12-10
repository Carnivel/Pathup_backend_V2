import logging
from django.db import transaction
from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver

from .cache_version import bump_core_cache_version
from .models import College, CollegeCourse, StudentReview
from .search_service import (
    get_colleges_index_uid,
    acquire_meili_write_swap_lock,
    format_college_for_search,
    get_meilisearch_client,
    record_search_mutation,
)

logger = logging.getLogger('celery.task')


def invalidate_cache(slug=None):
    """Bump durable versioned Core cache namespace instead of unreliable pattern deletion."""
    bump_core_cache_version('colleges_public')


def _sync_college_to_meilisearch(college_ids):
    """Record changelog and push published, non-archived colleges to Meilisearch via Celery or locked fallback."""
    record_search_mutation(college_ids, action='upsert')

    def _dispatch():
        try:
            from .tasks import bulk_update_colleges_in_meilisearch
            bulk_update_colleges_in_meilisearch.delay(list(college_ids))
        except Exception:
            logger.warning("Celery unavailable, syncing Meilisearch directly under swap lock.")
            try:
                client = get_meilisearch_client()
                colleges = College.published.select_related('university').prefetch_related(
                    'offered_courses__course__degree',
                    'offered_courses__course__specialization',
                    'reviews',
                ).filter(id__in=college_ids)
                docs = [format_college_for_search(c) for c in colleges]
                if docs:
                    with acquire_meili_write_swap_lock(wait_timeout=10.0) as lock_handle:
                        lock_handle.ensure_owned()
                        index = client.get_index(get_colleges_index_uid())
                        task = index.add_documents(docs)
                        uid = task.get('taskUid') if isinstance(task, dict) else getattr(task, 'task_uid', None)
                        if uid is not None:
                            client.wait_for_task(uid, timeout_in_ms=8000)
            except Exception as exc:
                logger.error("Direct Meilisearch sync failed: %s", exc)

    transaction.on_commit(_dispatch)


def _remove_college_from_meilisearch(college_id):
    """Record changelog and remove draft/archived/deleted colleges from Meilisearch under swap lock."""
    record_search_mutation([college_id], action='delete')

    def _dispatch():
        try:
            from .tasks import remove_college_from_meilisearch
            remove_college_from_meilisearch.delay(college_id)
        except Exception:
            logger.warning("Celery unavailable, removing from Meilisearch directly under swap lock.")
            try:
                client = get_meilisearch_client()
                with acquire_meili_write_swap_lock(wait_timeout=10.0) as lock_handle:
                    lock_handle.ensure_owned()
                    index = client.get_index(get_colleges_index_uid())
                    task = index.delete_document(str(college_id))
                    uid = task.get('taskUid') if isinstance(task, dict) else getattr(task, 'task_uid', None)
                    if uid is not None:
                        client.wait_for_task(uid, timeout_in_ms=8000)
            except Exception as exc:
                logger.error("Direct Meilisearch removal failed: %s", exc)

    transaction.on_commit(_dispatch)


@receiver(post_save, sender=College)
def save_college_signal(sender, instance, **kwargs):
    if getattr(instance, '_skip_core_signals', False):
        return
    invalidate_cache(getattr(instance, 'slug', None))
    if instance.status == 'completed' and not instance.is_archived:
        _sync_college_to_meilisearch([instance.id])
    else:
        _remove_college_from_meilisearch(instance.id)


@receiver(post_delete, sender=College)
def delete_college_signal(sender, instance, **kwargs):
    invalidate_cache(getattr(instance, 'slug', None))
    _remove_college_from_meilisearch(instance.id)


@receiver(post_save, sender=CollegeCourse)
@receiver(post_delete, sender=CollegeCourse)
def update_course_signal(sender, instance, **kwargs):
    if getattr(instance, '_skip_core_signals', False):
        return
    if instance.college:
        invalidate_cache(instance.college.slug)
        if instance.college.status == 'completed' and not instance.college.is_archived:
            _sync_college_to_meilisearch([instance.college.id])
        else:
            _remove_college_from_meilisearch(instance.college.id)


@receiver(post_save, sender=StudentReview)
@receiver(post_delete, sender=StudentReview)
def update_review_signal(sender, instance, **kwargs):
    if instance.college_reference:
        invalidate_cache(instance.college_reference.slug)
        if instance.college_reference.status == 'completed' and not instance.college_reference.is_archived:
            _sync_college_to_meilisearch([instance.college_reference.id])
        else:
            _remove_college_from_meilisearch(instance.college_reference.id)
