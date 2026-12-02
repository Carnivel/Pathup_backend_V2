import uuid
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone
from django.utils.text import slugify


def _unique_slug_for(model_cls, raw_text: str, instance_pk=None, max_len: int = 200) -> str:
    base = slugify(raw_text)[:max_len].strip('-') or 'item'
    candidate = base
    counter = 1
    qs = model_cls.objects.all()
    if instance_pk:
        qs = qs.exclude(pk=instance_pk)
    while qs.filter(slug=candidate).exists():
        suffix = f"-{counter}"
        candidate = f"{base[:max_len - len(suffix)]}{suffix}"
        counter += 1
    return candidate


class ContentCategory(models.Model):
    """Navigational hierarchical category for editorial articles and guides."""

    name = models.CharField(max_length=120, unique=True)
    slug = models.SlugField(max_length=140, unique=True, blank=True, db_index=True)
    parent = models.ForeignKey(
        'self', null=True, blank=True, on_delete=models.SET_NULL, related_name='children'
    )
    description = models.TextField(blank=True, default='')
    display_order = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['display_order', 'name']
        verbose_name_plural = 'Content categories'

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = _unique_slug_for(ContentCategory, self.name, self.pk, max_len=140)
        if self.parent_id and self.parent_id == self.pk:
            raise ValidationError("A category cannot be its own parent.")
        super().save(*args, **kwargs)

    def __str__(self):
        return self.name


class ContentTag(models.Model):
    """Controlled cross-cutting editorial tag supporting term merges."""

    name = models.CharField(max_length=80, unique=True)
    slug = models.SlugField(max_length=100, unique=True, blank=True, db_index=True)
    merged_into = models.ForeignKey(
        'self', null=True, blank=True, on_delete=models.SET_NULL, related_name='merged_aliases'
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['name']

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = _unique_slug_for(ContentTag, self.name, self.pk, max_len=100)
        if self.merged_into_id and self.merged_into_id == self.pk:
            raise ValidationError("A tag cannot merge into itself.")
        super().save(*args, **kwargs)

    def resolve_canonical(self):
        seen = {self.pk}
        current = self
        while current.merged_into and current.merged_into_id not in seen:
            seen.add(current.merged_into_id)
            current = current.merged_into
        return current

    def __str__(self):
        return self.name


class EditorialAsset(models.Model):
    """Managed editorial media asset with folder organization, alt text, licensing, and immutable versions."""

    STATUS_CHOICES = [
        ('candidate', 'Candidate (Unreviewed)'),
        ('cleared', 'Cleared for Publication'),
        ('expired', 'Rights Expired'),
        ('archived', 'Archived'),
    ]
    KIND_CHOICES = [
        ('image', 'Image'),
        ('pdf', 'PDF Document'),
    ]

    title = models.CharField(max_length=200)
    folder = models.CharField(max_length=120, blank=True, default='General', db_index=True)
    asset_kind = models.CharField(max_length=16, choices=KIND_CHOICES, default='image', db_index=True)
    file = models.FileField(upload_to='cms/assets/%Y/%m/', blank=True, null=True)
    external_url = models.URLField(max_length=500, blank=True, default='')
    sha256_hash = models.CharField(max_length=64, blank=True, default='', db_index=True)
    current_version = models.ForeignKey(
        'AssetFileVersion', null=True, blank=True, on_delete=models.SET_NULL, related_name='+'
    )
    alt_text = models.CharField(max_length=255, blank=True, default='')
    caption = models.CharField(max_length=300, blank=True, default='')
    attribution = models.CharField(max_length=255, blank=True, default='')
    license_type = models.CharField(max_length=80, blank=True, default='PathUp Original')
    rights_expires_at = models.DateTimeField(null=True, blank=True, db_index=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='candidate', db_index=True)
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='cms_assets'
    )
    width = models.PositiveIntegerField(null=True, blank=True)
    height = models.PositiveIntegerField(null=True, blank=True)
    file_size_bytes = models.PositiveIntegerField(null=True, blank=True)
    mime_type = models.CharField(max_length=80, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']

    def clean(self):
        if not self.file and not self.external_url:
            raise ValidationError("Either an uploaded file or an external URL is required.")

    def is_rights_valid(self, at_time=None) -> bool:
        now = at_time or timezone.now()
        if self.status in ('expired', 'archived'):
            return False
        if self.rights_expires_at and self.rights_expires_at <= now:
            return False
        return True

    def is_ready_for_publish(self, at_time=None) -> tuple[bool, str]:
        if self.asset_kind == 'image' and not (self.alt_text or '').strip():
            return False, f"Asset '{self.title}' is missing mandatory alt text."
        if self.status != 'cleared':
            return False, f"Asset '{self.title}' is not cleared for publication (status: {self.status})."
        if not self.is_rights_valid(at_time=at_time):
            return False, f"Asset '{self.title}' usage rights have expired."
        return True, ''

    def __str__(self):
        return f"{self.title} ({self.status})"


class AssetFileVersion(models.Model):
    """Immutable stored binary revision for an EditorialAsset, preserving pinned published references."""

    asset = models.ForeignKey(EditorialAsset, on_delete=models.CASCADE, related_name='versions')
    version_number = models.PositiveIntegerField(default=1)
    file = models.FileField(upload_to='cms/assets/%Y/%m/')
    variants_json = models.JSONField(default=dict, blank=True)
    sha256_hash = models.CharField(max_length=64, blank=True, default='', db_index=True)
    mime_type = models.CharField(max_length=80, blank=True, default='')
    width = models.PositiveIntegerField(null=True, blank=True)
    height = models.PositiveIntegerField(null=True, blank=True)
    file_size_bytes = models.PositiveIntegerField(null=True, blank=True)
    is_active = models.BooleanField(default=True, db_index=True)
    replaced_at = models.DateTimeField(null=True, blank=True, db_index=True)
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+'
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-version_number', '-id']
        constraints = [
            models.UniqueConstraint(fields=['asset', 'version_number'], name='uniq_cms_asset_ver_num'),
        ]

    def __str__(self):
        return f"{self.asset.title} v{self.version_number} ({'active' if self.is_active else 'archived'})"


class EditorialAuthorProfile(models.Model):
    """Public author byline profile optionally linked to a Django staff user."""

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='cms_author_profile'
    )
    display_name = models.CharField(max_length=150)
    role_title = models.CharField(max_length=120, blank=True, default='')
    bio = models.TextField(blank=True, default='')
    avatar_url = models.URLField(max_length=500, blank=True, default='')
    avatar_asset = models.ForeignKey(
        EditorialAsset, null=True, blank=True, on_delete=models.SET_NULL, related_name='author_avatars'
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['display_name']

    def __str__(self):
        return self.display_name


class EditorialArticle(models.Model):
    """
    Stable editorial entity holding canonical slug, lifecycle state, and live
    revision pointer separated from working/immutable ArticleRevision snapshots.
    """

    CONTENT_TYPE_CHOICES = [
        ('guide', 'Educational Guide'),
        ('comparison', 'Course / College Comparison'),
        ('exam_explainer', 'Entrance Exam Explainer'),
        ('admission_timeline', 'Admissions Timeline'),
        ('scholarship_guide', 'Scholarship Guide'),
        ('announcement', 'News & Announcement'),
    ]

    STATUS_CHOICES = [
        ('DRAFT', 'Draft'),
        ('IN_REVIEW', 'In Review'),
        ('CHANGES_REQUESTED', 'Changes Requested'),
        ('APPROVED', 'Approved'),
        ('SCHEDULED', 'Scheduled'),
        ('PUBLISHED', 'Published'),
        ('ARCHIVED', 'Archived'),
    ]

    public_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    slug = models.SlugField(max_length=220, unique=True, db_index=True)
    content_type = models.CharField(
        max_length=40, choices=CONTENT_TYPE_CHOICES, default='guide', db_index=True
    )
    status = models.CharField(max_length=30, choices=STATUS_CHOICES, default='DRAFT', db_index=True)
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='owned_cms_articles'
    )
    category = models.ForeignKey(
        ContentCategory, null=True, blank=True, on_delete=models.SET_NULL, related_name='articles'
    )
    tags = models.ManyToManyField(ContentTag, blank=True, related_name='articles')

    is_featured = models.BooleanField(default=False, db_index=True)
    is_popular = models.BooleanField(default=False, db_index=True)
    noindex = models.BooleanField(default=False)

    published_revision = models.ForeignKey(
        'ArticleRevision', null=True, blank=True, on_delete=models.SET_NULL, related_name='published_for_articles'
    )
    working_revision = models.ForeignKey(
        'ArticleRevision', null=True, blank=True, on_delete=models.SET_NULL, related_name='working_for_articles'
    )

    first_published_at = models.DateTimeField(null=True, blank=True)
    published_at = models.DateTimeField(null=True, blank=True, db_index=True)
    scheduled_publish_at = models.DateTimeField(null=True, blank=True, db_index=True)
    scheduled_timezone = models.CharField(max_length=64, default='Asia/Kolkata')
    unpublish_reason = models.TextField(blank=True, default='')

    # Editorial calendar & regional scope metadata (kept distinct from publication state)
    target_states = models.JSONField(default=list, blank=True)
    brief_notes = models.TextField(blank=True, default='')
    due_date = models.DateField(null=True, blank=True, db_index=True)

    # Soft-delete Trash & Restore
    deleted_at = models.DateTimeField(null=True, blank=True, db_index=True)
    deleted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='trashed_cms_articles'
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-published_at', '-updated_at', '-id']
        indexes = [
            models.Index(fields=['status', 'published_at'], name='cms_art_status_pub_idx'),
            models.Index(fields=['content_type', 'status'], name='cms_art_type_status_idx'),
            models.Index(fields=['is_featured', 'status'], name='cms_art_feat_status_idx'),
        ]

    def __str__(self):
        return f"{self.slug} [{self.status}]"


class ArticleRevision(models.Model):
    """
    Versioned article snapshot. Draft edits update an unfrozen revision with
    optimistic concurrency (`draft_version`). Submitting freezes the revision
    permanently so approvals, previews, and rollbacks bind to immutable payloads.
    """

    WORKFLOW_CHOICES = [
        ('DRAFT', 'Draft'),
        ('IN_REVIEW', 'In Review'),
        ('CHANGES_REQUESTED', 'Changes Requested'),
        ('APPROVED', 'Approved'),
        ('REJECTED', 'Rejected'),
        ('SUPERSEDED', 'Superseded'),
    ]

    article = models.ForeignKey(EditorialArticle, on_delete=models.CASCADE, related_name='revisions')
    revision_number = models.PositiveIntegerField()
    base_revision = models.ForeignKey(
        'self', null=True, blank=True, on_delete=models.SET_NULL, related_name='derived_revisions'
    )
    draft_version = models.PositiveIntegerField(default=1)
    is_frozen = models.BooleanField(default=False, db_index=True)
    workflow_status = models.CharField(
        max_length=30, choices=WORKFLOW_CHOICES, default='DRAFT', db_index=True
    )

    proposed_slug = models.SlugField(max_length=220)
    title = models.CharField(max_length=260)
    description = models.TextField(blank=True, default='')
    reading_time = models.CharField(max_length=40, default='5 min read')

    category = models.ForeignKey(
        ContentCategory, null=True, blank=True, on_delete=models.SET_NULL, related_name='revisions'
    )
    tags = models.ManyToManyField(ContentTag, blank=True, related_name='revisions')
    author_profile = models.ForeignKey(
        EditorialAuthorProfile, null=True, blank=True, on_delete=models.SET_NULL, related_name='revisions'
    )
    featured_asset = models.ForeignKey(
        EditorialAsset, null=True, blank=True, on_delete=models.SET_NULL, related_name='featured_revisions'
    )
    featured_asset_version = models.ForeignKey(
        AssetFileVersion, null=True, blank=True, on_delete=models.SET_NULL, related_name='+'
    )
    featured_image_url = models.URLField(max_length=500, blank=True, default='')

    block_schema_version = models.PositiveSmallIntegerField(default=1)
    body_blocks = models.JSONField(default=list, blank=True)
    faqs = models.JSONField(default=list, blank=True)

    # Phase 3 localization, targeting & SEO optimization metadata
    language = models.CharField(max_length=16, default='en')
    target_states = models.JSONField(default=list, blank=True)
    target_cities = models.JSONField(default=list, blank=True)
    focus_keyword = models.CharField(max_length=160, blank=True, default='')
    related_keywords = models.JSONField(default=list, blank=True)
    schema_types = models.JSONField(default=list, blank=True)
    link_scan_results = models.JSONField(default=dict, blank=True)

    # Core stable references (read-only links to PathUp Core)
    related_colleges = models.ManyToManyField(
        'colleges.College', blank=True, related_name='cms_referenced_revisions'
    )
    related_courses = models.ManyToManyField(
        'colleges.Course', blank=True, related_name='cms_referenced_revisions'
    )
    related_guide_slugs = models.JSONField(default=list, blank=True)

    # SEO & Social Card OG fields
    seo_title = models.CharField(max_length=160, blank=True, default='')
    seo_description = models.CharField(max_length=320, blank=True, default='')
    canonical_path = models.CharField(max_length=255, blank=True, default='')
    noindex = models.BooleanField(default=False)
    og_title = models.CharField(max_length=160, blank=True, default='')
    og_description = models.CharField(max_length=320, blank=True, default='')
    og_image_asset = models.ForeignKey(
        EditorialAsset, null=True, blank=True, on_delete=models.SET_NULL, related_name='og_revisions'
    )

    # Optional AI provenance metadata (suggestions only, never auto-published)
    ai_provenance = models.JSONField(default=dict, blank=True)
    edited_by_user_ids = models.JSONField(default=list, blank=True)

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='cms_created_revisions'
    )
    submitted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='cms_submitted_revisions'
    )
    submitted_at = models.DateTimeField(null=True, blank=True)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='cms_reviewed_revisions'
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    review_decision_note = models.TextField(blank=True, default='')

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-revision_number', '-id']
        constraints = [
            models.UniqueConstraint(
                fields=['article', 'revision_number'],
                name='uniq_cms_article_revision_number',
            ),
        ]
        indexes = [
            models.Index(fields=['article', 'workflow_status'], name='cms_rev_art_status_idx'),
        ]

    def __str__(self):
        return f"{self.article.slug} v{self.revision_number} ({self.workflow_status})"


class ClaimEvidence(models.Model):
    """
    Source citation and fact-verification record attached to consequential claims
    (tuition fees, eligibility rules, deadlines, accreditations, cutoffs) on a revision.
    """

    CATEGORY_CHOICES = [
        ('fee', 'Tuition / Fee'),
        ('eligibility', 'Eligibility Rule'),
        ('deadline', 'Admission / Exam Deadline'),
        ('accreditation', 'Accreditation / Ranking'),
        ('cutoff', 'Cutoff / Rank'),
        ('general', 'General Factual Claim'),
    ]

    SOURCE_TYPE_CHOICES = [
        ('official_govt', 'Official Government / Counseling Portal'),
        ('university_prospectus', 'University / College Prospectus'),
        ('exam_authority', 'Exam Conducting Body'),
        ('college_website', 'Official College Website'),
        ('regulatory_body', 'Regulatory Body (AICTE/UGC/NAAC/NMC)'),
        ('other', 'Other Primary Source'),
    ]

    STATUS_CHOICES = [
        ('pending', 'Pending Verification'),
        ('verified', 'Verified'),
        ('rejected', 'Rejected / Evidence Insufficient'),
        ('needs_update', 'Needs Refresh'),
    ]

    revision = models.ForeignKey(ArticleRevision, on_delete=models.CASCADE, related_name='claims')
    claim_key = models.CharField(max_length=120, blank=True, default='general')
    claim_category = models.CharField(max_length=30, choices=CATEGORY_CHOICES, default='general', db_index=True)
    claim_statement = models.TextField()
    source_url = models.URLField(max_length=500)
    source_type = models.CharField(max_length=40, choices=SOURCE_TYPE_CHOICES, default='official_govt')
    source_publisher = models.CharField(max_length=160, blank=True, default='')
    accessed_at = models.DateField(null=True, blank=True)
    supporting_asset = models.ForeignKey(
        EditorialAsset, null=True, blank=True, on_delete=models.SET_NULL, related_name='claim_evidence_refs'
    )
    applicable_year = models.CharField(max_length=32, default='2026-27')
    scope_note = models.CharField(max_length=255, blank=True, default='')

    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending', db_index=True)
    verified_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='cms_verified_claims'
    )
    verified_at = models.DateTimeField(null=True, blank=True)
    verification_note = models.TextField(blank=True, default='')

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['id']

    def __str__(self):
        return f"[{self.claim_category}:{self.status}] {self.claim_statement[:60]}"


class SlugRedirect(models.Model):
    """Permanent 301 redirect alias preserved when a published article slug is renamed."""

    old_slug = models.SlugField(max_length=220, unique=True, db_index=True)
    article = models.ForeignKey(EditorialArticle, on_delete=models.CASCADE, related_name='slug_redirects')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.old_slug} -> {self.article.slug}"


class PreviewGrant(models.Model):
    """Scoped, short-lived, revocable preview token bound to one revision and creator."""

    token_hash = models.CharField(max_length=64, unique=True, db_index=True)
    article = models.ForeignKey(EditorialArticle, on_delete=models.CASCADE, related_name='preview_grants')
    revision = models.ForeignKey(ArticleRevision, on_delete=models.CASCADE, related_name='preview_grants')
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='cms_preview_grants'
    )
    expires_at = models.DateTimeField(db_index=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def is_active(self, now=None) -> bool:
        check_time = now or timezone.now()
        return self.revoked_at is None and self.expires_at > check_time

    def __str__(self):
        return f"PreviewGrant({self.article.slug} v{self.revision.revision_number})"


class EditorialAuditLog(models.Model):
    """Append-only editorial & security audit trail for CMS mutations and role changes."""

    article = models.ForeignKey(
        EditorialArticle, null=True, blank=True, on_delete=models.SET_NULL, related_name='audit_logs'
    )
    revision = models.ForeignKey(
        ArticleRevision, null=True, blank=True, on_delete=models.SET_NULL, related_name='audit_logs'
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='cms_audit_logs'
    )
    actor_username = models.CharField(max_length=150)
    actor_role = models.CharField(max_length=64, blank=True, default='')
    action = models.CharField(max_length=64, db_index=True)
    proposal_id = models.PositiveIntegerField(null=True, blank=True, db_index=True)
    target_type = models.CharField(max_length=32, blank=True, default='', db_index=True)
    target_id = models.PositiveIntegerField(null=True, blank=True, db_index=True)
    reason = models.TextField(blank=True, default='')
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['-created_at', '-id']
        indexes = [
            models.Index(fields=['article', 'created_at'], name='cms_audit_art_ts_idx'),
        ]

    def __str__(self):
        return f"{self.created_at:%Y-%m-%d %H:%M} | {self.actor_username} | {self.action}"


# ─── Phase 1: Security, Scoping, RBAC Settings, Tasks & Notifications ────────


class UserEditorialScope(models.Model):
    """Server-enforced regional access boundary per CMS staff account."""

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='cms_scope'
    )
    all_states = models.BooleanField(default=True, db_index=True)
    allowed_states = models.JSONField(default=list, blank=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+'
    )
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        scope_label = 'All Regions' if self.all_states else ', '.join(self.allowed_states or ['None'])
        return f"{self.user.username} ({scope_label})"


class UserSecurityProfile(models.Model):
    """Stores durable JWT epoch, TOTP MFA secrets/recovery codes, and UI preferences."""

    THEME_CHOICES = [
        ('light', 'Light'),
        ('dark', 'Dark'),
    ]

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='cms_security'
    )
    token_epoch = models.PositiveIntegerField(default=1)
    mfa_enabled = models.BooleanField(default=False, db_index=True)
    totp_secret_encrypted = models.CharField(max_length=512, blank=True, default='')
    pending_totp_secret_encrypted = models.CharField(max_length=512, blank=True, default='')
    backup_codes_hashes = models.JSONField(default=list, blank=True)
    mfa_enrolled_at = models.DateTimeField(null=True, blank=True)
    last_mfa_verified_at = models.DateTimeField(null=True, blank=True)
    last_active_at = models.DateTimeField(null=True, blank=True, db_index=True)
    theme_preference = models.CharField(max_length=16, choices=THEME_CHOICES, default='light')
    dashboard_layout = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"SecurityProfile({self.user.username}, epoch={self.token_epoch}, mfa={self.mfa_enabled})"


class UserSessionRecord(models.Model):
    """Durable session ledger surviving Redis cache/broker outages."""

    session_id = models.UUIDField(default=uuid.uuid4, unique=True, db_index=True)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='cms_sessions'
    )
    access_jti = models.CharField(max_length=64, db_index=True)
    refresh_jti = models.CharField(max_length=64, blank=True, default='', db_index=True)
    token_epoch = models.PositiveIntegerField(default=1)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.CharField(max_length=300, blank=True, default='')
    is_mfa_verified = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    last_seen_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(db_index=True)
    revoked_at = models.DateTimeField(null=True, blank=True, db_index=True)
    revoked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='revoked_cms_sessions'
    )
    revoked_reason = models.CharField(max_length=255, blank=True, default='')

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['user', 'revoked_at', 'expires_at'], name='cms_sess_user_active_idx'),
        ]

    def is_active(self, now=None) -> bool:
        check = now or timezone.now()
        return self.revoked_at is None and self.expires_at > check

    def __str__(self):
        return f"Session({self.user.username}, {self.session_id})"


class LoginAuditEvent(models.Model):
    """Security authentication event stream for login, MFA, invite, and revocation tracking."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='cms_login_events'
    )
    username_attempted = models.CharField(max_length=150, db_index=True)
    event_type = models.CharField(max_length=48, db_index=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.CharField(max_length=300, blank=True, default='')
    details = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['-created_at', '-id']

    def __str__(self):
        return f"{self.created_at:%Y-%m-%d %H:%M} | {self.username_attempted} | {self.event_type}"


class UserInvitation(models.Model):
    """Invite-only onboarding token binding predefined roles and regional scope."""

    email = models.EmailField(db_index=True)
    username_suggestion = models.CharField(max_length=150, blank=True, default='')
    full_name = models.CharField(max_length=150, blank=True, default='')
    token_hash = models.CharField(max_length=64, unique=True, db_index=True)
    roles = models.JSONField(default=list)
    all_states = models.BooleanField(default=False)
    allowed_states = models.JSONField(default=list, blank=True)
    invited_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='sent_cms_invitations'
    )
    accepted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='accepted_cms_invitation'
    )
    accepted_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField(db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def is_active(self, now=None) -> bool:
        check = now or timezone.now()
        return self.accepted_at is None and self.revoked_at is None and self.expires_at > check

    def __str__(self):
        return f"Invite({self.email}, roles={self.roles})"


class PasswordResetRequest(models.Model):
    """Expiring single-use staff password reset token record."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='cms_password_resets'
    )
    token_hash = models.CharField(max_length=64, unique=True, db_index=True)
    expires_at = models.DateTimeField(db_index=True)
    used_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def is_active(self, now=None) -> bool:
        check = now or timezone.now()
        return self.used_at is None and self.expires_at > check


class RolePermissionMatrix(models.Model):
    """Persisted permission flags per CMS role shown and edited on /studio/users."""

    role_key = models.CharField(max_length=40, unique=True, db_index=True)
    permissions = models.JSONField(default=dict)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+'
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['role_key']

    def __str__(self):
        return f"RolePermissionMatrix({self.role_key})"


class CMSSetting(models.Model):
    """Key-value configuration store for Workflow, Notification, and Site governance rules."""

    key = models.CharField(max_length=80, unique=True, db_index=True)
    value = models.JSONField(default=dict)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+'
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['key']

    def __str__(self):
        return f"CMSSetting({self.key})"


class EditorialTask(models.Model):
    """Editorial assignment & scheduling task item for Dashboard Tasks & Calendar."""

    PRIORITY_CHOICES = [
        ('high', 'High'),
        ('medium', 'Medium'),
        ('low', 'Low'),
    ]
    STATUS_CHOICES = [
        ('todo', 'To Do'),
        ('in_progress', 'In Progress'),
        ('completed', 'Completed'),
    ]

    title = models.CharField(max_length=220)
    description = models.TextField(blank=True, default='')
    priority = models.CharField(max_length=16, choices=PRIORITY_CHOICES, default='medium', db_index=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='todo', db_index=True)
    due_date = models.DateField(null=True, blank=True, db_index=True)
    target_state = models.CharField(max_length=100, blank=True, default='', db_index=True)
    assigned_to = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='assigned_cms_tasks'
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='created_cms_tasks'
    )
    linked_article = models.ForeignKey(
        EditorialArticle, null=True, blank=True, on_delete=models.SET_NULL, related_name='tasks'
    )
    linked_college = models.ForeignKey(
        'colleges.College', null=True, blank=True, on_delete=models.SET_NULL, related_name='cms_tasks'
    )
    completed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['status', 'due_date', '-id']

    def __str__(self):
        return f"[{self.status}] {self.title}"


class CMSNotification(models.Model):
    """In-app notification inbox for workflow handoffs, alerts, and break-glass overrides."""

    SEVERITY_CHOICES = [
        ('info', 'Info'),
        ('warning', 'Warning'),
        ('critical', 'Critical'),
    ]

    recipient = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='cms_notifications'
    )
    category = models.CharField(max_length=32, default='system', db_index=True)
    severity = models.CharField(max_length=16, choices=SEVERITY_CHOICES, default='info')
    title = models.CharField(max_length=200)
    body = models.TextField(blank=True, default='')
    link_path = models.CharField(max_length=255, blank=True, default='')
    metadata = models.JSONField(default=dict, blank=True)
    is_read = models.BooleanField(default=False, db_index=True)
    read_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['-created_at', '-id']
        indexes = [
            models.Index(fields=['recipient', 'is_read', 'created_at'], name='cms_notif_rec_unread_idx'),
        ]

    def __str__(self):
        return f"{self.recipient.username}: {self.title}"


# ─── Phase 2: Core Data Proposals, Evidence Freeze, Snapshots & Outbox ──────


class DataProposal(models.Model):
    """Governed staging proposal for Core catalog entities without mutating live production rows until published."""

    TARGET_COLLEGE = 'college'
    TARGET_COURSE = 'course'
    TARGET_COLLEGE_COURSE = 'college_course'
    TARGET_TYPE_CHOICES = [
        (TARGET_COLLEGE, 'College'),
        (TARGET_COURSE, 'Course Template'),
        (TARGET_COLLEGE_COURSE, 'College Course Offering'),
    ]

    ACTION_CHOICES = [
        ('create', 'Create'),
        ('update', 'Update'),
        ('archive', 'Archive'),
        ('unarchive', 'Unarchive'),
        ('remove_offering', 'Remove Offering'),
        ('merge_alias', 'Merge Course Alias'),
    ]

    STATUS_DRAFT = 'DRAFT'
    STATUS_IN_REVIEW = 'IN_REVIEW'
    STATUS_CHANGES_REQUESTED = 'CHANGES_REQUESTED'
    STATUS_REJECTED = 'REJECTED'
    STATUS_APPROVED = 'APPROVED'
    STATUS_CONFLICT = 'CONFLICT'
    STATUS_PUBLISHED = 'PUBLISHED'
    STATUS_SUPERSEDED = 'SUPERSEDED'
    STATUS_CHOICES = [
        (STATUS_DRAFT, 'Draft'),
        (STATUS_IN_REVIEW, 'In Review'),
        (STATUS_CHANGES_REQUESTED, 'Changes Requested'),
        (STATUS_REJECTED, 'Rejected'),
        (STATUS_APPROVED, 'Approved'),
        (STATUS_CONFLICT, 'Conflict'),
        (STATUS_PUBLISHED, 'Published'),
        (STATUS_SUPERSEDED, 'Superseded'),
    ]

    SOURCE_CHOICES = [
        ('studio', 'Studio Editor'),
        ('csv_import', 'CSV/Excel Import'),
        ('correction_report', 'Student Correction Report'),
        ('rollback', 'Snapshot Rollback'),
    ]

    target_type = models.CharField(max_length=32, choices=TARGET_TYPE_CHOICES, db_index=True)
    action = models.CharField(max_length=32, choices=ACTION_CHOICES, default='update', db_index=True)
    status = models.CharField(max_length=24, choices=STATUS_CHOICES, default=STATUS_DRAFT, db_index=True)
    source_type = models.CharField(max_length=32, choices=SOURCE_CHOICES, default='studio')

    target_college = models.ForeignKey(
        'colleges.College', null=True, blank=True, on_delete=models.SET_NULL, related_name='data_proposals'
    )
    target_course = models.ForeignKey(
        'colleges.Course', null=True, blank=True, on_delete=models.SET_NULL, related_name='data_proposals'
    )
    target_college_course = models.ForeignKey(
        'colleges.CollegeCourse', null=True, blank=True, on_delete=models.SET_NULL, related_name='data_proposals'
    )
    source_correction_report = models.ForeignKey(
        'colleges.CollegeCorrectionReport',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='data_proposals',
    )

    target_state = models.CharField(max_length=100, blank=True, default='', db_index=True)
    title = models.CharField(max_length=255)
    summary_note = models.TextField(blank=True, default='')

    proposal_revision = models.PositiveIntegerField(default=1)
    parent_proposal = models.ForeignKey(
        'self', null=True, blank=True, on_delete=models.SET_NULL, related_name='child_revisions'
    )

    base_core_version = models.PositiveIntegerField(null=True, blank=True)
    base_snapshot = models.JSONField(default=dict, blank=True)
    proposed_payload = models.JSONField(default=dict, blank=True)
    payload_hash = models.CharField(max_length=64, blank=True, default='')
    is_frozen = models.BooleanField(default=False, db_index=True)

    conflict_context = models.JSONField(null=True, blank=True)
    batch_id = models.CharField(max_length=64, blank=True, default='', db_index=True)

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='created_data_proposals'
    )
    submitted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='submitted_data_proposals',
    )
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='reviewed_data_proposals',
    )
    published_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='published_data_proposals',
    )
    assigned_reviewer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='assigned_data_proposals',
    )
    edited_by_user_ids = models.JSONField(default=list, blank=True)

    review_note = models.TextField(blank=True, default='')
    override_reason = models.TextField(blank=True, default='')
    submitted_at = models.DateTimeField(null=True, blank=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)
    published_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True, db_index=True)

    class Meta:
        ordering = ['-updated_at', '-id']
        indexes = [
            models.Index(fields=['status', 'target_state', 'updated_at'], name='cms_prop_state_upd_idx'),
            models.Index(fields=['target_college', 'status'], name='cms_prop_col_st_idx'),
            models.Index(fields=['target_college_course', 'status'], name='cms_prop_cc_st_idx'),
        ]

    def __str__(self):
        return f"Proposal #{self.id} [{self.target_type}/{self.action}] ({self.status})"


class ProposalEvidence(models.Model):
    """Source citation or uploaded document attached to a DataProposal field and frozen at submit."""

    SOURCE_TYPE_CHOICES = [
        ('official_website', 'Official College Website'),
        ('brochure_pdf', 'Official Prospectus / Brochure'),
        ('nirf_registry', 'NIRF Official Release'),
        ('aicte_disclosure', 'AICTE / UGC Statutory Filing'),
        ('gazette_notification', 'Government / University Fee Order'),
    ]

    proposal = models.ForeignKey(DataProposal, on_delete=models.CASCADE, related_name='evidences')
    field_path = models.CharField(max_length=120, db_index=True)
    claim_statement = models.CharField(max_length=320)
    source_url = models.URLField(max_length=500, blank=True, default='')
    source_type = models.CharField(max_length=40, choices=SOURCE_TYPE_CHOICES, default='official_website')
    applicable_year = models.CharField(max_length=16, blank=True, default='')
    captured_asset = models.ForeignKey(
        EditorialAsset, null=True, blank=True, on_delete=models.SET_NULL, related_name='proposal_evidences'
    )
    is_verified = models.BooleanField(default=False, db_index=True)
    verified_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+'
    )
    verified_at = models.DateTimeField(null=True, blank=True)
    is_frozen = models.BooleanField(default=False)
    evidence_hash = models.CharField(max_length=64, blank=True, default='')
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+'
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['id']

    def __str__(self):
        return f"Evidence({self.field_path}) on Proposal #{self.proposal_id}"


class VerificationComment(models.Model):
    """Discussion thread on a staged DataProposal in /studio/verification."""

    proposal = models.ForeignKey(DataProposal, on_delete=models.CASCADE, related_name='comments')
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+'
    )
    field_path = models.CharField(max_length=120, blank=True, default='')
    body = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['created_at', 'id']

    def __str__(self):
        return f"Comment by {self.author_id} on Proposal #{self.proposal_id}"


class CoreVersionSnapshot(models.Model):
    """Immutable snapshot of a Core entity after an approved commit or compensating rollback."""

    target_type = models.CharField(max_length=32, db_index=True)
    target_id = models.PositiveIntegerField(db_index=True)
    version = models.PositiveIntegerField()
    snapshot_data = models.JSONField(default=dict)
    source = models.CharField(max_length=40, default='proposal_publish')
    proposal = models.ForeignKey(
        DataProposal, null=True, blank=True, on_delete=models.SET_NULL, related_name='snapshots'
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+'
    )
    reason = models.TextField(blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['-version', '-id']
        indexes = [
            models.Index(fields=['target_type', 'target_id', '-version'], name='cms_snap_tgt_ver_idx'),
        ]

    def __str__(self):
        return f"Snapshot({self.target_type}#{self.target_id} v{self.version})"


class DeliveryOutboxEvent(models.Model):
    """Durable transactional outbox guaranteeing eventual sync across Redis, Meilisearch, and Next.js."""

    EVENT_MEILI_UPSERT = 'meilisearch_upsert'
    EVENT_MEILI_DELETE = 'meilisearch_delete'
    EVENT_CORE_CACHE_BUMP = 'core_cache_bump'
    EVENT_SEO_AGGREGATES = 'seo_aggregates_rebuild'
    EVENT_NEXT_REVALIDATE = 'next_revalidate'
    EVENT_WEBHOOK_DISPATCH = 'webhook_dispatch'
    EVENT_CHOICES = [
        (EVENT_MEILI_UPSERT, 'Meilisearch Upsert'),
        (EVENT_MEILI_DELETE, 'Meilisearch Delete'),
        (EVENT_CORE_CACHE_BUMP, 'Core Cache Version Bump'),
        (EVENT_SEO_AGGREGATES, 'SEO Aggregates Rebuild'),
        (EVENT_NEXT_REVALIDATE, 'Next.js Revalidate'),
        (EVENT_WEBHOOK_DISPATCH, 'Webhook Dispatch'),
    ]

    STATUS_PENDING = 'PENDING'
    STATUS_PROCESSING = 'PROCESSING'
    STATUS_SUCCEEDED = 'SUCCEEDED'
    STATUS_FAILED = 'FAILED'
    STATUS_DEAD_LETTER = 'DEAD_LETTER'
    STATUS_CHOICES = [
        (STATUS_PENDING, 'Pending'),
        (STATUS_PROCESSING, 'Processing'),
        (STATUS_SUCCEEDED, 'Succeeded'),
        (STATUS_FAILED, 'Failed'),
        (STATUS_DEAD_LETTER, 'Dead Letter'),
    ]

    event_type = models.CharField(max_length=48, choices=EVENT_CHOICES, db_index=True)
    dedupe_key = models.CharField(max_length=160, blank=True, default='', db_index=True)
    payload = models.JSONField(default=dict)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_PENDING, db_index=True)
    attempts = models.PositiveIntegerField(default=0)
    max_attempts = models.PositiveIntegerField(default=5)
    next_retry_at = models.DateTimeField(db_index=True)
    last_error = models.TextField(blank=True, default='')
    claim_token = models.CharField(max_length=64, blank=True, default='')
    processing_started_at = models.DateTimeField(null=True, blank=True)
    lease_expires_at = models.DateTimeField(null=True, blank=True, db_index=True)
    last_initiated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='cms_outbox_actions'
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    processed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at', '-id']
        indexes = [
            models.Index(fields=['status', 'next_retry_at'], name='cms_outbox_due_idx'),
        ]

    def __str__(self):
        return f"Outbox #{self.id} [{self.event_type}] {self.status}"


class ImportBatchRecord(models.Model):
    """Audit record for CSV/Excel bulk import previews, staged proposal batches, and audited seed runs."""

    batch_id = models.CharField(max_length=64, unique=True, db_index=True)
    source_label = models.CharField(max_length=120)
    mode = models.CharField(max_length=24, default='stage')
    filename = models.CharField(max_length=255, blank=True, default='')
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='cms_import_batches'
    )
    total_rows = models.PositiveIntegerField(default=0)
    staged_proposals_count = models.PositiveIntegerField(default=0)
    warnings_count = models.PositiveIntegerField(default=0)
    errors_count = models.PositiveIntegerField(default=0)
    summary_json = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['-created_at', '-id']

    def __str__(self):
        return f"ImportBatch({self.batch_id}, mode={self.mode}, staged={self.staged_proposals_count})"


# ─── P1: Contextual Block Comments & Approved Educational Data Snapshots ──────


class ArticleComment(models.Model):
    """Contextual editorial comment thread anchored to an ArticleRevision and optional block_id."""

    article = models.ForeignKey(EditorialArticle, on_delete=models.CASCADE, related_name='comments')
    revision = models.ForeignKey(ArticleRevision, on_delete=models.CASCADE, related_name='comments')
    block_id = models.CharField(max_length=80, blank=True, default='', db_index=True)
    parent = models.ForeignKey(
        'self', null=True, blank=True, on_delete=models.CASCADE, related_name='replies'
    )
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='cms_article_comments'
    )
    body = models.TextField()
    is_resolved = models.BooleanField(default=False, db_index=True)
    resolved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='cms_resolved_comments'
    )
    resolved_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['created_at', 'id']
        indexes = [
            models.Index(fields=['revision', 'block_id', 'is_resolved'], name='cms_art_comment_rev_blk_idx'),
        ]

    def __str__(self):
        scope = self.block_id or 'article'
        return f"Comment #{self.id} on {self.article.slug} ({scope})"


class EducationalDataSnapshot(models.Model):
    """
    Persisted Core educational data snapshot captured for a block inside an ArticleRevision,
    supporting freshness/staleness detection when canonical Core records change.
    """

    ENTITY_CHOICES = [
        ('college', 'College'),
        ('course', 'Course'),
    ]

    article = models.ForeignKey(EditorialArticle, on_delete=models.CASCADE, related_name='educational_snapshots')
    revision = models.ForeignKey(ArticleRevision, on_delete=models.CASCADE, related_name='educational_snapshots')
    block_id = models.CharField(max_length=80, db_index=True)
    entity_type = models.CharField(max_length=20, choices=ENTITY_CHOICES, db_index=True)
    entity_id = models.PositiveIntegerField(db_index=True)
    snapshot_payload = models.JSONField(default=dict, blank=True)
    source_updated_at = models.DateTimeField(null=True, blank=True)
    captured_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='cms_captured_snapshots'
    )
    captured_at = models.DateTimeField(auto_now_add=True)
    is_stale = models.BooleanField(default=False, db_index=True)
    stale_detected_at = models.DateTimeField(null=True, blank=True)
    stale_reason = models.CharField(max_length=255, blank=True, default='')

    class Meta:
        ordering = ['-captured_at', '-id']
        constraints = [
            models.UniqueConstraint(
                fields=['revision', 'block_id', 'entity_type', 'entity_id'],
                name='uniq_cms_rev_blk_entity_snapshot',
            ),
        ]
        indexes = [
            models.Index(fields=['entity_type', 'entity_id', 'is_stale'], name='cms_snap_entity_stale_idx'),
        ]

    def __str__(self):
        return f"Snapshot {self.entity_type}:{self.entity_id} rev={self.revision_id} stale={self.is_stale}"


# ─── Phase 4: Unified Redirects, 404 Monitor, Static Pages & SEO Builder ─────


class RedirectRule(models.Model):
    """Managed 301 / 302 / 410 redirect rule with single-hop chain collapsing."""

    STATUS_CHOICES = [
        (301, '301 Permanent Redirect'),
        (302, '302 Temporary Redirect'),
        (410, '410 Gone (Withdrawn)'),
    ]

    source_path = models.CharField(max_length=255, unique=True, db_index=True)
    target_path = models.CharField(max_length=255, blank=True, default='')
    status_code = models.PositiveSmallIntegerField(choices=STATUS_CHOICES, default=301)
    is_active = models.BooleanField(default=True, db_index=True)
    hit_count = models.PositiveIntegerField(default=0)
    note = models.CharField(max_length=255, blank=True, default='')
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='cms_redirect_rules'
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-updated_at', '-id']

    def __str__(self):
        return f"{self.source_path} -> {self.target_path or 'GONE'} ({self.status_code})"


class NotFoundEvent(models.Model):
    """Aggregated 404 monitor tracking unmatched public paths for redirect triage."""

    path = models.CharField(max_length=255, unique=True, db_index=True)
    hit_count = models.PositiveIntegerField(default=1)
    last_referrer = models.CharField(max_length=500, blank=True, default='')
    last_seen_at = models.DateTimeField(auto_now=True, db_index=True)
    resolved_redirect = models.ForeignKey(
        RedirectRule, null=True, blank=True, on_delete=models.SET_NULL, related_name='resolved_not_founds'
    )
    is_ignored = models.BooleanField(default=False, db_index=True)

    class Meta:
        ordering = ['-hit_count', '-last_seen_at']

    def __str__(self):
        return f"404 {self.path} ({self.hit_count} hits)"


class SEOLandingPage(models.Model):
    """Programmatic /explore/[slug] landing page backed by Core College.published filters."""

    STATUS_CHOICES = [
        ('DRAFT', 'Draft'),
        ('PUBLISHED', 'Published'),
        ('ARCHIVED', 'Archived'),
    ]

    slug = models.SlugField(max_length=160, unique=True, db_index=True)
    title = models.CharField(max_length=200)
    h1_title = models.CharField(max_length=220, blank=True, default='')
    intro_copy = models.TextField(blank=True, default='')
    filter_criteria = models.JSONField(default=dict, blank=True)
    seo_title = models.CharField(max_length=160, blank=True, default='')
    seo_description = models.CharField(max_length=320, blank=True, default='')
    canonical_path = models.CharField(max_length=255, blank=True, default='')
    noindex = models.BooleanField(default=False)
    schema_types = models.JSONField(default=list, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='DRAFT', db_index=True)
    published_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='cms_seo_landing_pages'
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-updated_at', '-id']

    def __str__(self):
        return f"/explore/{self.slug} ({self.status})"


class StaticPage(models.Model):
    """CMS-managed static informational pages (/about, /admissions, /scholarships)."""

    STATUS_CHOICES = [
        ('DRAFT', 'Draft'),
        ('PUBLISHED', 'Published'),
    ]

    slug = models.SlugField(max_length=120, unique=True, db_index=True)
    title = models.CharField(max_length=200)
    subtitle = models.CharField(max_length=320, blank=True, default='')
    body_blocks = models.JSONField(default=list, blank=True)
    seo_title = models.CharField(max_length=160, blank=True, default='')
    seo_description = models.CharField(max_length=320, blank=True, default='')
    noindex = models.BooleanField(default=False)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='DRAFT', db_index=True)
    published_at = models.DateTimeField(null=True, blank=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='cms_static_pages'
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['slug']

    def __str__(self):
        return f"/{self.slug} ({self.status})"


class DeliveryOutboxAttempt(models.Model):
    """Per-attempt execution log for DeliveryOutboxEvent diagnostics and auditability."""

    outbox_event = models.ForeignKey(DeliveryOutboxEvent, on_delete=models.CASCADE, related_name='attempt_logs')
    attempt_number = models.PositiveIntegerField()
    trigger_source = models.CharField(max_length=24, default='auto')
    initiated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+'
    )
    worker_id = models.CharField(max_length=128, blank=True, default='')
    started_at = models.DateTimeField()
    finished_at = models.DateTimeField()
    status = models.CharField(max_length=20)
    error_message = models.TextField(blank=True, default='')

    class Meta:
        ordering = ['-attempt_number', '-id']

    def __str__(self):
        return f"OutboxAttempt(#{self.outbox_event_id} attempt {self.attempt_number}: {self.status})"


class SearchReindexJob(models.Model):
    """Operational tracker for zero-downtime Meilisearch temporary-index rebuilds and swaps."""

    STATUS_QUEUED = 'queued'
    STATUS_RUNNING = 'running'
    STATUS_SWAPPING = 'swapping'
    STATUS_SUCCEEDED = 'succeeded'
    STATUS_FAILED = 'failed'
    STATUS_CHOICES = [
        (STATUS_QUEUED, 'Queued'),
        (STATUS_RUNNING, 'Running'),
        (STATUS_SWAPPING, 'Swapping'),
        (STATUS_SUCCEEDED, 'Succeeded'),
        (STATUS_FAILED, 'Failed'),
    ]

    TRIGGER_STUDIO = 'studio'
    TRIGGER_CLI = 'cli'

    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_QUEUED, db_index=True)
    trigger_source = models.CharField(max_length=16, default=TRIGGER_STUDIO)
    index_name = models.CharField(max_length=64, default='colleges')
    temp_index_name = models.CharField(max_length=128, blank=True, default='')
    swap_task_uid = models.PositiveBigIntegerField(null=True, blank=True)
    initiated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+'
    )
    total_documents = models.PositiveIntegerField(default=0)
    indexed_documents = models.PositiveIntegerField(default=0)
    error_message = models.TextField(blank=True, default='')
    heartbeat_at = models.DateTimeField(null=True, blank=True, db_index=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['-created_at', '-id']

    def __str__(self):
        return f"SearchReindexJob(#{self.id} {self.index_name}: {self.status})"


class SearchIndexChangeLog(models.Model):
    """Transactional mutation log capturing College, CollegeCourse, Course & Review search updates."""

    ACTION_UPSERT = 'upsert'
    ACTION_DELETE = 'delete'
    ACTION_CHOICES = [
        (ACTION_UPSERT, 'Upsert'),
        (ACTION_DELETE, 'Delete'),
    ]

    college_id = models.PositiveBigIntegerField(db_index=True)
    action = models.CharField(max_length=16, choices=ACTION_CHOICES, default=ACTION_UPSERT)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['id']

    def __str__(self):
        return f"SearchChange(#{self.id} col={self.college_id} {self.action})"


class WebhookEndpoint(models.Model):
    """Outbound webhook subscription with MultiFernet encrypted signing secret at rest."""

    EVENT_COLLEGE_PUBLISHED = 'college.published'
    EVENT_ARTICLE_PUBLISHED = 'article.published'
    EVENT_SEO_PAGE_PUBLISHED = 'seo_page.published'
    EVENT_TEST = 'webhook.test'
    SUPPORTED_EVENTS = (
        EVENT_COLLEGE_PUBLISHED,
        EVENT_ARTICLE_PUBLISHED,
        EVENT_SEO_PAGE_PUBLISHED,
    )

    name = models.CharField(max_length=120)
    url = models.URLField(max_length=500)
    events = models.JSONField(default=list)
    encrypted_secret = models.TextField()
    secret_last4 = models.CharField(max_length=4, default='')
    is_active = models.BooleanField(default=True, db_index=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='cms_webhook_endpoints'
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-updated_at', '-id']

    def __str__(self):
        return f"WebhookEndpoint(#{self.id} {self.name})"


class WebhookDelivery(models.Model):
    """Per-destination durable webhook delivery tied 1:1 to an outbox dispatch event."""

    delivery_id = models.UUIDField(default=uuid.uuid4, unique=True, db_index=True)
    endpoint = models.ForeignKey(WebhookEndpoint, on_delete=models.CASCADE, related_name='deliveries')
    source_event_key = models.CharField(max_length=160)
    outbox_event = models.OneToOneField(DeliveryOutboxEvent, on_delete=models.CASCADE, related_name='webhook_delivery')
    event_name = models.CharField(max_length=64, db_index=True)
    payload = models.JSONField(default=dict)
    status = models.CharField(
        max_length=20, choices=DeliveryOutboxEvent.STATUS_CHOICES, default=DeliveryOutboxEvent.STATUS_PENDING, db_index=True
    )
    attempts = models.PositiveIntegerField(default=0)
    last_status_code = models.PositiveIntegerField(null=True, blank=True)
    last_error = models.TextField(blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    delivered_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at', '-id']
        constraints = [
            models.UniqueConstraint(fields=['endpoint', 'source_event_key'], name='uniq_webhook_endpoint_event'),
        ]

    def __str__(self):
        return f"WebhookDelivery({self.delivery_id} -> {self.endpoint_id}: {self.status})"


class WebhookDeliveryAttempt(models.Model):
    """Attempt history linked to a stable WebhookDelivery.delivery_id with redacted response snippet."""

    delivery = models.ForeignKey(WebhookDelivery, on_delete=models.CASCADE, related_name='attempt_logs')
    attempt_number = models.PositiveIntegerField()
    status_code = models.PositiveIntegerField(null=True, blank=True)
    success = models.BooleanField(default=False)
    resolved_ip = models.CharField(max_length=64, blank=True, default='')
    duration_ms = models.PositiveIntegerField(default=0)
    response_snippet = models.TextField(blank=True, default='')
    error_message = models.TextField(blank=True, default='')
    attempted_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-attempt_number', '-id']

    def __str__(self):
        return f"WebhookAttempt({self.delivery.delivery_id} #{self.attempt_number}: {self.status_code})"
