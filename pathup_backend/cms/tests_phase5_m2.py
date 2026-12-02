import hashlib
import hmac
import json
import socket
from types import SimpleNamespace
from unittest.mock import patch

from cryptography.fernet import Fernet
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.db import connection
from django.test import TransactionTestCase, override_settings
from rest_framework.test import APIClient

from cms.models import (
    ArticleRevision,
    ContentCategory,
    DeliveryOutboxEvent,
    EditorialArticle,
    EditorialAuditLog,
    WebhookDelivery,
    WebhookDeliveryAttempt,
    WebhookEndpoint,
)
from cms.services import publish_article_revision
from cms.webhooks import PinnedIPHTTPAdapter
from colleges.catalog_apply import CoreCatalogApplyService
from colleges.models import College, University

User = get_user_model()


class _FakeHTTPResp:
    def __init__(self, status_code, text=''):
        self.status_code = status_code
        self.text = text


class Phase5Milestone2WebhookTests(TransactionTestCase):
    def setUp(self):
        for grp in ('CMS_SuperAdmin', 'CMS_Publisher', 'CMS_SEOManager', 'CMS_ContentWriter', 'CMS_Analyst'):
            Group.objects.get_or_create(name=grp)

        self.publisher = User.objects.create_user(username='m2_pub', password='x', is_staff=True)
        self.publisher.groups.add(Group.objects.get(name='CMS_Publisher'))

        self.writer = User.objects.create_user(username='m2_writer', password='x', is_staff=True)
        self.writer.groups.add(Group.objects.get(name='CMS_ContentWriter'))

        self.seo_user = User.objects.create_user(username='m2_seo', password='x', is_staff=True)
        self.seo_user.groups.add(Group.objects.get(name='CMS_SEOManager'))

    def _auth(self, user):
        c = APIClient()
        c.force_authenticate(user=user)
        return c

    def test_encryption_at_rest_key_rotation_secret_rotation_and_redaction(self):
        k_old = Fernet.generate_key().decode('utf-8')
        k_new = Fernet.generate_key().decode('utf-8')

        pub_client = self._auth(self.publisher)
        writer_client = self._auth(self.writer)

        # Unauthorized role blocked
        self.assertEqual(writer_client.get('/api/cms/studio/integrations/webhooks/').status_code, 403)
        self.assertEqual(
            writer_client.post(
                '/api/cms/studio/integrations/webhooks/',
                {'name': 'X', 'url': 'https://hooks.example.com/x', 'events': ['article.published']},
                format='json',
            ).status_code,
            403,
        )

        public_addr = [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', ('93.184.216.34', 443))]
        with override_settings(DEBUG=False, CMS_WEBHOOK_ENCRYPTION_KEYS=k_old), \
             patch('cms.webhooks.socket.getaddrinfo', return_value=public_addr):
            create_res = pub_client.post(
                '/api/cms/studio/integrations/webhooks/',
                {'name': 'Prod Hook', 'url': 'https://hooks.example.com/ingest', 'events': ['article.published']},
                format='json',
            )
        self.assertEqual(create_res.status_code, 201)
        ep_id = create_res.data['id']
        orig_secret = create_res.data['signing_secret']
        self.assertTrue(orig_secret.startswith('whsec_'))

        # Raw DB column must NOT contain plaintext secret
        with connection.cursor() as cur:
            cur.execute('SELECT encrypted_secret FROM cms_webhookendpoint WHERE id = %s', [ep_id])
            raw_db_val = cur.fetchone()[0]
        self.assertNotIn(orig_secret, raw_db_val)
        self.assertNotIn('whsec_', raw_db_val)

        # Ordinary GET and PATCH never expose signing_secret or encrypted_secret
        list_res = pub_client.get('/api/cms/studio/integrations/webhooks/')
        self.assertEqual(list_res.status_code, 200)
        ep_json = list_res.data['endpoints'][0]
        self.assertNotIn('signing_secret', ep_json)
        self.assertNotIn('encrypted_secret', ep_json)
        self.assertEqual(ep_json['secret_preview'], f"whsec_••••{orig_secret[-4:]}")

        # Rotate Fernet encryption key (K_old -> [K_new, K_old] -> command -> [K_new]) without changing signing secret!
        captured_sigs = []

        def fake_post(url, data=None, headers=None, **kw):
            captured_sigs.append((headers['X-PathUp-Signature'], data))
            return _FakeHTTPResp(200, 'bearer secret_token_abc123 ok')

        with override_settings(DEBUG=False, CMS_WEBHOOK_ENCRYPTION_KEYS=f"{k_new},{k_old}"), \
             patch('cms.webhooks.socket.getaddrinfo', return_value=public_addr), \
             patch('cms.webhooks.requests.Session.post', side_effect=fake_post):
            t1 = pub_client.post(f'/api/cms/studio/integrations/webhooks/{ep_id}/test/', {}, format='json')
            self.assertEqual(t1.status_code, 200)
            self.assertEqual(t1.data['status'], 'SUCCEEDED')
            # Response snippet redacted
            self.assertNotIn('secret_token_abc123', t1.data['attempt_logs'][0]['response_snippet'])
            self.assertIn('[REDACTED]', t1.data['attempt_logs'][0]['response_snippet'])
            call_command('rotate_webhook_encryption_keys')

        # After removing K_old completely, delivery still decrypts and signs with ORIGINAL signing secret!
        with override_settings(DEBUG=False, CMS_WEBHOOK_ENCRYPTION_KEYS=k_new), \
             patch('cms.webhooks.socket.getaddrinfo', return_value=public_addr), \
             patch('cms.webhooks.requests.Session.post', side_effect=fake_post):
            t2 = pub_client.post(f'/api/cms/studio/integrations/webhooks/{ep_id}/test/', {}, format='json')
            self.assertEqual(t2.status_code, 200)
            self.assertEqual(t2.data['status'], 'SUCCEEDED')

        self.assertEqual(len(captured_sigs), 2)
        for sig_hdr, raw_body in captured_sigs:
            parts = dict(item.split('=', 1) for item in sig_hdr.split(','))
            expected = hmac.new(
                orig_secret.encode('utf-8'),
                f"{parts['t']}.{raw_body}".encode('utf-8'),
                hashlib.sha256,
            ).hexdigest()
            self.assertEqual(parts['v1'], expected)

        # Rotate endpoint signing secret -> revealed once, not in audit logs
        with override_settings(DEBUG=False, CMS_WEBHOOK_ENCRYPTION_KEYS=k_new):
            rot_res = pub_client.post(f'/api/cms/studio/integrations/webhooks/{ep_id}/rotate-secret/', {}, format='json')
        self.assertEqual(rot_res.status_code, 200)
        new_secret = rot_res.data['signing_secret']
        self.assertNotEqual(new_secret, orig_secret)
        audit = EditorialAuditLog.objects.filter(action='webhook_secret_rotated').first()
        self.assertIsNotNone(audit)
        self.assertNotIn(new_secret, json.dumps(audit.metadata))
        self.assertNotIn(orig_secret, json.dumps(audit.metadata))

    def test_two_endpoint_partial_failure_per_destination_retry_and_real_publishes(self):
        k_dev = Fernet.generate_key().decode('utf-8')
        public_a = [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', ('93.184.216.10', 443))]
        public_b = [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', ('93.184.216.20', 443))]

        with override_settings(DEBUG=False, CMS_WEBHOOK_ENCRYPTION_KEYS=k_dev):
            from cms.webhooks import encrypt_webhook_secret, generate_webhook_secret
            sec_a = generate_webhook_secret()
            sec_b = generate_webhook_secret()
            ep_a = WebhookEndpoint.objects.create(
                name='Endpoint A',
                url='https://a.example.com/hook',
                events=['article.published', 'college.published', 'seo_page.published'],
                encrypted_secret=encrypt_webhook_secret(sec_a),
                secret_last4=sec_a[-4:],
                is_active=True,
                created_by=self.publisher,
            )
            ep_b = WebhookEndpoint.objects.create(
                name='Endpoint B',
                url='https://b.example.com/hook',
                events=['article.published'],
                encrypted_secret=encrypt_webhook_secret(sec_b),
                secret_last4=sec_b[-4:],
                is_active=True,
                created_by=self.publisher,
            )

        # Create approved article revision & publish via real publish_article_revision
        cat = ContentCategory.objects.create(name='Guides', slug='guides-m2')
        art = EditorialArticle.objects.create(slug='m2-webhook-guide', status='IN_REVIEW', owner=self.writer, category=cat)
        rev = ArticleRevision.objects.create(
            article=art,
            revision_number=1,
            title='M2 Webhook Article',
            description='Summary of webhook article publish testing.',
            proposed_slug='m2-webhook-guide',
            category=cat,
            seo_title='M2 Webhook SEO Title',
            seo_description='M2 Webhook SEO Description for search engines',
            canonical_path='/guides/m2-webhook-guide',
            body_blocks=[{'id': 'p1', 'type': 'paragraph', 'text': ' '.join(['Word'] * 35)}],
            workflow_status='APPROVED',
            created_by=self.writer,
        )
        art.working_revision = rev
        art.save(update_fields=['working_revision'])

        calls = []

        def side_effect_addr(host, port, **kw):
            return public_a if 'a.example.com' in host else public_b

        # First pass: A succeeds (200), B fails (500)
        def side_effect_post_first(url, data=None, headers=None, **kw):
            calls.append((url, headers['X-PathUp-Delivery']))
            if 'a.example.com' in url:
                return _FakeHTTPResp(200, 'ok-a')
            return _FakeHTTPResp(500, 'upstream error')

        with override_settings(DEBUG=False, CMS_WEBHOOK_ENCRYPTION_KEYS=k_dev), \
             patch('cms.webhooks.socket.getaddrinfo', side_effect=side_effect_addr), \
             patch('cms.webhooks.requests.Session.post', side_effect=side_effect_post_first), \
             patch('cms.tasks.process_delivery_outbox_batch.delay', side_effect=RuntimeError('sync-inline')):
            publish_article_revision(article_id=art.id, revision_id=rev.id, publisher=self.publisher)

        wd_a = WebhookDelivery.objects.get(endpoint=ep_a, event_name='article.published')
        wd_b = WebhookDelivery.objects.get(endpoint=ep_b, event_name='article.published')
        self.assertNotEqual(wd_a.delivery_id, wd_b.delivery_id)
        self.assertEqual(wd_a.status, DeliveryOutboxEvent.STATUS_SUCCEEDED)
        self.assertEqual(wd_a.attempts, 1)
        self.assertEqual(wd_b.status, DeliveryOutboxEvent.STATUS_FAILED)
        self.assertEqual(wd_b.attempts, 1)

        # Second pass: retry ONLY Endpoint B -> A must NOT be dialed again, B gets exact SAME delivery_id
        calls.clear()

        def side_effect_post_retry(url, data=None, headers=None, **kw):
            calls.append((url, headers['X-PathUp-Delivery']))
            return _FakeHTTPResp(200, 'ok-b')

        pub_client = self._auth(self.publisher)
        with override_settings(DEBUG=False, CMS_WEBHOOK_ENCRYPTION_KEYS=k_dev), \
             patch('cms.webhooks.socket.getaddrinfo', side_effect=side_effect_addr), \
             patch('cms.webhooks.requests.Session.post', side_effect=side_effect_post_retry), \
             patch('cms.tasks.process_delivery_outbox_batch.delay', side_effect=RuntimeError('sync-inline')):
            retry_res = pub_client.post(
                f'/api/cms/studio/integrations/webhooks/deliveries/{wd_b.delivery_id}/retry/',
                {},
                format='json',
            )
        self.assertEqual(retry_res.status_code, 202)
        self.assertEqual(calls, [('https://b.example.com/hook', str(wd_b.delivery_id))])
        wd_b.refresh_from_db()
        wd_a.refresh_from_db()
        self.assertEqual(wd_b.status, DeliveryOutboxEvent.STATUS_SUCCEEDED)
        self.assertEqual(wd_b.attempts, 2)
        self.assertEqual(wd_a.attempts, 1)
        self.assertEqual(WebhookDeliveryAttempt.objects.filter(delivery=wd_b).count(), 2)

        # Also verify SSRF blocks metadata IP + PinnedIPHTTPAdapter + 302 redirects fail
        adapter = PinnedIPHTTPAdapter(resolved_ip='93.184.216.10', original_host='a.example.com')
        conn_cls = adapter.poolmanager.pool_classes_by_scheme['https'].ConnectionCls
        pinned_conn = conn_cls(host='a.example.com', port=443)
        with patch('urllib3.connection.HTTPSConnection._new_conn', return_value=None):
            pinned_conn._new_conn()
        self.assertEqual(pinned_conn._dns_host, '93.184.216.10')

        with override_settings(DEBUG=False, CMS_WEBHOOK_ENCRYPTION_KEYS=k_dev), \
             patch('cms.webhooks.socket.getaddrinfo', return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('169.254.169.254', 443))]):
            bad_reg = pub_client.post(
                '/api/cms/studio/integrations/webhooks/',
                {'name': 'SSRF', 'url': 'https://rebind.example.com/h', 'events': ['college.published']},
                format='json',
            )
        self.assertEqual(bad_reg.status_code, 400)

        # 302 redirect response fails delivery (allow_redirects=False)
        with override_settings(DEBUG=False, CMS_WEBHOOK_ENCRYPTION_KEYS=k_dev), \
             patch('cms.webhooks.socket.getaddrinfo', return_value=public_a), \
             patch('cms.webhooks.requests.Session.post', return_value=_FakeHTTPResp(302, 'redirect')):
            redir_test = pub_client.post(f'/api/cms/studio/integrations/webhooks/{ep_a.id}/test/', {}, format='json')
        self.assertEqual(redir_test.status_code, 200)
        self.assertEqual(redir_test.data['status'], DeliveryOutboxEvent.STATUS_FAILED)
        self.assertIn('redirect', redir_test.data['last_error'].lower())

        # SEO Landing Page publish emits seo_page.published & College admin override emits college.published
        seo_client = self._auth(self.seo_user)
        with patch('cms.views_phase4.schedule_outbox_delivery', return_value='async'):
            seo_res = seo_client.post(
                '/api/cms/studio/seo/pages/',
                {'slug': 'm2-seo-hook', 'title': 'M2 SEO Hook', 'status': 'PUBLISHED'},
                format='json',
            )
        self.assertEqual(seo_res.status_code, 201)
        self.assertTrue(WebhookDelivery.objects.filter(endpoint=ep_a, event_name='seo_page.published').exists())

        uni = University.objects.create(name='M2 Uni')
        col = College.objects.create(name='M2 Hook College', city='Kochi', state='Kerala', status='completed', university=uni)
        superuser = User.objects.create_superuser(username='m2_super', password='x', email='s@example.com')
        with patch('cms.outbox.schedule_outbox_delivery', return_value='async'):
            CoreCatalogApplyService.apply_direct_admin_change(
                superuser, col, {'name': 'M2 Hook College Updated'}, 'Emergency hook publish verification test'
            )
        self.assertTrue(WebhookDelivery.objects.filter(endpoint=ep_a, event_name='college.published').exists())
