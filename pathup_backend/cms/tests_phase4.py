from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework.test import APITestCase

from colleges.models import College, CollegeCourse, Course, CoursePublicMapping, Degree, Specialization, Stream
from colleges.tasks import precompute_seo_aggregates
from .models import RedirectRule, UserSecurityProfile
from .permissions import ROLE_SEO_MANAGER, ensure_cms_groups
from .mfa import encrypt_totp_secret
from .tests import _totp_at
from .mfa import generate_totp_secret


class Phase4SEOTests(APITestCase):
    def setUp(self):
        self.groups = ensure_cms_groups()
        self.password = 'PathUpP4!2026'
        User = get_user_model()
        self.seo_user = User.objects.create_user(username='p4_seo', password=self.password, is_staff=True)
        self.seo_user.groups.add(self.groups[ROLE_SEO_MANAGER])

        sec = generate_totp_secret()
        UserSecurityProfile.objects.create(
            user=self.seo_user, mfa_enabled=True, totp_secret_encrypted=encrypt_totp_secret(sec), mfa_enrolled_at=timezone.now()
        )
        res = self.client.post(
            '/api/cms/auth/login/',
            {'username': 'p4_seo', 'password': self.password, 'totp_code': _totp_at(sec, int(timezone.now().timestamp()) // 30)},
            format='json',
        )
        self.assertEqual(res.status_code, 200, res.content)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {res.json()['access']}")

        self.stream = Stream.objects.create(name='Engineering')
        self.spec = Specialization.objects.create(name='Computer Science', stream=self.stream)
        self.degree = Degree.objects.create(name='B.Tech')
        self.course = Course.objects.create(degree=self.degree, specialization=self.spec, duration_years=4.0)
        self.mapping = CoursePublicMapping.objects.create(
            public_course_id=1,
            canonical_slug='btech-computer-science',
            primary_course=self.course,
            display_name_override='B.Tech Computer Science',
            stream_slug='engineering',
            is_active=True,
        )
        self.college = College.objects.create(
            name='CET Trivandrum',
            city='Thiruvananthapuram',
            state='Kerala',
            ownership_type='Government',
            status='completed',
            rating=4.8,
        )
        CollegeCourse.objects.create(
            college=self.college,
            course=self.course,
            tuition_status='known',
            normalized_annual_tuition=8650,
            is_offered=True,
        )

    def test_course_seo_aggregates_and_redirects_and_landing_pages(self):
        # 1. precompute_seo_aggregates -> /api/seo/courses/
        summary = precompute_seo_aggregates()
        self.assertIn('1 courses', summary)
        c_list = self.client.get('/api/seo/courses/')
        self.assertEqual(c_list.status_code, 200)
        self.assertEqual(c_list.json()['results'][0]['total_colleges'], 1)
        c_det = self.client.get('/api/seo/courses/1/')
        self.assertEqual(c_det.status_code, 200)
        self.assertEqual(c_det.json()['median_tuition'], 8650.0)

        # 2. RedirectRule chain collapse + cycle detection + 404 triage
        anon = self.client_class()
        self.assertEqual(anon.post('/api/cms/public/not-found/', {'path': '/old-kerala-list'}, format='json').status_code, 200)

        r1 = self.client.post(
            '/api/cms/studio/seo/redirects/',
            {'source_path': '/old-kerala-list', 'target_path': '/mid-path', 'status_code': 301},
            format='json',
        )
        self.assertEqual(r1.status_code, 201, r1.content)

        # Adding /mid-path -> /explore/kerala-engineering collapses /old-kerala-list -> /explore/kerala-engineering
        r2 = self.client.post(
            '/api/cms/studio/seo/redirects/',
            {'source_path': '/mid-path', 'target_path': '/explore/kerala-engineering', 'status_code': 301},
            format='json',
        )
        self.assertEqual(r2.status_code, 201)
        self.assertEqual(RedirectRule.objects.get(source_path='/old-kerala-list').target_path, '/explore/kerala-engineering')

        # Cycle rejected
        cyc = self.client.post(
            '/api/cms/studio/seo/redirects/',
            {'source_path': '/explore/kerala-engineering', 'target_path': '/old-kerala-list', 'status_code': 301},
            format='json',
        )
        self.assertEqual(cyc.status_code, 400)

        resolved = anon.get('/api/cms/public/resolve-route/?path=/old-kerala-list')
        self.assertEqual(resolved.status_code, 200)
        self.assertEqual(resolved.json()['target_path'], '/explore/kerala-engineering')

        # 3. SEOLandingPage reserved slug rejected + live filtering + empty noindex
        bad_slug = self.client.post(
            '/api/cms/studio/seo/pages/',
            {'slug': 'colleges', 'title': 'Reserved', 'status': 'PUBLISHED'},
            format='json',
        )
        self.assertEqual(bad_slug.status_code, 400)

        good_lp = self.client.post(
            '/api/cms/studio/seo/pages/',
            {
                'slug': 'kerala-govt-engineering',
                'title': 'Top Govt Engineering Colleges in Kerala',
                'filter_criteria': {'state': 'Kerala', 'ownership_type': 'Government'},
                'status': 'PUBLISHED',
            },
            format='json',
        )
        self.assertEqual(good_lp.status_code, 201, good_lp.content)
        pub_lp = anon.get('/api/cms/public/seo-pages/kerala-govt-engineering/')
        self.assertEqual(pub_lp.status_code, 200)
        self.assertEqual(pub_lp.json()['total_count'], 1)
        self.assertFalse(pub_lp.json()['seo']['noindex'])

        empty_lp = self.client.post(
            '/api/cms/studio/seo/pages/',
            {
                'slug': 'goa-empty-colleges',
                'title': 'Goa Colleges',
                'filter_criteria': {'state': 'Goa'},
                'status': 'PUBLISHED',
            },
            format='json',
        )
        self.assertEqual(empty_lp.status_code, 201)
        self.assertTrue(anon.get('/api/cms/public/seo-pages/goa-empty-colleges/').json()['seo']['noindex'])

        # 4. StaticPage create + public fetch
        sp = self.client.post(
            '/api/cms/studio/pages/',
            {'slug': 'about', 'title': 'About PathUp', 'status': 'PUBLISHED', 'body_blocks': [{'type': 'paragraph', 'text': 'Trusted data.'}]},
            format='json',
        )
        self.assertEqual(sp.status_code, 201)
        self.assertEqual(anon.get('/api/cms/public/pages/about/').status_code, 200)
