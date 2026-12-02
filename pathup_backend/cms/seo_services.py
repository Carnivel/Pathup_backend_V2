import json
from django.core.cache import cache
from django.db.models import Q
from django.utils import timezone
from django.utils.text import slugify

from colleges.models import College
from .models import EditorialArticle, NotFoundEvent, RedirectRule, SEOLandingPage, SlugRedirect, StaticPage
from .services import CMSValidationError, record_audit_log

REDIRECT_MANIFEST_CACHE_KEY = 'cms:pub:redirects:map'

RESERVED_ROUTE_SEGMENTS = {
    'colleges', 'courses', 'careers', 'exams', 'guides', 'compare',
    'fee-atlas', 'predictor', 'tools', 'studio', 'api', 'campus',
    'solutions', 'about', 'admissions', 'ambassador', 'scholarships',
    'explore', 'admin', 'login', 'preview', 'robots.txt', 'sitemap.xml',
}


def normalize_route_path(raw_path: str) -> str:
    val = (raw_path or '').strip()
    if not val:
        return ''
    if not val.startswith('/'):
        val = '/' + val
    val = val.split('?')[0].split('#')[0]
    if len(val) > 1 and val.endswith('/'):
        val = val.rstrip('/')
    return val[:255]


def invalidate_redirect_manifest():
    try:
        cache.delete(REDIRECT_MANIFEST_CACHE_KEY)
    except Exception:
        pass


def resolve_single_hop_target(source_path: str, initial_target: str, status_code: int) -> str:
    """
    Validate no self-loop or multi-hop cycle exists, and collapse any chain A -> B -> C
    directly to A -> C (single-hop).
    """
    if status_code == 410:
        return ''
    target = normalize_route_path(initial_target)
    if not target:
        raise CMSValidationError("target_path is required for 301/302 redirects.")
    if target == source_path:
        raise CMSValidationError("Redirect source and target cannot be identical.")

    visited = {source_path, target}
    current = target
    for _ in range(10):
        nxt = RedirectRule.objects.filter(source_path=current, is_active=True).first()
        if not nxt:
            break
        if nxt.status_code == 410:
            raise CMSValidationError(f"Target '{current}' is marked 410 Gone.")
        nxt_target = normalize_route_path(nxt.target_path)
        if nxt_target in visited:
            raise CMSValidationError(f"Redirect cycle detected involving '{nxt_target}'.")
        visited.add(nxt_target)
        current = nxt_target
    return current


def get_redirect_manifest() -> dict:
    try:
        cached = cache.get(REDIRECT_MANIFEST_CACHE_KEY)
        if isinstance(cached, dict) and 'rules' in cached:
            return cached
    except Exception:
        pass

    rules = {}
    for r in RedirectRule.objects.filter(is_active=True).order_by('id'):
        rules[normalize_route_path(r.source_path)] = {
            'target_path': normalize_route_path(r.target_path),
            'status_code': r.status_code,
        }

    # Include legacy SlugRedirect entries for /guides/<old_slug> if not overridden
    for sr in SlugRedirect.objects.select_related('article').all():
        src = normalize_route_path(f"/guides/{sr.old_slug}")
        if src not in rules and sr.article and sr.article.status == 'PUBLISHED':
            rules[src] = {
                'target_path': f"/guides/{sr.article.slug}",
                'status_code': 301,
            }

    # Include archived articles as 410 Gone
    for art in EditorialArticle.objects.filter(status='ARCHIVED', deleted_at__isnull=True).only('slug'):
        src = normalize_route_path(f"/guides/{art.slug}")
        if src not in rules:
            rules[src] = {'target_path': '', 'status_code': 410}

    manifest = {'rules': rules, 'generated_at': timezone.now().isoformat()}
    try:
        cache.set(REDIRECT_MANIFEST_CACHE_KEY, manifest, timeout=300)
    except Exception:
        pass
    return manifest


def resolve_public_route(raw_path: str) -> dict:
    norm = normalize_route_path(raw_path)
    if not norm:
        return {'action': 'ok', 'path': norm}
    manifest = get_redirect_manifest()
    hit = manifest['rules'].get(norm)
    if not hit:
        return {'action': 'ok', 'path': norm}
    if hit['status_code'] == 410:
        return {'action': 'gone', 'status_code': 410, 'target_path': ''}
    return {
        'action': 'redirect',
        'status_code': hit['status_code'],
        'target_path': hit['target_path'],
    }


def validate_landing_page_slug(raw_slug: str, instance_id: int | None = None) -> str:
    cleaned = slugify(raw_slug or '')[:160]
    if not cleaned:
        raise CMSValidationError("Landing page slug is required.")
    if cleaned in RESERVED_ROUTE_SEGMENTS:
        raise CMSValidationError(f"Slug '{cleaned}' is reserved and cannot be used for an SEO landing page.")
    qs = SEOLandingPage.objects.filter(slug=cleaned)
    if instance_id:
        qs = qs.exclude(pk=instance_id)
    if qs.exists():
        raise CMSValidationError(f"An SEO landing page with slug '{cleaned}' already exists.")
    return cleaned


def query_colleges_for_landing_page(filter_criteria: dict | None, limit: int = 24) -> tuple[list[dict], int]:
    """Filter College.published safely from SEOLandingPage.filter_criteria."""
    criteria = filter_criteria if isinstance(filter_criteria, dict) else {}
    qs = College.published.select_related('university').all()
    if criteria.get('state'):
        qs = qs.filter(state__iexact=str(criteria['state']).strip())
    if criteria.get('city'):
        qs = qs.filter(city__iexact=str(criteria['city']).strip())
    if criteria.get('ownership_type'):
        qs = qs.filter(ownership_type__iexact=str(criteria['ownership_type']).strip())
    if criteria.get('stream'):
        qs = qs.filter(offered_courses__course__specialization__stream__name__icontains=str(criteria['stream']).strip())
    if criteria.get('q'):
        q = str(criteria['q']).strip()
        qs = qs.filter(Q(name__icontains=q) | Q(city__icontains=q) | Q(state__icontains=q))

    qs = qs.distinct().order_by('-rating', 'name')
    total = qs.count()
    items = []
    for c in qs[:limit]:
        logo_url = ''
        try:
            if c.logo:
                logo_url = c.logo.url
        except Exception:
            logo_url = ''
        items.append({
            'id': c.id,
            'name': c.name,
            'slug': c.slug,
            'city': c.city,
            'state': c.state,
            'ownership_type': c.ownership_type,
            'rating': float(c.rating) if c.rating is not None else None,
            'nirf_rank': c.nirf_rank,
            'logo_url': logo_url or None,
        })
    return items, total


def upsert_redirect_rule(*, actor, source_path: str, target_path: str = '', status_code: int = 301, note: str = '', is_active: bool = True) -> RedirectRule:
    src = normalize_route_path(source_path)
    if not src:
        raise CMSValidationError("source_path is required.")
    if status_code not in (301, 302, 410):
        raise CMSValidationError("status_code must be 301, 302, or 410.")
    collapsed_target = resolve_single_hop_target(src, target_path, status_code)

    rule, _ = RedirectRule.objects.update_or_create(
        source_path=src,
        defaults={
            'target_path': collapsed_target,
            'status_code': status_code,
            'is_active': bool(is_active),
            'note': (note or '')[:255],
            'created_by': actor,
        },
    )
    # Collapse any existing rules that pointed to src so they point straight to collapsed_target
    if status_code != 410 and collapsed_target:
        RedirectRule.objects.filter(target_path=src, is_active=True).exclude(pk=rule.pk).update(target_path=collapsed_target)
    NotFoundEvent.objects.filter(path=src).update(resolved_redirect=rule)
    invalidate_redirect_manifest()
    record_audit_log(
        action='upsert_redirect_rule',
        actor=actor,
        reason=f"Redirect {src} -> {collapsed_target or '410'} ({status_code})",
        metadata={'rule_id': rule.id, 'source_path': src, 'target_path': collapsed_target, 'status_code': status_code},
    )
    return rule
