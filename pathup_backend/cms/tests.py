import io
import json
import tempfile
import time
from datetime import timedelta
from PIL import Image
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from colleges.models import College, Course, Degree, Specialization, Stream
from cms.mfa import _totp_at, encrypt_totp_secret, generate_totp_secret
from cms.models import (
    ArticleRevision,
    ClaimEvidence,
    ContentCategory,
    ContentTag,
    EditorialArticle,
    EditorialAsset,
    EditorialAuditLog,
    PreviewGrant,
    SlugRedirect,
    UserSecurityProfile,
)
from cms.permissions import (
    ROLE_AUTHOR,
    ROLE_CMS_ADMIN,
    ROLE_FACT_REVIEWER,
    ROLE_PUBLISHER,
    ensure_cms_groups,
)
from cms.tasks import publish_scheduled_articles

User = get_user_model()


def _make_png_upload(name='test.png', color=(31, 61, 43)):
    buf = io.BytesIO()
    img = Image.new('RGB', (120, 80), color=color)
    img.save(buf, format='PNG')
    buf.seek(0)
    return SimpleUploadedFile(name, buf.read(), content_type='image/png')


class PathUpCMSWorkflowAndSecurityTests(TestCase):
    def setUp(self):
        self._temp_media = tempfile.TemporaryDirectory()
        self._settings_override = override_settings(
            MEDIA_ROOT=self._temp_media.name,
            CMS_ENFORCE_PRIVILEGED_MFA=True,
            CACHES={
                'default': {
                    'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
                    'LOCATION': 'cms-test-cache',
                }
            },
        )
        self._settings_override.enable()
        from django.core.cache import cache
        cache.clear()
        self.addCleanup(cache.clear)
        self.addCleanup(self._settings_override.disable)
        self.addCleanup(self._temp_media.cleanup)

        self.groups = ensure_cms_groups()
        self.password = 'TestPass#2026!'

        self.author = User.objects.create_user(username='cms_author', password=self.password, is_staff=True)
        self.author.groups.add(self.groups[ROLE_AUTHOR])

        self.reviewer = User.objects.create_user(username='cms_reviewer', password=self.password, is_staff=True)
        self.reviewer.groups.add(self.groups[ROLE_FACT_REVIEWER])

        self.publisher = User.objects.create_user(username='cms_publisher', password=self.password, is_staff=True)
        self.publisher.groups.add(self.groups[ROLE_PUBLISHER])

        self.cms_admin = User.objects.create_user(username='cms_admin', password=self.password, is_staff=True)
        self.cms_admin.groups.add(self.groups[ROLE_CMS_ADMIN])

        self._user_totp_secrets = {}
        for priv_user in (self.reviewer, self.publisher, self.cms_admin):
            sec = generate_totp_secret()
            UserSecurityProfile.objects.create(
                user=priv_user,
                mfa_enabled=True,
                totp_secret_encrypted=encrypt_totp_secret(sec),
                mfa_enrolled_at=timezone.now(),
            )
            self._user_totp_secrets[priv_user.username] = sec

        self.non_cms_user = User.objects.create_user(username='plain_user', password=self.password, is_staff=False)

        self.category = ContentCategory.objects.create(name='Courses', slug='courses')
        self.stream = Stream.objects.create(name='Engineering')
        self.spec = Specialization.objects.create(name='Computer Science', stream=self.stream)
        self.degree = Degree.objects.create(name='B.Tech')
        self.course = Course.objects.create(degree=self.degree, specialization=self.spec, duration_years=4.0)
        self.college = College.objects.create(
            name='College of Engineering Trivandrum',
            city='Thiruvananthapuram',
            state='Kerala',
            ownership_type='Government',
            status='completed',
        )

    def _login(self, username):
        client = APIClient()
        payload = {'username': username, 'password': self.password}
        if username in self._user_totp_secrets:
            payload['totp_code'] = _totp_at(self._user_totp_secrets[username], int(time.time()) // 30)
        res = client.post('/api/cms/auth/login/', payload, format='json')
        self.assertEqual(res.status_code, 200, res.content)
        data = res.json()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {data['access']}")
        return client, data

    def test_auth_access_control_refresh_and_logout_revocation(self):
        anon_client = APIClient()
        self.assertEqual(anon_client.get('/api/cms/studio/dashboard/').status_code, 401)

        # Non-CMS user cannot sign in to Studio
        res_plain = anon_client.post(
            '/api/cms/auth/login/',
            {'username': 'plain_user', 'password': self.password},
            format='json',
        )
        self.assertEqual(res_plain.status_code, 403)

        client, tokens = self._login('cms_author')
        me_res = client.get('/api/cms/auth/me/')
        self.assertEqual(me_res.status_code, 200)
        self.assertEqual(me_res.json()['user']['roles'], ['content_writer'])

        # Refresh token rotation
        refresh_res = anon_client.post('/api/cms/auth/refresh/', {'refresh': tokens['refresh']}, format='json')
        self.assertEqual(refresh_res.status_code, 200)
        new_access = refresh_res.json()['access']

        # Logout revokes access token
        auth_client = APIClient()
        auth_client.credentials(HTTP_AUTHORIZATION=f"Bearer {new_access}")
        self.assertEqual(auth_client.post('/api/cms/auth/logout/', {}, format='json').status_code, 200)
        self.assertEqual(auth_client.get('/api/cms/auth/me/').status_code, 401)

    def test_end_to_end_revision_workflow_separation_redirects_preview_and_rollback(self):
        author_client, _ = self._login('cms_author')
        reviewer_client, _ = self._login('cms_reviewer')
        publisher_client, _ = self._login('cms_publisher')
        public_client = APIClient()

        slug_a = 'best-courses-after-12th-science'
        slug_b = 'science-course-options-after-12th'

        # 1. Author creates v1 article with Core college reference
        create_res = author_client.post(
            '/api/cms/studio/articles/',
            {
                'title': 'Best Courses After 12th Science',
                'slug': slug_a,
                'description': 'Verified science stream pathways in India.',
                'category_id': self.category.id,
                'related_college_ids': [self.college.id],
                'related_course_ids': [self.course.id],
                'body_blocks': [
                    {'type': 'section_heading', 'level': 2, 'text': 'Emerging Interdisciplinary Careers'},
                    {
                        'type': 'paragraph',
                        'text': 'Biotechnology, Bioinformatics, Environmental Science, and Forensic Science are strong options.',
                    },
                    {'type': 'college_embed', 'college_id': self.college.id, 'note': 'Top Kerala govt college'},
                ],
                'faqs': [{'question': 'Can PCM students apply?', 'answer': 'Check university rules.'}],
            },
            format='json',
        )
        self.assertEqual(create_res.status_code, 201, create_res.content)
        article_id = create_res.json()['id']
        rev1_id = create_res.json()['working_revision']['id']

        # Author cannot approve or publish directly
        self.assertEqual(
            author_client.post(f'/api/cms/studio/articles/{article_id}/revisions/{rev1_id}/submit/').status_code,
            200,
        )
        self.assertEqual(
            author_client.post(f'/api/cms/studio/articles/{article_id}/revisions/{rev1_id}/approve/').status_code,
            403,
        )

        # Reviewer approves v1; Publisher publishes v1 (with idempotency key)
        self.assertEqual(
            reviewer_client.post(f'/api/cms/studio/articles/{article_id}/revisions/{rev1_id}/approve/').status_code,
            200,
        )
        pub_res = publisher_client.post(
            f'/api/cms/studio/articles/{article_id}/publish/',
            {'revision_id': rev1_id, 'action_id': 'pub-v1-key'},
            format='json',
        )
        self.assertEqual(pub_res.status_code, 200, pub_res.content)
        # Idempotent retry succeeds identically
        pub_retry = publisher_client.post(
            f'/api/cms/studio/articles/{article_id}/publish/',
            {'revision_id': rev1_id, 'action_id': 'pub-v1-key'},
            format='json',
        )
        self.assertEqual(pub_retry.status_code, 200)

        # Public URL A serves v1; B is 404
        self.assertEqual(public_client.get(f'/api/cms/public/articles/{slug_a}/').json()['revision_number'], 1)
        self.assertEqual(public_client.get(f'/api/cms/public/articles/{slug_b}/').status_code, 404)

        # 2. Author starts v2 working draft proposing slug B & adds claim
        rev2_res = author_client.post(f'/api/cms/studio/articles/{article_id}/revisions/', {}, format='json')
        self.assertEqual(rev2_res.status_code, 201)
        rev2_id = rev2_res.json()['id']

        # Optimistic concurrency test: save v2 with draft_version=1 -> version becomes 2
        save_res = author_client.patch(
            f'/api/cms/studio/articles/{article_id}/revisions/{rev2_id}/',
            {
                'expected_draft_version': 1,
                'title': 'Science Course Options After 12th',
                'proposed_slug': slug_b,
                'body_blocks': [
                    {'type': 'section_heading', 'level': 2, 'text': 'Emerging Interdisciplinary Careers'},
                    {'type': 'paragraph', 'text': 'All four fields share identical entry requirements.'},
                ],
            },
            format='json',
        )
        self.assertEqual(save_res.status_code, 200)
        self.assertEqual(save_res.json()['draft_version'], 2)

        # Stale concurrent save with draft_version=1 gets 409 Conflict
        conflict_res = author_client.patch(
            f'/api/cms/studio/articles/{article_id}/revisions/{rev2_id}/',
            {'expected_draft_version': 1, 'title': 'Conflicting Overwrite'},
            format='json',
        )
        self.assertEqual(conflict_res.status_code, 409)
        self.assertEqual(conflict_res.json()['details']['server_draft_version'], 2)

        # Add unverified consequential claim on v2
        claim_res = author_client.post(
            f'/api/cms/studio/revisions/{rev2_id}/claims/',
            {
                'claim_category': 'eligibility',
                'claim_statement': 'Entry requirements vary by programme.',
                'source_url': 'https://cee.kerala.gov.in/',
                'source_type': 'official_govt',
                'applicable_year': '2026-27',
            },
            format='json',
        )
        self.assertEqual(claim_res.status_code, 201)

        # Submit v2; Reviewer rejects v2 with mandatory reason -> creates v3 working draft
        self.assertEqual(
            author_client.post(f'/api/cms/studio/articles/{article_id}/revisions/{rev2_id}/submit/').status_code,
            200,
        )
        rej_res = reviewer_client.post(
            f'/api/cms/studio/articles/{article_id}/revisions/{rev2_id}/request-changes/',
            {'note': 'One prospectus cannot support identical requirements across four fields.'},
            format='json',
        )
        self.assertEqual(rej_res.status_code, 200)
        rev3 = rej_res.json()['next_working_revision']
        rev3_id = rev3['id']

        # Public STILL serves v1 at A and 404 at B
        self.assertEqual(public_client.get(f'/api/cms/public/articles/{slug_a}/').json()['revision_number'], 1)
        self.assertEqual(public_client.get(f'/api/cms/public/articles/{slug_b}/').status_code, 404)

        # 3. Author corrects v3, submits, Reviewer cannot approve until claim verified
        self.assertEqual(
            author_client.patch(
                f'/api/cms/studio/articles/{article_id}/revisions/{rev3_id}/',
                {
                    'expected_draft_version': rev3['draft_version'],
                    'body_blocks': [
                        {'type': 'section_heading', 'level': 2, 'text': 'Emerging Interdisciplinary Careers'},
                        {'type': 'paragraph', 'text': 'Check the current prospectus for the programme you plan to apply to.'},
                    ],
                },
                format='json',
            ).status_code,
            200,
        )
        self.assertEqual(
            author_client.post(f'/api/cms/studio/articles/{article_id}/revisions/{rev3_id}/submit/').status_code,
            200,
        )
        unverified_approve = reviewer_client.post(
            f'/api/cms/studio/articles/{article_id}/revisions/{rev3_id}/approve/'
        )
        self.assertEqual(unverified_approve.status_code, 400)

        # Reviewer verifies claim on v3, then approves v3
        rev3_claim_id = rev3['claims'][0]['id']
        self.assertEqual(
            reviewer_client.post(
                f'/api/cms/studio/claims/{rev3_claim_id}/verify/',
                {'decision': 'verified', 'note': 'Checked official prospectus'},
                format='json',
            ).status_code,
            200,
        )
        self.assertEqual(
            reviewer_client.post(f'/api/cms/studio/articles/{article_id}/revisions/{rev3_id}/approve/').status_code,
            200,
        )

        # Preview v3 privately before publish
        prev_grant = publisher_client.post(
            f'/api/cms/studio/articles/{article_id}/revisions/{rev3_id}/preview/',
            {'ttl_minutes': 30},
            format='json',
        )
        self.assertEqual(prev_grant.status_code, 201)
        token = prev_grant.json()['token']
        prev_resp = public_client.get(f'/api/cms/preview/{token}/')
        self.assertEqual(prev_resp.status_code, 200)
        self.assertIn('private', prev_resp['Cache-Control'])
        self.assertEqual(prev_resp.json()['revision_number'], 3)
        self.assertTrue(prev_resp.json()['is_preview'])

        # Revoking grant immediately blocks preview
        grant_id = prev_grant.json()['grant_id']
        self.assertEqual(
            publisher_client.post(f'/api/cms/studio/preview-grants/{grant_id}/revoke/').status_code,
            200,
        )
        self.assertEqual(public_client.get(f'/api/cms/preview/{token}/').status_code, 404)

        # 4. Publisher publishes v3 (promoting rename A -> B)
        with self.captureOnCommitCallbacks(execute=True):
            pub_v3 = publisher_client.post(
                f'/api/cms/studio/articles/{article_id}/publish/',
                {'revision_id': rev3_id},
                format='json',
            )
        self.assertEqual(pub_v3.status_code, 200)
        self.assertEqual(pub_v3.json()['slug'], slug_b)

        # B serves v3; A returns 301 redirect indicator to B; sitemap lists B
        res_b = public_client.get(f'/api/cms/public/articles/{slug_b}/')
        self.assertEqual(res_b.status_code, 200)
        self.assertEqual(res_b.json()['revision_number'], 3)
        self.assertEqual(len(res_b.json()['verified_claims']), 1)

        res_a = public_client.get(f'/api/cms/public/articles/{slug_a}/')
        self.assertEqual(res_a.status_code, 200)
        self.assertTrue(res_a.json()['redirect'])
        self.assertEqual(res_a.json()['target_slug'], slug_b)

        sitemap_slugs = [s['slug'] for s in public_client.get('/api/cms/public/sitemap/').json()['results']]
        self.assertIn(slug_b, sitemap_slugs)
        self.assertNotIn(slug_a, sitemap_slugs)

        # 5. Rollback content to v1: preserves slug B and A->B redirect while restoring v1 payload
        with self.captureOnCommitCallbacks(execute=True):
            rb_res = publisher_client.post(
                f'/api/cms/studio/articles/{article_id}/rollback/',
                {'revision_id': rev1_id, 'reason': 'Layout regression on v3'},
                format='json',
            )
        self.assertEqual(rb_res.status_code, 200)
        res_b_after = public_client.get(f'/api/cms/public/articles/{slug_b}/').json()
        self.assertEqual(res_b_after['revision_number'], 1)
        self.assertEqual(res_b_after['title'], 'Best Courses After 12th Science')
        self.assertTrue(SlugRedirect.objects.filter(old_slug=slug_a, article_id=article_id).exists())

        # 6. Withdrawing linked college gracefully marks reference unavailable without 500/broken link
        self.college.status = 'draft'
        self.college.save(update_fields=['status'])
        from cms.services import bump_public_cms_cache_version
        bump_public_cms_cache_version()
        res_after_withdraw = public_client.get(f'/api/cms/public/articles/{slug_b}/').json()
        self.assertFalse(res_after_withdraw['related_colleges'][0]['available'])
        self.assertIsNone(res_after_withdraw['related_colleges'][0]['slug'])

        # 7. Archiving article returns 410 Gone and removes from sitemap
        with self.captureOnCommitCallbacks(execute=True):
            arch_res = publisher_client.post(
                f'/api/cms/studio/articles/{article_id}/archive/',
                {'reason': 'Superseded for next academic cycle'},
                format='json',
            )
        self.assertEqual(arch_res.status_code, 200)
        self.assertEqual(public_client.get(f'/api/cms/public/articles/{slug_b}/').status_code, 410)
        sitemap_after_archive = [s['slug'] for s in public_client.get('/api/cms/public/sitemap/').json()['results']]
        self.assertNotIn(slug_b, sitemap_after_archive)

    def test_separation_of_duties_and_admin_override(self):
        admin_client, _ = self._login('cms_admin')
        res = admin_client.post(
            '/api/cms/studio/articles/',
            {
                'title': 'Admin Draft',
                'slug': 'admin-draft-test',
                'description': 'Testing emergency override.',
                'body_blocks': [{'type': 'paragraph', 'text': 'Verified policy note.'}],
            },
            format='json',
        )
        article_id = res.json()['id']
        rev_id = res.json()['working_revision']['id']
        self.assertEqual(
            admin_client.post(f'/api/cms/studio/articles/{article_id}/revisions/{rev_id}/submit/').status_code,
            200,
        )
        # Self-approval blocked without explicit override_reason
        self.assertEqual(
            admin_client.post(f'/api/cms/studio/articles/{article_id}/revisions/{rev_id}/approve/').status_code,
            403,
        )
        # Allowed with explicit override_reason and logged in audit trail
        ok_res = admin_client.post(
            f'/api/cms/studio/articles/{article_id}/revisions/{rev_id}/approve/',
            {'override_reason': 'On-call urgent exam deadline notice'},
            format='json',
        )
        self.assertEqual(ok_res.status_code, 200)
        self.assertTrue(
            EditorialAuditLog.objects.filter(
                article_id=article_id,
                action='approve_revision',
                metadata__override_reason='On-call urgent exam deadline notice',
            ).exists()
        )

    def test_media_upload_validation_and_expired_rights_gate(self):
        author_client, _ = self._login('cms_author')
        reviewer_client, _ = self._login('cms_reviewer')

        # Reject fake SVG disguised as .png
        bad_file = SimpleUploadedFile('evil.png', b'<svg><script>alert(1)</script></svg>', content_type='image/png')
        bad_res = author_client.post(
            '/api/cms/studio/assets/',
            {'title': 'Bad Upload', 'alt_text': 'Evil SVG', 'file': bad_file},
            format='multipart',
        )
        self.assertEqual(bad_res.status_code, 400)

        # Valid PNG converts cleanly to WebP
        good_res = author_client.post(
            '/api/cms/studio/assets/',
            {'title': 'Valid Banner', 'alt_text': 'Campus Banner', 'file': _make_png_upload()},
            format='multipart',
        )
        self.assertEqual(good_res.status_code, 201, good_res.content)
        self.assertEqual(good_res.json()['mime_type'], 'image/webp')

        # Expired rights asset blocks approval
        expired_asset = EditorialAsset.objects.create(
            title='Expired Asset',
            external_url='https://images.unsplash.com/photo-1523240795612-9a054b0db644',
            alt_text='Expired photo',
            status='cleared',
            rights_expires_at=timezone.now() - timedelta(days=1),
        )
        art_res = author_client.post(
            '/api/cms/studio/articles/',
            {
                'title': 'Asset Gate Article',
                'slug': 'asset-gate-article',
                'description': 'Testing expired asset block.',
                'featured_asset_id': expired_asset.id,
                'body_blocks': [{'type': 'paragraph', 'text': 'Content body.'}],
            },
            format='json',
        )
        article_id = art_res.json()['id']
        rev_id = art_res.json()['working_revision']['id']
        sub_res = author_client.post(f'/api/cms/studio/articles/{article_id}/revisions/{rev_id}/submit/')
        self.assertEqual(sub_res.status_code, 400)

        # Once rights are extended, submit + approve works
        expired_asset.rights_expires_at = timezone.now() + timedelta(days=30)
        expired_asset.save()
        self.assertEqual(
            author_client.post(f'/api/cms/studio/articles/{article_id}/revisions/{rev_id}/submit/').status_code,
            200,
        )
        self.assertEqual(
            reviewer_client.post(f'/api/cms/studio/articles/{article_id}/revisions/{rev_id}/approve/').status_code,
            200,
        )

    def test_scheduled_publication_and_legacy_guides_import(self):
        author_client, _ = self._login('cms_author')
        reviewer_client, _ = self._login('cms_reviewer')
        publisher_client, _ = self._login('cms_publisher')

        art_res = author_client.post(
            '/api/cms/studio/articles/',
            {
                'title': 'Scheduled Admissions Update',
                'slug': 'scheduled-admissions-update',
                'description': 'Will publish automatically.',
                'body_blocks': [{'type': 'paragraph', 'text': 'Scheduled content.'}],
            },
            format='json',
        )
        art_id = art_res.json()['id']
        rev_id = art_res.json()['working_revision']['id']
        author_client.post(f'/api/cms/studio/articles/{art_id}/revisions/{rev_id}/submit/')
        reviewer_client.post(f'/api/cms/studio/articles/{art_id}/revisions/{rev_id}/approve/')

        future = (timezone.now() + timedelta(hours=2)).isoformat()
        sched_res = publisher_client.post(
            f'/api/cms/studio/articles/{art_id}/schedule/',
            {'revision_id': rev_id, 'publish_at': future, 'timezone': 'Asia/Kolkata'},
            format='json',
        )
        self.assertEqual(sched_res.status_code, 200)
        self.assertEqual(sched_res.json()['status'], 'SCHEDULED')

        # Backdate scheduled_publish_at and execute Celery Beat task
        EditorialArticle.objects.filter(pk=art_id).update(scheduled_publish_at=timezone.now() - timedelta(minutes=1))
        result = publish_scheduled_articles()
        self.assertIn('Published 1', result)
        art = EditorialArticle.objects.get(pk=art_id)
        self.assertEqual(art.status, 'PUBLISHED')
        self.assertEqual(art.published_revision_id, rev_id)

        # Legacy guides importer imports all 4 guides cleanly and idempotently
        call_command('import_legacy_guides')
        self.assertEqual(
            EditorialArticle.objects.filter(slug='bsc-nursing-vs-gnm', status='PUBLISHED').count(),
            1,
        )
        # Running twice does not duplicate
        call_command('import_legacy_guides')
        self.assertEqual(
            EditorialArticle.objects.filter(slug='bsc-nursing-vs-gnm').count(),
            1,
        )

    def test_block_validation_rejects_unsafe_urls_and_invalid_blocks(self):
        author_client, _ = self._login('cms_author')
        res = author_client.post(
            '/api/cms/studio/articles/',
            {
                'title': 'XSS Test',
                'slug': 'xss-test-blocks',
                'description': 'Test invalid block URL.',
                'body_blocks': [
                    {'type': 'image', 'url': 'javascript:alert(1)', 'alt': 'Bad'},
                ],
            },
            format='json',
        )
        self.assertEqual(res.status_code, 400)

    def test_taxonomy_tag_merge_revision_diff_and_role_audit(self):
        admin_client, _ = self._login('cms_admin')
        author_client, _ = self._login('cms_author')

        t1 = ContentTag.objects.create(name='KEAM 2026', slug='keam-2026')
        t2 = ContentTag.objects.create(name='KEAM', slug='keam')

        art = author_client.post(
            '/api/cms/studio/articles/',
            {
                'title': 'KEAM Counseling Guide',
                'slug': 'keam-counseling-guide',
                'description': 'Step-by-step KEAM guide.',
                'tag_ids': [t1.id],
                'body_blocks': [{'type': 'paragraph', 'text': 'Initial draft text.'}],
            },
            format='json',
        ).json()
        art_id = art['id']
        rev1_id = art['working_revision']['id']

        # Diff check against empty base
        diff_res = author_client.get(f'/api/cms/studio/articles/{art_id}/revisions/{rev1_id}/diff/')
        self.assertEqual(diff_res.status_code, 200)
        self.assertTrue(any('KEAM Counseling Guide' in line for line in diff_res.json()['diff_lines']))

        # Merge t1 -> t2
        merge_res = admin_client.post(
            f'/api/cms/studio/tags/{t1.id}/merge/',
            {'target_tag_id': t2.id},
            format='json',
        )
        self.assertEqual(merge_res.status_code, 200)
        t1.refresh_from_db()
        self.assertEqual(t1.merged_into_id, t2.id)

        # Assign publisher role to plain_user and confirm audit log
        role_res = admin_client.post(
            '/api/cms/studio/users/',
            {'user_id': self.non_cms_user.id, 'roles': ['publisher'], 'reason': 'Onboarded publisher'},
            format='json',
        )
        self.assertEqual(role_res.status_code, 200)
        self.assertEqual(role_res.json()['user']['roles'], ['publisher'])
        self.assertTrue(EditorialAuditLog.objects.filter(action='role_change', reason='Onboarded publisher').exists())
