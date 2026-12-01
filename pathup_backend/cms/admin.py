from django.contrib import admin
from .models import (
    ArticleRevision,
    AssetFileVersion,
    CMSNotification,
    CMSSetting,
    ClaimEvidence,
    ContentCategory,
    ContentTag,
    CoreVersionSnapshot,
    DataProposal,
    DeliveryOutboxEvent,
    EditorialArticle,
    EditorialAsset,
    EditorialAuditLog,
    EditorialAuthorProfile,
    EditorialTask,
    ImportBatchRecord,
    LoginAuditEvent,
    PreviewGrant,
    ProposalEvidence,
    RolePermissionMatrix,
    SlugRedirect,
    UserEditorialScope,
    UserInvitation,
    UserSecurityProfile,
    UserSessionRecord,
    VerificationComment,
)


class ClaimEvidenceInline(admin.TabularInline):
    model = ClaimEvidence
    extra = 0
    fields = ('claim_category', 'claim_statement', 'source_url', 'applicable_year', 'status', 'verified_by')
    readonly_fields = ('verified_by', 'verified_at')


class ArticleRevisionInline(admin.TabularInline):
    model = ArticleRevision
    extra = 0
    fields = ('revision_number', 'workflow_status', 'is_frozen', 'proposed_slug', 'title', 'created_by', 'reviewed_by')
    readonly_fields = ('revision_number', 'workflow_status', 'is_frozen', 'created_by', 'reviewed_by')
    show_change_link = True


@admin.register(ContentCategory)
class ContentCategoryAdmin(admin.ModelAdmin):
    list_display = ('name', 'slug', 'display_order', 'is_active')
    list_editable = ('display_order', 'is_active')
    search_fields = ('name', 'slug')
    prepopulated_fields = {'slug': ('name',)}


@admin.register(ContentTag)
class ContentTagAdmin(admin.ModelAdmin):
    list_display = ('name', 'slug', 'merged_into')
    search_fields = ('name', 'slug')
    prepopulated_fields = {'slug': ('name',)}


@admin.register(EditorialAuthorProfile)
class EditorialAuthorProfileAdmin(admin.ModelAdmin):
    list_display = ('display_name', 'role_title', 'user')
    search_fields = ('display_name', 'role_title', 'user__username')


@admin.register(EditorialAsset)
class EditorialAssetAdmin(admin.ModelAdmin):
    list_display = ('title', 'status', 'license_type', 'rights_expires_at', 'uploaded_by', 'created_at')
    list_filter = ('status', 'license_type')
    search_fields = ('title', 'alt_text', 'attribution')


@admin.register(EditorialArticle)
class EditorialArticleAdmin(admin.ModelAdmin):
    list_display = ('slug', 'content_type', 'status', 'category', 'is_featured', 'is_popular', 'published_at')
    list_filter = ('status', 'content_type', 'category', 'is_featured', 'is_popular')
    search_fields = ('slug', 'public_id')
    readonly_fields = ('public_id', 'published_revision', 'working_revision', 'first_published_at', 'published_at')
    inlines = [ArticleRevisionInline]


@admin.register(ArticleRevision)
class ArticleRevisionAdmin(admin.ModelAdmin):
    list_display = ('article', 'revision_number', 'workflow_status', 'is_frozen', 'proposed_slug', 'title', 'updated_at')
    list_filter = ('workflow_status', 'is_frozen')
    search_fields = ('title', 'proposed_slug', 'article__slug')
    readonly_fields = ('article', 'revision_number', 'draft_version', 'is_frozen', 'submitted_at', 'reviewed_at')
    inlines = [ClaimEvidenceInline]


@admin.register(SlugRedirect)
class SlugRedirectAdmin(admin.ModelAdmin):
    list_display = ('old_slug', 'article', 'created_at')
    search_fields = ('old_slug', 'article__slug')


@admin.register(PreviewGrant)
class PreviewGrantAdmin(admin.ModelAdmin):
    list_display = ('article', 'revision', 'created_by', 'expires_at', 'revoked_at')
    readonly_fields = ('token_hash',)


@admin.register(EditorialAuditLog)
class EditorialAuditLogAdmin(admin.ModelAdmin):
    list_display = ('created_at', 'actor_username', 'actor_role', 'action', 'article', 'revision')
    list_filter = ('action', 'actor_role')
    search_fields = ('actor_username', 'reason', 'article__slug')
    readonly_fields = (
        'article', 'revision', 'actor', 'actor_username', 'actor_role',
        'action', 'reason', 'metadata', 'created_at',
    )

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(UserEditorialScope)
class UserEditorialScopeAdmin(admin.ModelAdmin):
    list_display = ('user', 'all_states', 'updated_at')
    search_fields = ('user__username',)


@admin.register(UserSecurityProfile)
class UserSecurityProfileAdmin(admin.ModelAdmin):
    list_display = ('user', 'mfa_enabled', 'token_epoch', 'last_active_at', 'theme_preference')
    readonly_fields = ('totp_secret_encrypted', 'pending_totp_secret_encrypted', 'backup_codes_hashes')


@admin.register(UserSessionRecord)
class UserSessionRecordAdmin(admin.ModelAdmin):
    list_display = ('user', 'session_id', 'ip_address', 'is_mfa_verified', 'last_seen_at', 'revoked_at')
    search_fields = ('user__username', 'session_id', 'ip_address')


@admin.register(LoginAuditEvent)
class LoginAuditEventAdmin(admin.ModelAdmin):
    list_display = ('created_at', 'username_attempted', 'event_type', 'ip_address')
    list_filter = ('event_type',)
    readonly_fields = ('user', 'username_attempted', 'event_type', 'ip_address', 'user_agent', 'details', 'created_at')


@admin.register(RolePermissionMatrix)
class RolePermissionMatrixAdmin(admin.ModelAdmin):
    list_display = ('role_key', 'updated_at')


@admin.register(CMSSetting)
class CMSSettingAdmin(admin.ModelAdmin):
    list_display = ('key', 'updated_at')


@admin.register(EditorialTask)
class EditorialTaskAdmin(admin.ModelAdmin):
    list_display = ('title', 'priority', 'status', 'due_date', 'target_state', 'assigned_to')
    list_filter = ('status', 'priority')
    search_fields = ('title', 'target_state')


@admin.register(CMSNotification)
class CMSNotificationAdmin(admin.ModelAdmin):
    list_display = ('recipient', 'category', 'severity', 'title', 'is_read', 'created_at')
    list_filter = ('category', 'severity', 'is_read')


@admin.register(UserInvitation)
class UserInvitationAdmin(admin.ModelAdmin):
    list_display = ('email', 'all_states', 'invited_by', 'accepted_at', 'expires_at')


@admin.register(DataProposal)
class DataProposalAdmin(admin.ModelAdmin):
    list_display = ('id', 'title', 'target_type', 'action', 'status', 'target_state', 'base_core_version', 'updated_at')
    list_filter = ('status', 'target_type', 'action', 'source_type')
    search_fields = ('title', 'target_state', 'batch_id')
    readonly_fields = ('payload_hash', 'is_frozen', 'base_snapshot', 'conflict_context')


@admin.register(ProposalEvidence)
class ProposalEvidenceAdmin(admin.ModelAdmin):
    list_display = ('proposal', 'field_path', 'source_type', 'is_verified', 'is_frozen')
    list_filter = ('is_verified', 'source_type', 'is_frozen')


@admin.register(VerificationComment)
class VerificationCommentAdmin(admin.ModelAdmin):
    list_display = ('proposal', 'author', 'field_path', 'created_at')


@admin.register(CoreVersionSnapshot)
class CoreVersionSnapshotAdmin(admin.ModelAdmin):
    list_display = ('target_type', 'target_id', 'version', 'source', 'actor', 'created_at')
    list_filter = ('target_type', 'source')


@admin.register(DeliveryOutboxEvent)
class DeliveryOutboxEventAdmin(admin.ModelAdmin):
    list_display = ('id', 'event_type', 'status', 'attempts', 'next_retry_at', 'processed_at')
    list_filter = ('status', 'event_type')


@admin.register(AssetFileVersion)
class AssetFileVersionAdmin(admin.ModelAdmin):
    list_display = ('asset', 'version_number', 'mime_type', 'is_active', 'replaced_at', 'created_at')
    list_filter = ('is_active', 'mime_type')


@admin.register(ImportBatchRecord)
class ImportBatchRecordAdmin(admin.ModelAdmin):
    list_display = ('batch_id', 'source_label', 'mode', 'total_rows', 'staged_proposals_count', 'created_at')
    list_filter = ('mode',)
    search_fields = ('batch_id', 'source_label', 'filename')
