"""Explicit compatibility URL set for the disposable Phase 3A process."""

import mimetypes
from pathlib import Path

from django.conf import settings
from django.http import FileResponse, Http404
from django.urls import include, path
from rest_framework.response import Response

from cms.urls import urlpatterns as cms_patterns
from cms.views import StudioBaseAPIView
from core_v2.article_references import ArticleReferencePicker
from core_v2.seo_compatibility import CatalogLandingPage

from .urls_v2 import urlpatterns as health_patterns


SAFE_ASSET_CONTENT_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
}


def serve_v2_cms_asset(request, subpath):
    """Serve managed CMS image assets inside the private V2 media root without directory traversal."""
    if request.method not in ("GET", "HEAD"):
        raise Http404()
    assets_root = (Path(settings.MEDIA_ROOT) / "cms" / "assets").resolve()
    candidate = (assets_root / subpath).resolve()
    if not candidate.is_relative_to(assets_root) or not candidate.is_file():
        raise Http404()
    content_type = SAFE_ASSET_CONTENT_TYPES.get(candidate.suffix.lower())
    if not content_type:
        guessed, _ = mimetypes.guess_type(candidate.name)
        if not guessed or not guessed.startswith("image/"):
            raise Http404()
        content_type = guessed
    response = FileResponse(candidate.open("rb"), content_type=content_type)
    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = "private, max-age=300"
    return response


LEGACY_STUDIO_PREFIXES = (
    "studio/colleges/", "studio/courses/", "studio/corrections/", "studio/proposals/", "studio/imports/",
)
LEGACY_STUDIO_COMMANDS = {"cms-studio-seo-precompute"}


class LegacyCatalogStudioUnavailable(StudioBaseAPIView):
    def get(self, request, **kwargs):
        return Response({"code": "legacy_catalog_disabled", "message": "Use Educational Data Proposals for the V2 catalog.",
                         "catalog_studio": "/studio/catalog-v2/"}, status=410)

    post = patch = delete = get


preview_cms = [
    path(str(pattern.pattern), LegacyCatalogStudioUnavailable.as_view(), name=pattern.name)
    if str(pattern.pattern).startswith(LEGACY_STUDIO_PREFIXES) or pattern.name in LEGACY_STUDIO_COMMANDS else pattern
    for pattern in cms_patterns
]

urlpatterns = [
    *health_patterns,
    path("", include("core_v2.catalog_api")),
    path("", include("core_v2.campus_access")),
    path("", include("core_v2.studio_compatibility")),
    path("api/cms/public/seo-pages/", CatalogLandingPage.as_view()),
    path("api/cms/public/seo-pages/<slug:slug>/", CatalogLandingPage.as_view()),
    path("api/cms/studio/core-references/colleges/", ArticleReferencePicker.as_view()),
    path("api/cms/studio/core-references/courses/", ArticleReferencePicker.as_view(kind="course")),
    path("api/cms/", include(preview_cms)),
    path("v2-media/cms/assets/<path:subpath>", serve_v2_cms_asset),
]
