"""Canonical digests and evidence checks for reviewed Core V2 facts."""

import hashlib
import hmac
import json
from datetime import date, datetime, timezone as utc
from decimal import Decimal
from uuid import UUID

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from .governance import SourceDocument, SourceLocator, SourceRegistry


def canonical_value(value):
    if isinstance(value, datetime):
        if timezone.is_naive(value):
            raise ValidationError("Timestamps must include their UTC offset.")
        return value.astimezone(utc.utc).isoformat(timespec="microseconds")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return format(value.copy_abs() if value.is_zero() else value, "f")
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, dict) and all(isinstance(key, str) for key in value):
        return {key: canonical_value(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [canonical_value(item) for item in value]
    if value is None or isinstance(value, (str, bool, int)):
        return value
    raise ValidationError("Use exact JSON types and decimal strings for governed values.")


def canonical_bytes(value):
    return json.dumps(
        canonical_value(value), ensure_ascii=False, sort_keys=True,
        allow_nan=False, separators=(",", ":"),
    ).encode("utf-8")


def digest(value):
    return hashlib.sha256(canonical_bytes(value)).hexdigest()


@transaction.atomic
def register_document(*, content, expected_sha256, **metadata):
    if not isinstance(content, bytes) or not content or not metadata.get("artifact_ref"):
        raise ValidationError("Verified artifact bytes and an artifact reference are required.")
    actual = hashlib.sha256(content).hexdigest()
    if (not isinstance(expected_sha256, str) or not expected_sha256.isascii()
            or not hmac.compare_digest(actual, expected_sha256)):
        raise ValidationError("Source artifact digest mismatch.")
    document = SourceDocument(content_sha256=actual, **metadata)
    document.full_clean()
    document.save(force_insert=True)
    return document


@transaction.atomic
def approve_registry_entry(reviewer, approving_publisher, *, reason, reviewed_in_process=False, **metadata):
    from cms.models import EditorialAuditLog
    from cms.permissions import ROLE_DATA_REVIEWER, ROLE_PUBLISHER
    from .proposal import authorize, fields_for
    from .publication import CURSOR, selected_version
    from .governance import PublicationCursor
    from .services import TYPED_RECORDS, require_disposable_database

    if reviewed_in_process:
        authorize(reviewer, ROLE_DATA_REVIEWER, processes=("publisher",))
    else:
        require_disposable_database()
        authorize(reviewer, ROLE_DATA_REVIEWER)
    authorize(approving_publisher, ROLE_PUBLISHER)
    now = timezone.now()
    PublicationCursor.objects.select_for_update().get(environment=CURSOR)
    issuer = metadata.get("publisher")
    trust = metadata.get("trust_scope")
    due = metadata.get("review_due_at")
    if (reviewer.pk == approving_publisher.pk or not reason.strip()
            or issuer is None or selected_version(issuer.pk, now) is None
            or not isinstance(due, datetime) or timezone.is_naive(due) or due <= now
            or not isinstance(trust, dict) or not trust or not metadata.get("canonical_url")
            or metadata.get("source_kind") == "bootstrap_charter"):
        raise ValidationError("Source approval requires an approved issuer, two actors, scope, review date and reason.")
    for kind, fields in trust.items():
        if (kind not in TYPED_RECORDS or not isinstance(fields, list) or not fields
                or not all(isinstance(field, str) for field in fields)
                or set(fields) - (fields_for(kind).keys() | {"merge_identity", "career_link"})):
            raise ValidationError("Trust scope contains unsupported fields.")
    source = SourceRegistry(**metadata)
    source.status = "approved"
    source.full_clean()
    source.save(force_insert=True)
    EditorialAuditLog.objects.create(
        actor=approving_publisher, actor_username=approving_publisher.get_username(), action="v2_source_approved",
        target_type="core_v2", reason=reason.strip(), metadata={"source_id": source.pk,
                                                               "reviewer_id": reviewer.pk},
    )
    return source


@transaction.atomic
def register_locator(**metadata):
    coordinates = ("page", "line_no", "row_no", "column_no", "table_label", "section", "anchor")
    if not any(metadata.get(field) for field in coordinates):
        raise ValidationError("A document location is required.")
    excerpt = metadata.get("evidence_excerpt")
    if excerpt:
        document = metadata["document"]
        if document.rights_code != "citation" or document.source.rights_code != "citation":
            raise ValidationError("The source does not permit retention of an excerpt.")
        metadata["excerpt_digest"] = hashlib.sha256(excerpt.encode("utf-8")).hexdigest()
    locator = SourceLocator(**metadata)
    locator.full_clean()
    locator.save(force_insert=True)
    return locator


def assess_link(locator, kind, field, at):
    document = locator.document
    source = document.source
    return assess_authority(kind, field, at, source.status, source.trust_scope, source.rights_code,
                            source.review_due_at, document.rights_code, document.fetched_at,
                            document.artifact_ref, document.content_sha256)


def assess_authority(kind, field, at, status, scope, source_rights, due, document_rights, fetched_at, artifact, fingerprint):
    if (status != "approved"
            or not isinstance(scope, dict) or not isinstance(scope.get(kind), list)
            or field not in scope[kind]
            or "restricted" in (source_rights, document_rights)
            or (due is not None and due <= at)
            or fetched_at > at
            or not artifact or len(fingerprint) != 64):
        raise ValidationError({field: "Source authority, freshness, rights, or artifact verification is insufficient."})
    return due


def evidence_for(kind, field, value, claim, at):
    if (not isinstance(claim, dict) or claim.get("value_digest") != digest(value)
            or not isinstance(claim.get("links"), list) or not claim["links"]):
        raise ValidationError({field: "Provide evidence for this exact factual value."})
    ids = set()
    supporting = False
    edges = []
    due = []
    for edge in claim["links"]:
        if not isinstance(edge, dict):
            raise ValidationError({field: "An evidence link must be an object."})
        locate = edge.get("locator_id")
        role = edge.get("role")
        decision = edge.get("decision_ref")
        if (type(locate) is not int or locate <= 0 or locate in ids
                or role not in ("supports", "contradicts", "supersedes")
                or (decision is not None and (not isinstance(decision, str) or len(decision) > 255))
                or (role != "supports" and not decision)):
            raise ValidationError({field: "Invalid or unresolved evidence relationship."})
        locator = SourceLocator.objects.select_related("document__source").filter(pk=locate).first()
        if locator is None:
            raise ValidationError({field: "Evidence locator was not registered."})
        expires = assess_link(locator, kind, field, at)
        if expires is not None:
            due.append(expires)
        ids.add(locate)
        supporting |= role == "supports"
        edges.append((locator, role, decision))
    if not supporting:
        raise ValidationError({field: "At least one qualifying supporting source is required."})
    return edges, min(due, default=None)


def public_citation(locator):
    document = locator.document
    source = document.source
    if (document.rights_code == source.rights_code == "citation"
            and source.status == "approved"
            and (source.review_due_at is None or source.review_due_at > timezone.now())):
        return {"url": document.canonical_url, "page": locator.page, "section": locator.section,
                "table": locator.table_label, "row": locator.row_no, "column": locator.column_no,
                "anchor": locator.anchor}
    return None
