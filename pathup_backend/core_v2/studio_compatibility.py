"""Private Studio catalog workflows on the gated Phase 3A process."""

from uuid import UUID

from django.conf import settings
from django.core.exceptions import ValidationError as ModelValidationError
from django.db.models import Count, Exists, OuterRef, Q, Subquery
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.urls import path
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response

from cms.auth import CMSJWTAuthentication
from cms.models import DataProposal, UserEditorialScope
from cms.permissions import ROLE_DATA_EDITOR, ROLE_DATA_REVIEWER, ROLE_PUBLISHER, get_user_cms_roles
from cms.proposal_services import (
    _proposal_contributors,
    create_data_proposal, decide_proposal_review, publish_data_proposal, publish_owner_direct_proposal,
    reconcile_conflicted_proposal, save_draft_proposal, submit_proposal_for_review,
)
from cms.views import StudioBaseAPIView, handle_cms_errors
from pathup_backend.pilot import compatibility_enabled, principal

from .catalog_payloads import public_url
from .evidence import VerificationStatus, digest, evidence_for, versions_verification_summary
from .governance import (AssertionEvidence, CatalogPublication, CorrectionReport, FieldAssertion, ProjectionWatermark,
                         ProposalTarget, PublicationCursor, PublicationOutboxLink, PublishedRelease, RecordVersion,
                         SourceDocument, SourceLocator)
from .models import CatalogObject, IdentityBinding
from .proposal import (
    exceeds_guided_limit,
    authorize, authorize_publisher_or_owner, field_differences, fields_for,
    is_authorized_owner_direct_publisher, validate_payload,
)
from .publication import CURSOR, _normalized, _reference, historical_snapshot
from .releases import activate
from .services import TYPED_RECORDS, _normalize_name


class CatalogStudioAuthentication(CMSJWTAuthentication):
    record_activity = False


OPERATIONS = {
    "editor": {"create", "edit", "submit", "reconcile", "attach_evidence"},
    "reviewer": {"review", "review_source", "verify_field"},
    "publisher": {"publish", "owner_direct_publish", "activate", "register_source", "register_locator"},
    "prepare": {"prepare"},
    "projector": {"deliver"},
}

LABEL_FIELDS = ("display_name", "title", "label", "name", "official_title", "normalized_path", "tariff_code", "component_code")
ENTITY_FILTERS = {"campus": {"ownership_type", "state_id", "district_id", "city_id", "organization_id"},
                  "course": {"degree_id", "discipline_id"}, "discipline": {"stream_id"},
                  "offering": {"campus_id", "course_id"}, "fee_schedule": {"offering_id"},
                  "fee_component": {"schedule_id"}, "geography": {"parent_id"},
                  "public_route": {"object_id"}, "affiliation": {"campus_id"},
                  "admission_scope": {"offering_id"}, "admission_requirement": {"scope_id"},
                  "admission_window": {"scope_id"}, "intake": {"admission_scope_id"},
                  "campus_facility": {"campus_id"}, "campus_content": {"campus_id"},
                  "entity_alias": {"object_id"}, "accreditation_award": {"subject_id"},
                  "accreditation_scheme": {"scope_kind"}}
IDENTITY_FIELDS = {
    "organization": ("country_code", "normalized_name"), "campus": ("organization_id", "campus_code"),
    "course": ("degree_id", "discipline_id"), "offering": ("campus_id", "course_id", "mode_code", "delivery_variant_code"),
    "public_route": ("site", "path_hash"),
    "campus_content": ("campus_id", "locale", "content_code"),
    "campus_facility": ("campus_id", "facility_id"),
    "intake": ("admission_scope_id", "intake_type", "milestone_code"),
    "accreditation_award": ("subject_id", "scheme_id", "award_key"),
    "entity_alias": ("object_id", "alias_type", "normalized_label", "locale", "valid_from"),
    "fee_schedule": ("offering_id", "academic_year_id", "cohort_year_id", "fee_audience_id", "study_year_scope", "tariff_code"),
}
OPEN_PROPOSALS = {"DRAFT", "IN_REVIEW", "CHANGES_REQUESTED", "APPROVED", "CONFLICT"}


def entity_label(fields):
    return next((fields[field] for field in (*LABEL_FIELDS, "legal_name", "code") if fields.get(field)),
                f"{fields['start_year']}–{fields['end_year']}" if "start_year" in fields and "end_year" in fields else None)


def guided_claims(payload):
    """Resolve locator selections into the same canonical claims used by advanced clients."""
    targets = validate_payload(payload)
    if exceeds_guided_limit(targets):
        raise ValidationError("Save a maximum of five targets per proposal. Publish prerequisite records first.")
    keys = {target["object_key"]: target["kind"] for target in targets if target["action"] == "create"}
    seen = set()
    for target in targets:
        kind = target["kind"]
        values = target["fields"]
        if kind == "organization" and values.get("legal_name") and "normalized_name" in values:
            values["normalized_name"] = _normalize_name(values["legal_name"], "legal_name")
        if kind == "entity_alias" and values.get("label") and "normalized_label" in values:
            values["normalized_label"] = _normalize_name(values["label"], "label")
        schema = fields_for(target["kind"])
        for name, raw in values.items():
            field = schema[name]
            value = _normalized(field, raw)
            values[name] = value
            if value is None or not _reference(field):
                continue
            related_kind = None if field.related_model is CatalogObject else field.related_model.object_kind
            if value in keys and (not related_kind or keys[value] == related_kind):
                continue
            anchors = CatalogObject.objects.filter(public_key=value)
            if related_kind:
                anchors = anchors.filter(object_kind=related_kind)
            if not RecordVersion.objects.filter(object__in=anchors).exists():
                raise ValidationError({name: "Choose an existing governed record or include its creation in this proposal."})
        identity = IDENTITY_FIELDS.get(kind, ())
        if target["action"] == "create" and identity and all(values.get(name) for name in identity):
            key = (kind, *(values[name] for name in identity))
            filters = {f"typed_snapshot__fields__{name}": values[name] for name in identity}
            if key in seen or entity_versions(kind).filter(**filters).exists():
                raise ValidationError(f"A matching {kind.replace('_', ' ')} already exists. Choose the existing record.")
            seen.add(key)
        for name, claim in target.setdefault("claims", {}).items():
            if not isinstance(claim, dict) or set(claim) != {"locator_id"}:
                continue
            locator = claim["locator_id"]
            if type(locator) is not int or locator < 1 or name not in target["fields"]:
                raise ValidationError({name: "Choose registered evidence for the proposed value."})
            target["claims"][name] = {
                "value_digest": digest(_normalized(schema[name], target["fields"][name])),
                "links": [{"locator_id": locator, "role": "supports"}],
            }
    return payload


def page_values(params):
    try:
        limit = int(params.get("limit", 50))
        offset = int(params.get("offset", 0))
    except (ValueError, TypeError):
        raise ValidationError("Enter valid pagination values.") from None
    if not 1 <= limit <= 100 or not 0 <= offset <= 100000:
        raise ValidationError("Choose a page size between 1 and 100 and a valid offset.")
    return limit, offset


def entity_versions(kind):
    latest = RecordVersion.objects.filter(object_id=OuterRef("object_id")).order_by("-version_no")
    return RecordVersion.objects.filter(object__object_kind=kind, pk=Subquery(latest.values("pk")[:1]))

def catalog_labels(keys):
    latest = RecordVersion.objects.filter(object_id=OuterRef("object_id")).order_by("-version_no")
    references = RecordVersion.objects.filter(object__public_key__in=keys, pk=Subquery(latest.values("pk")[:1]))
    return {str(key): entity_label(snapshot["fields"]) for key, snapshot in
            references.values_list("object__public_key", "typed_snapshot")}


def entities(params):
    kind = params.get("kind")
    if kind not in TYPED_RECORDS:
        raise ValidationError({"kind": "Choose a supported catalog entity type."})
    versions = entity_versions(kind)
    if raw_key := params.get("key"):
        try:
            versions = versions.filter(object__public_key=UUID(raw_key))
        except ValueError:
            raise ValidationError({"key": "Choose a valid catalog identity."}) from None
    elif params.get("include_withdrawn") != "1":
        versions = versions.exclude(action="withdraw")
    if legacy := params.get("legacy_id"):
        namespace = {"campus": "legacy:college", "course": "legacy:course"}.get(kind)
        if not namespace or not legacy.isascii() or not legacy.isdecimal() or len(legacy) > 20:
            raise ValidationError("Choose a supported legacy record identifier.")
        binding = IdentityBinding.objects.filter(namespace=namespace, external_key=legacy, status="mapped")
        versions = versions.filter(object_id__in=binding.values("object_id"))
    for field in ENTITY_FILTERS.get(kind, ()):
        if value := params.get(field):
            versions = versions.filter(**{f"typed_snapshot__fields__{field}": value})
    if kind == "geography" and (subtype := params.get("geography_kind")):
        versions = versions.filter(typed_snapshot__fields__kind=subtype)
    if kind == "course" and (stream := params.get("stream_id")):
        keys = entity_versions("discipline").filter(typed_snapshot__fields__stream_id=stream).values_list("object__public_key", flat=True)
        versions = versions.filter(typed_snapshot__fields__discipline_id__in=[str(key) for key in keys])
    if query := params.get("q", "").strip()[:160]:
        match = Q()
        for field in (*LABEL_FIELDS, "legal_name", "campus_code", "code"):
            match |= Q(**{f"typed_snapshot__fields__{field}__icontains": query})
        versions = versions.filter(match)
    directory = kind in {"campus", "course", "offering", "organization"}
    pending = ProposalTarget.objects.filter(proposal__target_type="core_v2", proposal__status__in=OPEN_PROPOSALS)
    if directory:
        versions = versions.annotate(has_pending=Exists(pending.filter(object_key=OuterRef("object__public_key"))))
        if params.get("pending") == "1":
            versions = versions.filter(has_pending=True)
        elif params.get("pending") == "0":
            versions = versions.filter(has_pending=False)
    limit, offset = page_values(params)
    rows = list(versions.select_related("object").order_by("object_id")[offset:offset + limit])
    reference_fields = [name for name, field in fields_for(kind).items() if _reference(field)]
    keys = {row.typed_snapshot["fields"].get(name) for row in rows for name in reference_fields}
    labels = catalog_labels(keys - {None})
    offering_counts = {}
    if kind in {"campus", "course"}:
        field = f"typed_snapshot__fields__{kind}_id"
        offerings = entity_versions("offering").exclude(action="withdraw").filter(
            **{field + "__in": [str(row.object.public_key) for row in rows]})
        offering_counts = dict(offerings.order_by().values_list(field).annotate(count=Count("pk")))
    result = {"count": versions.count(), "results": [
        {"id": row.object_id, "public_key": row.object.public_key, "state": row.object.state,
         "latest": row.pk, "fields": row.typed_snapshot["fields"], "updated_at": row.effective_from,
         "reference_labels": {name: labels.get(row.typed_snapshot["fields"].get(name)) for name in reference_fields},
         "has_pending": row.has_pending if directory else None,
         "offering_count": offering_counts.get(str(row.object.public_key), 0) if kind in {"campus", "course"} else None,
         "action": row.action}
        for row in rows
    ]}
    if directory:
        result["with_pending"] = versions.filter(has_pending=True).count()
    return result


class CatalogStudio(StudioBaseAPIView):
    authentication_classes = (CatalogStudioAuthentication,)

    def initial(self, request, *args, **kwargs):
        if not compatibility_enabled():
            raise Http404
        super().initial(request, *args, **kwargs)
        if (not get_user_cms_roles(request.user) & {ROLE_DATA_EDITOR, ROLE_DATA_REVIEWER, ROLE_PUBLISHER}
                or not UserEditorialScope.objects.filter(user=request.user, all_states=True).exists()):
            raise PermissionDenied("Catalog governance requires an explicitly scoped CMS data role.")

    def handle_exception(self, exc):
        if isinstance(exc, ModelValidationError):
            exc = ValidationError(exc.message_dict if hasattr(exc, "message_dict") else exc.messages)
        return super().handle_exception(exc)

    def finalize_response(self, request, response, *args, **kwargs):
        result = super().finalize_response(request, response, *args, **kwargs)
        role = getattr(settings, "PATHUP_PHASE3A_WEB_ROLE", None)
        if role in OPERATIONS and result.status_code < 300:
            from django.db import connection
            with connection.cursor() as cursor:
                cursor.execute("SELECT CURRENT_USER()")
                expected = (principal(role, settings.PILOT_REHEARSAL) if getattr(settings, "PATHUP_PRIVATE_PILOT", False)
                            else f"pathup_v3a_web_{role}")
                if cursor.fetchone()[0].split("@", 1)[0] != expected:
                    raise PermissionDenied("The database process identity is invalid.")
            result["X-PathUp-Process-Role"] = role
        return result

    def get(self, request, proposal_id=None):
        resource = request.query_params.get("resource")
        if resource == "publication_status" and proposal_id is None:
            authorize_publisher_or_owner(request.user, processes=("projector",))
            return self.publication_status(request)
        if getattr(settings, "PATHUP_PHASE3A_WEB_ROLE", None) not in (None, "editor"):
            raise PermissionDenied("Read this governance workspace through its editor process.")
        capabilities = self.capabilities(request.user)
        if proposal_id:
            proposal = get_object_or_404(self.proposals(), pk=proposal_id)
            payload = self.proposal_summary(proposal)
            if request.user.pk in _proposal_contributors(proposal) or request.user.pk == proposal.submitted_by_id:
                capabilities["review"] = False
            publication = CatalogPublication.objects.filter(proposal_id=proposal.pk).values(
                "commit_position", "committed_at").first()
            differences = field_differences(proposal)
            relation_keys = set()
            proposed_labels = {}
            base_snapshot = proposal.base_snapshot or {}
            for target in proposal.proposed_payload["targets"]:
                schema = fields_for(target["kind"])
                proposed_labels[target["object_key"]] = entity_label(target["fields"])
                if target["action"] != "create":
                    relation_keys.add(target["object_key"])
                base_fields = base_snapshot.get(target["object_key"], {}).get("fields", {})
                for name, value in base_fields.items():
                    if name in schema and _reference(schema[name]):
                        try:
                            relation_keys.add(str(UUID(value)))
                        except (ValueError, TypeError, AttributeError):
                            continue
                for name, difference in differences[target["object_key"]].items():
                    if not _reference(schema[name]):
                        continue
                    for value in difference.values():
                        try:
                            relation_keys.add(str(UUID(value)))
                        except (ValueError, TypeError, AttributeError):
                            continue
            labels = catalog_labels(relation_keys)
            labels.update({key: value for key, value in proposed_labels.items() if value})
            return Response({**payload, "payload": proposal.proposed_payload, "differences": differences,
                             "base_snapshot": base_snapshot,
                             "reference_labels": labels,
                             "conflict": proposal.conflict_context, "payload_hash": proposal.payload_hash,
                             "capabilities": capabilities, "publication": publication})
        if resource == "capabilities":
            return Response(capabilities)
        if resource == "types":
            return Response({"results": {kind: sorted(fields_for(kind)) for kind in TYPED_RECORDS}})
        if resource == "entities":
            return Response(entities(request.query_params))
        if resource == "dashboard_summary":
            return Response(self.dashboard_summary(request.query_params))
        if resource == "verification_queue":
            return Response(self.verification_queue(request.query_params))
        if resource == "versions":
            key = request.query_params.get("key", "")
            try:
                key = UUID(key)
            except ValueError:
                raise ValidationError({"key": "Enter the catalog UUID."}) from None
            rows = RecordVersion.objects.filter(object__public_key=key).order_by("-version_no")
            if version_id := request.query_params.get("version_id"):
                if not version_id.isdigit():
                    raise ValidationError({"version_id": "Enter a version number."})
                version = get_object_or_404(rows, pk=version_id)
                edges = AssertionEvidence.objects.filter(assertion__version=version).values(
                    "assertion__field_code", "locator_id", "evidence_role")
                return Response({**historical_snapshot(version), "evidence": list(edges)})
            return Response({"results": list(rows.values("id", "version_no", "action", "publication_id", "effective_from")[:50])})
        if resource == "locators":
            rows = SourceLocator.objects.select_related("document__source").order_by("-pk")
            if query := request.query_params.get("q", "").strip():
                rows = rows.filter(Q(document__document_key__icontains=query[:100]) |
                                   Q(document__source__source_code__icontains=query[:100]) |
                                   Q(locator_key__icontains=query[:100]))
            if ids := request.query_params.get("ids"):
                try:
                    keys = [int(key) for key in ids.split(",")[:100]]
                except ValueError:
                    raise ValidationError("Choose valid source locators.") from None
                rows = rows.filter(pk__in=keys)
            limit, offset = page_values(request.query_params)
            return Response({"results": [{
                "id": row.pk, "document_key": row.document.document_key,
                "url": public_url(row.document.canonical_url),
                "source": row.document.source.source_code, "source_status": row.document.source.status,
                "issued_at": row.document.issued_at, "source_review_due_at": row.document.source.review_due_at,
                "content_sha256": row.document.content_sha256, "page": row.page, "section": row.section,
                "table": row.table_label, "row": row.row_no, "column": row.column_no,
                "rights": row.document.rights_code, "locator": row.locator_key,
            } for row in rows[offset:offset + limit]], "count": rows.count()})
        if resource == "documents":
            rows = SourceDocument.objects.filter(source__status="approved", artifact_ref__isnull=False).exclude(
                rights_code="restricted").order_by("-fetched_at", "-pk")
            if query := request.query_params.get("q", "").strip():
                rows = rows.filter(document_key__icontains=query[:100])
            limit, offset = page_values(request.query_params)
            return Response({"results": list(rows.values("id", "document_key", "issued_at", "content_sha256")
                                             [offset:offset + limit]), "count": rows.count()})
        if resource == "corrections":
            rows = CorrectionReport.objects.filter(status__in=["pending", "in_review"]).order_by("-created_at", "-pk")
            return Response({"results": list(rows.values("id", "campus_id", "field_name", "suggested_value", "status",
                                                        "source_url", "notes")[:50])})
        if resource == "publications":
            rows = CatalogPublication.objects.order_by("-commit_position")
            return Response({"results": list(rows.values("id", "proposal_id", "commit_position", "committed_at",
                                                        "change_reason", "reverts_publication_id")[:50])})
        if resource == "releases":
            rows = PublishedRelease.objects.order_by("-commit_position", "-pk")
            return Response({"results": list(rows.values("release_key", "commit_position", "activated_at",
                                                        "valid_until", "invalidated_at")[:30])})
        params = request.query_params
        proposals = self.proposals()
        if query := params.get("q", "").strip():
            proposals = proposals.filter(title__icontains=query[:160])
        if key := params.get("object_key"):
            try:
                key = UUID(key)
            except ValueError:
                raise ValidationError("Choose a valid catalog identity.") from None
            proposals = proposals.filter(pk__in=ProposalTarget.objects.filter(object_key=key).values("proposal_id"))
        counts = {row["status"]: row["count"] for row in proposals.order_by().values("status").annotate(count=Count("pk"))}
        if status := params.get("status"):
            if status not in dict(DataProposal.STATUS_CHOICES):
                raise ValidationError("Choose a supported proposal status.")
            proposals = proposals.filter(status=status)
        limit, offset = page_values(params)
        return Response({"results": [self.proposal_summary(proposal)
                                    for proposal in proposals.order_by("-updated_at", "-pk")[offset:offset + limit]],
                         "count": proposals.count(), "counts": counts, "capabilities": capabilities})

    @staticmethod
    def proposals():
        return DataProposal.objects.filter(target_type="core_v2").select_related("created_by", "submitted_by", "reviewed_by")

    @classmethod
    def dashboard_summary(cls, params):
        from cms.scoping import DEFAULT_KEY_REGIONS

        region_filter = (params.get("region") or "").strip()
        campus_versions = list(entity_versions("campus").exclude(action="withdraw").select_related("object"))
        course_versions = list(entity_versions("course").exclude(action="withdraw").select_related("object"))
        offering_versions = list(entity_versions("offering").exclude(action="withdraw").select_related("object"))
        fee_versions = list(entity_versions("fee_schedule").exclude(action="withdraw"))
        affiliation_versions = list(entity_versions("affiliation").exclude(action="withdraw"))
        accred_versions = list(entity_versions("accreditation_award").exclude(action="withdraw"))

        state_keys = {
            (row.typed_snapshot or {}).get("fields", {}).get("state_id")
            for row in campus_versions
        } - {None}
        state_labels = catalog_labels(state_keys) if state_keys else {}

        campus_by_key = {}
        for row in campus_versions:
            fields = (row.typed_snapshot or {}).get("fields") or {}
            key = str(row.object.public_key)
            state_name = (state_labels.get(fields.get("state_id")) or "").strip()
            campus_by_key[key] = {
                "object_id": row.object_id,
                "name": fields.get("display_name") or key,
                "state": state_name,
                "website_url": fields.get("website_url"),
            }

        affiliated_campuses = {
            (row.typed_snapshot or {}).get("fields", {}).get("campus_id")
            for row in affiliation_versions
            if (row.typed_snapshot or {}).get("fields", {}).get("scope_kind") == "campus"
        }
        accredited_subjects = {
            (row.typed_snapshot or {}).get("fields", {}).get("subject_id")
            for row in accred_versions
            if (row.typed_snapshot or {}).get("fields", {}).get("award_status") == "active"
        }
        fee_offerings = {
            (row.typed_snapshot or {}).get("fields", {}).get("offering_id")
            for row in fee_versions
        }

        active_offerings = []
        offerings_by_campus = {}
        for row in offering_versions:
            fields = (row.typed_snapshot or {}).get("fields") or {}
            if fields.get("offering_status") != "active":
                continue
            key = str(row.object.public_key)
            campus_key = fields.get("campus_id")
            if campus_key not in campus_by_key:
                continue
            active_offerings.append((key, campus_key, fields.get("course_id")))
            offerings_by_campus[campus_key] = offerings_by_campus.get(campus_key, 0) + 1

        if region_filter:
            scoped_campuses = {
                k: v for k, v in campus_by_key.items()
                if v["state"].lower() == region_filter.lower()
            }
        else:
            scoped_campuses = campus_by_key

        scoped_offerings = [o for o in active_offerings if o[1] in scoped_campuses]
        committed_colleges = len(scoped_campuses)
        committed_offerings = len(scoped_offerings)
        committed_offerings_with_fees = sum(1 for o_key, _, _ in scoped_offerings if o_key in fee_offerings)
        committed_courses = (
            len({c_id for _, _, c_id in scoped_offerings if c_id})
            if region_filter else len(course_versions)
        )

        if committed_colleges > 0:
            with_web = sum(1 for v in scoped_campuses.values() if v.get("website_url"))
            with_univ = sum(1 for k in scoped_campuses if k in affiliated_campuses)
            with_courses = sum(1 for k in scoped_campuses if offerings_by_campus.get(k, 0) > 0)
            with_accred = sum(1 for k in scoped_campuses if k in accredited_subjects)
            college_cov = round(((with_web + with_univ + with_courses + with_accred) / (4 * committed_colleges)) * 100)
        else:
            college_cov = 0
        course_cov = round((committed_offerings_with_fees / committed_offerings) * 100) if committed_offerings > 0 else 0

        region_rows = []
        target_regions = [region_filter] if region_filter else DEFAULT_KEY_REGIONS
        for reg in target_regions:
            reg_campuses = {k: v for k, v in campus_by_key.items() if v["state"].lower() == reg.lower()}
            r_col_cnt = len(reg_campuses)
            r_course_cnt = sum(offerings_by_campus.get(k, 0) for k in reg_campuses)
            if r_col_cnt > 0:
                rw = sum(1 for v in reg_campuses.values() if v.get("website_url"))
                ru = sum(1 for k in reg_campuses if k in affiliated_campuses)
                rc = sum(1 for k in reg_campuses if offerings_by_campus.get(k, 0) > 0)
                r_cov = round(((rw + ru + rc) / (3 * r_col_cnt)) * 100)
            else:
                r_cov = 0
            region_rows.append({"region": reg, "colleges": r_col_cnt, "courses": r_course_cnt, "coverage": r_cov})

        open_qs = cls.proposals().filter(status__in=OPEN_PROPOSALS)
        status_counts = {
            row["status"]: row["count"]
            for row in open_qs.order_by().values("status").annotate(count=Count("pk"))
        }
        pending_statuses = (DataProposal.STATUS_IN_REVIEW, DataProposal.STATUS_APPROVED, DataProposal.STATUS_CONFLICT)
        pending_proposals_count = sum(status_counts.get(st, 0) for st in pending_statuses)
        pending_proposals = list(open_qs.filter(status__in=pending_statuses).order_by("-updated_at")[:10])

        draft_colleges = 0
        draft_courses = 0
        draft_offerings = 0
        for prop in open_qs.order_by("-updated_at")[:200]:
            for target in (prop.proposed_payload or {}).get("targets", []):
                if target.get("action") != "create":
                    continue
                kind = target.get("kind")
                if kind == "campus":
                    draft_colleges += 1
                elif kind == "course":
                    draft_courses += 1
                elif kind == "offering":
                    draft_offerings += 1

        corr_qs = CorrectionReport.objects.filter(status__in=["pending", "in_review"])
        pending_corrections_count = corr_qs.count()
        pending_corrections = list(corr_qs.order_by("-created_at")[:10])
        campus_name_by_id = {v["object_id"]: v["name"] for v in campus_by_key.values()}

        review_queue = []
        for prop in pending_proposals:
            submitter = (
                prop.submitted_by.username if prop.submitted_by_id
                else (prop.created_by.username if prop.created_by_id else "editor")
            )
            review_queue.append({
                "id": f"proposal-{prop.pk}",
                "item_id": prop.pk,
                "title": prop.title,
                "type": f"Data ({prop.status})",
                "submitted_by": submitter,
                "created_at": (prop.submitted_at or prop.updated_at).isoformat(),
                "href": f"/studio/catalog-v2/{prop.pk}",
            })
        for cr in pending_corrections:
            review_queue.append({
                "id": f"correction-{cr.pk}",
                "item_id": cr.pk,
                "title": f"{campus_name_by_id.get(cr.campus_id, 'Campus')} ({cr.field_name})",
                "type": "Correction",
                "submitted_by": cr.reporter_email or "Public Report",
                "created_at": cr.created_at.isoformat(),
                "href": "/studio/verification",
            })
        review_queue.sort(key=lambda r: r["created_at"], reverse=True)

        latest_pub = CatalogPublication.objects.order_by("-commit_position").values_list("commit_position", flat=True).first()
        latest_active = (
            PublishedRelease.objects.filter(activated_at__isnull=False, invalidated_at__isnull=True)
            .order_by("-commit_position")
            .values_list("commit_position", flat=True)
            .first()
        )
        pending_release_activation = bool(latest_pub and (latest_active is None or latest_pub > latest_active))

        return {
            "kpis": {
                "committed_colleges": committed_colleges,
                "draft_colleges": draft_colleges,
                "committed_courses": committed_courses,
                "draft_courses": draft_courses,
                "committed_offerings": committed_offerings,
                "draft_offerings": draft_offerings,
                "offerings_with_fees": committed_offerings_with_fees,
                "pending_proposals": pending_proposals_count,
                "draft_proposals": status_counts.get(DataProposal.STATUS_DRAFT, 0) + status_counts.get(DataProposal.STATUS_CHANGES_REQUESTED, 0),
                "pending_corrections": pending_corrections_count,
            },
            "coverage": {
                "colleges_percent": college_cov,
                "courses_percent": course_cov,
            },
            "region_breakdown": region_rows,
            "review_queue": review_queue[:8],
            "pending_release_activation": pending_release_activation,
        }

    @staticmethod
    def capabilities(actor):
        roles = get_user_cms_roles(actor)
        result = {}
        for action, role, setting in (
            ("edit", ROLE_DATA_EDITOR, "PATHUP_PILOT_CURATOR"),
            ("review", ROLE_DATA_REVIEWER, "PATHUP_PILOT_INDEPENDENT_REVIEWER"),
            ("publish", ROLE_PUBLISHER, "PATHUP_PILOT_PUBLISHER"),
        ):
            result[action] = role in roles and (not getattr(settings, "PATHUP_PRIVATE_PILOT", False) or settings.PILOT_REHEARSAL
                                               or actor.get_username() == getattr(settings, setting, None))
        result["owner_direct_publish"] = is_authorized_owner_direct_publisher(actor)
        result["advanced"] = any(result.values())
        return result

    @staticmethod
    def proposal_summary(proposal):
        targets = [{"kind": row.get("kind"), "action": row.get("action"), "object_key": row.get("object_key"),
                    "label": next((row.get("fields", {}).get(field) for field in LABEL_FIELDS
                                   if row.get("fields", {}).get(field)), None),
                    "fields": len(row.get("fields", {})), "claims": len(row.get("claims", {}))}
                   for row in proposal.proposed_payload.get("targets", [])]
        return {"id": proposal.pk, "title": proposal.title, "status": proposal.status,
                "review_note": proposal.review_note, "summary_note": proposal.summary_note,
                "parent_id": proposal.parent_proposal_id, "origin": proposal.source_type, "targets": targets,
                "created_by": proposal.created_by.get_username() if proposal.created_by_id else None,
                "reviewer": proposal.reviewed_by.get_username() if proposal.reviewed_by_id else None,
                "created_at": proposal.created_at, "updated_at": proposal.updated_at,
                "submitted_at": proposal.submitted_at, "reviewed_at": proposal.reviewed_at,
                "published_at": proposal.published_at}

    @handle_cms_errors
    def post(self, request, proposal_id=None):
        body = request.data
        if not isinstance(body, dict):
            raise ValidationError("Submit an object.")
        operation = body.get("operation")
        web_role = getattr(settings, "PATHUP_PHASE3A_WEB_ROLE", None)
        if web_role and (not isinstance(operation, str) or operation not in OPERATIONS.get(web_role, ())):
            raise PermissionDenied("This operation requires its designated process.")
        payload = body.get("payload")
        if operation in ("create", "edit", "reconcile") and body.get("guided") is True:
            authorize(request.user, ROLE_DATA_EDITOR)
            payload = guided_claims(payload)
        if proposal_id is None:
            if operation == "register_locator":
                from .studio_sources import create_locator
                return create_locator(request.user, body.get("locator"))
            if operation in ("review_source", "register_source"):
                from .studio_sources import register_source
                return register_source(request.user, operation, body)
            if operation in ("attach_evidence", "verify_field"):
                return self.evidence_operation(request, operation, body)
            if operation in ("prepare", "deliver"):
                return self.projection_operation(request, operation, body)
            if operation == "activate":
                authorize_publisher_or_owner(request.user)
                try:
                    release_key = UUID(str(body.get("release_key", "")))
                except ValueError:
                    raise ValidationError({"release_key": "Enter an existing sealed release identifier."}) from None
                try:
                    release = activate(request.user, release_key)
                except PublishedRelease.DoesNotExist:
                    raise Http404 from None
                return Response({"release": str(release.release_key), "position": release.commit_position})
            if operation != "create":
                raise ValidationError("Choose a supported proposal operation.")
            proposal = create_data_proposal(target_type="core_v2", action="update", actor=request.user,
                                            title=body.get("title", ""), proposed_payload=payload,
                                            summary_note=body.get("summary_note", ""))
            return Response(self.proposal_summary(proposal), status=201)

        current = get_object_or_404(DataProposal, pk=proposal_id, target_type="core_v2")
        if operation == "submit":
            if body.get("guided") is True and current.status == DataProposal.STATUS_DRAFT:
                authorize(request.user, ROLE_DATA_EDITOR)
                from .publication import preview_evidence
                preview_evidence(current)
            proposal = submit_proposal_for_review(proposal_id, request.user)
        elif operation == "edit":
            proposal = save_draft_proposal(
                proposal_id,
                request.user,
                title=body.get("title"),
                summary_note=body.get("summary_note"),
                proposed_payload=payload,
                expected_digest=body.get("payload_hash"),
            )
        elif operation == "review":
            proposal, _ = decide_proposal_review(proposal_id, request.user, decision=body.get("decision"),
                                                  review_note=body.get("review_note", ""))
        elif operation == "reconcile":
            proposal = reconcile_conflicted_proposal(
                proposal_id,
                request.user,
                resolved_payload=payload,
                title=body.get("title"),
                summary_note=body.get("summary_note"),
                expected_digest=body.get("payload_hash"),
            )
        elif operation == "publish":
            result = publish_data_proposal(proposal_id, request.user, idempotency_key=body.get("idempotency_key"),
                                           expected_digest=body.get("payload_hash"))
            return Response(result, status=409 if result["status"] == "CONFLICT" else 200)
        elif operation == "owner_direct_publish":
            result = publish_owner_direct_proposal(
                proposal_id, request.user,
                idempotency_key=body.get("idempotency_key"),
                expected_digest=body.get("payload_hash"),
                override_reason=body.get("override_reason", ""),
            )
            return Response(result, status=409 if result["status"] == "CONFLICT" else 200)
        else:
            raise ValidationError("Choose a supported proposal operation.")
        return Response(self.proposal_summary(proposal))

    @staticmethod
    def publication_status(request):
        cursor = PublicationCursor.objects.select_related("active_release").filter(environment=CURSOR).first()
        rows = PublicationOutboxLink.objects.filter(consumer="projection").select_related(
            "event", "release", "publication").order_by("-publication__commit_position")
        if raw := request.query_params.get("position"):
            if not raw.isascii() or not raw.isdecimal() or len(raw) > 18:
                raise ValidationError("Choose a publication position.")
            rows = rows.filter(publication__commit_position=int(raw))
        links = list(rows[:50])
        watermarks = {(row.release_id, row.consumer): row.last_position for row in
                      ProjectionWatermark.objects.filter(release_id__in=[row.release_id for row in links if row.release_id])}
        now = timezone.now()
        results = []
        for link in links:
            release, event, position = link.release, link.event, link.publication.commit_position
            delivered = bool(release and watermarks.get((release.pk, "projection")) == position)
            valid = bool(release and release.selection_at <= now
                         and (not release.valid_until or release.valid_until > now)
                         and (not release.invalidated_at or release.invalidated_at > now))
            active = bool(valid and cursor and cursor.active_release_id == link.release_id and release.activated_at)
            results.append({
                "position": position, "proposal_id": link.publication.proposal_id,
                "committed_at": link.publication.committed_at, "delivery": event.status,
                "error": event.last_error, "release_key": release.release_key if release else None,
                "prepared_at": release.created_at if release else None,
                "activated_at": release.activated_at if release else None, "active": active, "delivered": delivered,
                "can_activate": bool(valid and delivered and cursor and position == cursor.last_position
                                     and watermarks.get((release.pk, "sql")) == position),
            })
        return Response({"results": results})

    @staticmethod
    def projection_operation(request, operation, body):
        from cms.models import DeliveryOutboxEvent
        from .delivery import deliver
        from .generation_effects import sync_generation
        from .shadow_publication import prepare_for_event

        authorize_publisher_or_owner(request.user, processes=("prepare",) if operation == "prepare" else ("projector",))
        position = body.get("position")
        if type(position) is not int or position < 1:
            raise ValidationError("Choose a committed publication position.")
        links = PublicationOutboxLink.objects.filter(consumer="projection")
        if operation == "prepare":
            link = get_object_or_404(links, publication__commit_position=position)
            prepared = prepare_for_event(link.event_id, request.user)
            return Response({"position": position, "release": str(prepared.release.release_key), "replay": prepared.replay})
        if not links.filter(publication__commit_position=position, release__isnull=False).exists():
            raise ValidationError("Prepare the target release before delivering it.")
        pending = links.filter(publication__commit_position__lte=position).exclude(
            event__status=DeliveryOutboxEvent.STATUS_SUCCEEDED,
        ).order_by("publication__commit_position")
        for event_id in pending.values_list("event_id", flat=True)[:50]:
            outcome = deliver(event_id, apply_generation=sync_generation, initiated_by=request.user,
                              replay_dead_letter=body.get("retry") is True)
            if not outcome["succeeded"]:
                return Response({"position": position, "outcome": outcome["outcome"]}, status=409)
        return Response({"position": position, "complete": not pending.exists()})

    @staticmethod
    def verification_queue(params):
        kind = params.get("kind") or "campus"
        if kind not in TYPED_RECORDS:
            raise ValidationError({"kind": "Choose a supported catalog entity type."})
        status_filter = params.get("status")
        q = (params.get("q") or "").strip().lower()
        state_filter = (params.get("state") or "").strip()
        academic_year_filter = (params.get("academic_year") or "").strip()
        last_verified_before = (params.get("last_verified_before") or "").strip()

        versions = list(entity_versions(kind).exclude(action="withdraw").select_related("object").order_by("-pk")[:500])
        summary = versions_verification_summary(versions)
        rows = []
        for version in versions:
            fields = (version.typed_snapshot or {}).get("fields") or {}
            label = entity_label(fields) or str(version.object.public_key)
            if q and q not in label.lower() and q not in str(version.object.public_key).lower():
                continue
            if state_filter and str(fields.get("state_id") or "") != state_filter:
                continue
            if academic_year_filter and str(fields.get("academic_year_id") or "") != academic_year_filter:
                continue
            v_status = summary["overall_statuses"].get(version.pk, VerificationStatus.UNVERIFIED)
            f_statuses = summary["field_statuses"].get(version.pk, {})
            missing_fields = [f for f, st in f_statuses.items() if st != VerificationStatus.VERIFIED]
            last_v = summary["last_verified_at"].get(version.pk)
            if last_verified_before and last_v and last_v.isoformat() > last_verified_before:
                continue
            if status_filter:
                if status_filter == "missing_evidence" and not missing_fields:
                    continue
                elif status_filter != "missing_evidence" and v_status != status_filter:
                    continue
            rows.append({
                "version_id": version.pk,
                "object_key": str(version.object.public_key),
                "kind": kind,
                "label": label,
                "verification_status": v_status,
                "field_statuses": f_statuses,
                "missing_evidence_fields": missing_fields,
                "last_verified_at": last_v.isoformat() if last_v else None,
            })
        limit, offset = page_values(params)
        return {"count": len(rows), "results": rows[offset:offset + limit]}

    @staticmethod
    def evidence_operation(request, operation, body):
        from django.db import transaction
        from cms.models import EditorialAuditLog

        if operation == "verify_field":
            authorize(request.user, ROLE_DATA_REVIEWER)
        else:
            authorize(request.user, ROLE_DATA_EDITOR)

        version_id = body.get("version_id")
        field_code = body.get("field_code")
        locator_id = body.get("locator_id")
        role = body.get("role") or "supports"
        decision_ref = body.get("decision_ref")
        note = (body.get("note") or "").strip()

        if type(version_id) is not int or version_id < 1 or not isinstance(field_code, str) or not field_code:
            raise ValidationError("Choose a valid record version and field.")
        if type(locator_id) is not int or locator_id < 1:
            raise ValidationError({"locator_id": "Choose a registered source locator."})
        if role not in ("supports", "contradicts", "supersedes"):
            raise ValidationError({"role": "Choose a valid evidence role."})

        version = get_object_or_404(RecordVersion.objects.select_related("object"), pk=version_id)
        snapshot = version.typed_snapshot or {}
        kind = snapshot.get("kind")
        fields = snapshot.get("fields") or {}
        if field_code not in fields or fields[field_code] is None:
            raise ValidationError({"field_code": "Field is not present or is null on this version."})
        value = fields[field_code]
        now = timezone.now()

        with transaction.atomic():
            if operation == "verify_field":
                if role == "contradicts":
                    raise ValidationError({"role": "Conflicting evidence cannot mark a field as verified."})
                claim = {
                    "value_digest": digest(value),
                    "links": [{"locator_id": locator_id, "role": role, "decision_ref": decision_ref}],
                }
                edges, review_due = evidence_for(kind, field_code, value, claim, now)
                assertion_status = "accepted"
                audit_action = "v2_field_verified"
            else:
                locator = get_object_or_404(SourceLocator.objects.select_related("document__source"), pk=locator_id)
                review_due = locator.document.source.review_due_at
                edges = [(locator, role, decision_ref)]
                assertion_status = "withheld"
                audit_action = "v2_evidence_attached"

            assertion, _ = FieldAssertion.objects.update_or_create(
                version=version,
                field_code=field_code,
                defaults={
                    "value_digest": digest(value),
                    "status": assertion_status,
                    "verified_by": request.user,
                    "verified_at": now,
                    "review_due_at": review_due,
                    "method_code": "cms_post_publish_verification" if operation == "verify_field" else "cms_evidence_attached",
                    "decision_note": note or None,
                },
            )
            for locator, edge_role, d_ref in edges:
                AssertionEvidence.objects.update_or_create(
                    assertion=assertion,
                    locator=locator,
                    defaults={"evidence_role": edge_role, "decision_ref": d_ref},
                )
            EditorialAuditLog.objects.create(
                actor=request.user,
                actor_username=request.user.get_username(),
                action=audit_action,
                target_type="core_v2",
                reason=note or f"{operation} on {field_code}",
                metadata={"version_id": version.pk, "object_key": str(version.object.public_key),
                          "field_code": field_code, "locator_id": locator_id, "role": role},
            )
        return Response({
            "version_id": version.pk,
            "field_code": field_code,
            "verification_status": (
                VerificationStatus.VERIFIED if operation == "verify_field"
                else (VerificationStatus.CONFLICTING if role == "contradicts" else VerificationStatus.PENDING_VERIFICATION)
            ),
        })


urlpatterns = [
    path("api/cms/studio/catalog-v2/", CatalogStudio.as_view()),
    path("api/cms/studio/catalog-v2/<int:proposal_id>/", CatalogStudio.as_view()),
]
