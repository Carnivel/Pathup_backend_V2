from uuid import uuid4

from django.core.validators import RegexValidator
from django.db import models
from django.db.models import Case, F, Q, When
from django.utils import timezone


BINARY_COLLATION = 'utf8mb4_bin'
SHA256_PATTERN = r'^[a-f0-9]{64}$'
COUNTRY_PATTERN = r'^[A-Z]{2}$'


def binary_text(length, **kwargs):
    return models.CharField(max_length=length, db_collation=BINARY_COLLATION, **kwargs)


def hash_field():
    return binary_text(64, validators=[RegexValidator(SHA256_PATTERN)])


def choice_check(field, choices, name):
    return models.CheckConstraint(condition=Q(**{f'{field}__in': choices.values}), name=name)


def interval_check(start, end, name):
    return models.CheckConstraint(condition=Q(**{f'{end}__isnull': True}) | Q(**{f'{end}__gt': F(start)}), name=name)


def year_check():
    return Q(established_year__isnull=True) | Q(established_year__gte=1, established_year__lte=9999)


class ObjectKind(models.TextChoices):
    ORGANIZATION = 'organization'
    ORGANIZATION_ROLE = 'organization_role'
    GEOGRAPHY = 'geography'
    CAMPUS = 'campus'
    IDENTIFIER_SCHEME = 'identifier_scheme'
    ORGANIZATION_IDENTIFIER = 'organization_identifier'
    CAMPUS_IDENTIFIER = 'campus_identifier'
    OFFERING_IDENTIFIER = 'offering_identifier'
    ENTITY_ALIAS = 'entity_alias'
    AFFILIATION = 'affiliation'
    DEGREE = 'degree'
    STREAM = 'stream'
    DISCIPLINE = 'discipline'
    COURSE = 'course'
    OFFERING = 'offering'
    IDENTITY_BINDING = 'identity_binding'
    LEGACY_REFERENCE = 'legacy_reference'
    PUBLIC_ROUTE = 'public_route'
    ACADEMIC_YEAR = 'academic_year'
    EXAM = 'exam'
    EXAM_CYCLE = 'exam_cycle'
    SEAT_SCHEME = 'seat_scheme'
    COUNSELLING_CYCLE = 'counselling_cycle'
    COUNSELLING_ROUND = 'counselling_round'
    QUOTA = 'quota'
    CATEGORY = 'category'
    SEAT_POOL = 'seat_pool'
    SEAT_CLASS = 'seat_class'
    ADMISSION_SCOPE = 'admission_scope'
    ADMISSION_WINDOW = 'admission_window'
    ADMISSION_REQUIREMENT = 'admission_requirement'
    INTAKE = 'intake'
    RANK_LIST = 'rank_list'
    CUTOFF = 'cutoff'
    FEE_AUDIENCE = 'fee_audience'
    FEE_SCHEDULE = 'fee_schedule'
    FEE_COMPONENT = 'fee_component'
    FEE_DISPLAY_POLICY = 'fee_display_policy'
    ACCREDITATION_SCHEME = 'accreditation_scheme'
    ACCREDITATION_AWARD = 'accreditation_award'
    RANKING_EDITION = 'ranking_edition'
    RANKING_RESULT = 'ranking_result'
    PLACEMENT_COHORT = 'placement_cohort'
    PLACEMENT_METRIC = 'placement_metric'
    PLACEMENT_EMPLOYER = 'placement_employer'
    SCHOLARSHIP = 'scholarship'
    SCHOLARSHIP_WINDOW = 'scholarship_window'
    SCHOLARSHIP_SCOPE = 'scholarship_scope'
    SCHOLARSHIP_RULE = 'scholarship_rule'
    FACILITY = 'facility'
    CAMPUS_FACILITY = 'campus_facility'
    CAMPUS_MEDIA = 'campus_media'
    CAMPUS_CONTENT = 'campus_content'
    RATING_OBSERVATION = 'rating_observation'


class CatalogState(models.TextChoices):
    ACTIVE = 'active'
    MERGED = 'merged'
    RETIRED = 'retired'


class CatalogObject(models.Model):
    object_kind = binary_text(64, choices=ObjectKind)
    public_key = models.UUIDField(default=uuid4, unique=True, editable=False)
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    state = binary_text(16, choices=CatalogState, default=CatalogState.ACTIVE)

    class Meta:
        db_table = 'cv2_catalog_object'
        indexes = [models.Index(fields=['object_kind', 'state', 'id'], name='cv2_object_kind_state_ix')]
        constraints = [
            choice_check('object_kind', ObjectKind, 'cv2_object_kind_ck'),
            choice_check('state', CatalogState, 'cv2_object_state_ck'),
        ]


class AnchoredModel(models.Model):
    id = models.OneToOneField(CatalogObject, on_delete=models.PROTECT, primary_key=True,
                              db_column='id', related_name='+')

    class Meta:
        abstract = True


class OrganizationKind(models.TextChoices):
    INSTITUTION = 'institution'
    UNIVERSITY = 'university'
    AWARDING_BODY = 'awarding_body'
    REGULATOR = 'regulator'
    COUNSELLING_AUTHORITY = 'counselling_authority'
    SCHOLARSHIP_PROVIDER = 'scholarship_provider'
    EMPLOYER = 'employer'


class Organization(AnchoredModel):
    object_kind = ObjectKind.ORGANIZATION
    organization_kind = binary_text(32, choices=OrganizationKind)
    legal_name = models.CharField(max_length=255)
    display_name = models.CharField(max_length=255)
    normalized_name = binary_text(255)
    country_code = binary_text(2, validators=[RegexValidator(COUNTRY_PATTERN)])
    website_url = models.URLField(max_length=2048, null=True, blank=True)
    established_year = models.PositiveSmallIntegerField(null=True, blank=True)

    class Meta:
        db_table = 'cv2_organization'
        indexes = [models.Index(fields=['country_code', 'normalized_name'], name='cv2_org_country_name_ix')]
        constraints = [
            choice_check('organization_kind', OrganizationKind, 'cv2_org_kind_ck'),
            models.CheckConstraint(condition=Q(country_code__regex=COUNTRY_PATTERN), name='cv2_org_country_ck'),
            models.CheckConstraint(condition=year_check(), name='cv2_org_year_ck'),
        ]


class RoleCode(models.TextChoices):
    CAMPUS_OPERATOR = 'campus_operator'
    AWARDING_BODY = 'awarding_body'
    IDENTIFIER_ISSUER = 'identifier_issuer'
    REGULATOR = 'regulator'
    COUNSELLING_AUTHORITY = 'counselling_authority'
    SCHOLARSHIP_PROVIDER = 'scholarship_provider'
    EMPLOYER = 'employer'


class OrganizationRole(AnchoredModel):
    object_kind = ObjectKind.ORGANIZATION_ROLE
    organization = models.ForeignKey(Organization, on_delete=models.PROTECT)
    role_code = binary_text(64, choices=RoleCode)

    class Meta:
        db_table = 'cv2_organization_role'
        constraints = [
            models.UniqueConstraint(fields=['organization', 'role_code'], name='cv2_org_role_uq'),
            choice_check('role_code', RoleCode, 'cv2_org_role_ck'),
        ]


class GeographyKind(models.TextChoices):
    COUNTRY = 'country'
    STATE = 'state'
    DISTRICT = 'district'
    CITY = 'city'
    LOCALITY = 'locality'


class Geography(AnchoredModel):
    object_kind = ObjectKind.GEOGRAPHY
    parent = models.ForeignKey('self', null=True, blank=True, on_delete=models.PROTECT)
    kind = binary_text(16, choices=GeographyKind)
    code_system = binary_text(64)
    external_code = binary_text(64)
    label = models.CharField(max_length=255)

    class Meta:
        db_table = 'cv2_geography'
        indexes = [models.Index(fields=['parent', 'kind', 'label'], name='cv2_geo_parent_kind_ix')]
        constraints = [
            models.UniqueConstraint(fields=['code_system', 'external_code'], name='cv2_geo_code_uq'),
            choice_check('kind', GeographyKind, 'cv2_geo_kind_ck'),
            models.CheckConstraint(
                condition=Q(kind=GeographyKind.COUNTRY, parent__isnull=True)
                | (~Q(kind=GeographyKind.COUNTRY) & Q(parent__isnull=False) & ~Q(parent=F('id'))),
                name='cv2_geo_parent_ck',
            ),
        ]


class OwnershipType(models.TextChoices):
    PUBLIC = 'public'
    PRIVATE = 'private'
    AIDED = 'aided'
    PUBLIC_PRIVATE = 'public_private'


class Campus(AnchoredModel):
    object_kind = ObjectKind.CAMPUS
    organization = models.ForeignKey(Organization, on_delete=models.PROTECT)
    campus_code = binary_text(64)
    display_name = models.CharField(max_length=255)
    ownership_type = binary_text(32, choices=OwnershipType)
    country = models.ForeignKey(Geography, on_delete=models.PROTECT, related_name='+')
    state = models.ForeignKey(Geography, on_delete=models.PROTECT, related_name='+')
    district = models.ForeignKey(Geography, on_delete=models.PROTECT, null=True, blank=True, related_name='+')
    city = models.ForeignKey(Geography, on_delete=models.PROTECT, null=True, blank=True, related_name='+')
    address_line1 = models.CharField(max_length=255, null=True, blank=True)
    address_line2 = models.CharField(max_length=255, null=True, blank=True)
    postal_code = binary_text(16, null=True, blank=True)
    maps_url = models.URLField(max_length=2048, null=True, blank=True)
    youtube_url = models.URLField(max_length=2048, null=True, blank=True)
    campus_image = models.CharField(max_length=1024, null=True, blank=True)
    latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    longitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    established_year = models.PositiveSmallIntegerField(null=True, blank=True)
    website_url = models.URLField(max_length=2048, null=True, blank=True)
    public_email = models.EmailField(max_length=254, null=True, blank=True)
    public_phone = models.CharField(max_length=40, null=True, blank=True)

    class Meta:
        db_table = 'cv2_campus'
        indexes = [
            models.Index(fields=['state', 'city', 'ownership_type', 'id'], name='cv2_campus_geo_owner_ix'),
            models.Index(fields=['district', 'id'], name='cv2_campus_district_ix'),
        ]
        constraints = [
            models.UniqueConstraint(fields=['organization', 'campus_code'], name='cv2_campus_org_code_uq'),
            choice_check('ownership_type', OwnershipType, 'cv2_campus_owner_ck'),
            models.CheckConstraint(condition=year_check(), name='cv2_campus_year_ck'),
            models.CheckConstraint(
                condition=Q(latitude__isnull=True, longitude__isnull=True)
                | Q(latitude__isnull=False, longitude__isnull=False,
                    latitude__gte=-90, latitude__lte=90, longitude__gte=-180, longitude__lte=180),
                name='cv2_campus_coordinates_ck',
            ),
        ]


class QualificationLevel(models.TextChoices):
    UNDERGRADUATE = 'undergraduate'
    POSTGRADUATE = 'postgraduate'
    DOCTORAL = 'doctoral'
    POSTSECONDARY = 'postsecondary'


class AwardType(models.TextChoices):
    CERTIFICATE = 'certificate'
    DIPLOMA = 'diploma'
    ADVANCED_DIPLOMA = 'advanced_diploma'
    ASSOCIATE = 'associate'
    BACHELOR = 'bachelor'
    MASTER = 'master'
    DOCTORATE = 'doctorate'


class Degree(AnchoredModel):
    object_kind = ObjectKind.DEGREE
    code = binary_text(64, unique=True)
    title = models.CharField(max_length=255)
    qualification_level = binary_text(32, choices=QualificationLevel)
    award_type = binary_text(32, choices=AwardType)

    class Meta:
        db_table = 'cv2_degree'
        constraints = [
            choice_check('qualification_level', QualificationLevel, 'cv2_degree_level_ck'),
            choice_check('award_type', AwardType, 'cv2_degree_award_ck'),
        ]


class Stream(AnchoredModel):
    object_kind = ObjectKind.STREAM
    code = binary_text(64, unique=True)
    title = models.CharField(max_length=255)

    class Meta:
        db_table = 'cv2_stream'


class Discipline(AnchoredModel):
    object_kind = ObjectKind.DISCIPLINE
    stream = models.ForeignKey(Stream, on_delete=models.PROTECT)
    code = binary_text(64)
    title = models.CharField(max_length=255)
    parent = models.ForeignKey('self', null=True, blank=True, on_delete=models.PROTECT)

    class Meta:
        db_table = 'cv2_discipline'
        constraints = [
            models.UniqueConstraint(fields=['stream', 'code'], name='cv2_discipline_stream_code_uq'),
            models.CheckConstraint(condition=Q(parent__isnull=True) | ~Q(parent=F('id')),
                                   name='cv2_discipline_parent_ck'),
        ]


class Course(AnchoredModel):
    object_kind = ObjectKind.COURSE
    degree = models.ForeignKey(Degree, on_delete=models.PROTECT)
    discipline = models.ForeignKey(Discipline, on_delete=models.PROTECT)
    title = models.CharField(max_length=255)
    standard_duration_months = models.PositiveSmallIntegerField(null=True, blank=True)
    overview = models.TextField(null=True, blank=True)

    class Meta:
        db_table = 'cv2_course'
        indexes = [models.Index(fields=['discipline', 'degree'], name='cv2_course_discipline_deg_ix')]
        constraints = [
            models.UniqueConstraint(fields=['degree', 'discipline'], name='cv2_course_degree_disc_uq'),
            models.CheckConstraint(condition=Q(standard_duration_months__isnull=True)
                                   | Q(standard_duration_months__gt=0), name='cv2_course_duration_ck'),
        ]


class StudyMode(models.TextChoices):
    FULL_TIME = 'full_time'
    PART_TIME = 'part_time'
    DISTANCE = 'distance'
    ONLINE = 'online'
    HYBRID = 'hybrid'


class OfferingStatus(models.TextChoices):
    ACTIVE = 'active'
    SUSPENDED = 'suspended'
    WITHDRAWN = 'withdrawn'


class Offering(AnchoredModel):
    object_kind = ObjectKind.OFFERING
    campus = models.ForeignKey(Campus, on_delete=models.PROTECT)
    course = models.ForeignKey(Course, on_delete=models.PROTECT)
    mode_code = binary_text(32, choices=StudyMode)
    delivery_variant_code = binary_text(64)
    official_title = models.CharField(max_length=255, null=True, blank=True)
    duration_months = models.PositiveSmallIntegerField(null=True, blank=True)
    language_code = binary_text(16, null=True, blank=True)
    offering_status = binary_text(24, choices=OfferingStatus)
    first_year = models.ForeignKey('AcademicYear', on_delete=models.PROTECT, null=True, blank=True, related_name='+')
    last_year = models.ForeignKey('AcademicYear', on_delete=models.PROTECT, null=True, blank=True, related_name='+')

    class Meta:
        db_table = 'cv2_offering'
        indexes = [models.Index(fields=['course', 'offering_status', 'campus', 'id'],
                                name='cv2_offering_course_status_ix')]
        constraints = [
            models.UniqueConstraint(fields=['campus', 'course', 'mode_code', 'delivery_variant_code'],
                                    name='cv2_offering_grain_uq'),
            choice_check('mode_code', StudyMode, 'cv2_offering_mode_ck'),
            choice_check('offering_status', OfferingStatus, 'cv2_offering_status_ck'),
            models.CheckConstraint(condition=Q(duration_months__isnull=True) | Q(duration_months__gt=0),
                                   name='cv2_offering_duration_ck'),
        ]


class IdentifierTarget(models.TextChoices):
    ORGANIZATION = ObjectKind.ORGANIZATION
    CAMPUS = ObjectKind.CAMPUS
    OFFERING = ObjectKind.OFFERING


class ReusePolicy(models.TextChoices):
    EXCLUSIVE_PERMANENT = 'exclusive_permanent'
    EXCLUSIVE_TIME_BOUND = 'exclusive_time_bound'
    NONEXCLUSIVE = 'nonexclusive'


class IdentifierScheme(AnchoredModel):
    object_kind = ObjectKind.IDENTIFIER_SCHEME
    issuer = models.ForeignKey(Organization, on_delete=models.PROTECT)
    code = binary_text(64)
    target_kind = binary_text(64, choices=IdentifierTarget)
    normalization_version = models.PositiveIntegerField()
    reuse_policy = binary_text(24, choices=ReusePolicy)

    class Meta:
        db_table = 'cv2_identifier_scheme'
        constraints = [
            models.UniqueConstraint(fields=['issuer', 'code'], name='cv2_id_scheme_issuer_code_uq'),
            choice_check('target_kind', IdentifierTarget, 'cv2_id_scheme_target_ck'),
            choice_check('reuse_policy', ReusePolicy, 'cv2_id_scheme_reuse_ck'),
            models.CheckConstraint(condition=Q(normalization_version__gt=0), name='cv2_id_scheme_version_ck'),
        ]


class IdentifierSlot(models.Model):
    scheme = models.ForeignKey(IdentifierScheme, on_delete=models.PROTECT)
    normalized_value = binary_text(255)

    class Meta:
        db_table = 'cv2_identifier_slot'
        constraints = [models.UniqueConstraint(fields=['scheme', 'normalized_value'], name='cv2_id_slot_uq')]


class IdentifierStatus(models.TextChoices):
    VERIFIED = 'verified'
    WITHDRAWN = 'withdrawn'


class IdentifierAssignment(AnchoredModel):
    slot = models.ForeignKey(IdentifierSlot, on_delete=models.PROTECT)
    raw_value = models.CharField(max_length=255)
    valid_from = models.DateField()
    valid_to = models.DateField(null=True, blank=True)
    verification_status = binary_text(24, choices=IdentifierStatus)

    class Meta:
        abstract = True
        indexes = [models.Index(fields=['owner', 'valid_to'], name='cv2_%(class)s_owner_ix')]
        constraints = [
            models.UniqueConstraint(fields=['slot', 'owner', 'valid_from'], name='cv2_%(class)s_grain_uq'),
            interval_check('valid_from', 'valid_to', 'cv2_%(class)s_interval_ck'),
            choice_check('verification_status', IdentifierStatus, 'cv2_%(class)s_status_ck'),
            models.CheckConstraint(condition=~Q(verification_status=IdentifierStatus.WITHDRAWN)
                                   | Q(valid_to__isnull=False), name='cv2_%(class)s_withdrawn_ck'),
        ]


class OrganizationIdentifier(IdentifierAssignment):
    object_kind = ObjectKind.ORGANIZATION_IDENTIFIER
    owner = models.ForeignKey(Organization, on_delete=models.PROTECT)

    class Meta(IdentifierAssignment.Meta):
        db_table = 'cv2_organization_identifier'
        indexes = [models.Index(fields=['owner', 'valid_to'], name='cv2_org_id_owner_end_ix')]


class CampusIdentifier(IdentifierAssignment):
    object_kind = ObjectKind.CAMPUS_IDENTIFIER
    owner = models.ForeignKey(Campus, on_delete=models.PROTECT)

    class Meta(IdentifierAssignment.Meta):
        db_table = 'cv2_campus_identifier'
        indexes = [models.Index(fields=['owner', 'valid_to'], name='cv2_campus_id_owner_end_ix')]


class OfferingIdentifier(IdentifierAssignment):
    object_kind = ObjectKind.OFFERING_IDENTIFIER
    owner = models.ForeignKey(Offering, on_delete=models.PROTECT)

    class Meta(IdentifierAssignment.Meta):
        db_table = 'cv2_offering_identifier'
        indexes = [models.Index(fields=['owner', 'valid_to'], name='cv2_offering_id_owner_end_ix')]


class AliasType(models.TextChoices):
    FORMER_NAME = 'former_name'
    ALTERNATIVE_NAME = 'alternative_name'
    ABBREVIATION = 'abbreviation'
    TRANSLITERATION = 'transliteration'


class EntityAlias(AnchoredModel):
    object_kind = ObjectKind.ENTITY_ALIAS
    object = models.ForeignKey(CatalogObject, on_delete=models.PROTECT)
    alias_type = binary_text(32, choices=AliasType)
    label = models.CharField(max_length=255)
    normalized_label = binary_text(255)
    locale = binary_text(16)
    valid_from = models.DateField()
    valid_to = models.DateField(null=True, blank=True)

    class Meta:
        db_table = 'cv2_entity_alias'
        indexes = [models.Index(fields=['alias_type', 'normalized_label', 'locale'], name='cv2_alias_lookup_ix')]
        constraints = [
            models.UniqueConstraint(fields=['object', 'alias_type', 'normalized_label', 'locale', 'valid_from'],
                                    name='cv2_alias_grain_uq'),
            choice_check('alias_type', AliasType, 'cv2_alias_type_ck'),
            interval_check('valid_from', 'valid_to', 'cv2_alias_interval_ck'),
        ]


class AffiliationRole(models.TextChoices):
    AFFILIATING = 'affiliating'
    AWARDING = 'awarding'


class AffiliationScope(models.TextChoices):
    CAMPUS = 'campus'
    OFFERING = 'offering'


class Affiliation(AnchoredModel):
    object_kind = ObjectKind.AFFILIATION
    campus = models.ForeignKey(Campus, on_delete=models.PROTECT)
    awarding_org = models.ForeignKey(Organization, on_delete=models.PROTECT)
    role = binary_text(32, choices=AffiliationRole)
    scope_kind = binary_text(16, choices=AffiliationScope)
    offering = models.ForeignKey(Offering, on_delete=models.PROTECT, null=True, blank=True)
    scope_key = binary_text(96)
    start_on = models.DateField()
    end_on = models.DateField(null=True, blank=True)
    affiliation_code = binary_text(64, null=True, blank=True)

    class Meta:
        db_table = 'cv2_affiliation'
        indexes = [models.Index(fields=['campus', 'role', 'end_on'], name='cv2_affiliation_campus_role_ix')]
        constraints = [
            models.UniqueConstraint(fields=['campus', 'awarding_org', 'role', 'scope_key', 'start_on'],
                                    name='cv2_affiliation_grain_uq'),
            choice_check('role', AffiliationRole, 'cv2_affiliation_role_ck'),
            models.CheckConstraint(
                condition=Q(scope_kind=AffiliationScope.CAMPUS, offering__isnull=True, scope_key='campus')
                | (Q(scope_kind=AffiliationScope.OFFERING, offering__isnull=False) & ~Q(scope_key='campus')),
                name='cv2_affiliation_scope_ck',
            ),
            interval_check('start_on', 'end_on', 'cv2_affiliation_interval_ck'),
        ]


class BindingStatus(models.TextChoices):
    MAPPED = 'mapped'
    EDITORIAL_ONLY = 'editorial_only'
    PENDING = 'pending'
    RETIRED = 'retired'


class IdentityBinding(AnchoredModel):
    object_kind = ObjectKind.IDENTITY_BINDING
    namespace = binary_text(64)
    external_key = binary_text(255)
    object = models.ForeignKey(CatalogObject, on_delete=models.PROTECT, null=True, blank=True)
    status = binary_text(24, choices=BindingStatus)
    decided_at = models.DateTimeField()
    decision_ref = models.CharField(max_length=255, null=True, blank=True)

    class Meta:
        db_table = 'cv2_identity_binding'
        indexes = [models.Index(fields=['object', 'status'], name='cv2_binding_object_status_ix')]
        constraints = [
            models.UniqueConstraint(fields=['namespace', 'external_key'], name='cv2_binding_namespace_key_uq'),
            choice_check('status', BindingStatus, 'cv2_binding_status_ck'),
            models.CheckConstraint(condition=~Q(status=BindingStatus.MAPPED) | Q(object__isnull=False),
                                   name='cv2_binding_target_ck'),
        ]


class ResolutionState(models.TextChoices):
    UNRESOLVED = 'unresolved'
    RESOLVED = 'resolved'


class LegacyReference(AnchoredModel):
    object_kind = ObjectKind.LEGACY_REFERENCE
    namespace = binary_text(64)
    legacy_key = binary_text(255)
    source_snapshot_hash = hash_field()
    resolved_object = models.ForeignKey(CatalogObject, on_delete=models.PROTECT, null=True, blank=True)
    resolution_state = binary_text(24, choices=ResolutionState)

    class Meta:
        db_table = 'cv2_legacy_reference'
        indexes = [models.Index(fields=['resolved_object', 'resolution_state'], name='cv2_legacy_resolved_ix')]
        constraints = [
            models.UniqueConstraint(fields=['namespace', 'legacy_key'], name='cv2_legacy_namespace_key_uq'),
            models.CheckConstraint(
                condition=Q(resolution_state=ResolutionState.UNRESOLVED, resolved_object__isnull=True)
                | (Q(resolution_state=ResolutionState.RESOLVED, resolved_object__isnull=False)
                   & ~Q(resolved_object=F('id'))), name='cv2_legacy_resolution_ck',
            ),
            models.CheckConstraint(condition=Q(source_snapshot_hash__regex=SHA256_PATTERN),
                                   name='cv2_legacy_hash_ck'),
        ]


class RouteState(models.TextChoices):
    SERVE = 'serve'
    REDIRECT = 'redirect'
    WITHDRAWN = 'withdrawn'
    PENDING = 'pending'


class PublicRoute(AnchoredModel):
    object_kind = ObjectKind.PUBLIC_ROUTE
    site = binary_text(64)
    normalized_path = binary_text(2048)
    path_hash = hash_field()
    object = models.ForeignKey(CatalogObject, on_delete=models.PROTECT, null=True, blank=True)
    route_state = binary_text(24, choices=RouteState)
    redirect_to_route = models.ForeignKey('self', on_delete=models.PROTECT, null=True, blank=True)
    effective_at = models.DateTimeField()
    canonical_group = binary_text(64)
    is_canonical = models.BooleanField()
    canonical_slot_key = models.GeneratedField(
        expression=Case(When(is_canonical=True, then=F('canonical_group'))),
        output_field=binary_text(64), db_persist=True, null=True,
    )

    class Meta:
        db_table = 'cv2_public_route'
        indexes = [models.Index(fields=['site', 'canonical_group', 'route_state'], name='cv2_route_group_state_ix')]
        constraints = [
            models.UniqueConstraint(fields=['site', 'path_hash'], name='cv2_route_site_path_uq'),
            models.UniqueConstraint(fields=['site', 'canonical_slot_key'], name='cv2_route_canonical_flag_uq'),
            choice_check('route_state', RouteState, 'cv2_route_state_ck'),
            models.CheckConstraint(
                condition=(Q(route_state=RouteState.REDIRECT, redirect_to_route__isnull=False)
                           & ~Q(redirect_to_route=F('id')))
                | (~Q(route_state=RouteState.REDIRECT) & Q(redirect_to_route__isnull=True)),
                name='cv2_route_redirect_ck',
            ),
            models.CheckConstraint(condition=Q(is_canonical=False) | Q(route_state=RouteState.SERVE),
                                   name='cv2_route_canonical_state_ck'),
            models.CheckConstraint(condition=Q(path_hash__regex=SHA256_PATTERN), name='cv2_route_hash_ck'),
        ]


class PublicRouteCanonical(models.Model):
    site = binary_text(64)
    canonical_group = binary_text(64)
    route = models.OneToOneField(PublicRoute, on_delete=models.PROTECT)

    class Meta:
        db_table = 'cv2_public_route_canonical'
        constraints = [models.UniqueConstraint(fields=['site', 'canonical_group'], name='cv2_route_canonical_slot_uq')]


# Register the phase-specific models after defining their shared anchor.
from . import academic  # noqa: E402, F401
from . import outcomes  # noqa: E402, F401
from . import governance  # noqa: E402, F401
from . import application  # noqa: E402, F401
