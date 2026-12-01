import os
import time
from unittest.mock import patch
from django.contrib.auth import get_user_model
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from colleges.models import College, Course, CoursePublicMapping, Degree, Specialization, Stream
from .blocks import (
    ALLOWED_BLOCK_TYPES,
    MAX_BLOCKS_PER_ARTICLE,
    extract_links_from_blocks,
    has_schema_v3_features,
    validate_and_normalize_blocks,
)
from .models import (
    ArticleRevision,
    CMSSetting,
    ClaimEvidence,
    ContentCategory,
    EditorialArticle,
    UserSecurityProfile,
)
from .permissions import (
    ROLE_CONTENT_MANAGER,
    ROLE_CONTENT_WRITER,
    ROLE_FACT_REVIEWER,
    ROLE_PUBLISHER,
    ensure_cms_groups,
)
from .mfa import encrypt_totp_secret, generate_totp_secret
from .tests import _totp_at


class ArticleEditorV2BackendTests(APITestCase):
    def setUp(self):
        self.groups = ensure_cms_groups()
        self.password = 'PathUpV2!2026'
        User = get_user_model()

        self.writer = User.objects.create_user(username='v2_writer', password=self.password, is_staff=True)
        self.writer.groups.add(self.groups[ROLE_CONTENT_WRITER])

        self.manager = User.objects.create_user(username='v2_manager', password=self.password, is_staff=True)
        self.manager.groups.add(self.groups[ROLE_CONTENT_MANAGER])

        self.reviewer = User.objects.create_user(username='v2_reviewer', password=self.password, is_staff=True)
        self.reviewer.groups.add(self.groups[ROLE_FACT_REVIEWER])

        self.publisher = User.objects.create_user(username='v2_publisher', password=self.password, is_staff=True)
        self.publisher.groups.add(self.groups[ROLE_PUBLISHER])

        self._secrets = {}
        for priv in (self.manager, self.reviewer, self.publisher):
            sec = generate_totp_secret()
            UserSecurityProfile.objects.create(
                user=priv,
                mfa_enabled=True,
                totp_secret_encrypted=encrypt_totp_secret(sec),
                mfa_enrolled_at=timezone.now(),
            )
            self._secrets[priv.username] = sec

        self.category = ContentCategory.objects.create(name='Admissions', slug='admissions')
        self.stream = Stream.objects.create(name='Engineering')
        self.spec = Specialization.objects.create(name='Mechanical Engineering', stream=self.stream)
        self.degree = Degree.objects.create(name='B.Tech')
        self.course = Course.objects.create(degree=self.degree, specialization=self.spec, duration_years=4.0)
        self.course_map = CoursePublicMapping.objects.create(
            public_course_id=404,
            canonical_slug='btech-mechanical-engineering',
            primary_course=self.course,
            display_name_override='B.Tech Mechanical Engineering',
            stream_slug='engineering',
            is_active=True,
        )
        self.college = College.objects.create(
            name='National Institute of Technology Calicut',
            city='Kozhikode',
            state='Kerala',
            ownership_type='Government',
            status='completed',
            rating=4.6,
        )

    def _login(self, username):
        client = self.client_class()
        payload = {'username': username, 'password': self.password}
        if username in self._secrets:
            payload['totp_code'] = _totp_at(self._secrets[username], int(time.time()) // 30)
        res = client.post('/api/cms/auth/login/', payload, format='json')
        self.assertEqual(res.status_code, 200, res.content)
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {res.json()['access']}")
        return client

    def test_block_inventory_and_schema_v3_security_validation(self):
        self.assertEqual(len(ALLOWED_BLOCK_TYPES), 31)

        # Authoritative plain-text derivation overrides inconsistent client `text`
        blocks = validate_and_normalize_blocks([
            {
                'type': 'paragraph',
                'text': 'tampered summary',
                'runs': [
                    {'text': 'Approved ', 'marks': [{'type': 'bold'}]},
                    {'text': 'Guide', 'marks': [{'type': 'link', 'attrs': {'href': 'https://pathup.in/guides/keam'}}]},
                ],
            },
            {'type': 'divider', 'style': 'dashed'},
        ])
        self.assertEqual(blocks[0]['text'], 'Approved Guide')
        self.assertEqual(blocks[1]['type'], 'divider')
        self.assertTrue(has_schema_v3_features(blocks))
        self.assertEqual(extract_links_from_blocks(blocks), ['https://pathup.in/guides/keam'])

        # Reject unsafe protocol inside link mark even when strict=False
        with self.assertRaises(Exception):
            validate_and_normalize_blocks(
                [
                    {
                        'type': 'paragraph',
                        'runs': [{'text': 'Click', 'marks': [{'type': 'link', 'attrs': {'href': 'javascript:alert(1)'}}]}],
                    }
                ],
                strict=False,
            )

        # Reject unknown mark types
        with self.assertRaises(Exception):
            validate_and_normalize_blocks([
                {'type': 'paragraph', 'runs': [{'text': 'x', 'marks': [{'type': 'onclick'}]}]}
            ])

        # Enforce nested list max depth = 4 (depth 5 fails)
        depth_4 = [{'text': 'L1', 'children': [{'text': 'L2', 'children': [{'text': 'L3', 'children': [{'text': 'L4'}]}]}]}]
        ok_nested = validate_and_normalize_blocks([{'type': 'bullet_list', 'nodes': depth_4}])
        self.assertEqual(ok_nested[0]['items'], ['L1', 'L2', 'L3', 'L4'])

        depth_5 = [{'text': 'L1', 'children': [{'text': 'L2', 'children': [{'text': 'L3', 'children': [{'text': 'L4', 'children': [{'text': 'L5'}]}]}]}]}]
        with self.assertRaises(Exception):
            validate_and_normalize_blocks([{'type': 'bullet_list', 'nodes': depth_5}])

        # Enforce max blocks bound = 400
        too_many = [{'type': 'paragraph', 'text': f'p{i}'} for i in range(MAX_BLOCKS_PER_ARTICLE + 1)]
        with self.assertRaises(Exception):
            validate_and_normalize_blocks(too_many, strict=False)

        # Preserve unknown blocks read-only ONLY if already persisted on revision
        persisted = [{'id': 'blk-future-1', 'type': 'future_p1_block', 'foo': 'bar'}]
        preserved = validate_and_normalize_blocks(
            [{'id': 'blk-future-1', 'type': 'future_p1_block', 'foo': 'tampered'}],
            strict=False,
            existing_blocks=persisted,
        )
        self.assertEqual(preserved[0], persisted[0])

        # Reject brand-new unauthenticated unknown block types
        with self.assertRaises(Exception):
            validate_and_normalize_blocks(
                [{'id': 'blk-new-unknown', 'type': 'future_p1_block', 'foo': 'bar'}],
                strict=False,
                existing_blocks=persisted,
            )

    def test_feature_flag_env_killswitch_and_allowlist_canary(self):
        writer_c = self._login('v2_writer')
        mgr_c = self._login('v2_manager')

        # Global enabled
        self.assertTrue(writer_c.get('/api/cms/auth/me/').json()['user']['editor_v2']['can_use_v2'])

        # Role canary via CMSSetting restricts writer while allowing content_manager
        CMSSetting.objects.update_or_create(
            key='article_editor_v2_policy',
            defaults={'value': {'enabled': True, 'allowed_roles': ['content_manager'], 'allowed_usernames': []}},
        )
        self.assertFalse(writer_c.get('/api/cms/auth/me/').json()['user']['editor_v2']['can_use_v2'])
        self.assertTrue(mgr_c.get('/api/cms/auth/me/').json()['user']['editor_v2']['can_use_v2'])

        # Env kill switch overrides CMSSetting immediately
        with patch.dict(os.environ, {'PATHUP_ARTICLE_EDITOR_V2_ENABLED': 'false'}):
            self.assertFalse(mgr_c.get('/api/cms/auth/me/').json()['user']['editor_v2']['enabled'])
            self.assertFalse(mgr_c.get('/api/cms/auth/me/').json()['user']['editor_v2']['can_use_v2'])

    def test_draft_vs_strict_boundaries_citations_remapping_and_diff(self):
        writer_c = self._login('v2_writer')
        rev_c = self._login('v2_reviewer')
        pub_c = self._login('v2_publisher')
        anon_c = self.client_class()

        art = writer_c.post(
            '/api/cms/studio/articles/',
            {
                'title': 'KEAM College Admissions Overview',
                'slug': 'keam-college-admissions-overview',
                'description': 'Comprehensive overview of engineering admissions.',
                'category_id': self.category.id,
                'body_blocks': [{'type': 'paragraph', 'text': 'Starter intro paragraph.'}],
            },
            format='json',
        )
        self.assertEqual(art.status_code, 201, art.content)
        art_id = art.json()['id']
        rev1 = art.json()['working_revision']
        rev1_id = rev1['id']

        # Create another article & claim to ensure cross-revision cite leakage is rejected
        other_art = writer_c.post(
            '/api/cms/studio/articles/',
            {'title': 'Other Article', 'slug': 'other-article-cite', 'description': 'Desc', 'body_blocks': []},
            format='json',
        ).json()
        other_claim = writer_c.post(
            f"/api/cms/studio/revisions/{other_art['working_revision']['id']}/claims/",
            {'claim_statement': 'External stat', 'source_url': 'https://cee.kerala.gov.in/'},
            format='json',
        ).json()

        # Create valid claim on rev1
        c_res = writer_c.post(
            f'/api/cms/studio/revisions/{rev1_id}/claims/',
            {'claim_statement': 'KEAM ranks finalize in June.', 'source_url': 'https://cee.kerala.gov.in/2026'},
            format='json',
        )
        self.assertEqual(c_res.status_code, 201, c_res.content)
        claim1_id = c_res.json()['id']

        # Reject cross-revision cite mark
        bad_cite = writer_c.patch(
            f'/api/cms/studio/articles/{art_id}/revisions/{rev1_id}/',
            {
                'expected_draft_version': rev1['draft_version'],
                'body_blocks': [
                    {
                        'type': 'paragraph',
                        'runs': [{'text': 'Bad ref', 'marks': [{'type': 'cite', 'attrs': {'claim_id': other_claim['id']}}]}],
                    }
                ],
            },
            format='json',
        )
        self.assertEqual(bad_cite.status_code, 400)

        # Draft autosave succeeds WITH incomplete image block (empty alt) + v3 rich runs + divider + course_card
        incomplete_save = writer_c.patch(
            f'/api/cms/studio/articles/{art_id}/revisions/{rev1_id}/',
            {
                'expected_draft_version': rev1['draft_version'],
                'body_blocks': [
                    {'id': 'blk-h1', 'type': 'heading', 'level': 2, 'text': 'Overview', 'align': 'left'},
                    {
                        'id': 'blk-p1',
                        'type': 'paragraph',
                        'runs': [
                            {'text': 'Admission ranks are released yearly'},
                            {'text': '[1]', 'marks': [{'type': 'cite', 'attrs': {'claim_id': claim1_id}}]},
                        ],
                    },
                    {'id': 'blk-div', 'type': 'divider', 'style': 'solid'},
                    {'id': 'blk-img', 'type': 'image', 'url': 'https://pathup.in/static/campus.jpg', 'alt': ''},
                    {'id': 'blk-crs', 'type': 'course_card', 'course_id': self.course.id, 'note': 'Core degree'},
                ],
            },
            format='json',
        )
        self.assertEqual(incomplete_save.status_code, 200, incomplete_save.content)
        s_data = incomplete_save.json()
        self.assertEqual(s_data['block_schema_version'], 3)
        self.assertTrue(s_data['schema_capabilities']['requires_v2_editor'])
        self.assertFalse(s_data['checklist']['review_ready'])

        # Strict submission fails while image.alt is empty!
        fail_submit = writer_c.post(f'/api/cms/studio/articles/{art_id}/revisions/{rev1_id}/submit/', {}, format='json')
        self.assertEqual(fail_submit.status_code, 400)

        # Complete image.alt -> submission succeeds -> diff covers all v3 block types
        blocks_ok = s_data['body_blocks']
        blocks_ok[3]['alt'] = 'NIT Calicut Main Gate'
        fixed_save = writer_c.patch(
            f'/api/cms/studio/articles/{art_id}/revisions/{rev1_id}/',
            {'expected_draft_version': s_data['draft_version'], 'body_blocks': blocks_ok},
            format='json',
        )
        self.assertEqual(fixed_save.status_code, 200)
        self.assertTrue(fixed_save.json()['checklist']['review_ready'])

        self.assertEqual(
            writer_c.post(f'/api/cms/studio/articles/{art_id}/revisions/{rev1_id}/submit/', {}, format='json').status_code,
            200,
        )
        diff_res = writer_c.get(f'/api/cms/studio/articles/{art_id}/revisions/{rev1_id}/diff/')
        self.assertEqual(diff_res.status_code, 200)
        diff_text = "\n".join(diff_res.json()['diff_lines'])
        self.assertIn('DIVIDER', diff_text)
        self.assertIn('COURSE_CARD', diff_text)

        # Reject rev1 with note -> rev2 clones claim & AUTOMATICALLY remaps cite.attrs.claim_id!
        rej_res = rev_c.post(
            f'/api/cms/studio/articles/{art_id}/revisions/{rev1_id}/request-changes/',
            {'note': 'Please expand cutoffs note.'},
            format='json',
        )
        self.assertEqual(rej_res.status_code, 200)
        rev2 = rej_res.json()['next_working_revision']
        new_claim_id = rev2['claims'][0]['id']
        self.assertNotEqual(claim1_id, new_claim_id)
        cloned_cite = rev2['body_blocks'][1]['runs'][1]['marks'][0]['attrs']['claim_id']
        self.assertEqual(cloned_cite, new_claim_id)

        # Verify claim, submit, approve, publish rev2 -> Course mapping URL resolved publicly
        self.assertEqual(writer_c.post(f"/api/cms/studio/articles/{art_id}/revisions/{rev2['id']}/submit/", {}, format='json').status_code, 200)
        self.assertEqual(rev_c.post(f"/api/cms/studio/claims/{new_claim_id}/verify/", {'decision': 'verified'}, format='json').status_code, 200)
        self.assertEqual(rev_c.post(f"/api/cms/studio/articles/{art_id}/revisions/{rev2['id']}/approve/", {}, format='json').status_code, 200)
        self.assertEqual(pub_c.post(f"/api/cms/studio/articles/{art_id}/publish/", {'revision_id': rev2['id']}, format='json').status_code, 200)

        pub_res = anon_c.get('/api/cms/public/articles/keam-college-admissions-overview/')
        self.assertEqual(pub_res.status_code, 200)
        pub_json = pub_res.json()
        self.assertEqual(pub_json['block_schema_version'], 3)
        crs_blk = [b for b in pub_json['body_blocks'] if b['type'] == 'course_card'][0]
        self.assertEqual(crs_blk['course']['public_url'], '/courses/404')

        # Check LinkSuggestions kind filtering
        sug = writer_c.get('/api/cms/studio/link-suggestions/?kind=college&q=Calicut')
        self.assertEqual(sug.status_code, 200)
        self.assertEqual(sug.json()['results'][0]['kind'], 'college')

    def test_long_form_8500_word_article_validation_and_word_count(self):
        writer_c = self._login('v2_writer')
        words_25 = " ".join(["pathway"] * 25)
        long_blocks = [
            {'type': 'paragraph', 'text': f"Section {i}: {words_25}"}
            for i in range(340)
        ]  # ~9,180 words across 340 blocks
        res = writer_c.post(
            '/api/cms/studio/articles/',
            {
                'title': 'Long Form Educational Benchmark Article',
                'slug': 'long-form-benchmark-8500',
                'description': 'Performance check for 8500+ word guides.',
                'body_blocks': long_blocks,
            },
            format='json',
        )
        self.assertEqual(res.status_code, 201, res.content)
        rev = res.json()['working_revision']
        self.assertGreaterEqual(rev['word_count'], 8500)
        self.assertIn('min read', rev['reading_time'])
