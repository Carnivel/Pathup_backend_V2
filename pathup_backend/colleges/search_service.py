from contextlib import contextmanager
from datetime import datetime, timedelta
import logging
import socket
import threading
import time
import uuid

import meilisearch
import requests
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .models import College

logger = logging.getLogger(__name__)

MEILI_REBUILD_LOCK_KEY = 'meili:rebuild:colleges:lock'
MEILI_WRITE_SWAP_LOCK_KEY = 'meili:colleges:write_swap_lock'
MEILI_REBUILD_LOCK_TTL_SECONDS = 1800
MEILI_SWAP_LOCK_TTL_SECONDS = 30
MEILI_STALE_JOB_SECONDS = 300

_LUA_RELEASE_LOCK = """
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("del", KEYS[1])
else
    return 0
end
"""

_LUA_RENEW_LOCK = """
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("expire", KEYS[1], tonumber(ARGV[2]))
else
    return 0
end
"""


class MeiliLockTimeoutError(RuntimeError):
    """Raised when the shared Meilisearch write/swap lock cannot be acquired in time."""


class MeiliLockLostError(RuntimeError):
    """Raised if swap lock ownership is lost before index swap submission."""


class _InProcessLockStore:
    """Thread-safe fallback lock store ONLY when CACHES['default'] is non-Redis (e.g., LocMemCache)."""

    def __init__(self):
        self._lock = threading.Lock()
        self._data = {}

    def set(self, key, value, nx=False, ex=None):
        with self._lock:
            now = time.monotonic()
            cur = self._data.get(key)
            if cur and cur[1] is not None and cur[1] <= now:
                del self._data[key]
                cur = None
            if nx and cur is not None:
                return False
            self._data[key] = (value, (now + ex) if ex else None)
            return True

    def get(self, key):
        with self._lock:
            cur = self._data.get(key)
            if not cur:
                return None
            if cur[1] is not None and cur[1] <= time.monotonic():
                del self._data[key]
                return None
            val = cur[0]
            return val.encode('utf-8') if isinstance(val, str) else val

    def delete(self, key):
        with self._lock:
            return 1 if self._data.pop(key, None) is not None else 0

    def eval(self, script, numkeys, key, token, ttl=None):
        with self._lock:
            cur = self._data.get(key)
            if not cur or (cur[1] is not None and cur[1] <= time.monotonic()):
                self._data.pop(key, None)
                return 0
            if cur[0] != token:
                return 0
            if 'expire' in script and ttl is not None:
                self._data[key] = (token, time.monotonic() + int(ttl))
                return 1
            if 'del' in script:
                del self._data[key]
                return 1
            return 0


_IN_PROCESS_LOCK_STORE = _InProcessLockStore()


def _get_redis():
    from django_redis import get_redis_connection
    try:
        return get_redis_connection('default')
    except NotImplementedError:
        return _IN_PROCESS_LOCK_STORE


def _try_acquire_redis_lock(key: str, token: str, ttl_seconds: int) -> bool:
    try:
        redis_client = _get_redis()
        return bool(redis_client.set(key, token, nx=True, ex=ttl_seconds))
    except Exception as exc:
        logger.warning("Redis lock acquire fallback error on %s: %s", key, exc)
        return False


def _renew_redis_lock(key: str, token: str, ttl_seconds: int) -> bool:
    try:
        redis_client = _get_redis()
        return bool(redis_client.eval(_LUA_RENEW_LOCK, 1, key, token, int(ttl_seconds)))
    except Exception:
        return False


def _release_redis_lock(key: str, token: str) -> None:
    try:
        redis_client = _get_redis()
        redis_client.eval(_LUA_RELEASE_LOCK, 1, key, token)
    except Exception:
        pass


def _is_lock_held(key: str) -> bool:
    try:
        return bool(_get_redis().get(key))
    except Exception:
        return False


def _verify_lock_token(key: str, token: str) -> bool:
    try:
        raw = _get_redis().get(key)
        val = raw.decode('utf-8') if isinstance(raw, (bytes, bytearray)) else raw
        return val == token
    except Exception:
        return False


@contextmanager
def acquire_meili_write_swap_lock(*, wait_timeout: float = 10.0, ttl_seconds: int = MEILI_SWAP_LOCK_TTL_SECONDS, auto_renew: bool = False):
    """
    Shared lock acquired by EVERY live Meilisearch writer (outbox, Celery tasks, signals fallback)
    and by the rebuild job during its final change-log drain + atomic index swap.
    """
    token = f"{socket.gethostname()}:{uuid.uuid4().hex}"
    deadline = time.monotonic() + max(0.2, float(wait_timeout))
    acquired = False
    while True:
        if _try_acquire_redis_lock(MEILI_WRITE_SWAP_LOCK_KEY, token, ttl_seconds):
            acquired = True
            break
        if time.monotonic() >= deadline:
            break
        time.sleep(min(0.15, max(0.02, deadline - time.monotonic())))

    if not acquired:
        raise MeiliLockTimeoutError(
            f"Timed out waiting {wait_timeout:.1f}s for {MEILI_WRITE_SWAP_LOCK_KEY}."
        )

    stop_event = threading.Event()
    renew_lost = threading.Event()
    renew_thread = None

    if auto_renew:
        def _renew_loop():
            interval = max(1.0, ttl_seconds / 3.0)
            while not stop_event.wait(interval):
                if not _renew_redis_lock(MEILI_WRITE_SWAP_LOCK_KEY, token, ttl_seconds):
                    renew_lost.set()
                    break

        renew_thread = threading.Thread(target=_renew_loop, daemon=True, name='meili-swap-lock-renew')
        renew_thread.start()

    class _LockHandle:
        def ensure_owned(self):
            if renew_lost.is_set() or not _verify_lock_token(MEILI_WRITE_SWAP_LOCK_KEY, token):
                raise MeiliLockLostError("Lost ownership of meili:colleges:write_swap_lock.")

    try:
        yield _LockHandle()
    finally:
        stop_event.set()
        if renew_thread is not None:
            renew_thread.join(timeout=2.0)
        _release_redis_lock(MEILI_WRITE_SWAP_LOCK_KEY, token)


def record_search_mutation(college_ids, action: str = 'upsert') -> None:
    """Append transactional SearchIndexChangeLog entries for College/Course/Offering/Review changes."""
    from cms.models import SearchIndexChangeLog

    unique_ids = []
    seen = set()
    for cid in college_ids or []:
        if cid is None:
            continue
        try:
            int_id = int(cid)
        except (TypeError, ValueError):
            continue
        if int_id > 0 and int_id not in seen:
            seen.add(int_id)
            unique_ids.append(int_id)

    if not unique_ids:
        return

    norm_action = SearchIndexChangeLog.ACTION_DELETE if action == 'delete' else SearchIndexChangeLog.ACTION_UPSERT
    SearchIndexChangeLog.objects.bulk_create([
        SearchIndexChangeLog(college_id=cid, action=norm_action)
        for cid in unique_ids
    ])


def get_meilisearch_client():
    return meilisearch.Client(settings.MEILISEARCH_URL, settings.MEILISEARCH_MASTER_KEY)


def wait_for_meilisearch(client, max_retries=5, delay=2):
    """
    Safely ping the Meilisearch server during initialization with exponential backoff.
    """
    for attempt in range(max_retries):
        try:
            if client.is_healthy():
                return True
        except requests.exceptions.ConnectionError:
            pass
        time.sleep(delay * (2 ** attempt))
    return False


def _task_status(task_info) -> str:
    if isinstance(task_info, dict):
        return str(task_info.get('status') or '')
    return str(getattr(task_info, 'status', '') or '')


def _task_error_text(task_info) -> str:
    err = task_info.get('error') if isinstance(task_info, dict) else getattr(task_info, 'error', None)
    return str(err or '')[:1000]


def _task_uid(task_obj):
    if isinstance(task_obj, dict):
        return task_obj.get('taskUid') or task_obj.get('uid')
    return getattr(task_obj, 'task_uid', None) or getattr(task_obj, 'uid', None)


def _assert_meili_task_succeeded(client, task_obj, timeout_in_ms: int = 120000):
    uid = _task_uid(task_obj)
    if uid is None:
        return
    info = client.wait_for_task(uid, timeout_in_ms=timeout_in_ms)
    status_val = _task_status(info)
    if status_val != 'succeeded':
        raise RuntimeError(f"Meilisearch task {uid} finished with status '{status_val}': {_task_error_text(info)}")


def _delete_stale_temp_indexes(client, *, keep_uids: set[str]):
    try:
        all_indexes = client.get_indexes()
        results = all_indexes.get('results', []) if isinstance(all_indexes, dict) else getattr(all_indexes, 'results', [])
        for idx in results:
            uid = idx.get('uid') if isinstance(idx, dict) else getattr(idx, 'uid', '')
            if uid and uid.startswith(f'{get_colleges_index_uid()}_v_') and uid not in keep_uids:
                client.delete_index(uid)
    except Exception as exc:
        logger.warning("Cleanup of stale Meilisearch temp indexes encountered error: %s", exc)


def get_colleges_index_uid():
    return getattr(settings, 'PATHUP_COLLEGES_INDEX', 'colleges')


def initialize_index(index_name=None):
    """
    Safely creates and configures the index if it doesn't already exist.
    """
    index_name = index_name or get_colleges_index_uid()
    client = get_meilisearch_client()
    if not wait_for_meilisearch(client):
        print("Warning: Meilisearch is not available.")
        return None

    try:
        index = client.get_index(index_name)
    except meilisearch.errors.MeilisearchApiError as e:
        if e.code == 'index_not_found':
            task = client.create_index(index_name, {'primaryKey': 'id'})
            _assert_meili_task_succeeded(client, task, timeout_in_ms=30000)
            index = client.get_index(index_name)

            settings_task = index.update_settings({
                'searchableAttributes': [
                    'name',
                    'university_name',
                    'city',
                    'state',
                    'course_names'
                ],
                'filterableAttributes': [
                    'city',
                    'state',
                    'course_names',
                    'ownership_type'
                ],
                'sortableAttributes': ['ranking_score'],
                'rankingRules': [
                    'words',
                    'typo',
                    'proximity',
                    'attribute',
                    'sort',
                    'exactness'
                ]
            })
            _assert_meili_task_succeeded(client, settings_task, timeout_in_ms=30000)
        else:
            raise e

    return index


def format_college_for_search(college):
    """
    Flattens the complex MySQL relationships into a lean, fast JSON document for Meilisearch.
    Excludes massive text fields (like descriptions/reviews) to save RAM.
    """
    course_names = set()
    for cc in college.offered_courses.all():
        if cc.course and cc.course.degree:
            course_names.add(cc.course.degree.name)
        if cc.course and cc.course.specialization:
            course_names.add(cc.course.specialization.name)

    ranking_score = float(college.rating or 0) * 10
    if college.reviews.count() > 50:
        ranking_score += 10

    return {
        'id': college.id,
        'name': college.name,
        'city': college.city,
        'state': college.state,
        'ownership_type': college.ownership_type,
        'university_name': college.university.name if college.university else '',
        'course_names': list(course_names),
        'ranking_score': int(ranking_score)
    }


def _apply_change_batch_to_index(client, index, changes: list):
    """Apply coalesced SearchIndexChangeLog entries (latest action per college_id) to an index."""
    if not changes:
        return
    latest_by_college = {}
    for ch in changes:
        latest_by_college[ch.college_id] = ch.action

    upsert_ids = [cid for cid, act in latest_by_college.items() if act == 'upsert']
    delete_ids = [cid for cid, act in latest_by_college.items() if act == 'delete']

    if upsert_ids:
        published_qs = College.published.select_related('university').prefetch_related(
            'offered_courses__course__degree',
            'offered_courses__course__specialization',
            'reviews',
        ).filter(id__in=upsert_ids)
        found_docs = []
        found_ids = set()
        for col in published_qs:
            found_ids.add(col.id)
            found_docs.append(format_college_for_search(col))
        for cid in upsert_ids:
            if cid not in found_ids:
                delete_ids.append(cid)
        if found_docs:
            t = index.add_documents(found_docs)
            _assert_meili_task_succeeded(client, t, timeout_in_ms=60000)

    for cid in delete_ids:
        t = index.delete_document(str(cid))
        _assert_meili_task_succeeded(client, t, timeout_in_ms=30000)


def reconcile_stale_search_reindex_jobs(client=None) -> int:
    """
    Reconcile stuck queued, running, and swapping SearchReindexJobs cleanly.
    Preserves both indexes while an in-flight swap outcome is still unknown.
    """
    from cms.models import SearchReindexJob

    now = timezone.now()
    cutoff = now - timedelta(seconds=MEILI_STALE_JOB_SECONDS)
    lock_active = _is_lock_held(MEILI_REBUILD_LOCK_KEY)
    reconciled = 0

    active_jobs = list(
        SearchReindexJob.objects.filter(
            status__in=[
                SearchReindexJob.STATUS_QUEUED,
                SearchReindexJob.STATUS_RUNNING,
                SearchReindexJob.STATUS_SWAPPING,
            ]
        ).order_by('id')
    )
    if not active_jobs:
        return 0

    for job in active_jobs:
        if job.status == SearchReindexJob.STATUS_SWAPPING and job.swap_task_uid:
            if client is None:
                try:
                    client = get_meilisearch_client()
                except Exception:
                    continue
            try:
                info = client.get_task(job.swap_task_uid)
                st = _task_status(info)
                if st in ('enqueued', 'processing'):
                    # Swap accepted by Meilisearch and still running; preserve both indexes
                    continue
                if st == 'succeeded':
                    job.status = SearchReindexJob.STATUS_SUCCEEDED
                    job.finished_at = now
                    job.error_message = ''
                    job.save(update_fields=['status', 'finished_at', 'error_message'])
                    _delete_stale_temp_indexes(client, keep_uids={job.temp_index_name} if job.temp_index_name else set())
                    _try_release_orphan_rebuild_lock()
                    reconciled += 1
                else:
                    job.status = SearchReindexJob.STATUS_FAILED
                    job.finished_at = now
                    job.error_message = f"Index swap task #{job.swap_task_uid} finished as '{st}': {_task_error_text(info)}"[:1000]
                    job.save(update_fields=['status', 'finished_at', 'error_message'])
                    if job.temp_index_name:
                        try:
                            client.delete_index(job.temp_index_name)
                        except Exception:
                            pass
                    _try_release_orphan_rebuild_lock()
                    reconciled += 1
            except Exception as exc:
                # Could not verify swap outcome; preserve both indexes until reachable
                logger.warning("Unable to inspect Meilisearch swap task #%s: %s", job.swap_task_uid, exc)
            continue

        is_stale_queued = (job.status == SearchReindexJob.STATUS_QUEUED and job.created_at <= cutoff and not lock_active)
        ref_time = job.heartbeat_at or job.started_at or job.created_at
        is_stale_running = (job.status in (SearchReindexJob.STATUS_RUNNING, SearchReindexJob.STATUS_SWAPPING) and ref_time <= cutoff)

        if is_stale_queued or is_stale_running:
            job.status = SearchReindexJob.STATUS_FAILED
            job.finished_at = now
            job.error_message = "Job marked failed after worker heartbeat/queue timeout."
            job.save(update_fields=['status', 'finished_at', 'error_message'])
            if job.temp_index_name:
                try:
                    if client is None:
                        client = get_meilisearch_client()
                    client.delete_index(job.temp_index_name)
                except Exception:
                    pass
            _try_release_orphan_rebuild_lock()
            reconciled += 1

    return reconciled


def _try_release_orphan_rebuild_lock():
    try:
        _get_redis().delete(MEILI_REBUILD_LOCK_KEY)
    except Exception:
        pass


def acquire_rebuild_lock_token() -> str | None:
    token = f"rebuild:{socket.gethostname()}:{uuid.uuid4().hex}"
    if _try_acquire_redis_lock(MEILI_REBUILD_LOCK_KEY, token, MEILI_REBUILD_LOCK_TTL_SECONDS):
        return token
    return None


def release_rebuild_lock_token(token: str) -> None:
    if token:
        _release_redis_lock(MEILI_REBUILD_LOCK_KEY, token)


def rebuild_colleges_index(job_id: int, lock_token: str = '', on_before_swap_hook=None) -> dict:
    """
    Rebuild 'colleges' via temporary versioned index, MVCC consistent-snapshot changelog catch-up,
    and a lock-protected atomic swap with persistent swap_task_uid recovery.
    """
    from cms.models import SearchIndexChangeLog, SearchReindexJob

    client = get_meilisearch_client()
    job = SearchReindexJob.objects.get(pk=job_id)
    version_suffix = datetime.now().strftime('%Y%m%d_%H%M%S_%f')[:20]
    temp_index_name = f"{get_colleges_index_uid()}_v_{version_suffix}"

    job.status = SearchReindexJob.STATUS_RUNNING
    job.temp_index_name = temp_index_name
    job.started_at = timezone.now()
    job.heartbeat_at = timezone.now()
    job.save(update_fields=['status', 'temp_index_name', 'started_at', 'heartbeat_at'])

    try:
        temp_index = initialize_index(temp_index_name)
        if not temp_index:
            raise RuntimeError("Meilisearch is unreachable; cannot create temporary index.")

        batch_size = 1000
        seen_ids: set[int] = set()
        processed = 0

        # Step 1: Consistent REPEATABLE READ snapshot captures both seen_ids and College.published
        with transaction.atomic():
            seen_ids = set(SearchIndexChangeLog.objects.values_list('id', flat=True))
            queryset = (
                College.published.select_related('university')
                .prefetch_related(
                    'offered_courses__course__degree',
                    'offered_courses__course__specialization',
                    'reviews',
                )
                .order_by('id')
            )
            total_colleges = queryset.count()
            job.total_documents = total_colleges
            job.save(update_fields=['total_documents'])

            documents = []
            for college in queryset.iterator(chunk_size=batch_size):
                documents.append(format_college_for_search(college))
                if len(documents) >= batch_size:
                    task = temp_index.add_documents(documents)
                    _assert_meili_task_succeeded(client, task, timeout_in_ms=120000)
                    processed += len(documents)
                    documents = []
                    job.indexed_documents = processed
                    job.heartbeat_at = timezone.now()
                    job.save(update_fields=['indexed_documents', 'heartbeat_at'])
                    if lock_token:
                        _renew_redis_lock(MEILI_REBUILD_LOCK_KEY, lock_token, MEILI_REBUILD_LOCK_TTL_SECONDS)

            if documents:
                task = temp_index.add_documents(documents)
                _assert_meili_task_succeeded(client, task, timeout_in_ms=120000)
                processed += len(documents)
                job.indexed_documents = processed
                job.heartbeat_at = timezone.now()
                job.save(update_fields=['indexed_documents', 'heartbeat_at'])

        # Step 2: Drain any changes committed after the MVCC snapshot before entering swap barrier
        for _ in range(5):
            pending_changes = list(SearchIndexChangeLog.objects.exclude(id__in=seen_ids).order_by('id')[:1000])
            if not pending_changes:
                break
            _apply_change_batch_to_index(client, temp_index, pending_changes)
            seen_ids.update(ch.id for ch in pending_changes)
            job.heartbeat_at = timezone.now()
            job.save(update_fields=['heartbeat_at'])

        # Optional test hook simulating concurrent/late writes immediately before acquiring swap barrier
        if callable(on_before_swap_hook):
            on_before_swap_hook(job, temp_index)

        # Ensure target alias exists on fresh nodes before swap
        try:
            client.get_index(get_colleges_index_uid())
        except meilisearch.errors.MeilisearchApiError as e:
            if e.code == 'index_not_found':
                initialize_index(get_colleges_index_uid())
            else:
                raise

        # Step 3: Shared write/swap lock + renewable lease through final drain and confirmed swap
        with acquire_meili_write_swap_lock(wait_timeout=15.0, ttl_seconds=MEILI_SWAP_LOCK_TTL_SECONDS, auto_renew=True) as lock_handle:
            while True:
                final_changes = list(SearchIndexChangeLog.objects.exclude(id__in=seen_ids).order_by('id')[:1000])
                if not final_changes:
                    break
                _apply_change_batch_to_index(client, temp_index, final_changes)
                seen_ids.update(ch.id for ch in final_changes)

            lock_handle.ensure_owned()

            job.status = SearchReindexJob.STATUS_SWAPPING
            job.heartbeat_at = timezone.now()
            job.save(update_fields=['status', 'heartbeat_at'])

            swap_task = client.swap_indexes([{'indexes': [get_colleges_index_uid(), temp_index_name]}])
            swap_uid = _task_uid(swap_task)
            job.swap_task_uid = swap_uid
            job.save(update_fields=['swap_task_uid'])

            # Wait for swap task confirmation; if wait fails, preserve BOTH indexes for reconciliation
            _assert_meili_task_succeeded(client, swap_task, timeout_in_ms=120000)

        # Step 4: Confirmed swap succeeded -> mark job succeeded, clean stale older indexes, prune 24h logs
        job.status = SearchReindexJob.STATUS_SUCCEEDED
        job.finished_at = timezone.now()
        job.error_message = ''
        job.save(update_fields=['status', 'finished_at', 'error_message'])

        _delete_stale_temp_indexes(client, keep_uids={temp_index_name})
        SearchIndexChangeLog.objects.filter(created_at__lt=timezone.now() - timedelta(hours=24)).delete()

        return {
            'job_id': job.id,
            'status': job.status,
            'total_documents': job.total_documents,
            'indexed_documents': job.indexed_documents,
            'temp_index_name': temp_index_name,
            'swap_task_uid': job.swap_task_uid,
        }

    except Exception as exc:
        # If swap_task_uid was already accepted by Meilisearch, DO NOT delete temp_index_name!
        if job.status == SearchReindexJob.STATUS_SWAPPING and job.swap_task_uid:
            job.error_message = f"Swap confirmation interrupted (preserving both indexes): {exc}"[:1000]
            job.heartbeat_at = timezone.now()
            job.save(update_fields=['error_message', 'heartbeat_at'])
        else:
            job.status = SearchReindexJob.STATUS_FAILED
            job.finished_at = timezone.now()
            job.error_message = str(exc)[:1000]
            job.save(update_fields=['status', 'finished_at', 'error_message'])
            try:
                client.delete_index(temp_index_name)
            except Exception:
                pass
        raise
