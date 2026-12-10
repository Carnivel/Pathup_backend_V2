"""Load synthetic Phase 2A fixtures and measure representative MySQL lookups."""

from itertools import islice
import json
from statistics import median, quantiles
from time import perf_counter
import tracemalloc

from django.db import connection, transaction

from v2_test_targets import PHASE_2A_BENCH_NAMES

from . import models as catalog
from .services import require_disposable_database


BATCH_SIZE = 1000
SMALL_CAMPUSES = 400
SMALL_OFFERINGS = 5000
LARGE_CAMPUSES = 10000
LARGE_OFFERINGS = 100000


class FixtureLoader:
    """Assign anchor IDs ahead of bulk inserts. Only the dedicated benchmark uses this loader."""

    def __init__(self):
        self.next_anchor = 1
        self.writes = 0

    def load(self, model, records):
        ids = []
        source = iter(records)
        while batch := list(islice(source, BATCH_SIZE)):
            keys = range(self.next_anchor, self.next_anchor + len(batch))
            self.next_anchor += len(batch)
            with transaction.atomic():
                catalog.CatalogObject.objects.bulk_create([
                    catalog.CatalogObject(id=key, object_kind=model.object_kind) for key in keys
                ])
                model.objects.bulk_create([model(id_id=key, **fields) for key, fields in zip(keys, batch)])
            ids.extend(keys)
            self.writes += 2
        return ids


def geography(loader):
    country, = loader.load(catalog.Geography, [dict(kind='country', code_system='synthetic',
                                                    external_code='XW', label='Synthetic Country')])
    states = loader.load(catalog.Geography, (
        dict(kind='state', code_system='synthetic', external_code=f'S{i}', label=f'State {i}', parent_id=country)
        for i in range(8)
    ))
    districts = loader.load(catalog.Geography, (
        dict(kind='district', code_system='synthetic', external_code=f'D{i}', label=f'District {i}', parent_id=state)
        for i, state in enumerate(states)
    ))
    cities = loader.load(catalog.Geography, (
        dict(kind='city', code_system='synthetic', external_code=f'C{i}-{j}', label=f'City {i}-{j}', parent_id=district)
        for i, district in enumerate(districts) for j in range(4)
    ))
    return country, states, districts, cities


def taxonomy(loader):
    degree, = loader.load(catalog.Degree, [dict(code='synthetic-bachelors', title='Synthetic Bachelors',
                                               qualification_level='undergraduate', award_type='bachelor')])
    stream, = loader.load(catalog.Stream, [dict(code='synthetic', title='Synthetic Stream')])
    disciplines = loader.load(catalog.Discipline, (
        dict(stream_id=stream, code=f'discipline-{i}', title=f'Discipline {i}') for i in range(250)
    ))
    return loader.load(catalog.Course, (
        dict(degree_id=degree, discipline_id=discipline, title=f'Course {i}', standard_duration_months=48)
        for i, discipline in enumerate(disciplines)
    ))


def load_cohort(loader, first, size, offerings, location, courses, scheme):
    country, states, districts, cities = location
    organizations = loader.load(catalog.Organization, (
        dict(organization_kind='institution', legal_name=f'Synthetic College {n}',
             display_name=f'Synthetic College {n}', normalized_name=f'synthetic college {n}', country_code='XW')
        for n in range(first, first + size)
    ))
    campuses = loader.load(catalog.Campus, (
        dict(organization_id=organization, campus_code='main', display_name=f'Synthetic Campus {n}',
             ownership_type='private', country_id=country, state_id=states[n % 8], district_id=districts[n % 8],
             city_id=cities[(n % 8) * 4 + ((n // 8) % 4)])
        for n, organization in enumerate(organizations, first)
    ))
    catalog.IdentifierSlot.objects.bulk_create([
        catalog.IdentifierSlot(id=n + 1, scheme_id=scheme, normalized_value=f'syn-{n}')
        for n in range(first, first + size)
    ], batch_size=BATCH_SIZE)
    loader.writes += (size + BATCH_SIZE - 1) // BATCH_SIZE
    loader.load(catalog.CampusIdentifier, (
        dict(owner_id=campus, slot_id=n + 1, raw_value=f'SYN-{n}', valid_from='2026-01-01',
             verification_status='verified')
        for n, campus in enumerate(campuses, first)
    ))
    per_campus, remainder = divmod(offerings, size)
    loader.load(catalog.Offering, (
        dict(campus_id=campus, course_id=courses[(i * 7 + offset) % len(courses)], mode_code='full_time',
             delivery_variant_code='standard', duration_months=48, offering_status='active')
        for i, campus in enumerate(campuses) for offset in range(per_campus + (i < remainder))
    ))
    return organizations, campuses


def _measure(cursor, sql, params):
    cursor.execute('EXPLAIN FORMAT=TRADITIONAL ' + sql, params)
    plan = [{field: value for field, value in zip((column[0] for column in cursor.description), row)
             if field in {'table', 'type', 'key', 'rows', 'Extra'}} for row in cursor.fetchall()]
    for _ in range(3):
        cursor.execute(sql, params)
        cursor.fetchall()
    latencies = []
    for _ in range(30):
        start = perf_counter()
        cursor.execute(sql, params)
        result = cursor.fetchall()
        latencies.append((perf_counter() - start) * 1000)
    tracemalloc.start()
    try:
        cursor.execute(sql, params)
        cursor.fetchall()
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    return {
        'selects_per_sample': 1, 'timed_samples': len(latencies), 'rows': len(result),
        'median_ms': round(median(latencies), 3), 'p95_ms': round(quantiles(latencies, n=20)[18], 3),
        'python_peak_bytes_one_fetch': peak, 'plan': plan,
    }


def _snapshot(sizes, phase, seconds, writes, location, courses, seed_org, seed_campus, scheme):
    _, states, districts, cities = location
    searches = {
        'regulatory_identifier': (
            'SELECT i.owner_id FROM cv2_identifier_slot s JOIN cv2_campus_identifier i ON i.slot_id=s.id '
            'WHERE s.scheme_id=%s AND s.normalized_value=%s AND i.valid_from<=%s '
            'AND (i.valid_to IS NULL OR i.valid_to>%s) LIMIT 2', (scheme, 'syn-100', '2026-12-02', '2026-12-02'),
        ),
        'organization_name': (
            'SELECT id FROM cv2_organization WHERE country_code=%s AND normalized_name=%s',
            ('XW', 'synthetic college 100'),
        ),
        'campus_code': (
            'SELECT id FROM cv2_campus WHERE organization_id=%s AND campus_code=%s', (seed_org, 'main'),
        ),
        'course_offerings': (
            'SELECT id,campus_id FROM cv2_offering WHERE course_id=%s AND offering_status=%s '
            'ORDER BY campus_id,id LIMIT 50', (courses[0], 'active'),
        ),
        'campus_offerings': (
            'SELECT id,course_id FROM cv2_offering WHERE campus_id=%s ORDER BY course_id LIMIT 50', (seed_campus,),
        ),
        'campus_geography_facet': (
            'SELECT id FROM cv2_campus WHERE state_id=%s AND city_id=%s AND ownership_type=%s ORDER BY id LIMIT 50',
            (states[0], cities[0], 'private'),
        ),
        'geography_children': (
            'SELECT id,label FROM cv2_geography WHERE parent_id=%s AND kind=%s ORDER BY label', (districts[0], 'city'),
        ),
    }
    with connection.cursor() as cursor:
        cursor.execute('SELECT COUNT(*) FROM cv2_campus')
        actual_campuses = cursor.fetchone()[0]
        cursor.execute('SELECT COUNT(*) FROM cv2_offering')
        actual_offerings = cursor.fetchone()[0]
        if (actual_campuses, actual_offerings) != sizes:
            raise RuntimeError('Synthetic dimensions did not reach the required cohort size.')
        cursor.execute('SET SESSION information_schema_stats_expiry=0')
        cursor.execute('ANALYZE TABLE cv2_catalog_object, cv2_identifier_slot, cv2_campus_identifier, '
                       'cv2_organization, cv2_campus, cv2_offering, cv2_geography')
        cursor.fetchall()
        cursor.execute(
            "SELECT SUM(DATA_LENGTH), SUM(INDEX_LENGTH) FROM information_schema.TABLES "
            "WHERE TABLE_SCHEMA=DATABASE() AND LEFT(TABLE_NAME,4)='cv2_'"
        )
        data_bytes, index_bytes = cursor.fetchone()
        results = {name: _measure(cursor, sql, params) for name, (sql, params) in searches.items()}
    print(json.dumps(dict(phase=phase, campuses=actual_campuses, offerings=actual_offerings,
                          load_seconds=round(seconds, 3), batch_inserts=writes, innodb_data_bytes=int(data_bytes),
                          innodb_secondary_index_bytes=int(index_bytes), queries=results)), flush=True)


def run():
    require_disposable_database()
    if connection.settings_dict['NAME'] not in PHASE_2A_BENCH_NAMES or catalog.CatalogObject.objects.exists():
        raise RuntimeError('Benchmark requires the empty, specifically authorized Phase 2A benchmark schema.')
    loader = FixtureLoader()
    start = perf_counter()
    location = geography(loader)
    courses = taxonomy(loader)
    issuer, = loader.load(catalog.Organization, [dict(organization_kind='regulator', legal_name='Synthetic Regulator',
                                                       display_name='Synthetic Regulator', normalized_name='synthetic regulator',
                                                       country_code='XW')])
    scheme, = loader.load(catalog.IdentifierScheme, [dict(issuer_id=issuer, code='synthetic-campus-identifier',
                                                          target_kind='campus', normalization_version=1,
                                                          reuse_policy='exclusive_permanent')])
    organizations, campuses = load_cohort(loader, 0, SMALL_CAMPUSES, SMALL_OFFERINGS, location, courses, scheme)
    _snapshot((SMALL_CAMPUSES, SMALL_OFFERINGS), 'small', perf_counter() - start, loader.writes,
              location, courses, organizations[100], campuses[100], scheme)
    start, before = perf_counter(), loader.writes
    load_cohort(loader, SMALL_CAMPUSES, LARGE_CAMPUSES - SMALL_CAMPUSES,
                LARGE_OFFERINGS - SMALL_OFFERINGS, location, courses, scheme)
    _snapshot((LARGE_CAMPUSES, LARGE_OFFERINGS), 'stress', perf_counter() - start, loader.writes - before,
              location, courses, organizations[100], campuses[100], scheme)
