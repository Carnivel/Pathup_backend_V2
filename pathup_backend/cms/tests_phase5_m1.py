from datetime import timedelta
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db import connection
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from cms.models import (
    DeliveryOutboxAttempt,
    DeliveryOutboxEvent,
    EditorialAuditLog,
    RedirectRule,
    SEOLandingPage,
    SearchIndexChangeLog,
    SearchReindexJob,
)
from cms.outbox import (
    OutboxDeadlineExceeded,
    deliver_outbox_event_detailed,
    sweep_due_outbox_events,
)
from cms.permissions import GROUP_TO_ROLE
from colleges.models import College, Course, Degree, Specialization, Stream, University
from colleges.search_service import (
    MeiliLockTimeoutError,
    acquire_meili_write_swap_lock,
    acquire_rebuild_lock_token,
    get_colleges_index_uid,
    rebuild_colleges_index,
    reconcile_stale_search_reindex_jobs,
    record_search_mutation,
    release_rebuild_lock_token,
)

User = get_user_model()


class _FakeResponse:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload
        import json
        self.text = json.dumps(payload)
        self.content = self.text.encode('utf-8')

    def json(self):
        return self._payload


class _FakeRedisLockStore:
    """Thread-safe in-memory Redis mock supporting set(nx, ex), get, delete, and Lua renew/release."""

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
            exp = (now + ex) if ex else None
            self._data[key] = (value, exp)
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


class Phase5Milestone1Tests(TransactionTestCase):
    def setUp(self):
        for grp_name in (
            'CMS_SuperAdmin',
            'CMS_Publisher',
            'CMS_SEOManager',
            'CMS_DataEditor',
            'CMS_ContentWriter',
            'CMS_Analyst',
        ):
            Group.objects.get_or_create(name=grp_name)

        self.publisher = User.objects.create_user(username='p5_publisher', password='x', is_staff=True)
        self.publisher.groups.add(Group.objects.get(name='CMS_Publisher'))

        self.seo_user = User.objects.create_user(username='p5_seo', password='x', is_staff=True)
        self.seo_user.groups.add(Group.objects.get(name='CMS_SEOManager'))

        self.writer = User.objects.create_user(username='p5_writer', password='x', is_staff=True)
        self.writer.groups.add(Group.objects.get(name='CMS_ContentWriter'))

        self.editor = User.objects.create_user(username='p5_editor', password='x', is_staff=True)
        self.editor.groups.add(Group.objects.get(name='CMS_DataEditor'))

        self.analyst = User.objects.create_user(username='p5_analyst', password='x', is_staff=True)
        self.analyst.groups.add(Group.objects.get(name='CMS_Analyst'))

    def _auth_client(self, user):
        client = APIClient()
        client.force_authenticate(user=user)
        return client

    def test_outbox_concurrent_claim_stale_finalization_and_bounds(self):
        now = timezone.now()
        ev = DeliveryOutboxEvent.objects.create(
            event_type=DeliveryOutboxEvent.EVENT_CORE_CACHE_BUMP,
            dedupe_key='p5-concurrent-test',
            payload={'namespace': 'colleges_public'},
            status=DeliveryOutboxEvent.STATUS_PENDING,
            next_retry_at=now,
        )

        # 1. Concurrent workers claiming same event: handler runs once, one succeeds & one skips
        calls = []
        barrier = threading.Barrier(2)

        def slow_once_handler(item, deadline):
            calls.append(threading.get_ident())
            time.sleep(0.15)

        results = []

        def worker():
            try:
                barrier.wait(timeout=3)
                results.append(deliver_outbox_event_detailed(ev.id, custom_handler=slow_once_handler))
            finally:
                connection.close()

        t1 = threading.Thread(target=worker)
        t2 = threading.Thread(target=worker)
        t1.start()
        t2.start()
        t1.join(timeout=5)
        t2.join(timeout=5)

        self.assertEqual(len(calls), 1)
        self.assertEqual(sorted(r['outcome'] for r in results), ['skipped_locked', 'succeeded'])
        self.assertEqual(DeliveryOutboxAttempt.objects.filter(outbox_event=ev).count(), 1)

        # 2. Stale worker cannot overwrite an event after another worker reclaimed its expired lease
        ev_stale = DeliveryOutboxEvent.objects.create(
            event_type=DeliveryOutboxEvent.EVENT_CORE_CACHE_BUMP,
            dedupe_key='p5-stale-finalize',
            payload={'namespace': 'colleges_public'},
            status=DeliveryOutboxEvent.STATUS_PENDING,
            next_retry_at=now,
        )

        def hijack_during_handler(item, deadline):
            DeliveryOutboxEvent.objects.filter(pk=item.id).update(
                status=DeliveryOutboxEvent.STATUS_SUCCEEDED,
                claim_token='reclaimed-by-worker-b',
                lease_expires_at=timezone.now() - timedelta(seconds=5),
            )

        stale_res = deliver_outbox_event_detailed(ev_stale.id, custom_handler=hijack_during_handler)
        self.assertEqual(stale_res['outcome'], 'stale_claim')
        ev_stale.refresh_from_db()
        self.assertEqual(ev_stale.status, DeliveryOutboxEvent.STATUS_SUCCEEDED)
        self.assertEqual(DeliveryOutboxAttempt.objects.filter(outbox_event=ev_stale).count(), 0)

        # 3. Handler exceeding 25s deadline aborts cleanly to FAILED
        ev_deadline = DeliveryOutboxEvent.objects.create(
            event_type=DeliveryOutboxEvent.EVENT_NEXT_REVALIDATE,
            dedupe_key='p5-deadline',
            payload={'paths': ['/colleges']},
            status=DeliveryOutboxEvent.STATUS_PENDING,
            next_retry_at=now,
        )
        res_dl = deliver_outbox_event_detailed(ev_deadline.id, handler_deadline=time.monotonic() - 0.1)
        self.assertEqual(res_dl['outcome'], 'failed')
        ev_deadline.refresh_from_db()
        self.assertEqual(ev_deadline.status, DeliveryOutboxEvent.STATUS_FAILED)
        self.assertIn('deadline exceeded', ev_deadline.last_error.lower())

        # 4. Legacy PROCESSING row (lease_expires_at IS NULL) + expired PROCESSING recovered by sweep
        ev_legacy = DeliveryOutboxEvent.objects.create(
            event_type=DeliveryOutboxEvent.EVENT_CORE_CACHE_BUMP,
            dedupe_key='p5-legacy-proc',
            payload={'namespace': 'colleges_public'},
            status=DeliveryOutboxEvent.STATUS_PROCESSING,
            lease_expires_at=None,
            next_retry_at=now,
        )
        # Worker near batch deadline stops cleanly without claiming
        early = sweep_due_outbox_events(limit=10, batch_budget_seconds=10.0, min_remaining_seconds=35.0)
        self.assertTrue(early['stopped_early'])
        ev_legacy.refresh_from_db()
        self.assertEqual(ev_legacy.status, DeliveryOutboxEvent.STATUS_PROCESSING)

        # Normal sweep reclaims legacy PROCESSING row
        ev_deadline.next_retry_at = now + timedelta(hours=1)
        ev_deadline.save(update_fields=['next_retry_at'])
        swept = sweep_due_outbox_events(limit=10)
        self.assertGreaterEqual(swept['succeeded'], 1)
        ev_legacy.refresh_from_db()
        self.assertEqual(ev_legacy.status, DeliveryOutboxEvent.STATUS_SUCCEEDED)

    def test_outbox_api_actions_partial_failure_audit_and_permissions(self):
        now = timezone.now()
        dlq_ev = DeliveryOutboxEvent.objects.create(
            event_type=DeliveryOutboxEvent.EVENT_CORE_CACHE_BUMP,
            dedupe_key='p5-dlq-1',
            payload={'namespace': 'colleges_public'},
            status=DeliveryOutboxEvent.STATUS_DEAD_LETTER,
            attempts=5,
            next_retry_at=now,
            last_error='Previous outage',
        )
        active_proc = DeliveryOutboxEvent.objects.create(
            event_type=DeliveryOutboxEvent.EVENT_CORE_CACHE_BUMP,
            dedupe_key='p5-active-proc',
            payload={'namespace': 'colleges_public'},
            status=DeliveryOutboxEvent.STATUS_PROCESSING,
            lease_expires_at=now + timedelta(seconds=55),
            next_retry_at=now,
        )

        # Unauthorized roles blocked with 403
        for denied_user in (self.writer, self.editor, self.analyst):
            c = self._auth_client(denied_user)
            self.assertEqual(c.get('/api/cms/studio/integrations/outbox/').status_code, 403)
            self.assertEqual(c.post(f'/api/cms/studio/integrations/outbox/{dlq_ev.id}/retry/', {}).status_code, 403)
            self.assertEqual(c.post('/api/cms/studio/integrations/outbox/sweep/', {}).status_code, 403)
            self.assertEqual(c.post('/api/cms/studio/integrations/outbox/replay-dead-letters/', {}).status_code, 403)
            self.assertEqual(c.post('/api/cms/studio/integrations/meilisearch/reindex/', {}).status_code, 403)

        pub_client = self._auth_client(self.publisher)
        # Active lease PROCESSING returns 409 on manual retry
        self.assertEqual(
            pub_client.post(f'/api/cms/studio/integrations/outbox/{active_proc.id}/retry/', {}).status_code,
            409,
        )

        # Replay DLQ resets attempts, logs audit, and executes inline when Celery broker is offline
        with patch('cms.tasks.process_delivery_outbox_batch.delay', side_effect=RuntimeError('broker offline')):
            r = pub_client.post('/api/cms/studio/integrations/outbox/replay-dead-letters/', {}, format='json')
        self.assertEqual(r.status_code, 202)
        self.assertEqual(r.data['queued_count'], 1)
        self.assertEqual(r.data['mode'], 'inline')
        dlq_ev.refresh_from_db()
        self.assertEqual(dlq_ev.status, DeliveryOutboxEvent.STATUS_SUCCEEDED)
        self.assertEqual(dlq_ev.last_initiated_by_id, self.publisher.id)
        self.assertTrue(EditorialAuditLog.objects.filter(action='outbox_dlq_replay', actor=self.publisher).exists())

        # GET returns all 5 status buckets including PROCESSING
        listing = pub_client.get('/api/cms/studio/integrations/outbox/').data
        self.assertIn('PROCESSING', listing['counts'])
        self.assertEqual(listing['counts']['PROCESSING'], 1)

    def test_meilisearch_out_of_order_commit_barrier_slow_swap_and_reconcile(self):
        fake_redis = _FakeRedisLockStore()
        stream = Stream.objects.create(name='Engineering')
        spec = Specialization.objects.create(name='CS', stream=stream)
        deg = Degree.objects.create(name='B.Tech')
        course = Course.objects.create(degree=deg, specialization=spec)
        uni = University.objects.create(name='Test Uni')
        col = College.objects.create(name='Swap College', city='Bengaluru', state='Karnataka', status='completed', university=uni)

        # Allocate a lower-ID gap slot before a higher committed ID to simulate out-of-order MVCC commit
        gap_row = SearchIndexChangeLog.objects.create(college_id=col.id, action='upsert')
        gap_id = gap_row.id
        gap_row.delete()
        higher_row = SearchIndexChangeLog.objects.create(college_id=col.id, action='upsert')
        self.assertLess(gap_id, higher_row.id)

        temp_docs = {}
        live_docs = {col.id: {'id': col.id, 'name': 'Old'}}
        tasks_status = {}
        deleted_indexes = []

        class _FakeIndex:
            def __init__(self, uid, store):
                self.uid = uid
                self.store = store

            def add_documents(self, docs):
                for d in docs:
                    self.store[d['id']] = d
                tid = len(tasks_status) + 1
                tasks_status[tid] = {'status': 'succeeded', 'store': self.uid}
                return {'taskUid': tid}

            def delete_document(self, doc_id):
                self.store.pop(int(doc_id), None)
                tid = len(tasks_status) + 1
                tasks_status[tid] = {'status': 'succeeded', 'store': self.uid}
                return {'taskUid': tid}

            def update_settings(self, s):
                tid = len(tasks_status) + 1
                tasks_status[tid] = {'status': 'succeeded'}
                return {'taskUid': tid}

        fake_client = MagicMock()
        fake_client.is_healthy.return_value = True
        fake_client.create_index.side_effect = lambda uid, opts=None: {'taskUid': 900}
        tasks_status[900] = {'status': 'succeeded'}
        index_name = get_colleges_index_uid()
        stale_index = f'{index_name}_v_stale_old'
        unrelated_index = 'other_catalog_v_stale'
        fake_client.get_index.side_effect = lambda uid: _FakeIndex(uid, live_docs if uid == index_name else temp_docs)
        fake_client.get_indexes.side_effect = lambda: {
            'results': [{'uid': index_name}, {'uid': stale_index}, {'uid': unrelated_index}]
        }
        fake_client.delete_index.side_effect = lambda uid: deleted_indexes.append(uid)

        def _swap(payload):
            nonlocal live_docs, temp_docs
            tid = 777
            tasks_status[tid] = {'status': 'succeeded'}
            live_docs, temp_docs = temp_docs, live_docs
            return {'taskUid': tid}

        def _wait(uid, timeout_in_ms=None):
            if uid == 777:
                # Slow swap > 1s verifying renewable lock keeps ownership alive
                time.sleep(1.3)
            return tasks_status.get(uid, {'status': 'succeeded'})

        fake_client.swap_indexes.side_effect = _swap
        fake_client.wait_for_task.side_effect = _wait
        fake_client.get_task.side_effect = lambda uid: tasks_status.get(uid, {'status': 'succeeded'})

        # Insert lower-ID out-of-order row + Course mutation + Delete inside before_swap hook
        def before_swap_hook(job_obj, temp_idx):
            # Lower ID < higher_row.id committed after Step 1 snapshot!
            with connection.cursor() as cur:
                cur.execute(
                    "INSERT INTO cms_searchindexchangelog (id, college_id, action, created_at) VALUES (%s, %s, %s, %s)",
                    [gap_id, col.id, 'upsert', timezone.now()],
                )
            col2 = College.objects.create(name='Concurrent Added', city='Pune', state='Maharashtra', status='completed', university=uni)
            record_search_mutation([col2.id], action='upsert')

        job = SearchReindexJob.objects.create(status='queued', trigger_source='studio', index_name=index_name)
        with patch('colleges.search_service._get_redis', return_value=fake_redis), \
             patch('colleges.search_service.get_meilisearch_client', return_value=fake_client), \
             patch('colleges.search_service.MEILI_SWAP_LOCK_TTL_SECONDS', 1):
            summary = rebuild_colleges_index(job.id, on_before_swap_hook=before_swap_hook)

        self.assertEqual(summary['status'], 'succeeded')
        self.assertIn(col.id, live_docs)
        self.assertTrue(any(d.get('name') == 'Concurrent Added' for d in live_docs.values()))
        self.assertIn(stale_index, deleted_indexes)
        self.assertNotIn(unrelated_index, deleted_indexes)

        # Verify shared write lock blocks a concurrent writer cleanly when held by swap
        with patch('colleges.search_service._get_redis', return_value=fake_redis):
            with acquire_meili_write_swap_lock(wait_timeout=1.0):
                with self.assertRaises(MeiliLockTimeoutError):
                    with acquire_meili_write_swap_lock(wait_timeout=0.3):
                        pass

        # Lost swap confirmation preserves BOTH indexes until reconcile_stale_search_reindex_jobs verifies get_task
        deleted_indexes.clear()
        job_lost = SearchReindexJob.objects.create(status='queued', trigger_source='studio', index_name=index_name)
        fake_client.wait_for_task.side_effect = lambda uid, timeout_in_ms=None: (
            (_ for _ in ()).throw(TimeoutError('confirm lost')) if uid == 777 else {'status': 'succeeded'}
        )
        with patch('colleges.search_service._get_redis', return_value=fake_redis), \
             patch('colleges.search_service.get_meilisearch_client', return_value=fake_client):
            with self.assertRaises(TimeoutError):
                rebuild_colleges_index(job_lost.id)

        job_lost.refresh_from_db()
        self.assertEqual(job_lost.status, SearchReindexJob.STATUS_SWAPPING)
        self.assertEqual(job_lost.swap_task_uid, 777)
        self.assertEqual(deleted_indexes, [])  # BOTH indexes preserved!

        # When Meilisearch reports swap_task_uid succeeded, reconcile completes job & cleans old stale indexes
        with patch('colleges.search_service._get_redis', return_value=fake_redis), \
             patch('colleges.search_service.get_meilisearch_client', return_value=fake_client):
            reconciled = reconcile_stale_search_reindex_jobs()
        self.assertEqual(reconciled, 1)
        job_lost.refresh_from_db()
        self.assertEqual(job_lost.status, SearchReindexJob.STATUS_SUCCEEDED)

        # Broker dispatch failure on Studio POST /reindex/ marks job failed & returns 503
        pub_client = self._auth_client(self.publisher)
        with patch('colleges.search_service._get_redis', return_value=fake_redis), \
             patch('cms.views_phase5.run_meilisearch_reindex_job.delay', side_effect=RuntimeError('redis down')):
            resp = pub_client.post('/api/cms/studio/integrations/meilisearch/reindex/', {}, format='json')
        self.assertEqual(resp.status_code, 503)
        self.assertEqual(resp.data['job']['status'], 'failed')
        self.assertFalse(fake_redis.get('meili:rebuild:colleges:lock'))

    @override_settings(CMS_NEXT_REVALIDATE_URL='http://127.0.0.1:3000/api/cms/revalidate', CMS_REVALIDATE_SECRET='test-sec')
    def test_seo_lifecycle_invalidation_and_207_partial_failure(self):
        seo_client = self._auth_client(self.seo_user)

        with patch('cms.views_phase4.schedule_outbox_delivery', return_value='async'):
            # 1. Publish on create
            res_create = seo_client.post(
                '/api/cms/studio/seo/pages/',
                {'slug': 'best-btech-karnataka', 'title': 'Best BTech', 'status': 'PUBLISHED'},
                format='json',
            )
            self.assertEqual(res_create.status_code, 201)
            page_id = res_create.data['id']
            ev1 = DeliveryOutboxEvent.objects.filter(event_type=DeliveryOutboxEvent.EVENT_NEXT_REVALIDATE).first()
            self.assertEqual(ev1.payload['paths'], ['/explore/best-btech-karnataka', '/sitemap.xml'])

            # 2. Rename slug while published -> creates 301 RedirectRule & invalidates old + new + sitemap
            res_rename = seo_client.patch(
                f'/api/cms/studio/seo/pages/{page_id}/',
                {'slug': 'top-btech-karnataka'},
                format='json',
            )
            self.assertEqual(res_rename.status_code, 200)
            self.assertTrue(
                RedirectRule.objects.filter(
                    source_path='/explore/best-btech-karnataka',
                    target_path='/explore/top-btech-karnataka',
                    status_code=301,
                ).exists()
            )
            ev2 = DeliveryOutboxEvent.objects.filter(event_type=DeliveryOutboxEvent.EVENT_NEXT_REVALIDATE).order_by('-id').first()
            self.assertEqual(
                ev2.payload['paths'],
                ['/explore/best-btech-karnataka', '/explore/top-btech-karnataka', '/sitemap.xml'],
            )

            # 3. Delete published page -> invalidates removed URL + sitemap
            res_del = seo_client.delete(f'/api/cms/studio/seo/pages/{page_id}/')
            self.assertEqual(res_del.status_code, 204)
            ev3 = DeliveryOutboxEvent.objects.filter(event_type=DeliveryOutboxEvent.EVENT_NEXT_REVALIDATE).order_by('-id').first()
            self.assertEqual(ev3.payload['paths'], ['/explore/top-btech-karnataka', '/sitemap.xml'])

        # 4. Mixed valid/invalid HTTP 207 response from Next.js fails outbox event cleanly
        ev_mixed = DeliveryOutboxEvent.objects.create(
            event_type=DeliveryOutboxEvent.EVENT_NEXT_REVALIDATE,
            dedupe_key='p5-mixed-207',
            payload={'paths': ['/courses/101', '/studio/seo']},
            status=DeliveryOutboxEvent.STATUS_PENDING,
            next_retry_at=timezone.now(),
        )
        with patch('requests.post', return_value=_FakeResponse(207, {'partial': True, 'revalidated_paths': ['/courses/101'], 'rejected_paths': ['/studio/seo']})):
            out = deliver_outbox_event_detailed(ev_mixed.id)
        self.assertEqual(out['outcome'], 'failed')
        ev_mixed.refresh_from_db()
        self.assertEqual(ev_mixed.status, DeliveryOutboxEvent.STATUS_FAILED)
        self.assertIn('/studio/seo', ev_mixed.last_error)
