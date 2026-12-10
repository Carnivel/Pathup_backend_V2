from django.db import models
from django.db.models import Case, F, Q, Value, When

from .models import AnchoredModel, ObjectKind, binary_text, choice_check


CURRENCY_PATTERN = r'^[A-Z]{3}$'


def protected(target, **kwargs):
    return models.ForeignKey(target, on_delete=models.PROTECT, **kwargs)


def ordered(start, end, name):
    return models.CheckConstraint(
        condition=Q(**{f'{start}__isnull': True}) | Q(**{f'{end}__isnull': True}) | Q(**{f'{end}__gt': F(start)}),
        name=name,
    )


class AcademicYear(AnchoredModel):
    object_kind = ObjectKind.ACADEMIC_YEAR
    start_year = models.PositiveSmallIntegerField()
    end_year = models.PositiveSmallIntegerField()
    display_label = binary_text(16, null=True, blank=True)

    class Meta:
        db_table = "cv2_academic_year"
        constraints = [
            models.UniqueConstraint(fields=["start_year"], name="cv2_year_uq1"),
            models.CheckConstraint(condition=Q(start_year__gte=1, end_year__lte=9999, end_year=F('start_year') + 1), name="cv2_year_years_ck"),
        ]


class Exam(AnchoredModel):
    object_kind = ObjectKind.EXAM
    authority = protected("Organization")
    code = binary_text(64)
    name = models.CharField(max_length=255)
    slug = models.SlugField(max_length=255)
    official_url = models.URLField(max_length=2048, null=True, blank=True)

    class Meta:
        db_table = "cv2_exam"
        constraints = [
            models.UniqueConstraint(fields=["authority", "code"], name="cv2_exam_uq1"),
        ]


class ExamCycle(AnchoredModel):
    object_kind = ObjectKind.EXAM_CYCLE
    exam = protected("Exam")
    cycle_year = models.PositiveSmallIntegerField()
    cycle_code = binary_text(64)
    registration_opens = models.DateField(null=True, blank=True)
    registration_closes = models.DateField(null=True, blank=True)
    exam_on = models.DateField(null=True, blank=True)
    result_on = models.DateField(null=True, blank=True)

    class Meta:
        db_table = "cv2_exam_cycle"
        constraints = [
            models.UniqueConstraint(fields=["exam", "cycle_year", "cycle_code"], name="cv2_exam_cycle_uq1"),
            ordered("registration_opens", "registration_closes", "cv2_exam_cycle_registration_closes_ck"),
            ordered("exam_on", "result_on", "cv2_exam_cycle_result_on_ck"),
            models.CheckConstraint(condition=Q(cycle_year__range=(1, 9999)), name="cv2_exam_cycle_year_ck"),
        ]


class SeatScheme(AnchoredModel):
    object_kind = ObjectKind.SEAT_SCHEME
    authority = protected("Organization")
    scheme_code = binary_text(64)
    edition_code = binary_text(64)

    class Meta:
        db_table = "cv2_seat_scheme"
        constraints = [
            models.UniqueConstraint(fields=["authority", "scheme_code", "edition_code"], name="cv2_seat_scheme_uq1"),
            models.UniqueConstraint(fields=["id", "authority", "scheme_code"], name="cv2_seat_scheme_uq2"),
        ]


class CounsellingCycle(AnchoredModel):
    object_kind = ObjectKind.COUNSELLING_CYCLE
    authority = protected("Organization")
    academic_year = protected("AcademicYear")
    seat_scheme = protected("SeatScheme")
    scheme_code = binary_text(64)
    official_url = models.URLField(max_length=2048, null=True, blank=True)

    class Meta:
        db_table = "cv2_counselling_cycle"
        constraints = [
            models.UniqueConstraint(fields=["authority", "academic_year", "scheme_code"], name="cv2_counsel_cycle_uq1"),
            models.UniqueConstraint(fields=["id", "seat_scheme"], name="cv2_counsel_cycle_uq2"),
        ]
        indexes = [
            models.Index(fields=["academic_year", "authority"], name="cv2_counsel_cycle_ix1"),
        ]


class CounsellingRound(AnchoredModel):
    object_kind = ObjectKind.COUNSELLING_ROUND
    cycle = protected("CounsellingCycle")
    round_code = binary_text(64)
    sort_order = models.PositiveSmallIntegerField()
    opens_at = models.DateTimeField(null=True, blank=True)
    closes_at = models.DateTimeField(null=True, blank=True)
    round_type = binary_text(24)

    class Meta:
        db_table = "cv2_counselling_round"
        constraints = [
            models.UniqueConstraint(fields=["cycle", "round_code"], name="cv2_round_uq1"),
            models.UniqueConstraint(fields=["cycle", "sort_order"], name="cv2_round_uq2"),
            models.UniqueConstraint(fields=["id", "cycle"], name="cv2_round_uq3"),
            ordered("opens_at", "closes_at", "cv2_round_closes_at_ck"),
            models.CheckConstraint(condition=Q(sort_order__gt=0), name="cv2_round_sort_ck"),
        ]


class Quota(AnchoredModel):
    object_kind = ObjectKind.QUOTA
    scheme = protected("SeatScheme")
    code = binary_text(64)
    label = models.CharField(max_length=255)
    definition = models.TextField()
    eligibility_rule_code = binary_text(64)
    region = protected("Geography", null=True, blank=True)

    class Meta:
        db_table = "cv2_quota"
        constraints = [
            models.UniqueConstraint(fields=["scheme", "code"], name="cv2_quota_uq1"),
            models.UniqueConstraint(fields=["id", "scheme"], name="cv2_quota_uq2"),
        ]


class Category(AnchoredModel):
    object_kind = ObjectKind.CATEGORY
    scheme = protected("SeatScheme")
    code = binary_text(64)
    label = models.CharField(max_length=255)
    definition = models.TextField()

    class Meta:
        db_table = "cv2_category"
        constraints = [
            models.UniqueConstraint(fields=["scheme", "code"], name="cv2_category_uq1"),
            models.UniqueConstraint(fields=["id", "scheme"], name="cv2_category_uq2"),
        ]


class SeatPool(AnchoredModel):
    object_kind = ObjectKind.SEAT_POOL
    scheme = protected("SeatScheme")
    code = binary_text(64)
    label = models.CharField(max_length=255)
    definition = models.TextField()

    class Meta:
        db_table = "cv2_seat_pool"
        constraints = [
            models.UniqueConstraint(fields=["scheme", "code"], name="cv2_seat_pool_uq1"),
            models.UniqueConstraint(fields=["id", "scheme"], name="cv2_seat_pool_uq2"),
        ]


class SeatClass(AnchoredModel):
    object_kind = ObjectKind.SEAT_CLASS
    scheme = protected("SeatScheme")
    quota = protected("Quota")
    category = protected("Category")
    seat_pool = protected("SeatPool")

    class Meta:
        db_table = "cv2_seat_class"
        constraints = [
            models.UniqueConstraint(fields=["scheme", "quota", "category", "seat_pool"], name="cv2_seat_class_uq1"),
            models.UniqueConstraint(fields=["id", "scheme"], name="cv2_seat_class_uq2"),
        ]


class AdmissionScope(AnchoredModel):
    object_kind = ObjectKind.ADMISSION_SCOPE
    offering = protected("Offering")
    counselling_cycle = protected("CounsellingCycle")
    seat_scheme = protected("SeatScheme")
    seat_class = protected("SeatClass")
    pathway_code = binary_text(64)
    official_program_code = binary_text(96, null=True, blank=True)

    class Meta:
        db_table = "cv2_admission_scope"
        constraints = [
            models.UniqueConstraint(fields=["offering", "counselling_cycle", "seat_class", "pathway_code"], name="cv2_scope_uq1"),
            models.UniqueConstraint(fields=["id", "counselling_cycle"], name="cv2_scope_uq2"),
        ]
        indexes = [
            models.Index(fields=["counselling_cycle", "seat_class", "offering"], name="cv2_scope_ix1"),
        ]


class AdmissionWindow(AnchoredModel):
    object_kind = ObjectKind.ADMISSION_WINDOW
    scope = protected("AdmissionScope")
    stage_code = binary_text(64)
    occurrence = models.PositiveSmallIntegerField()
    opens_at = models.DateTimeField(null=True, blank=True)
    closes_at = models.DateTimeField(null=True, blank=True)
    official_application_url = models.URLField(max_length=2048, null=True, blank=True)
    details = models.TextField(null=True, blank=True)

    class Meta:
        db_table = "cv2_admission_window"
        constraints = [
            models.UniqueConstraint(fields=["scope", "stage_code", "occurrence"], name="cv2_window_uq1"),
            ordered("opens_at", "closes_at", "cv2_window_closes_at_ck"),
            models.CheckConstraint(condition=Q(occurrence__gt=0), name="cv2_window_occurrence_ck"),
        ]
        indexes = [
            models.Index(fields=["closes_at", "scope"], name="cv2_window_ix1"),
        ]


class AdmissionRequirementOperatorCode(models.TextChoices):
    EQ = "eq"
    NE = "ne"
    LT = "lt"
    LTE = "lte"
    GT = "gt"
    GTE = "gte"
    REQUIRES = "requires"
    SOURCE_TEXT = "source_text"

class AdmissionRequirement(AnchoredModel):
    object_kind = ObjectKind.ADMISSION_REQUIREMENT
    scope = protected("AdmissionScope")
    group_code = binary_text(64)
    requirement_code = binary_text(64)
    operator_code = binary_text(24, choices=AdmissionRequirementOperatorCode)
    qualification_level = binary_text(32, null=True, blank=True)
    subject_code = binary_text(64, null=True, blank=True)
    exam_cycle = protected("ExamCycle", null=True, blank=True)
    threshold = models.DecimalField(max_digits=12, decimal_places=4, null=True, blank=True)
    threshold_unit = binary_text(32, null=True, blank=True)
    source_text = models.TextField(null=True, blank=True)

    class Meta:
        db_table = "cv2_admission_requirement"
        constraints = [
            models.UniqueConstraint(fields=["scope", "group_code", "requirement_code"], name="cv2_req_uq1"),
            models.CheckConstraint(condition=Q(threshold__isnull=True, threshold_unit__isnull=True) | Q(threshold__isnull=False, threshold__gte=0, threshold_unit__isnull=False), name="cv2_req_threshold_ck"),
            choice_check("operator_code", AdmissionRequirementOperatorCode, "cv2_req_operator_code_ck"),
        ]


class IntakeIntakeType(models.TextChoices):
    SANCTIONED = "sanctioned"
    ANNOUNCED = "announced"
    AVAILABLE = "available"

class Intake(AnchoredModel):
    object_kind = ObjectKind.INTAKE
    admission_scope = protected("AdmissionScope")
    intake_type = binary_text(24, choices=IntakeIntakeType)
    milestone_code = binary_text(64)
    seats = models.PositiveIntegerField()
    as_of_date = models.DateField()

    class Meta:
        db_table = "cv2_intake"
        constraints = [
            models.UniqueConstraint(fields=["admission_scope", "intake_type", "milestone_code"], name="cv2_intake_uq1"),
            choice_check("intake_type", IntakeIntakeType, "cv2_intake_intake_type_ck"),
        ]


class RankListRankOrder(models.TextChoices):
    LOWER_IS_BETTER = "lower_is_better"
    HIGHER_IS_BETTER = "higher_is_better"

class RankList(AnchoredModel):
    object_kind = ObjectKind.RANK_LIST
    exam_cycle = protected("ExamCycle")
    authority = protected("Organization")
    list_code = binary_text(64)
    definition = models.TextField()
    rank_order = binary_text(16, choices=RankListRankOrder)

    class Meta:
        db_table = "cv2_rank_list"
        constraints = [
            models.UniqueConstraint(fields=["exam_cycle", "authority", "list_code"], name="cv2_rank_list_uq1"),
            choice_check("rank_order", RankListRankOrder, "cv2_rank_list_rank_order_ck"),
        ]


class Cutoff(AnchoredModel):
    object_kind = ObjectKind.CUTOFF
    admission_scope = protected("AdmissionScope")
    counselling_cycle = protected("CounsellingCycle")
    round = protected("CounsellingRound")
    rank_list = protected("RankList")
    opening_rank = models.PositiveIntegerField(null=True, blank=True)
    closing_rank = models.PositiveIntegerField(null=True, blank=True)
    observation_status = binary_text(24)

    class Meta:
        db_table = "cv2_cutoff"
        constraints = [
            models.UniqueConstraint(fields=["admission_scope", "round", "rank_list"], name="cv2_cutoff_uq1"),
            models.CheckConstraint(condition=Q(observation_status='known', opening_rank__isnull=False, closing_rank__isnull=False) | Q(observation_status='no_allocation', opening_rank__isnull=True, closing_rank__isnull=True) | (Q(observation_status='partial') & (Q(opening_rank__isnull=True, closing_rank__isnull=False) | Q(opening_rank__isnull=False, closing_rank__isnull=True))), name="cv2_cutoff_shape_ck"),
            models.CheckConstraint(condition=(Q(opening_rank__isnull=True) | Q(opening_rank__gt=0)) & (Q(closing_rank__isnull=True) | Q(closing_rank__gt=0)) & (Q(opening_rank__isnull=True) | Q(closing_rank__isnull=True) | Q(opening_rank__lte=F('closing_rank'))), name="cv2_cutoff_ranks_ck"),
        ]
        indexes = [
            models.Index(fields=["rank_list", "round", "closing_rank", "admission_scope"], name="cv2_cutoff_ix1"),
        ]


class FeeAudience(AnchoredModel):
    object_kind = ObjectKind.FEE_AUDIENCE
    authority = protected("Organization")
    seat_scheme = protected("SeatScheme", null=True, blank=True)
    scheme_code = binary_text(64)
    quota = protected("Quota", null=True, blank=True)
    category_scope = binary_text(64)
    residency_scope = binary_text(64)
    label = models.CharField(max_length=255)
    definition = models.TextField()
    common_key = models.GeneratedField(
        expression=Case(When(scheme_code='common', then=Value('common'))),
        output_field=binary_text(6), null=True, db_persist=True,
    )

    class Meta:
        db_table = "cv2_fee_audience"
        constraints = [
            models.UniqueConstraint(fields=["authority", "scheme_code", "quota", "category_scope", "residency_scope"], name="cv2_audience_uq1"),
            models.UniqueConstraint(fields=["authority", "scheme_code", "category_scope", "residency_scope", "common_key"], name="cv2_audience_common_uq"),
            models.CheckConstraint(condition=Q(quota__isnull=True, seat_scheme__isnull=True, scheme_code='common') | (Q(quota__isnull=False, seat_scheme__isnull=False) & ~Q(scheme_code='common')), name="cv2_audience_scope_ck"),
        ]


class FeeSchedule(AnchoredModel):
    object_kind = ObjectKind.FEE_SCHEDULE
    offering = protected("Offering")
    academic_year = protected("AcademicYear")
    cohort_year = protected("AcademicYear", related_name='cohort_fee_schedules')
    fee_audience = protected("FeeAudience")
    study_year_scope = binary_text(24)
    tariff_code = binary_text(64)
    effective_from = models.DateField()
    effective_to = models.DateField(null=True, blank=True)
    currency = binary_text(3)
    review_due_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "cv2_fee_schedule"
        constraints = [
            models.UniqueConstraint(fields=["offering", "academic_year", "fee_audience", "cohort_year", "study_year_scope", "tariff_code"], name="cv2_schedule_uq1"),
            ordered("effective_from", "effective_to", "cv2_schedule_effective_to_ck"),
            models.CheckConstraint(condition=Q(currency__regex=CURRENCY_PATTERN), name="cv2_schedule_currency_ck"),
        ]
        indexes = [
            models.Index(fields=["academic_year", "fee_audience", "offering", "cohort_year"], name="cv2_schedule_ix1"),
            models.Index(fields=["review_due_at", "id"], name="cv2_schedule_ix2"),
        ]


class FeeComponentBillingUnit(models.TextChoices):
    SEMESTER = "semester"
    TERM = "term"
    YEAR = "year"
    FULL_PROGRAM = "full_program"
    ONE_TIME = "one_time"
    MONTH = "month"

class FeeComponent(AnchoredModel):
    object_kind = ObjectKind.FEE_COMPONENT
    schedule = protected("FeeSchedule")
    component_code = binary_text(64)
    variant_code = binary_text(64)
    billing_unit = binary_text(24, choices=FeeComponentBillingUnit)
    status = binary_text(24)
    amount = models.DecimalField(max_digits=16, decimal_places=2, null=True, blank=True)
    cadence_count = models.PositiveSmallIntegerField(null=True, blank=True)
    required_flag = models.BooleanField()
    refundable_flag = models.BooleanField()
    description = models.TextField(null=True, blank=True)

    class Meta:
        db_table = "cv2_fee_component"
        indexes = [models.Index(fields=['component_code', 'billing_unit', 'status', 'amount', 'schedule'],
                                name='cv2_component_budget_ix')]
        constraints = [
            models.UniqueConstraint(fields=["schedule", "component_code", "variant_code", "billing_unit"], name="cv2_component_uq1"),
            choice_check("billing_unit", FeeComponentBillingUnit, "cv2_component_billing_unit_ck"),
            models.CheckConstraint(condition=Q(status='known', amount__isnull=False, amount__gt=0) | Q(status='confirmed_zero', amount__isnull=False, amount=0) | Q(status__in=('unknown', 'on_enquiry'), amount__isnull=True), name="cv2_component_amount_ck"),
            models.CheckConstraint(condition=Q(cadence_count__isnull=True) | Q(cadence_count__gt=0), name="cv2_component_cadence_ck"),
        ]


class FeeDisplayPolicy(AnchoredModel):
    object_kind = ObjectKind.FEE_DISPLAY_POLICY
    scope_key = binary_text(96)
    academic_year = protected("AcademicYear")
    fee_audience = protected("FeeAudience")
    cohort_rule = binary_text(64)
    study_year_rule = binary_text(64)
    measurement_basis = binary_text(64)
    policy_version = models.PositiveIntegerField()
    effective_from = models.DateField()
    effective_to = models.DateField(null=True, blank=True)

    class Meta:
        db_table = "cv2_fee_display_policy"
        constraints = [
            models.UniqueConstraint(fields=["scope_key", "policy_version"], name="cv2_fee_policy_uq1"),
            ordered("effective_from", "effective_to", "cv2_fee_policy_effective_to_ck"),
            models.CheckConstraint(condition=Q(policy_version__gt=0), name="cv2_fee_policy_version_ck"),
        ]
        indexes = [
            models.Index(fields=["scope_key", "effective_from"], name="cv2_fee_policy_ix1"),
        ]
