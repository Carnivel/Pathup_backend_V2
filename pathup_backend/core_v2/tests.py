from concurrent.futures import ThreadPoolExecutor
from datetime import date
from hashlib import sha256
from threading import Barrier
from unittest.mock import patch

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, close_old_connections, connection, connections, transaction
from django.db.models.deletion import ProtectedError
from django.test import TestCase, TransactionTestCase
from django.utils import timezone

from . import models as catalog
from . import services
from .schema import verify_schema


START = date(2026, 6, 1)
NEXT = date(2027, 6, 1)


def organization(name, kind='institution'):
    return services.create_fixture(catalog.Organization, legal_name=name, display_name=name,
                                   organization_kind=kind, country_code='IN')


def identifier_scheme(issuer, policy, target='organization'):
    return services.create_fixture(catalog.IdentifierScheme, issuer=issuer, code=f'{target}-{policy}',
                                   reuse_policy=policy, target_kind=target, normalization_version=1)


def geo(kind, key, parent=None):
    return services.create_fixture(catalog.Geography, kind=kind, code_system='synthetic',
                                   label=key, external_code=key, parent=parent)


class IdentityTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.org = organization('Synthetic School')
        cls.other = organization('Synthetic School')
        cls.issuer = organization('Synthetic Issuer', 'regulator')
        cls.university = organization('Synthetic University', 'university')
        cls.country = geo('country', 'country')
        cls.state = geo('state', 'state', cls.country)
        cls.district = geo('district', 'district', cls.state)
        cls.city = geo('city', 'city', cls.district)
        cls.campus = cls.make_campus('north')
        cls.second_campus = cls.make_campus('south')
        cls.stream = services.create_fixture(catalog.Stream, code='science', title='Science')
        cls.discipline = services.create_fixture(catalog.Discipline, stream=cls.stream, code='math', title='Mathematics')
        cls.degree = services.create_fixture(catalog.Degree, code='bsc', title='BSc',
                                             qualification_level='undergraduate', award_type='bachelor')
        cls.course = services.create_fixture(catalog.Course, degree=cls.degree, discipline=cls.discipline, title='BSc Math')
        cls.offering = services.create_fixture(catalog.Offering, campus=cls.campus, course=cls.course,
                                                mode_code='full_time', delivery_variant_code='standard',
                                                offering_status='active')

    @classmethod
    def make_campus(cls, campus_code, **overrides):
        return services.create_fixture(catalog.Campus, **{
            'organization': cls.org, 'campus_code': campus_code, 'display_name': campus_code,
            'country': cls.country, 'state': cls.state, 'district': cls.district, 'city': cls.city,
            'ownership_type': 'private', **overrides,
        })

    def make_route(self, path, **overrides):
        return services.create_fixture(catalog.PublicRoute, **{
            'site': 'main', 'normalized_path': path, 'object': self.course.id,
            'route_state': 'serve', 'canonical_group': 'course', 'is_canonical': False,
            'effective_at': timezone.now(), **overrides,
        })

    def make_anchor(self, kind):
        return catalog.CatalogObject.objects.create(object_kind=kind)

    def test_metadata_matches_all_mysql_tables_constraints_and_indexes(self):
        self.assertEqual(len(verify_schema()), 87)

    def test_same_name_institutions_and_multiple_campuses_are_independent(self):
        scheme = identifier_scheme(self.issuer, 'exclusive_permanent')
        first = services.assign_identifier_fixture(scheme, self.org, '  ＡＢ-001  ', START)
        second = services.assign_identifier_fixture(scheme, self.other, 'AB-002', START)
        self.assertEqual(self.org.normalized_name, self.other.normalized_name)
        self.assertNotEqual(first.owner_id, second.owner_id)
        self.assertEqual(first.slot.normalized_value, 'ab-001')
        self.assertNotEqual(first.raw_value, first.slot.normalized_value)
        self.assertEqual(catalog.Campus.objects.filter(organization=self.org).count(), 2)

    def test_alternative_names_get_normalized_and_do_not_resolve_by_name_alone(self):
        first = services.create_fixture(catalog.EntityAlias, object=self.org.id, alias_type='alternative_name',
                                        label=' SYNTHETIC   School ', locale='en', valid_from=START)
        second = services.create_fixture(catalog.EntityAlias, object=self.other.id, alias_type='alternative_name',
                                         label='Synthetic School', locale='en', valid_from=START)
        self.assertEqual(first.normalized_label, second.normalized_label)
        self.assertNotEqual(first.object_id, second.object_id)

    def test_duplicate_and_permanent_identifier_conflict_roll_back(self):
        scheme = identifier_scheme(self.issuer, 'exclusive_permanent')
        services.assign_identifier_fixture(scheme, self.org, 'REG-01', START, NEXT)
        count = catalog.CatalogObject.objects.count()
        with self.assertRaisesRegex(ValidationError, 'overlaps'):
            services.assign_identifier_fixture(scheme, self.org, 'reg-01', START)
        with self.assertRaisesRegex(ValidationError, 'different owner'):
            services.assign_identifier_fixture(scheme, self.other, 'reg-01', NEXT)
        self.assertEqual(catalog.CatalogObject.objects.count(), count)

    def test_time_bound_reuse_allows_adjacent_intervals_and_checks_withdrawal(self):
        scheme = identifier_scheme(self.issuer, 'exclusive_time_bound')
        first = services.assign_identifier_fixture(scheme, self.org, 'REG-02', START, NEXT,
                                                   verification_status='withdrawn')
        with self.assertRaisesRegex(ValidationError, 'overlaps'):
            services.assign_identifier_fixture(scheme, self.other, 'REG-02', START)
        later = services.assign_identifier_fixture(scheme, self.other, 'REG-02', NEXT)
        self.assertEqual(first.slot_id, later.slot_id)
        with self.assertRaisesRegex(ValidationError, 'after the start'):
            services.assign_identifier_fixture(scheme, self.org, 'invalid-period', NEXT, START)
        self.assertFalse(catalog.IdentifierSlot.objects.filter(normalized_value='invalid-period').exists())
        with self.assertRaises(ValidationError):
            services.assign_identifier_fixture(scheme, self.org, 'withdrawn-open', START,
                                               verification_status='withdrawn')
        self.assertFalse(catalog.IdentifierSlot.objects.filter(normalized_value='withdrawn-open').exists())

    def test_nonexclusive_distinct_owners_can_share_the_same_start_date(self):
        scheme = identifier_scheme(self.issuer, 'nonexclusive', 'campus')
        first = services.assign_identifier_fixture(scheme, self.campus, 'SHARED', START)
        second = services.assign_identifier_fixture(scheme, self.second_campus, 'shared', START)
        self.assertEqual(first.slot_id, second.slot_id)
        self.assertNotEqual(first.owner_id, second.owner_id)
        with self.assertRaisesRegex(ValidationError, 'overlaps'):
            services.assign_identifier_fixture(scheme, self.campus, 'shared', NEXT)
        with self.assertRaises(IntegrityError), transaction.atomic():
            catalog.CampusIdentifier.objects.bulk_create([
                catalog.CampusIdentifier(id=self.make_anchor('campus_identifier'), owner=self.campus,
                                         slot=first.slot, raw_value='SHARED', valid_from=START,
                                         verification_status='verified'),
            ])

    def test_identifier_type_and_normalization_version_are_validated(self):
        scheme = identifier_scheme(self.issuer, 'exclusive_permanent', 'offering')
        with self.assertRaisesRegex(ValidationError, 'owner type'):
            services.assign_identifier_fixture(scheme, self.campus, 'WRONG', START)
        valid = services.assign_identifier_fixture(scheme, self.offering, 'OWN-0007', START)
        self.assertEqual(valid.slot.normalized_value, 'own-0007')
        with self.assertRaises(ValidationError):
            services.normalize_identifier('code', 999)
        with self.assertRaises(ValidationError):
            services.normalize_identifier('abc\x00', 1)

    def test_database_rejects_duplicate_courses_and_offerings_directly(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            catalog.Course.objects.create(id=self.make_anchor('course'), degree=self.degree,
                                          discipline=self.discipline, title='Duplicate')
        with self.assertRaises(IntegrityError), transaction.atomic():
            catalog.Offering.objects.create(id=self.make_anchor('offering'), campus=self.campus,
                                            course=self.course, mode_code='full_time',
                                            delivery_variant_code='standard', offering_status='active')

    def test_coordinates_and_invalid_enum_are_rejected_by_database(self):
        for values in ({'latitude': 91, 'longitude': 73}, {'latitude': 15}, {'ownership_type': 'unknown-code'}):
            with self.subTest(values=values), self.assertRaises(IntegrityError), transaction.atomic():
                catalog.Campus.objects.filter(pk=self.campus.pk).update(**values)

    def test_hierarchies_and_proposed_geographic_cycle(self):
        with self.assertRaisesRegex(ValidationError, 'cannot be nested'):
            geo('district', 'invalid-district', self.country)
        outside_state = geo('state', 'outside-state', self.country)
        with self.assertRaisesRegex(ValidationError, 'specified campus location'):
            self.make_campus('bad-geo', state=outside_state)
        self.state.parent = self.district
        with self.assertRaisesRegex(ValidationError, 'cycle'):
            services.validate_record(self.state)
        with self.assertRaises(IntegrityError), transaction.atomic():
            catalog.Geography.objects.filter(pk=self.state.pk).update(parent_id=self.state.pk)

    def test_discipline_parent_and_cycles(self):
        other_stream = services.create_fixture(catalog.Stream, code='other', title='Other')
        with self.assertRaisesRegex(ValidationError, 'same stream'):
            services.create_fixture(catalog.Discipline, stream=other_stream, parent=self.discipline,
                                    code='wrong', title='Wrong')
        child = services.create_fixture(catalog.Discipline, stream=self.stream, parent=self.discipline,
                                        code='child', title='Child')
        self.discipline.parent = child
        with self.assertRaisesRegex(ValidationError, 'cycle'):
            services.validate_record(self.discipline)

    def test_affiliation_validates_authority_campus_scope_and_interval(self):
        base = dict(campus=self.campus, awarding_org=self.university, role='awarding', start_on=START)
        first = services.create_fixture(catalog.Affiliation, **base, scope_kind='campus', end_on=NEXT)
        self.assertEqual(first.scope_key, 'campus')
        linked = services.create_fixture(catalog.Affiliation, **base, scope_kind='offering', offering=self.offering)
        self.assertEqual(linked.scope_key, f'offering:{self.offering.pk}')
        with self.assertRaisesRegex(ValidationError, 'affiliated campus'):
            services.create_fixture(catalog.Affiliation, **{**base, 'campus': self.second_campus},
                                    scope_kind='offering', offering=self.offering)
        with self.assertRaisesRegex(ValidationError, 'overlaps'):
            services.create_fixture(catalog.Affiliation, **{**base, 'start_on': date(2027, 5, 1)}, scope_kind='campus')
        with self.assertRaisesRegex(ValidationError, 'awarding organization'):
            services.create_fixture(catalog.Affiliation, **{**base, 'awarding_org': self.issuer}, scope_kind='campus')

    def test_legacy_bindings_check_subtypes_and_preserve_namespaces(self):
        at = timezone.now()
        services.create_fixture(catalog.IdentityBinding, namespace='legacy:college', external_key='21',
                                object=self.campus.id, status='mapped', decided_at=at)
        services.create_fixture(catalog.IdentityBinding, namespace='public_course_id', external_key='21',
                                object=self.course.id, status='mapped', decided_at=at)
        with self.assertRaisesRegex(ValidationError, 'typed records do not agree'):
            services.create_fixture(catalog.LegacyReference, namespace='legacy:offering', legacy_key='12',
                                    source_snapshot_hash='a' * 64, resolved_object=self.course.id,
                                    resolution_state='resolved')
        ref = services.create_fixture(catalog.LegacyReference, namespace='legacy:course', legacy_key='12',
                                      source_snapshot_hash='a' * 64, resolution_state='unresolved')
        self.assertIsNone(ref.resolved_object_id)

    def test_canonical_routes_are_unique_at_the_database_and_service_boundaries(self):
        route = self.make_route('/courses/%39/', is_canonical=True)
        self.assertEqual(route.normalized_path, '/courses/9')
        services.validate_canonical_route(route)
        with self.assertRaises(ValidationError):
            self.make_route('/courses/other', is_canonical=True)
        normal = self.make_route('/courses/other')
        with self.assertRaises(IntegrityError), transaction.atomic():
            catalog.PublicRoute.objects.filter(pk=normal.pk).update(is_canonical=True)
        with self.assertRaises(IntegrityError), transaction.atomic():
            catalog.PublicRouteCanonical.objects.create(site='main', canonical_group='course', route=normal)
        catalog.PublicRouteCanonical.objects.create(site='main', canonical_group='wrong-group', route=normal)
        with self.assertRaisesRegex(ValidationError, 'canonical slot do not agree'):
            services.validate_canonical_route(normal)

    def test_route_redirect_cycles_sites_and_editorial_binding(self):
        final = self.make_route('/destination')
        redirect = self.make_route('/source', route_state='redirect', redirect_to_route=final, object=None)
        final.route_state = 'redirect'
        final.redirect_to_route = redirect
        with self.assertRaisesRegex(ValidationError, 'cycle'):
            services.validate_record(final)
        with self.assertRaisesRegex(ValidationError, 'same site'):
            self.make_route('/other-site', site='other', route_state='redirect', redirect_to_route=redirect, object=None)
        path = '/courses/editorial'
        with self.assertRaisesRegex(ValidationError, 'matching editorial'):
            self.make_route(path, object=None)
        services.create_fixture(catalog.IdentityBinding, namespace=services.EDITORIAL_ROUTE_NAMESPACE,
                                external_key=services.editorial_route_key('main', path), status='editorial_only',
                                decided_at=timezone.now())
        self.assertIsNone(self.make_route(path, object=None).object_id)
        for unusable in ('//host/path', '/%2f/unsafe', '/%2E%2E/a', '/a?x=y', '/a%255C'):
            with self.subTest(path=unusable), self.assertRaises(ValidationError):
                services.normalize_route_path(unusable)

    def test_catalog_object_requires_exactly_one_matching_subtype(self):
        empty = self.make_anchor('course')
        with self.assertRaises(ValidationError):
            services.validate_catalog_object(empty.pk)
        catalog.Stream.objects.create(id=self.course.id, code='wrong-subtype', title='Wrong')
        with self.assertRaisesRegex(ValidationError, 'typed records do not agree'):
            services.validate_catalog_object(self.course.pk)

    def test_protected_relationships_and_transaction_rollback(self):
        with self.assertRaises(ProtectedError):
            self.campus.delete()
        with self.assertRaises(ProtectedError):
            self.course.id.delete()
        with self.assertRaises(IntegrityError), transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute('DELETE FROM cv2_campus WHERE id=%s', (self.campus.pk,))
        before = catalog.CatalogObject.objects.count()
        with self.assertRaisesRegex(RuntimeError, 'rollback probe'), transaction.atomic():
            organization('Rollback Candidate')
            raise RuntimeError('rollback probe')
        self.assertEqual(catalog.CatalogObject.objects.count(), before)

    def test_writes_fail_before_querying_outside_disposable_targets(self):
        for name in ('pathup_db', 'pathup_db_v2'):
            with patch.dict(connection.settings_dict, {'NAME': name}), self.assertNumQueries(0):
                with self.assertRaises(PermissionDenied):
                    organization('Forbidden')


class IdentifierConcurrencyTests(TransactionTestCase):
    def test_concurrent_exclusive_assignment_serializes_normalized_slot(self):
        issuer = organization('Concurrency Issuer', 'regulator')
        scheme = identifier_scheme(issuer, 'exclusive_time_bound')
        owners = (organization('First synthetic owner'), organization('Second synthetic owner'))
        start = Barrier(2, timeout=10)

        def attempt(owner):
            close_old_connections()
            try:
                start.wait()
                services.assign_identifier_fixture(scheme, owner, 'CNT-001', START)
                return 'accepted'
            except ValidationError as error:
                self.assertIn('overlaps', str(error))
                return 'conflict'
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as workers:
            self.assertCountEqual(list(workers.map(attempt, owners)), ['accepted', 'conflict'])
        self.assertEqual(catalog.IdentifierSlot.objects.filter(scheme=scheme).count(), 1)
        self.assertEqual(catalog.OrganizationIdentifier.objects.filter(slot__scheme=scheme).count(), 1)
