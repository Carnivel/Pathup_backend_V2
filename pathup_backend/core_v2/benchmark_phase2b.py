"""Synthetic Phase 2B MySQL workload on the dedicated benchmark schema."""

from concurrent.futures import ThreadPoolExecutor
from datetime import date
import json
import os
import platform
from time import perf_counter

from django.db import connection, connections

from v2_test_targets import PHASE_2B_BENCH_NAMES

from . import academic as a, models as m, outcomes as o
from .benchmark import FixtureLoader, _measure, geography, load_cohort, taxonomy
from .services import create_fixture, require_disposable_database


def one(loader, model, **fields):
    key, = loader.load(model, [fields])
    return key


def dimensions(loader):
    location = geography(loader)
    courses = taxonomy(loader)
    authority = one(loader, m.Organization, organization_kind='regulator', legal_name='Synthetic Authority',
                    display_name='Synthetic Authority', normalized_name='synthetic authority', country_code='XW')
    identifier_scheme = one(loader, m.IdentifierScheme, issuer_id=authority, code='synthetic-campus',
                            target_kind='campus', normalization_version=1, reuse_policy='exclusive_permanent')
    exam = one(loader, a.Exam, authority_id=authority, code='entrance', name='Synthetic Entrance', slug='synthetic-entrance')
    affiliation = one(loader, o.AccreditationScheme, body_id=authority, code='accreditation', name='Synthetic Accreditation',
                      scope_kind='campus', grading_system='letter')
    scholarship = one(loader, o.Scholarship, provider_id=authority, code='scholarship', name='Synthetic Scholarship')
    common = one(loader, a.FeeAudience, authority_id=authority, scheme_code='common', category_scope='all',
                 residency_scope='all', label='Common', definition='Common synthetic tariff')
    years = []
    for number in range(2024, 2028):
        year = one(loader, a.AcademicYear, start_year=number, end_year=number + 1)
        scheme = one(loader, a.SeatScheme, authority_id=authority, scheme_code='entry', edition_code=str(number))
        cycle = one(loader, a.CounsellingCycle, authority_id=authority, academic_year_id=year,
                    seat_scheme_id=scheme, scheme_code='entry')
        exam_cycle = one(loader, a.ExamCycle, exam_id=exam, cycle_year=number, cycle_code='main')
        rank_list = one(loader, a.RankList, exam_cycle_id=exam_cycle, authority_id=authority, list_code='merit',
                        definition='Synthetic candidates ranked by merit', rank_order='lower_is_better')
        rounds = loader.load(a.CounsellingRound, (dict(cycle_id=cycle, round_code=f'round-{r}', sort_order=r,
                                                      round_type='regular') for r in (1, 2)))
        seat_classes = []
        audiences = []
        for j, code in enumerate(('government', 'management', 'nri')):
            quota = one(loader, a.Quota, scheme_id=scheme, code=code, label=code, definition='Scoped synthetic quota',
                        eligibility_rule_code='synthetic')
            category = one(loader, a.Category, scheme_id=scheme, code=f'category-{j}', label=f'Category {j}', definition='Synthetic')
            pool = one(loader, a.SeatPool, scheme_id=scheme, code=f'pool-{j}', label=f'Pool {j}', definition='Synthetic')
            seat_classes.append(one(loader, a.SeatClass, scheme_id=scheme, quota_id=quota,
                                    category_id=category, seat_pool_id=pool))
            audiences.append(one(loader, a.FeeAudience, authority_id=authority, seat_scheme_id=scheme, scheme_code='entry',
                                 quota_id=quota, category_scope=f'category-{j}', residency_scope='overseas' if j == 2 else 'domestic',
                                 label=code, definition='Synthetic tariff audience'))
        window = one(loader, o.ScholarshipWindow, scholarship_id=scholarship, academic_year_id=year,
                     window_code='main', benefit_kind='fixed', amount=18000, currency='INR')
        years.append(dict(number=number, id=year, scheme=scheme, cycle=cycle, exam_cycle=exam_cycle,
                          rank_list=rank_list, rounds=rounds, classes=seat_classes, audiences=[*audiences, common], window=window))
    return location, courses, identifier_scheme, years, affiliation


def load_facts(loader, campus_ids, years, accred_scheme, stride):
    offering_rows = list(m.Offering.objects.filter(campus_id__gte=campus_ids[0], campus_id__lte=campus_ids[-1])
                         .order_by('id').values_list('id', 'campus_id', 'course_id'))
    schedules = []
    admissions = []
    for i, (offering, campus, course) in enumerate(offering_rows[::stride]):
        current = years[i % len(years)]
        admission = i % 3
        billing_audience = (i // 4) % 4
        start = date(current['number'], 6, 1)
        fee = dict(offering_id=offering, academic_year_id=current['id'], cohort_year_id=current['id'],
                   study_year_scope='year-1', tariff_code='base', effective_from=start, currency='INR')
        schedules.append(dict(**fee, fee_audience_id=current['audiences'][billing_audience]))
        if i % 10 == 0:
            schedules.append(dict(**fee, fee_audience_id=current['audiences'][(billing_audience + 1) % 4]))
        if i % 5 == 0:
            older = years[(i + 1) % len(years)]
            admissions.extend((dict(offering_id=offering, year=y, seat=admission, campus=campus, course=course)
                               for y in (current, older)))

    schedule_ids = loader.load(a.FeeSchedule, schedules)
    components = (
        dict(schedule_id=key, component_code=code, variant_code='main', billing_unit=unit,
             status='known', amount=amount, required_flag=required, refundable_flag=refundable)
        for i, key in enumerate(schedule_ids)
        for code, unit, amount, required, refundable in (
            ('tuition', 'year', 24000 + i % 5000 * 20, True, False),
            ('hostel', 'year', 19000 + i % 2000 * 10, False, False),
            ('deposit', 'one_time', 6000, True, True),
        )
    )
    loader.load(a.FeeComponent, components)
    scope_ids = loader.load(a.AdmissionScope, (
        dict(offering_id=row['offering_id'], counselling_cycle_id=row['year']['cycle'],
             seat_scheme_id=row['year']['scheme'], seat_class_id=row['year']['classes'][row['seat']], pathway_code='central')
        for row in admissions
    ))
    loader.load(a.AdmissionRequirement, (
        dict(scope_id=key, group_code='entry', requirement_code='exam', operator_code='requires', exam_cycle_id=row['year']['exam_cycle'])
        for key, row in zip(scope_ids, admissions)
    ))
    loader.load(a.Intake, (
        dict(admission_scope_id=key, intake_type=kind, milestone_code='round-one', seats=20 + i % 50,
             as_of_date=date(admissions[i]['year']['number'], 7, 1))
        for i, key in enumerate(scope_ids) for kind in ('sanctioned', 'announced', 'available')
    ))
    loader.load(a.Cutoff, (
        dict(admission_scope_id=key, counselling_cycle_id=row['year']['cycle'], round_id=round_id,
             rank_list_id=row['year']['rank_list'], opening_rank=100 + i % 500, closing_rank=600 + i % 2500,
             observation_status='known')
        for i, (key, row) in enumerate(zip(scope_ids, admissions)) for round_id in row['year']['rounds']
    ))
    placements = loader.load(o.PlacementCohort, (
        dict(subject_id=key, academic_year_id=years[i % len(years)]['id'], cohort_code='graduate', reporting_basis='annual-report')
        for i, key in enumerate(campus_ids[::4])
    ))
    loader.load(o.PlacementMetric, (
        dict(cohort_id=key, metric_code=metric, value=value, population_code='graduate', basis_code='annual',
             unit=unit, **dimensions)
        for key in placements for metric, value, unit, dimensions in (
            ('eligible', 100, 'count', {}), ('placed', 80, 'count', {}),
            ('placement_rate', 80, 'percent', dict(denominator=100, denominator_definition='Eligible graduates')),
            ('median_salary', 350000, 'currency', dict(currency='INR')),
        )
    ))
    loader.load(o.AccreditationAward, (dict(subject_id=key, scheme_id=accred_scheme, award_key='cycle-1',
                                           award_status='active', grade_code='A', valid_from=date(2024, 1, 1))
                                      for key in campus_ids[::3]))
    loader.load(o.ScholarshipScope, (dict(window_id=years[i % len(years)]['window'], scope_kind='campus',
                                         scope_key=f'campus:{key}', target_id=key, disposition='include')
                                    for i, key in enumerate(campus_ids[::3])))
    return offering_rows[0], years[0]


def lookups(sample):
    (offering, campus, course), year = sample
    audience = year['audiences'][0]
    fee_from = ' FROM cv2_fee_schedule s JOIN cv2_fee_component f ON f.schedule_id=s.id '
    annual = " AND f.component_code='tuition' AND f.billing_unit='year' AND f.status='known'"
    fee_scope = 's.academic_year_id=%s AND s.fee_audience_id=%s AND s.currency=%s'
    return {
        'college_course_fee': ('SELECT f.amount' + fee_from + 'JOIN cv2_offering o ON o.id=s.offering_id '
                               'WHERE o.campus_id=%s AND o.course_id=%s AND ' + fee_scope + annual + ' LIMIT 50',
                               (campus, course, year['id'], audience, 'INR')),
        'year_quota_fee': ('SELECT f.amount' + fee_from + 'WHERE ' + fee_scope + annual + ' LIMIT 50',
                           (year['id'], audience, 'INR')),
        'budget_filter': ('SELECT s.offering_id, f.amount' + fee_from + 'WHERE ' + fee_scope + annual +
                          ' AND f.amount<=%s ORDER BY f.amount LIMIT 50', (year['id'], audience, 'INR', 65000)),
        'course_comparison': ('SELECT o.campus_id, f.amount' + fee_from + 'JOIN cv2_offering o ON o.id=s.offering_id '
                              'WHERE o.course_id=%s AND ' + fee_scope + annual + ' LIMIT 50',
                              (course, year['id'], audience, 'INR')),
        'intake_lookup': ('SELECT i.seats FROM cv2_admission_scope s JOIN cv2_intake i ON i.admission_scope_id=s.id '
                          'WHERE s.offering_id=%s AND s.counselling_cycle_id=%s AND i.intake_type=%s',
                          (offering, year['cycle'], 'sanctioned')),
        'historical_cutoffs': ('SELECT c.opening_rank,c.closing_rank FROM cv2_admission_scope s JOIN cv2_cutoff c '
                               'ON c.admission_scope_id=s.id WHERE s.offering_id=%s AND c.closing_rank BETWEEN %s AND %s',
                               (offering, 500, 2500)),
        'placement_metrics': ('SELECT v.metric_code,v.value FROM cv2_placement_cohort p JOIN cv2_placement_metric v '
                              'ON v.cohort_id=p.id WHERE p.subject_id=%s AND p.academic_year_id=%s', (campus, year['id'])),
        'accreditation_lookup': ('SELECT grade_code FROM cv2_accreditation_award WHERE subject_id=%s AND award_status=%s',
                                 (campus, 'active')),
        'scholarship_applicability': ('SELECT window_id FROM cv2_scholarship_scope WHERE target_id=%s AND disposition=%s',
                                      (campus, 'include')),
    }


def snapshot(stage, elapsed, sample):
    tables = [m.CatalogObject, m.Campus, m.Offering, a.FeeSchedule, a.FeeComponent, a.AdmissionScope, a.AdmissionRequirement,
              a.Intake, a.Cutoff, o.PlacementMetric, o.AccreditationAward, o.ScholarshipScope]
    counts = {model._meta.db_table: model.objects.count() for model in tables}
    results = {}
    with connection.cursor() as cursor:
        cursor.execute('SELECT @@innodb_buffer_pool_size, VERSION()')
        buffer_pool, version = cursor.fetchone()
        cursor.execute('SET SESSION information_schema_stats_expiry=0')
        cursor.execute('ANALYZE TABLE ' + ', '.join(model._meta.db_table for model in tables))
        cursor.fetchall()
        cursor.execute("SELECT SUM(DATA_LENGTH), SUM(INDEX_LENGTH) FROM information_schema.TABLES "
                       "WHERE TABLE_SCHEMA=DATABASE() AND LEFT(TABLE_NAME,4)='cv2_'")
        table_bytes, index_bytes = map(int, cursor.fetchone())
        for name, (sql, params) in lookups(sample).items():
            before = perf_counter()
            cursor.execute(sql, params)
            cursor.fetchall()
            first_ms = (perf_counter() - before) * 1000
            details = _measure(cursor, sql, params)
            cursor.execute('EXPLAIN ANALYZE ' + sql, params)
            details['actual_plan'] = cursor.fetchone()[0]
            details['first_observed_ms'] = round(first_ms, 3)
            results[name] = details
    payload = dict(stage=stage, load_seconds=round(elapsed, 3), counts=counts, table_bytes=table_bytes,
                   index_bytes=index_bytes, mysql=version, innodb_buffer_bytes=buffer_pool,
                   client_platform=platform.platform(), logical_cpus=os.cpu_count(), queries=results)
    print(json.dumps(payload), flush=True)


def concurrent_probe(sample):
    sql, params = lookups(sample)['year_quota_fee']

    def reader():
        try:
            timings = []
            with connection.cursor() as cursor:
                for _ in range(30):
                    start = perf_counter()
                    cursor.execute(sql, params)
                    cursor.fetchall()
                    timings.append((perf_counter() - start) * 1000)
            return timings
        finally:
            connections.close_all()

    def writer():
        try:
            timings = []
            for i in range(30):
                start = perf_counter()
                create_fixture(o.CampusContent, campus_id=sample[0][1], locale='en', content_code=f'concurrent-{i}',
                               body='Synthetic concurrency probe.')
                timings.append((perf_counter() - start) * 1000)
            return timings
        finally:
            connections.close_all()

    from statistics import median, quantiles

    with ThreadPoolExecutor(max_workers=5) as pool:
        readers = [pool.submit(reader) for _ in range(4)]
        writes = pool.submit(writer)
        reads = [value for future in readers for value in future.result()]
        written = writes.result()
    print(json.dumps({'stage': 'concurrent', 'reads': len(reads), 'writes': len(written),
                      'read_median_ms': round(median(reads), 3), 'read_p95_ms': round(quantiles(reads, n=20)[18], 3),
                      'write_median_ms': round(median(written), 3), 'write_p95_ms': round(quantiles(written, n=20)[18], 3)}),
          flush=True)


def run():
    require_disposable_database()
    if connection.settings_dict['NAME'] not in PHASE_2B_BENCH_NAMES or m.CatalogObject.objects.exists():
        raise RuntimeError('The Phase 2B benchmark requires its empty disposable benchmark schema.')
    loader = FixtureLoader()
    start = perf_counter()
    location, courses, scheme, years, accreditation = dimensions(loader)
    _, campuses = load_cohort(loader, 0, 400, 5000, location, courses, scheme)
    sample = load_facts(loader, campuses, years, accreditation, stride=1)
    snapshot('initial', perf_counter() - start, sample)
    start = perf_counter()
    _, campuses = load_cohort(loader, 400, 9600, 95000, location, courses, scheme)
    load_facts(loader, campuses, years, accreditation, stride=4)
    snapshot('stress', perf_counter() - start, sample)
    concurrent_probe(sample)
