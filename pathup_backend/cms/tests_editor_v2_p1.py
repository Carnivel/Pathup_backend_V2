from datetime import timedelta
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone
from rest_framework.test import APITestCase

from colleges.models import College, Course, Degree, Specialization, Stream
from .models import CMSNotification, ContentCategory, EditorialAsset, EducationalDataSnapshot, UserSecurityProfile
from .permissions import ROLE_CONTENT_WRITER, ROLE_FACT_REVIEWER, ROLE_PUBLISHER, ensure_cms_groups
from .mfa import encrypt_totp_secret, generate_totp_secret
from .tests import _totp_at


class ArticleEditorV2P1Tests(APITestCase):
    def setUp(self):
        self.groups = ensure_cms_groups()
        self.password = 'PathUpP1!2026'
        User = get_user_model()

        self.writer = User.objects.create_user(username='p1_writer', password=self.password, is_staff=True)
        self.writer.groups.add(self.groups[ROLE_CONTENT_WRITER])

        self.reviewer = User.objects.create_user(username='p1_reviewer', password=self.password, is_staff=True)
        self.reviewer.groups.add(self.groups[ROLE_FACT_REVIEWER])

        self.publisher = User.objects.create_user(username='p1_publisher', password=self.password, is_staff=True)
        self.publisher.groups.add(self.groups[ROLE_PUBLISHER])

        self._secrets = {}
        for priv in (self.reviewer, self.publisher):
            sec = generate_totp_secret()
            UserSecurityProfile.objects.create(
                user=priv,
                mfa_enabled=True,
                totp_secret_encrypted=encrypt_totp_secret(sec),
                mfa_enrolled_at=timezone.now(),
            )
            self._secrets[priv.username] = sec

        self.category = ContentCategory.objects.create(name='Admissions P1', slug='admissions-p1')
        self.stream = Stream.objects.create(name='Engineering P1')
        self.spec = Specialization.objects.create(name='Computer Science P1', stream=self.stream)
        self.degree = Degree.objects.create(name='B.Tech P1')
        self.course = Course.objects.create(degree=self.degree, specialization=self.spec, duration_years=4.0)

        self.college_a = College.objects.create(
            name='College Alpha', city='Kochi', state='Kerala', ownership_type='Government', status='completed', rating=4.7
        )
        self.college_b = College.objects.create(
            name='College Beta', city='Bengaluru', state='Karnataka', ownership_type='Private', status='completed', rating=4.4
        )
        self.og_asset = EditorialAsset.objects.create(
            title='OG Banner',
            asset_kind='image',
            alt_text='KEAM 2026 Banner',
            external_url='https://cdn.pathup.in/og-banner.webp',
            status='approved',
            uploaded_by=self.writer,
        )

    def _login(self, username):
        client = self.client_class()
        payload = {'username': username, 'password': self.password}
        if username in self._secrets:
            payload['totp_code'] = _totp_at(self._secrets[username], int(timezone.now().timestamp()) // 30)
        res = client.post('/api/cms/auth/login/', payload, format='json')
        self.assertEqual(res.status_code, 200, res.content)
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {res.json()['access']}")
        return client

    def test_p1_blocks_comments_snapshots_og_and_bibliographic_claims(self):
        writer_c = self._login('p1_writer')
        rev_c = self._login('p1_reviewer')
        pub_c = self._login('p1_publisher')
        anon_c = self.client_class()

        art = writer_c.post(
            '/api/cms/studio/articles/',
            {
                'title': 'KEAM 2026 Complete P1 Guide',
                'slug': 'keam-2026-p1-guide',
                'description': 'Comprehensive P1 guide.',
                'category': self.category.id,
                'body_blocks': [],
            },
            format='json',
        )
        self.assertEqual(art.status_code, 201, art.content)
        art_id = art.json()['id']
        rev1 = art.json()['working_revision']
        rev1_id = rev1['id']

        # Expanded ClaimEvidence with bibliographic fields
        claim_res = writer_c.post(
            f'/api/cms/studio/revisions/{rev1_id}/claims/',
            {
                'claim_category': 'fee',
                'claim_statement': 'Annual tuition is INR 85,000.',
                'source_url': 'https://cee.kerala.gov.in/fee-2026',
                'source_type': 'official_govt',
                'source_publisher': 'CEE Kerala',
                'accessed_at': '2026-12-01',
                'supporting_asset': self.og_asset.id,
            },
            format='json',
        )
        self.assertEqual(claim_res.status_code, 201, claim_res.content)
        claim_id = claim_res.json()['id']
        self.assertEqual(claim_res.json()['source_publisher'], 'CEE Kerala')
        self.assertEqual(claim_res.json()['accessed_at'], '2026-12-01')

        # Save all 9 P1 blocks + chart options + OG overrides
        p1_blocks = [
            {
                'id': 'blk-cmp',
                'type': 'college_comparison',
                'title': 'Top Choices',
                'college_ids': [self.college_a.id, self.college_b.id],
                'criteria': [{'label': 'Ownership', 'values': ['Government', 'Private']}],
                'verdict': 'College Alpha leads on ROI.',
            },
            {
                'id': 'blk-fee',
                'type': 'fee_structure',
                'title': 'B.Tech Fee Structure',
                'college_id': self.college_a.id,
                'course_id': self.course.id,
                'academic_year': '2026-27',
                'items': [{'component': 'Tuition', 'amount': '₹85,000', 'period': 'Annual', 'notes': 'Govt merit'}],
            },
            {
                'id': 'blk-plc',
                'type': 'placement_stats',
                'title': 'Placements 2026',
                'college_id': self.college_a.id,
                'year': '2026',
                'placement_rate': '92%',
                'average_package': '11.4 LPA',
                'top_recruiters': ['TCS', 'Infosys'],
            },
            {
                'id': 'blk-cut',
                'type': 'cutoff_table',
                'title': 'KEAM Cutoffs',
                'college_id': self.college_a.id,
                'exam_name': 'KEAM',
                'year': '2026',
                'round_name': 'Round 1',
                'rows': [{'branch_or_program': 'CSE', 'category': 'SM', 'quota': 'State', 'opening_rank': '120', 'closing_rank': '890'}],
            },
            {
                'id': 'blk-tml',
                'type': 'admission_timeline',
                'title': 'Counselling Dates',
                'academic_year': '2026-27',
                'events': [{'phase': 'Registration', 'date_label': 'May 2026', 'status': 'active', 'description': 'Online portal'}],
            },
            {
                'id': 'blk-elg',
                'type': 'eligibility_criteria',
                'title': 'B.Tech Eligibility',
                'program_name': 'B.Tech',
                'min_qualification': '10+2 PCM',
                'min_percentage': '45%',
                'entrance_exams': ['KEAM'],
                'rules': ['Must pass Mathematics and Physics in 10+2.'],
            },
            {
                'id': 'blk-exm',
                'type': 'entrance_exam',
                'exam_name': 'KEAM 2026',
                'conducting_body': 'CEE Kerala',
                'mode': 'CBT',
                'official_url': 'https://cee.kerala.gov.in',
            },
            {
                'id': 'blk-sch',
                'type': 'scholarship_info',
                'title': 'e-Grantz Scholarship',
                'provider': 'Govt of Kerala',
                'amount_or_benefit': 'Full tuition waiver',
                'application_url': 'https://egrantz.kerala.gov.in',
            },
            {
                'id': 'blk-src',
                'type': 'source_reference',
                'title': 'Official Prospectus',
                'claim_id': claim_id,
                'source_title': 'KEAM 2026 Prospectus',
                'publisher': 'CEE Kerala',
                'source_url': 'https://cee.kerala.gov.in/prospectus',
                'accessed_at': '2026-12-01',
            },
            {
                'id': 'blk-chr',
                'type': 'data_chart',
                'chart_type': 'bar',
                'title': 'Closing Ranks',
                'labels': ['2024', '2025'],
                'datasets': [{'label': 'CSE', 'values': [910, 890]}],
                'options': {'stacked': True, 'unit': 'rank', 'subtitle': 'Round 1'},
            },
        ]
        patch_res = writer_c.patch(
            f'/api/cms/studio/articles/{art_id}/revisions/{rev1_id}/',
            {
                'expected_draft_version': rev1['draft_version'],
                'body_blocks': p1_blocks,
                'og_title': 'KEAM 2026 Social Card Title',
                'og_description': 'Custom OG description for social previews.',
                'og_image_asset_id': self.og_asset.id,
            },
            format='json',
        )
        self.assertEqual(patch_res.status_code, 200, patch_res.content)
        rev_json = patch_res.json()
        self.assertEqual(rev_json['block_schema_version'], 4)
        self.assertTrue(rev_json['schema_capabilities']['has_v4_features'])
        self.assertFalse(rev_json['schema_capabilities']['legacy_editable'])
        self.assertGreaterEqual(len(rev_json['educational_snapshots']), 2)

        # Contextual block comment + reply + resolve
        c1 = writer_c.post(
            f'/api/cms/studio/articles/{art_id}/revisions/{rev1_id}/comments/',
            {'block_id': 'blk-fee', 'body': 'Double-check hostel component.'},
            format='json',
        )
        self.assertEqual(c1.status_code, 201, c1.content)
        c1_id = c1.json()['id']

        c_reply = rev_c.post(
            f'/api/cms/studio/articles/{art_id}/revisions/{rev1_id}/comments/',
            {'block_id': 'blk-fee', 'parent_id': c1_id, 'body': 'Verified against prospectus.'},
            format='json',
        )
        self.assertEqual(c_reply.status_code, 201, c_reply.content)
        res_c = rev_c.post(f'/api/cms/studio/comments/{c1_id}/resolve/', {'resolved': True}, format='json')
        self.assertEqual(res_c.status_code, 200)
        self.assertTrue(res_c.json()['is_resolved'])

        # Snapshot freshness detection + notification + refresh
        College.objects.filter(pk=self.college_a.id).update(updated_at=timezone.now() + timedelta(minutes=5))
        snap_check = writer_c.get(f'/api/cms/studio/articles/{art_id}/revisions/{rev1_id}/snapshots/?notify=1')
        self.assertEqual(snap_check.status_code, 200)
        self.assertGreater(snap_check.json()['stale_count'], 0)
        self.assertTrue(
            CMSNotification.objects.filter(recipient=self.writer, category='freshness', is_read=False).exists()
        )
        snap_refresh = writer_c.post(f'/api/cms/studio/articles/{art_id}/revisions/{rev1_id}/snapshots/refresh/', {}, format='json')
        self.assertEqual(snap_refresh.status_code, 200)
        self.assertEqual(snap_refresh.json()['stale_count'], 0)

        # Submit -> Verify -> Approve -> Publish -> Verify Public OG + P1 Blocks
        self.assertEqual(writer_c.post(f'/api/cms/studio/articles/{art_id}/revisions/{rev1_id}/submit/', {}, format='json').status_code, 200)
        self.assertEqual(rev_c.post(f'/api/cms/studio/claims/{claim_id}/verify/', {'decision': 'verified'}, format='json').status_code, 200)
        self.assertEqual(rev_c.post(f'/api/cms/studio/articles/{art_id}/revisions/{rev1_id}/approve/', {}, format='json').status_code, 200)
        self.assertEqual(pub_c.post(f'/api/cms/studio/articles/{art_id}/publish/', {'revision_id': rev1_id}, format='json').status_code, 200)

        pub_res = anon_c.get('/api/cms/public/articles/keam-2026-p1-guide/')
        self.assertEqual(pub_res.status_code, 200)
        pub_data = pub_res.json()
        self.assertEqual(pub_data['seo']['og_title'], 'KEAM 2026 Social Card Title')
        self.assertEqual(pub_data['seo']['og_description'], 'Custom OG description for social previews.')
        self.assertEqual(pub_data['seo']['og_image'], 'https://cdn.pathup.in/og-banner.webp')
        self.assertEqual(len(pub_data['body_blocks']), 10)
        self.assertEqual(pub_data['body_blocks'][0]['colleges'][0]['name'], 'College Alpha')
        self.assertEqual(pub_data['verified_claims'][0]['source_publisher'], 'CEE Kerala')
