"""Typed staging inside the existing CMS proposal lifecycle."""

from uuid import UUID

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection, transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from cms.models import DataProposal, EditorialAuditLog, UserEditorialScope
from cms.permissions import ROLE_DATA_EDITOR, ROLE_DATA_REVIEWER, ROLE_PUBLISHER, get_user_cms_roles
from cms.proposal_services import _proposal_contributors, _raise_err
from pathup_backend.pilot import principal

from .evidence import canonical_bytes, canonical_value, digest
from .governance import CatalogPublication, ProposalTarget, RecordVersion
from .models import CatalogObject
from .services import TYPED_RECORDS, require_disposable_database

TARGET = "core_v2"
OPERATIONS = {"create", "update", "withdraw", "restore"}
STUDIO_SQL_VIEWS = {f"pathup_v3a_{prefix}{role}": f"v3a_{role}_proposal"
                    for prefix in ("", "web_") for role in ("editor", "reviewer")}
STUDIO_SQL_SCHEMAS = {"test_pathup_db_v2_phase3a_security", "test_pathup_db_v2_phase3a_app"}
STUDIO_SQL_VIEWS.update({principal(role, rehearsal): f"v3a_{role}_proposal"
                         for rehearsal in (True, False) for role in ("editor", "reviewer")})


def require_process(*roles):
    db = connection.settings_dict
    local = (settings.SETTINGS_MODULE == "pathup_backend.settings_v2" and db["HOST"] == "127.0.0.1"
             and str(db["PORT"]) == "13306" and db["ENGINE"] == "django.db.backends.mysql")
    if local:
        if getattr(settings, "PATHUP_PRIVATE_PILOT", False):
            if settings.PILOT_ROLE in roles and db["USER"] == principal(settings.PILOT_ROLE, settings.PILOT_REHEARSAL):
                return
            raise PermissionDenied("Use the assigned private pilot process.")
        if db["NAME"] == "test_pathup_db_v2_phase3a_app" and db["USER"] in {
            f"pathup_v3a_web_{role}" for role in roles if role in {"editor", "reviewer", "publisher", "prepare", "projector"}
        }:
            return
        if db["NAME"] in STUDIO_SQL_SCHEMAS and db["USER"] in {
            f"pathup_v3a_{role}" for role in roles if role in {"editor", "reviewer", "publisher", "projector"}
        }:
            return
        if db["NAME"] == "test_pathup_db_v2_phase2c_security" and db["USER"] in {
            f"pathup_v2_sec_{'editor' if role == 'reviewer' else role}" for role in roles
        }:
            return
    try:
        require_disposable_database()
    except PermissionDenied:
        raise PermissionDenied("Core V2 governance is enabled only for isolated acceptance processes.") from None


def authorize(actor, role, *, processes=None):
    require_process(*(processes or ({ROLE_PUBLISHER: "publisher", ROLE_DATA_REVIEWER: "reviewer", ROLE_DATA_EDITOR: "editor"}[role],)))
    if (not getattr(actor, "is_authenticated", False) or not actor.is_active or not actor.is_staff
            or role not in get_user_cms_roles(actor)
            or not UserEditorialScope.objects.filter(user=actor, all_states=True).exists()):
        _raise_err("permission_denied", "This operation requires the designated CMS role and explicit all-regions scope.",
                   status_code=403)
    if getattr(settings, "PATHUP_PRIVATE_PILOT", False) and not settings.PILOT_REHEARSAL:
        approved = {
            ROLE_DATA_EDITOR: settings.PATHUP_PILOT_CURATOR,
            ROLE_DATA_REVIEWER: settings.PATHUP_PILOT_INDEPENDENT_REVIEWER,
            ROLE_PUBLISHER: settings.PATHUP_PILOT_PUBLISHER,
        }[role]
        if not approved or actor.get_username() != approved:
            _raise_err("pilot_owner_required", "The requested private pilot role is not assigned to this account.",
                       status_code=403)


def is_authorized_owner_direct_publisher(actor):
    """Return True only when the explicitly configured owner direct-publish account is active and scoped."""
    if not getattr(settings, "PATHUP_V2_OWNER_DIRECT_PUBLISH_ENABLED", False):
        return False
    account = (getattr(settings, "PATHUP_V2_OWNER_DIRECT_PUBLISH_ACCOUNT", None) or "").strip()
    if not account:
        return False
    if (not getattr(actor, "is_authenticated", False) or not actor.is_active or not actor.is_staff
            or actor.get_username() != account):
        return False
    roles = get_user_cms_roles(actor)
    if not (roles & {ROLE_DATA_EDITOR, ROLE_PUBLISHER}):
        return False
    return UserEditorialScope.objects.filter(user=actor, all_states=True).exists()


def authorize_owner_direct_publisher(actor, *, processes=("publisher",)):
    require_process(*processes)
    if not is_authorized_owner_direct_publisher(actor):
        _raise_err("owner_direct_publish_denied", "Owner direct publication is not authorized for this account.",
                   status_code=403)


def authorize_publisher_or_owner(actor, *, processes=None):
    target_processes = processes or ("publisher",)
    require_process(*target_processes)
    if is_authorized_owner_direct_publisher(actor):
        return
    authorize(actor, ROLE_PUBLISHER, processes=target_processes)


def timestamp(value):
    try:
        value = parse_datetime(value)
    except (ValueError, TypeError):
        value = None
    if value is None or timezone.is_naive(value):
        raise ValidationError("Use an ISO 8601 timestamp with an explicit UTC offset.")
    return value


def fields_for(kind):
    return {field.attname: field for field in TYPED_RECORDS[kind]._meta.concrete_fields
            if not field.primary_key and not field.generated}


def exceeds_guided_limit(targets):
    if len(targets) <= 5:
        return False
    campuses = [t for t in targets if t["kind"] == "campus" and t["action"] == "create"]
    if len(campuses) != 1:
        return True
    offerings = [t for t in targets if t["kind"] == "offering"]
    return (
        len(offerings) > 50
        or any(t["action"] != "create" or t["fields"].get("campus_id") != campuses[0]["object_key"]
               for t in offerings)
        or any(t["action"] != "create" or t["kind"] not in
               {"campus", "organization", "public_route", "affiliation", "offering"} for t in targets)
        or len({t["kind"] for t in targets if t["kind"] != "offering"}) != len(targets) - len(offerings)
    )


def validate_payload(payload):
    if not isinstance(payload, dict) or set(payload) - {
        "targets", "reverts_publication_id", "merge", "career_links", "correction_id",
    }:
        raise ValidationError("Provide typed targets and, optionally, a publication to reverse.")
    from .bridges import validate_bridges
    validate_bridges(payload)
    if len(canonical_bytes(payload)) > 262144:
        raise ValidationError("Proposal exceeds the size limit.")
    targets = payload.get("targets")
    if not isinstance(targets, list) or not 1 <= len(targets) <= 64:
        raise ValidationError("A proposal requires between one and 64 targets.")
    reversal = payload.get("reverts_publication_id")
    if "merge" in payload:
        from .merge import validate_merge_shape
        validate_merge_shape(payload["merge"])
        if reversal is not None:
            raise ValidationError("Submit a merge and its compensation as separate proposals.")
    if reversal is not None and (type(reversal) is not int or reversal < 1):
        raise ValidationError("Invalid publication reference.")
    keys = set()
    required = {"object_key", "kind", "action", "base_version_id", "fields"}
    for target in targets:
        if (not isinstance(target, dict) or not required <= target.keys()
                or target.keys() - required - {"claims", "effective_from", "effective_to", "restore_version_id"}):
            raise ValidationError("Invalid proposal target structure.")
        target.setdefault("claims", {})
        if not isinstance(target["kind"], str) or target["kind"] not in TYPED_RECORDS:
            raise ValidationError("Unknown typed target.")
        if not isinstance(target["action"], str) or target["action"] not in OPERATIONS:
            raise ValidationError("Unknown typed operation.")
        key = target["object_key"]
        try:
            canonical_key = str(UUID(key))
        except (ValueError, TypeError, AttributeError):
            canonical_key = None
        if not canonical_key or key != canonical_key or key in keys:
            raise ValidationError("Each target requires a distinct canonical object UUID.")
        keys.add(key)
        base = target["base_version_id"]
        if (target["action"] == "create" and base is not None
                or target["action"] != "create" and (type(base) is not int or base < 1)):
            raise ValidationError("Existing objects require an expected base version.")
        if not isinstance(target["fields"], dict) or set(target["fields"]) - fields_for(target["kind"]).keys():
            raise ValidationError("The change set contains fields outside the typed schema.")
        if not isinstance(target["claims"], dict) or set(target["claims"]) - fields_for(target["kind"]).keys():
            raise ValidationError("The claim set contains fields outside the typed schema.")
        if target["action"] in {"withdraw", "restore"} and target["fields"]:
            raise ValidationError("Withdrawal and restoration use frozen approved values.")
        restore = target.get("restore_version_id")
        if target["action"] == "restore":
            if type(restore) is not int or restore < 1:
                raise ValidationError("Restoration requires an approved version.")
        elif restore is not None:
            raise ValidationError("A restoration version requires the restore operation.")
        start = timestamp(target["effective_from"]) if target.get("effective_from") else None
        end = timestamp(target["effective_to"]) if target.get("effective_to") else None
        if end and (not start or end <= start):
            raise ValidationError("A bounded effective interval requires ordered start and end timestamps.")
    return targets


def audit(proposal, actor, action, *, reason="", metadata=None):
    EditorialAuditLog.objects.create(
        actor=actor, actor_username=actor.get_username(), target_type=TARGET, proposal_id=proposal.pk,
        action=action, reason=reason, metadata=metadata or {},
    )


def prepare_targets(payload):
    targets = validate_payload(payload)
    if getattr(settings, "PATHUP_PRIVATE_PILOT", False) and exceeds_guided_limit(targets):
        raise ValidationError("Private pilot proposals are limited to five targets. Publish prerequisite records first.")
    reversal = payload.get("reverts_publication_id")
    reverted_objects = None
    if reversal is not None:
        if not CatalogPublication.objects.filter(pk=reversal).exists():
            raise ValidationError("The publication to reverse does not exist.")
        reverted_objects = set(RecordVersion.objects.filter(publication_id=reversal)
                               .values_list("object_id", flat=True))
        from .governance import MergeDecision
        if MergeDecision.objects.filter(publication_id=reversal).exists():
            submitted_keys = {target["object_key"] for target in targets}
            required_keys = {str(key) for key in CatalogObject.objects.filter(pk__in=reverted_objects)
                             .values_list("public_key", flat=True)}
            if submitted_keys != required_keys or any(target["action"] != "restore" for target in targets):
                raise ValidationError("Compensating a merge requires a reviewed restoration for every affected identity.")
    base_snapshot = {}
    staged = []
    for target in targets:
        anchor = CatalogObject.objects.filter(public_key=target["object_key"]).first()
        base = None
        if target["action"] == "create":
            from .bootstrap import pending_issuer
            if anchor is not None and not pending_issuer(anchor, target["kind"]):
                raise ValidationError("The proposed new identity is already reserved.")
        else:
            base = RecordVersion.objects.filter(pk=target["base_version_id"], object=anchor).first()
            if base is None or anchor.object_kind != target["kind"]:
                raise ValidationError("The expected version does not belong to the typed target.")
            base_snapshot[target["object_key"]] = {
                "id": base.pk, "fields": base.typed_snapshot["fields"],
            }
        if reverted_objects is not None:
            if anchor is None or anchor.pk not in reverted_objects or target["action"] not in {"restore", "withdraw"}:
                raise ValidationError("Compensation must restore or withdraw a target of the cited publication.")
            if target["action"] == "restore":
                restored = RecordVersion.objects.filter(pk=target["restore_version_id"], object=anchor).first()
                if (restored is None or restored.action == "withdraw"
                        or restored.publication.commit_position >= CatalogPublication.objects.get(pk=reversal).commit_position):
                    raise ValidationError("Compensation requires an earlier approved value.")
        staged.append(ProposalTarget(
            object=anchor, object_key=target["object_key"],
            base_version=base, change_set_key=target["object_key"],
        ))
    return base_snapshot, staged


def _insert_targets(proposal, targets):
    for target in targets:
        target.proposal_id = proposal.pk
    ProposalTarget.objects.bulk_create(targets)


def stage_targets(proposal, payload):
    from .bridges import stage_correction
    from .governance import ProposalCorrection
    base_snapshot, targets = prepare_targets(payload)
    proposal.base_snapshot = base_snapshot
    proposal.proposed_payload = canonical_value(payload)
    proposal.payload_hash = digest(payload)
    ProposalTarget.objects.filter(proposal=proposal).delete()
    ProposalCorrection.objects.filter(proposal=proposal).delete()
    _insert_targets(proposal, targets)
    stage_correction(proposal, payload.get("correction_id"))
    save_proposal_fields(proposal, ["proposed_payload", "payload_hash", "base_snapshot", "updated_at"])
    return proposal


def field_differences(proposal):
    return {target["object_key"]: {
        field: {"before": proposal.base_snapshot.get(target["object_key"], {}).get("fields", {}).get(field),
                "after": value}
        for field, value in target["fields"].items()
    } for target in validate_payload(proposal.proposed_payload)}


def create(actor, payload, *, title, note="", source="studio"):
    authorize(actor, ROLE_DATA_EDITOR)
    return create_draft(actor, payload, title=title, note=note, source=source)


def lock_scoped_proposal(proposal_id):
    view = STUDIO_SQL_VIEWS[connection.settings_dict["USER"]]
    return next(iter(DataProposal.objects.raw(
        f"SELECT * FROM {connection.ops.quote_name(view)} WHERE id=%s FOR UPDATE", [proposal_id],
    )), None)


def save_proposal_fields(proposal, names):
    view = STUDIO_SQL_VIEWS.get(connection.settings_dict["USER"])
    if view is None:
        proposal.save(update_fields=names)
        return
    fields = [proposal._meta.get_field(name) for name in names]
    assignment = ", ".join(f"{connection.ops.quote_name(field.column)}=%s" for field in fields)
    values = [field.get_db_prep_save(field.pre_save(proposal, add=False), connection=connection) for field in fields]
    with connection.cursor() as cursor:
        cursor.execute(f"UPDATE {connection.ops.quote_name(view)} SET {assignment} WHERE id=%s",
                       [*values, proposal.pk])
        if cursor.rowcount != 1:
            raise ValidationError("The proposal is outside the scoped editable state.")


def _insert_checked_draft(proposal, view):
    """Insert through a fixed checked view with the existing CMS field codecs."""
    fields = [field for field in proposal._meta.concrete_fields if not field.primary_key]
    columns = ", ".join(connection.ops.quote_name(field.column) for field in fields)
    placeholders = ", ".join("%s" for _ in fields)
    values = [field.get_db_prep_save(field.pre_save(proposal, add=True), connection=connection) for field in fields]
    with connection.cursor() as cursor:
        cursor.execute(f"INSERT INTO {connection.ops.quote_name(view)} ({columns}) VALUES ({placeholders})", values)
        proposal.pk = cursor.lastrowid
    if proposal.pk is None:
        raise RuntimeError("The checked draft insert did not allocate a CMS proposal ID.")
    return proposal


def insert_research_draft(proposal):
    return _insert_checked_draft(proposal, "v2_research_cms_draft")


@transaction.atomic
def create_draft(actor, payload, *, title, note="", source="studio", parent=None):
    require_process("research" if source == "research" else "editor")
    if not isinstance(title, str) or not title.strip() or not isinstance(note, str):
        raise ValidationError("A proposal title and text change note are required.")
    base_snapshot, targets = prepare_targets(payload)
    proposal = DataProposal(
        target_type=TARGET, status=DataProposal.STATUS_DRAFT, action="update", source_type=source,
        created_by=actor, title=title.strip()[:255], summary_note=note,
        edited_by_user_ids=[actor.pk],
        parent_proposal=parent, proposal_revision=parent.proposal_revision + 1 if parent else 1,
        base_snapshot=base_snapshot, proposed_payload=canonical_value(payload), payload_hash=digest(payload),
    )
    database_user = connection.settings_dict["USER"]
    if source == "research" and database_user == "pathup_v2_sec_research":
        insert_research_draft(proposal)
    else:
        if STUDIO_SQL_VIEWS.get(database_user) == "v3a_editor_proposal":
            _insert_checked_draft(proposal, "v3a_editor_new_proposal")
        else:
            proposal.save(force_insert=True)
        audit(proposal, actor, "v2_proposal_created")
    _insert_targets(proposal, targets)
    if payload.get("correction_id") is not None:
        from .bridges import stage_correction
        stage_correction(proposal, payload["correction_id"])
    return proposal


def edit(proposal, actor, *, title, note, payload, expected_digest=None):
    authorize(actor, ROLE_DATA_EDITOR)
    if proposal.is_frozen or proposal.status != DataProposal.STATUS_DRAFT:
        _raise_err("proposal_frozen", "Only a draft can be edited.", status_code=409)
    if expected_digest is not None and proposal.payload_hash != expected_digest:
        _raise_err(
            "version_conflict",
            "This draft changed on the server after you opened it. Reload the proposal before saving.",
            status_code=409,
        )
    if title is not None:
        proposal.title = title.strip()[:255] or proposal.title
    if note is not None:
        proposal.summary_note = note
    proposal.edited_by_user_ids = sorted(_proposal_contributors(proposal) | {actor.pk})
    save_proposal_fields(proposal, ["title", "summary_note", "edited_by_user_ids", "updated_at"])
    if payload is not None:
        stage_targets(proposal, payload)
    audit(proposal, actor, "v2_proposal_edited")
    return proposal


def submit(proposal, actor):
    authorize(actor, ROLE_DATA_EDITOR)
    if proposal.status == DataProposal.STATUS_IN_REVIEW and proposal.submitted_by_id == actor.pk:
        return proposal
    if proposal.status != DataProposal.STATUS_DRAFT or proposal.payload_hash != digest(proposal.proposed_payload):
        _raise_err("invalid_transition", "A current draft is required.", status_code=409)
    validate_payload(proposal.proposed_payload)
    proposal.is_frozen = True
    proposal.status = DataProposal.STATUS_IN_REVIEW
    proposal.submitted_by = actor
    proposal.submitted_at = timezone.now()
    save_proposal_fields(proposal, ["is_frozen", "status", "submitted_by", "submitted_at", "updated_at"])
    audit(proposal, actor, "v2_proposal_submitted")
    return proposal


def review(proposal, actor, decision, note):
    authorize(actor, ROLE_DATA_REVIEWER)
    if actor.pk in _proposal_contributors(proposal) or actor.pk == proposal.submitted_by_id:
        _raise_err("independent_review_required", "A separate CMS reviewer must decide this proposal.", status_code=403)
    if proposal.status != DataProposal.STATUS_IN_REVIEW or proposal.payload_hash != digest(proposal.proposed_payload):
        _raise_err("invalid_transition", "The frozen proposal must be in review.", status_code=409)
    if decision not in {DataProposal.STATUS_APPROVED, DataProposal.STATUS_REJECTED,
                        DataProposal.STATUS_CHANGES_REQUESTED} or not (note or "").strip():
        raise ValidationError("Choose a review decision and record a reason.")
    if decision == DataProposal.STATUS_APPROVED:
        from .publication import preview_evidence
        preview_evidence(proposal)
    proposal.status = decision
    proposal.reviewed_by = actor
    proposal.reviewed_at = timezone.now()
    proposal.review_note = note.strip()
    save_proposal_fields(proposal, ["status", "reviewed_by", "reviewed_at", "review_note", "updated_at"])
    audit(proposal, actor, "v2_proposal_reviewed", reason=proposal.review_note, metadata={"decision": decision})
    return proposal, None


def reconcile(proposal, actor, payload, *, title=None, note=None, expected_digest=None):
    authorize(actor, ROLE_DATA_EDITOR)
    if proposal.status not in {DataProposal.STATUS_CONFLICT, DataProposal.STATUS_CHANGES_REQUESTED}:
        _raise_err("invalid_transition", "Only a conflicted or returned proposal can be revised.", status_code=409)
    if expected_digest is not None and proposal.payload_hash != expected_digest:
        _raise_err(
            "version_conflict",
            "This proposal changed on the server after you opened it. Reload the proposal before revising.",
            status_code=409,
        )
    resolved_title = title.strip()[:255] if isinstance(title, str) and title.strip() else proposal.title
    resolved_note = note if isinstance(note, str) else proposal.summary_note
    child = create_draft(actor, payload, title=resolved_title, note=resolved_note,
                         source="studio" if proposal.source_type == "research" else proposal.source_type, parent=proposal)
    proposal.status = DataProposal.STATUS_SUPERSEDED
    save_proposal_fields(proposal, ["status", "updated_at"])
    audit(proposal, actor, "v2_proposal_superseded", metadata={"replacement": child.pk})
    return child
