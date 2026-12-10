import difflib
from functools import wraps
from django.contrib.auth import authenticate, get_user_model
from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db.models import Count, Q
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime
from django.utils.text import slugify
from rest_framework import status, views
from rest_framework.authentication import SessionAuthentication
from rest_framework.pagination import LimitOffsetPagination
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle, UserRateThrottle

from .auth import (
    CMSJWTAuthentication,
    CMSPreAuthJWTAuthentication,
    decode_cms_token,
    ensure_security_profile,
    issue_cms_tokens,
    record_login_event,
    resolve_cms_user_from_payload,
    revoke_cms_token,
    rotate_cms_session_tokens,
)
from .media_utils import validate_and_optimize_cms_image
from .mfa import decrypt_totp_secret, hash_backup_code, verify_totp_code
from .models import (
    ArticleComment,
    ArticleRevision,
    CMSNotification,
    ClaimEvidence,
    ContentCategory,
    ContentTag,
    EditorialArticle,
    EditorialAsset,
    EditorialAuthorProfile,
    PreviewGrant,
    SlugRedirect,
)
from .scoping import scope_college_queryset
from .permissions import (
    ALL_CMS_ROLES,
    ROLE_TO_GROUP,
    CanEditDraft,
    CanFactReview,
    CanManageCMSUsers,
    CanManageTaxonomy,
    CanPublishCMS,
    IsCMSStaff,
    clear_user_roles_cache,
    ensure_cms_groups,
    get_user_cms_roles,
)
from .serializers import (
    ArticleCommentSerializer,
    ClaimEvidenceSerializer,
    ContentCategorySerializer,
    ContentTagSerializer,
    EditorialAssetSerializer,
    EditorialAuthorProfileSerializer,
    EducationalDataSnapshotSerializer,
    PublicArticleSummarySerializer,
    PublicRevisionPresentationMixin,
    StudioArticleDetailSerializer,
    StudioArticleListSerializer,
    StudioRevisionSerializer,
    serialize_studio_user,
)
from .services import (
    CMSError,
    archive_article,
    approve_revision,
    bump_public_cms_cache_version,
    cancel_scheduled_publish,
    check_revision_snapshot_freshness,
    create_article,
    create_article_comment,
    create_asset_with_version,
    create_preview_grant,
    create_working_revision,
    get_public_cms_cache_version,
    hash_preview_token,
    merge_content_tags,
    publish_article_revision,
    record_audit_log,
    refresh_revision_snapshots,
    reopen_archived_article,
    request_revision_changes,
    resolve_article_comment,
    rollback_article_revision,
    save_draft_revision,
    schedule_article_publish,
    submit_revision_for_review,
    verify_claim_evidence,
)


class CMSLoginThrottle(AnonRateThrottle):
    scope = 'cms_login'


class CMSStudioThrottle(UserRateThrottle):
    scope = 'cms_studio'


class CMSPublicThrottle(AnonRateThrottle):
    scope = 'cms_public'


class CMSPublicPagination(LimitOffsetPagination):
    default_limit = 20
    max_limit = 50


def handle_cms_errors(fn):
    @wraps(fn)
    def wrapper(self, request, *args, **kwargs):
        try:
            return fn(self, request, *args, **kwargs)
        except CMSError as exc:
            return Response(
                {'code': exc.code, 'message': exc.message, 'details': exc.details},
                status=exc.status_code,
            )
    return wrapper


class StudioBaseAPIView(views.APIView):
    authentication_classes = [CMSJWTAuthentication, SessionAuthentication]
    permission_classes = [IsCMSStaff]
    throttle_classes = [CMSStudioThrottle]


# ─── Authentication Endpoints ────────────────────────────────────────────────

class CMSAuthLoginView(views.APIView):
    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [CMSLoginThrottle]

    def get_authenticate_header(self, request):
        return 'Bearer realm="PathUp CMS Studio"'

    def post(self, request):
        username = (request.data.get('username') or '').strip()
        password = request.data.get('password') or ''
        otp_code = str(request.data.get('totp_code') or request.data.get('code') or '').strip()
        if not username or not password:
            return Response(
                {'code': 'missing_credentials', 'message': 'Username and password are required.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        user = authenticate(request, username=username, password=password)
        if not user or not user.is_active:
            record_login_event(request, username_attempted=username, event_type='login_failed')
            return Response(
                {'code': 'invalid_credentials', 'message': 'Invalid username or password.'},
                status=status.HTTP_401_UNAUTHORIZED,
            )

        roles = get_user_cms_roles(user)
        if not (user.is_superuser or roles):
            record_login_event(
                request, user=user, username_attempted=username, event_type='login_denied_no_roles'
            )
            return Response(
                {'code': 'cms_access_denied', 'message': 'Account does not have CMS editorial permissions.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        profile = ensure_security_profile(user)
        mfa_verified = None
        if profile.mfa_enabled and otp_code:
            active_secret = decrypt_totp_secret(profile.totp_secret_encrypted)
            valid = verify_totp_code(active_secret, otp_code)
            if not valid:
                candidate_hash = hash_backup_code(otp_code)
                stored = list(profile.backup_codes_hashes or [])
                if candidate_hash in stored:
                    stored.remove(candidate_hash)
                    profile.backup_codes_hashes = stored
                    profile.save(update_fields=['backup_codes_hashes', 'updated_at'])
                    valid = True
            if not valid:
                record_login_event(request, user=user, event_type='mfa_failed', details={'stage': 'inline_login'})
                return Response(
                    {'code': 'invalid_mfa_code', 'message': 'Invalid authenticator or recovery code.'},
                    status=status.HTTP_401_UNAUTHORIZED,
                )
            mfa_verified = True

        tokens = issue_cms_tokens(user, request=request, mfa_verified=mfa_verified)
        record_login_event(
            request,
            user=user,
            event_type='mfa_challenge' if tokens.get('mfa_required') else 'login_success',
            details={'session_id': tokens.get('session_id')},
        )
        return Response({
            **tokens,
            'user': serialize_studio_user(user),
        })


class CMSAuthRefreshView(views.APIView):
    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [CMSLoginThrottle]

    def get_authenticate_header(self, request):
        return 'Bearer realm="PathUp CMS Studio"'

    def post(self, request):
        refresh_token = (request.data.get('refresh') or '').strip()
        if not refresh_token:
            return Response(
                {'code': 'missing_refresh', 'message': 'Refresh token is required.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        payload = decode_cms_token(refresh_token, expected_types=('refresh',))
        user = resolve_cms_user_from_payload(payload)
        tokens = rotate_cms_session_tokens(user, old_refresh_payload=payload, request=request)
        return Response({
            **tokens,
            'user': serialize_studio_user(user),
        })


class CMSAuthLogoutView(views.APIView):
    authentication_classes = [CMSPreAuthJWTAuthentication, SessionAuthentication]
    permission_classes = [AllowAny]

    def post(self, request):
        auth_header = request.META.get('HTTP_AUTHORIZATION', '')
        if auth_header.startswith('Bearer '):
            revoke_cms_token(auth_header.split(' ', 1)[1].strip(), actor=getattr(request, 'user', None), reason='logout')
        refresh_token = (request.data.get('refresh') or '').strip()
        if refresh_token:
            revoke_cms_token(refresh_token, actor=getattr(request, 'user', None), reason='logout')
        if getattr(request, 'user', None) and request.user.is_authenticated:
            record_login_event(request, user=request.user, event_type='logout')
        return Response({'message': 'Signed out from PathUp CMS Studio.'})


class CMSAuthMeView(views.APIView):
    authentication_classes = [CMSPreAuthJWTAuthentication, SessionAuthentication]
    permission_classes = [IsCMSStaff]

    def get(self, request):
        auth_payload = request.auth if isinstance(request.auth, dict) else {}
        unread = CMSNotification.objects.filter(recipient=request.user, is_read=False).count()
        return Response({
            'user': serialize_studio_user(request.user),
            'auth': {
                'token_type': auth_payload.get('typ', 'session'),
                'mfa_ok': bool(auth_payload.get('mfa_ok', True)),
                'session_id': auth_payload.get('sid'),
            },
            'unread_notifications_count': unread,
        })


# ─── Public Delivery & Preview Endpoints ─────────────────────────────────────

class PublicArticleListView(views.APIView):
    permission_classes = [AllowAny]
    throttle_classes = [CMSPublicThrottle]

    def get(self, request):
        ver = get_public_cms_cache_version()
        cache_key = f"cms:pub:v{ver}:list:{request.META.get('QUERY_STRING', '')}"
        cached = cache.get(cache_key)
        if cached is not None:
            return Response(cached)

        qs = (
            EditorialArticle.objects.filter(
                status='PUBLISHED',
                deleted_at__isnull=True,
                published_revision__isnull=False,
            )
            .select_related(
                'category',
                'published_revision',
                'published_revision__category',
                'published_revision__author_profile',
                'published_revision__author_profile__avatar_asset',
                'published_revision__featured_asset',
            )
            .prefetch_related('tags', 'published_revision__tags')
            .order_by('-published_at', '-id')
        )

        category_slug = (request.query_params.get('category') or '').strip()
        if category_slug and category_slug.lower() != 'all':
            qs = qs.filter(Q(category__slug=category_slug) | Q(published_revision__category__slug=category_slug))

        tag_slug = (request.query_params.get('tag') or '').strip()
        if tag_slug:
            tag_obj = ContentTag.objects.filter(slug=tag_slug).first()
            if tag_obj:
                canonical = tag_obj.resolve_canonical()
                qs = qs.filter(Q(tags=canonical) | Q(published_revision__tags=canonical)).distinct()
            else:
                qs = qs.none()

        content_type = (request.query_params.get('content_type') or '').strip()
        if content_type:
            qs = qs.filter(content_type=content_type)

        if request.query_params.get('featured') == 'true':
            qs = qs.filter(is_featured=True)
        if request.query_params.get('popular') == 'true':
            qs = qs.filter(is_popular=True)

        q = (request.query_params.get('q') or '').strip()
        if q:
            qs = qs.filter(
                Q(published_revision__title__icontains=q)
                | Q(published_revision__description__icontains=q)
                | Q(slug__icontains=q)
            )

        paginator = CMSPublicPagination()
        page = paginator.paginate_queryset(qs, request, view=self)
        serializer = PublicArticleSummarySerializer(page, many=True, context={'request': request})
        payload = paginator.get_paginated_response(serializer.data).data
        cache.set(cache_key, payload, timeout=getattr(settings, 'CACHE_TTL', 3600))
        return Response(payload)


class PublicArticleDetailView(PublicRevisionPresentationMixin, views.APIView):
    permission_classes = [AllowAny]
    throttle_classes = [CMSPublicThrottle]

    def get(self, request, slug):
        catalog_preview = getattr(settings, 'PATHUP_PHASE3A_COMPATIBILITY', False)
        cache_key = None
        if not catalog_preview:
            ver = get_public_cms_cache_version()
            cache_key = f"cms:pub:v{ver}:detail:{slug}"
            cached = cache.get(cache_key)
            if cached is not None:
                return Response(cached, status=cached.get('_http_status', 200))

        article = (
            EditorialArticle.objects.filter(slug=slug, deleted_at__isnull=True)
            .select_related(
                'category',
                'published_revision',
                'published_revision__category',
                'published_revision__author_profile',
                'published_revision__author_profile__avatar_asset',
                'published_revision__featured_asset',
                'published_revision__featured_asset_version',
            )
            .prefetch_related(
                'published_revision__tags',
                'published_revision__related_colleges',
                'published_revision__related_courses',
                'published_revision__claims',
            )
            .first()
        )

        if not article:
            redir = SlugRedirect.objects.select_related('article').filter(old_slug=slug).first()
            if redir:
                if redir.article.status == 'PUBLISHED' and redir.article.published_revision_id:
                    payload = {
                        'redirect': True,
                        'target_slug': redir.article.slug,
                        'status_code': 301,
                    }
                    if cache_key:
                        cache.set(cache_key, payload, timeout=getattr(settings, 'CACHE_TTL', 3600))
                    return Response(payload)
                if redir.article.status == 'ARCHIVED':
                    return Response(
                        {'code': 'archived', 'message': 'This guide has been archived or withdrawn.'},
                        status=status.HTTP_410_GONE,
                    )
            return Response(
                {'code': 'not_found', 'message': 'Guide not found.'},
                status=status.HTTP_404_NOT_FOUND,
            )

        if article.status == 'ARCHIVED':
            return Response(
                {
                    'code': 'archived',
                    'message': 'This guide has been archived or withdrawn by the editorial team.',
                    'reason': article.unpublish_reason,
                },
                status=status.HTTP_410_GONE,
            )

        if article.status != 'PUBLISHED' or not article.published_revision:
            return Response(
                {'code': 'not_found', 'message': 'Guide not found.'},
                status=status.HTTP_404_NOT_FOUND,
            )

        self.request = request
        self.context = {'request': request}
        payload = self._build_revision_payload(article, article.published_revision, is_preview=False)
        if cache_key:
            cache.set(cache_key, payload, timeout=getattr(settings, 'CACHE_TTL', 3600))
        return Response(payload, headers={'Cache-Control': 'no-store'} if catalog_preview else None)


class PublicCategoryListView(views.APIView):
    permission_classes = [AllowAny]
    throttle_classes = [CMSPublicThrottle]

    def get(self, request):
        ver = get_public_cms_cache_version()
        cache_key = f"cms:pub:v{ver}:categories"
        cached = cache.get(cache_key)
        if cached is not None:
            return Response(cached)
        cats = ContentCategory.objects.filter(is_active=True)
        payload = {'results': ContentCategorySerializer(cats, many=True).data}
        cache.set(cache_key, payload, timeout=getattr(settings, 'CACHE_TTL', 3600))
        return Response(payload)


class PublicTagListView(views.APIView):
    permission_classes = [AllowAny]
    throttle_classes = [CMSPublicThrottle]

    def get(self, request):
        tags = ContentTag.objects.filter(merged_into__isnull=True)
        return Response({'results': ContentTagSerializer(tags, many=True).data})


class PublicSitemapView(views.APIView):
    permission_classes = [AllowAny]
    throttle_classes = [CMSPublicThrottle]

    def get(self, request):
        ver = get_public_cms_cache_version()
        cache_key = f"cms:pub:v{ver}:sitemap"
        cached = cache.get(cache_key)
        if cached is not None:
            return Response(cached)

        articles = (
            EditorialArticle.objects.filter(
                status='PUBLISHED',
                deleted_at__isnull=True,
                published_revision__isnull=False,
                noindex=False,
                published_revision__noindex=False,
            )
            .select_related('published_revision')
            .order_by('-published_at', '-id')
        )
        results = [
            {
                'slug': a.slug,
                'title': a.published_revision.title,
                'published_at': a.published_at.isoformat() if a.published_at else None,
                'updated_at': a.updated_at.isoformat() if a.updated_at else None,
            }
            for a in articles
        ]
        payload = {'results': results, 'count': len(results)}
        cache.set(cache_key, payload, timeout=getattr(settings, 'CACHE_TTL', 3600))
        return Response(payload)


class PreviewArticleDetailView(PublicRevisionPresentationMixin, views.APIView):
    permission_classes = [AllowAny]
    throttle_classes = [CMSPublicThrottle]

    def get(self, request, token):
        token_hash = hash_preview_token((token or '').strip())
        grant = (
            PreviewGrant.objects.select_related(
                'article',
                'created_by',
                'revision',
                'revision__category',
                'revision__author_profile',
                'revision__author_profile__avatar_asset',
                'revision__featured_asset',
            )
            .prefetch_related(
                'revision__tags',
                'revision__related_colleges',
                'revision__related_courses',
                'revision__claims',
            )
            .filter(token_hash=token_hash)
            .first()
        )
        if not grant or not grant.is_active():
            return Response(
                {'code': 'preview_invalid', 'message': 'Preview link is invalid, expired, or revoked.'},
                status=status.HTTP_404_NOT_FOUND,
            )

        if not grant.created_by.is_active or not get_user_cms_roles(grant.created_by):
            return Response(
                {'code': 'preview_unauthorized', 'message': 'Preview grant issuer is no longer authorized.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        self.context = {'request': request}
        payload = self._build_revision_payload(
            grant.article, grant.revision, is_preview=True, preview_grant=grant
        )
        resp = Response(payload)
        resp['Cache-Control'] = 'private, no-store, max-age=0'
        resp['X-Robots-Tag'] = 'noindex, nofollow'
        return resp


# ─── Editorial Studio Workspace Endpoints ────────────────────────────────────

class StudioDashboardView(StudioBaseAPIView):
    def get(self, request):
        counts_raw = EditorialArticle.objects.values('status').annotate(total=Count('id'))
        counts = {row['status']: row['total'] for row in counts_raw}

        all_articles = (
            EditorialArticle.objects.select_related(
                'category', 'owner', 'working_revision', 'published_revision'
            )
            .order_by('-updated_at', '-id')
        )

        queues = {
            'my_drafts': StudioArticleListSerializer(
                all_articles.filter(owner=request.user, status__in=['DRAFT', 'CHANGES_REQUESTED'])[:12],
                many=True,
            ).data,
            'pending_review': StudioArticleListSerializer(
                all_articles.filter(
                    Q(status='IN_REVIEW') | Q(working_revision__workflow_status='IN_REVIEW')
                ).distinct()[:12],
                many=True,
            ).data,
            'ready_to_publish': StudioArticleListSerializer(
                all_articles.filter(
                    Q(status='APPROVED') | Q(working_revision__workflow_status='APPROVED')
                ).exclude(status='PUBLISHED').distinct()[:12],
                many=True,
            ).data,
            'scheduled': StudioArticleListSerializer(
                all_articles.filter(status='SCHEDULED')[:12],
                many=True,
            ).data,
            'recently_published': StudioArticleListSerializer(
                all_articles.filter(status='PUBLISHED').order_by('-published_at')[:12],
                many=True,
            ).data,
        }

        return Response({
            'counts': {
                'DRAFT': counts.get('DRAFT', 0),
                'IN_REVIEW': counts.get('IN_REVIEW', 0),
                'CHANGES_REQUESTED': counts.get('CHANGES_REQUESTED', 0),
                'APPROVED': counts.get('APPROVED', 0),
                'SCHEDULED': counts.get('SCHEDULED', 0),
                'PUBLISHED': counts.get('PUBLISHED', 0),
                'ARCHIVED': counts.get('ARCHIVED', 0),
                'total': sum(counts.values()),
            },
            'queues': queues,
            'user': serialize_studio_user(request.user),
        })


class StudioArticleListCreateView(StudioBaseAPIView):
    def get_permissions(self):
        if self.request.method == 'POST':
            return [IsCMSStaff(), CanEditDraft()]
        return [IsCMSStaff()]

    def get(self, request):
        qs = EditorialArticle.objects.select_related(
            'category', 'owner', 'working_revision', 'working_revision__author_profile',
            'published_revision', 'published_revision__author_profile',
        ).order_by('-updated_at', '-id')

        if request.query_params.get('trashed') == 'true':
            qs = qs.filter(deleted_at__isnull=False)
        else:
            qs = qs.filter(deleted_at__isnull=True)

        status_filter = (request.query_params.get('status') or '').strip().upper()
        if status_filter and status_filter != 'ALL':
            if status_filter == 'IN_REVIEW':
                qs = qs.filter(Q(status='IN_REVIEW') | Q(working_revision__workflow_status='IN_REVIEW')).distinct()
            else:
                qs = qs.filter(status=status_filter)

        category_id = (request.query_params.get('category_id') or '').strip()
        if category_id and category_id.isdigit():
            qs = qs.filter(category_id=int(category_id))

        author_id = (request.query_params.get('author_id') or '').strip()
        if author_id and author_id.isdigit():
            qs = qs.filter(Q(owner_id=int(author_id)) | Q(working_revision__author_profile_id=int(author_id))).distinct()

        state_q = (request.query_params.get('state') or '').strip()
        if state_q:
            qs = qs.filter(target_states__icontains=state_q)

        content_type = (request.query_params.get('content_type') or '').strip()
        if content_type:
            qs = qs.filter(content_type=content_type)

        q = (request.query_params.get('q') or '').strip()
        if q:
            qs = qs.filter(
                Q(slug__icontains=q)
                | Q(working_revision__title__icontains=q)
                | Q(published_revision__title__icontains=q)
            )

        if request.query_params.get('mine') == 'true':
            qs = qs.filter(owner=request.user)

        paginator = CMSPublicPagination()
        page = paginator.paginate_queryset(qs, request, view=self)
        serializer = StudioArticleListSerializer(page, many=True)
        return paginator.get_paginated_response(serializer.data)

    @handle_cms_errors
    def post(self, request):
        article = create_article(actor=request.user, data=request.data or {})
        detail = StudioArticleDetailSerializer(article, context={'request': request}).data
        return Response(detail, status=status.HTTP_201_CREATED)


class StudioArticleDetailView(StudioBaseAPIView):
    def get_permissions(self):
        if self.request.method == 'PATCH':
            return [IsCMSStaff(), CanEditDraft()]
        return [IsCMSStaff()]

    def get(self, request, article_id):
        article = (
            EditorialArticle.objects.select_related(
                'category', 'owner', 'working_revision', 'published_revision'
            )
            .prefetch_related('revisions', 'slug_redirects', 'audit_logs')
            .filter(pk=article_id)
            .first()
        )
        if not article:
            return Response({'code': 'not_found', 'message': 'Article not found.'}, status=status.HTTP_404_NOT_FOUND)
        return Response(StudioArticleDetailSerializer(article, context={'request': request}).data)

    def patch(self, request, article_id):
        article = EditorialArticle.objects.filter(pk=article_id).first()
        if not article:
            return Response({'code': 'not_found', 'message': 'Article not found.'}, status=status.HTTP_404_NOT_FOUND)

        data = request.data or {}
        update_fields = []
        for bool_field in ('is_featured', 'is_popular', 'noindex'):
            if bool_field in data:
                setattr(article, bool_field, bool(data[bool_field]))
                update_fields.append(bool_field)
        if 'brief_notes' in data:
            article.brief_notes = str(data['brief_notes'] or '').strip()
            update_fields.append('brief_notes')
        if 'due_date' in data:
            raw_due = data['due_date']
            if raw_due in (None, ''):
                article.due_date = None
            else:
                parsed_due = parse_date(str(raw_due).strip())
                if parsed_due is None:
                    return Response({'code': 'validation_error', 'message': 'Invalid due_date; expected YYYY-MM-DD.'}, status=400)
                article.due_date = parsed_due
            update_fields.append('due_date')
        if 'content_type' in data:
            valid = {c[0] for c in EditorialArticle.CONTENT_TYPE_CHOICES}
            if data['content_type'] not in valid:
                return Response({'code': 'validation_error', 'message': 'Invalid content_type.'}, status=400)
            article.content_type = data['content_type']
            update_fields.append('content_type')

        if update_fields:
            article.save(update_fields=update_fields + ['updated_at'])
            record_audit_log(
                action='update_article_meta',
                actor=request.user,
                article=article,
                metadata={'fields': update_fields},
            )
        return Response(StudioArticleDetailSerializer(article, context={'request': request}).data)


class StudioArticleRevisionCreateView(StudioBaseAPIView):
    permission_classes = [IsCMSStaff, CanEditDraft]

    @handle_cms_errors
    def post(self, request, article_id):
        base_rev_id = (request.data or {}).get('base_revision_id')
        revision = create_working_revision(article_id, request.user, base_revision_id=base_rev_id)
        return Response(StudioRevisionSerializer(revision, context={'request': request}).data, status=201)


class StudioRevisionDetailView(StudioBaseAPIView):
    def get_permissions(self):
        if self.request.method == 'PATCH':
            return [IsCMSStaff(), CanEditDraft()]
        return [IsCMSStaff()]

    def get(self, request, article_id, rev_id):
        revision = ArticleRevision.objects.filter(pk=rev_id, article_id=article_id).first()
        if not revision:
            return Response({'code': 'not_found', 'message': 'Revision not found.'}, status=404)
        return Response(StudioRevisionSerializer(revision, context={'request': request}).data)

    @handle_cms_errors
    def patch(self, request, article_id, rev_id):
        data = request.data or {}
        expected_version = data.get('expected_draft_version')
        revision = save_draft_revision(
            article_id=article_id,
            revision_id=rev_id,
            actor=request.user,
            data=data,
            expected_draft_version=expected_version,
        )
        return Response(StudioRevisionSerializer(revision, context={'request': request}).data)


class StudioRevisionDiffView(StudioBaseAPIView):
    def get(self, request, article_id, rev_id):
        target = ArticleRevision.objects.filter(pk=rev_id, article_id=article_id).first()
        if not target:
            return Response({'code': 'not_found', 'message': 'Revision not found.'}, status=404)

        compare_to_id = request.query_params.get('compare_to')
        base = None
        if compare_to_id and str(compare_to_id).isdigit():
            base = ArticleRevision.objects.filter(pk=int(compare_to_id), article_id=article_id).first()
        elif target.base_revision:
            base = target.base_revision
        elif target.article.published_revision_id and target.article.published_revision_id != target.id:
            base = target.article.published_revision

        def _render_lines(rev):
            if not rev:
                return []
            lines = [
                f"Title: {rev.title}",
                f"Slug: {rev.proposed_slug}",
                f"Summary: {rev.description}",
                f"SEO Title: {rev.seo_title}",
                f"SEO Description: {rev.seo_description}",
                f"Schema Version: v{rev.block_schema_version}",
                "",
            ]
            for idx, blk in enumerate(rev.body_blocks or [], start=1):
                if not isinstance(blk, dict):
                    continue
                b_type = blk.get('type')
                if b_type in ('section_heading', 'heading'):
                    lines.append(f"[{idx}] H{blk.get('level', 2)}: {blk.get('text', '')}")
                elif b_type == 'paragraph':
                    lead = f"**{blk['lead']}** " if blk.get('lead') else ''
                    lines.append(f"[{idx}] P: {lead}{blk.get('text', '')}")
                elif b_type in ('list', 'bullet_list', 'ordered_list'):
                    style = blk.get('style') or ('ordered' if b_type == 'ordered_list' else 'bullet')
                    lines.append(f"[{idx}] LIST ({style}): " + " | ".join(str(x) for x in blk.get('items', [])))
                elif b_type == 'divider':
                    lines.append(f"[{idx}] DIVIDER ({blk.get('style', 'solid')})")
                elif b_type == 'callout':
                    lines.append(f"[{idx}] CALLOUT ({blk.get('variant', 'info')}): {blk.get('title', '')} - {blk.get('text', '')}")
                elif b_type == 'quotation':
                    attr = f" — {blk.get('attribution')}" if blk.get('attribution') else ''
                    lines.append(f"[{idx}] QUOTE: {blk.get('text', '')}{attr}")
                elif b_type in ('table', 'comparison_table'):
                    lines.append(f"[{idx}] {b_type.upper()}: headers={blk.get('headers')} rows={len(blk.get('rows') or [])}")
                    for r_i, row in enumerate(blk.get('rows') or []):
                        lines.append(f"  row {r_i + 1}: " + " | ".join(str(c) for c in row))
                elif b_type == 'image':
                    lines.append(f"[{idx}] IMAGE: {blk.get('alt', '')} ({blk.get('url') or blk.get('asset_id') or ''})")
                elif b_type == 'image_gallery':
                    items = blk.get('items') or []
                    lines.append(f"[{idx}] IMAGE_GALLERY ({len(items)} items): {blk.get('caption', '')}")
                elif b_type == 'video_embed':
                    lines.append(f"[{idx}] VIDEO: {blk.get('title', '')} ({blk.get('url', '')})")
                elif b_type == 'faq':
                    lines.append(f"[{idx}] FAQ ({blk.get('title', '')}): {len(blk.get('items') or [])} items")
                    for q_it in blk.get('items') or []:
                        if isinstance(q_it, dict):
                            lines.append(f"  Q: {q_it.get('question', '')} -> A: {q_it.get('answer', '')}")
                elif b_type in ('college_embed', 'college_card'):
                    lines.append(f"[{idx}] {b_type.upper()}: #{blk.get('college_id')} {blk.get('note', '')}")
                elif b_type == 'course_card':
                    lines.append(f"[{idx}] COURSE_CARD: #{blk.get('course_id')} {blk.get('note', '')}")
                elif b_type == 'data_chart':
                    lines.append(
                        f"[{idx}] CHART ({blk.get('chart_type', 'bar')}): {blk.get('title', '')} labels={blk.get('labels')}"
                    )
                elif b_type == 'related_articles':
                    lines.append(f"[{idx}] RELATED_ARTICLES: {', '.join(blk.get('slugs') or [])}")
                elif b_type == 'cta':
                    lines.append(f"[{idx}] CTA ({blk.get('variant', 'primary')}): {blk.get('title', '')} -> {blk.get('button_url', '')}")
                elif b_type == 'table_of_contents':
                    lines.append(f"[{idx}] TOC (max H{blk.get('max_level', 3)}): {blk.get('title', 'In This Guide')}")
                elif b_type == 'college_comparison':
                    lines.append(f"[{idx}] COLLEGE_COMPARISON: {blk.get('title', '')} ids={blk.get('college_ids')}")
                elif b_type == 'fee_structure':
                    lines.append(f"[{idx}] FEE_STRUCTURE ({blk.get('academic_year', '')}): {blk.get('title', '')} ({len(blk.get('items') or [])} items)")
                elif b_type == 'placement_stats':
                    lines.append(f"[{idx}] PLACEMENT_STATS ({blk.get('year', '')}): {blk.get('title', '')} rate={blk.get('placement_rate', '')}")
                elif b_type == 'cutoff_table':
                    lines.append(f"[{idx}] CUTOFF_TABLE ({blk.get('exam_name', '')} {blk.get('year', '')}): {len(blk.get('rows') or [])} rows")
                elif b_type == 'admission_timeline':
                    lines.append(f"[{idx}] ADMISSION_TIMELINE ({blk.get('academic_year', '')}): {len(blk.get('events') or [])} events")
                elif b_type == 'eligibility_criteria':
                    lines.append(f"[{idx}] ELIGIBILITY_CRITERIA: {blk.get('title', '')} ({len(blk.get('rules') or [])} rules)")
                elif b_type == 'entrance_exam':
                    lines.append(f"[{idx}] ENTRANCE_EXAM: {blk.get('exam_name', '')} ({blk.get('conducting_body', '')})")
                elif b_type == 'scholarship_info':
                    lines.append(f"[{idx}] SCHOLARSHIP_INFO: {blk.get('title', '')} ({blk.get('amount_or_benefit', '')})")
                elif b_type == 'source_reference':
                    lines.append(f"[{idx}] SOURCE_REFERENCE: {blk.get('source_title', '')} ({blk.get('source_url', '')})")
                else:
                    lines.append(f"[{idx}] {str(b_type).upper()}: {blk.get('id', '')}")
            return lines

        diff_lines = list(
            difflib.unified_diff(
                _render_lines(base),
                _render_lines(target),
                fromfile=f"v{base.revision_number}" if base else "empty",
                tofile=f"v{target.revision_number}",
                lineterm='',
            )
        )
        return Response({
            'target_revision_number': target.revision_number,
            'base_revision_number': base.revision_number if base else None,
            'diff_lines': diff_lines,
        })


class StudioRevisionSubmitView(StudioBaseAPIView):
    permission_classes = [IsCMSStaff, CanEditDraft]

    @handle_cms_errors
    def post(self, request, article_id, rev_id):
        note = (request.data or {}).get('note', '')
        revision = submit_revision_for_review(
            article_id=article_id, revision_id=rev_id, actor=request.user, note=note
        )
        return Response(StudioRevisionSerializer(revision, context={'request': request}).data)


class StudioRevisionRequestChangesView(StudioBaseAPIView):
    permission_classes = [IsCMSStaff, CanFactReview]

    @handle_cms_errors
    def post(self, request, article_id, rev_id):
        data = request.data or {}
        rev, next_draft = request_revision_changes(
            article_id=article_id,
            revision_id=rev_id,
            reviewer=request.user,
            note=data.get('note', ''),
            override_reason=data.get('override_reason', ''),
        )
        return Response({
            'reviewed_revision': StudioRevisionSerializer(rev, context={'request': request}).data,
            'next_working_revision': StudioRevisionSerializer(next_draft, context={'request': request}).data,
        })


class StudioRevisionApproveView(StudioBaseAPIView):
    permission_classes = [IsCMSStaff, CanFactReview]

    @handle_cms_errors
    def post(self, request, article_id, rev_id):
        data = request.data or {}
        rev = approve_revision(
            article_id=article_id,
            revision_id=rev_id,
            reviewer=request.user,
            note=data.get('note', ''),
            override_reason=data.get('override_reason', ''),
        )
        return Response(StudioRevisionSerializer(rev, context={'request': request}).data)


class StudioArticlePublishView(StudioBaseAPIView):
    permission_classes = [IsCMSStaff, CanPublishCMS]

    @handle_cms_errors
    def post(self, request, article_id):
        data = request.data or {}
        rev_id = data.get('revision_id')
        if not rev_id:
            return Response({'code': 'validation_error', 'message': 'revision_id is required.'}, status=400)
        article = publish_article_revision(
            article_id=article_id,
            revision_id=int(rev_id),
            publisher=request.user,
            expected_published_revision_id=data.get('expected_published_revision_id'),
            action_id=data.get('action_id'),
            reason=data.get('reason', ''),
            override_reason=data.get('override_reason', ''),
        )
        return Response(StudioArticleDetailSerializer(article, context={'request': request}).data)


class StudioArticleScheduleView(StudioBaseAPIView):
    permission_classes = [IsCMSStaff, CanPublishCMS]

    @handle_cms_errors
    def post(self, request, article_id):
        data = request.data or {}
        rev_id = data.get('revision_id')
        raw_dt = data.get('publish_at')
        tz_name = data.get('timezone', 'Asia/Kolkata')
        if not rev_id or not raw_dt:
            return Response(
                {'code': 'validation_error', 'message': 'revision_id and publish_at are required.'},
                status=400,
            )
        parsed = parse_datetime(str(raw_dt))
        if not parsed:
            return Response({'code': 'validation_error', 'message': 'Invalid ISO publish_at timestamp.'}, status=400)
        article = schedule_article_publish(
            article_id=article_id,
            revision_id=int(rev_id),
            publisher=request.user,
            publish_at=parsed,
            timezone_name=tz_name,
        )
        return Response(StudioArticleDetailSerializer(article, context={'request': request}).data)


class StudioArticleCancelScheduleView(StudioBaseAPIView):
    permission_classes = [IsCMSStaff, CanPublishCMS]

    @handle_cms_errors
    def post(self, request, article_id):
        reason = (request.data or {}).get('reason', '')
        article = cancel_scheduled_publish(article_id=article_id, publisher=request.user, reason=reason)
        return Response(StudioArticleDetailSerializer(article, context={'request': request}).data)


class StudioArticleRollbackView(StudioBaseAPIView):
    permission_classes = [IsCMSStaff, CanPublishCMS]

    @handle_cms_errors
    def post(self, request, article_id):
        data = request.data or {}
        rev_id = data.get('revision_id')
        if not rev_id:
            return Response({'code': 'validation_error', 'message': 'revision_id is required.'}, status=400)
        article = rollback_article_revision(
            article_id=article_id,
            target_revision_id=int(rev_id),
            publisher=request.user,
            reason=data.get('reason', ''),
        )
        return Response(StudioArticleDetailSerializer(article, context={'request': request}).data)


class StudioArticleArchiveView(StudioBaseAPIView):
    permission_classes = [IsCMSStaff, CanPublishCMS]

    @handle_cms_errors
    def post(self, request, article_id):
        reason = (request.data or {}).get('reason', '')
        article = archive_article(article_id=article_id, publisher=request.user, reason=reason)
        return Response(StudioArticleDetailSerializer(article, context={'request': request}).data)


class StudioArticleReopenView(StudioBaseAPIView):
    permission_classes = [IsCMSStaff, CanEditDraft]

    @handle_cms_errors
    def post(self, request, article_id):
        reason = (request.data or {}).get('reason', '')
        article = reopen_archived_article(article_id=article_id, actor=request.user, reason=reason)
        return Response(StudioArticleDetailSerializer(article, context={'request': request}).data)


class StudioPreviewGrantCreateView(StudioBaseAPIView):
    @handle_cms_errors
    def post(self, request, article_id, rev_id):
        ttl = (request.data or {}).get('ttl_minutes', 120)
        grant, raw_token = create_preview_grant(
            article_id=article_id, revision_id=rev_id, actor=request.user, ttl_minutes=ttl
        )
        return Response({
            'grant_id': grant.id,
            'token': raw_token,
            'preview_path': f"/guides/preview/{raw_token}",
            'expires_at': grant.expires_at.isoformat(),
        }, status=status.HTTP_201_CREATED)


class StudioPreviewGrantRevokeView(StudioBaseAPIView):
    def post(self, request, grant_id):
        grant = PreviewGrant.objects.filter(pk=grant_id).first()
        if not grant:
            return Response({'code': 'not_found', 'message': 'Preview grant not found.'}, status=404)
        grant.revoked_at = timezone.now()
        grant.save(update_fields=['revoked_at'])
        record_audit_log(
            action='revoke_preview',
            actor=request.user,
            article=grant.article,
            revision=grant.revision,
            metadata={'grant_id': grant.id},
        )
        return Response({'message': 'Preview link revoked.'})


# ─── Claims / Fact Verification ──────────────────────────────────────────────

class StudioRevisionClaimListCreateView(StudioBaseAPIView):
    def get_permissions(self):
        if self.request.method == 'POST':
            return [IsCMSStaff(), CanEditDraft()]
        return [IsCMSStaff()]

    def get(self, request, rev_id):
        claims = ClaimEvidence.objects.filter(revision_id=rev_id)
        return Response({'results': ClaimEvidenceSerializer(claims, many=True).data})

    def post(self, request, rev_id):
        revision = ArticleRevision.objects.filter(pk=rev_id).first()
        if not revision:
            return Response({'code': 'not_found', 'message': 'Revision not found.'}, status=404)
        if revision.is_frozen:
            return Response({'code': 'invalid_state', 'message': 'Cannot add claims to a frozen revision.'}, status=422)

        serializer = ClaimEvidenceSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        claim = serializer.save(revision=revision, status='pending')
        return Response(ClaimEvidenceSerializer(claim).data, status=status.HTTP_201_CREATED)


class StudioClaimDetailView(StudioBaseAPIView):
    permission_classes = [IsCMSStaff, CanEditDraft]

    def patch(self, request, claim_id):
        claim = ClaimEvidence.objects.select_related('revision').filter(pk=claim_id).first()
        if not claim:
            return Response({'code': 'not_found', 'message': 'Claim not found.'}, status=404)
        if claim.revision.is_frozen:
            return Response({'code': 'invalid_state', 'message': 'Cannot modify claims on a frozen revision.'}, status=422)

        serializer = ClaimEvidenceSerializer(claim, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save(status='pending', verified_by=None, verified_at=None)
        return Response(serializer.data)

    def delete(self, request, claim_id):
        claim = ClaimEvidence.objects.select_related('revision').filter(pk=claim_id).first()
        if not claim:
            return Response({'code': 'not_found', 'message': 'Claim not found.'}, status=404)
        if claim.revision.is_frozen:
            return Response({'code': 'invalid_state', 'message': 'Cannot delete claims on a frozen revision.'}, status=422)
        claim.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class StudioClaimVerifyView(StudioBaseAPIView):
    permission_classes = [IsCMSStaff, CanFactReview]

    @handle_cms_errors
    def post(self, request, claim_id):
        data = request.data or {}
        claim = verify_claim_evidence(
            claim_id=claim_id,
            reviewer=request.user,
            decision=data.get('decision', ''),
            note=data.get('note', ''),
        )
        return Response(ClaimEvidenceSerializer(claim).data)


# ─── Assets / Media Library ──────────────────────────────────────────────────

class StudioAssetListCreateView(StudioBaseAPIView):
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    def get(self, request):
        qs = EditorialAsset.objects.select_related('uploaded_by', 'current_version').prefetch_related('versions').all()
        status_q = (request.query_params.get('status') or '').strip()
        if status_q:
            qs = qs.filter(status=status_q)
        folder_q = (request.query_params.get('folder') or '').strip()
        if folder_q and folder_q != 'ALL':
            qs = qs.filter(folder__iexact=folder_q)
        kind_q = (request.query_params.get('kind') or '').strip()
        if kind_q:
            qs = qs.filter(asset_kind=kind_q)
        q = (request.query_params.get('q') or '').strip()
        if q:
            qs = qs.filter(Q(title__icontains=q) | Q(alt_text__icontains=q) | Q(folder__icontains=q))
        folders = sorted({f for f in EditorialAsset.objects.values_list('folder', flat=True) if (f or '').strip()})
        return Response({
            'results': EditorialAssetSerializer(qs[:80], many=True, context={'request': request}).data,
            'folders': folders or ['General'],
        })

    @handle_cms_errors
    def post(self, request):
        import json as _json
        data = request.data
        title = (data.get('title') or '').strip()
        alt_text = (data.get('alt_text') or '').strip()
        if not title:
            return Response({'code': 'validation_error', 'message': 'Asset title is required.'}, status=400)

        uploaded_file = request.FILES.get('file')
        external_url = (data.get('external_url') or '').strip()
        if not uploaded_file and not external_url:
            return Response(
                {'code': 'validation_error', 'message': 'Upload an image/PDF file or provide an external_url.'},
                status=400,
            )
        if external_url and not is_safe_url(external_url, allow_relative=False):
            return Response(
                {'code': 'validation_error', 'message': 'external_url must be a valid http(s) URL.'},
                status=400,
            )

        requested_status = (data.get('status') or 'candidate').strip()
        roles = get_user_cms_roles(request.user)
        if requested_status == 'cleared' and not (
            roles & {'data_reviewer', 'content_manager', 'publisher', 'super_admin', 'fact_reviewer', 'cms_admin'}
        ):
            requested_status = 'candidate'

        parsed_exp = None
        if data.get('rights_expires_at'):
            parsed_exp = parse_datetime(str(data['rights_expires_at']))
            if not parsed_exp:
                return Response({'code': 'validation_error', 'message': 'Invalid rights_expires_at date.'}, status=400)

        crop_box = None
        if data.get('crop_box'):
            try:
                crop_box = _json.loads(data['crop_box']) if isinstance(data['crop_box'], str) else data['crop_box']
            except Exception:
                crop_box = None

        asset, dup_match = create_asset_with_version(
            actor=request.user,
            title=title,
            uploaded_file=uploaded_file,
            external_url=external_url,
            alt_text=alt_text,
            caption=(data.get('caption') or '').strip(),
            attribution=(data.get('attribution') or '').strip(),
            license_type=(data.get('license_type') or 'PathUp Original').strip(),
            folder=(data.get('folder') or 'General').strip(),
            status_value=requested_status if requested_status in dict(EditorialAsset.STATUS_CHOICES) else 'candidate',
            rights_expires_at=parsed_exp,
            crop_box=crop_box,
            aspect_preset=(data.get('aspect_preset') or '').strip(),
        )
        payload = EditorialAssetSerializer(asset, context={'request': request}).data
        if dup_match:
            payload['duplicate_warning'] = f"Matches identical file hash on existing asset #{dup_match.id} ('{dup_match.title}')."
        return Response(payload, status=201)


class StudioAssetDetailView(StudioBaseAPIView):
    def get(self, request, asset_id):
        asset = EditorialAsset.objects.select_related('uploaded_by', 'current_version').prefetch_related('versions').filter(pk=asset_id).first()
        if not asset:
            return Response({'code': 'not_found', 'message': 'Asset not found.'}, status=404)
        used_in = []
        seen_art = set()
        for rev in ArticleRevision.objects.select_related('article').filter(
            Q(featured_asset=asset) | Q(body_blocks__icontains=f'"asset_id": {asset.id}')
        )[:40]:
            if rev.article_id not in seen_art:
                seen_art.add(rev.article_id)
                used_in.append({
                    'article_id': rev.article_id,
                    'title': rev.title,
                    'slug': rev.article.slug,
                    'status': rev.article.status,
                })
        data = EditorialAssetSerializer(asset, context={'request': request}).data
        data['usage_count'] = len(used_in)
        data['used_in'] = used_in
        return Response(data)

    def patch(self, request, asset_id):
        asset = EditorialAsset.objects.filter(pk=asset_id).first()
        if not asset:
            return Response({'code': 'not_found', 'message': 'Asset not found.'}, status=404)
        data = request.data or {}
        for field in ('title', 'folder', 'alt_text', 'caption', 'attribution', 'license_type'):
            if field in data:
                setattr(asset, field, str(data[field] or '').strip())
        if 'status' in data and data['status'] in dict(EditorialAsset.STATUS_CHOICES):
            asset.status = data['status']
        if 'rights_expires_at' in data:
            asset.rights_expires_at = parse_datetime(str(data['rights_expires_at'])) if data['rights_expires_at'] else None
        asset.save()
        bump_public_cms_cache_version()
        return Response(EditorialAssetSerializer(asset, context={'request': request}).data)


# ─── Taxonomy, Authors, Core References & Team Roles ─────────────────────────

class StudioCategoryListCreateView(StudioBaseAPIView):
    def get_permissions(self):
        if self.request.method == 'POST':
            return [IsCMSStaff(), CanManageTaxonomy()]
        return [IsCMSStaff()]

    def get(self, request):
        return Response({'results': ContentCategorySerializer(ContentCategory.objects.all(), many=True).data})

    def post(self, request):
        serializer = ContentCategorySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        cat = serializer.save()
        return Response(ContentCategorySerializer(cat).data, status=201)


class StudioTagListCreateView(StudioBaseAPIView):
    def get_permissions(self):
        if self.request.method == 'POST':
            return [IsCMSStaff(), CanManageTaxonomy()]
        return [IsCMSStaff()]

    def get(self, request):
        return Response({'results': ContentTagSerializer(ContentTag.objects.all(), many=True).data})

    def post(self, request):
        name = (request.data.get('name') or '').strip()
        if not name:
            return Response({'code': 'validation_error', 'message': 'Tag name is required.'}, status=400)
        tag, created = ContentTag.objects.get_or_create(
            slug=slugify(name)[:100],
            defaults={'name': name[:80]},
        )
        return Response(ContentTagSerializer(tag).data, status=201 if created else 200)


class StudioTagMergeView(StudioBaseAPIView):
    permission_classes = [IsCMSStaff, CanManageTaxonomy]

    @handle_cms_errors
    def post(self, request, tag_id):
        target_id = (request.data or {}).get('target_tag_id')
        if not target_id:
            return Response({'code': 'validation_error', 'message': 'target_tag_id is required.'}, status=400)
        target = merge_content_tags(source_tag_id=tag_id, target_tag_id=int(target_id), actor=request.user)
        return Response(ContentTagSerializer(target).data)


class StudioAuthorProfileListCreateView(StudioBaseAPIView):
    def get(self, request):
        profiles = EditorialAuthorProfile.objects.select_related('user', 'avatar_asset').all()
        return Response({
            'results': EditorialAuthorProfileSerializer(profiles, many=True, context={'request': request}).data
        })

    def post(self, request):
        serializer = EditorialAuthorProfileSerializer(data=request.data, context={'request': request})
        serializer.is_valid(raise_exception=True)
        profile = serializer.save()
        return Response(
            EditorialAuthorProfileSerializer(profile, context={'request': request}).data,
            status=201,
        )


class StudioCoreCollegeSearchView(StudioBaseAPIView):
    def get(self, request):
        q = (request.query_params.get('q') or '').strip()
        include_drafts = request.query_params.get('include_drafts') == 'true'
        return Response({'results': search_core_colleges(q, include_drafts=include_drafts, user=request.user)})


class StudioCoreCourseSearchView(StudioBaseAPIView):
    def get(self, request):
        q = (request.query_params.get('q') or '').strip()
        return Response({'results': search_core_courses(q)})


class StudioUserRoleListUpdateView(StudioBaseAPIView):
    permission_classes = [IsCMSStaff, CanManageCMSUsers]

    def get(self, request):
        User = get_user_model()
        users = User.objects.filter(is_active=True).prefetch_related('groups').order_by('username')[:100]
        return Response({
            'results': [serialize_studio_user(u) for u in users],
            'available_roles': sorted(ALL_CMS_ROLES),
        })

    def post(self, request):
        User = get_user_model()
        data = request.data or {}
        user_id = data.get('user_id')
        roles = data.get('roles')
        reason = (data.get('reason') or '').strip()
        if not user_id or not isinstance(roles, list):
            return Response({'code': 'validation_error', 'message': 'user_id and roles list required.'}, status=400)

        invalid = set(roles) - ALL_CMS_ROLES
        if invalid:
            return Response({'code': 'validation_error', 'message': f'Invalid roles: {sorted(invalid)}'}, status=400)

        target_user = User.objects.filter(pk=user_id, is_active=True).first()
        if not target_user:
            return Response({'code': 'not_found', 'message': 'User not found.'}, status=404)

        groups_map = ensure_cms_groups()
        old_roles = sorted(get_user_cms_roles(target_user))

        for role_key, grp in groups_map.items():
            if role_key in roles:
                target_user.groups.add(grp)
            else:
                target_user.groups.remove(grp)

        if roles and not target_user.is_staff:
            target_user.is_staff = True
            target_user.save(update_fields=['is_staff'])

        clear_user_roles_cache(target_user)
        record_audit_log(
            action='role_change',
            actor=request.user,
            reason=reason or 'Updated CMS roles in Studio.',
            metadata={
                'target_user_id': target_user.id,
                'target_username': target_user.username,
                'old_roles': old_roles,
                'new_roles': sorted(roles),
            },
        )
        return Response({'user': serialize_studio_user(target_user)})


class StudioArticleCommentListCreateView(StudioBaseAPIView):
    def get(self, request, article_id, rev_id):
        qs = (
            ArticleComment.objects.filter(article_id=article_id, revision_id=rev_id)
            .select_related('author', 'resolved_by')
            .order_by('created_at', 'id')
        )
        block_id = (request.query_params.get('block_id') or '').strip()
        if block_id:
            qs = qs.filter(block_id=block_id)
        return Response({'results': ArticleCommentSerializer(qs, many=True).data})

    @handle_cms_errors
    def post(self, request, article_id, rev_id):
        data = request.data or {}
        comment = create_article_comment(
            article_id=article_id,
            revision_id=rev_id,
            actor=request.user,
            body=data.get('body', ''),
            block_id=data.get('block_id', ''),
            parent_id=data.get('parent_id'),
        )
        return Response(ArticleCommentSerializer(comment).data, status=status.HTTP_201_CREATED)


class StudioArticleCommentResolveView(StudioBaseAPIView):
    @handle_cms_errors
    def post(self, request, comment_id):
        resolved = (request.data or {}).get('resolved', True)
        comment = resolve_article_comment(comment_id=comment_id, actor=request.user, resolved=bool(resolved))
        return Response(ArticleCommentSerializer(comment).data)


class StudioArticleCommentDetailView(StudioBaseAPIView):
    def delete(self, request, comment_id):
        comment = ArticleComment.objects.filter(pk=comment_id).first()
        if not comment:
            return Response({'code': 'not_found', 'message': 'Comment not found.'}, status=status.HTTP_404_NOT_FOUND)
        roles = get_user_cms_roles(request.user)
        is_privileged = request.user.is_superuser or bool(roles & {'super_admin', 'content_manager'})
        if comment.author_id != request.user.id and not is_privileged:
            return Response(
                {'code': 'forbidden', 'message': 'Only the comment author or a manager can delete this comment.'},
                status=status.HTTP_403_FORBIDDEN,
            )
        comment.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class StudioRevisionSnapshotView(StudioBaseAPIView):
    def get(self, request, article_id, rev_id):
        rev = ArticleRevision.objects.select_related('article').filter(pk=rev_id, article_id=article_id).first()
        if not rev:
            return Response({'code': 'not_found', 'message': 'Revision not found.'}, status=status.HTTP_404_NOT_FOUND)
        notify = str(request.query_params.get('notify', '')).strip().lower() in ('1', 'true', 'yes')
        stale_items = check_revision_snapshot_freshness(rev, notify=notify)
        snaps = rev.educational_snapshots.select_related('captured_by').all()
        return Response({
            'results': EducationalDataSnapshotSerializer(snaps, many=True).data,
            'stale_count': len(stale_items),
        })


class StudioRevisionSnapshotRefreshView(StudioBaseAPIView):
    permission_classes = [IsCMSStaff, CanEditDraft]

    @handle_cms_errors
    def post(self, request, article_id, rev_id):
        snaps = refresh_revision_snapshots(article_id=article_id, revision_id=rev_id, actor=request.user)
        return Response({
            'results': EducationalDataSnapshotSerializer(snaps, many=True).data,
            'stale_count': 0,
        })
