import time
import statistics
from collections import defaultdict
from rest_framework import generics, filters as drf_filters, views, status
from rest_framework.response import Response
from rest_framework.pagination import LimitOffsetPagination
from rest_framework.throttling import AnonRateThrottle, UserRateThrottle
from django_filters import rest_framework as filters
from django.utils.decorators import method_decorator
from django.views.decorators.cache import cache_page, cache_control
from django.conf import settings
from django.core.cache import cache
from django.db.models import Count, Min, Q
from django.shortcuts import get_object_or_404
from django_redis import get_redis_connection
from .cache_version import build_versioned_cache_key
from .models import College, CollegeCourse, CourseAlias, CoursePublicMapping, EntranceExam, ExamCutoff
from .serializers import (
    CollegeSerializer, CollegeListSerializer, CollegeComparisonSerializer,
    CollegeCorrectionReportSerializer, extract_offering_fee_info
)
from .search_service import get_colleges_index_uid, get_meilisearch_client


def _resolve_course_ids_from_identifier(ident: str) -> list[int]:
    """Resolve a numeric public_course_id or slug into canonical Course + CourseAlias IDs."""
    val = (ident or '').strip()
    if not val:
        return []
    mapping = None
    if val.isdigit():
        mapping = CoursePublicMapping.objects.filter(public_course_id=int(val), is_active=True).first()
    if not mapping:
        mapping = CoursePublicMapping.objects.filter(canonical_slug__iexact=val, is_active=True).first()
    if not mapping:
        return []
    alias_course_ids = list(CourseAlias.objects.filter(duplicate_of=mapping.primary_course).values_list('course_id', flat=True))
    return [mapping.primary_course_id, *alias_course_ids]


class CollegeFilter(filters.FilterSet):
    # Enable filtering by "contains" for names and locations rather than exact match
    name = filters.CharFilter(lookup_expr='icontains')
    city = filters.CharFilter(lookup_expr='icontains')
    state = filters.CharFilter(lookup_expr='icontains')
    
    # Nested filtering: Find colleges offering a specific course specialization
    course__specialization = filters.CharFilter(field_name='offered_courses__course__specialization__name', lookup_expr='icontains')
    course__degree = filters.CharFilter(field_name='offered_courses__course__degree__name', lookup_expr='icontains')
    stream = filters.CharFilter(field_name='offered_courses__course__specialization__stream__name', lookup_expr='icontains')
    public_course_id = filters.CharFilter(method='filter_by_public_course')
    course_slug = filters.CharFilter(method='filter_by_public_course')
    
    # College Attributes
    district = filters.CharFilter(lookup_expr='icontains')
    university = filters.CharFilter(field_name='university__name', lookup_expr='icontains')
    ownership_type = filters.CharFilter(lookup_expr='iexact')
    accreditation = filters.CharFilter(field_name='accreditations__body_name', lookup_expr='icontains')
    entrance_exam = filters.CharFilter(field_name='offered_courses__entrance_exam__slug', lookup_expr='iexact')
    min_rating = filters.NumberFilter(field_name='rating', lookup_expr='gte')
    
    # Normalized annual fee filtering (uses normalized_annual_tuition so periods compare fairly)
    min_tuition_fee = filters.NumberFilter(field_name='offered_courses__normalized_annual_tuition', lookup_expr='gte')
    max_tuition_fee = filters.NumberFilter(field_name='offered_courses__normalized_annual_tuition', lookup_expr='lte')
    offered_courses__tuition_fee__gt = filters.NumberFilter(field_name='offered_courses__normalized_annual_tuition', lookup_expr='gt')

    def filter_by_public_course(self, queryset, name, value):
        course_ids = _resolve_course_ids_from_identifier(value)
        if not course_ids:
            return queryset.filter(offered_courses__course__slug__iexact=(value or '').strip(), offered_courses__is_offered=True)
        return queryset.filter(offered_courses__course_id__in=course_ids, offered_courses__is_offered=True)

    class Meta:
        model = College
        fields = [
            'name', 'city', 'state', 'district', 'ownership_type', 'university',
            'accreditation', 'entrance_exam', 'min_rating',
            'stream', 'course__specialization', 'course__degree',
            'public_course_id', 'course_slug',
            'min_tuition_fee', 'max_tuition_fee', 'offered_courses__tuition_fee__gt'
        ]


class CollegePagination(LimitOffsetPagination):
    default_limit = 30
    max_limit = 100


class CollegeListAPIView(generics.ListAPIView):
    """
    PERFORMANCE FIX: Uses DB annotations + durable versioned Redis caching.
    """
    serializer_class = CollegeListSerializer
    filter_backends = (filters.DjangoFilterBackend, drf_filters.OrderingFilter)
    filterset_class = CollegeFilter
    ordering_fields = ['rating', 'name', 'established_year', 'min_fee', 'offered_courses__normalized_annual_tuition']
    ordering = ['-rating']
    pagination_class = CollegePagination

    def get_queryset(self):
        return College.published.select_related(
            'university'
        ).annotate(
            course_count=Count('offered_courses', filter=Q(offered_courses__is_offered=True), distinct=True),
            min_fee=Min(
                'offered_courses__normalized_annual_tuition',
                filter=Q(
                    offered_courses__is_offered=True,
                    offered_courses__tuition_status__in=('known', 'confirmed_zero'),
                ),
            ),
        )

    def list(self, request, *args, **kwargs):
        cache_key = build_versioned_cache_key('college_list', request.get_full_path())
        try:
            cached_data = cache.get(cache_key)
        except Exception:
            cached_data = None
        if cached_data is not None:
            return Response(cached_data)

        response = super().list(request, *args, **kwargs)
        try:
            cache.set(cache_key, response.data, timeout=settings.CACHE_TTL)
        except Exception:
            pass
        return response


class CollegeDetailAPIView(generics.RetrieveAPIView):
    queryset = College.published.select_related(
        'university'
    ).prefetch_related(
        'offered_courses__course__degree',
        'offered_courses__course__specialization__stream',
        'offered_courses__entrance_exam',
        'offered_courses__placements',
        'offered_courses__cutoffs__entrance_exam',
        'accreditations',
        'facilities',
        'images',
        'videos',
        'reviews__course_reference',
    )
    serializer_class = CollegeSerializer
    lookup_field = 'slug'

    def _record_view_hit(self, request, college_id: int) -> None:
        from .utils import get_client_ip
        import datetime

        ip = get_client_ip(request)
        guard_key = f"view_guard:{college_id}:{ip}"
        try:
            already_counted = bool(cache.get(guard_key))
        except Exception:
            already_counted = False

        if not already_counted:
            try:
                cache.set(guard_key, 1, timeout=300)
            except Exception:
                pass
            today = datetime.date.today().isoformat()
            views_key = f"college:views:daily:{today}"
            try:
                redis_client = get_redis_connection("default")
                redis_client.hincrby(views_key, str(college_id), 1)
            except Exception:
                pass

    def retrieve(self, request, *args, **kwargs):
        slug_val = kwargs.get(self.lookup_field)
        cache_key = build_versioned_cache_key('college_detail', slug_val, request.get_host())
        try:
            cached_data = cache.get(cache_key)
        except Exception:
            cached_data = None

        if cached_data is not None:
            if cached_data.get('id'):
                self._record_view_hit(request, cached_data['id'])
            return Response(cached_data)

        response = super().retrieve(request, *args, **kwargs)
        college_id = response.data.get('id')
        if college_id:
            self._record_view_hit(request, college_id)
        try:
            cache.set(cache_key, response.data, timeout=settings.CACHE_TTL * 24)
        except Exception:
            pass
        return response

class SearchRateThrottle(AnonRateThrottle):
    rate = '30/minute'

@method_decorator(cache_page(settings.CACHE_TTL), name='get')
@method_decorator(cache_control(public=True, max_age=settings.CACHE_TTL), name='get')
class CollegeSearchAPIView(views.APIView):
    """
    High-performance typo-tolerant search powered by Meilisearch.
    Fallbacks to MySQL hydration, wrapped in Redis page caching.
    """
    throttle_classes = [SearchRateThrottle, UserRateThrottle]

    def get(self, request, *args, **kwargs):
        query = request.query_params.get('q', '')
        limit = int(request.query_params.get('limit', 10))
        offset = int(request.query_params.get('offset', 0))
        
        # Build Meilisearch Filter string out of Exact Django query params
        # E.g., ?city=Pune becomes filter=["city = Pune"]
        filters = []
        for key in ['city', 'state', 'course']:
            val = request.query_params.get(key)
            if val:
                # Assuming 'course' maps loosely to course_names in Meili
                search_key = 'course_names' if key == 'course' else key
                filters.append(f"{search_key} = '{val}'")

        search_kwargs = {
            'limit': limit,
            'offset': offset,
        }
        if filters:
            search_kwargs['filter'] = filters

        # Analytics Hook (Fire and forget conceptual logging)
        if query:
            # e.g., celery_analytics_task.delay(query, request.META.get('REMOTE_ADDR'))
            pass

        client = get_meilisearch_client()
        try:
            index = client.get_index(get_colleges_index_uid())
            ms_response = index.search(query, search_kwargs)
        except Exception:
            # Fallback to empty if Meili is completely down
            return Response({"results": [], "count": 0})

        # The Meilisearch hits contain our minimalist JSON, specifically 'id'
        hit_ids = [hit['id'] for hit in ms_response['hits']]

        # Hydrate the UI fully from the database (MySQL)
        # Using id__in destroys ordering, so we must sort it back in python
        if not hit_ids:
            return Response({"results": [], "count": ms_response['estimatedTotalHits']})

        queryset = College.published.prefetch_related(
            'offered_courses__course__degree',
            'offered_courses__course__specialization',
            'university'
        ).filter(id__in=hit_ids)

        # Dictionary lookup mapping to enforce Meilisearch relevance ordering on ORM result
        college_dict = {col.id: col for col in queryset}
        sorted_colleges = [college_dict[i] for i in hit_ids if i in college_dict]

        serializer = CollegeSerializer(sorted_colleges, many=True, context={'request': request})
        return Response({
            "results": serializer.data,
            "count": ms_response['estimatedTotalHits'],
            "processingTimeMs": ms_response['processingTimeMs']
        })

class SystemHealthAPIView(views.APIView):
    """
    Lightning-fast, hardened health check for uptime monitors.
    Contains strict timeouts to prevent hanging the API on external failures.
    """
    throttle_classes = []
    
    def get(self, request, *args, **kwargs):
        health_status = {}
        
        # 1. MySQL Check
        start = time.time()
        try:
            College.objects.exists()
            health_status['mysql'] = {'ok': True, 'latency_ms': int((time.time() - start) * 1000)}
        except Exception:
            health_status['mysql'] = {'ok': False, 'latency_ms': None}
            
        # 2. Redis Check
        start = time.time()
        try:
            cache.set('__health_ping', 'ok', timeout=2)
            if cache.get('__health_ping') == 'ok':
                health_status['redis'] = {'ok': True, 'latency_ms': int((time.time() - start) * 1000)}
            else:
                raise Exception
        except Exception:
            health_status['redis'] = {'ok': False, 'latency_ms': None}
            
        # 3. Meilisearch Check
        start = time.time()
        try:
            client = get_meilisearch_client()
            if client.is_healthy():
                health_status['meilisearch'] = {'ok': True, 'latency_ms': int((time.time() - start) * 1000)}
            else:
                raise Exception
        except Exception:
            health_status['meilisearch'] = {'ok': False, 'latency_ms': None}

        # 4. Celery Worker Check
        start = time.time()
        try:
            from pathup_backend.celery import app as celery_app
            # Ping workers with a short timeout to keep health check fast
            inspector = celery_app.control.inspect(timeout=1.0)
            status = inspector.ping()
            if status and len(status) > 0:
                health_status['celery'] = {
                    'ok': True, 
                    'latency_ms': int((time.time() - start) * 1000), 
                    'active_workers': len(status)
                }
            else:
                health_status['celery'] = {'ok': False, 'latency_ms': None, 'error': 'No active workers found'}
        except Exception as e:
            health_status['celery'] = {'ok': False, 'latency_ms': None, 'error': str(e)}
            
        status_code = 200 if all(service['ok'] for service in health_status.values()) else 503
        return Response(health_status, status=status_code)

@method_decorator(cache_page(settings.CACHE_TTL), name='get')
@method_decorator(cache_control(public=True, max_age=settings.CACHE_TTL), name='get')
class TrendingCollegesAPIView(views.APIView):
    """
    Lightning-fast endpoint that fetches pre-calculated trending college IDs 
    from Redis Sorted Sets (O(log(N))) and hydrates them via MySQL.
    """
    throttle_classes = [AnonRateThrottle, UserRateThrottle]

    def get(self, request, *args, **kwargs):
        from django_redis import get_redis_connection
        
        limit = int(request.query_params.get('limit', 10))
        city = request.query_params.get('city')
        state = request.query_params.get('state')
        
        redis_key = 'rankings:trending:global'
        if city:
            redis_key = f"rankings:trending:city:{city.lower()}"
        elif state:
            redis_key = f"rankings:trending:state:{state.lower()}"
            
        redis_client = get_redis_connection("default")
        
        # ZREVRANGE to get highest scores first
        # Format returns a list of bytes: [b'4', b'2', ...]
        try:
            top_id_bytes = redis_client.zrevrange(redis_key, 0, limit - 1)
        except Exception:
            top_id_bytes = []
            
        if not top_id_bytes:
            return Response({"results": [], "count": 0, "dimension": redis_key})
            
        top_ids = [int(i.decode('utf-8')) for i in top_id_bytes]
        
        queryset = College.published.select_related(
            'university'
        ).prefetch_related(
            'offered_courses__course__degree',
            'offered_courses__course__specialization__stream',
            'accreditations',
            'facilities'
        ).filter(id__in=top_ids)
        
        # Re-sort hydrated objects to match Redis exact scoring order
        college_dict = {col.id: col for col in queryset}
        sorted_colleges = [college_dict[i] for i in top_ids if i in college_dict]
        
        serializer = CollegeSerializer(sorted_colleges, many=True, context={'request': request})
        
        return Response({
            "results": serializer.data,
            "count": len(sorted_colleges),
            "dimension": redis_key
        })


class CollegeComparisonAPIView(views.APIView):
    """Compare up to 5 published colleges side-by-side with facilities matrix."""
    throttle_classes = [AnonRateThrottle, UserRateThrottle]

    def get(self, request, *args, **kwargs):
        ids_param = request.query_params.get('ids', '').strip()
        slugs_param = request.query_params.get('slugs', '').strip()

        if not ids_param and not slugs_param:
            return Response(
                {"error": "Provide 'ids' or 'slugs' query parameter (e.g. ?ids=1,2)."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        queryset = College.published.select_related('university').prefetch_related(
            'offered_courses__course__degree',
            'offered_courses__course__specialization__stream',
            'offered_courses__placements',
            'accreditations',
            'facilities',
            'reviews',
        )

        ordered_colleges = []
        if ids_param:
            raw_ids = [s.strip() for s in ids_param.split(',') if s.strip().isdigit()][:5]
            id_list = [int(i) for i in raw_ids]
            col_map = {c.id: c for c in queryset.filter(id__in=id_list)}
            ordered_colleges = [col_map[i] for i in id_list if i in col_map]
        elif slugs_param:
            slug_list = [s.strip() for s in slugs_param.split(',') if s.strip()][:5]
            col_map = {c.slug: c for c in queryset.filter(slug__in=slug_list)}
            ordered_colleges = [col_map[s] for s in slug_list if s in col_map]

        if not ordered_colleges:
            return Response(
                {"error": "No matching published colleges found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        serializer = CollegeComparisonSerializer(ordered_colleges, many=True, context={'request': request})
        all_fac_sets = [set(c.facilities.values_list('name', flat=True)) for c in ordered_colleges]
        all_facilities = sorted(set().union(*all_fac_sets)) if all_fac_sets else []
        common_facilities = sorted(set.intersection(*all_fac_sets)) if len(all_fac_sets) > 1 else all_facilities

        return Response({
            "count": len(ordered_colleges),
            "colleges": serializer.data,
            "facilities_matrix": {
                "all_facilities": all_facilities,
                "common_facilities": common_facilities,
            },
        })


class FeeAtlasAPIView(views.APIView):
    """
    India Fee Atlas: explores published colleges by degree, budget ceiling, state, and ownership.
    Computes state medians and affordability metrics from CollegeCourse tuition data.
    """
    throttle_classes = [AnonRateThrottle, UserRateThrottle]

    def get(self, request, *args, **kwargs):
        degree = request.query_params.get('degree', 'B.Tech').strip()
        state_filter = request.query_params.get('state', '').strip()
        ownership = request.query_params.get('ownership_type', '').strip()
        accreditation = request.query_params.get('accreditation', '').strip()
        sort_by = request.query_params.get('sort', 'closest').strip()
        fee_mode = request.query_params.get('mode', 'total').strip().lower()  # 'annual' or 'total'
        limit = min(int(request.query_params.get('limit', 24) or 24), 100)
        offset = max(int(request.query_params.get('offset', 0) or 0), 0)

        max_budget_raw = request.query_params.get('max_budget')
        max_budget = float(max_budget_raw) if max_budget_raw and max_budget_raw.replace('.', '', 1).isdigit() else None

        # Summary across popular degrees using normalized annual fees (excludes unknown/on_enquiry)
        all_offerings = CollegeCourse.objects.filter(
            college__status='completed',
            college__is_archived=False,
            is_offered=True,
            tuition_status__in=('known', 'confirmed_zero'),
            normalized_annual_tuition__isnull=False,
            course__degree__isnull=False,
        ).select_related('college', 'course__degree', 'course__specialization')

        degree_buckets = defaultdict(list)
        for cc in all_offerings:
            deg_name = cc.course.degree.name
            dur = float(cc.course_duration or cc.course.duration_years or 1.0)
            annual_val = float(cc.normalized_annual_tuition)
            fee_val = annual_val * (dur if fee_mode == 'total' else 1.0)
            degree_buckets[deg_name].append(fee_val)

        degree_summary = [
            {
                'degree': deg_name,
                'count': len(vals),
                'median_fee': round(statistics.median(vals), 2),
                'min_fee': round(min(vals), 2),
                'max_fee': round(max(vals), 2),
            }
            for deg_name, vals in sorted(degree_buckets.items(), key=lambda kv: -len(kv[1]))
        ]

        # Focus on requested degree
        deg_qs = all_offerings.filter(course__degree__name__iexact=degree).prefetch_related('college__accreditations')

        # Deduplicate per college (pick lowest qualifying fee for that degree at each college)
        college_best = {}
        for cc in deg_qs:
            col = cc.college
            dur = float(cc.course_duration or cc.course.duration_years or 1.0)
            annual_fee = float(cc.normalized_annual_tuition)
            effective_fee = annual_fee * dur if fee_mode == 'total' else annual_fee
            existing = college_best.get(col.id)
            if not existing or effective_fee < existing['effective_fee']:
                college_best[col.id] = {
                    'college': col,
                    'course_name': str(cc.course),
                    'annual_fee': round(annual_fee, 2),
                    'billing_period': cc.fee_billing_period,
                    'tuition_status': cc.tuition_status,
                    'academic_year': cc.fee_academic_year,
                    'duration_years': dur,
                    'total_fee': round(annual_fee * dur, 2),
                    'effective_fee': round(effective_fee, 2),
                }

        all_entries = list(college_best.values())
        total_for_degree = len(all_entries)

        # State-level stats (before state filter so the state map always shows full India comparison)
        state_fees = defaultdict(list)
        ownership_counts = defaultdict(int)
        for entry in all_entries:
            col = entry['college']
            if col.state:
                state_fees[col.state].append(entry['effective_fee'])
            ownership_counts[col.ownership_type or 'Private'] += 1

        state_stats = [
            {
                'state': st,
                'count': len(vals),
                'median_fee': round(statistics.median(vals), 2),
                'min_fee': round(min(vals), 2),
                'max_fee': round(max(vals), 2),
            }
            for st, vals in sorted(state_fees.items(), key=lambda kv: statistics.median(kv[1]))
        ]

        # Apply user filters
        filtered = []
        for entry in all_entries:
            col = entry['college']
            if state_filter and col.state.lower() != state_filter.lower():
                continue
            if ownership and (col.ownership_type or '').lower() != ownership.lower():
                continue
            if accreditation:
                acc_strings = [f"{a.body_name} {a.grade}".lower() for a in col.accreditations.all()]
                if not any(accreditation.lower() in s for s in acc_strings):
                    continue
            if max_budget is not None and entry['effective_fee'] > max_budget:
                continue
            filtered.append(entry)

        # Sort filtered results
        if sort_by == 'fee_asc':
            filtered.sort(key=lambda e: e['effective_fee'])
        elif sort_by == 'rating_desc':
            filtered.sort(key=lambda e: -(float(e['college'].rating) if e['college'].rating else 0.0))
        elif sort_by == 'name':
            filtered.sort(key=lambda e: e['college'].name.lower())
        else:  # 'closest' to max_budget or fee_asc
            if max_budget is not None:
                filtered.sort(key=lambda e: abs(max_budget - e['effective_fee']))
            else:
                filtered.sort(key=lambda e: e['effective_fee'])

        matching_count = len(filtered)
        matching_percent = round((matching_count / total_for_degree) * 100, 1) if total_for_degree else 0.0

        paged = filtered[offset:offset + limit]
        results = [
            {
                'id': e['college'].id,
                'name': e['college'].name,
                'slug': e['college'].slug,
                'city': e['college'].city,
                'state': e['college'].state,
                'ownership_type': e['college'].ownership_type,
                'rating': float(e['college'].rating) if e['college'].rating else None,
                'course_name': e['course_name'],
                'annual_fee': e['annual_fee'],
                'billing_period': e['billing_period'],
                'tuition_status': e['tuition_status'],
                'academic_year': e['academic_year'],
                'duration_years': e['duration_years'],
                'total_fee': e['total_fee'],
                'effective_fee': e['effective_fee'],
            }
            for e in paged
        ]

        return Response({
            'degree': degree,
            'mode': fee_mode,
            'total_count': total_for_degree,
            'matching_count': matching_count,
            'matching_percent': matching_percent,
            'ownership_counts': dict(ownership_counts),
            'degree_summary': degree_summary,
            'state_stats': state_stats,
            'results': results,
        })


class CutoffPredictorAPIView(views.APIView):
    """
    Ungated India College Cutoff Predictor.
    Classifies offerings across up to 3 latest years into Safe / Moderate / Ambitious bands.
    """
    throttle_classes = [AnonRateThrottle, UserRateThrottle]

    def _predict(self, params):
        exam_q = (params.get('exam') or '').strip()
        rank_raw = params.get('rank')
        category = (params.get('category') or 'OPEN').strip()
        gender = (params.get('gender') or 'Gender-Neutral').strip()
        home_state = (params.get('home_state') or '').strip()
        ownership = (params.get('ownership_type') or '').strip()
        limit = min(int(params.get('limit', 60) or 60), 150)

        available_exams = list(
            EntranceExam.objects.filter(cutoffs__isnull=False)
            .distinct()
            .values('id', 'name', 'slug')
        )

        if rank_raw is None or str(rank_raw).strip() == '':
            return Response({
                'available_exams': available_exams,
                'counts': {'safe': 0, 'moderate': 0, 'ambitious': 0, 'total': 0},
                'results': [],
            })

        try:
            rank = int(rank_raw)
            if rank < 1:
                raise ValueError
        except ValueError:
            return Response(
                {'error': 'Rank must be a positive integer.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        qs = ExamCutoff.objects.filter(
            college_course__college__status='completed',
            college_course__college__is_archived=False,
            category=category,
            gender=gender,
        ).select_related(
            'entrance_exam',
            'college_course__college',
            'college_course__course__degree',
            'college_course__course__specialization',
        )

        if exam_q:
            qs = qs.filter(entrance_exam__slug__iexact=exam_q) | qs.filter(entrance_exam__name__iexact=exam_q)
        if ownership:
            qs = qs.filter(college_course__college__ownership_type__iexact=ownership)

        # Group by (college_course_id, quota) across latest 3 years
        grouped = defaultdict(list)
        for row in qs.order_by('-year', 'closing_rank'):
            col = row.college_course.college
            if row.quota == 'HS' and home_state and col.state.lower() != home_state.lower():
                continue
            if row.quota == 'OS' and home_state and col.state.lower() == home_state.lower():
                continue
            key = (row.college_course_id, row.quota)
            if len(grouped[key]) < 3:
                grouped[key].append(row)

        matches = []
        counts = {'safe': 0, 'moderate': 0, 'ambitious': 0}

        for (_cc_id, quota), rows in grouped.items():
            closing_ranks = [r.closing_rank for r in rows]
            best_closing = min(closing_ranks)   # lowest rank number = toughest cutoff
            worst_closing = max(closing_ranks)  # highest rank number = easiest cutoff
            ambitious_ceiling = int(worst_closing * 1.15)

            if rank <= best_closing:
                band = 'Safe'
                counts['safe'] += 1
            elif rank <= worst_closing:
                band = 'Moderate'
                counts['moderate'] += 1
            elif rank <= ambitious_ceiling:
                band = 'Ambitious'
                counts['ambitious'] += 1
            else:
                continue

            latest = rows[0]
            cc = latest.college_course
            col = cc.college
            fee_info = extract_offering_fee_info(cc)
            matches.append({
                'band': band,
                'college_id': col.id,
                'college_name': col.name,
                'college_slug': col.slug,
                'city': col.city,
                'state': col.state,
                'ownership_type': col.ownership_type,
                'rating': float(col.rating) if col.rating else None,
                'course_name': str(cc.course) if cc.course else '',
                'tuition_fee': fee_info['annual_equivalent'],
                'tuition_status': fee_info['tuition_status'],
                'fee_billing_period': fee_info['billing_period'],
                'seat_intake': cc.seat_intake,
                'exam': latest.entrance_exam.name,
                'quota': quota,
                'category': category,
                'gender': gender,
                'latest_year': latest.year,
                'latest_closing_rank': latest.closing_rank,
                'best_closing_rank': best_closing,
                'worst_closing_rank': worst_closing,
                'trend': [{'year': r.year, 'opening_rank': r.opening_rank, 'closing_rank': r.closing_rank} for r in rows],
            })

        band_order = {'Safe': 0, 'Moderate': 1, 'Ambitious': 2}
        matches.sort(key=lambda m: (band_order[m['band']], m['latest_closing_rank']))
        total = len(matches)

        return Response({
            'exam': exam_q or 'all',
            'rank': rank,
            'category': category,
            'gender': gender,
            'home_state': home_state,
            'available_exams': available_exams,
            'counts': {**counts, 'total': total},
            'results': matches[:limit],
        })

    def get(self, request, *args, **kwargs):
        return self._predict(request.query_params)

    def post(self, request, *args, **kwargs):
        return self._predict(request.data)


class CollegeCorrectionReportAPIView(views.APIView):
    """Public endpoint allowing users to flag outdated college fees, intake, or details."""
    throttle_classes = [AnonRateThrottle]

    def post(self, request, slug, *args, **kwargs):
        college = get_object_or_404(College.published, slug=slug)
        serializer = CollegeCorrectionReportSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        serializer.save(college=college)
        return Response(
            {
                'message': 'Thank you. Your correction report has been queued for review.',
                'report': serializer.data,
            },
            status=status.HTTP_201_CREATED,
        )

