from django.db.models import Q
from colleges.models import College, Course, CoursePublicMapping


def resolve_college_references(college_ids) -> list:
    """
    Read-only Core adapter resolving College IDs cleanly.
    Withdrawn (non-completed) or missing colleges return explicit unavailable
    state without exposing draft slugs or broken public links.
    """
    ordered_ids = [cid for cid in college_ids if isinstance(cid, int)]
    if not ordered_ids:
        return []

    by_id = {
        c.id: c
        for c in College.objects.filter(id__in=ordered_ids).select_related('university')
    }

    results = []
    for cid in ordered_ids:
        college = by_id.get(cid)
        if not college:
            results.append({
                'id': cid,
                'name': 'Unavailable Institution',
                'slug': None,
                'city': '',
                'state': '',
                'ownership_type': '',
                'rating': None,
                'logo': None,
                'available': False,
                'status': 'missing',
                'snapshot_meta': {
                    'entity_type': 'college',
                    'entity_id': cid,
                    'verification_status': 'missing',
                    'verified_at': None,
                },
            })
        elif college.status != 'completed':
            results.append({
                'id': college.id,
                'name': college.name,
                'slug': None,
                'city': college.city,
                'state': college.state,
                'ownership_type': college.ownership_type,
                'rating': None,
                'logo': None,
                'available': False,
                'status': 'unavailable',
                'snapshot_meta': {
                    'entity_type': 'college',
                    'entity_id': college.id,
                    'verification_status': college.status or 'unavailable',
                    'verified_at': college.updated_at.isoformat() if college.updated_at else None,
                },
            })
        else:
            logo_url = ''
            try:
                if college.logo:
                    logo_url = college.logo.url
            except Exception:
                logo_url = ''
            results.append({
                'id': college.id,
                'name': college.name,
                'slug': college.slug,
                'city': college.city,
                'state': college.state,
                'ownership_type': college.ownership_type,
                'rating': float(college.rating) if college.rating is not None else None,
                'university_name': college.university.name if college.university else None,
                'logo': logo_url or None,
                'available': True,
                'status': 'published',
                'snapshot_meta': {
                    'entity_type': 'college',
                    'entity_id': college.id,
                    'verification_status': 'verified',
                    'verified_at': college.updated_at.isoformat() if college.updated_at else None,
                },
            })
    return results


def resolve_course_references(course_ids) -> list:
    ordered_ids = [cid for cid in course_ids if isinstance(cid, int)]
    if not ordered_ids:
        return []

    by_id = {
        c.id: c
        for c in Course.objects.filter(id__in=ordered_ids).select_related(
            'degree', 'specialization', 'specialization__stream'
        )
    }
    mapping_by_course_id = {}
    for mp in CoursePublicMapping.objects.filter(primary_course_id__in=ordered_ids, is_active=True).order_by('id'):
        if mp.primary_course_id not in mapping_by_course_id:
            mapping_by_course_id[mp.primary_course_id] = mp

    results = []
    for cid in ordered_ids:
        course = by_id.get(cid)
        if not course:
            results.append({
                'id': cid,
                'name': 'Unavailable Course',
                'slug': None,
                'duration_years': None,
                'available': False,
                'snapshot_meta': {
                    'entity_type': 'course',
                    'entity_id': cid,
                    'verification_status': 'missing',
                    'verified_at': None,
                },
            })
        else:
            mp = mapping_by_course_id.get(course.id)
            public_url = f"/courses/{mp.public_course_id}" if mp else f"/courses/{course.slug}"
            results.append({
                'id': course.id,
                'name': (mp.display_name_override if mp and mp.display_name_override else str(course)),
                'slug': mp.canonical_slug if mp else course.slug,
                'public_course_id': mp.public_course_id if mp else None,
                'public_url': public_url,
                'degree': course.degree.name if course.degree else None,
                'specialization': course.specialization.name if course.specialization else None,
                'stream': (
                    course.specialization.stream.name
                    if course.specialization and course.specialization.stream else None
                ),
                'duration_years': float(course.duration_years) if course.duration_years is not None else None,
                'available': True,
                'snapshot_meta': {
                    'entity_type': 'course',
                    'entity_id': course.id,
                    'verification_status': 'verified',
                    'verified_at': mp.updated_at.isoformat() if mp and mp.updated_at else None,
                },
            })
    return results


def search_core_colleges(query: str = '', limit: int = 15, include_drafts: bool = False, user=None) -> list:
    qs = College.objects.all() if include_drafts else College.published.all()
    if user is not None:
        from .scoping import scope_college_queryset
        qs = scope_college_queryset(qs, user)
    if query:
        qs = qs.filter(
            Q(name__icontains=query) | Q(city__icontains=query) | Q(state__icontains=query) | Q(slug__icontains=query)
        )
    colleges = qs.order_by('-rating', 'name')[:limit]
    return [
        {
            'id': c.id,
            'name': c.name,
            'slug': c.slug,
            'city': c.city,
            'state': c.state,
            'ownership_type': c.ownership_type,
            'status': c.status,
            'rating': float(c.rating) if c.rating is not None else None,
        }
        for c in colleges
    ]


def search_core_courses(query: str = '', limit: int = 15) -> list:
    qs = Course.objects.select_related('degree', 'specialization', 'specialization__stream')
    if query:
        qs = qs.filter(
            Q(degree__name__icontains=query)
            | Q(specialization__name__icontains=query)
            | Q(slug__icontains=query)
        )
    courses = qs.order_by('degree__name', 'specialization__name')[:limit]
    return [
        {
            'id': c.id,
            'name': str(c),
            'slug': c.slug,
            'duration_years': float(c.duration_years) if c.duration_years is not None else None,
        }
        for c in courses
    ]
