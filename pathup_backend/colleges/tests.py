from django.test import TestCase, Client
from django.core.cache import cache
from unittest.mock import patch, MagicMock
from colleges.models import (
    College, University, Course, Degree, Specialization, Stream,
    CollegeCourse, EntranceExam, ExamCutoff, Accreditation, Facility, CollegeCorrectionReport
)
from colleges.tasks import calculate_trending_scores
import datetime

class SmartRankingLogicTests(TestCase):
    def setUp(self):
        # Create minimal DB setup
        self.stream = Stream.objects.create(name="Engineering")
        self.specialization = Specialization.objects.create(name="Computer Science", stream=self.stream)
        self.degree = Degree.objects.create(name="B.Tech")
        self.course = Course.objects.create(degree=self.degree, specialization=self.specialization)
        self.uni = University.objects.create(name="Test University")
        
        self.c1 = College.objects.create(name="College 1", city="Pune", state="Maharashtra", rating=4.5, university=self.uni, status="completed")
        self.c2 = College.objects.create(name="College 2", city="Mumbai", state="Maharashtra", rating=3.0, university=self.uni, status="completed")

    @patch('colleges.views.get_redis_connection')
    def test_api_view_increments_redis(self, mock_get_redis):
        client = Client()
        mock_redis = MagicMock()
        mock_get_redis.return_value = mock_redis
        
        # Test 1: Hit API, expect Redis HINCRBY
        res = client.get(f'/api/colleges/{self.c1.slug}/')
        self.assertEqual(res.status_code, 200)
        
        today = datetime.date.today().isoformat()
        expected_key = f"college:views:daily:{today}"
        
        # Confirm Redis logic was called
        mock_redis.hincrby.assert_called_once_with(expected_key, str(self.c1.id), 1)
        
        # Test 2: Hit API immediately again from same IP, expect Anti-Abuse guard to block it
        mock_redis.reset_mock()
        res = client.get(f'/api/colleges/{self.c1.slug}/')
        self.assertEqual(res.status_code, 200)
        mock_redis.hincrby.assert_not_called()

    @patch('colleges.tasks.get_redis_connection')
    def test_calculate_trending_scores(self, mock_get_redis):
        mock_redis = MagicMock()
        mock_get_redis.return_value = mock_redis
        
        # Mocking hgetall to return fake view counts for "today"
        # Since it loops over 8 days, we'll return {b'1': b'100'} for today, and {} for others
        def side_effect_hgetall(key):
            if datetime.date.today().isoformat() in key:
                return {str(self.c1.id).encode(): b'100', str(self.c2.id).encode(): b'20'}
            return {}
            
        mock_redis.hgetall.side_effect = side_effect_hgetall
        
        calculate_trending_scores()
        
        # Verify the pipeline was constructed
        self.assertTrue(mock_redis.pipeline.called)
        pipeline = mock_redis.pipeline.return_value
        
        # The key assertion: Did it call ZADD for the global and city pipelines?
        pipeline.zadd.assert_any_call('rankings:trending:global', {str(self.c1.id): (4.5 * 50) + (100 * 30), str(self.c2.id): (3.0 * 50) + (20 * 30)})
        pipeline.zadd.assert_any_call('rankings:trending:city:pune', {str(self.c1.id): (4.5 * 50) + (100 * 30)})
        self.assertTrue(pipeline.execute.called)

    @patch('django_redis.get_redis_connection')
    def test_trending_api_endpoint(self, mock_get_redis):
        client = Client()
        mock_redis = MagicMock()
        mock_get_redis.return_value = mock_redis
        
        # Mock ZREVRANGE to return our college IDs
        mock_redis.zrevrange.return_value = [str(self.c2.id).encode('utf-8'), str(self.c1.id).encode('utf-8')]
        
        res = client.get('/api/colleges/trending/')
        self.assertEqual(res.status_code, 200)
        
        data = res.json()
        self.assertEqual(data['count'], 2)
        # Verify hydration maintained the mocked exact sorted order (c2 then c1)
        self.assertEqual(data['results'][0]['id'], self.c2.id)
        self.assertEqual(data['results'][1]['id'], self.c1.id)
        
        # Test City filter parameter
        mock_redis.reset_mock()
        mock_redis.zrevrange.return_value = [str(self.c1.id).encode('utf-8')]
        res = client.get('/api/colleges/trending/?city=pune')
        self.assertEqual(res.status_code, 200)
        mock_redis.zrevrange.assert_called_with('rankings:trending:city:pune', 0, 9)


class Phase2PlatformAPITests(TestCase):
    def setUp(self):
        self.client = Client()
        self.stream = Stream.objects.create(name="Engineering")
        self.spec = Specialization.objects.create(name="Computer Science", stream=self.stream)
        self.degree = Degree.objects.create(name="B.Tech")
        self.course = Course.objects.create(degree=self.degree, specialization=self.spec, duration_years=4.0)
        self.exam = EntranceExam.objects.create(name="JEE Main", slug="jee-main")
        self.uni = University.objects.create(name="NIT System")
        self.acc = Accreditation.objects.create(body_name="NAAC", grade="A++")
        self.fac_hostel = Facility.objects.create(name="Hostel")
        self.fac_lib = Facility.objects.create(name="Library")

        self.c1 = College.objects.create(
            name="NIT Trichy", city="Tiruchirappalli", state="Tamil Nadu",
            ownership_type="Government", rating=4.8, established_year=1964,
            university=self.uni, status='completed'
        )
        self.c1.accreditations.add(self.acc)
        self.c1.facilities.add(self.fac_hostel, self.fac_lib)

        self.c2 = College.objects.create(
            name="PSG Tech", city="Coimbatore", state="Tamil Nadu",
            ownership_type="Private", rating=4.4, established_year=1951,
            university=self.uni, status='completed'
        )
        self.c2.facilities.add(self.fac_lib)

        self.cc1 = CollegeCourse.objects.create(
            college=self.c1, course=self.course, tuition_fee=125000, seat_intake=120, entrance_exam=self.exam
        )
        self.cc2 = CollegeCourse.objects.create(
            college=self.c2, course=self.course, tuition_fee=80000, seat_intake=180, entrance_exam=self.exam
        )

        # Cutoffs across 3 years for c1 (best=1100, worst=1500)
        ExamCutoff.objects.create(college_course=self.cc1, entrance_exam=self.exam, year=2025, category='OPEN', gender='Gender-Neutral', quota='AI', opening_rank=400, closing_rank=1100)
        ExamCutoff.objects.create(college_course=self.cc1, entrance_exam=self.exam, year=2024, category='OPEN', gender='Gender-Neutral', quota='AI', opening_rank=500, closing_rank=1500)
        ExamCutoff.objects.create(college_course=self.cc1, entrance_exam=self.exam, year=2023, category='OPEN', gender='Gender-Neutral', quota='AI', opening_rank=450, closing_rank=1300)

        # Home state cutoff for c2
        ExamCutoff.objects.create(college_course=self.cc2, entrance_exam=self.exam, year=2025, category='OPEN', gender='Gender-Neutral', quota='HS', opening_rank=2000, closing_rank=5000)

    def test_compare_api_returns_matrix(self):
        res = self.client.get(f'/api/colleges/compare/?ids={self.c1.id},{self.c2.id}')
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data['count'], 2)
        self.assertEqual(data['facilities_matrix']['common_facilities'], ['Library'])
        self.assertEqual(data['facilities_matrix']['all_facilities'], ['Hostel', 'Library'])

    def test_fee_atlas_filtering_and_state_stats(self):
        res = self.client.get('/api/insights/fee-atlas/?degree=B.Tech&max_budget=400000&mode=total')
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data['total_count'], 2)
        self.assertEqual(data['matching_count'], 1)  # c2 is 80k*4=320k <= 400k; c1 is 500k
        self.assertEqual(data['results'][0]['slug'], self.c2.slug)
        self.assertEqual(len(data['state_stats']), 1)

    def test_cutoff_predictor_bands_and_quota(self):
        # Rank 1000 <= 1100 -> Safe for c1, and HS match for c2 if Tamil Nadu
        res = self.client.get('/api/predictor/?exam=jee-main&rank=1000&category=OPEN&gender=Gender-Neutral&home_state=Tamil Nadu')
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data['counts']['safe'], 2)

        # Rank 1350 -> between 1100 and 1500 -> Moderate for c1
        res_mod = self.client.get('/api/predictor/?exam=jee-main&rank=1350&category=OPEN&gender=Gender-Neutral')
        bands = {m['college_slug']: m['band'] for m in res_mod.json()['results']}
        self.assertEqual(bands[self.c1.slug], 'Moderate')

        # Rank 1650 -> <= 1500 * 1.15 (1725) -> Ambitious for c1
        res_amb = self.client.get('/api/predictor/?exam=jee-main&rank=1650&category=OPEN&gender=Gender-Neutral')
        bands_amb = {m['college_slug']: m['band'] for m in res_amb.json()['results']}
        self.assertEqual(bands_amb[self.c1.slug], 'Ambitious')

    def test_report_correction_creates_record(self):
        res = self.client.post(
            f'/api/colleges/{self.c1.slug}/report-correction/',
            {'field_name': 'tuition_fee', 'current_value': '125000', 'suggested_value': '135000'},
            content_type='application/json'
        )
        self.assertEqual(res.status_code, 201)
        self.assertEqual(CollegeCorrectionReport.objects.filter(college=self.c1).count(), 1)
