"""Publish reviewed career links and resolve explicit correction-report bridges."""

import re

from django.core.exceptions import ValidationError

from .evidence import digest, evidence_for
from .governance import AssertionEvidence, CareerCourse, CorrectionReport, FieldAssertion, ProposalCorrection
from .models import CatalogObject

LINK_KIND = re.compile(r"[a-z][a-z0-9_]{0,23}\Z")


def validate_bridges(payload):
    correction = payload.get("correction_id")
    if correction is not None and (type(correction) is not int or correction < 1):
        raise ValidationError("A correction link requires an existing correction report ID.")
    links = payload.get("career_links", [])
    if not isinstance(links, list) or len(links) > 32:
        raise ValidationError("A proposal can associate up to 32 career links.")
    seen = set()
    for link in links:
        if (not isinstance(link, dict)
                or set(link) != {"career_id", "course_key", "link_kind", "active", "claim"}
                or type(link["career_id"]) is not int or link["career_id"] < 1
                or not isinstance(link["course_key"], str)
                or not isinstance(link["link_kind"], str) or not LINK_KIND.fullmatch(link["link_kind"])
                or type(link["active"]) is not bool):
            raise ValidationError("Invalid career link.")
        identity = (link["career_id"], link["course_key"], link["link_kind"])
        if identity in seen:
            raise ValidationError("Each career and course relationship may be proposed once.")
        seen.add(identity)


def stage_correction(proposal, correction_id):
    if correction_id is None:
        return
    correction = CorrectionReport.objects.filter(pk=correction_id, status__in=("pending", "in_review")).first()
    if correction is None:
        raise ValidationError("The correction report is not available for review.")
    target = correction.campus_id
    if target is None:
        target = correction.identity_binding.object_id
    key = CatalogObject.objects.filter(pk=target).values_list("public_key", flat=True).first()
    if key is None or not any(target["object_key"] == str(key) for target in proposal.proposed_payload["targets"]):
        raise ValidationError("The correction report must identify a proposal target.")
    ProposalCorrection.objects.create(proposal=proposal, correction_report_v2=correction)


def inspect_career_links(payload, targets, at):
    from colleges.models import Career
    by_key = {entry.target["object_key"]: entry for entry in targets}
    result = []
    for link in payload.get("career_links", []):
        entry = by_key.get(link["course_key"])
        if (entry is None or entry.target["kind"] != "course" or entry.target["action"] == "withdraw"
                or entry.starts != at or entry.ends is not None
                or not Career.objects.filter(pk=link["career_id"]).exists()):
            raise ValidationError("A career link requires an existing career and an immediate governed course target.")
        identity = {field: value for field, value in link.items() if field != "claim"}
        asserted = evidence_for("course", "career_link", identity, link["claim"], at)
        result.append((identity, asserted))
    return result


def apply_bridges(publication, versions, careers):
    for identity, (edges, review_due) in careers:
        version = versions[identity["course_key"]]
        assertion = FieldAssertion.objects.create(
            version=version, field_code=f'career_link:{identity["career_id"]}:{identity["link_kind"]}',
            value_digest=digest(identity), status="accepted", verified_by=publication.proposal.reviewed_by,
            verified_at=publication.committed_at, review_due_at=review_due, method_code="cms_career_review",
            decision_note=publication.proposal.review_note,
        )
        AssertionEvidence.objects.bulk_create([
            AssertionEvidence(assertion=assertion, locator=loc, evidence_role=role, decision_ref=decision)
            for loc, role, decision in edges
        ])
        CareerCourse.objects.update_or_create(
            career_id=identity["career_id"], course_id=version.object_id, link_kind=identity["link_kind"],
            defaults={"active": identity["active"], "publication": publication},
        )
    bridge = ProposalCorrection.objects.filter(proposal=publication.proposal).first()
    if bridge is not None:
        correction = CorrectionReport.objects.select_for_update().get(pk=bridge.correction_report_v2_id)
        if correction.status not in {"pending", "in_review"}:
            raise ValidationError("The linked correction report was resolved by another publication.")
        correction.status = "resolved"
        correction.save(update_fields=["status"])
