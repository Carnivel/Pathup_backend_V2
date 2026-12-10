from django.conf import settings
from django.db import models
from django.db.models import F, Q
from django.db.models.functions import Floor
from django.db.models.lookups import Exact

from .academic import CURRENCY_PATTERN, ordered, protected
from .models import AnchoredModel, ObjectKind, binary_text, choice_check


class AccreditationSchemeScopeKind(models.TextChoices):
    ORGANIZATION = "organization"
    CAMPUS = "campus"
    OFFERING = "offering"

class AccreditationScheme(AnchoredModel):
    object_kind = ObjectKind.ACCREDITATION_SCHEME
    body = protected("Organization")
    code = binary_text(64)
    name = models.CharField(max_length=255)
    scope_kind = binary_text(64, choices=AccreditationSchemeScopeKind)
    grading_system = binary_text(64)

    class Meta:
        db_table = "cv2_accreditation_scheme"
        constraints = [
            models.UniqueConstraint(fields=["body", "code"], name="cv2_accred_scheme_uq1"),
            choice_check("scope_kind", AccreditationSchemeScopeKind, "cv2_accred_scheme_scope_kind_ck"),
        ]


class AccreditationAwardAwardStatus(models.TextChoices):
    ACTIVE = "active"
    EXPIRED = "expired"
    REVOKED = "revoked"
    SUSPENDED = "suspended"

class AccreditationAward(AnchoredModel):
    object_kind = ObjectKind.ACCREDITATION_AWARD
    subject = protected("CatalogObject")
    scheme = protected("AccreditationScheme")
    award_key = binary_text(96)
    award_status = binary_text(24, choices=AccreditationAwardAwardStatus)
    grade_code = binary_text(32, null=True, blank=True)
    score = models.DecimalField(max_digits=12, decimal_places=4, null=True, blank=True)
    certificate_ref = models.CharField(max_length=255, null=True, blank=True)
    valid_from = models.DateField()
    valid_to = models.DateField(null=True, blank=True)

    class Meta:
        db_table = "cv2_accreditation_award"
        constraints = [
            models.UniqueConstraint(fields=["subject", "scheme", "award_key"], name="cv2_accred_award_uq1"),
            ordered("valid_from", "valid_to", "cv2_accred_award_valid_to_ck"),
            choice_check("award_status", AccreditationAwardAwardStatus, "cv2_accred_award_award_status_ck"),
        ]
        indexes = [
            models.Index(fields=["scheme", "award_status", "valid_to", "subject"], name="cv2_accred_award_ix1"),
        ]


class RankingEdition(AnchoredModel):
    object_kind = ObjectKind.RANKING_EDITION
    body = protected("Organization")
    scheme_code = binary_text(64)
    edition_year = models.PositiveSmallIntegerField()
    category_code = binary_text(64)

    class Meta:
        db_table = "cv2_ranking_edition"
        constraints = [
            models.UniqueConstraint(fields=["body", "scheme_code", "edition_year", "category_code"], name="cv2_ranking_edition_uq1"),
            models.CheckConstraint(condition=Q(edition_year__range=(1, 9999)), name="cv2_ranking_edition_year_ck"),
        ]


class RankingResult(AnchoredModel):
    object_kind = ObjectKind.RANKING_RESULT
    edition = protected("RankingEdition")
    subject = protected("CatalogObject")
    rank_low = models.PositiveIntegerField(null=True, blank=True)
    rank_high = models.PositiveIntegerField(null=True, blank=True)
    score = models.DecimalField(max_digits=12, decimal_places=4, null=True, blank=True)

    class Meta:
        db_table = "cv2_ranking_result"
        constraints = [
            models.UniqueConstraint(fields=["edition", "subject"], name="cv2_ranking_result_uq1"),
            models.CheckConstraint(condition=Q(rank_low__isnull=True, rank_high__isnull=True) | Q(rank_low__isnull=False, rank_high__isnull=False, rank_low__gt=0, rank_high__gte=F('rank_low')), name="cv2_ranking_result_band_ck"),
        ]
        indexes = [
            models.Index(fields=["edition", "rank_low", "subject"], name="cv2_ranking_result_ix1"),
        ]


class PlacementCohort(AnchoredModel):
    object_kind = ObjectKind.PLACEMENT_COHORT
    subject = protected("CatalogObject")
    academic_year = protected("AcademicYear")
    cohort_code = binary_text(64)
    reporting_basis = binary_text(64)
    period_start = models.DateField(null=True, blank=True)
    period_end = models.DateField(null=True, blank=True)

    class Meta:
        db_table = "cv2_placement_cohort"
        constraints = [
            models.UniqueConstraint(fields=["subject", "academic_year", "cohort_code", "reporting_basis"], name="cv2_placement_cohort_uq1"),
            ordered("period_start", "period_end", "cv2_placement_cohort_period_end_ck"),
        ]


class PlacementMetricUnit(models.TextChoices):
    COUNT = "count"
    PERCENT = "percent"
    CURRENCY = "currency"


class PlacementMetricMetricCode(models.TextChoices):
    ELIGIBLE = "eligible"
    PARTICIPATING = "participating"
    PLACED = "placed"
    PLACEMENT_RATE = "placement_rate"
    AVERAGE_SALARY = "average_salary"
    MEDIAN_SALARY = "median_salary"
    HIGHEST_SALARY = "highest_salary"

class PlacementMetric(AnchoredModel):
    object_kind = ObjectKind.PLACEMENT_METRIC
    cohort = protected("PlacementCohort")
    metric_code = binary_text(64, choices=PlacementMetricMetricCode)
    population_code = binary_text(64)
    basis_code = binary_text(64)
    value = models.DecimalField(max_digits=20, decimal_places=4)
    unit = binary_text(24, choices=PlacementMetricUnit)
    currency = binary_text(3, null=True, blank=True)
    denominator = models.PositiveIntegerField(null=True, blank=True)
    denominator_definition = models.TextField(null=True, blank=True)

    class Meta:
        db_table = "cv2_placement_metric"
        constraints = [
            models.UniqueConstraint(fields=["cohort", "metric_code", "population_code", "basis_code"], name="cv2_placement_metric_uq1"),
            choice_check("unit", PlacementMetricUnit, "cv2_placement_metric_unit_ck"),
            choice_check("metric_code", PlacementMetricMetricCode, "cv2_placement_metric_metric_code_ck"),
            models.CheckConstraint(condition=Q(value__gte=0), name="cv2_placement_metric_positive_ck"),
            models.CheckConstraint(condition=Q(denominator__isnull=True) | Q(denominator__gt=0), name="cv2_placement_metric_denominator_ck"),
            models.CheckConstraint(condition=Q(unit='currency', currency__isnull=False, currency__regex=CURRENCY_PATTERN) | (~Q(unit='currency') & Q(currency__isnull=True)), name="cv2_placement_metric_currency_ck"),
            models.CheckConstraint(condition=(Q(metric_code__in=('eligible', 'participating', 'placed'), unit='count') & Exact(Floor(F('value')), F('value'))) | Q(metric_code='placement_rate', unit='percent', value__lte=100, denominator__isnull=False, denominator_definition__isnull=False) | Q(metric_code__in=('average_salary', 'median_salary', 'highest_salary'), unit='currency'), name="cv2_placement_metric_unit_shape_ck"),
        ]


class PlacementEmployer(AnchoredModel):
    object_kind = ObjectKind.PLACEMENT_EMPLOYER
    cohort = protected("PlacementCohort")
    employer = protected("Organization")
    relationship_code = binary_text(64)
    hire_count = models.PositiveIntegerField(null=True, blank=True)

    class Meta:
        db_table = "cv2_placement_employer"
        constraints = [
            models.UniqueConstraint(fields=["cohort", "employer", "relationship_code"], name="cv2_placement_employer_uq1"),
        ]


class Scholarship(AnchoredModel):
    object_kind = ObjectKind.SCHOLARSHIP
    provider = protected("Organization")
    code = binary_text(64)
    name = models.CharField(max_length=255)
    official_url = models.URLField(max_length=2048, null=True, blank=True)

    class Meta:
        db_table = "cv2_scholarship"
        constraints = [
            models.UniqueConstraint(fields=["provider", "code"], name="cv2_scholarship_uq1"),
        ]


class ScholarshipWindow(AnchoredModel):
    object_kind = ObjectKind.SCHOLARSHIP_WINDOW
    scholarship = protected("Scholarship")
    academic_year = protected("AcademicYear")
    window_code = binary_text(64)
    opens_at = models.DateTimeField(null=True, blank=True)
    closes_at = models.DateTimeField(null=True, blank=True)
    benefit_kind = binary_text(24)
    amount = models.DecimalField(max_digits=16, decimal_places=2, null=True, blank=True)
    currency = binary_text(3, null=True, blank=True)
    percentage = models.DecimalField(max_digits=7, decimal_places=4, null=True, blank=True)
    application_url = models.URLField(max_length=2048, null=True, blank=True)

    class Meta:
        db_table = "cv2_scholarship_window"
        constraints = [
            models.UniqueConstraint(fields=["scholarship", "academic_year", "window_code"], name="cv2_scholarship_window_uq1"),
            ordered("opens_at", "closes_at", "cv2_scholarship_window_closes_at_ck"),
            models.CheckConstraint(condition=Q(benefit_kind='fixed', amount__isnull=False, amount__gte=0, currency__isnull=False, currency__regex=CURRENCY_PATTERN, percentage__isnull=True) | Q(benefit_kind='percent', amount__isnull=True, currency__isnull=True, percentage__isnull=False, percentage__range=(0, 100)) | Q(benefit_kind__in=('variable', 'in_kind'), amount__isnull=True, currency__isnull=True, percentage__isnull=True), name="cv2_scholarship_window_benefit_ck"),
        ]
        indexes = [
            models.Index(fields=["academic_year", "closes_at", "id"], name="cv2_scholarship_window_ix1"),
        ]


class ScholarshipScopeScopeKind(models.TextChoices):
    ORGANIZATION = "organization"
    CAMPUS = "campus"
    OFFERING = "offering"
    COURSE = "course"
    GEOGRAPHY = "geography"
    UNIVERSAL = "universal"


class ScholarshipScopeDisposition(models.TextChoices):
    INCLUDE = "include"
    EXCLUDE = "exclude"

class ScholarshipScope(AnchoredModel):
    object_kind = ObjectKind.SCHOLARSHIP_SCOPE
    window = protected("ScholarshipWindow")
    scope_kind = binary_text(24, choices=ScholarshipScopeScopeKind)
    scope_key = binary_text(96)
    target = protected("CatalogObject", null=True, blank=True)
    disposition = binary_text(16, choices=ScholarshipScopeDisposition)

    class Meta:
        db_table = "cv2_scholarship_scope"
        constraints = [
            models.UniqueConstraint(fields=["window", "scope_key", "disposition"], name="cv2_scholarship_scope_uq1"),
            choice_check("scope_kind", ScholarshipScopeScopeKind, "cv2_scholarship_scope_scope_kind_ck"),
            choice_check("disposition", ScholarshipScopeDisposition, "cv2_scholarship_scope_disposition_ck"),
            models.CheckConstraint(condition=Q(scope_kind='universal', target__isnull=True) | (~Q(scope_kind='universal') & Q(target__isnull=False)), name="cv2_scholarship_scope_target_ck"),
        ]
        indexes = [
            models.Index(fields=["target", "window"], name="cv2_scholarship_scope_ix1"),
        ]


class ScholarshipRule(AnchoredModel):
    object_kind = ObjectKind.SCHOLARSHIP_RULE
    window = protected("ScholarshipWindow")
    rule_code = binary_text(64)
    operator = binary_text(24, null=True, blank=True)
    threshold = models.DecimalField(max_digits=12, decimal_places=4, null=True, blank=True)
    unit = binary_text(32, null=True, blank=True)
    eligibility_text = models.TextField(null=True, blank=True)

    class Meta:
        db_table = "cv2_scholarship_rule"
        constraints = [
            models.UniqueConstraint(fields=["window", "rule_code"], name="cv2_scholarship_rule_uq1"),
            models.CheckConstraint(condition=Q(threshold__isnull=True, unit__isnull=True) | Q(threshold__isnull=False, unit__isnull=False), name="cv2_scholarship_rule_threshold_ck"),
        ]


class Facility(AnchoredModel):
    object_kind = ObjectKind.FACILITY
    code = binary_text(64)
    label = models.CharField(max_length=255)

    class Meta:
        db_table = "cv2_facility"
        constraints = [
            models.UniqueConstraint(fields=["code"], name="cv2_facility_uq1"),
        ]


class CampusFacilityAvailability(models.TextChoices):
    AVAILABLE = "available"
    UNAVAILABLE = "unavailable"
    LIMITED = "limited"

class CampusFacility(AnchoredModel):
    object_kind = ObjectKind.CAMPUS_FACILITY
    campus = protected("Campus")
    facility = protected("Facility")
    availability = binary_text(24, choices=CampusFacilityAvailability)
    verified_on = models.DateField()

    class Meta:
        db_table = "cv2_campus_facility"
        constraints = [
            models.UniqueConstraint(fields=["campus", "facility"], name="cv2_campus_facility_uq1"),
            choice_check("availability", CampusFacilityAvailability, "cv2_campus_facility_availability_ck"),
        ]


class CampusMedia(AnchoredModel):
    object_kind = ObjectKind.CAMPUS_MEDIA
    campus = protected("Campus")
    asset_key = binary_text(255)
    kind = binary_text(24)
    caption = models.CharField(max_length=255, null=True, blank=True)
    rights_code = binary_text(64)
    sort_order = models.PositiveSmallIntegerField()
    is_primary = models.BooleanField()

    class Meta:
        db_table = "cv2_campus_media"
        constraints = [
            models.UniqueConstraint(fields=["campus", "asset_key", "kind"], name="cv2_campus_media_uq1"),
            models.UniqueConstraint(fields=["campus", "kind", "sort_order"], name="cv2_campus_media_uq2"),
        ]


class CampusContent(AnchoredModel):
    object_kind = ObjectKind.CAMPUS_CONTENT
    campus = protected("Campus")
    locale = binary_text(16)
    content_code = binary_text(64)
    title = models.CharField(max_length=255, null=True, blank=True)
    body = models.TextField()

    class Meta:
        db_table = "cv2_campus_content"
        constraints = [
            models.UniqueConstraint(fields=["campus", "locale", "content_code"], name="cv2_campus_content_uq1"),
        ]


class RatingObservation(AnchoredModel):
    object_kind = ObjectKind.RATING_OBSERVATION
    subject = protected("CatalogObject")
    rating_source = binary_text(64)
    period_code = binary_text(64)
    raw_value = models.DecimalField(max_digits=10, decimal_places=4)
    scale_min = models.DecimalField(max_digits=10, decimal_places=4)
    scale_max = models.DecimalField(max_digits=10, decimal_places=4)
    sample_count = models.PositiveIntegerField(null=True, blank=True)
    method_code = binary_text(64)

    class Meta:
        db_table = "cv2_rating_observation"
        constraints = [
            models.UniqueConstraint(fields=["subject", "rating_source", "period_code", "method_code"], name="cv2_rating_uq1"),
            models.CheckConstraint(condition=Q(scale_min__lt=F('scale_max'), raw_value__gte=F('scale_min'), raw_value__lte=F('scale_max')), name="cv2_rating_scale_ck"),
            models.CheckConstraint(condition=Q(sample_count__isnull=True) | Q(sample_count__gt=0), name="cv2_rating_sample_ck"),
        ]


class StudentReviewModerationStatus(models.TextChoices):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    WITHDRAWN = "withdrawn"

class StudentReview(models.Model):
    campus = protected("Campus")
    course = protected("Course", null=True, blank=True)
    offering = protected("Offering", null=True, blank=True)
    rating_score = models.DecimalField(max_digits=3, decimal_places=1)
    rating_faculty = models.DecimalField(max_digits=3, decimal_places=1, null=True, blank=True)
    rating_placement = models.DecimalField(max_digits=3, decimal_places=1, null=True, blank=True)
    rating_infrastructure = models.DecimalField(max_digits=3, decimal_places=1, null=True, blank=True)
    rating_campus_life = models.DecimalField(max_digits=3, decimal_places=1, null=True, blank=True)
    review_text = models.TextField()
    reviewer_role = binary_text(50)
    year_of_study_or_graduation = models.PositiveSmallIntegerField(null=True, blank=True)
    created_at = models.DateTimeField()
    updated_at = models.DateTimeField()
    moderation_status = binary_text(24, choices=StudentReviewModerationStatus)
    moderated_by = protected(settings.AUTH_USER_MODEL, null=True, blank=True)
    moderated_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "cv2_student_review"
        constraints = [
            choice_check("moderation_status", StudentReviewModerationStatus, "cv2_student_review_moderation_status_ck"),
            models.CheckConstraint(condition=Q(moderation_status='pending', moderated_by__isnull=True, moderated_at__isnull=True) | (~Q(moderation_status='pending') & Q(moderated_by__isnull=False, moderated_at__isnull=False, moderated_at__gte=F('created_at'))), name="cv2_student_review_moderation_ck"),
            models.CheckConstraint(condition=Q(updated_at__gte=F('created_at')), name="cv2_student_review_timestamps_ck"),
            models.CheckConstraint(condition=Q(rating_score__range=(0, 5)) & (Q(rating_faculty__isnull=True) | Q(rating_faculty__range=(0, 5))) & (Q(rating_placement__isnull=True) | Q(rating_placement__range=(0, 5))) & (Q(rating_infrastructure__isnull=True) | Q(rating_infrastructure__range=(0, 5))) & (Q(rating_campus_life__isnull=True) | Q(rating_campus_life__range=(0, 5))), name="cv2_student_review_scale_ck"),
        ]
        indexes = [
            models.Index(fields=["campus", "moderation_status", "created_at"], name="cv2_student_review_ix1"),
        ]
