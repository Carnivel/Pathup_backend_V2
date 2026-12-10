"""Render published CMS landing pages from the active verified catalog."""

from django.db.models import Exists, OuterRef, Q

from cms.models import SEOLandingPage
from cms.views import CMSPublicThrottle

from .catalog_api import CatalogView
from .governance import PublicCollegeProjection, PublicOfferingProjection
from .public_catalog import CatalogRead, summarize


def matching_colleges(catalog, criteria):
    colleges = catalog.rows(PublicCollegeProjection)
    criteria = criteria or {}
    if not isinstance(criteria, dict) or set(criteria) - {"state", "city", "ownership_type", "q", "stream"}:
        return colleges.none()
    for field in ("state", "city", "ownership_type"):
        if value := str(criteria.get(field) or "").strip():
            colleges = colleges.filter(**{f"payload__{field}__iexact": value})
    if query := str(criteria.get("q") or "").strip():
        colleges = colleges.filter(Q(payload__name__icontains=query) | Q(payload__city__icontains=query) |
                                   Q(payload__state__icontains=query))
    if stream := str(criteria.get("stream") or "").strip():
        offerings = catalog.rows(PublicOfferingProjection).filter(
            campus_id=OuterRef("campus_id"), payload__course__specialization__stream__name__icontains=stream,
        )
        colleges = colleges.filter(Exists(offerings))
    return colleges.order_by("payload__name", "campus_id")


class CatalogLandingPage(CatalogView):
    throttle_classes = [CMSPublicThrottle]

    def get(self, request, slug=None):
        catalog = CatalogRead(request)
        pages = SEOLandingPage.objects.filter(status="PUBLISHED").order_by("-updated_at", "pk")
        if slug is None:
            return self.output(catalog, {"results": [], "coverage": "preview_indexing_disabled"})
        page = pages.filter(slug=slug).first()
        if page is None:
            return self.output(catalog, {"code": "not_found", "message": "Landing page not found."}, status=404)
        rows = matching_colleges(catalog, page.filter_criteria)
        return self.output(catalog, {
            "slug": page.slug, "title": page.title, "h1_title": page.h1_title or page.title,
            "intro_copy": page.intro_copy, "filter_criteria": page.filter_criteria or {},
            "colleges": [summarize(row.payload) for row in rows[:30]], "total_count": rows.count(),
            "seo": {"title": page.seo_title or page.title, "description": page.seo_description or page.intro_copy[:160],
                    "canonical_path": page.canonical_path or f"/explore/{page.slug}", "noindex": True,
                    "schema_types": page.schema_types or ["ItemList"]},
            "updated_at": page.updated_at.isoformat() if page.updated_at else None,
        })
