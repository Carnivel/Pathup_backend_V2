from django.conf import settings
from django.db import models
from django.db.models import F, Q
from .academic import ordered, protected
from .models import binary_text, choice_check


class SourceRegistryStatus(models.TextChoices):
    APPROVED = "approved"
    SUSPENDED = "suspended"
    RETIRED = "retired"


class SourceRegistryRightsCode(models.TextChoices):
    CITATION = "citation"
    INTERNAL_ONLY = "internal_only"
    RESTRICTED = "restricted"

class SourceRegistry(models.Model):
    publisher = protected("Organization", related_name='+')
    source_code = binary_text(64)
    source_kind = binary_text(32)
    trust_scope = models.JSONField()
    rights_code = binary_text(64, choices=SourceRegistryRightsCode)
    status = binary_text(24, choices=SourceRegistryStatus)
    review_due_at = models.DateTimeField(null=True, blank=True)
    canonical_url = models.URLField(max_length=2048, null=True, blank=True)

    class Meta:
        db_table = "cv2_source_registry"
        constraints = [
            models.UniqueConstraint(fields=["publisher", "source_code"], name="cv2_source_uq1"),
            choice_check("status", SourceRegistryStatus, "cv2_source_status_ck"),
            choice_check("rights_code", SourceRegistryRightsCode, "cv2_source_rights_code_ck"),
        ]
        indexes = [
            models.Index(fields=["status", "review_due_at"], name="cv2_source_ix1"),
        ]


class SourceDocumentRightsCode(models.TextChoices):
    CITATION = "citation"
    INTERNAL_ONLY = "internal_only"
    RESTRICTED = "restricted"

class SourceDocument(models.Model):
    source = protected("SourceRegistry", related_name='+')
    canonical_url = models.URLField(max_length=2048, null=True, blank=True)
    document_key = binary_text(255)
    content_sha256 = models.CharField(max_length=64)
    fetched_at = models.DateTimeField()
    issued_at = models.DateTimeField(null=True, blank=True)
    artifact_ref = binary_text(255, null=True, blank=True)
    mime_type = binary_text(127)
    language_code = binary_text(16, null=True, blank=True)
    rights_code = binary_text(64, choices=SourceDocumentRightsCode)

    class Meta:
        db_table = "cv2_source_document"
        constraints = [
            models.UniqueConstraint(fields=["source", "document_key", "content_sha256"], name="cv2_source_doc_uq1"),
            choice_check("rights_code", SourceDocumentRightsCode, "cv2_source_doc_rights_code_ck"),
            models.CheckConstraint(condition=Q(issued_at__isnull=True) | Q(issued_at__lte=F('fetched_at')), name="cv2_source_doc_dates_ck"),
        ]
        indexes = [
            models.Index(fields=["source", "issued_at"], name="cv2_source_doc_ix1"),
        ]


class SourceLocator(models.Model):
    document = protected("SourceDocument", related_name='+')
    locator_key = binary_text(255)
    page = models.PositiveIntegerField(null=True, blank=True)
    line_no = models.PositiveIntegerField(null=True, blank=True)
    row_no = models.PositiveIntegerField(null=True, blank=True)
    column_no = models.PositiveIntegerField(null=True, blank=True)
    table_label = models.CharField(max_length=255, null=True, blank=True)
    section = models.CharField(max_length=255, null=True, blank=True)
    anchor = models.CharField(max_length=255, null=True, blank=True)
    evidence_excerpt = models.TextField(null=True, blank=True)
    excerpt_digest = models.CharField(max_length=64, null=True, blank=True)

    class Meta:
        db_table = "cv2_source_locator"
        constraints = [
            models.UniqueConstraint(fields=["document", "locator_key"], name="cv2_locator_uq1"),
            models.CheckConstraint(condition=(Q(page__isnull=True) | Q(page__gt=0)) & (Q(line_no__isnull=True) | Q(line_no__gt=0)) & (Q(row_no__isnull=True) | Q(row_no__gt=0)) & (Q(column_no__isnull=True) | Q(column_no__gt=0)), name="cv2_locator_coords_ck"),
        ]


class CatalogPublication(models.Model):
    proposal = models.OneToOneField("cms.DataProposal", on_delete=models.PROTECT, related_name="+")
    idempotency_key = binary_text(96)
    payload_hash = models.CharField(max_length=64)
    publisher = protected(settings.AUTH_USER_MODEL, related_name='+')
    approved_at = models.DateTimeField()
    committed_at = models.DateTimeField()
    change_reason = models.TextField()
    reverts_publication = protected("self", related_name='+', null=True, blank=True)
    commit_position = models.PositiveBigIntegerField()

    class Meta:
        db_table = "cv2_catalog_publication"
        constraints = [
            models.UniqueConstraint(fields=["idempotency_key"], name="cv2_publication_uq1"),
            models.UniqueConstraint(fields=["commit_position"], name="cv2_publication_uq2"),
            models.CheckConstraint(condition=Q(approved_at__lte=F('committed_at'), commit_position__gt=0), name="cv2_publication_time_ck"),
        ]


class RecordVersionAction(models.TextChoices):
    CREATE = "create"
    UPDATE = "update"
    WITHDRAW = "withdraw"
    RESTORE = "restore"
    MERGE = "merge"

class RecordVersion(models.Model):
    object = protected("CatalogObject", related_name='+')
    version_no = models.PositiveIntegerField()
    previous_version = protected("self", related_name='+', null=True, blank=True)
    publication = protected("CatalogPublication", related_name='+')
    effective_from = models.DateTimeField()
    effective_to = models.DateTimeField(null=True, blank=True)
    action = binary_text(24, choices=RecordVersionAction)
    schema_version = models.PositiveIntegerField()
    payload_hash = models.CharField(max_length=64)
    typed_snapshot = models.JSONField()

    class Meta:
        db_table = "cv2_record_version"
        constraints = [
            models.UniqueConstraint(fields=["object", "version_no"], name="cv2_version_uq1"),
            models.UniqueConstraint(fields=["id", "object"], name="cv2_version_uq2"),
            models.CheckConstraint(condition=Q(version_no__gt=0, schema_version__gt=0), name="cv2_version_version_ck"),
            models.CheckConstraint(condition=Q(version_no=1, previous_version__isnull=True) | Q(version_no__gt=1, previous_version__isnull=False), name="cv2_version_previous_ck"),
            ordered("effective_from", "effective_to", "cv2_version_effective_to_ck"),
            choice_check("action", RecordVersionAction, "cv2_version_action_ck"),
        ]
        indexes = [
            models.Index(fields=["publication", "object"], name="cv2_version_ix1"),
        ]


class VersionDependency(models.Model):
    version = protected("RecordVersion", related_name='+')
    required_version = protected("RecordVersion", related_name='+')
    relation_code = binary_text(64)

    class Meta:
        db_table = "cv2_version_dependency"
        constraints = [
            models.UniqueConstraint(fields=["version", "required_version", "relation_code"], name="cv2_dependency_uq1"),
            models.CheckConstraint(condition=~Q(version=F('required_version')), name="cv2_dependency_self_ck"),
        ]


class EffectiveSelection(models.Model):
    object = protected("CatalogObject", related_name='+')
    version = protected("RecordVersion", related_name='+')
    valid_from = models.DateTimeField()
    valid_to = models.DateTimeField(null=True, blank=True)
    selected_by_publication = protected("CatalogPublication", related_name='+')

    class Meta:
        db_table = "cv2_effective_selection"
        constraints = [
            models.UniqueConstraint(fields=["object", "valid_from"], name="cv2_selection_uq1"),
            ordered("valid_from", "valid_to", "cv2_selection_valid_to_ck"),
        ]
        indexes = [
            models.Index(fields=["object", "valid_to"], name="cv2_selection_ix1"),
        ]


class FieldAssertionStatus(models.TextChoices):
    ACCEPTED = "accepted"
    WITHHELD = "withheld"
    REVOKED = "revoked"

class FieldAssertion(models.Model):
    version = protected("RecordVersion", related_name='+')
    field_code = binary_text(96)
    value_digest = models.CharField(max_length=64)
    status = binary_text(24, choices=FieldAssertionStatus)
    verified_by = protected(settings.AUTH_USER_MODEL, related_name='+')
    verified_at = models.DateTimeField()
    review_due_at = models.DateTimeField(null=True, blank=True)
    method_code = binary_text(64)
    decision_note = models.TextField(null=True, blank=True)

    class Meta:
        db_table = "cv2_field_assertion"
        constraints = [
            models.UniqueConstraint(fields=["version", "field_code"], name="cv2_assertion_uq1"),
            choice_check("status", FieldAssertionStatus, "cv2_assertion_status_ck"),
        ]
        indexes = [
            models.Index(fields=["status", "review_due_at"], name="cv2_assertion_ix1"),
        ]


class AssertionEvidenceEvidenceRole(models.TextChoices):
    SUPPORTS = "supports"
    CONTRADICTS = "contradicts"
    SUPERSEDES = "supersedes"

class AssertionEvidence(models.Model):
    assertion = protected("FieldAssertion", related_name='+')
    locator = protected("SourceLocator", related_name='+')
    evidence_role = binary_text(24, choices=AssertionEvidenceEvidenceRole)
    decision_ref = models.CharField(max_length=255, null=True, blank=True)

    class Meta:
        db_table = "cv2_assertion_evidence"
        constraints = [
            models.UniqueConstraint(fields=["assertion", "locator"], name="cv2_assertion_ev_uq1"),
            choice_check("evidence_role", AssertionEvidenceEvidenceRole, "cv2_assertion_ev_evidence_role_ck"),
        ]
        indexes = [
            models.Index(fields=["locator", "evidence_role"], name="cv2_assertion_ev_ix1"),
        ]


class ProposalTarget(models.Model):
    proposal = protected("cms.DataProposal", related_name='+')
    object = protected("CatalogObject", related_name='+', null=True, blank=True)
    object_key = models.UUIDField()
    base_version = protected("RecordVersion", related_name='+', null=True, blank=True)
    change_set_key = binary_text(96)

    class Meta:
        db_table = "cms_v2_proposal_target"
        constraints = [
            models.UniqueConstraint(fields=["proposal", "object"], name="cv2_proposal_target_uq1"),
            models.UniqueConstraint(fields=["proposal", "object_key"], name="cv2_proposal_target_uq2"),
            models.CheckConstraint(condition=Q(base_version__isnull=True) | Q(object__isnull=False), name="cv2_proposal_target_base_ck"),
        ]
        indexes = [
            models.Index(fields=["object", "proposal"], name="cv2_proposal_target_ix1"),
        ]


class ProposalReceipt(models.Model):
    producer = binary_text(96)
    candidate_id = binary_text(96)
    candidate_revision = models.PositiveIntegerField()
    idempotency_key = binary_text(128)
    body_hash = models.CharField(max_length=64)
    proposal = protected("cms.DataProposal", related_name='+', null=True, blank=True)
    received_at = models.DateTimeField()
    result_code = binary_text(32)

    class Meta:
        db_table = "cv2_proposal_receipt"
        constraints = [
            models.UniqueConstraint(fields=["producer", "idempotency_key"], name="cv2_receipt_uq1"),
            models.UniqueConstraint(fields=["producer", "candidate_id", "candidate_revision"], name="cv2_receipt_uq2"),
            models.CheckConstraint(condition=Q(candidate_revision__gt=0), name="cv2_receipt_revision_ck"),
        ]


class PublicChange(models.Model):
    publication = protected("CatalogPublication", related_name='+')
    object = protected("CatalogObject", related_name='+')
    operation = binary_text(24)
    before_timeline = models.JSONField()
    after_timeline = models.JSONField()
    affected_paths = models.JSONField()
    affected_facets = models.JSONField()

    class Meta:
        db_table = "cv2_public_change"
        constraints = [
            models.UniqueConstraint(fields=["publication", "object"], name="cv2_public_change_uq1"),
        ]
        indexes = [
            models.Index(fields=["object", "publication"], name="cv2_public_change_ix1"),
        ]


class PublishedRelease(models.Model):
    release_key = models.UUIDField()
    commit_position = models.PositiveBigIntegerField()
    selection_manifest_ref = binary_text(255)
    selection_manifest_hash = models.CharField(max_length=64)
    selection_manifest = models.JSONField(default=dict)
    policy_versions = models.JSONField()
    created_at = models.DateTimeField()
    created_by = protected(settings.AUTH_USER_MODEL, related_name='+')
    activated_at = models.DateTimeField(null=True, blank=True)
    selection_at = models.DateTimeField()
    valid_until = models.DateTimeField(null=True, blank=True)
    invalidated_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "cv2_published_release"
        constraints = [
            models.UniqueConstraint(fields=["release_key"], name="cv2_release_uq1"),
            ordered("selection_at", "valid_until", "cv2_release_valid_until_ck"),
        ]
        indexes = [
            models.Index(fields=["commit_position"], name="cv2_release_ix1"),
        ]


class PublicationCursor(models.Model):
    environment = binary_text(64)
    last_position = models.PositiveBigIntegerField()
    active_release = protected("PublishedRelease", related_name='+', null=True, blank=True)
    updated_at = models.DateTimeField()

    class Meta:
        db_table = "cv2_publication_cursor"
        constraints = [
            models.UniqueConstraint(fields=["environment"], name="cv2_pub_cursor_uq1"),
        ]


class ProjectionWatermark(models.Model):
    consumer = binary_text(64)
    release = protected("PublishedRelease", related_name='+')
    last_position = models.PositiveBigIntegerField()
    last_success_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "cv2_projection_watermark"
        constraints = [
            models.UniqueConstraint(fields=["consumer", "release"], name="cv2_watermark_uq1"),
        ]


class PublicCollegeProjection(models.Model):
    release = protected("PublishedRelease", related_name='+')
    campus = protected("Campus", related_name='+')
    version = protected("RecordVersion", related_name='+')
    state = protected("Geography", related_name='+')
    city = protected("Geography", related_name='+', null=True, blank=True)
    payload = models.JSONField()

    class Meta:
        db_table = "cv2_public_college"
        constraints = [
            models.UniqueConstraint(fields=["release", "campus"], name="cv2_public_college_uq1"),
        ]
        indexes = [
            models.Index(fields=["release", "state", "city", "campus"], name="cv2_public_college_ix1"),
        ]


class PublicOfferingProjection(models.Model):
    release = protected("PublishedRelease", related_name='+')
    offering = protected("Offering", related_name='+')
    course = protected("Course", related_name='+')
    state = protected("Geography", related_name='+')
    campus = protected("Campus", related_name='+')
    version = protected("RecordVersion", related_name='+')
    payload = models.JSONField()

    class Meta:
        db_table = "cv2_public_offering"
        constraints = [
            models.UniqueConstraint(fields=["release", "offering"], name="cv2_public_offering_uq1"),
        ]
        indexes = [
            models.Index(fields=["release", "course", "state", "campus"], name="cv2_public_offering_ix1"),
            models.Index(fields=["release", "campus", "course"], name="cv2_public_offering_ix2"),
        ]


class PublicFeeProjection(models.Model):
    release = protected("PublishedRelease", related_name='+')
    schedule = protected("FeeSchedule", related_name='+')
    version = protected("RecordVersion", related_name='+')
    policy = protected("FeeDisplayPolicy", related_name='+')
    policy_version = protected("RecordVersion", related_name='+')
    academic_year = protected("AcademicYear", related_name='+')
    audience = protected("FeeAudience", related_name='+')
    offering = protected("Offering", related_name='+')
    cohort_year = protected("AcademicYear", related_name='+')
    study_year_scope = binary_text(24)
    fee_basis = binary_text(32)
    annual_amount = models.DecimalField(max_digits=16, decimal_places=2, null=True, blank=True)
    total_amount = models.DecimalField(max_digits=16, decimal_places=2, null=True, blank=True)
    currency = binary_text(3)

    class Meta:
        db_table = "cv2_public_fee"
        constraints = [
            models.UniqueConstraint(fields=["release", "schedule", "version", "policy_version", "fee_basis"], name="cv2_public_fee_uq1"),
            models.CheckConstraint(condition=(Q(annual_amount__isnull=True) | Q(annual_amount__gte=0)) & (Q(total_amount__isnull=True) | Q(total_amount__gte=0)), name="cv2_public_fee_amounts_ck"),
        ]
        indexes = [
            models.Index(fields=["release", "academic_year", "audience", "currency", "fee_basis", "cohort_year",
                                 "study_year_scope", "annual_amount", "offering", "schedule"], name="cv2_public_fee_ix1"),
            models.Index(fields=["release", "academic_year", "audience", "currency", "fee_basis", "cohort_year",
                                 "study_year_scope", "total_amount", "offering", "schedule"], name="cv2_public_fee_ix2"),
        ]


class MergeDecision(models.Model):
    loser = protected("CatalogObject", related_name='+')
    survivor = protected("CatalogObject", related_name='+')
    publication = protected("CatalogPublication", related_name='+')
    reason_code = binary_text(32)
    decision_note = models.TextField()
    impact_summary = models.JSONField()
    effective_at = models.DateTimeField()

    class Meta:
        db_table = "cv2_merge_decision"
        constraints = [
            models.UniqueConstraint(fields=["loser", "publication"], name="cv2_merge_uq1"),
            models.CheckConstraint(condition=~Q(loser=F('survivor')), name="cv2_merge_distinct_ck"),
        ]
        indexes = [
            models.Index(fields=["survivor", "effective_at"], name="cv2_merge_ix1"),
        ]


class CorrectionReportStatus(models.TextChoices):
    PENDING = "pending"
    IN_REVIEW = "in_review"
    RESOLVED = "resolved"
    REJECTED = "rejected"

class CorrectionReport(models.Model):
    campus = protected("Campus", related_name='+', null=True, blank=True)
    identity_binding = protected("IdentityBinding", related_name='+', null=True, blank=True)
    field_name = binary_text(100)
    current_value = models.CharField(max_length=255)
    suggested_value = models.CharField(max_length=255)
    source_url = models.URLField(max_length=2048, null=True, blank=True)
    notes = models.TextField(null=True, blank=True)
    reporter_email = models.EmailField(max_length=254, null=True, blank=True)
    status = binary_text(24, choices=CorrectionReportStatus)
    created_at = models.DateTimeField()

    class Meta:
        db_table = "cv2_correction_report"
        constraints = [
            choice_check("status", CorrectionReportStatus, "cv2_correction_status_ck"),
            models.CheckConstraint(condition=Q(campus__isnull=False, identity_binding__isnull=True) | Q(campus__isnull=True, identity_binding__isnull=False), name="cv2_correction_target_ck"),
        ]
        indexes = [
            models.Index(fields=["status", "created_at", "id"], name="cv2_correction_ix1"),
        ]


class CareerCourse(models.Model):
    career = protected("colleges.Career", related_name='+')
    course = protected("Course", related_name='+')
    publication = protected("CatalogPublication", related_name='+')
    link_kind = binary_text(24)
    active = models.BooleanField()

    class Meta:
        db_table = "colleges_v2_career_course"
        constraints = [
            models.UniqueConstraint(fields=["career", "course", "link_kind"], name="cv2_career_course_uq1"),
        ]
        indexes = [
            models.Index(fields=["course", "active", "career"], name="cv2_career_course_ix1"),
        ]


class ArticleCampusLink(models.Model):
    revision = protected("cms.ArticleRevision", related_name='+')
    campus = protected("Campus", related_name='+')
    version = protected("RecordVersion", related_name='+', null=True, blank=True)

    class Meta:
        db_table = "cms_v2_article_campus"
        constraints = [
            models.UniqueConstraint(fields=["revision", "campus"], name="cv2_article_campus_uq1"),
        ]


class ArticleCourseLink(models.Model):
    revision = protected("cms.ArticleRevision", related_name='+')
    course = protected("Course", related_name='+')
    version = protected("RecordVersion", related_name='+', null=True, blank=True)

    class Meta:
        db_table = "cms_v2_article_course"
        constraints = [
            models.UniqueConstraint(fields=["revision", "course"], name="cv2_article_course_uq1"),
        ]


class EducationalSnapshotVersion(models.Model):
    snapshot = models.OneToOneField("cms.EducationalDataSnapshot", on_delete=models.PROTECT, related_name="+")
    catalog_version = protected("RecordVersion", related_name='+')

    class Meta:
        db_table = "cms_v2_snapshot_version"


class EditorialTaskCampus(models.Model):
    task = models.OneToOneField("cms.EditorialTask", on_delete=models.PROTECT, related_name="+")
    campus_v2 = protected("Campus", related_name='+')

    class Meta:
        db_table = "cms_v2_task_campus"


class ProposalCorrection(models.Model):
    proposal = models.OneToOneField("cms.DataProposal", on_delete=models.PROTECT, related_name="+")
    correction_report_v2 = protected("CorrectionReport", related_name='+')

    class Meta:
        db_table = "cms_v2_proposal_correction"


class PublicationOutboxLink(models.Model):
    event = models.OneToOneField("cms.DeliveryOutboxEvent", on_delete=models.PROTECT, related_name="+")
    publication = protected("CatalogPublication", related_name='+')
    release = protected("PublishedRelease", related_name='+', null=True, blank=True)
    consumer = binary_text(64)
    event_key = binary_text(128)

    class Meta:
        db_table = "cms_v2_publication_outbox"
        constraints = [
            models.UniqueConstraint(fields=["publication", "consumer", "event_key"], name="cv2_pub_outbox_uq1"),
        ]
        indexes = [
            models.Index(fields=["consumer", "publication"], name="cv2_pub_outbox_ix1"),
        ]
