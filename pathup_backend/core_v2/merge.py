"""Reviewed merges preserve identity anchors and require explicit dependency decisions."""

from django.core.exceptions import ValidationError
from django.db.models import Q

from .evidence import digest, evidence_for
from .governance import AssertionEvidence, EffectiveSelection, FieldAssertion, MergeDecision, VersionDependency
from .models import CatalogObject, CatalogState

KINDS = {"organization", "campus", "course", "offering"}


def validate_merge_shape(value):
    if not isinstance(value, dict) or set(value) != {"loser", "survivor", "reason", "claim"}:
        raise ValidationError("A merge requires loser and survivor keys, a reason, and identity evidence.")
    if (not isinstance(value["loser"], str) or not isinstance(value["survivor"], str)
            or value["loser"] == value["survivor"] or not isinstance(value["reason"], str)
            or not value["reason"].strip()):
        raise ValidationError("A merge requires distinct identities and an explicit reason.")


def inspect_merge(merge, prepared, at):
    from .publication import selected_version
    by_key = {entry.target["object_key"]: entry for entry in prepared}
    loser = by_key.get(merge["loser"])
    try:
        survivor = CatalogObject.objects.filter(public_key=merge["survivor"]).first()
    except (ValidationError, ValueError):
        survivor = None
    if (loser is None or loser.target["action"] != "withdraw" or loser.anchor is None
            or loser.target.get("effective_from") or loser.ends is not None or survivor is None
            or loser.anchor.state != CatalogState.ACTIVE or survivor.state != CatalogState.ACTIVE
            or survivor.object_kind != loser.anchor.object_kind or survivor.object_kind not in KINDS
            or selected_version(survivor.pk, at) is None
            or (merge["survivor"] in by_key and by_key[merge["survivor"]].target["action"] != "update")):
        raise ValidationError("Select an active compatible survivor and withdraw the loser in an immediate publication.")
    identity = {"loser": merge["loser"], "survivor": merge["survivor"]}
    evidence = evidence_for(survivor.object_kind, "merge_identity", identity, merge["claim"], at)
    selected = EffectiveSelection.objects.filter(
        Q(valid_to__isnull=True) | Q(valid_to__gt=at),
    ).exclude(version__action="withdraw").values("version_id")
    impact = []
    pending = [loser.anchor]
    visited = set()
    while pending:
        anchor = pending.pop()
        if anchor.pk in visited:
            continue
        visited.add(anchor.pk)
        dependents = VersionDependency.objects.filter(
            version_id__in=selected, required_version__object=anchor,
        ).select_related("version__object").order_by("version__object_id", "relation_code")
        for item in dependents:
            dependent = item.version.object
            dependent_key = str(dependent.public_key)
            entry = by_key.get(dependent_key)
            if entry is None or entry.target.get("effective_from") or entry.ends is not None:
                raise ValidationError({"merge": f"Explicit immediate resolution required for {dependent_key}."})
            current = selected_version(dependent.pk, at)
            if current is None or item.version_id != current.pk:
                raise ValidationError({"merge": f"Scheduled dependency must be resolved before merging {dependent_key}."})
            if entry.target["action"] == "withdraw":
                if dependent.object_kind == "public_route":
                    raise ValidationError("Existing public routes require reviewed redirects.")
                pending.append(dependent)
            elif (entry.target["action"] != "update"
                    or str(anchor.public_key) in entry.fields.values()):
                raise ValidationError({"merge": f"Resolution leaves a dependency pointing to {anchor.public_key}."})
            if dependent.object_kind == "public_route" and entry.fields["route_state"] != "redirect":
                raise ValidationError("Existing public routes require reviewed redirects.")
            impact.append({"object_key": dependent_key, "kind": dependent.object_kind,
                           "relation": item.relation_code, "resolution": entry.target["action"]})
    return loser, survivor, identity, evidence, impact


def record_merge(publication, version, merge, inspected):
    loser, survivor, identity, (edges, due), impact = inspected
    assertion = FieldAssertion.objects.create(
        version=version, field_code="merge_identity", value_digest=digest(identity),
        status="accepted", verified_by=publication.proposal.reviewed_by,
        verified_at=publication.committed_at, review_due_at=due, method_code="cms_identity_review",
        decision_note=publication.proposal.review_note,
    )
    AssertionEvidence.objects.bulk_create([
        AssertionEvidence(assertion=assertion, locator=locator, evidence_role=role, decision_ref=decision)
        for locator, role, decision in edges
    ])
    MergeDecision.objects.create(
        loser=loser.anchor, survivor=survivor, publication=publication, reason_code="verified_duplicate",
        decision_note=merge["reason"], impact_summary={"identity": identity, "dependencies": impact},
        effective_at=publication.committed_at,
    )
    CatalogObject.objects.filter(pk=loser.anchor.pk).update(state=CatalogState.MERGED)
