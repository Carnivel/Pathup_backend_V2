"""Phase 2A identity validation and writes for synthetic fixtures only."""

from datetime import date, datetime
from hashlib import sha256
import re
import unicodedata
from urllib.parse import unquote

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection, transaction
from django.db.models import Exists, OuterRef, Q

from v2_test_targets import TEST_NAMES

from . import models as catalog
from .facts import lock_fact, validate_fact


TYPED_RECORDS = {
    model.object_kind: model for model in (
        catalog.Organization, catalog.OrganizationRole, catalog.Geography, catalog.Campus,
        catalog.IdentifierScheme, catalog.OrganizationIdentifier, catalog.CampusIdentifier,
        catalog.OfferingIdentifier, catalog.EntityAlias, catalog.Affiliation, catalog.Degree,
        catalog.Stream, catalog.Discipline, catalog.Course, catalog.Offering,
        catalog.IdentityBinding, catalog.LegacyReference, catalog.PublicRoute,
    )
}
for fact_module in (catalog.academic, catalog.outcomes):
    TYPED_RECORDS.update({
        model.object_kind: model for model in vars(fact_module).values()
        if isinstance(model, type) and model.__module__ == fact_module.__name__
        and issubclass(model, catalog.AnchoredModel)
    })
ASSIGNMENTS = {
    catalog.ObjectKind.ORGANIZATION: catalog.OrganizationIdentifier,
    catalog.ObjectKind.CAMPUS: catalog.CampusIdentifier,
    catalog.ObjectKind.OFFERING: catalog.OfferingIdentifier,
}
ALIAS_TARGETS = {
    catalog.ObjectKind.ORGANIZATION, catalog.ObjectKind.CAMPUS, catalog.ObjectKind.GEOGRAPHY,
    catalog.ObjectKind.DEGREE, catalog.ObjectKind.STREAM, catalog.ObjectKind.DISCIPLINE,
    catalog.ObjectKind.COURSE, catalog.ObjectKind.OFFERING,
}
ROUTE_TARGETS = {
    catalog.ObjectKind.ORGANIZATION, catalog.ObjectKind.CAMPUS,
    catalog.ObjectKind.COURSE, catalog.ObjectKind.OFFERING,
}
BINDING_TYPES = {
    'legacy:college': catalog.ObjectKind.CAMPUS,
    'legacy:university': catalog.ObjectKind.ORGANIZATION,
    'legacy:course': catalog.ObjectKind.COURSE,
    'legacy:offering': catalog.ObjectKind.OFFERING,
    'legacy:college_slug': catalog.ObjectKind.CAMPUS,
    'legacy:core_course_slug': catalog.ObjectKind.COURSE,
    'public_course_id': catalog.ObjectKind.COURSE,
}
NUMERIC_BINDINGS = {'legacy:college', 'legacy:university', 'legacy:course', 'legacy:offering', 'public_course_id'}
EDITORIAL_ROUTE_NAMESPACE = 'editorial_route'
SITE_PATTERN = re.compile(r'[a-z0-9][a-z0-9.-]{0,63}\Z')
DECIMAL_KEY = re.compile(r'[1-9][0-9]*\Z')
SHA256_KEY = re.compile(catalog.SHA256_PATTERN)
GEO_PARENTS = {
    catalog.GeographyKind.COUNTRY: set(),
    catalog.GeographyKind.STATE: {catalog.GeographyKind.COUNTRY},
    catalog.GeographyKind.DISTRICT: {catalog.GeographyKind.STATE},
    catalog.GeographyKind.CITY: {catalog.GeographyKind.DISTRICT, catalog.GeographyKind.STATE},
    catalog.GeographyKind.LOCALITY: {catalog.GeographyKind.CITY, catalog.GeographyKind.DISTRICT},
}


def require_disposable_database():
    """Guard fixture and benchmark writes before any database operation."""
    db = connection.settings_dict
    if (settings.SETTINGS_MODULE != 'pathup_backend.settings_v2' or db['NAME'] not in TEST_NAMES
            or db['USER'] != 'pathup_v2_test' or str(db['PORT']) != '13306'
            or db['HOST'] != '127.0.0.1' or db['ENGINE'] != 'django.db.backends.mysql'):
        raise PermissionDenied('Phase 2A writes require an explicitly scoped, disposable MySQL database.')


def _invalid(field, message):
    raise ValidationError({field: message})


def _has_control(text):
    return any(unicodedata.category(char) in {'Cc', 'Cf', 'Cs'} for char in text)


def _identity_text(value, field):
    if not isinstance(value, str) or _has_control(value):
        _invalid(field, 'Expected text without control or formatting characters.')
    return unicodedata.normalize('NFKC', value).strip()


def _normalize_name(value, field):
    normalized = ' '.join(_identity_text(value, field).casefold().split())
    if not normalized or len(normalized) > 255:
        _invalid(field, 'A normalized name must have between 1 and 255 characters.')
    return normalized


def normalize_identifier(value, version):
    """Version 1 folds case and width. Punctuation, interior spaces and zeroes are significant."""
    if version != 1:
        _invalid('normalization_version', 'Unknown identifier normalization version.')
    normalized = _identity_text(value, 'raw_value').casefold()
    if not normalized or len(normalized) > 255:
        _invalid('raw_value', 'A normalized identifier must have between 1 and 255 characters.')
    return normalized


def normalize_route_path(path):
    if not isinstance(path, str) or re.search(r'%(?:2f|5c|25)', path, re.IGNORECASE):
        _invalid('normalized_path', 'An encoded separator or percent sign is ambiguous.')
    try:
        normalized = unicodedata.normalize('NFC', unquote(path, errors='strict'))
    except UnicodeError:
        _invalid('normalized_path', 'Route encoding must be valid UTF-8.')
    if (not normalized.startswith('/') or '//' in normalized or _has_control(normalized)
            or any(character.isspace() or character in '\\?#%' for character in normalized)
            or any(segment in ('.', '..') for segment in normalized.split('/'))):
        _invalid('normalized_path', 'Use a single-rooted internal path without traversal, queries or fragments.')
    normalized = normalized.rstrip('/') or '/'
    if len(normalized) > 2048:
        _invalid('normalized_path', 'Routes may not exceed 2048 characters.')
    return normalized


def _site_key(site):
    normalized = _identity_text(site, 'site').lower()
    if not SITE_PATTERN.fullmatch(normalized):
        _invalid('site', 'Invalid internal site key.')
    return normalized


def editorial_route_key(site, path):
    return sha256(f'{_site_key(site)}\0{normalize_route_path(path)}'.encode()).hexdigest()


def validate_catalog_object(object_id, expected_kind=None, *, require_active=False):
    """Verify exactly one typed row has this anchor and that its kind is correct."""
    typed_presence = {
        f'has_{kind}': Exists(model.objects.filter(pk=OuterRef('pk')))
        for kind, model in TYPED_RECORDS.items()
    }
    anchor = catalog.CatalogObject.objects.annotate(**typed_presence).filter(pk=object_id).first()
    if anchor is None:
        _invalid('object', 'Catalog anchor does not exist.')
    kinds = [kind for kind in TYPED_RECORDS if getattr(anchor, f'has_{kind}')]
    if kinds != [anchor.object_kind] or (expected_kind is not None and anchor.object_kind != expected_kind):
        _invalid('object', 'Catalog anchor and typed records do not agree.')
    if require_active and anchor.state != catalog.CatalogState.ACTIVE:
        _invalid('object', 'An active catalog target is required.')
    return anchor


def _lineage(record):
    seen = set()
    while record is not None:
        if record.pk is not None:
            if record.pk in seen:
                _invalid('parent', 'The hierarchy contains a cycle.')
            seen.add(record.pk)
        yield record
        record = record.parent


def _validate_geography(geography):
    chain = list(_lineage(geography))
    for child, parent in zip(chain, chain[1:]):
        if parent.kind not in GEO_PARENTS[child.kind]:
            _invalid('parent', 'Geography levels cannot be nested in this order.')
    if chain[-1].kind != catalog.GeographyKind.COUNTRY:
        _invalid('parent', 'A geographical hierarchy must terminate at a country.')
    return chain


def _has_role(organization, kinds, role):
    return organization.organization_kind in kinds or catalog.OrganizationRole.objects.filter(
        organization=organization, role_code=role,
    ).exists()


def _validate_campus(campus):
    if not _has_role(campus.organization, {catalog.OrganizationKind.INSTITUTION, catalog.OrganizationKind.UNIVERSITY},
                     catalog.RoleCode.CAMPUS_OPERATOR):
        _invalid('organization', 'The legal organization cannot operate a campus without that role.')
    if campus.country.kind != catalog.GeographyKind.COUNTRY:
        _invalid('country', 'The country field requires a country geography.')
    hierarchy = [
        ('state', campus.state, {catalog.GeographyKind.STATE}, {campus.country_id}),
        ('district', campus.district, {catalog.GeographyKind.DISTRICT}, {campus.state_id, campus.country_id}),
        ('city', campus.city, {catalog.GeographyKind.CITY, catalog.GeographyKind.LOCALITY},
         {campus.state_id, campus.country_id} | ({campus.district_id} if campus.district_id else set())),
    ]
    for field, geography, kinds, expected_ancestors in hierarchy:
        if geography is None:
            continue
        if geography.kind not in kinds or not expected_ancestors.issubset(
            ancestor.pk for ancestor in _validate_geography(geography)[1:]
        ):
            _invalid(field, 'This geography does not belong to the specified campus location.')


def _validate_discipline(discipline):
    if any(parent.stream_id != discipline.stream_id for parent in list(_lineage(discipline))[1:]):
        _invalid('parent', 'Parent disciplines must belong to the same stream.')


def _overlaps(records, start_field, end_field, starts_on, ends_on):
    if ends_on is not None:
        records = records.filter(**{f'{start_field}__lt': ends_on})
    return records.filter(Q(**{f'{end_field}__isnull': True}) | Q(**{f'{end_field}__gt': starts_on}))


def _validate_affiliation(affiliation):
    if not _has_role(affiliation.awarding_org, {catalog.OrganizationKind.UNIVERSITY,
                                               catalog.OrganizationKind.AWARDING_BODY}, catalog.RoleCode.AWARDING_BODY):
        _invalid('awarding_org', 'An awarding organization or an explicit awarding role is required.')
    if affiliation.offering_id is not None and affiliation.offering.campus_id != affiliation.campus_id:
        _invalid('offering', 'The offering must belong to the affiliated campus.')
    expected_scope = f'offering:{affiliation.offering_id}' if affiliation.offering_id is not None else 'campus'
    if affiliation.scope_key != expected_scope:
        _invalid('scope_key', 'The affiliation scope key must identify the selected campus or offering.')
    matching = catalog.Affiliation.objects.filter(campus=affiliation.campus, awarding_org=affiliation.awarding_org,
                                                  role=affiliation.role, scope_key=affiliation.scope_key)
    if not affiliation._state.adding:
        matching = matching.exclude(pk=affiliation.pk)
    if _overlaps(matching, 'start_on', 'end_on', affiliation.start_on, affiliation.end_on).exists():
        _invalid('start_on', 'This affiliation overlaps a recorded interval for the same scope and awarding body.')


def _validate_binding(binding):
    known_kind = BINDING_TYPES.get(binding.namespace)
    if binding.namespace == EDITORIAL_ROUTE_NAMESPACE:
        if (binding.status != catalog.BindingStatus.EDITORIAL_ONLY or binding.object_id
                or not SHA256_KEY.fullmatch(binding.external_key)):
            _invalid('external_key', 'An editorial route binding requires its site/path digest and no catalog target.')
        return
    if known_kind is None:
        _invalid('namespace', 'This identity namespace has no approved Phase 2A resolver.')
    if binding.namespace in NUMERIC_BINDINGS and not DECIMAL_KEY.fullmatch(binding.external_key):
        _invalid('external_key', 'Use an unpadded, positive decimal identity in this namespace.')
    if binding.status == catalog.BindingStatus.EDITORIAL_ONLY and (
        binding.namespace != 'public_course_id' or binding.object_id is not None
    ):
        _invalid('status', 'Editorial-only course IDs cannot also resolve to a catalog object.')
    if binding.object_id is not None:
        validate_catalog_object(binding.object_id, known_kind, require_active=binding.status == catalog.BindingStatus.MAPPED)


def _validate_legacy_reference(reference):
    if reference.namespace not in BINDING_TYPES or not reference.namespace.startswith('legacy:'):
        _invalid('namespace', 'A supported legacy source namespace is required.')
    if reference.namespace in NUMERIC_BINDINGS and not DECIMAL_KEY.fullmatch(reference.legacy_key):
        _invalid('legacy_key', 'Use an unpadded, positive decimal identity in this namespace.')
    if reference.resolved_object_id is not None:
        validate_catalog_object(reference.resolved_object_id, BINDING_TYPES[reference.namespace])


def _validate_route_target(route):
    if route.object_id is not None:
        anchor = validate_catalog_object(route.object_id, require_active=route.route_state == catalog.RouteState.SERVE)
        if anchor.object_kind not in ROUTE_TARGETS:
            _invalid('object', 'This catalog subtype is not a route target.')
    elif route.route_state == catalog.RouteState.SERVE and not catalog.IdentityBinding.objects.filter(
        namespace=EDITORIAL_ROUTE_NAMESPACE, external_key=editorial_route_key(route.site, route.normalized_path),
        status=catalog.BindingStatus.EDITORIAL_ONLY, object__isnull=True,
    ).exists():
        _invalid('object', 'A serving route needs a catalog target or a matching editorial-only binding.')


def _validate_route(route):
    expected_path = normalize_route_path(route.normalized_path)
    if route.normalized_path != expected_path or route.path_hash != sha256(expected_path.encode()).hexdigest():
        _invalid('normalized_path', 'The path and digest must match the normalized route.')
    if route.site != _site_key(route.site):
        _invalid('site', 'The site key must be normalized.')
    _validate_route_target(route)
    if route.route_state != catalog.RouteState.REDIRECT:
        return
    visited = {route.pk}
    target = route.redirect_to_route
    while target is not None:
        if target.pk in visited:
            _invalid('redirect_to_route', 'The redirect would create a cycle.')
        if target.site != route.site:
            _invalid('redirect_to_route', 'Redirect chains must stay within the same site.')
        visited.add(target.pk)
        if target.route_state == catalog.RouteState.SERVE:
            _validate_route_target(target)
            return
        if target.route_state != catalog.RouteState.REDIRECT:
            break
        target = target.redirect_to_route
    _invalid('redirect_to_route', 'Redirect chains must end at a serving route.')


def _validate_identifier_scheme(scheme):
    if not _has_role(scheme.issuer, {catalog.OrganizationKind.REGULATOR, catalog.OrganizationKind.UNIVERSITY,
                                    catalog.OrganizationKind.AWARDING_BODY, catalog.OrganizationKind.COUNSELLING_AUTHORITY},
                     catalog.RoleCode.IDENTIFIER_ISSUER):
        _invalid('issuer', 'The legal organization is not authorized to issue this identifier.')
    if scheme.normalization_version != 1:
        _invalid('normalization_version', 'Unknown identifier normalization version.')


def _validate_alias(alias):
    if validate_catalog_object(alias.object_id).object_kind not in ALIAS_TARGETS:
        _invalid('object', 'This catalog subtype cannot hold a name alias.')


def _validate_degree(degree):
    award_levels = {
        catalog.AwardType.ASSOCIATE: catalog.QualificationLevel.UNDERGRADUATE,
        catalog.AwardType.BACHELOR: catalog.QualificationLevel.UNDERGRADUATE,
        catalog.AwardType.MASTER: catalog.QualificationLevel.POSTGRADUATE,
        catalog.AwardType.DOCTORATE: catalog.QualificationLevel.DOCTORAL,
    }
    suggested_level = award_levels.get(degree.award_type)
    if suggested_level is not None and degree.qualification_level != suggested_level:
        _invalid('qualification_level', 'The qualification level does not match the selected award.')


def _validate_assignment(assignment):
    scheme = assignment.slot.scheme
    if type(assignment) is not ASSIGNMENTS.get(scheme.target_kind):
        _invalid('slot', 'The scheme does not assign identifiers to this owner type.')
    validate_catalog_object(assignment.owner_id, scheme.target_kind, require_active=True)
    if assignment.slot.normalized_value != normalize_identifier(assignment.raw_value, scheme.normalization_version):
        _invalid('raw_value', 'The identifier does not match the normalized slot.')


RELATIONSHIP_VALIDATORS = {
    catalog.Campus: _validate_campus,
    catalog.Geography: _validate_geography,
    catalog.Discipline: _validate_discipline,
    catalog.Affiliation: _validate_affiliation,
    catalog.Degree: _validate_degree,
    catalog.IdentifierScheme: _validate_identifier_scheme,
    catalog.EntityAlias: _validate_alias,
    catalog.LegacyReference: _validate_legacy_reference,
    catalog.IdentityBinding: _validate_binding,
    catalog.PublicRoute: _validate_route,
    **dict.fromkeys(ASSIGNMENTS.values(), _validate_assignment),
}


def validate_record(record):
    """Validate a candidate. Callers persisting changes must use the locking write boundary."""
    if type(record) not in TYPED_RECORDS.values():
        raise TypeError('Expected a typed catalog record.')
    record.full_clean()
    if not record._state.adding:
        validate_catalog_object(record.pk, record.object_kind)
    validator = RELATIONSHIP_VALIDATORS.get(type(record))
    if validator is not None:
        validator(record)
    validate_fact(record)


def _insert(model, fields):
    anchor = catalog.CatalogObject.objects.create(object_kind=model.object_kind)
    record = model(id=anchor, **fields)
    lock_fact(record)
    validate_record(record)
    record.save(force_insert=True)
    return record


def create_fixture(model, **fields):
    """Create a validated typed record and its anchor in one disposable transaction."""
    require_disposable_database()
    if model not in TYPED_RECORDS.values() or model in ASSIGNMENTS.values():
        raise TypeError('Use a supported typed model or the dedicated identifier assignment service.')
    with transaction.atomic():
        if model is catalog.Organization:
            fields['normalized_name'] = _normalize_name(fields.get('legal_name'), 'legal_name')
        elif model is catalog.EntityAlias:
            fields['normalized_label'] = _normalize_name(fields.get('label'), 'label')
        elif model is catalog.Affiliation:
            campus_id = fields.get('campus_id') or fields['campus'].pk
            catalog.Campus.objects.select_for_update().get(pk=campus_id)
            offering_id = fields.get('offering_id') or getattr(fields.get('offering'), 'pk', None)
            fields['scope_key'] = f'offering:{offering_id}' if offering_id is not None else 'campus'
        elif model is catalog.PublicRoute:
            fields['site'] = _site_key(fields.get('site'))
            fields['normalized_path'] = normalize_route_path(fields.get('normalized_path'))
            fields['path_hash'] = sha256(fields['normalized_path'].encode()).hexdigest()
        record = _insert(model, fields)
        if model is catalog.PublicRoute and record.is_canonical:
            _reserve_canonical(record)
        return record


def _reserve_canonical(route):
    slot, _ = catalog.PublicRouteCanonical.objects.select_for_update().get_or_create(
        site=route.site, canonical_group=route.canonical_group, defaults={'route': route},
    )
    if slot.route_id != route.pk:
        _invalid('canonical_group', 'This site and group already have a canonical route.')
    return slot


def validate_canonical_route(route):
    """Validate the flags and slot against the configured canonical route."""
    slot = catalog.PublicRouteCanonical.objects.filter(route=route).first()
    if route.is_canonical and (
        slot is None or (slot.site, slot.canonical_group) != (route.site, route.canonical_group)
        or route.route_state != catalog.RouteState.SERVE
    ) or not route.is_canonical and slot is not None:
        _invalid('canonical_group', 'The route and its canonical slot do not agree.')


def assign_identifier_fixture(scheme, owner, raw_value, valid_from, valid_to=None, *,
                              verification_status=catalog.IdentifierStatus.VERIFIED):
    """Serialize reservations on the normalized identifier and honor the scheme's reuse policy."""
    require_disposable_database()
    if not isinstance(valid_from, date) or isinstance(valid_from, datetime):
        _invalid('valid_from', 'The start must be a calendar date.')
    if valid_to is not None and (not isinstance(valid_to, date) or isinstance(valid_to, datetime) or valid_to <= valid_from):
        _invalid('valid_to', 'The end must be a calendar date after the start.')
    with transaction.atomic():
        namespace = catalog.IdentifierScheme.objects.get(pk=scheme.pk)
        model = ASSIGNMENTS.get(namespace.target_kind)
        if model is None or type(owner) is not TYPED_RECORDS[namespace.target_kind] or owner._state.adding:
            _invalid('owner', 'The owner type does not match the identifier scheme.')
        value = normalize_identifier(raw_value, namespace.normalization_version)
        slot, _ = catalog.IdentifierSlot.objects.select_for_update().get_or_create(scheme=namespace, normalized_value=value)
        existing = model.objects.select_for_update().filter(slot=slot)
        if namespace.reuse_policy == catalog.ReusePolicy.EXCLUSIVE_PERMANENT and existing.exclude(owner=owner).exists():
            _invalid('owner', 'This permanent identifier is reserved to a different owner.')
        if namespace.reuse_policy == catalog.ReusePolicy.NONEXCLUSIVE:
            existing = existing.filter(owner=owner)
        if _overlaps(existing, 'valid_from', 'valid_to', valid_from, valid_to).exists():
            _invalid('valid_from', 'The identifier assignment overlaps a reserved interval.')
        return _insert(model, dict(slot=slot, owner=owner, raw_value=raw_value, valid_from=valid_from,
                                   valid_to=valid_to, verification_status=verification_status))
