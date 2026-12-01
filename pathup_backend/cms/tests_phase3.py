import io
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch
from PIL import Image
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient, APITestCase

from cms.link_scanner import ssrf_safe_check_url
from cms.models import (
    ArticleRevision,
    AssetFileVersion,
    CoreVersionSnapshot,
    DataProposal,
    EditorialArticle,
    EditorialAsset,
    ImportBatchRecord,
    UserEditorialScope,
)
from cms.permissions import (
    ROLE_CONTENT_WRITER,
    ROLE_DATA_EDITOR,
    ROLE_DATA_REVIEWER,
    ROLE_PUBLISHER,
    ROLE_SUPER_ADMIN,
    ensure_cms_groups,
)
from cms.tasks import purge_unreferenced_asset_files
from colleges.importers import direct_seed_import, parse_import_rows
from colleges.models import (
    College,
    CollegeCourse,
    Course,
    CourseAlias,
    CoursePublicMapping,
    Degree,
    Specialization,
    Stream,
)

User = get_user_model()


def _make_png_bytes(color=(70, 88, 59)) -> bytes:
    buf = io.BytesIO()
    img = Image.new('RGB', (120, 80), color=color)
    img.save(buf, format='PNG')
    return buf.getvalue()


class Phase3CourseMediaBlocksAndImportTests(APITestCase):
    def setUp(self):
        self._override = override_settings(
            CMS_ENFORCE_PRIVILEGED_MFA=False,
            CACHES={
                'default': {
                    'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
                    'LOCATION': 'phase3-cms-cache',
                }
            },
        )
        self._override.enable()
        self.addCleanup(self._override.disable)

        self.groups = ensure_cms_groups()
        self.password = 'Phase3Pass!2026'

        self.global_editor = self._make_user('g_editor', [ROLE_DATA_EDITOR, ROLE_CONTENT_WRITER], all_states=True)
        self.kl_editor = self._make_user('kl_only', [ROLE_DATA_EDITOR], states=['Kerala'])
        self.reviewer = self._make_user('p3_rev', [ROLE_DATA_REVIEWER], all_states=True)
        self.publisher = self._make_user('p3_pub', [ROLE_PUBLISHER], all_states=True)
        self.superadmin = self._make_user('p3_admin', [ROLE_SUPER_ADMIN], all_states=True, is_superuser=True)

        self.stream_eng = Stream.objects.create(name='Engineering')
        self.deg_btech = Degree.objects.create(name='B.Tech')
        self.spec_cse = Specialization.objects.create(name='Computer Science', stream=self.stream_eng)
        self.spec_ec = Specialization.objects.create(name='Electronics', stream=self.stream_eng)

        self.course_cse = Course.objects.create(degree=self.deg_btech, specialization=self.spec_cse, duration_years=Decimal('4.0'))
        self.course_ec = Course.objects.create(degree=self.deg_btech, specialization=self.spec_ec, duration_years=Decimal('4.0'))
        CoursePublicMapping.objects.create(
            public_course_id=1,
            canonical_slug='btech-computer-science',
            primary_course=self.course_cse,
            display_name_override='B.Tech (Computer Science)',
            stream_slug='engineering',
        )

        self.kl_col_cse = College.objects.create(
            name='CET Trivandrum', city='Thiruvananthapuram', state='Kerala', status='completed'
        )
        self.kl_col_ec_only = College.objects.create(
            name='EC Only Kerala College', city='Kochi', state='Kerala', status='completed'
        )
        self.cc_cse = CollegeCourse.objects.create(
            college=self.kl_col_cse,
            course=self.course_cse,
            tuition_status='known',
            tuition_fee=Decimal('85000.00'),
            normalized_annual_tuition=Decimal('85000.00'),
        )
        self.cc_ec = CollegeCourse.objects.create(
            college=self.kl_col_ec_only,
            course=self.course_ec,
            tuition_status='known',
            tuition_fee=Decimal('75000.00'),
            normalized_annual_tuition=Decimal('75000.00'),
        )

    def _make_user(self, username, roles, *, states=None, all_states=False, is_superuser=False):
        u = User.objects.create_user(username=username, password=self.password, is_staff=True, is_superuser=is_superuser)
        for r in roles:
            u.groups.add(self.groups[r])
        UserEditorialScope.objects.update_or_create(
            user=u, defaults={'all_states': all_states, 'allowed_states': states or []}
        )
        return u

    def _client(self, username):
        c = APIClient()
        res = c.post('/api/cms/auth/login/', {'username': username, 'password': self.password}, format='json')
        self.assertEqual(res.status_code, 200, res.content)
        c.credentials(HTTP_AUTHORIZATION=f"Bearer {res.json()['access']}")
        return c

    def test_course_template_governance_alias_merge_and_course_state_accuracy(self):
        c_global = self._client('g_editor')
        c_kl = self._client('kl_only')
        c_rev = self._client('p3_rev')
        c_pub = self._client('p3_pub')
        anon = APIClient()

        # 1. Regional editor CANNOT edit global shared Course templates
        res_denied = c_kl.post(
            '/api/cms/studio/proposals/',
            {
                'target_type': 'course',
                'action': 'update',
                'proposed_payload': {'course_id': self.course_cse.id, 'overview_summary': 'Blocked edit'},
            },
            format='json',
        )
        self.assertEqual(res_denied.status_code, 403)

        # 2. Duplicate normalized check detects Aerospace / Aero Space style duplicates
        dup_deg = Degree.objects.create(name='B.E.')
        dup_crs = Course.objects.create(degree=dup_deg, specialization=self.spec_cse, slug='btech-computer-science-1')
        dup_check = c_global.get('/api/cms/studio/courses/duplicates/?degree=B.Tech&specialization=Computer%20Science')
        self.assertEqual(dup_check.status_code, 200)
        self.assertGreaterEqual(len(dup_check.json()['matches']), 1)

        # 3. Course detail exposes blast radius & public mappings
        detail = c_global.get(f'/api/cms/studio/courses/{self.course_cse.id}/').json()
        self.assertEqual(detail['blast_radius']['published_colleges_count'], 1)

        # 4. Propose update to shared Course, approve, publish -> Core version bumps v1 -> v2
        prop = c_global.post(
            '/api/cms/studio/proposals/',
            {
                'target_type': 'course',
                'action': 'update',
                'title': 'Update B.Tech CSE Eligibility',
                'proposed_payload': {
                    'course_id': self.course_cse.id,
                    'overview_summary': 'Canonical CS curriculum overview.',
                    'eligibility_summary': '10+2 with PCM >= 50%.',
                    'career_outcomes': ['Software Engineer', 'ML Engineer'],
                },
            },
            format='json',
        )
        self.assertEqual(prop.status_code, 201, prop.content)
        pid = prop.json()['id']
        self.assertEqual(c_global.post(f'/api/cms/studio/proposals/{pid}/submit/', {}, format='json').status_code, 200)
        self.assertEqual(c_rev.post(f'/api/cms/studio/proposals/{pid}/review/', {'decision': 'APPROVED'}, format='json').status_code, 200)
        pub_res = c_pub.post(f'/api/cms/studio/proposals/{pid}/publish/', {}, format='json')
        self.assertEqual(pub_res.status_code, 200, pub_res.content)

        self.course_cse.refresh_from_db()
        self.assertEqual(self.course_cse.version, 2)
        self.assertEqual(self.course_cse.overview_summary, 'Canonical CS curriculum overview.')

        # 5. Merge duplicate alias via governed DataProposal
        merge_prop = c_global.post(
            '/api/cms/studio/proposals/',
            {
                'target_type': 'course',
                'action': 'merge_alias',
                'proposed_payload': {'course_id': self.course_cse.id, 'duplicate_course_id': dup_crs.id},
            },
            format='json',
        ).json()
        c_global.post(f"/api/cms/studio/proposals/{merge_prop['id']}/submit/", {}, format='json')
        c_rev.post(f"/api/cms/studio/proposals/{merge_prop['id']}/review/", {'decision': 'APPROVED'}, format='json')
        self.assertEqual(c_pub.post(f"/api/cms/studio/proposals/{merge_prop['id']}/publish/", {}, format='json').status_code, 200)
        self.assertTrue(CourseAlias.objects.filter(duplicate_of=self.course_cse, alias_slug='btech-computer-science-1').exists())

        # 6. Public /api/seo/courses/1/ & /api/colleges/?public_course_id=1&state=Kerala return accurate course-only match
        seo_crs = anon.get('/api/seo/courses/1/')
        self.assertEqual(seo_crs.status_code, 200, seo_crs.content)
        self.assertEqual(seo_crs.json()['total_colleges'], 1)
        col_filter = anon.get('/api/colleges/?public_course_id=1&state=Kerala').json()
        self.assertEqual([c['id'] for c in col_filter['results']], [self.kl_col_cse.id])

    def test_staged_bulk_import_protects_live_verified_rows_and_csv_formula_safety(self):
        c_global = self._client('g_editor')

        csv_body = (
            "College Name,state,Location,degree,specialization,Total Seats,Tuition Fee,source_url\n"
            "CET Trivandrum,Kerala,Thiruvananthapuram,B.Tech,Computer Science,120,250000,https://cet.ac.in/fees\n"
            "=CMD|'/C calc'!A0,Kerala,Kochi,B.Tech,Computer Science,60,90000,https://example.edu/fees\n"
        ).encode('utf-8')
        upload = SimpleUploadedFile('kerala_fees.csv', csv_body, content_type='text/csv')

        # 1. Dry-run preview flags CET Trivandrum as protected live record
        prev = c_global.post('/api/cms/studio/imports/', {'file': upload, 'mode': 'preview'}, format='multipart')
        self.assertEqual(prev.status_code, 200, prev.content)
        self.assertGreaterEqual(prev.json()['protected_live_count'], 1)

        # 2. Stage mode creates DataProposals while keeping live fee = 85000 intact!
        upload2 = SimpleUploadedFile('kerala_fees.csv', csv_body, content_type='text/csv')
        staged = c_global.post(
            '/api/cms/studio/imports/',
            {'file': upload2, 'mode': 'stage', 'source_label': 'keam_2026'},
            format='multipart',
        )
        self.assertEqual(staged.status_code, 201, staged.content)
        self.assertEqual(staged.json()['staged_count'], 2)
        self.assertTrue(ImportBatchRecord.objects.filter(batch_id=staged.json()['batch_id']).exists())

        self.cc_cse.refresh_from_db()
        self.assertEqual(self.cc_cse.normalized_annual_tuition, Decimal('85000.00'))

        # 3. direct-seed is strictly blocked from overwriting live completed colleges
        rows = parse_import_rows(io.BytesIO(csv_body), filename='kerala_fees.csv')
        with self.assertRaises(ValidationError):
            direct_seed_import(rows, actor=self.superadmin, reason='Trying illegal live overwrite')

        # 4. Formula injection escaping verified in CSV export
        self.kl_col_cse.name = '=SUM(1,2)'
        self.kl_col_cse.save(update_fields=['name'])
        export_res = c_global.get('/api/cms/studio/courses/export/')
        self.assertEqual(export_res.status_code, 200)
        csv_out = export_res.content.decode('utf-8')
        self.assertIn("'=SUM(1,2)", csv_out)

    def test_v1_legacy_blocks_v2_16_blocks_and_pinned_media_versioning(self):
        c_writer = self._client('g_editor')
        c_rev = self._client('p3_rev')
        c_pub = self._client('p3_pub')
        anon = APIClient()

        # Upload asset v1
        img1 = SimpleUploadedFile('campus-v1.png', _make_png_bytes((40, 90, 50)), content_type='image/png')
        a_res = c_rev.post(
            '/api/cms/studio/assets/',
            {'title': 'CET Campus Photo', 'alt_text': 'CET Campus', 'folder': 'Campuses', 'status': 'cleared', 'file': img1},
            format='multipart',
        )
        self.assertEqual(a_res.status_code, 201, a_res.content)
        asset_id = a_res.json()['id']
        v1_url = a_res.json()['url']

        # Create article with legacy v1 blocks referencing the image & live college
        art_res = c_writer.post(
            '/api/cms/studio/articles/',
            {
                'title': 'Legacy V1 + Media Pinning Guide',
                'slug': 'legacy-v1-media-pin-guide',
                'description': 'Testing v1 compatibility and pinned AssetFileVersion safety.',
                'featured_asset_id': asset_id,
                'body_blocks': [
                    {'type': 'section_heading', 'level': 2, 'text': 'Campus Overview'},
                    {'type': 'paragraph', 'text': 'Verified admission guide paragraph.'},
                    {'type': 'list', 'style': 'bullet', 'items': ['KEAM Rank', 'Counseling']},
                    {'type': 'image', 'asset_id': asset_id, 'alt': 'Campus v1 photo'},
                    {'type': 'college_embed', 'college_id': self.kl_col_cse.id, 'note': 'Top govt college'},
                ],
            },
            format='json',
        )
        self.assertEqual(art_res.status_code, 201, art_res.content)
        art_id = art_res.json()['id']
        rev1_id = art_res.json()['working_revision']['id']

        self.assertEqual(c_writer.post(f'/api/cms/studio/articles/{art_id}/revisions/{rev1_id}/submit/', {}, format='json').status_code, 200)
        self.assertEqual(c_rev.post(f'/api/cms/studio/articles/{art_id}/revisions/{rev1_id}/approve/', {}, format='json').status_code, 200)
        self.assertEqual(c_pub.post(f'/api/cms/studio/articles/{art_id}/publish/', {'revision_id': rev1_id}, format='json').status_code, 200)

        # Replace asset non-destructively with v2
        img2 = SimpleUploadedFile('campus-v2.png', _make_png_bytes((200, 50, 50)), content_type='image/png')
        rep_res = c_rev.post(f'/api/cms/studio/assets/{asset_id}/replace/', {'file': img2}, format='multipart')
        self.assertEqual(rep_res.status_code, 200, rep_res.content)
        v2_url = rep_res.json()['url']
        self.assertNotEqual(v1_url, v2_url)
        self.assertEqual(rep_res.json()['current_version_number'], 2)

        # Published v1 article STILL serves pinned v1 URL!
        pub_doc = anon.get('/api/cms/public/articles/legacy-v1-media-pin-guide/').json()
        self.assertIn(v1_url.split('/media/')[-1], pub_doc['featured_image'])
        img_blk = [b for b in pub_doc['body_blocks'] if b['type'] == 'image'][0]
        self.assertIn(v1_url.split('/media/')[-1], img_blk['url'])

        # 30-day GC MUST NOT purge pinned v1 even if backdated
        v1_ver = AssetFileVersion.objects.get(asset_id=asset_id, version_number=1)
        AssetFileVersion.objects.filter(pk=v1_ver.pk).update(replaced_at=timezone.now() - timedelta(days=45))
        purge_unreferenced_asset_files(grace_days=30)
        self.assertTrue(AssetFileVersion.objects.filter(pk=v1_ver.pk).exists())

        # Start working v2 revision with v2 16-block extensions (course_card, cta, quotation, faq, data_chart, video_embed, table_of_contents)
        rev2 = c_writer.post(f'/api/cms/studio/articles/{art_id}/revisions/', {}, format='json').json()
        v2_blocks = [
            {'type': 'table_of_contents', 'title': 'Guide Sections', 'max_level': 3},
            {'type': 'heading', 'level': 4, 'text': 'Deep Dive Subheading'},
            {'type': 'course_card', 'course_id': self.course_cse.id, 'note': 'Core linked CS course'},
            {'type': 'quotation', 'text': 'Accredited by NBA & AICTE.', 'attribution': 'CET Prospectus'},
            {'type': 'data_chart', 'chart_type': 'bar', 'title': 'Intake', 'labels': ['CSE', 'ECE'], 'datasets': [{'label': 'Seats', 'values': [120, 60]}]},
            {'type': 'cta', 'title': 'Compare Colleges', 'button_text': 'Open Compare', 'button_url': '/compare', 'variant': 'primary'},
        ]
        save2 = c_writer.patch(
            f"/api/cms/studio/articles/{art_id}/revisions/{rev2['id']}/",
            {'expected_draft_version': rev2['draft_version'], 'body_blocks': v2_blocks},
            format='json',
        )
        self.assertEqual(save2.status_code, 200, save2.content)
        self.assertEqual(save2.json()['block_schema_version'], 2)

        # Rollback back to v1 keeps article intact & renders v1 blocks cleanly
        c_writer.post(f"/api/cms/studio/articles/{art_id}/revisions/{rev2['id']}/submit/", {}, format='json')
        c_rev.post(f"/api/cms/studio/articles/{art_id}/revisions/{rev2['id']}/approve/", {}, format='json')
        c_pub.post(f'/api/cms/studio/articles/{art_id}/publish/', {'revision_id': rev2['id']}, format='json')
        rb = c_pub.post(f'/api/cms/studio/articles/{art_id}/rollback/', {'revision_id': rev1_id, 'reason': 'Restore v1 layout'}, format='json')
        self.assertEqual(rb.status_code, 200, rb.content)

        # Expiring asset rights overrides even pinned v1 cleanly
        c_rev.patch(f'/api/cms/studio/assets/{asset_id}/', {'status': 'expired'}, format='json')
        pub_expired = anon.get('/api/cms/public/articles/legacy-v1-media-pin-guide/').json()
        self.assertEqual(pub_expired['featured_image'], '')
        self.assertTrue([b for b in pub_expired['body_blocks'] if b['type'] == 'image'][0].get('unavailable'))

    def test_pdf_script_rejection_and_ssrf_scanner_blocks(self):
        c_writer = self._client('g_editor')

        bad_pdf = SimpleUploadedFile(
            'malicious.pdf',
            b'%PDF-1.4\n1 0 obj << /S /JavaScript /JS (app.alert(1)) >> endobj\n%%EOF',
            content_type='application/pdf',
        )
        res_bad = c_writer.post(
            '/api/cms/studio/assets/',
            {'title': 'Bad Brochure', 'file': bad_pdf},
            format='multipart',
        )
        self.assertEqual(res_bad.status_code, 400)
        self.assertIn('JavaScript', res_bad.json()['message'])

        good_pdf = SimpleUploadedFile(
            'brochure-2026.pdf',
            b'%PDF-1.4\n1 0 obj << /Type /Catalog >> endobj\n%%EOF',
            content_type='application/pdf',
        )
        res_ok = c_writer.post(
            '/api/cms/studio/assets/',
            {'title': 'Clean Prospectus PDF', 'folder': 'Brochures', 'file': good_pdf},
            format='multipart',
        )
        self.assertEqual(res_ok.status_code, 201, res_ok.content)
        self.assertEqual(res_ok.json()['asset_kind'], 'pdf')

        # SSRF blocks loopback, cloud metadata, IPv6 ::1, and redirects to private RFC1918 IPs
        for target in [
            'http://127.0.0.1:8000/admin',
            'http://169.254.169.254/latest/meta-data/',
            'http://[::1]:8000/',
            'http://10.0.0.5/internal',
        ]:
            chk = ssrf_safe_check_url(target)
            self.assertFalse(chk['ok'])
            self.assertTrue(chk.get('blocked'), f"Expected SSRF block for {target}: {chk}")

        # Redirect to private IP blocked cleanly
        with patch('cms.link_scanner.socket.getaddrinfo') as mock_dns, patch('cms.link_scanner._request_pinned_ip') as mock_req:
            mock_dns.side_effect = [
                [(2, 1, 6, '', ('93.184.216.34', 443))],
                [(2, 1, 6, '', ('10.0.0.5', 80))],
            ]
            mock_req.return_value = (302, 'http://10.0.0.5/secret')
            redir_chk = ssrf_safe_check_url('https://example.org/out')
            self.assertFalse(redir_chk['ok'])
            self.assertTrue(redir_chk.get('blocked'))
