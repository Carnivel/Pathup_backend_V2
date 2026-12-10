from django.conf import settings
from rest_framework import serializers
from .blocks import has_schema_v3_features, has_schema_v4_features, is_safe_url
from .core_adapter import resolve_college_references, resolve_course_references
from .services import compute_body_word_count, evaluate_revision_checklist, get_editor_v2_policy_for_user
from .models import (
    ArticleComment,
    ArticleRevision,
    AssetFileVersion,
    CMSNotification,
    CMSSetting,
    ClaimEvidence,
    ContentCategory,
    ContentTag,
    EditorialArticle,
    EditorialAsset,
    EditorialAuditLog,
    EditorialAuthorProfile,
    EditorialTask,
    EducationalDataSnapshot,
    LoginAuditEvent,
    RolePermissionMatrix,
    UserEditorialScope,
    UserInvitation,
    UserSecurityProfile,
    UserSessionRecord,
)
from .permissions import get_user_cms_roles, user_requires_mfa
from .scoping import get_user_region_scope


def _asset_url(asset: EditorialAsset | None, request=None, version_obj: AssetFileVersion | None = None) -> str:
    use_relative = bool(getattr(settings, 'PATHUP_PRIVATE_PILOT', False))
    if version_obj and getattr(version_obj, 'file', None):
        url = version_obj.file.url
        return url if (use_relative or not request) else request.build_absolute_uri(url)
    if not asset:
        return ''
    if asset.current_version and getattr(asset.current_version, 'file', None):
        url = asset.current_version.file.url
        return url if (use_relative or not request) else request.build_absolute_uri(url)
    if asset.file:
        url = asset.file.url
        return url if (use_relative or not request) else request.build_absolute_uri(url)
    return asset.external_url or ''


def compute_article_seo_score(rev: ArticleRevision | None) -> int:
    """Compute a deterministic 0-100 informational content & SEO readiness indicator (non-blocking)."""
    if not rev:
        return 0
    score = 0
    title = (rev.seo_title or rev.title or '').strip()
    desc = (rev.seo_description or rev.description or '').strip()
    blocks = rev.body_blocks or []
    words = compute_body_word_count(blocks, rev.faqs)
    if 20 <= len(title) <= 70:
        score += 20
    elif title:
        score += 10
    if 70 <= len(desc) <= 170:
        score += 20
    elif desc:
        score += 10
    if any(b.get('type') in ('section_heading', 'heading') for b in blocks if isinstance(b, dict)):
        score += 15
    if words >= 120:
        score += 20
    elif words >= 30:
        score += 10
    if rev.featured_asset_id or rev.featured_image_url:
        score += 15
    if (rev.focus_keyword or '').strip() or (rev.faqs and len(rev.faqs) > 0):
        score += 10
    return min(100, score)


def _enrich_blocks_for_output(blocks: list, request=None) -> list:
    if not blocks:
        return []
    asset_ids = set()
    asset_ver_ids = set()
    college_ids = []
    course_ids = []
    related_slugs = set()

    for b in blocks:
        if not isinstance(b, dict):
            continue
        b_type = b.get('type')
        if b_type == 'image':
            if b.get('asset_id'):
                asset_ids.add(b['asset_id'])
            if b.get('asset_version_id'):
                asset_ver_ids.add(b['asset_version_id'])
        elif b_type == 'image_gallery':
            for it in b.get('items') or []:
                if it.get('asset_id'):
                    asset_ids.add(it['asset_id'])
                if it.get('asset_version_id'):
                    asset_ver_ids.add(it['asset_version_id'])
        elif b_type in ('college_embed', 'college_card', 'fee_structure', 'placement_stats', 'cutoff_table') and b.get('college_id'):
            college_ids.append(b['college_id'])
        elif b_type == 'college_comparison':
            for cid in b.get('college_ids') or []:
                if isinstance(cid, int) and cid > 0:
                    college_ids.append(cid)
        if b_type in ('course_card', 'fee_structure') and b.get('course_id'):
            course_ids.append(b['course_id'])
        elif b_type == 'related_articles':
            for s in b.get('slugs') or []:
                related_slugs.add(s)

    assets_map = {a.id: a for a in EditorialAsset.objects.select_related('current_version').filter(id__in=asset_ids)} if asset_ids else {}
    vers_map = {v.id: v for v in AssetFileVersion.objects.filter(id__in=asset_ver_ids)} if asset_ver_ids else {}
    colleges_map = {c['id']: c for c in resolve_college_references(college_ids)} if college_ids else {}
    courses_map = {c['id']: c for c in resolve_course_references(course_ids)} if course_ids else {}
    guides_map = (
        {
            g.slug: {'slug': g.slug, 'title': g.published_revision.title if g.published_revision else g.slug}
            for g in EditorialArticle.objects.filter(slug__in=related_slugs, status='PUBLISHED', deleted_at__isnull=True).select_related('published_revision')
        }
        if related_slugs
        else {}
    )
    catalog_cards = {}
    if getattr(settings, 'PATHUP_PHASE3A_COMPATIBILITY', False) and any(
        isinstance(block, dict) and block.get('catalog_reference') for block in blocks
    ):
        from core_v2.article_references import render_cards
        catalog_cards = render_cards(blocks)

    def _resolve_img_entry(entry: dict) -> dict:
        out = dict(entry)
        aid = out.get('asset_id')
        if aid:
            asset = assets_map.get(aid)
            if asset and asset.is_rights_valid():
                ver = vers_map.get(out.get('asset_version_id')) if out.get('asset_version_id') else asset.current_version
                out['url'] = _asset_url(asset, request=request, version_obj=ver)
                out['alt'] = out.get('alt') or asset.alt_text
                out['caption'] = out.get('caption') or asset.caption
                out['attribution'] = asset.attribution
            else:
                out['unavailable'] = True
                out['url'] = ''
        return out

    enriched = []
    for blk in blocks:
        item = dict(blk)
        b_type = item.get('type')
        if item.pop('catalog_reference', None):
            item.pop('catalog_label', None)
            if b_type in ('college_card', 'college_embed', 'course_card'):
                item['course' if b_type == 'course_card' else 'college'] = catalog_cards.get(item.get('id')) or {
                    'name': 'Verified catalog reference unavailable', 'available': False, 'slug': None,
                }
        if b_type == 'image':
            item = _resolve_img_entry(item)
        elif b_type == 'image_gallery':
            item['items'] = [_resolve_img_entry(it) for it in item.get('items') or []]
        elif b_type in ('college_embed', 'college_card', 'fee_structure', 'placement_stats', 'cutoff_table') and item.get('college_id'):
            item['college'] = colleges_map.get(item['college_id']) or {
                'id': item['college_id'],
                'name': 'Unavailable Institution',
                'slug': None,
                'available': False,
            }
        elif b_type == 'college_comparison':
            item['colleges'] = [
                colleges_map.get(cid) or {'id': cid, 'name': 'Unavailable Institution', 'slug': None, 'available': False}
                for cid in (item.get('college_ids') or [])
            ]
        if b_type in ('course_card', 'fee_structure') and item.get('course_id'):
            item['course'] = courses_map.get(item['course_id']) or {
                'id': item['course_id'],
                'name': 'Unavailable Course',
                'slug': None,
                'available': False,
            }
        if b_type == 'related_articles':
            item['articles'] = [guides_map[s] for s in item.get('slugs') or [] if s in guides_map]
        enriched.append(item)
    return enriched


class ContentCategorySerializer(serializers.ModelSerializer):
    parent_name = serializers.CharField(source='parent.name', read_only=True, default=None)

    class Meta:
        model = ContentCategory
        fields = ['id', 'name', 'slug', 'parent', 'parent_name', 'description', 'display_order', 'is_active']


class ContentTagSerializer(serializers.ModelSerializer):
    merged_into_slug = serializers.CharField(source='merged_into.slug', read_only=True, default=None)

    class Meta:
        model = ContentTag
        fields = ['id', 'name', 'slug', 'merged_into', 'merged_into_slug']


class EditorialAuthorProfileSerializer(serializers.ModelSerializer):
    avatar = serializers.SerializerMethodField()

    class Meta:
        model = EditorialAuthorProfile
        fields = ['id', 'user', 'display_name', 'role_title', 'bio', 'avatar_url', 'avatar_asset', 'avatar']

    def get_avatar(self, obj):
        request = self.context.get('request')
        if obj.avatar_asset:
            return _asset_url(obj.avatar_asset, request=request)
        return obj.avatar_url or ''


class AssetFileVersionSerializer(serializers.ModelSerializer):
    url = serializers.SerializerMethodField()
    uploaded_by_username = serializers.CharField(source='uploaded_by.username', read_only=True, default=None)

    class Meta:
        model = AssetFileVersion
        fields = [
            'id', 'version_number', 'url', 'sha256_hash', 'mime_type',
            'width', 'height', 'file_size_bytes', 'is_active', 'replaced_at',
            'uploaded_by_username', 'created_at',
        ]

    def get_url(self, obj):
        if not obj.file:
            return ''
        req = self.context.get('request')
        url = obj.file.url
        return req.build_absolute_uri(url) if req else url


class EditorialAssetSerializer(serializers.ModelSerializer):
    url = serializers.SerializerMethodField()
    is_rights_valid = serializers.SerializerMethodField()
    uploaded_by_username = serializers.CharField(source='uploaded_by.username', read_only=True, default=None)
    current_version_id = serializers.IntegerField(source='current_version.id', read_only=True, default=None)
    current_version_number = serializers.IntegerField(source='current_version.version_number', read_only=True, default=1)
    versions = AssetFileVersionSerializer(many=True, read_only=True)

    class Meta:
        model = EditorialAsset
        fields = [
            'id', 'title', 'folder', 'asset_kind', 'external_url', 'url', 'sha256_hash',
            'current_version_id', 'current_version_number', 'versions',
            'alt_text', 'caption', 'attribution',
            'license_type', 'rights_expires_at', 'status', 'is_rights_valid',
            'width', 'height', 'file_size_bytes', 'mime_type', 'uploaded_by_username',
            'created_at', 'updated_at',
        ]
        read_only_fields = ['sha256_hash', 'width', 'height', 'file_size_bytes', 'mime_type', 'created_at', 'updated_at']

    def get_url(self, obj):
        return _asset_url(obj, request=self.context.get('request'))

    def get_is_rights_valid(self, obj):
        return obj.is_rights_valid()


class ClaimEvidenceSerializer(serializers.ModelSerializer):
    verified_by_username = serializers.CharField(source='verified_by.username', read_only=True, default=None)
    supporting_asset_detail = EditorialAssetSerializer(source='supporting_asset', read_only=True)

    class Meta:
        model = ClaimEvidence
        fields = [
            'id', 'revision', 'claim_key', 'claim_category', 'claim_statement',
            'source_url', 'source_type', 'source_publisher', 'accessed_at',
            'supporting_asset', 'supporting_asset_detail',
            'applicable_year', 'scope_note',
            'status', 'verified_by_username', 'verified_at', 'verification_note',
            'created_at', 'updated_at',
        ]
        read_only_fields = ['revision', 'status', 'verified_by_username', 'verified_at', 'verification_note']

    def validate_source_url(self, value):
        if not is_safe_url(value, allow_relative=False):
            raise serializers.ValidationError("Source URL must be a valid http:// or https:// URL.")
        return value


class PublicClaimEvidenceSerializer(serializers.ModelSerializer):
    supporting_asset_url = serializers.SerializerMethodField()

    class Meta:
        model = ClaimEvidence
        fields = [
            'id', 'claim_key', 'claim_category', 'claim_statement',
            'source_url', 'source_type', 'source_publisher', 'accessed_at',
            'supporting_asset_url', 'applicable_year', 'scope_note', 'verified_at',
        ]

    def get_supporting_asset_url(self, obj):
        if obj.supporting_asset and obj.supporting_asset.is_rights_valid():
            return _asset_url(obj.supporting_asset, request=self.context.get('request'))
        return ''


class ArticleCommentSerializer(serializers.ModelSerializer):
    author_username = serializers.CharField(source='author.username', read_only=True, default=None)
    resolved_by_username = serializers.CharField(source='resolved_by.username', read_only=True, default=None)

    class Meta:
        model = ArticleComment
        fields = [
            'id', 'article', 'revision', 'block_id', 'parent',
            'author', 'author_username', 'body',
            'is_resolved', 'resolved_by', 'resolved_by_username', 'resolved_at',
            'created_at', 'updated_at',
        ]
        read_only_fields = ['article', 'revision', 'author', 'is_resolved', 'resolved_by', 'resolved_at']


class EducationalDataSnapshotSerializer(serializers.ModelSerializer):
    captured_by_username = serializers.CharField(source='captured_by.username', read_only=True, default=None)

    class Meta:
        model = EducationalDataSnapshot
        fields = [
            'id', 'article', 'revision', 'block_id', 'entity_type', 'entity_id',
            'snapshot_payload', 'source_updated_at', 'captured_by_username',
            'captured_at', 'is_stale', 'stale_detected_at', 'stale_reason',
        ]


class PublicArticleSummarySerializer(serializers.ModelSerializer):
    title = serializers.SerializerMethodField()
    description = serializers.SerializerMethodField()
    reading_time = serializers.SerializerMethodField()
    category = serializers.SerializerMethodField()
    tags = serializers.SerializerMethodField()
    author = serializers.SerializerMethodField()
    featured_image = serializers.SerializerMethodField()
    featured_image_alt = serializers.SerializerMethodField()

    class Meta:
        model = EditorialArticle
        fields = [
            'public_id', 'slug', 'content_type', 'title', 'description',
            'reading_time', 'category', 'tags', 'author', 'featured_image',
            'featured_image_alt', 'is_featured', 'is_popular', 'noindex',
            'published_at', 'first_published_at',
        ]

    def _rev(self, obj):
        return obj.published_revision

    def get_title(self, obj):
        rev = self._rev(obj)
        return rev.title if rev else ''

    def get_description(self, obj):
        rev = self._rev(obj)
        return rev.description if rev else ''

    def get_reading_time(self, obj):
        rev = self._rev(obj)
        return rev.reading_time if rev else '5 min read'

    def get_category(self, obj):
        rev = self._rev(obj)
        cat = (rev.category if rev else None) or obj.category
        if not cat:
            return None
        return {'name': cat.name, 'slug': cat.slug}

    def get_tags(self, obj):
        rev = self._rev(obj)
        tags_qs = rev.tags.all() if rev else obj.tags.all()
        return [{'name': t.name, 'slug': t.slug} for t in tags_qs if not t.merged_into_id]

    def get_author(self, obj):
        rev = self._rev(obj)
        ap = rev.author_profile if rev else None
        if not ap:
            return {'name': 'PathUp Editorial Team', 'role_title': '', 'bio': '', 'avatar': ''}
        return {
            'name': ap.display_name,
            'role_title': ap.role_title,
            'bio': ap.bio,
            'avatar': _asset_url(ap.avatar_asset, request=self.context.get('request')) or ap.avatar_url or '',
        }

    def get_featured_image(self, obj):
        rev = self._rev(obj)
        if not rev:
            return ''
        if rev.featured_asset and rev.featured_asset.is_rights_valid():
            return _asset_url(rev.featured_asset, request=self.context.get('request'))
        return rev.featured_image_url or ''

    def get_featured_image_alt(self, obj):
        rev = self._rev(obj)
        if rev and rev.featured_asset and rev.featured_asset.alt_text:
            return rev.featured_asset.alt_text
        return rev.title if rev else ''


class PublicRevisionPresentationMixin:
    def _build_revision_payload(self, article, rev, *, is_preview=False, preview_grant=None):
        request = self.context.get('request')
        cat = rev.category or article.category
        ap = rev.author_profile
        featured_img = ''
        featured_alt = rev.title
        if rev.featured_asset and rev.featured_asset.is_rights_valid():
            featured_img = _asset_url(
                rev.featured_asset,
                request=request,
                version_obj=rev.featured_asset_version,
            )
            featured_alt = rev.featured_asset.alt_text or rev.title
        elif rev.featured_image_url and not rev.featured_asset_id:
            featured_img = rev.featured_image_url

        college_ids = list(rev.related_colleges.values_list('id', flat=True))
        course_ids = list(rev.related_courses.values_list('id', flat=True))

        claims_qs = rev.claims.all() if is_preview else rev.claims.filter(status='verified')
        related_guides = []
        if rev.related_guide_slugs:
            guides_map = {
                g.slug: g
                for g in EditorialArticle.objects.filter(
                    slug__in=rev.related_guide_slugs, status='PUBLISHED'
                ).select_related('published_revision')
            }
            for g_slug in rev.related_guide_slugs:
                g = guides_map.get(g_slug)
                if g and g.published_revision:
                    related_guides.append({
                        'slug': g.slug,
                        'title': g.published_revision.title,
                    })

        data = {
            'public_id': str(article.public_id),
            'slug': rev.proposed_slug if is_preview else article.slug,
            'live_slug': article.slug,
            'content_type': article.content_type,
            'revision_number': rev.revision_number,
            'workflow_status': rev.workflow_status,
            'title': rev.title,
            'description': rev.description,
            'reading_time': rev.reading_time,
            'category': {'name': cat.name, 'slug': cat.slug} if cat else None,
            'tags': [{'name': t.name, 'slug': t.slug} for t in rev.tags.all() if not t.merged_into_id],
            'author': {
                'name': ap.display_name if ap else 'PathUp Editorial Team',
                'role_title': ap.role_title if ap else '',
                'bio': ap.bio if ap else '',
                'avatar': (
                    _asset_url(ap.avatar_asset, request=request) or ap.avatar_url
                    if ap else ''
                ),
            },
            'featured_image': featured_img,
            'featured_image_alt': featured_alt,
            'block_schema_version': rev.block_schema_version,
            'language': rev.language,
            'schema_types': rev.schema_types or [],
            'body_blocks': _enrich_blocks_for_output(rev.body_blocks, request=request),
            'faqs': rev.faqs or [],
            'related_colleges': resolve_college_references(college_ids),
            'related_courses': resolve_course_references(course_ids),
            'related_guides': related_guides,
            'verified_claims': PublicClaimEvidenceSerializer(claims_qs, many=True).data,
            'seo': {
                'title': rev.seo_title or rev.title,
                'description': rev.seo_description or rev.description,
                'canonical_path': rev.canonical_path or f"/guides/{article.slug}",
                'noindex': True if is_preview else bool(rev.noindex or article.noindex),
                'og_title': rev.og_title or rev.seo_title or rev.title,
                'og_description': rev.og_description or rev.seo_description or rev.description,
                'og_image': (
                    _asset_url(rev.og_image_asset, request=request)
                    if (rev.og_image_asset and rev.og_image_asset.is_rights_valid())
                    else featured_img
                ),
            },
            'is_featured': article.is_featured,
            'is_popular': article.is_popular,
            'published_at': article.published_at.isoformat() if article.published_at else None,
            'first_published_at': article.first_published_at.isoformat() if article.first_published_at else None,
            'updated_at': rev.updated_at.isoformat() if rev.updated_at else None,
            'is_preview': is_preview,
        }
        if is_preview and preview_grant:
            data['preview'] = {
                'expires_at': preview_grant.expires_at.isoformat(),
                'created_by': preview_grant.created_by.username,
            }
        return data


class StudioRevisionSerializer(serializers.ModelSerializer):
    claims = ClaimEvidenceSerializer(many=True, read_only=True)
    tag_ids = serializers.PrimaryKeyRelatedField(source='tags', many=True, read_only=True)
    related_college_ids = serializers.PrimaryKeyRelatedField(source='related_colleges', many=True, read_only=True)
    related_course_ids = serializers.PrimaryKeyRelatedField(source='related_courses', many=True, read_only=True)
    resolved_colleges = serializers.SerializerMethodField()
    resolved_courses = serializers.SerializerMethodField()
    featured_asset_detail = EditorialAssetSerializer(source='featured_asset', read_only=True)
    og_image_asset_detail = EditorialAssetSerializer(source='og_image_asset', read_only=True)
    educational_snapshots = EducationalDataSnapshotSerializer(many=True, read_only=True)
    stale_snapshot_count = serializers.SerializerMethodField()
    open_comments_count = serializers.SerializerMethodField()
    word_count = serializers.SerializerMethodField()
    checklist = serializers.SerializerMethodField()
    schema_capabilities = serializers.SerializerMethodField()
    created_by_username = serializers.CharField(source='created_by.username', read_only=True, default=None)
    submitted_by_username = serializers.CharField(source='submitted_by.username', read_only=True, default=None)
    reviewed_by_username = serializers.CharField(source='reviewed_by.username', read_only=True, default=None)

    class Meta:
        model = ArticleRevision
        fields = [
            'id', 'article', 'revision_number', 'base_revision', 'draft_version',
            'is_frozen', 'workflow_status', 'proposed_slug', 'title', 'description',
            'reading_time', 'word_count', 'category', 'tag_ids', 'author_profile',
            'featured_asset', 'featured_asset_version', 'featured_asset_detail', 'featured_image_url',
            'block_schema_version', 'schema_capabilities', 'body_blocks', 'faqs',
            'related_college_ids', 'related_course_ids',
            'resolved_colleges', 'resolved_courses', 'related_guide_slugs',
            'language', 'target_states', 'target_cities', 'focus_keyword',
            'related_keywords', 'schema_types', 'link_scan_results',
            'seo_title', 'seo_description', 'canonical_path', 'noindex',
            'og_title', 'og_description', 'og_image_asset', 'og_image_asset_detail',
            'educational_snapshots', 'stale_snapshot_count', 'open_comments_count',
            'ai_provenance', 'claims', 'checklist',
            'created_by', 'created_by_username',
            'submitted_by', 'submitted_by_username', 'submitted_at',
            'reviewed_by', 'reviewed_by_username', 'reviewed_at', 'review_decision_note',
            'created_at', 'updated_at',
        ]

    def get_stale_snapshot_count(self, obj):
        return obj.educational_snapshots.filter(is_stale=True).count()

    def get_open_comments_count(self, obj):
        return obj.comments.filter(is_resolved=False, parent__isnull=True).count()

    def get_resolved_colleges(self, obj):
        return resolve_college_references(list(obj.related_colleges.values_list('id', flat=True)))

    def get_resolved_courses(self, obj):
        return resolve_course_references(list(obj.related_courses.values_list('id', flat=True)))

    def get_word_count(self, obj):
        return compute_body_word_count(obj.body_blocks, obj.faqs)

    def get_checklist(self, obj):
        return evaluate_revision_checklist(obj)

    def get_schema_capabilities(self, obj):
        has_v3 = has_schema_v3_features(obj.body_blocks)
        has_v4 = has_schema_v4_features(obj.body_blocks)
        requires_v2 = bool(obj.block_schema_version >= 3 or has_v3 or has_v4)
        return {
            'block_schema_version': obj.block_schema_version,
            'has_v3_features': has_v3,
            'has_v4_features': has_v4,
            'requires_v2_editor': requires_v2,
            'legacy_editable': not requires_v2,
        }


class StudioRevisionSummarySerializer(serializers.ModelSerializer):
    created_by_username = serializers.CharField(source='created_by.username', read_only=True, default=None)
    reviewed_by_username = serializers.CharField(source='reviewed_by.username', read_only=True, default=None)
    claims_count = serializers.SerializerMethodField()
    verified_claims_count = serializers.SerializerMethodField()

    class Meta:
        model = ArticleRevision
        fields = [
            'id', 'revision_number', 'base_revision', 'draft_version',
            'is_frozen', 'workflow_status', 'proposed_slug', 'title',
            'created_by_username', 'reviewed_by_username', 'review_decision_note',
            'submitted_at', 'reviewed_at', 'created_at', 'updated_at',
            'claims_count', 'verified_claims_count',
        ]

    def get_claims_count(self, obj):
        return obj.claims.count()

    def get_verified_claims_count(self, obj):
        return obj.claims.filter(status='verified').count()


class EditorialAuditLogSerializer(serializers.ModelSerializer):
    class Meta:
        model = EditorialAuditLog
        fields = [
            'id', 'article', 'revision', 'actor_username', 'actor_role',
            'action', 'reason', 'metadata', 'created_at',
        ]


class StudioArticleListSerializer(serializers.ModelSerializer):
    title = serializers.SerializerMethodField()
    seo_score = serializers.SerializerMethodField()
    author_name = serializers.SerializerMethodField()
    category_name = serializers.CharField(source='category.name', read_only=True, default=None)
    owner_username = serializers.CharField(source='owner.username', read_only=True, default=None)
    working_revision_id = serializers.IntegerField(source='working_revision.id', read_only=True, default=None)
    working_revision_number = serializers.IntegerField(
        source='working_revision.revision_number', read_only=True, default=None
    )
    working_workflow_status = serializers.CharField(
        source='working_revision.workflow_status', read_only=True, default=None
    )
    published_revision_id = serializers.IntegerField(source='published_revision.id', read_only=True, default=None)
    published_revision_number = serializers.IntegerField(
        source='published_revision.revision_number', read_only=True, default=None
    )

    class Meta:
        model = EditorialArticle
        fields = [
            'id', 'public_id', 'slug', 'content_type', 'status', 'title',
            'category', 'category_name', 'owner_username', 'author_name',
            'seo_score', 'target_states', 'deleted_at',
            'working_revision_id', 'working_revision_number', 'working_workflow_status',
            'published_revision_id', 'published_revision_number',
            'is_featured', 'is_popular', 'noindex',
            'due_date', 'scheduled_publish_at', 'scheduled_timezone',
            'published_at', 'updated_at', 'created_at',
        ]

    def get_title(self, obj):
        rev = obj.working_revision or obj.published_revision
        return rev.title if rev else obj.slug

    def get_seo_score(self, obj):
        rev = obj.working_revision or obj.published_revision
        return compute_article_seo_score(rev)

    def get_author_name(self, obj):
        rev = obj.working_revision or obj.published_revision
        if rev and rev.author_profile:
            return rev.author_profile.display_name
        return obj.owner.username if obj.owner else 'Editorial'


class StudioArticleDetailSerializer(serializers.ModelSerializer):
    owner_username = serializers.CharField(source='owner.username', read_only=True, default=None)
    working_revision = StudioRevisionSerializer(read_only=True)
    published_revision = StudioRevisionSerializer(read_only=True)
    revisions = StudioRevisionSummarySerializer(many=True, read_only=True)
    slug_redirects = serializers.SerializerMethodField()
    audit_logs = serializers.SerializerMethodField()
    editor_v2 = serializers.SerializerMethodField()

    class Meta:
        model = EditorialArticle
        fields = [
            'id', 'public_id', 'slug', 'content_type', 'status',
            'owner', 'owner_username', 'category', 'is_featured', 'is_popular', 'noindex',
            'brief_notes', 'due_date', 'unpublish_reason',
            'first_published_at', 'published_at', 'scheduled_publish_at', 'scheduled_timezone',
            'working_revision', 'published_revision', 'revisions',
            'slug_redirects', 'audit_logs', 'editor_v2', 'created_at', 'updated_at',
        ]

    def get_slug_redirects(self, obj):
        return [{'id': r.id, 'old_slug': r.old_slug, 'created_at': r.created_at} for r in obj.slug_redirects.all()]

    def get_audit_logs(self, obj):
        logs = obj.audit_logs.all()[:50]
        return EditorialAuditLogSerializer(logs, many=True).data

    def get_editor_v2(self, obj):
        request = self.context.get('request')
        user = getattr(request, 'user', None) if request else None
        return get_editor_v2_policy_for_user(user)


def serialize_studio_user(user) -> dict:
    all_states, allowed_states = get_user_region_scope(user)
    sec = getattr(user, 'cms_security', None)
    if sec is None and getattr(user, 'pk', None):
        sec = UserSecurityProfile.objects.filter(user=user).first()

    return {
        'id': user.id,
        'username': user.username,
        'email': user.email,
        'first_name': user.first_name,
        'last_name': user.last_name,
        'full_name': user.get_full_name() or user.username,
        'is_active': user.is_active,
        'is_superuser': user.is_superuser,
        'is_staff': user.is_staff,
        'roles': sorted(get_user_cms_roles(user)),
        'scope': {
            'all_states': all_states,
            'allowed_states': allowed_states,
            'label': 'All Regions' if all_states else (', '.join(allowed_states) if allowed_states else 'Unassigned'),
        },
        'mfa_enabled': bool(sec and sec.mfa_enabled),
        'mfa_required': user_requires_mfa(user),
        'last_active_at': sec.last_active_at.isoformat() if (sec and sec.last_active_at) else (user.last_login.isoformat() if user.last_login else None),
        'theme_preference': sec.theme_preference if sec else 'light',
        'dashboard_layout': sec.dashboard_layout if sec else {},
        'editor_v2': get_editor_v2_policy_for_user(user),
    }


class EditorialTaskSerializer(serializers.ModelSerializer):
    assigned_to_username = serializers.CharField(source='assigned_to.username', read_only=True, default=None)
    assigned_to_name = serializers.SerializerMethodField()
    created_by_username = serializers.CharField(source='created_by.username', read_only=True, default=None)
    linked_article_slug = serializers.CharField(source='linked_article.slug', read_only=True, default=None)
    linked_college_name = serializers.CharField(source='linked_college.name', read_only=True, default=None)

    class Meta:
        model = EditorialTask
        fields = [
            'id', 'title', 'description', 'priority', 'status', 'due_date', 'target_state',
            'assigned_to', 'assigned_to_username', 'assigned_to_name',
            'created_by', 'created_by_username',
            'linked_article', 'linked_article_slug',
            'linked_college', 'linked_college_name',
            'completed_at', 'created_at', 'updated_at',
        ]
        read_only_fields = ['created_by', 'completed_at', 'created_at', 'updated_at']

    def get_assigned_to_name(self, obj):
        if not obj.assigned_to:
            return None
        return obj.assigned_to.get_full_name() or obj.assigned_to.username


class CMSNotificationSerializer(serializers.ModelSerializer):
    class Meta:
        model = CMSNotification
        fields = [
            'id', 'category', 'severity', 'title', 'body', 'link_path',
            'metadata', 'is_read', 'read_at', 'created_at',
        ]


class UserSessionRecordSerializer(serializers.ModelSerializer):
    is_active = serializers.SerializerMethodField()

    class Meta:
        model = UserSessionRecord
        fields = [
            'session_id', 'ip_address', 'user_agent', 'is_mfa_verified',
            'created_at', 'last_seen_at', 'expires_at', 'revoked_at', 'revoked_reason', 'is_active',
        ]

    def get_is_active(self, obj):
        return obj.is_active()


class LoginAuditEventSerializer(serializers.ModelSerializer):
    class Meta:
        model = LoginAuditEvent
        fields = ['id', 'username_attempted', 'event_type', 'ip_address', 'user_agent', 'details', 'created_at']


class UserInvitationSerializer(serializers.ModelSerializer):
    invited_by_username = serializers.CharField(source='invited_by.username', read_only=True, default=None)
    is_active = serializers.SerializerMethodField()

    class Meta:
        model = UserInvitation
        fields = [
            'id', 'email', 'username_suggestion', 'full_name', 'roles',
            'all_states', 'allowed_states', 'invited_by_username',
            'accepted_at', 'revoked_at', 'expires_at', 'created_at', 'is_active',
        ]

    def get_is_active(self, obj):
        return obj.is_active()
