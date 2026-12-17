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

from .governance import AssertionEvidence, FieldAssertion, SourceDocument, SourceLocator, SourceRegistry


class VerificationStatus:
    UNVERIFIED = "UNVERIFIED"
    PENDING_VERIFICATION = "PENDING_VERIFICATION"
    VERIFIED = "VERIFIED"
    CONFLICTING = "CONFLICTING"
    OUTDATED = "OUTDATED"
    PARTIALLY_VERIFIED = "PARTIALLY_VERIFIED"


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


@transaction.atomic
def register_url_document(*, source, canonical_url, document_key=None, mime_type="text/html",
                          rights_code="citation", issued_at=None, language_code=None):
    """Register or reuse a URL-backed SourceDocument without requiring a full binary upload."""
    from .catalog_payloads import public_url

    cleaned_url = public_url(canonical_url)
    if not cleaned_url:
        raise ValidationError({"canonical_url": "Enter a valid public HTTPS source URL."})
    fingerprint = hashlib.sha256(cleaned_url.encode("utf-8")).hexdigest()
    key = document_key or f"url-{fingerprint[:16]}"
    existing = SourceDocument.objects.filter(source=source, document_key=key, content_sha256=fingerprint).first()
    if existing is not None:
        return existing
    document = SourceDocument(
        source=source,
        canonical_url=cleaned_url,
        document_key=key,
        content_sha256=fingerprint,
        fetched_at=timezone.now(),
        issued_at=issued_at,
        artifact_ref=f"url:{fingerprint[:48]}",
        mime_type=mime_type,
        language_code=language_code,
        rights_code=rights_code,
    )
    document.full_clean()
    document.save(force_insert=True)
    return document


def versions_verification_summary(versions, at=None):
    """Compute per-field and overall verification states for a sequence of RecordVersions."""
    at = at or timezone.now()
    field_statuses = {}
    overall_statuses = {}
    last_verified_at = {}
    deadlines = {}
    if not versions:
        return {
            "field_statuses": field_statuses,
            "overall_statuses": overall_statuses,
            "last_verified_at": last_verified_at,
            "deadlines": deadlines,
        }

    version_list = list(versions)
    for offset in range(0, len(version_list), 2000):
        chunk = version_list[offset:offset + 2000]
        by_id = {v.pk: v for v in chunk}
        assertions = list(FieldAssertion.objects.filter(version_id__in=by_id).values_list(
            "pk", "version_id", "field_code", "value_digest", "status", "verified_at", "review_due_at",
        ))
        assertion_ids = [row[0] for row in assertions]
        edges_by_assertion = {}
        doc_ids = set()
        for assertion_id, role, doc_id in AssertionEvidence.objects.filter(
            assertion_id__in=assertion_ids,
        ).values_list("assertion_id", "evidence_role", "locator__document_id"):
            edges_by_assertion.setdefault(assertion_id, []).append((role, doc_id))
            doc_ids.add(doc_id)

        documents = {row[0]: row[1:] for row in SourceDocument.objects.filter(pk__in=doc_ids).values_list(
            "pk", "source__status", "source__trust_scope", "source__rights_code", "source__review_due_at",
            "rights_code", "fetched_at", "artifact_ref", "content_sha256",
        )}

        by_version_field = {}
        for pk, version_id, field_code, value_digest, status, verified_at, review_due_at in assertions:
            by_version_field.setdefault(version_id, {})[field_code] = (
                pk, value_digest, status, verified_at, review_due_at,
            )

        for version_id, version in by_id.items():
            snapshot = version.typed_snapshot or {}
            kind = snapshot.get("kind")
            fields = snapshot.get("fields") or {}
            non_null = {k: v for k, v in fields.items() if v is not None}
            v_assertions = by_version_field.get(version_id, {})
            statuses = {}
            latest_verified = None

            for field_code, value in non_null.items():
                row = v_assertions.get(field_code)
                if row is None:
                    statuses[field_code] = VerificationStatus.UNVERIFIED
                    continue
                assertion_id, val_digest, a_status, v_at, a_due = row
                if val_digest != digest(value):
                    statuses[field_code] = VerificationStatus.UNVERIFIED
                    continue
                edges = edges_by_assertion.get(assertion_id, [])
                has_contradiction = any(role == "contradicts" for role, _ in edges)
                if has_contradiction:
                    statuses[field_code] = VerificationStatus.CONFLICTING
                    continue
                if a_status == "withheld":
                    statuses[field_code] = VerificationStatus.PENDING_VERIFICATION
                    continue
                if a_status == "revoked":
                    statuses[field_code] = VerificationStatus.UNVERIFIED
                    continue
                # a_status == "accepted"
                if v_at and v_at > at:
                    statuses[field_code] = VerificationStatus.PENDING_VERIFICATION
                    continue
                if a_due is not None and a_due <= at:
                    statuses[field_code] = VerificationStatus.OUTDATED
                    continue
                has_valid_support = False
                has_outdated_support = False
                for role, doc_id in edges:
                    if role != "supports":
                        continue
                    doc = documents.get(doc_id)
                    if doc is None:
                        continue
                    src_status, _, _, src_due, _, _, _, _ = doc
                    if src_status in ("suspended", "retired") or (src_due is not None and src_due <= at):
                        has_outdated_support = True
                        continue
                    try:
                        deadline = assess_authority(kind, field_code, at, *doc)
                    except ValidationError:
                        continue
                    has_valid_support = True
                    for boundary in (deadline, a_due):
                        if boundary is not None:
                            deadlines[version_id] = min(deadlines.get(version_id, boundary), boundary)
                if has_valid_support:
                    statuses[field_code] = VerificationStatus.VERIFIED
                    if v_at is not None and (latest_verified is None or v_at > latest_verified):
                        latest_verified = v_at
                elif has_outdated_support:
                    statuses[field_code] = VerificationStatus.OUTDATED
                else:
                    statuses[field_code] = VerificationStatus.UNVERIFIED

            field_statuses[version_id] = statuses
            if latest_verified is not None:
                last_verified_at[version_id] = latest_verified
            vals = set(statuses.values())
            if not vals:
                overall_statuses[version_id] = VerificationStatus.UNVERIFIED
            elif VerificationStatus.CONFLICTING in vals:
                overall_statuses[version_id] = VerificationStatus.CONFLICTING
            elif vals == {VerificationStatus.VERIFIED}:
                overall_statuses[version_id] = VerificationStatus.VERIFIED
            elif VerificationStatus.PENDING_VERIFICATION in vals:
                overall_statuses[version_id] = VerificationStatus.PENDING_VERIFICATION
            elif VerificationStatus.OUTDATED in vals and VerificationStatus.VERIFIED not in vals:
                overall_statuses[version_id] = VerificationStatus.OUTDATED
            elif VerificationStatus.VERIFIED in vals:
                overall_statuses[version_id] = VerificationStatus.PARTIALLY_VERIFIED
            else:
                overall_statuses[version_id] = VerificationStatus.UNVERIFIED

    return {
        "field_statuses": field_statuses,
        "overall_statuses": overall_statuses,
        "last_verified_at": last_verified_at,
        "deadlines": deadlines,
    }
