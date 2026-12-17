"""Atomic publication, exact dependencies, and bitemporal catalog lookup."""

from dataclasses import dataclass
from decimal import Decimal
import re
from uuid import UUID

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models import Q
from django.utils import timezone

from cms.models import CoreVersionSnapshot, DataProposal, DeliveryOutboxEvent
from cms.permissions import ROLE_PUBLISHER

from .bootstrap import ISSUER_KIND, pending_issuer
from .bridges import apply_bridges, inspect_career_links
from .evidence import canonical_value, digest, evidence_for
from .facts import lock_fact
from .governance import (
    AssertionEvidence, CatalogPublication, EffectiveSelection, FieldAssertion, ProposalTarget,
    PublicationCursor, PublicationOutboxLink, PublicChange, PublishedRelease, RecordVersion, SourceRegistry,
    VersionDependency,
)
from .models import AnchoredModel, CatalogObject, CatalogState, PublicRoute, PublicRouteCanonical
from .proposal import (
    exceeds_guided_limit,
    TARGET, audit, authorize, authorize_owner_direct_publisher, fields_for, timestamp, validate_payload,
)
from .services import (
    ASSIGNMENTS, TYPED_RECORDS, _overlaps, _reserve_canonical, validate_canonical_route, validate_record,
)

CURSOR = "catalog"
IDEMPOTENCY_KEY = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,95}\Z")


@dataclass
class Prepared:
    target: dict
    anchor: CatalogObject | None
    previous: RecordVersion | None
    source_version: RecordVersion | None
    starts: object
    ends: object
    fields: dict
    evidence: dict


class PublicationConflict(Exception):
    def __init__(self, conflicts):
        self.conflicts = conflicts


def _active_at(intervals, when):
    return next((row for row in intervals if row["from"] <= when and
                 (row["to"] is None or when < row["to"])), None)


def timeline(object_id):
    return [{"from": canonical_value(row.valid_from), "to": canonical_value(row.valid_to),
             "version": row.version_id, "selection_publication": row.selected_by_publication_id}
            for row in EffectiveSelection.objects.filter(object_id=object_id).order_by("valid_from")]


def selected_version(object_id, at, *, recorded_position=None, include_withdrawn=False):
    if recorded_position is None:
        row = EffectiveSelection.objects.select_related("version").filter(
            Q(valid_to__isnull=True) | Q(valid_to__gt=at), object_id=object_id, valid_from__lte=at,
        ).first()
        version = row.version if row is not None else None
    else:
        change = PublicChange.objects.filter(
            object_id=object_id, publication__commit_position__lte=recorded_position,
        ).order_by("-publication__commit_position").first()
        row = _active_at(change.after_timeline, canonical_value(at)) if change else None
        version = RecordVersion.objects.get(pk=row["version"]) if row else None
    if version and (include_withdrawn or version.action != "withdraw"):
        return version
    return None


def _overlay(rows, start, end, version, publication):
    changed = []
    start, end = canonical_value(start), canonical_value(end)
    for row in rows:
        if (row["to"] is not None and row["to"] <= start) or (end is not None and row["from"] >= end):
            changed.append(row)
            continue
        if row["from"] < start:
            changed.append({**row, "to": start})
        if end is not None and (row["to"] is None or row["to"] > end):
            changed.append({**row, "from": end})
    changed.append({"from": start, "to": end, "version": version, "selection_publication": publication})
    return sorted(changed, key=lambda row: row["from"])


def historical_snapshot(version):
    dependencies = VersionDependency.objects.filter(version=version).select_related(
        "required_version__object",
    ).order_by("relation_code", "required_version_id")
    outgoing = list(dependencies)
    reverse_links = VersionDependency.objects.filter(
        required_version=version, version__publication__commit_position__lte=version.publication.commit_position,
    ).select_related("version__object").order_by("relation_code", "version__object_id", "version_id")
    child_versions = {}
    for link in reverse_links:
        child = link.version
        if child.object_id not in child_versions:
            child_versions[child.object_id] = selected_version(
                child.object_id, version.effective_from, recorded_position=version.publication.commit_position,
            )
    return {
        "version_id": version.pk, **version.typed_snapshot,
        "dependencies": [{"relation": link.relation_code, "version_id": link.required_version_id,
                          "object_key": str(link.required_version.object.public_key),
                          "snapshot": link.required_version.typed_snapshot} for link in outgoing],
        "children": [{"relation": link.relation_code, "version_id": link.version_id,
                      "object_key": str(link.version.object.public_key)}
                     for link in reverse_links if child_versions[link.version.object_id] == link.version],
    }


def _reference(field):
    return field.is_relation and issubclass(field.related_model, (AnchoredModel, CatalogObject))


def _normalized(field, raw):
    if raw is None:
        return None
    if _reference(field):
        try:
            return str(UUID(raw))
        except (AttributeError, ValueError, TypeError):
            raise ValidationError({field.attname: "Catalog references require an object UUID."}) from None
    if field.is_relation:
        return field.target_field.to_python(raw)
    if field.name in {"maps_url", "youtube_url", "campus_image"}:
        from .campus_links import validate_link
        validate_link(field.name, raw)
    value = field.to_python(raw)
    if isinstance(field, models.DecimalField):
        if not isinstance(raw, (str, Decimal, int)) or isinstance(raw, bool):
            raise ValidationError({field.attname: "Use an exact decimal string."})
        value = Decimal(value)
        quantum = Decimal(1).scaleb(-field.decimal_places)
        from django.core.validators import DecimalValidator
        DecimalValidator(field.max_digits, field.decimal_places)(value)
        value = value.quantize(quantum)
    return canonical_value(value)


def _inherited_evidence(version):
    if version is None:
        return {}
    by_assertion = {}
    for link in AssertionEvidence.objects.filter(assertion__version=version):
        by_assertion.setdefault(link.assertion_id, []).append({
            "locator_id": link.locator_id, "role": link.evidence_role, "decision_ref": link.decision_ref,
        })
    return {assertion.field_code: {
        "value_digest": assertion.value_digest,
        "links": by_assertion.get(assertion.pk, []),
    } for assertion in FieldAssertion.objects.filter(version=version, status="accepted")}


def _prepare(target, anchor, now):
    latest = RecordVersion.objects.filter(object=anchor).order_by("-version_no").first() if anchor else None
    actual = latest.pk if latest else None
    bootstrap = target["action"] == "create" and pending_issuer(anchor, target["kind"])
    if actual != target["base_version_id"] or (anchor is not None and target["action"] == "create" and not bootstrap):
        raise PublicationConflict([{"object_key": target["object_key"], "expected_version_id": target["base_version_id"],
                                    "actual_version_id": actual}])
    start = timestamp(target["effective_from"]) if target.get("effective_from") else now
    end = timestamp(target["effective_to"]) if target.get("effective_to") else None
    if anchor is not None:
        later = EffectiveSelection.objects.filter(
            object=anchor, valid_from__gt=max(start, now),
        ).order_by("valid_from").values_list("valid_from", flat=True).first()
        if later is not None:
            if end is None and target["action"] in {"update", "restore"}:
                end = later
            elif end is None or end > later:
                raise ValidationError("The effective interval would overwrite a separately scheduled selection.")
    source = selected_version(anchor.pk, start, include_withdrawn=True) if anchor else None
    action = target["action"]
    if action == "restore":
        source = RecordVersion.objects.filter(pk=target["restore_version_id"], object=anchor).exclude(
            action="withdraw",
        ).first()
    if action != "create" and (source is None or (source.action == "withdraw" and action != "restore")):
        raise ValidationError("An approved source version is required for this effective date and operation.")
    schema = fields_for(target["kind"])
    inherited = source.typed_snapshot["fields"] if source else {}
    fields = dict(inherited)
    for name, field in schema.items():
        if name in target["fields"]:
            fields[name] = _normalized(field, target["fields"][name])
        elif name not in fields:
            raw = field.get_default()
            fields[name] = _normalized(field, raw)
    assertions = {}
    claims = target.get("claims") or {}
    old_claims = _inherited_evidence(source)
    for name, value in fields.items():
        if action == "withdraw" or (value is None and name not in target["fields"] and name not in old_claims):
            continue
        if name in claims:
            assertions[name] = evidence_for(target["kind"], name, value, claims[name], now)
        elif name in old_claims and old_claims[name].get("value_digest") == digest(value):
            # Preserve existing verified assertion only for unchanged fields with still-valid evidence.
            try:
                assertions[name] = evidence_for(target["kind"], name, value, old_claims[name], now)
            except ValidationError:
                pass
    if set(claims) - assertions.keys():
        raise ValidationError("Every submitted claim must attach to an asserted field.")
    if bootstrap:
        issuer = TYPED_RECORDS[target["kind"]].objects.get(pk=anchor.pk)
        if (any(fields[name] != _normalized(field, getattr(issuer, name)) for name, field in schema.items())
                or any(locator.document.source.source_kind != ISSUER_KIND
                       for edges, _ in assertions.values() for locator, _, _ in edges)):
            raise ValidationError("The first publication must match its staged issuer identity and charter.")
    if action == "update" and fields == inherited and not claims and not target.get("effective_from"):
        raise ValidationError("The update has no factual or effective-date change.")
    return Prepared(target, anchor, latest, source, start, end, fields, assertions)


def preview_evidence(proposal):
    targets = validate_payload(proposal.proposed_payload)
    now = timezone.now()
    prepared = []
    for target in targets:
        anchor = CatalogObject.objects.filter(public_key=target["object_key"]).first()
        try:
            prepared.append(_prepare(target, anchor, now))
        except PublicationConflict as conflict:
            from cms.proposal_services import _raise_err
            _raise_err("version_conflict", "The base version changed.", status_code=409,
                       details={"targets": conflict.conflicts})
    if merge := proposal.proposed_payload.get("merge"):
        from .merge import inspect_merge
        inspect_merge(merge, prepared, now)
    inspect_career_links(proposal.proposed_payload, prepared, now)


def _typed_values(kind, fields):
    values = {}
    dependencies = {}
    for name, field in fields_for(kind).items():
        value = fields[name]
        if value is not None and _reference(field):
            anchor = CatalogObject.objects.filter(public_key=value).first()
            if anchor is None:
                raise ValidationError({name: "The referenced catalog identity does not exist."})
            if field.related_model is not CatalogObject and anchor.object_kind != field.related_model.object_kind:
                raise ValidationError({name: "The referenced identity has a different type."})
            values[name] = anchor.pk
            dependencies[name] = anchor.pk
        elif value is not None and not field.is_relation:
            values[name] = field.to_python(value)
        else:
            values[name] = value
    return values, dependencies


def _ordered(prepared):
    pending = {entry.target["object_key"]: entry for entry in prepared}
    while pending:
        ready = []
        for key, entry in pending.items():
            schema = fields_for(entry.target["kind"])
            required = {entry.fields[name] for name, field in schema.items() if _reference(field)}
            if not (required & pending.keys()) - {key}:
                ready.append(key)
        if not ready:
            raise ValidationError("The proposal contains a circular dependency between targets.")
        for key in sorted(ready):
            yield pending.pop(key)


def _save_typed(entry, values):
    model = TYPED_RECORDS[entry.target["kind"]]
    record = model.objects.filter(pk=entry.anchor.pk).first()
    if record is None:
        record = model(id=entry.anchor, **values)
    else:
        for name, value in values.items():
            setattr(record, name, value)
    lock_fact(record)
    if model in ASSIGNMENTS.values():
        slot = type(record.slot).objects.select_for_update().get(pk=record.slot_id)
        existing = model.objects.filter(slot=slot).exclude(pk=record.pk)
        policy = slot.scheme.reuse_policy
        if policy == "exclusive_permanent" and existing.exclude(owner=record.owner).exists():
            raise ValidationError("This identifier is permanently assigned to another identity.")
        if policy == "nonexclusive":
            existing = existing.filter(owner=record.owner)
        if _overlaps(existing, "valid_from", "valid_to", record.valid_from, record.valid_to).exists():
            raise ValidationError("The identifier assignment overlaps an existing reservation.")
    validate_record(record)
    record.save(force_insert=record._state.adding)
    if isinstance(record, PublicRoute):
        if record.is_canonical:
            _reserve_canonical(record)
        else:
            PublicRouteCanonical.objects.filter(route=record).delete()
        validate_canonical_route(record)
    return record


def _write_version(entry, publication, reviewer, now, *, method_code="cms_independent_review", decision_note=None):
    target = entry.target
    kind, action = target["kind"], target["action"]
    values, references = _typed_values(kind, entry.fields)
    dependencies = {}
    if action != "withdraw":
        _save_typed(entry, values)
        for relation, related in references.items():
            version = selected_version(related, entry.starts)
            if version is None:
                raise ValidationError({relation: "The dependency requires an effective approved version."})
            dependencies[relation] = version
    snapshot = {"kind": kind, "object_key": target["object_key"], "fields": entry.fields,
                "dependency_versions": {name: version.pk for name, version in dependencies.items()}}
    version = RecordVersion.objects.create(
        object=entry.anchor, version_no=entry.previous.version_no + 1 if entry.previous else 1,
        previous_version=entry.previous, publication=publication, effective_from=entry.starts,
        effective_to=entry.ends, action=action, schema_version=1, typed_snapshot=snapshot,
        payload_hash=digest({"schema_version": 1, "action": action, "snapshot": snapshot}),
    )
    VersionDependency.objects.bulk_create([
        VersionDependency(version=version, required_version=required, relation_code=name)
        for name, required in dependencies.items()
    ])
    for field, (edges, review_due) in entry.evidence.items():
        assertion = FieldAssertion.objects.create(
            version=version, field_code=field, value_digest=digest(entry.fields[field]),
            status="accepted", verified_by=reviewer, verified_at=now, review_due_at=review_due,
            method_code=method_code, decision_note=(publication.proposal.review_note if decision_note is None else decision_note),
        )
        AssertionEvidence.objects.bulk_create([
            AssertionEvidence(assertion=assertion, locator=locator, evidence_role=role,
                              decision_ref=decision) for locator, role, decision in edges
        ])
    before = timeline(entry.anchor.pk)
    after = _overlay(before, entry.starts, entry.ends, version.pk, publication.pk)
    EffectiveSelection.objects.filter(object=entry.anchor).delete()
    EffectiveSelection.objects.bulk_create([
        EffectiveSelection(object=entry.anchor, version_id=row["version"], valid_from=timestamp(row["from"]),
                           valid_to=timestamp(row["to"]) if row["to"] else None,
                           selected_by_publication_id=row["selection_publication"]) for row in after
    ])
    current = _active_at(after, canonical_value(now))
    visible = None if current is None else RecordVersion.objects.get(pk=current["version"])
    state = CatalogState.ACTIVE if visible and visible.action != "withdraw" else CatalogState.RETIRED
    if visible and visible.pk != version.pk and action != "withdraw":
        previous_values, _ = _typed_values(kind, visible.typed_snapshot["fields"])
        _save_typed(entry, previous_values)
    CatalogObject.objects.filter(pk=entry.anchor.pk).update(state=state)
    paths = []
    if kind == PublicRoute.object_kind:
        paths = sorted({fields["normalized_path"] for fields in (
            entry.fields, entry.source_version.typed_snapshot["fields"] if entry.source_version else entry.fields,
        )})
    PublicChange.objects.create(
        publication=publication, object=entry.anchor, operation=action, before_timeline=before,
        after_timeline=after, affected_paths=paths, affected_facets=[kind],
    )
    return version


def _enqueue(publication, release):
    event = DeliveryOutboxEvent.objects.create(
        event_type="core_v2_publication", dedupe_key=f"core-v2:{publication.commit_position}",
        payload={"publication_id": publication.pk, "position": publication.commit_position,
                 "release_key": str(release.release_key) if release else None},
        next_retry_at=publication.committed_at,
    )
    PublicationOutboxLink.objects.create(
        event=event, publication=publication, release=release, consumer="projection", event_key=event.dedupe_key,
    )


@transaction.atomic
def _commit(proposal_id, publisher, key, expected_digest, *, owner_direct=False, override_reason=""):
    proposal = DataProposal.objects.select_for_update().get(pk=proposal_id, target_type=TARGET)
    cursor, _ = PublicationCursor.objects.select_for_update().get_or_create(
        environment=CURSOR, defaults={"last_position": 0, "updated_at": timezone.now()},
    )
    if (proposal.payload_hash != expected_digest or digest(proposal.proposed_payload) != expected_digest):
        raise ValidationError("Publication payload digest mismatch.")
    replay = CatalogPublication.objects.filter(Q(idempotency_key=key) | Q(proposal=proposal)).first()
    if replay:
        if replay.proposal_id != proposal.pk or replay.payload_hash != expected_digest or replay.idempotency_key != key:
            raise ValidationError("Publication idempotency key was previously used for a different request.")
        pending = PublicationOutboxLink.objects.filter(publication=replay, release__isnull=True).exists()
        return {"status": "PUBLISHED", "publication_id": replay.pk, "position": replay.commit_position,
                "release_pending": pending, "replay": True}
    from cms.proposal_services import _raise_err
    prior_status = proposal.status
    if owner_direct:
        if proposal.source_type != "studio":
            _raise_err("owner_direct_studio_only",
                       "Owner direct publication is restricted to manually managed studio proposals.", status_code=403)
        eligible = {
            DataProposal.STATUS_DRAFT, DataProposal.STATUS_IN_REVIEW,
            DataProposal.STATUS_CHANGES_REQUESTED, DataProposal.STATUS_APPROVED,
        }
        if proposal.status not in eligible:
            raise ValidationError("This proposal cannot be directly published in its current status.")
    elif (proposal.status != DataProposal.STATUS_APPROVED or not proposal.is_frozen or not proposal.reviewed_at
            or not proposal.reviewed_by_id or proposal.reviewed_by_id in {proposal.submitted_by_id,
                proposal.created_by_id, publisher.pk, *proposal.edited_by_user_ids}):
        _raise_err("independent_approval_required", "A reviewed proposal and a separate publisher are required.",
                   status_code=403)
    targets = validate_payload(proposal.proposed_payload)
    if getattr(settings, "PATHUP_PRIVATE_PILOT", False):
        if not owner_direct and publisher.pk in {proposal.created_by_id, proposal.submitted_by_id, *proposal.edited_by_user_ids}:
            raise ValidationError("The private pilot publisher must be independent of proposal contributors.")
        if exceeds_guided_limit(targets):
            raise ValidationError("Private pilot publication is limited to five targets per batch.")
        if cursor.active_release is None or cursor.active_release.commit_position != cursor.last_position:
            raise ValidationError("Activate the current private pilot generation before publishing again.")
        from .pilot_baseline import assert_release_parity
        assert_release_parity(cursor.active_release)
    keys = [target["object_key"] for target in targets]
    merge = proposal.proposed_payload.get("merge")
    if merge:
        keys.append(merge["survivor"])
    anchors = {str(anchor.public_key): anchor for anchor in CatalogObject.objects.select_for_update()
               .filter(public_key__in=keys).order_by("pk")}
    list(SourceRegistry.objects.select_for_update().order_by("pk").values_list("pk", flat=True))
    now = timezone.now()
    prepared = [_prepare(target, anchors.get(target["object_key"]), now) for target in targets]
    career_links = inspect_career_links(proposal.proposed_payload, prepared, now)
    if merge:
        from .merge import inspect_merge, record_merge
        inspected = inspect_merge(merge, prepared, now)
    clean_override_reason = override_reason.strip() if owner_direct else ""
    publication = CatalogPublication.objects.create(
        proposal=proposal, idempotency_key=key, payload_hash=expected_digest, publisher=publisher,
        approved_at=(proposal.reviewed_at or now) if owner_direct else proposal.reviewed_at,
        committed_at=now,
        change_reason=(clean_override_reason if owner_direct else (proposal.summary_note or proposal.review_note)),
        commit_position=cursor.last_position + 1,
        reverts_publication_id=proposal.proposed_payload.get("reverts_publication_id"),
    )
    versions = {}
    for entry in _ordered(prepared):
        if entry.anchor is None:
            entry.anchor = CatalogObject.objects.create(
                object_kind=entry.target["kind"], public_key=entry.target["object_key"],
            )
            ProposalTarget.objects.filter(proposal=proposal, object_key=entry.target["object_key"]).update(
                object=entry.anchor,
            )
        version = _write_version(
            entry, publication, (proposal.reviewed_by or publisher) if owner_direct else proposal.reviewed_by, now,
            method_code="cms_owner_direct_publish" if (owner_direct and not proposal.reviewed_by_id) else "cms_independent_review",
            decision_note=clean_override_reason if (owner_direct and not proposal.reviewed_by_id) else None,
        )
        versions[entry.target["object_key"]] = version
        CoreVersionSnapshot.objects.create(
            target_type=TARGET, target_id=entry.anchor.pk, version=version.version_no,
            snapshot_data={"record_version_id": version.pk, "snapshot": version.typed_snapshot},
            source=("v2_compensation" if publication.reverts_publication_id
                    else ("v2_owner_direct_publish" if owner_direct else "v2_publication")),
            proposal=proposal, actor=publisher, reason=publication.change_reason,
        )
        if merge and entry.target["object_key"] == merge["loser"]:
            record_merge(publication, version, merge, inspected)
    apply_bridges(publication, versions, career_links)
    cursor.last_position = publication.commit_position
    cursor.updated_at = now
    withdraw_at = min((entry.starts for entry in prepared if entry.target["action"] == "withdraw"), default=None)
    if withdraw_at is not None:
        invalidate_at = max(now, withdraw_at)
        PublishedRelease.objects.filter(
            Q(invalidated_at__isnull=True) | Q(invalidated_at__gt=invalidate_at),
        ).update(invalidated_at=invalidate_at)
        if invalidate_at <= now:
            cursor.active_release = None
    cursor.save(update_fields=["last_position", "updated_at", "active_release"])
    if owner_direct and not proposal.is_frozen:
        proposal.is_frozen = True
    proposal.status = DataProposal.STATUS_PUBLISHED
    proposal.published_at = now
    proposal.published_by = publisher
    update_fields = ["status", "published_at", "published_by", "updated_at"]
    if owner_direct:
        update_fields.append("is_frozen")
    proposal.save(update_fields=update_fields)
    audit(
        proposal, publisher,
        "v2_proposal_owner_direct_published" if owner_direct else "v2_proposal_published",
        reason=clean_override_reason,
        metadata={
            "position": cursor.last_position,
            "publication_method": "owner_direct_publish" if owner_direct else "standard_governed_publish",
            **({
                "prior_status": prior_status,
                "override_reason": clean_override_reason,
                "affected_objects": [entry.target["object_key"] for entry in prepared],
            } if owner_direct else {}),
        },
    )
    from .releases import prepare_locked
    from .shadow_publication import shadow_enabled
    pending = shadow_enabled()
    release = None if pending else prepare_locked(cursor, publisher, now)
    _enqueue(publication, release)
    return {"status": "PUBLISHED", "publication_id": publication.pk, "position": cursor.last_position,
            "release_pending": pending, "replay": False}


def publish(proposal_id, publisher, *, idempotency_key, expected_digest):
    authorize(publisher, ROLE_PUBLISHER)
    if not isinstance(idempotency_key, str) or not IDEMPOTENCY_KEY.fullmatch(idempotency_key):
        raise ValidationError("A valid publication idempotency key is required.")
    try:
        return _commit(proposal_id, publisher, idempotency_key, expected_digest)
    except PublicationConflict as conflict:
        details = {"targets": conflict.conflicts}
        with transaction.atomic():
            proposal = DataProposal.objects.select_for_update().get(pk=proposal_id, target_type=TARGET)
            if proposal.status == DataProposal.STATUS_APPROVED and proposal.payload_hash == expected_digest:
                proposal.status = DataProposal.STATUS_CONFLICT
                proposal.conflict_context = details
                proposal.save(update_fields=["status", "conflict_context", "updated_at"])
                audit(proposal, publisher, "v2_publication_conflict", metadata=details)
        return {"status": "CONFLICT", **details}


def publish_owner_direct(proposal_id, owner, *, idempotency_key, expected_digest, override_reason):
    authorize_owner_direct_publisher(owner)
    if not isinstance(idempotency_key, str) or not IDEMPOTENCY_KEY.fullmatch(idempotency_key):
        raise ValidationError("A valid publication idempotency key is required.")
    if not isinstance(override_reason, str) or len(override_reason.strip()) < 5:
        raise ValidationError({"override_reason": "Provide a clear publication reason (at least 5 characters)."})
    try:
        return _commit(proposal_id, owner, idempotency_key, expected_digest,
                       owner_direct=True, override_reason=override_reason)
    except PublicationConflict as conflict:
        details = {"targets": conflict.conflicts}
        with transaction.atomic():
            proposal = DataProposal.objects.select_for_update().get(pk=proposal_id, target_type=TARGET)
            if proposal.payload_hash == expected_digest and proposal.status in {
                DataProposal.STATUS_DRAFT, DataProposal.STATUS_IN_REVIEW,
                DataProposal.STATUS_CHANGES_REQUESTED, DataProposal.STATUS_APPROVED,
            }:
                proposal.status = DataProposal.STATUS_CONFLICT
                proposal.conflict_context = details
                proposal.save(update_fields=["status", "conflict_context", "updated_at"])
                audit(proposal, owner, "v2_publication_conflict", metadata={"owner_direct": True, **details})
        return {"status": "CONFLICT", **details}
