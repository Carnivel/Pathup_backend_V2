import time
from celery import shared_task
from celery.exceptions import Retry
from django.conf import settings
from .models import College
from .search_service import (
    get_colleges_index_uid,
    acquire_meili_write_swap_lock,
    format_college_for_search,
    get_meilisearch_client,
    rebuild_colleges_index,
    release_rebuild_lock_token,
)

@shared_task(bind=True, queue=getattr(settings, 'PATHUP_SEARCH_QUEUE', 'search_indexing'), autoretry_for=(Exception,), retry_kwargs={'max_retries': 5, 'countdown': 2})
def bulk_update_colleges_in_meilisearch(self, college_ids_list):
    """
    Asynchronously bulk push a list of college IDs to Meilisearch under the shared write/swap lock.
    """
    colleges = College.published.prefetch_related(
        'offered_courses__course__degree',
        'offered_courses__course__specialization',
        'reviews'
    ).filter(id__in=college_ids_list)

    if not colleges.exists():
        return "No colleges found for processing."

    documents = [format_college_for_search(college) for college in colleges]

    client = get_meilisearch_client()
    try:
        with acquire_meili_write_swap_lock(wait_timeout=10.0) as lock_handle:
            lock_handle.ensure_owned()
            index = client.get_index(get_colleges_index_uid())
            task = index.add_documents(documents)
            uid = task.get('taskUid') if isinstance(task, dict) else getattr(task, 'task_uid', None)
            if uid is not None:
                client.wait_for_task(uid, timeout_in_ms=8000)
        return f"Meilisearch Task {uid} synced for {len(documents)} documents."
    except Exception as exc:
        raise self.retry(exc=exc, countdown=2 ** self.request.retries)


@shared_task(bind=True, queue=getattr(settings, 'PATHUP_SEARCH_QUEUE', 'search_indexing'), autoretry_for=(Exception,), retry_kwargs={'max_retries': 5, 'countdown': 2})
def remove_college_from_meilisearch(self, college_id):
    """
    Removes a college from the index under the shared write/swap lock when unpublished/deleted.
    """
    client = get_meilisearch_client()
    try:
        with acquire_meili_write_swap_lock(wait_timeout=10.0) as lock_handle:
            lock_handle.ensure_owned()
            index = client.get_index(get_colleges_index_uid())
            task = index.delete_document(str(college_id))
            uid = task.get('taskUid') if isinstance(task, dict) else getattr(task, 'task_uid', None)
            if uid is not None:
                client.wait_for_task(uid, timeout_in_ms=8000)
    except Exception as exc:
        raise self.retry(exc=exc, countdown=2 ** self.request.retries)


@shared_task(bind=True, queue=getattr(settings, 'PATHUP_SEARCH_QUEUE', 'search_indexing'), soft_time_limit=1500, time_limit=1800)
def run_meilisearch_reindex_job(self, job_id: int, lock_token: str = ''):
    """Background temporary-index build + atomic swap job for Studio / CLI."""
    try:
        return rebuild_colleges_index(job_id, lock_token=lock_token)
    finally:
        if lock_token:
            release_rebuild_lock_token(lock_token)

import datetime
from math import log
from django_redis import get_redis_connection
from django.db.models import Count
from django.utils import timezone

@shared_task(queue=getattr(settings, 'PATHUP_SEARCH_QUEUE', 'search_indexing'))
def calculate_trending_scores():
    """
    Nightly/6-hourly task to calculate trending scores.
    Reads daily views from Redis, decays them, mixes with ratings,
    and updates the master Redis Sorted Sets.
    """
    redis_client = get_redis_connection("default")
    
    today = datetime.date.today()
    
    # 1. Fetch View Counts with Time Decay
    # We only care about colleges viewed in the last 7 days
    college_views = {} # format: {college_id_str: decayed_view_score}
    
    decay_factors = [1.0, 0.7, 0.5, 0.3, 0.2, 0.1, 0.05]
    
    keys_to_delete = []
    
    # Scan backward 8 days so we can delete the 8th day's keys
    for i in range(8):
        day = today - datetime.timedelta(days=i)
        day_str = day.isoformat()
        views_key = f"college:views:daily:{day_str}"
        
        if i >= 7:
            # Clean up old keys (older than 7 days)
            keys_to_delete.append(views_key)
            continue
            
        decay = decay_factors[i]
        
        # Pull all HASH data for this day
        # Returns dict: {b'college_id': b'view_count'}
        daily_data = redis_client.hgetall(views_key)
        
        for cid_bytes, count_bytes in daily_data.items():
            cid = cid_bytes.decode('utf-8')
            count = int(count_bytes.decode('utf-8'))
            
            decayed_score = count * decay
            if cid in college_views:
                college_views[cid] += decayed_score
            else:
                college_views[cid] = decayed_score
                
    if keys_to_delete:
        redis_client.delete(*keys_to_delete)
        
    if not college_views:
        return "No recent views found. Skipping recalculation to save DB load."
    
    # 2. Fetch Static Stats from DB (Only for active colleges)
    active_college_ids = [int(cid) for cid in college_views.keys()]
    
    active_colleges = College.published.filter(id__in=active_college_ids).annotate(
        review_count=Count('reviews')
    ).values('id', 'rating', 'review_count', 'city', 'state')
    
    # 3. Calculate Final Scores and Group into Dimensions
    pipeline = redis_client.pipeline()
    
    # We rebuild the sorted sets entirely
    pipeline.delete('rankings:trending:global')
    
    # We need to track which city/state sets we modified to clear them out before repopulating
    cities_modified = set()
    states_modified = set()
    
    # First, let's group our updates
    global_scores = {}
    city_scores = {}
    state_scores = {}
    
    for c in active_colleges:
        cid_str = str(c['id'])
        view_score = college_views.get(cid_str, 0)
        
        rating = float(c['rating'] or 0.0)
        reviews = c['review_count']
        
        # The Final Algorithm!
        # Rating (0-5) * 50 = max 250 points
        # Views carry heavy weight directly (e.g. 100 views = 3000 points)
        # Reviews scale logarithmically
        final_score = (rating * 50) + (view_score * 30) + (log(reviews + 1) * 20)
        
        # Accumulate updates
        global_scores[cid_str] = final_score
        
        if c['city']:
            city_key = f"rankings:trending:city:{c['city'].lower()}"
            cities_modified.add(city_key)
            if city_key not in city_scores: city_scores[city_key] = {}
            city_scores[city_key][cid_str] = final_score
            
        if c['state']:
            state_key = f"rankings:trending:state:{c['state'].lower()}"
            states_modified.add(state_key)
            if state_key not in state_scores: state_scores[state_key] = {}
            state_scores[state_key][cid_str] = final_score

    # Clear old dimension sets
    if cities_modified: pipeline.delete(*list(cities_modified))
    if states_modified: pipeline.delete(*list(states_modified))
    
    # 4. Write new sorted sets to Redis via pipeline
    if global_scores:
        # ZADD signature expects mapping {member: score} in redis-py 3.x+
        pipeline.zadd('rankings:trending:global', global_scores)
        
    for city_key, scores in city_scores.items():
        pipeline.zadd(city_key, scores)
        
    for state_key, scores in state_scores.items():
        pipeline.zadd(state_key, scores)
        
    pipeline.execute()
    
    return f"Trending scores updated for {len(global_scores)} colleges."

import json
from django.db.models import Avg, Count
from collections import Counter

@shared_task(queue=getattr(settings, 'PATHUP_SEARCH_QUEUE', 'search_indexing'))
def precompute_seo_aggregates():
    """
    Nightly/6-hourly task to precompute expensive SEO aggregates (cities, states, courses).
    Stores the JSON results directly in Redis so SEO API endpoints are lightning fast.
    """
    redis_client = get_redis_connection("default")
    pipeline = redis_client.pipeline()
    
    # 1. Precompute State Aggregates
    states = College.published.values('state').annotate(
        total_colleges=Count('id'),
        avg_rating=Avg('rating')
    ).filter(total_colleges__gt=0)
    
    state_list = []
    for s in states:
        state_name = s['state'].lower().strip()
        if not state_name: continue
        
        # Ownership breakdown
        ownership = list(College.published.filter(state__iexact=s['state']).values_list('ownership_type', flat=True))
        own_counts = dict(Counter(ownership))
        
        # Top 5 cities in this state
        top_cities = list(College.published.filter(state__iexact=s['state'])
                          .values('city')
                          .annotate(count=Count('id'))
                          .order_by('-count')[:5])
                          
        seo_data = {
            "state": s['state'],
            "total_colleges": s['total_colleges'],
            "avg_rating": round(float(s['avg_rating'] or 0), 1),
            "ownership_breakdown": own_counts,
            "top_cities": [c['city'] for c in top_cities if c['city']],
            "seo": {
                "meta_title": f"Top {s['total_colleges']} Colleges in {s['state']} 2026 - Fees, Rankings & Reviews",
                "meta_description": f"Explore {s['total_colleges']} top colleges in {s['state']}. Compare Government & Private colleges with rankings, courses & placements.",
                "canonical_url": f"/colleges/{s['state'].lower().replace(' ', '-')}"
            }
        }
        
        pipeline.set(f"seo:state:{state_name}", json.dumps(seo_data))
        state_list.append({"name": s['state'], "count": s['total_colleges'], "slug": s['state'].lower().replace(' ', '-')})
        
    pipeline.set("seo:state:all", json.dumps(state_list))

    # 2. Precompute City Aggregates
    cities = College.published.values('city', 'state').annotate(
        total_colleges=Count('id'),
        avg_rating=Avg('rating')
    ).filter(total_colleges__gt=0)
    
    city_list = []
    for c in cities:
        city_name = c['city'].lower().strip()
        if not city_name: continue
        
        ownership = list(College.published.filter(city__iexact=c['city']).values_list('ownership_type', flat=True))
        own_counts = dict(Counter(ownership))
        
        seo_data = {
            "city": c['city'],
            "state": c['state'],
            "total_colleges": c['total_colleges'],
            "avg_rating": round(float(c['avg_rating'] or 0), 1),
            "ownership_breakdown": own_counts,
            "seo": {
                "meta_title": f"Top {c['total_colleges']} Colleges in {c['city']} 2026 - Fees, Rankings & Reviews",
                "meta_description": f"Explore {c['total_colleges']} top colleges in {c['city']}. Compare average fees, rankings, courses & placements.",
                "canonical_url": f"/colleges/{c['city'].lower().replace(' ', '-')}"
            }
        }
        
        pipeline.set(f"seo:city:{city_name}", json.dumps(seo_data))
        city_list.append({"name": c['city'], "state": c['state'], "count": c['total_colleges'], "slug": c['city'].lower().replace(' ', '-')})
        
    pipeline.set("seo:city:all", json.dumps(city_list))

    # 3. Precompute Course Aggregates (seo:course:all + seo:course:{id|slug})
    from .models import CoursePublicMapping, CourseAlias, CollegeCourse
    course_list = []
    mappings = list(
        CoursePublicMapping.objects.filter(is_active=True)
        .select_related('primary_course__degree', 'primary_course__specialization__stream')
        .order_by('public_course_id')
    )
    for mp in mappings:
        course = mp.primary_course
        alias_ids = list(CourseAlias.objects.filter(duplicate_of=course).values_list('course_id', flat=True))
        course_ids = [course.id] + alias_ids
        offerings = list(
            CollegeCourse.objects.filter(
                course_id__in=course_ids,
                is_offered=True,
                college__status='completed',
                college__is_archived=False,
            ).select_related('college')
        )
        col_ids = {cc.college_id for cc in offerings}
        state_counts = Counter(cc.college.state for cc in offerings if cc.college.state)
        tuitions = sorted(
            float(cc.normalized_annual_tuition)
            for cc in offerings
            if cc.tuition_status == 'known' and cc.normalized_annual_tuition is not None
        )
        median_tuition = None
        if tuitions:
            mid = len(tuitions) // 2
            median_tuition = tuitions[mid] if len(tuitions) % 2 == 1 else round((tuitions[mid - 1] + tuitions[mid]) / 2, 2)
        course_name = mp.display_name_override or str(course)
        course_payload = {
            "public_course_id": mp.public_course_id,
            "slug": mp.canonical_slug,
            "name": course_name,
            "stream": mp.stream_slug,
            "total_colleges": len(col_ids),
            "avg_tuition": round(sum(tuitions) / len(tuitions), 2) if tuitions else None,
            "median_tuition": median_tuition,
            "state_breakdown": [
                {"state": st, "count": cnt, "slug": st.lower().replace(" ", "-")}
                for st, cnt in state_counts.most_common(12)
            ],
            "updated_at": mp.updated_at.isoformat() if mp.updated_at else None,
            "seo": {
                "meta_title": f"{course_name} Colleges in India 2026 - Fees, Cutoffs & Admissions",
                "meta_description": f"Compare {len(col_ids)} colleges offering {course_name} across India with verified annual fees and admissions.",
                "canonical_url": f"/courses/{mp.public_course_id}",
            },
        }
        serialized_course = json.dumps(course_payload)
        pipeline.set(f"seo:course:{mp.public_course_id}", serialized_course)
        pipeline.set(f"seo:course:{mp.canonical_slug}", serialized_course)
        course_list.append({
            "public_course_id": mp.public_course_id,
            "slug": mp.canonical_slug,
            "name": course_name,
            "stream": mp.stream_slug,
            "total_colleges": len(col_ids),
            "median_tuition": median_tuition,
            "updated_at": course_payload["updated_at"],
        })

    pipeline.set("seo:course:all", json.dumps(course_list))
    pipeline.execute()
    return f"SEO aggregates updated: {len(state_list)} states, {len(city_list)} cities, {len(course_list)} courses."
