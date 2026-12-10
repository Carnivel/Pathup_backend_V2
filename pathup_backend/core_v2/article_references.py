"""Version-bound educational cards for the disposable Studio article editor."""

from types import SimpleNamespace

from django.conf import settings
from pathup_backend.pilot import compatibility_enabled
from django.core import signing
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import DatabaseError, OperationalError
from django.db.models import Q
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from cms.scoping import scope_college_queryset
from cms.views import StudioBaseAPIView

from .catalog_api import CatalogUnavailable
from .governance import PublicCollegeProjection
from .public_catalog import CatalogRead, ReleaseChanged

SALT = "pathup.cms.catalog-card.v1"
BLOCK_KINDS = {"college_embed": "college", "college_card": "college", "course_card": "course"}


def enabled():
    return compatibility_enabled()


def rows(catalog, kind):
    return catalog.rows(PublicCollegeProjection) if kind == "college" else catalog.references("course")


def card_details(kind, payload):
    keys = ("name", "slug", "city", "state", "ownership_type", "rating") if kind == "college" else ("name", "slug")
    result = {key: payload.get(key) for key in keys}
    if kind == "course":
        result["duration_years"] = payload["duration_months"] / 12 if payload.get("duration_months") else None
    return result


def issue(catalog, kind, row):
    if not row.payload.get("canonical_path") or not row.payload.get("slug"):
        return None
    details = card_details(kind, row.payload)
    anchor = row.campus_id if kind == "college" else row.object_id
    data = {"kind": kind, "anchor": anchor, "release": catalog.key, "version": row.version_id, "details": details}
    signed = signing.dumps(data, salt=SALT, compress=True)
    return {**details, "id": None, "catalog_reference": signed, "catalog_version": row.version_id,
            "status": "verified", "available": True}


def decode(reference, kind):
    if not isinstance(reference, str) or len(reference) > 5000:
        raise DjangoValidationError("Invalid verified catalog reference.")
    try:
        data = signing.loads(reference, salt=SALT)
    except (signing.BadSignature, ValueError, TypeError):
        raise DjangoValidationError("Invalid verified catalog reference.") from None
    if data.get("kind") != kind:
        raise DjangoValidationError("The verified reference belongs to a different type of card.")
    return data


def validate_block_reference(reference, kind, legacy_id):
    if legacy_id is not None:
        raise DjangoValidationError("A verified reference cannot share a card with a legacy identifier.")
    return decode(reference, kind)["details"]["name"]


def render_cards(blocks):
    references = {}
    for block in blocks:
        if isinstance(block, dict) and block.get("catalog_reference") and (kind := BLOCK_KINDS.get(block.get("type"))):
            try:
                references[block["id"]] = (kind, decode(block["catalog_reference"], kind))
            except DjangoValidationError:
                references[block["id"]] = (kind, None)
    if not references:
        return {}
    live = {}
    if enabled():
        try:
            catalog = CatalogRead(SimpleNamespace(query_params={}, headers={}))
            for kind, key in (("college", "campus_id"), ("course", "object_id")):
                ids = {data["anchor"] for k, data in references.values() if k == kind and data}
                if ids:
                    live[kind] = dict(rows(catalog, kind).filter(**{key + "__in": ids}).values_list(key, "payload"))
            catalog.assert_current()
        except (DatabaseError, ValidationError, ReleaseChanged):
            live = {}
    results = {}
    for block_id, (kind, data) in references.items():
        current = live.get(kind, {}).get(data["anchor"]) if data else None
        if not current or not current.get("slug") or not current.get("canonical_path"):
            results[block_id] = {"name": "Verified catalog reference unavailable", "available": False, "slug": None}
            continue
        results[block_id] = {**data["details"], "slug": current["slug"], "public_url": current["canonical_path"],
                             "available": True, "catalog_version": data["version"], "catalog_release": data["release"]}
    return results


class ArticleReferencePicker(StudioBaseAPIView):
    kind = "college"

    def handle_exception(self, exc):
        return super().handle_exception(CatalogUnavailable() if isinstance(exc, OperationalError) else exc)

    def get(self, request):
        catalog = CatalogRead(request)
        candidates = rows(catalog, self.kind)
        if self.kind == "college":
            candidates = scope_college_queryset(candidates, request.user, state_field="payload__state")
        query = request.query_params.get("q", "").strip()
        if len(query) > 160:
            raise ValidationError({"q": "Enter at most 160 characters."})
        if query:
            match = Q(payload__name__icontains=query) | Q(payload__slug__icontains=query)
            if self.kind == "college":
                match |= Q(payload__city__icontains=query) | Q(payload__state__icontains=query)
            candidates = candidates.filter(match)
        ordered = candidates.order_by("payload__name", "pk")[:15]
        results = [record for row in ordered if (record := issue(catalog, self.kind, row)) is not None]
        catalog.assert_current()
        return Response({"results": results, "release": catalog.key}, headers={"Cache-Control": "private, no-store"})
