from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from decimal import Decimal
from threading import Barrier
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, connection, connections, transaction
from django.db.models.deletion import ProtectedError
from django.test import TestCase, TransactionTestCase
from django.utils import timezone

from . import academic as a, models as m, outcomes as o
from .facts import create_review_fixture
from .fee_math import compare_required_fees, fee_lines
from .schema import verify_schema
from .services import create_fixture, validate_catalog_object
from .tests import geo, organization


START = date(2026, 6, 1)


class Phase2BTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.year = create_fixture(a.AcademicYear, start_year=2026, end_year=2027)
        cls.cohort = create_fixture(a.AcademicYear, start_year=2025, end_year=2026)
        cls.org = organization('Synthetic Phase 2B Institution')
        cls.authority = organization('Synthetic Council', 'counselling_authority')
        cls.exam_authority = organization('Synthetic Exams Body', 'regulator')
        country = geo('country', 'synthetic-country')
        state = geo('state', 'synthetic-state', country)
        cls.campus = create_fixture(m.Campus, organization=cls.org, country=country, state=state,
                                    campus_code='main', display_name='Main', ownership_type='private')
        cls.other_campus = create_fixture(m.Campus, organization=cls.org, country=country, state=state,
                                          campus_code='other', display_name='Other', ownership_type='private')
        stream = create_fixture(m.Stream, code='engineering', title='Engineering')
        degree = create_fixture(m.Degree, code='b-eng', qualification_level='undergraduate',
                                 award_type='bachelor', title='B. Eng.')
        discipline = create_fixture(m.Discipline, stream=stream, code='mechanical', title='Mechanical')
        cls.course = create_fixture(m.Course, degree=degree, discipline=discipline, title='Mechanical Engineering')
        cls.offering = cls.make_offering(cls.campus)
        cls.other_offering = cls.make_offering(cls.other_campus)
        cls.scheme = create_fixture(a.SeatScheme, authority=cls.authority, scheme_code='engineering', edition_code='2026')
        cls.other_scheme = create_fixture(a.SeatScheme, authority=cls.authority, scheme_code='engineering', edition_code='2025')
        cls.quota = cls.quota_for(cls.scheme, 'government')
        cls.management = cls.quota_for(cls.scheme, 'management')
        cls.other_quota = cls.quota_for(cls.other_scheme, 'government')
        cls.category = create_fixture(a.Category, scheme=cls.scheme, code='source-reserved', label='Reserved', definition='Source definition')
        cls.pool = create_fixture(a.SeatPool, scheme=cls.scheme, code='women', label='Women', definition='Source definition')
        cls.seat_class = create_fixture(a.SeatClass, scheme=cls.scheme, quota=cls.quota, category=cls.category, seat_pool=cls.pool)
        cls.cycle = cls.make_cycle(cls.year, cls.scheme)
        cls.other_cycle = cls.make_cycle(cls.cohort, cls.other_scheme)
        cls.round = cls.make_round(cls.cycle)
        cls.other_round = cls.make_round(cls.other_cycle)
        cls.scope = create_fixture(a.AdmissionScope, offering=cls.offering, counselling_cycle=cls.cycle,
                                   seat_scheme=cls.scheme, seat_class=cls.seat_class, pathway_code='central')
        exam = create_fixture(a.Exam, authority=cls.exam_authority, code='entrance', name='Entrance', slug='entrance')
        cls.exam_cycle = create_fixture(a.ExamCycle, exam=exam, cycle_year=2026, cycle_code='summer')
        create_fixture(a.AdmissionRequirement, scope=cls.scope, group_code='primary', requirement_code='exam',
                       operator_code='requires', exam_cycle=cls.exam_cycle)
        cls.rank = create_fixture(a.RankList, exam_cycle=cls.exam_cycle, authority=cls.exam_authority,
                                  list_code='common-merit', rank_order='lower_is_better', definition='All applicant ranks')
        cls.audience = cls.make_audience(cls.quota, 'domestic')
        cls.management_audience = cls.make_audience(cls.management, 'overseas')

    @classmethod
    def make_offering(cls, campus):
        return create_fixture(m.Offering, campus=campus, course=cls.course, mode_code='full_time',
                              delivery_variant_code='standard', offering_status='active', first_year=cls.cohort)

    @classmethod
    def quota_for(cls, scheme, code):
        return create_fixture(a.Quota, scheme=scheme, code=code, label=code, definition='Synthetic definition',
                              eligibility_rule_code='defined-source-rule')

    @classmethod
    def make_cycle(cls, year, scheme):
        return create_fixture(a.CounsellingCycle, authority=cls.authority, academic_year=year,
                              seat_scheme=scheme, scheme_code=scheme.scheme_code)

    @classmethod
    def make_round(cls, cycle):
        return create_fixture(a.CounsellingRound, cycle=cycle, round_code='first', sort_order=1, round_type='regular')

    @classmethod
    def make_audience(cls, quota, residency):
        return create_fixture(a.FeeAudience, authority=cls.authority, seat_scheme=cls.scheme, quota=quota,
                              scheme_code=cls.scheme.scheme_code, category_scope=cls.category.code,
                              residency_scope=residency, label=quota.code, definition='Synthetic scoped tariff')

    def schedule(self, **overrides):
        return create_fixture(a.FeeSchedule, **{
            'offering': self.offering, 'academic_year': self.year, 'cohort_year': self.year,
            'fee_audience': self.audience, 'tariff_code': 'base', 'study_year_scope': 'year-1',
            'currency': 'INR', 'effective_from': START, **overrides,
        })

    def component(self, schedule, **overrides):
        return create_fixture(a.FeeComponent, schedule=schedule, **{
            'component_code': 'tuition', 'variant_code': 'base', 'billing_unit': 'year',
            'status': 'known', 'amount': Decimal('1000'), 'required_flag': True, 'refundable_flag': False,
            **overrides,
        })

    def cutoff(self, **overrides):
        return create_fixture(a.Cutoff, **{
            'admission_scope': self.scope, 'counselling_cycle': self.cycle, 'round': self.round,
            'rank_list': self.rank, 'observation_status': 'known', 'opening_rank': 3, 'closing_rank': 17,
            **overrides,
        })

    def test_schema_current_and_invalid_years_rejected(self):
        self.assertEqual(len(verify_schema()), 87)
        with self.assertRaises(IntegrityError), transaction.atomic():
            a.AcademicYear.objects.filter(pk=self.year.pk).update(end_year=2029)
        with self.assertRaises(ValidationError):
            create_fixture(a.AcademicYear, start_year=2026, end_year=2027)
        self.assertEqual(validate_catalog_object(self.year.pk).object_kind, 'academic_year')

    def test_cross_edition_and_cycle_rejected_by_mysql(self):
        cutoff = self.cutoff()
        cases = (
            (a.SeatClass, self.seat_class.pk, {'quota': self.other_quota}),
            (a.AdmissionScope, self.scope.pk, {'counselling_cycle': self.other_cycle}),
            (a.Cutoff, cutoff.pk, {'round': self.other_round}),
            (a.CounsellingCycle, self.cycle.pk, {'scheme_code': 'unrelated'}),
            (a.FeeAudience, self.audience.pk, {'quota': self.other_quota}),
        )
        for model, pk, values in cases:
            with self.subTest(model=model), self.assertRaises(IntegrityError), transaction.atomic():
                model.objects.filter(pk=pk).update(**values)

    def test_intake_window_and_requirement(self):
        intake = create_fixture(a.Intake, admission_scope=self.scope, intake_type='sanctioned',
                                milestone_code='cycle-opening', seats=0, as_of_date=START)
        self.assertEqual(intake.seats, 0)
        with self.assertRaises(ValidationError):
            create_fixture(a.Intake, admission_scope=self.scope, intake_type='sanctioned',
                           milestone_code='cycle-opening', seats=8, as_of_date=START)
        window = create_fixture(a.AdmissionWindow, scope=self.scope, stage_code='application', occurrence=1)
        self.assertIsNone(window.opens_at)
        with self.assertRaisesRegex(ValidationError, 'explicit value and unit'):
            create_fixture(a.AdmissionRequirement, scope=self.scope, group_code='other', requirement_code='points',
                           operator_code='gte')

    def test_cutoff_known_partial_no_allocation_and_wrong_rank_list(self):
        cutoff = self.cutoff()
        with self.assertRaises(IntegrityError), transaction.atomic():
            a.Cutoff.objects.filter(pk=cutoff.pk).update(closing_rank=None)
        with self.assertRaises(IntegrityError), transaction.atomic():
            a.Cutoff.objects.filter(pk=cutoff.pk).update(opening_rank=100)
        a.Cutoff.objects.filter(pk=cutoff.pk).update(observation_status='partial', closing_rank=None)
        a.Cutoff.objects.filter(pk=cutoff.pk).update(observation_status='no_allocation', opening_rank=None)
        with self.assertRaises(IntegrityError), transaction.atomic():
            a.Cutoff.objects.filter(pk=cutoff.pk).update(opening_rank=1)
        later_exam = create_fixture(a.ExamCycle, exam=self.exam_cycle.exam, cycle_year=2027, cycle_code='summer')
        other_rank = create_fixture(a.RankList, exam_cycle=later_exam, authority=self.exam_authority,
                                    list_code='another-list', rank_order='lower_is_better', definition='Synthetic')
        with self.assertRaisesRegex(ValidationError, 'explicitly link'):
            self.cutoff(rank_list=other_rank)

    def test_fee_dimensions_and_explicit_common_tariff(self):
        first = self.schedule()
        alternate = self.schedule(fee_audience=self.management_audience, study_year_scope='year-2', cohort_year=self.cohort)
        self.assertNotEqual(first.fee_audience_id, alternate.fee_audience_id)
        with self.assertRaises(ValidationError):
            self.schedule()
        common = dict(authority=self.authority, scheme_code='common', category_scope='all', residency_scope='all',
                      label='Common', definition='Same tariff for everyone')
        self.assertIsNone(create_fixture(a.FeeAudience, **common).quota_id)
        with self.assertRaises(IntegrityError), transaction.atomic():
            a.FeeAudience.objects.create(id=m.CatalogObject.objects.create(object_kind='fee_audience'), **common)

    def test_fee_null_checks_and_bill_basis(self):
        schedule = self.schedule()
        zero = self.component(schedule, status='confirmed_zero', amount=Decimal(0))
        unknown = self.component(schedule, component_code='hostel', status='unknown', amount=None, required_flag=False)
        self.component(schedule, component_code='deposit', billing_unit='one_time', refundable_flag=True)
        self.component(schedule, component_code='exam_fee', billing_unit='semester', cadence_count=3)
        result = {line.code: line for line in fee_lines(schedule)}
        self.assertEqual(result['tuition'].annual_amount, Decimal(0))
        self.assertIsNone(result['hostel'].annual_amount)
        self.assertIsNone(result['deposit'].annual_amount)
        self.assertEqual(result['exam_fee'].annual_amount, Decimal(3000))
        for pk, values in ((zero.pk, {'amount': None}), (unknown.pk, {'amount': 0}),
                           (unknown.pk, {'status': 'known'}), (zero.pk, {'status': 'known'})):
            with self.assertRaises(IntegrityError), transaction.atomic():
                a.FeeComponent.objects.filter(pk=pk).update(**values)

    def test_fee_comparison_scope_and_missing_cadence(self):
        first = self.schedule()
        second = self.schedule(offering=self.other_offering)
        self.component(first, billing_unit='semester', cadence_count=3, amount=Decimal(200))
        line = self.component(second, billing_unit='semester', amount=Decimal(300))
        with self.assertRaisesRegex(ValidationError, 'no confirmed amount'):
            compare_required_fees([first, second], basis='annual', as_of=START)
        a.FeeComponent.objects.filter(pk=line.pk).update(cadence_count=2)
        self.assertEqual(compare_required_fees([first, second], basis='annual', as_of=START), (Decimal(600), Decimal(600)))
        for overrides in ({'currency': 'USD'}, {'fee_audience': self.management_audience},
                          {'cohort_year': self.cohort, 'study_year_scope': 'year-2'}):
            different = self.schedule(tariff_code=f'variant-{len(a.FeeSchedule.objects.all())}', **overrides)
            with self.assertRaisesRegex(ValidationError, 'Schedules differ'):
                compare_required_fees([first, different], basis='annual', as_of=START)

    def test_accreditation_subject_and_interval(self):
        scheme = create_fixture(o.AccreditationScheme, body=self.exam_authority, code='accredit', name='Accredit',
                                scope_kind='organization', grading_system='letter')
        award = create_fixture(o.AccreditationAward, subject=self.org.id, scheme=scheme, award_key='2026',
                               award_status='active', valid_from=START)
        with self.assertRaisesRegex(ValidationError, 'incompatible subtype'):
            create_fixture(o.AccreditationAward, subject=self.offering.id, scheme=scheme, award_key='wrong',
                           award_status='active', valid_from=START)
        with self.assertRaises(IntegrityError), transaction.atomic():
            o.AccreditationAward.objects.filter(pk=award.pk).update(valid_to=START - timedelta(days=1))

    def test_ranking_band_integrity(self):
        edition = create_fixture(o.RankingEdition, body=self.exam_authority, scheme_code='ranking', edition_year=2026,
                                 category_code='technical')
        result = create_fixture(o.RankingResult, edition=edition, subject=self.campus.id, rank_low=20, rank_high=25)
        with self.assertRaises(IntegrityError), transaction.atomic():
            o.RankingResult.objects.filter(pk=result.pk).update(rank_high=None)

    def test_placement_counts_rates_employer_and_currency(self):
        cohort = create_fixture(o.PlacementCohort, subject=self.org.id, academic_year=self.year,
                                cohort_code='graduated', reporting_basis='institution-report')
        base = dict(cohort=cohort, population_code='tracked', basis_code='same-population')
        count = create_fixture(o.PlacementMetric, **base, metric_code='eligible', unit='count', value=40)
        with self.assertRaisesRegex(ValidationError, 'exceed'):
            create_fixture(o.PlacementMetric, **base, metric_code='placed', unit='count', value=41)
        rate = create_fixture(o.PlacementMetric, **base, metric_code='placement_rate', unit='percent', value=90,
                              denominator=40, denominator_definition='Eligible graduate cohort')
        salary = create_fixture(o.PlacementMetric, **base, metric_code='median_salary', unit='currency', value=100000,
                                currency='INR')
        for pk, values in ((rate.pk, {'denominator': None}), (rate.pk, {'value': 110}),
                           (count.pk, {'value': Decimal('2.5')}), (salary.pk, {'currency': None})):
            with self.assertRaises(IntegrityError), transaction.atomic():
                o.PlacementMetric.objects.filter(pk=pk).update(**values)
        employer = organization('Synthetic Employer', 'employer')
        create_fixture(o.PlacementEmployer, cohort=cohort, employer=employer, relationship_code='recruiter', hire_count=2)

    def test_scholarship_window_eligibility_and_scope(self):
        scheme = create_fixture(o.Scholarship, provider=self.org, code='award', name='Award')
        window = create_fixture(o.ScholarshipWindow, scholarship=scheme, academic_year=self.year, window_code='main',
                                benefit_kind='percent', percentage=50)
        with self.assertRaises(IntegrityError), transaction.atomic():
            o.ScholarshipWindow.objects.filter(pk=window.pk).update(percentage=None)
        create_fixture(o.ScholarshipScope, window=window, scope_kind='universal', scope_key='universal', disposition='include')
        create_fixture(o.ScholarshipScope, window=window, scope_kind='offering', scope_key=f'offering:{self.offering.pk}',
                       target=self.offering.id, disposition='exclude')
        with self.assertRaisesRegex(ValidationError, 'incompatible subtype'):
            create_fixture(o.ScholarshipScope, window=window, scope_kind='geography', scope_key=f'geography:{self.offering.pk}',
                           target=self.offering.id, disposition='exclude')
        create_fixture(o.ScholarshipRule, window=window, rule_code='eligibility', operator='gte', threshold=75, unit='percent')

    def test_facilities_media_content_and_ratings(self):
        facility = create_fixture(o.Facility, code='library', label='Library')
        create_fixture(o.CampusFacility, campus=self.campus, facility=facility, availability='limited', verified_on=START)
        media = dict(campus=self.campus, kind='image', rights_code='explicit-license', is_primary=True)
        create_fixture(o.CampusMedia, **media, asset_key='fixture/front', sort_order=1)
        with self.assertRaisesRegex(ValidationError, 'already has a primary'):
            create_fixture(o.CampusMedia, **media, asset_key='fixture/back', sort_order=2)
        create_fixture(o.CampusContent, campus=self.campus, locale='en', content_code='library', body='Plain text')
        rating = create_fixture(o.RatingObservation, subject=self.org.id, rating_source='synthetic', period_code='2026',
                                raw_value=87, scale_min=0, scale_max=100, method_code='source-original')
        with self.assertRaises(IntegrityError), transaction.atomic():
            o.RatingObservation.objects.filter(pk=rating.pk).update(scale_max=80)

    def test_review_is_private_and_subject_scope_matches(self):
        now = timezone.now()
        base = dict(campus=self.campus, course=self.course, offering=self.offering, rating_score=4,
                    review_text='Synthetic review', reviewer_role='student', created_at=now, updated_at=now,
                    moderation_status='pending')
        count = m.CatalogObject.objects.count()
        review = create_review_fixture(**base)
        self.assertEqual(m.CatalogObject.objects.count(), count)
        with self.assertRaisesRegex(ValidationError, 'does not match'):
            create_review_fixture(**{**base, 'offering': self.other_offering})
        with self.assertRaises(IntegrityError), transaction.atomic():
            o.StudentReview.objects.filter(pk=review.pk).update(moderation_status='approved')
        user = get_user_model().objects.create(username='synthetic-review-moderator')
        o.StudentReview.objects.filter(pk=review.pk).update(moderation_status='approved', moderated_by=user, moderated_at=now)
        with self.assertRaises(ProtectedError):
            user.delete()

    def test_protected_relations_rollback_and_fixture_isolation(self):
        with self.assertRaises(ProtectedError):
            self.year.delete()
        before = m.CatalogObject.objects.count()
        with self.assertRaisesRegex(RuntimeError, 'rollback'), transaction.atomic():
            self.schedule()
            raise RuntimeError('rollback')
        self.assertEqual(m.CatalogObject.objects.count(), before)
        with patch.dict(connection.settings_dict, {'NAME': 'pathup_db_v2'}), self.assertNumQueries(0):
            with self.assertRaises(PermissionDenied):
                self.schedule()
            with self.assertRaises(PermissionDenied):
                create_review_fixture()


class PolicyConcurrencyTests(TransactionTestCase):
    def test_overlapping_policy_writes_are_serialized(self):
        org = organization('Concurrent synthetic authority', 'counselling_authority')
        year = create_fixture(a.AcademicYear, start_year=2026, end_year=2027)
        audience = create_fixture(a.FeeAudience, authority=org, scheme_code='common', category_scope='all',
                                  residency_scope='all', label='Common', definition='Universal fee')
        barrier = Barrier(2, timeout=10)

        def reserve(version):
            try:
                barrier.wait()
                create_fixture(a.FeeDisplayPolicy, scope_key=f'{year.pk}:finder', academic_year=year,
                               fee_audience=audience, cohort_rule='selected', study_year_rule='selected',
                               measurement_basis='annual', policy_version=version, effective_from=START)
                return 'accepted'
            except ValidationError as error:
                self.assertIn('overlaps', str(error))
                return 'conflict'
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(list(pool.map(reserve, (1, 2))), ['accepted', 'conflict'])
        self.assertEqual(a.FeeDisplayPolicy.objects.count(), 1)
