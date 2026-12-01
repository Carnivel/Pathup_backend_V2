import csv
import io
import json
from datetime import timedelta
from django.db.models import Count, Q
from django.http import HttpResponse, StreamingHttpResponse
from django.utils import timezone
from rest_framework import status
from rest_framework.pagination import LimitOffsetPagination
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.response import Response

from colleges.catalog_apply import snapshot_course
from colleges.importers import parse_import_rows, preview_import_rows, stage_import_proposals
from colleges.models import (
    College,
    CollegeCourse,
    Course,
    CourseAlias,
    CoursePublicMapping,
    Degree,
    Stream,
)

from .blocks import extract_links_from_blocks
from .link_scanner import ssrf_safe_check_url
from .models import (
    ArticleRevision,
    ContentCategory,
    CoreVersionSnapshot,
    DataProposal,
    EditorialArticle,
    EditorialAsset,
    ImportBatchRecord,
)
from .permissions import (
    ROLE_CONTENT_MANAGER,
    ROLE_DATA_EDITOR,
    ROLE_PUBLISHER,
    ROLE_SUPER_ADMIN,
    CanEditDraft,
    CanManageTaxonomy,
    get_user_cms_roles,
)
from .proposal_services import compute_course_blast_radius, detect_course_duplicates
from .scoping import sanitize_csv_cell, scope_college_queryset
from .serializers import (
    ContentCategorySerializer,
    EditorialAssetSerializer,
    StudioArticleDetailSerializer,
)
from .services import (
    duplicate_article,
    replace_asset_file,
    restore_article,
    trash_article,
)
from .tasks import scan_article_links_task
from .views import handle_cms_errors
from .views_phase1 import Phase1StudioBaseView


class Phase3Pagination(LimitOffsetPagination):
    default_limit = 20
    max_limit = 100


class StudioCourseListView(Phase1StudioBaseView):
    """Course Catalog & Offering workbench directory (Mockup 4)."""

    def get(self, request):
        mode = (request.query_params.get('mode') or 'offerings').strip()
        q = (request.query_params.get('q') or '').strip()
        degree_q = (request.query_params.get('degree') or '').strip()
        stream_q = (request.query_params.get('stream') or '').strip()
        state_q = (request.query_params.get('state') or '').strip()
        missing_fee = request.query_params.get('missing_fee') == 'true'
        unmapped_only = request.query_params.get('unmapped') == 'true'
        sort_by = (request.query_params.get('sort') or 'updated').strip()

        scoped_colleges = scope_college_queryset(College.objects.filter(is_archived=False), request.user)
        offerings_qs = (
            CollegeCourse.objects.filter(college__in=scoped_colleges, is_offered=True)
            .select_related('college', 'course', 'course__degree', 'course__specialization', 'course__specialization__stream')
        )

        # KPI counts across user's scoped catalog
        month_ago = timezone.now() - timedelta(days=30)
        total_offerings = offerings_qs.count()
        missing_fee_count = offerings_qs.filter(tuition_status__in=('unknown', 'on_enquiry')).count()
        verified_count = offerings_qs.filter(tuition_status__in=('known', 'confirmed_zero')).count()
        new_this_month = offerings_qs.filter(updated_at__gte=month_ago).count()

        # Regional popular degrees breakdown
        popular_by_region = {}
        for region in ['Kerala', 'Karnataka', 'Tamil Nadu']:
            reg_rows = (
                offerings_qs.filter(college__state__iexact=region)
                .values('course__degree__name')
                .annotate(total=Count('id'))
                .order_by('-total')[:5]
            )
            reg_total = sum(r['total'] for r in reg_rows) or 1
            popular_by_region[region] = [
                {
                    'degree': r['course__degree__name'] or 'Other',
                    'total': r['total'],
                    'share_pct': round((r['total'] / reg_total) * 100),
                }
                for r in reg_rows
            ]

        if mode == 'templates':
            courses_qs = Course.objects.filter(is_archived=False).select_related(
                'degree', 'specialization', 'specialization__stream'
            ).annotate(
                offering_count=Count('collegecourse', filter=Q(collegecourse__is_offered=True, collegecourse__college__in=scoped_colleges), distinct=True),
                missing_fee_count=Count(
                    'collegecourse',
                    filter=Q(
                        collegecourse__is_offered=True,
                        collegecourse__college__in=scoped_colleges,
                        collegecourse__tuition_status__in=('unknown', 'on_enquiry'),
                    ),
                    distinct=True,
                ),
            )
            if q:
                courses_qs = courses_qs.filter(
                    Q(degree__name__icontains=q) | Q(specialization__name__icontains=q) | Q(slug__icontains=q)
                )
            if degree_q:
                courses_qs = courses_qs.filter(degree__name__iexact=degree_q)
            if stream_q:
                courses_qs = courses_qs.filter(specialization__stream__name__icontains=stream_q)
            if unmapped_only:
                courses_qs = courses_qs.filter(public_mappings__isnull=True)

            order_map = {'name': 'degree__name', 'offerings': '-offering_count', 'updated': '-updated_at'}
            courses_qs = courses_qs.order_by(order_map.get(sort_by, '-updated_at'), '-id')

            paginator = Phase3Pagination()
            page = paginator.paginate_queryset(courses_qs, request, view=self)
            results = [
                {
                    'id': c.id,
                    'name': str(c),
                    'degree': c.degree.name if c.degree else '',
                    'specialization': c.specialization.name if c.specialization else '',
                    'stream': c.specialization.stream.name if c.specialization and c.specialization.stream else '',
                    'duration_years': float(c.duration_years) if c.duration_years else 4.0,
                    'slug': c.slug,
                    'offering_count': c.offering_count,
                    'missing_fee_count': c.missing_fee_count,
                    'version': c.version,
                    'updated_at': c.updated_at.isoformat() if c.updated_at else None,
                }
                for c in page
            ]
            return Response({
                'mode': 'templates',
                'count': paginator.count,
                'results': results,
                'kpis': {
                    'total_offerings': total_offerings,
                    'total_templates': Course.objects.filter(is_archived=False).count(),
                    'new_this_month': new_this_month,
                    'missing_fee_data': missing_fee_count,
                    'verified_courses': verified_count,
                    'mapped_public_count': CoursePublicMapping.objects.filter(is_active=True).count(),
                    'alias_count': CourseAlias.objects.count(),
                },
                'popular_by_region': popular_by_region,
                'facets': {
                    'degrees': list(Degree.objects.order_by('name').values_list('name', flat=True)),
                    'streams': list(Stream.objects.order_by('name').values_list('name', flat=True)),
                },
            })

        # Default offerings directory matching Mockup 4
        if q:
            offerings_qs = offerings_qs.filter(
                Q(course__degree__name__icontains=q)
                | Q(course__specialization__name__icontains=q)
                | Q(college__name__icontains=q)
            )
        if degree_q:
            offerings_qs = offerings_qs.filter(course__degree__name__iexact=degree_q)
        if stream_q:
            offerings_qs = offerings_qs.filter(course__specialization__stream__name__icontains=stream_q)
        if state_q:
            offerings_qs = offerings_qs.filter(college__state__iexact=state_q)
        if missing_fee:
            offerings_qs = offerings_qs.filter(tuition_status__in=('unknown', 'on_enquiry'))

        sort_map = {
            'updated': '-updated_at',
            'fee_low': 'normalized_annual_tuition',
            'fee_high': '-normalized_annual_tuition',
            'name': 'course__degree__name',
        }
        offerings_qs = offerings_qs.order_by(sort_map.get(sort_by, '-updated_at'), '-id')

        paginator = Phase3Pagination()
        page = paginator.paginate_queryset(offerings_qs, request, view=self)
        results = [
            {
                'id': cc.id,
                'course_id': cc.course_id,
                'course_name': str(cc.course),
                'degree': cc.course.degree.name if cc.course and cc.course.degree else '',
                'specialization': cc.course.specialization.name if cc.course and cc.course.specialization else '',
                'stream': cc.course.specialization.stream.name if cc.course and cc.course.specialization and cc.course.specialization.stream else '',
                'college_id': cc.college_id,
                'college_name': cc.college.name,
                'college_state': cc.college.state,
                'duration_years': float(cc.course_duration or (cc.course.duration_years if cc.course else 4.0)),
                'tuition_status': cc.tuition_status,
                'tuition_fee': float(cc.tuition_fee) if cc.tuition_fee is not None else None,
                'normalized_annual_tuition': float(cc.normalized_annual_tuition) if cc.normalized_annual_tuition is not None else None,
                'fee_billing_period': cc.fee_billing_period,
                'fee_academic_year': cc.fee_academic_year,
                'seat_intake': cc.seat_intake,
                'status': 'Verified' if cc.tuition_status in ('known', 'confirmed_zero') else 'Pending',
                'updated_at': cc.updated_at.isoformat() if cc.updated_at else None,
            }
            for cc in page
        ]

        return Response({
            'mode': 'offerings',
            'count': paginator.count,
            'results': results,
            'kpis': {
                'total_offerings': total_offerings,
                'total_templates': Course.objects.filter(is_archived=False).count(),
                'new_this_month': new_this_month,
                'missing_fee_data': missing_fee_count,
                'verified_courses': verified_count,
                'mapped_public_count': CoursePublicMapping.objects.filter(is_active=True).count(),
                'alias_count': CourseAlias.objects.count(),
            },
            'popular_by_region': popular_by_region,
            'facets': {
                'degrees': list(Degree.objects.order_by('name').values_list('name', flat=True)),
                'streams': list(Stream.objects.order_by('name').values_list('name', flat=True)),
            },
        })


class StudioCourseDetailView(Phase1StudioBaseView):
    """Full Course template workbench endpoint returning snapshot, blast radius, offerings, and versions."""

    def get(self, request, course_id):
        course = Course.objects.select_related('degree', 'specialization__stream').filter(pk=course_id).first()
        if not course:
            return Response({'code': 'not_found', 'message': 'Course template not found.'}, status=404)

        snap = snapshot_course(course)
        blast = compute_course_blast_radius(course.id)
        scoped_colleges = scope_college_queryset(College.objects.filter(is_archived=False), request.user)
        offerings = (
            CollegeCourse.objects.filter(course=course, college__in=scoped_colleges, is_offered=True)
            .select_related('college', 'entrance_exam')
            .order_by('college__name')[:80]
        )

        mappings = [
            {
                'id': m.id,
                'public_course_id': m.public_course_id,
                'canonical_slug': m.canonical_slug,
                'display_name_override': m.display_name_override,
                'stream_slug': m.stream_slug,
            }
            for m in course.public_mappings.all()
        ]
        aliases = [
            {'id': a.id, 'alias_slug': a.alias_slug, 'course_id': a.course_id}
            for a in course.aliases.all()
        ]
        snapshots = [
            {
                'id': s.id,
                'version': s.version,
                'source': s.source,
                'actor': s.actor.username if s.actor else 'system',
                'reason': s.reason,
                'created_at': s.created_at.isoformat(),
            }
            for s in CoreVersionSnapshot.objects.filter(target_type='course', target_id=course.id).select_related('actor')[:20]
        ]
        proposals = [
            {
                'id': p.id,
                'action': p.action,
                'status': p.status,
                'title': p.title,
                'created_by': p.created_by.username if p.created_by else None,
                'updated_at': p.updated_at.isoformat(),
            }
            for p in DataProposal.objects.filter(target_type=DataProposal.TARGET_COURSE, target_course=course).select_related('created_by')[:15]
        ]

        return Response({
            'course': snap,
            'name': str(course),
            'blast_radius': blast,
            'public_mappings': mappings,
            'aliases': aliases,
            'offerings': [
                {
                    'id': cc.id,
                    'college_id': cc.college_id,
                    'college_name': cc.college.name,
                    'college_state': cc.college.state,
                    'college_status': cc.college.status,
                    'seat_intake': cc.seat_intake,
                    'cutoff_rank': cc.cutoff_rank,
                    'tuition_status': cc.tuition_status,
                    'tuition_fee': float(cc.tuition_fee) if cc.tuition_fee is not None else None,
                    'normalized_annual_tuition': float(cc.normalized_annual_tuition) if cc.normalized_annual_tuition is not None else None,
                    'fee_billing_period': cc.fee_billing_period,
                    'fee_academic_year': cc.fee_academic_year,
                    'version': cc.version,
                }
                for cc in offerings
            ],
            'snapshots': snapshots,
            'proposals': proposals,
            'reference_options': {
                'degrees': list(Degree.objects.order_by('name').values('id', 'name')),
                'streams': list(Stream.objects.order_by('name').values('id', 'name')),
            },
        })


class StudioCourseDuplicateCheckView(Phase1StudioBaseView):
    def get(self, request):
        deg = request.query_params.get('degree', '')
        spec = request.query_params.get('specialization', '')
        exclude_id = request.query_params.get('exclude_id')
        matches = detect_course_duplicates(
            deg, spec, exclude_id=int(exclude_id) if exclude_id and str(exclude_id).isdigit() else None
        )
        return Response({'matches': matches})


class StudioCourseExportCSVView(Phase1StudioBaseView):
    """Formula-injection-safe CSV export of region-scoped course offerings."""

    def get(self, request):
        roles = get_user_cms_roles(request.user)
        if not (roles - {'content_writer'}):
            return Response({'code': 'permission_denied', 'message': 'Insufficient role for CSV export.'}, status=403)

        scoped_colleges = scope_college_queryset(College.objects.filter(is_archived=False), request.user)
        offerings = (
            CollegeCourse.objects.filter(college__in=scoped_colleges, is_offered=True)
            .select_related('college', 'course', 'course__degree', 'course__specialization')
            .order_by('college__state', 'college__name', 'course__degree__name')[:5000]
        )

        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow([
            'Offering ID', 'College', 'State', 'Degree', 'Specialization',
            'Duration Years', 'Seat Intake', 'Tuition Status', 'Tuition Amount',
            'Billing Period', 'Normalized Annual INR', 'Academic Year',
        ])
        for cc in offerings:
            writer.writerow([
                cc.id,
                sanitize_csv_cell(cc.college.name),
                sanitize_csv_cell(cc.college.state),
                sanitize_csv_cell(cc.course.degree.name if cc.course and cc.course.degree else ''),
                sanitize_csv_cell(cc.course.specialization.name if cc.course and cc.course.specialization else ''),
                cc.course_duration or (cc.course.duration_years if cc.course else ''),
                cc.seat_intake or '',
                sanitize_csv_cell(cc.tuition_status),
                cc.tuition_fee if cc.tuition_fee is not None else '',
                sanitize_csv_cell(cc.fee_billing_period),
                cc.normalized_annual_tuition if cc.normalized_annual_tuition is not None else '',
                sanitize_csv_cell(cc.fee_academic_year),
            ])

        resp = HttpResponse(buf.getvalue(), content_type='text/csv; charset=utf-8')
        resp['Content-Disposition'] = 'attachment; filename="pathup-courses-export.csv"'
        resp['Cache-Control'] = 'private, no-store'
        resp['X-Content-Type-Options'] = 'nosniff'
        return resp


class StudioBulkImportView(Phase1StudioBaseView):
    """Dry-run validation & governed staged proposal importer (never overwrites live verified rows)."""

    parser_classes = [MultiPartParser, FormParser, JSONParser]

    def get(self, request):
        batches = ImportBatchRecord.objects.select_related('uploaded_by').all()[:25]
        return Response({
            'results': [
                {
                    'id': b.id,
                    'batch_id': b.batch_id,
                    'source_label': b.source_label,
                    'mode': b.mode,
                    'filename': b.filename,
                    'uploaded_by': b.uploaded_by.username if b.uploaded_by else None,
                    'total_rows': b.total_rows,
                    'staged_proposals_count': b.staged_proposals_count,
                    'warnings_count': b.warnings_count,
                    'errors_count': b.errors_count,
                    'created_at': b.created_at.isoformat(),
                }
                for b in batches
            ]
        })

    @handle_cms_errors
    def post(self, request):
        roles = get_user_cms_roles(request.user)
        if not (roles & {ROLE_DATA_EDITOR, ROLE_CONTENT_MANAGER, ROLE_PUBLISHER, ROLE_SUPER_ADMIN}):
            return Response({'code': 'permission_denied', 'message': 'Data Editor or Super Admin role required for imports.'}, status=403)

        upload = request.FILES.get('file')
        if not upload:
            return Response({'code': 'validation_error', 'message': 'Upload a .csv or .xlsx file.'}, status=400)

        mode = (request.data.get('mode') or 'preview').strip().lower()
        source_label = (request.data.get('source_label') or 'studio_csv_import').strip()

        try:
            rows = parse_import_rows(upload, filename=getattr(upload, 'name', 'upload.csv'))
        except Exception as exc:
            return Response({'code': 'parse_error', 'message': f'Could not parse import file: {exc}'}, status=400)

        if mode == 'preview':
            return Response(preview_import_rows(rows))
        if mode == 'stage':
            res = stage_import_proposals(
                rows,
                actor=request.user,
                source_label=source_label,
                filename=getattr(upload, 'name', ''),
                submit_for_review=request.data.get('submit_for_review', 'true') != 'false',
            )
            return Response(res, status=status.HTTP_201_CREATED)

        return Response({'code': 'validation_error', 'message': "Studio bulk imports only allow mode='preview' or mode='stage'."}, status=400)


class StudioAssetReplaceView(Phase1StudioBaseView):
    """Non-destructive file replacement creating immutable AssetFileVersion v_{N+1}."""

    parser_classes = [MultiPartParser, FormParser]

    @handle_cms_errors
    def post(self, request, asset_id):
        upload = request.FILES.get('file')
        if not upload:
            return Response({'code': 'validation_error', 'message': 'Replacement file is required.'}, status=400)

        crop_box = None
        if request.data.get('crop_box'):
            try:
                crop_box = json.loads(request.data['crop_box'])
            except Exception:
                crop_box = None

        replace_asset_file(
            asset_id=asset_id,
            actor=request.user,
            uploaded_file=upload,
            crop_box=crop_box,
            aspect_preset=(request.data.get('aspect_preset') or '').strip(),
        )
        asset = EditorialAsset.objects.select_related('uploaded_by', 'current_version').prefetch_related('versions').get(pk=asset_id)
        return Response(EditorialAssetSerializer(asset, context={'request': request}).data)


class StudioAssetDownloadView(Phase1StudioBaseView):
    """Serve managed PDF/file strictly as attachment with nosniff."""

    def get(self, request, asset_id):
        asset = EditorialAsset.objects.select_related('current_version').filter(pk=asset_id).first()
        if not asset or not asset.file:
            return Response({'code': 'not_found', 'message': 'Asset file not found.'}, status=404)
        file_obj = asset.current_version.file if asset.current_version and asset.current_version.file else asset.file
        fname = file_obj.name.split('/')[-1]
        resp = StreamingHttpResponse(file_obj.open('rb'), content_type=asset.mime_type or 'application/octet-stream')
        resp['Content-Disposition'] = f'attachment; filename="{fname}"'
        resp['X-Content-Type-Options'] = 'nosniff'
        resp['Cache-Control'] = 'private, no-store'
        return resp


class StudioArticleDuplicateView(Phase1StudioBaseView):
    permission_classes = [*Phase1StudioBaseView.permission_classes, CanEditDraft]

    @handle_cms_errors
    def post(self, request, article_id):
        art = duplicate_article(article_id=article_id, actor=request.user)
        return Response(StudioArticleDetailSerializer(art, context={'request': request}).data, status=201)


class StudioArticleTrashView(Phase1StudioBaseView):
    permission_classes = [*Phase1StudioBaseView.permission_classes, CanEditDraft]

    @handle_cms_errors
    def post(self, request, article_id):
        action = request.data.get('action') if isinstance(request.data, dict) else None
        if request.path.rstrip('/').endswith('/restore') or action == 'restore':
            art = restore_article(article_id=article_id, actor=request.user)
        else:
            art = trash_article(article_id=article_id, actor=request.user, reason=(request.data or {}).get('reason', ''))
        return Response({'id': art.id, 'deleted_at': art.deleted_at.isoformat() if art.deleted_at else None})


class StudioArticleLinkScanView(Phase1StudioBaseView):
    """Trigger SSRF-safe broken-link verification across all http(s) URLs in an article revision."""

    @handle_cms_errors
    def post(self, request, article_id):
        rev_id = (request.data or {}).get('revision_id')
        article = EditorialArticle.objects.filter(pk=article_id).first()
        if not article:
            return Response({'code': 'not_found', 'message': 'Article not found.'}, status=404)
        rev = article.revisions.filter(pk=rev_id).first() if rev_id else (article.working_revision or article.published_revision)
        if not rev:
            return Response({'code': 'not_found', 'message': 'Revision not found.'}, status=404)

        urls = extract_links_from_blocks(rev.body_blocks or [])
        if (request.data or {}).get('async') and scan_article_links_task:
            scan_article_links_task.delay(rev.id)
            return Response({'queued': True, 'urls_count': len(urls)}, status=202)

        results = [ssrf_safe_check_url(u) for u in urls[:15]]
        summary = {
            'scanned_at': timezone.now().isoformat(),
            'total': len(results),
            'broken': sum(1 for r in results if not r.get('ok')),
            'results': results,
        }
        ArticleRevision.objects.filter(pk=rev.pk).update(link_scan_results=summary)
        return Response(summary)


class StudioLinkSuggestionsView(Phase1StudioBaseView):
    """Real internal link & entity suggestions across published Guides, Colleges, and Courses."""

    def get(self, request):
        q = (request.query_params.get('q') or '').strip()
        kind_filter = (request.query_params.get('kind') or '').strip().lower()
        limit = 12 if kind_filter else 6
        suggestions = []

        if kind_filter in ('', 'guide', 'guides'):
            guides_qs = EditorialArticle.objects.filter(
                status='PUBLISHED', deleted_at__isnull=True
            ).select_related('published_revision')
            if q:
                guides_qs = guides_qs.filter(
                    Q(published_revision__title__icontains=q) | Q(slug__icontains=q)
                )
            for g in guides_qs[:limit]:
                suggestions.append({
                    'kind': 'guide',
                    'id': g.id,
                    'slug': g.slug,
                    'title': g.published_revision.title if g.published_revision else g.slug,
                    'subtitle': g.published_revision.reading_time if g.published_revision else 'Guide',
                    'url': f"/guides/{g.slug}",
                    'available': True,
                })

        if kind_filter in ('', 'college', 'colleges'):
            col_qs = scope_college_queryset(College.published.all(), request.user)
            if q:
                col_qs = col_qs.filter(
                    Q(name__icontains=q) | Q(city__icontains=q) | Q(state__icontains=q) | Q(slug__icontains=q)
                )
            for c in col_qs[:limit]:
                suggestions.append({
                    'kind': 'college',
                    'id': c.id,
                    'slug': c.slug,
                    'title': f"{c.name} ({c.state})",
                    'subtitle': f"{c.city}, {c.state} · {c.ownership_type or 'Institution'}",
                    'url': f"/colleges/{c.slug}",
                    'available': True,
                })

        if kind_filter in ('', 'course', 'courses'):
            crs_qs = CoursePublicMapping.objects.filter(is_active=True).select_related('primary_course')
            if q:
                crs_qs = crs_qs.filter(Q(display_name_override__icontains=q) | Q(canonical_slug__icontains=q))
            for m in crs_qs[:limit]:
                suggestions.append({
                    'kind': 'course',
                    'id': m.primary_course_id,
                    'public_course_id': m.public_course_id,
                    'slug': m.canonical_slug,
                    'title': m.display_name_override or str(m.primary_course),
                    'subtitle': m.stream_slug or 'Course',
                    'url': f"/courses/{m.public_course_id}",
                    'available': True,
                })

        return Response({'results': suggestions})


class StudioCategoryDetailView(Phase1StudioBaseView):
    permission_classes = [*Phase1StudioBaseView.permission_classes, CanManageTaxonomy]

    def patch(self, request, category_id):
        cat = ContentCategory.objects.filter(pk=category_id).first()
        if not cat:
            return Response({'code': 'not_found', 'message': 'Category not found.'}, status=404)
        ser = ContentCategorySerializer(cat, data=request.data, partial=True)
        ser.is_valid(raise_exception=True)
        ser.save()
        return Response(ser.data)
