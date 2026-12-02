from django.db import transaction
from django.utils import timezone
from django.utils.text import slugify
from rest_framework import serializers, status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from colleges.tasks import precompute_seo_aggregates
from .blocks import validate_and_normalize_blocks
from .models import DeliveryOutboxEvent, NotFoundEvent, RedirectRule, SEOLandingPage, StaticPage
from .outbox import schedule_outbox_delivery
from .webhooks import queue_webhooks_for_event
from .permissions import CanManageSEO, IsCMSStaff
from .seo_services import (
    invalidate_redirect_manifest,
    normalize_route_path,
    query_colleges_for_landing_page,
    resolve_public_route,
    upsert_redirect_rule,
    validate_landing_page_slug,
)
from .services import record_audit_log
from .views import CMSPublicThrottle, StudioBaseAPIView, handle_cms_errors


class RedirectRuleSerializer(serializers.ModelSerializer):
    created_by_username = serializers.CharField(source='created_by.username', read_only=True, default=None)

    class Meta:
        model = RedirectRule
        fields = [
            'id', 'source_path', 'target_path', 'status_code', 'is_active',
            'hit_count', 'note', 'created_by_username', 'created_at', 'updated_at',
        ]


class NotFoundEventSerializer(serializers.ModelSerializer):
    resolved_target = serializers.CharField(source='resolved_redirect.target_path', read_only=True, default=None)

    class Meta:
        model = NotFoundEvent
        fields = ['id', 'path', 'hit_count', 'last_referrer', 'last_seen_at', 'resolved_redirect', 'resolved_target', 'is_ignored']


class SEOLandingPageSerializer(serializers.ModelSerializer):
    created_by_username = serializers.CharField(source='created_by.username', read_only=True, default=None)

    class Meta:
        model = SEOLandingPage
        fields = [
            'id', 'slug', 'title', 'h1_title', 'intro_copy', 'filter_criteria',
            'seo_title', 'seo_description', 'canonical_path', 'noindex', 'schema_types',
            'status', 'published_at', 'created_by_username', 'created_at', 'updated_at',
        ]


class StaticPageSerializer(serializers.ModelSerializer):
    updated_by_username = serializers.CharField(source='updated_by.username', read_only=True, default=None)

    class Meta:
        model = StaticPage
        fields = [
            'id', 'slug', 'title', 'subtitle', 'body_blocks',
            'seo_title', 'seo_description', 'noindex', 'status',
            'published_at', 'updated_by_username', 'created_at', 'updated_at',
        ]


# ─── Public Phase 4 Endpoints ────────────────────────────────────────────────


class PublicRouteResolveView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [CMSPublicThrottle]

    def get(self, request):
        raw_path = request.query_params.get('path', '')
        return Response(resolve_public_route(raw_path))


class PublicNotFoundLogView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [CMSPublicThrottle]

    def post(self, request):
        norm = normalize_route_path((request.data or {}).get('path', ''))
        if not norm or norm.startswith('/api') or norm.startswith('/studio'):
            return Response({'recorded': False})
        ref = str((request.data or {}).get('referrer', '') or '')[:500]
        obj, created = NotFoundEvent.objects.get_or_create(
            path=norm,
            defaults={'hit_count': 1, 'last_referrer': ref},
        )
        if not created:
            obj.hit_count += 1
            if ref:
                obj.last_referrer = ref
            obj.save(update_fields=['hit_count', 'last_referrer', 'last_seen_at'])
        return Response({'recorded': True, 'hit_count': obj.hit_count})


class PublicSEOLandingPageListView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [CMSPublicThrottle]

    def get(self, request):
        pages = SEOLandingPage.objects.filter(status='PUBLISHED', noindex=False).order_by('-updated_at')
        results = []
        for p in pages:
            _, total = query_colleges_for_landing_page(p.filter_criteria, limit=1)
            if total > 0:
                results.append({
                    'slug': p.slug,
                    'title': p.title,
                    'updated_at': p.updated_at.isoformat() if p.updated_at else None,
                })
        return Response({'results': results})


class PublicSEOLandingPageDetailView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [CMSPublicThrottle]

    def get(self, request, slug):
        page = SEOLandingPage.objects.filter(slug=slug, status='PUBLISHED').first()
        if not page:
            return Response({'code': 'not_found', 'message': 'Landing page not found.'}, status=status.HTTP_404_NOT_FOUND)
        colleges, total_count = query_colleges_for_landing_page(page.filter_criteria, limit=30)
        effective_noindex = bool(page.noindex or total_count == 0)
        return Response({
            'slug': page.slug,
            'title': page.title,
            'h1_title': page.h1_title or page.title,
            'intro_copy': page.intro_copy,
            'filter_criteria': page.filter_criteria or {},
            'colleges': colleges,
            'total_count': total_count,
            'seo': {
                'title': page.seo_title or page.title,
                'description': page.seo_description or page.intro_copy[:160],
                'canonical_path': page.canonical_path or f"/explore/{page.slug}",
                'noindex': effective_noindex,
                'schema_types': page.schema_types or ['ItemList'],
            },
            'updated_at': page.updated_at.isoformat() if page.updated_at else None,
        })


class PublicStaticPageDetailView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [CMSPublicThrottle]

    def get(self, request, slug):
        page = StaticPage.objects.filter(slug=slug, status='PUBLISHED').first()
        if not page:
            return Response({'code': 'not_found', 'message': 'Static page not found.'}, status=status.HTTP_404_NOT_FOUND)
        return Response(StaticPageSerializer(page).data)


# ─── Studio Phase 4 Endpoints ────────────────────────────────────────────────


def _queue_seo_revalidation(paths: list[str], *, key_prefix: str) -> None:
    """Create a transactional NEXT_REVALIDATE outbox event and schedule post-commit delivery."""
    unique_paths = [p for p in dict.fromkeys(paths) if p]
    if not unique_paths:
        return
    now = timezone.now()
    ob = DeliveryOutboxEvent.objects.create(
        event_type=DeliveryOutboxEvent.EVENT_NEXT_REVALIDATE,
        dedupe_key=f"{key_prefix}:{now.timestamp()}"[:160],
        payload={'paths': unique_paths},
        status=DeliveryOutboxEvent.STATUS_PENDING,
        next_retry_at=now,
    )
    transaction.on_commit(lambda oid=ob.id: schedule_outbox_delivery([oid]))


class StudioSEOLandingPageListCreateView(StudioBaseAPIView):
    permission_classes = [IsCMSStaff, CanManageSEO]

    def get(self, request):
        pages = SEOLandingPage.objects.select_related('created_by').all()
        return Response({'results': SEOLandingPageSerializer(pages, many=True).data})

    @handle_cms_errors
    def post(self, request):
        data = request.data or {}
        slug = validate_landing_page_slug(data.get('slug') or data.get('title') or '')
        status_val = data.get('status', 'DRAFT')
        if status_val not in ('DRAFT', 'PUBLISHED', 'ARCHIVED'):
            status_val = 'DRAFT'
        with transaction.atomic():
            page = SEOLandingPage.objects.create(
                slug=slug,
                title=str(data.get('title') or slug)[:200],
                h1_title=str(data.get('h1_title') or '')[:220],
                intro_copy=str(data.get('intro_copy') or ''),
                filter_criteria=data.get('filter_criteria') if isinstance(data.get('filter_criteria'), dict) else {},
                seo_title=str(data.get('seo_title') or '')[:160],
                seo_description=str(data.get('seo_description') or '')[:320],
                canonical_path=str(data.get('canonical_path') or '')[:255],
                noindex=bool(data.get('noindex', False)),
                schema_types=data.get('schema_types') if isinstance(data.get('schema_types'), list) else ['ItemList'],
                status=status_val,
                published_at=timezone.now() if status_val == 'PUBLISHED' else None,
                created_by=request.user,
            )
            if status_val == 'PUBLISHED':
                _queue_seo_revalidation(
                    [f"/explore/{page.slug}", '/sitemap.xml'],
                    key_prefix=f"seo_page:create:{page.id}",
                )
                wh_ids = queue_webhooks_for_event(
                    'seo_page.published',
                    f"seo_page.published:seo:{page.id}:{page.updated_at.timestamp() if page.updated_at else timezone.now().timestamp()}",
                    {'page_id': page.id, 'slug': page.slug, 'noindex': page.noindex},
                )
                if wh_ids:
                    transaction.on_commit(lambda ids=list(wh_ids): schedule_outbox_delivery(ids))
        return Response(SEOLandingPageSerializer(page).data, status=status.HTTP_201_CREATED)


class StudioSEOLandingPageDetailView(StudioBaseAPIView):
    permission_classes = [IsCMSStaff, CanManageSEO]

    @handle_cms_errors
    def patch(self, request, page_id):
        with transaction.atomic():
            page = SEOLandingPage.objects.select_for_update().filter(pk=page_id).first()
            if not page:
                return Response({'code': 'not_found', 'message': 'Landing page not found.'}, status=404)
            old_slug = page.slug
            old_status = page.status
            data = request.data or {}
            if 'slug' in data and data['slug']:
                page.slug = validate_landing_page_slug(data['slug'], instance_id=page.id)
            for field, max_len in (('title', 200), ('h1_title', 220), ('seo_title', 160), ('seo_description', 320), ('canonical_path', 255)):
                if field in data and data[field] is not None:
                    setattr(page, field, str(data[field])[:max_len])
            if 'intro_copy' in data and data['intro_copy'] is not None:
                page.intro_copy = str(data['intro_copy'])
            if 'filter_criteria' in data and isinstance(data['filter_criteria'], dict):
                page.filter_criteria = data['filter_criteria']
            if 'noindex' in data:
                page.noindex = bool(data['noindex'])
            if 'status' in data and data['status'] in ('DRAFT', 'PUBLISHED', 'ARCHIVED'):
                page.status = data['status']
                if page.status == 'PUBLISHED' and not page.published_at:
                    page.published_at = timezone.now()
            page.save()

            slug_changed = page.slug != old_slug
            was_or_is_live = (old_status == 'PUBLISHED') or (page.status == 'PUBLISHED')
            if slug_changed and old_status == 'PUBLISHED':
                upsert_redirect_rule(
                    source_path=f"/explore/{old_slug}",
                    target_path=f"/explore/{page.slug}",
                    status_code=301,
                    is_active=True,
                    note=f"Auto-redirect from renamed SEO landing page #{page.id}",
                    actor=request.user,
                )
            elif old_status == 'PUBLISHED' and page.status != 'PUBLISHED':
                invalidate_redirect_manifest()

            if was_or_is_live:
                reval_paths = [f"/explore/{page.slug}", '/sitemap.xml']
                if slug_changed:
                    reval_paths.insert(0, f"/explore/{old_slug}")
                _queue_seo_revalidation(reval_paths, key_prefix=f"seo_page:patch:{page.id}")
            if page.status == 'PUBLISHED':
                wh_ids = queue_webhooks_for_event(
                    'seo_page.published',
                    f"seo_page.published:seo:{page.id}:{page.updated_at.timestamp() if page.updated_at else timezone.now().timestamp()}",
                    {'page_id': page.id, 'slug': page.slug, 'noindex': page.noindex},
                )
                if wh_ids:
                    transaction.on_commit(lambda ids=list(wh_ids): schedule_outbox_delivery(ids))

        return Response(SEOLandingPageSerializer(page).data)

    def delete(self, request, page_id):
        with transaction.atomic():
            page = SEOLandingPage.objects.select_for_update().filter(pk=page_id).first()
            if not page:
                return Response({'code': 'not_found', 'message': 'Landing page not found.'}, status=404)
            old_slug = page.slug
            was_published = (page.status == 'PUBLISHED')
            page.delete()
            if was_published:
                invalidate_redirect_manifest()
                _queue_seo_revalidation(
                    [f"/explore/{old_slug}", '/sitemap.xml'],
                    key_prefix=f"seo_page:del:{page_id}",
                )
        return Response(status=status.HTTP_204_NO_CONTENT)


class StudioRedirectListCreateView(StudioBaseAPIView):
    permission_classes = [IsCMSStaff, CanManageSEO]

    def get(self, request):
        rules = RedirectRule.objects.select_related('created_by').all()
        return Response({'results': RedirectRuleSerializer(rules, many=True).data})

    @handle_cms_errors
    def post(self, request):
        data = request.data or {}
        rule = upsert_redirect_rule(
            actor=request.user,
            source_path=data.get('source_path', ''),
            target_path=data.get('target_path', ''),
            status_code=int(data.get('status_code', 301)),
            note=data.get('note', ''),
            is_active=data.get('is_active', True),
        )
        return Response(RedirectRuleSerializer(rule).data, status=status.HTTP_201_CREATED)


class StudioRedirectDetailView(StudioBaseAPIView):
    permission_classes = [IsCMSStaff, CanManageSEO]

    @handle_cms_errors
    def patch(self, request, rule_id):
        rule = RedirectRule.objects.filter(pk=rule_id).first()
        if not rule:
            return Response({'code': 'not_found', 'message': 'Redirect rule not found.'}, status=404)
        data = request.data or {}
        updated = upsert_redirect_rule(
            actor=request.user,
            source_path=data.get('source_path', rule.source_path),
            target_path=data.get('target_path', rule.target_path),
            status_code=int(data.get('status_code', rule.status_code)),
            note=data.get('note', rule.note),
            is_active=data.get('is_active', rule.is_active),
        )
        return Response(RedirectRuleSerializer(updated).data)

    def delete(self, request, rule_id):
        rule = RedirectRule.objects.filter(pk=rule_id).first()
        if not rule:
            return Response({'code': 'not_found', 'message': 'Redirect rule not found.'}, status=404)
        rule.delete()
        invalidate_redirect_manifest()
        return Response(status=status.HTTP_204_NO_CONTENT)


class StudioNotFoundListUpdateView(StudioBaseAPIView):
    permission_classes = [IsCMSStaff, CanManageSEO]

    def get(self, request):
        events = NotFoundEvent.objects.select_related('resolved_redirect').all()[:100]
        return Response({'results': NotFoundEventSerializer(events, many=True).data})

    def patch(self, request):
        data = request.data or {}
        ev = NotFoundEvent.objects.filter(pk=data.get('id')).first()
        if not ev:
            return Response({'code': 'not_found', 'message': '404 event not found.'}, status=404)
        if 'is_ignored' in data:
            ev.is_ignored = bool(data['is_ignored'])
            ev.save(update_fields=['is_ignored'])
        return Response(NotFoundEventSerializer(ev).data)


class StudioStaticPageListCreateView(StudioBaseAPIView):
    permission_classes = [IsCMSStaff, CanManageSEO]

    def get(self, request):
        pages = StaticPage.objects.select_related('updated_by').all()
        return Response({'results': StaticPageSerializer(pages, many=True).data})

    @handle_cms_errors
    def post(self, request):
        data = request.data or {}
        slug = slugify(data.get('slug') or data.get('title') or '')[:120]
        if not slug:
            return Response({'code': 'validation_error', 'message': 'Static page slug is required.'}, status=400)
        blocks = validate_and_normalize_blocks(data.get('body_blocks') or [], strict=False)
        status_val = 'PUBLISHED' if data.get('status') == 'PUBLISHED' else 'DRAFT'
        page, _ = StaticPage.objects.update_or_create(
            slug=slug,
            defaults={
                'title': str(data.get('title') or slug)[:200],
                'subtitle': str(data.get('subtitle') or '')[:320],
                'body_blocks': blocks,
                'seo_title': str(data.get('seo_title') or '')[:160],
                'seo_description': str(data.get('seo_description') or '')[:320],
                'noindex': bool(data.get('noindex', False)),
                'status': status_val,
                'published_at': timezone.now() if status_val == 'PUBLISHED' else None,
                'updated_by': request.user,
            },
        )
        return Response(StaticPageSerializer(page).data, status=status.HTTP_201_CREATED)


class StudioStaticPageDetailView(StudioBaseAPIView):
    permission_classes = [IsCMSStaff, CanManageSEO]

    @handle_cms_errors
    def patch(self, request, page_id):
        page = StaticPage.objects.filter(pk=page_id).first()
        if not page:
            return Response({'code': 'not_found', 'message': 'Static page not found.'}, status=404)
        data = request.data or {}
        for field, max_len in (('title', 200), ('subtitle', 320), ('seo_title', 160), ('seo_description', 320)):
            if field in data and data[field] is not None:
                setattr(page, field, str(data[field])[:max_len])
        if 'body_blocks' in data:
            page.body_blocks = validate_and_normalize_blocks(data['body_blocks'] or [], strict=False)
        if 'noindex' in data:
            page.noindex = bool(data['noindex'])
        if 'status' in data and data['status'] in ('DRAFT', 'PUBLISHED'):
            page.status = data['status']
            if page.status == 'PUBLISHED' and not page.published_at:
                page.published_at = timezone.now()
        page.updated_by = request.user
        page.save()
        return Response(StaticPageSerializer(page).data)


class StudioSEOPrecomputeView(StudioBaseAPIView):
    permission_classes = [IsCMSStaff, CanManageSEO]

    def post(self, request):
        summary = precompute_seo_aggregates()
        record_audit_log(
            action='precompute_seo_aggregates',
            actor=request.user,
            reason=summary,
        )
        return Response({'ok': True, 'summary': summary})
