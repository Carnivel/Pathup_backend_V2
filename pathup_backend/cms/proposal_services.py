import hashlib
import json
import re
from urllib.parse import urlparse
from django.db import connection, transaction
from django.db.models import Q
from django.utils import timezone

from colleges.catalog_apply import (
    CatalogConflictError,
    CoreCatalogApplyService,
    normalize_course_key,
    snapshot_college,
    snapshot_college_course,
    snapshot_course,
    validate_fee_schedule_payload,
)
from colleges.models import College, CollegeCorrectionReport, CollegeCourse, Course, CourseAlias

from .models import (
    CMSNotification,
    CoreVersionSnapshot,
    DataProposal,
    EditorialAuditLog,
    ProposalEvidence,
    VerificationComment,
)
from .permissions import (
    ROLE_CONTENT_MANAGER,
    ROLE_DATA_EDITOR,
    ROLE_DATA_REVIEWER,
    ROLE_PUBLISHER,
    ROLE_SEO_MANAGER,
    ROLE_SUPER_ADMIN,
    get_user_cms_roles,
)
from .scoping import assert_states_authorized, get_user_region_scope
from .services import CMSError, format_actor_role_label, notify_other_super_admins

CONSEQUENTIAL_PROPOSAL_FIELDS = {
    'nirf_rank',
    'nirf_year',
    'accreditation_ids',
    'tuition_amount',
    'tuition_fee',
    'tuition_status',
    'seat_intake',
    'cutoff_rank',
    'placement_rate',
    'average_salary',
    'highest_salary',
}


def _raise_err(code: str, message: str, *, status_code: int = 400, details: dict | None = None):
    err = CMSError(message, details=details)
    err.code = code
    err.status_code = status_code
    raise err


def _lock_proposal(proposal_id):
    from pathup_backend.pilot import principal
    if connection.settings_dict["USER"] in {
        "pathup_v3a_editor", "pathup_v3a_reviewer", "pathup_v3a_web_editor", "pathup_v3a_web_reviewer",
        *(principal(role, rehearsal) for rehearsal in (True, False) for role in ("editor", "reviewer")),
    }:
        from core_v2.proposal import lock_scoped_proposal
        return lock_scoped_proposal(proposal_id)
    return DataProposal.objects.select_for_update().filter(pk=proposal_id).first()


def _hash_payload(data) -> str:
    return hashlib.sha256(json.dumps(data or {}, sort_keys=True, default=str).encode('utf-8')).hexdigest()


def _validate_evidence_url(url: str) -> str:
    cleaned = (url or '').strip()
    if not cleaned:
        return ''
    parsed = urlparse(cleaned)
    if parsed.scheme not in ('http', 'https') or not parsed.netloc:
        _raise_err(
            'invalid_source_url',
            'Evidence source URL must use http:// or https:// with a valid hostname.',
            status_code=400,
        )
    return cleaned[:500]


def _proposal_contributors(proposal: DataProposal) -> set[int]:
    ids = set()
    if proposal.created_by_id:
        ids.add(proposal.created_by_id)
    if proposal.submitted_by_id:
        ids.add(proposal.submitted_by_id)
    for uid in proposal.edited_by_user_ids or []:
        if isinstance(uid, int):
            ids.add(uid)
    return ids


def _append_contributor(proposal: DataProposal, actor) -> list[int]:
    current = [int(uid) for uid in (proposal.edited_by_user_ids or []) if str(uid).isdigit()]
    if actor and actor.id and actor.id not in current:
        current.append(actor.id)
    return current


def _is_privileged_super_admin_override(user, proposal: DataProposal, override_reason: str) -> bool:
    roles = get_user_cms_roles(user)
    if user.id not in _proposal_contributors(proposal):
        return False
    if ROLE_SUPER_ADMIN in roles or getattr(user, 'is_superuser', False):
        if len((override_reason or '').strip()) < 8:
            _raise_err(
                'override_reason_required',
                'Super Admin self-review or self-publish requires an emergency override_reason (>= 8 chars).',
                status_code=400,
            )
        return True
    _raise_err(
        'separation_of_duties',
        'Separation of duties: contributors/editors who authored or modified this proposal cannot approve or publish it.',
        status_code=403,
    )


def _create_evidence_rows(proposal: DataProposal, actor, evidence_items: list | None):
    if not evidence_items:
        return
    valid_source_types = dict(ProposalEvidence.SOURCE_TYPE_CHOICES)
    for item in evidence_items:
        if not isinstance(item, dict):
            continue
        field_path = (item.get('field_path') or 'general').strip()[:120]
        statement = (item.get('claim_statement') or '').strip()[:320]
        source_url = _validate_evidence_url(item.get('source_url') or '')
        src_type = (item.get('source_type') or 'official_website').strip()
        if src_type not in valid_source_types:
            src_type = 'official_website'
        asset_id = item.get('captured_asset_id') or None
        if not statement and not source_url and not asset_id:
            continue
        ProposalEvidence.objects.create(
            proposal=proposal,
            field_path=field_path,
            claim_statement=statement or f"Source verification for {field_path}",
            source_url=source_url,
            source_type=src_type,
            applicable_year=(item.get('applicable_year') or '')[:16],
            captured_asset_id=asset_id,
            created_by=actor,
        )


def scope_proposal_queryset(qs, user, state_field: str = 'target_state'):
    all_states, allowed_states = get_user_region_scope(user)
    if all_states:
        return qs
    if not allowed_states:
        return qs.none()
    state_q = Q()
    for st in allowed_states:
        state_q |= Q(**{f"{state_field}__iexact": st})
    return qs.filter(state_q)


def detect_college_duplicates(name: str, city: str = '', state: str = '', aicte_id: str = '', exclude_id: int | None = None) -> list[dict]:
    """Identify potential duplicate colleges by AICTE ID or normalized name + state match."""
    matches = []
    seen_ids = set()
    cleaned_aicte = (aicte_id or '').strip()
    if cleaned_aicte:
        qs = College.objects.filter(aicte_id=cleaned_aicte)
        if exclude_id:
            qs = qs.exclude(pk=exclude_id)
        for col in qs[:5]:
            seen_ids.add(col.id)
            matches.append({'id': col.id, 'name': col.name, 'city': col.city, 'state': col.state, 'reason': 'Exact AICTE ID match'})

    cleaned_name = re.sub(r'[^a-z0-9]+', ' ', (name or '').lower()).strip()
    if cleaned_name:
        tokens = [t for t in cleaned_name.split() if len(t) > 2]
        cand_qs = College.objects.all()
        if exclude_id:
            cand_qs = cand_qs.exclude(pk=exclude_id)
        if state:
            cand_qs = cand_qs.filter(state__iexact=state.strip())
        if tokens:
            cand_qs = cand_qs.filter(name__icontains=tokens[0])
        for col in cand_qs.only('id', 'name', 'city', 'state')[:50]:
            if col.id in seen_ids:
                continue
            cand_norm = re.sub(r'[^a-z0-9]+', ' ', col.name.lower()).strip()
            if cand_norm == cleaned_name or (cleaned_name in cand_norm and len(cleaned_name) >= 8):
                seen_ids.add(col.id)
                matches.append({
                    'id': col.id,
                    'name': col.name,
                    'city': col.city,
                    'state': col.state,
                    'reason': 'Normalized name & location similarity',
                })
    return matches[:10]


def detect_course_duplicates(degree_name: str = '', specialization_name: str = '', exclude_id: int | None = None) -> list[dict]:
    """Detect potential duplicate Course templates or merged CourseAliases using normalized labels."""
    norm = normalize_course_key(f"{degree_name} {specialization_name}")
    if not norm:
        return []
    matches = []
    qs = Course.objects.select_related('degree', 'specialization__stream')
    if exclude_id:
        qs = qs.exclude(pk=exclude_id)
    for c in qs:
        label = f"{c.degree.name if c.degree else ''} {c.specialization.name if c.specialization else ''}".strip()
        if normalize_course_key(label) == norm:
            matches.append({
                'id': c.id,
                'name': str(c),
                'slug': c.slug,
                'is_archived': bool(c.is_archived),
                'reason': 'Normalized degree + specialization equivalence',
            })
    for al in CourseAlias.objects.select_related('course', 'duplicate_of'):
        if normalize_course_key(al.alias_slug) == norm and al.duplicate_of_id != exclude_id:
            matches.append({
                'id': al.duplicate_of_id,
                'name': str(al.duplicate_of),
                'slug': al.duplicate_of.slug,
                'reason': f"Matches alias '{al.alias_slug}'",
            })
    return matches[:10]


def compute_course_blast_radius(course_id: int) -> dict:
    """Compute how many published colleges and active offerings depend on a shared Course template."""
    offerings = CollegeCourse.objects.filter(course_id=course_id, is_offered=True)
    pub_colleges = offerings.filter(college__status='completed', college__is_archived=False)
    states = sorted(
        {
            s for s in pub_colleges.values_list('college__state', flat=True)
            if (s or '').strip()
        }
    )
    return {
        'total_offerings': offerings.count(),
        'published_colleges_count': pub_colleges.values('college_id').distinct().count(),
        'states_affected': states,
        'warning': (
            f"Affects {pub_colleges.values('college_id').distinct().count()} published college(s) "
            f"and {offerings.count()} active offering(s)."
        ),
    }


def _assert_global_course_editor(actor):
    all_states, _ = get_user_region_scope(actor)
    roles = get_user_cms_roles(actor)
    if not (all_states or getattr(actor, 'is_superuser', False) or ROLE_SUPER_ADMIN in roles):
        _raise_err(
            'permission_denied',
            'Shared Course templates are global records and require All-Regions editorial scope.',
            status_code=403,
        )


@transaction.atomic
def create_data_proposal(
    *,
    target_type: str,
    action: str,
    actor,
    target_college_id: int | None = None,
    target_college_course_id: int | None = None,
    source_correction_report_id: int | None = None,
    title: str = '',
    summary_note: str = '',
    proposed_payload: dict | None = None,
    evidence_items: list | None = None,
    source_type: str = 'studio',
    batch_id: str = '',
) -> DataProposal:
    if target_type == 'core_v2':
        from core_v2.proposal import create
        return create(actor, proposed_payload, title=title, note=summary_note)
    roles = get_user_cms_roles(actor)
    if not (roles & {ROLE_DATA_EDITOR, ROLE_SEO_MANAGER, ROLE_CONTENT_MANAGER, ROLE_PUBLISHER, ROLE_SUPER_ADMIN}):
        _raise_err('permission_denied', 'Current role cannot author Core data proposals.', status_code=403)

    payload = dict(proposed_payload or {})
    target_college = None
    target_course = None
    target_cc = None
    target_state = ''
    base_version = None
    base_snapshot = {}

    if target_type == DataProposal.TARGET_COLLEGE:
        if action == 'create':
            target_state = (payload.get('state') or '').strip()
            if not (payload.get('name') or '').strip() or not target_state:
                _raise_err('validation_error', "Creating a college proposal requires 'name' and 'state'.", status_code=400)
        else:
            target_college = College.objects.filter(pk=target_college_id).first()
            if not target_college:
                _raise_err('not_found', 'Target college not found.', status_code=404)
            target_state = target_college.state or ''
            base_snapshot = snapshot_college(target_college)
            base_version = int(target_college.version or 1)
    elif target_type == DataProposal.TARGET_COLLEGE_COURSE:
        if action == 'create':
            target_college = College.objects.filter(pk=target_college_id or payload.get('college_id')).first()
            target_course = Course.objects.filter(pk=payload.get('course_id')).first()
            if not target_college or not target_course:
                _raise_err('validation_error', 'Both college and course must exist for a new offering proposal.', status_code=400)
            target_state = target_college.state or ''
            payload['college_id'] = target_college.id
            payload['course_id'] = target_course.id
        else:
            target_cc = CollegeCourse.objects.select_related('college', 'course').filter(pk=target_college_course_id).first()
            if not target_cc:
                _raise_err('not_found', 'Target college course offering not found.', status_code=404)
            target_college = target_cc.college
            target_course = target_cc.course
            target_state = target_college.state if target_college else ''
            base_snapshot = snapshot_college_course(target_cc)
            base_version = int(target_cc.version or 1)
    elif target_type == DataProposal.TARGET_COURSE:
        _assert_global_course_editor(actor)
        if action == 'create':
            deg_name = (payload.get('degree_name') or '').strip()
            spec_name = (payload.get('specialization_name') or '').strip()
            if (not deg_name and not payload.get('degree_id')) or (not spec_name and not payload.get('specialization_id')):
                _raise_err('validation_error', 'Creating a Course proposal requires degree and specialization.', status_code=400)
        else:
            target_course = Course.objects.select_related('degree', 'specialization__stream').filter(
                pk=payload.get('course_id') or target_college_id
            ).first()
            if not target_course:
                _raise_err('not_found', 'Target course template not found.', status_code=404)
            base_snapshot = snapshot_course(target_course)
            base_version = int(target_course.version or 1)
    else:
        _raise_err('unsupported_target', f"Unsupported target_type '{target_type}'.", status_code=400)

    if target_type != DataProposal.TARGET_COURSE:
        assert_states_authorized(actor, target_state)

    # Enforce SEO Manager field scope when they do not hold Data Editor / Super Admin
    if roles == {ROLE_SEO_MANAGER} and target_type == DataProposal.TARGET_COLLEGE:
        allowed_seo_keys = {'seo_title', 'seo_description', 'slug'}
        disallowed = set(payload.keys()) - allowed_seo_keys
        if disallowed:
            _raise_err(
                'permission_denied',
                f"SEO Manager may only propose metadata/slug updates (disallowed fields: {sorted(disallowed)}).",
                status_code=403,
            )

    if source_correction_report_id:
        cr = CollegeCorrectionReport.objects.filter(pk=source_correction_report_id).first()
        if cr and cr.status == 'pending':
            cr.status = 'reviewed'
            cr.save(update_fields=['status'])

    resolved_title = (title or '').strip()
    if not resolved_title:
        if target_college:
            resolved_title = f"{action.replace('_', ' ').title()}: {target_college.name}"
        elif target_course:
            resolved_title = f"{action.replace('_', ' ').title()}: {target_course}"
        elif target_type == DataProposal.TARGET_COURSE:
            resolved_title = f"Create Course: {payload.get('degree_name', '')} {payload.get('specialization_name', '')}".strip()
        else:
            resolved_title = f"Create College: {payload.get('name', 'Untitled')}"

    proposal = DataProposal.objects.create(
        target_type=target_type,
        action=action,
        status=DataProposal.STATUS_DRAFT,
        source_type=source_type,
        target_college=target_college,
        target_course=target_course,
        target_college_course=target_cc,
        source_correction_report_id=source_correction_report_id,
        target_state=target_state,
        title=resolved_title[:255],
        summary_note=(summary_note or '').strip(),
        base_core_version=base_version,
        base_snapshot=base_snapshot,
        proposed_payload=payload,
        edited_by_user_ids=[actor.id] if actor and actor.id else [],
        created_by=actor,
        batch_id=batch_id[:64],
    )

    _create_evidence_rows(proposal, actor, evidence_items)

    EditorialAuditLog.objects.create(
        actor=actor,
        actor_username=actor.username,
        actor_role=format_actor_role_label(roles, is_superuser=bool(getattr(actor, 'is_superuser', False))),
        action='data_proposal_created',
        proposal_id=proposal.id,
        target_type=proposal.target_type,
        target_id=target_cc.id if target_cc else (target_college.id if target_college else None),
        reason=resolved_title,
        metadata={'action': action, 'state': target_state, 'source_type': source_type},
    )
    return proposal


def _assert_proposal_scope(actor, proposal: DataProposal):
    if proposal.target_type == DataProposal.TARGET_COURSE:
        _assert_global_course_editor(actor)
    else:
        assert_states_authorized(actor, proposal.target_state)


@transaction.atomic
def save_draft_proposal(
    proposal_id: int,
    actor,
    *,
    title: str | None = None,
    summary_note: str | None = None,
    proposed_payload: dict | None = None,
    evidence_items: list | None = None,
) -> DataProposal:
    proposal = _lock_proposal(proposal_id)
    if not proposal:
        _raise_err('not_found', 'Proposal not found.', status_code=404)
    if proposal.target_type == 'core_v2':
        from core_v2.proposal import edit
        return edit(proposal, actor, title=title, note=summary_note, payload=proposed_payload)
    if proposal.is_frozen or proposal.status != DataProposal.STATUS_DRAFT:
        _raise_err(
            'proposal_frozen',
            f"Proposal #{proposal.id} is frozen in status '{proposal.status}' and cannot be edited directly.",
            status_code=409,
        )

    _assert_proposal_scope(actor, proposal)

    if title is not None:
        proposal.title = title.strip()[:255] or proposal.title
    if summary_note is not None:
        proposal.summary_note = summary_note.strip()
    if proposed_payload is not None:
        if proposal.target_type == DataProposal.TARGET_COLLEGE and proposal.action == 'create':
            new_state = (proposed_payload.get('state') or proposal.target_state).strip()
            assert_states_authorized(actor, new_state)
            proposal.target_state = new_state
        proposal.proposed_payload = dict(proposed_payload)

    proposal.edited_by_user_ids = _append_contributor(proposal, actor)
    proposal.save()

    if evidence_items is not None:
        # Replace unverified draft evidence when explicitly passed as array
        proposal.evidences.filter(is_frozen=False).delete()
        _create_evidence_rows(proposal, actor, evidence_items)

    return proposal


@transaction.atomic
def submit_proposal_for_review(proposal_id: int, actor) -> DataProposal:
    proposal = _lock_proposal(proposal_id)
    if not proposal:
        _raise_err('not_found', 'Proposal not found.', status_code=404)
    if proposal.target_type == 'core_v2':
        from core_v2.proposal import submit
        return submit(proposal, actor)
    if proposal.status != DataProposal.STATUS_DRAFT:
        _raise_err('invalid_transition', f"Only DRAFT proposals can be submitted (status: {proposal.status}).", status_code=409)

    _assert_proposal_scope(actor, proposal)

    payload = dict(proposal.proposed_payload or {})
    if proposal.target_type == DataProposal.TARGET_COLLEGE_COURSE and proposal.action != 'remove_offering':
        try:
            # Structural check at submit (confirmed_zero verification re-checked strictly at approve/publish)
            if any(k in payload for k in ('tuition_status', 'tuition_amount', 'tuition_fee', 'hostel_status')):
                validate_fee_schedule_payload(payload, has_verified_evidence=True)
        except Exception as exc:
            _raise_err('validation_error', str(exc), status_code=400)

    # Require supporting evidence on consequential numeric/status changes
    changed_keys = {
        k for k, v in payload.items()
        if v != (proposal.base_snapshot or {}).get(k)
    }
    consequential_touched = changed_keys & CONSEQUENTIAL_PROPOSAL_FIELDS
    if proposal.action in ('create', 'update') and consequential_touched and not proposal.evidences.exists():
        _raise_err(
            'missing_evidence',
            f"Attach at least one source citation/evidence before submitting changes to {', '.join(sorted(consequential_touched))}.",
            status_code=400,
        )

    now = timezone.now()
    proposal.payload_hash = _hash_payload(payload)
    proposal.is_frozen = True
    proposal.status = DataProposal.STATUS_IN_REVIEW
    proposal.submitted_by = actor
    proposal.submitted_at = now
    proposal.edited_by_user_ids = _append_contributor(proposal, actor)
    proposal.save()

    for ev in proposal.evidences.all():
        ev_digest = _hash_payload({
            'field_path': ev.field_path,
            'claim_statement': ev.claim_statement,
            'source_url': ev.source_url,
            'source_type': ev.source_type,
            'applicable_year': ev.applicable_year,
            'captured_asset_id': ev.captured_asset_id,
        })
        ev.is_frozen = True
        ev.evidence_hash = ev_digest
        ev.save(update_fields=['is_frozen', 'evidence_hash'])

    EditorialAuditLog.objects.create(
        actor=actor,
        actor_username=actor.username,
        actor_role=format_actor_role_label(get_user_cms_roles(actor), is_superuser=bool(getattr(actor, 'is_superuser', False))),
        action='data_proposal_submitted',
        proposal_id=proposal.id,
        target_type=proposal.target_type,
        target_id=proposal.target_college_course_id or proposal.target_college_id or proposal.target_course_id,
        reason=proposal.summary_note or proposal.title,
        metadata={'payload_hash': proposal.payload_hash, 'consequential_fields': sorted(consequential_touched)},
    )
    return proposal


@transaction.atomic
def verify_proposal_evidence(evidence_id: int, reviewer, *, is_verified: bool = True, override_reason: str = '') -> ProposalEvidence:
    ev = ProposalEvidence.objects.select_related('proposal').select_for_update().filter(pk=evidence_id).first()
    if not ev:
        _raise_err('not_found', 'Proposal evidence not found.', status_code=404)

    roles = get_user_cms_roles(reviewer)
    if not (roles & {ROLE_DATA_REVIEWER, ROLE_CONTENT_MANAGER, ROLE_PUBLISHER, ROLE_SUPER_ADMIN}):
        _raise_err('permission_denied', 'Only Reviewers/Admins may verify evidence.', status_code=403)

    _assert_proposal_scope(reviewer, ev.proposal)
    _is_privileged_super_admin_override(reviewer, ev.proposal, override_reason)

    ev.is_verified = bool(is_verified)
    ev.verified_by = reviewer if is_verified else None
    ev.verified_at = timezone.now() if is_verified else None
    ev.save(update_fields=['is_verified', 'verified_by', 'verified_at'])
    return ev


@transaction.atomic
def decide_proposal_review(
    proposal_id: int,
    reviewer,
    *,
    decision: str,
    review_note: str = '',
    override_reason: str = '',
) -> tuple[DataProposal, DataProposal | None]:
    proposal = _lock_proposal(proposal_id)
    if not proposal:
        _raise_err('not_found', 'Proposal not found.', status_code=404)
    if proposal.target_type == 'core_v2':
        from core_v2.proposal import review
        return review(proposal, reviewer, decision, review_note)
    if proposal.status != DataProposal.STATUS_IN_REVIEW:
        _raise_err('invalid_transition', f"Proposal must be IN_REVIEW for decision (current: {proposal.status}).", status_code=409)

    roles = get_user_cms_roles(reviewer)
    if not (roles & {ROLE_DATA_REVIEWER, ROLE_CONTENT_MANAGER, ROLE_SUPER_ADMIN}):
        _raise_err('permission_denied', 'Data Reviewer or Super Admin role required to decide review.', status_code=403)

    _assert_proposal_scope(reviewer, proposal)
    is_override = _is_privileged_super_admin_override(reviewer, proposal, override_reason)

    if decision not in (DataProposal.STATUS_APPROVED, DataProposal.STATUS_CHANGES_REQUESTED, DataProposal.STATUS_REJECTED):
        _raise_err('validation_error', "Decision must be APPROVED, CHANGES_REQUESTED, or REJECTED.", status_code=400)

    cleaned_note = (review_note or '').strip()
    if decision in (DataProposal.STATUS_CHANGES_REQUESTED, DataProposal.STATUS_REJECTED) and not cleaned_note:
        _raise_err('validation_error', 'Review note is required when requesting changes or rejecting.', status_code=400)

    if decision == DataProposal.STATUS_APPROVED:
        unverified = proposal.evidences.filter(is_verified=False).count()
        if unverified > 0:
            _raise_err(
                'unverified_evidence',
                f"Verify all {unverified} attached evidence source(s) before approving this proposal.",
                status_code=400,
            )
        if proposal.target_type == DataProposal.TARGET_COLLEGE_COURSE and proposal.proposed_payload.get('tuition_status') == 'confirmed_zero':
            if not proposal.evidences.filter(is_verified=True).exists():
                _raise_err(
                    'evidence_required',
                    "Confirmed zero tuition requires at least one verified ProposalEvidence citation.",
                    status_code=400,
                )

    now = timezone.now()
    proposal.status = decision
    proposal.reviewed_by = reviewer
    proposal.reviewed_at = now
    proposal.review_note = cleaned_note
    if override_reason:
        proposal.override_reason = override_reason.strip()
    proposal.save()

    next_draft = None
    if decision == DataProposal.STATUS_CHANGES_REQUESTED:
        next_draft = DataProposal.objects.create(
            target_type=proposal.target_type,
            action=proposal.action,
            status=DataProposal.STATUS_DRAFT,
            source_type=proposal.source_type,
            target_college=proposal.target_college,
            target_course=proposal.target_course,
            target_college_course=proposal.target_college_course,
            target_state=proposal.target_state,
            title=proposal.title,
            summary_note=proposal.summary_note,
            proposal_revision=proposal.proposal_revision + 1,
            parent_proposal=proposal,
            base_core_version=proposal.base_core_version,
            base_snapshot=proposal.base_snapshot,
            proposed_payload=dict(proposal.proposed_payload or {}),
            edited_by_user_ids=list(proposal.edited_by_user_ids or []),
            created_by=proposal.created_by,
        )
        for ev in proposal.evidences.all():
            ProposalEvidence.objects.create(
                proposal=next_draft,
                field_path=ev.field_path,
                claim_statement=ev.claim_statement,
                source_url=ev.source_url,
                source_type=ev.source_type,
                applicable_year=ev.applicable_year,
                captured_asset=ev.captured_asset,
                created_by=ev.created_by,
            )

    if proposal.created_by_id and proposal.created_by_id != reviewer.id:
        CMSNotification.objects.create(
            recipient_id=proposal.created_by_id,
            category='verification',
            severity='warning' if decision != DataProposal.STATUS_APPROVED else 'info',
            title=f"Proposal {decision.replace('_', ' ').title()}: {proposal.title}",
            body=cleaned_note or f"{reviewer.username} marked proposal #{proposal.id} as {decision}.",
            link_path=f"/studio/verification?proposal={next_draft.id if next_draft else proposal.id}",
            metadata={'proposal_id': proposal.id, 'decision': decision},
        )

    if is_override:
        notify_other_super_admins(
            acting_user=reviewer,
            title=f"Super Admin self-review override on Proposal #{proposal.id}",
            body=f"{reviewer.username} performed {decision} on own proposal #{proposal.id}. Reason: {override_reason}",
            link_path='/studio/audit-logs',
        )

    EditorialAuditLog.objects.create(
        actor=reviewer,
        actor_username=reviewer.username,
        actor_role=format_actor_role_label(roles, is_superuser=bool(getattr(reviewer, 'is_superuser', False))),
        action=f"data_proposal_{decision.lower()}",
        proposal_id=proposal.id,
        target_type=proposal.target_type,
        target_id=proposal.target_college_course_id or proposal.target_college_id or proposal.target_course_id,
        reason=override_reason or cleaned_note or decision,
        metadata={'decision': decision, 'is_override': is_override, 'next_draft_id': next_draft.id if next_draft else None},
    )
    return proposal, next_draft


@transaction.atomic
def reconcile_conflicted_proposal(proposal_id: int, actor, *, resolved_payload: dict | None = None) -> DataProposal:
    """Create a fresh un-frozen DRAFT rebased onto live Core version after a 409 conflict."""
    proposal = _lock_proposal(proposal_id)
    if not proposal:
        _raise_err('not_found', 'Proposal not found.', status_code=404)
    if proposal.target_type == 'core_v2':
        from core_v2.proposal import reconcile
        return reconcile(proposal, actor, resolved_payload)
    if proposal.status != DataProposal.STATUS_CONFLICT:
        _raise_err('invalid_transition', 'Only CONFLICT proposals can be reconciled.', status_code=409)

    _assert_proposal_scope(actor, proposal)

    if proposal.target_type == DataProposal.TARGET_COLLEGE and proposal.target_college_id:
        live = College.objects.get(pk=proposal.target_college_id)
        live_snap = snapshot_college(live)
        live_ver = int(live.version or 1)
    elif proposal.target_type == DataProposal.TARGET_COLLEGE_COURSE and proposal.target_college_course_id:
        live = CollegeCourse.objects.get(pk=proposal.target_college_course_id)
        live_snap = snapshot_college_course(live)
        live_ver = int(live.version or 1)
    elif proposal.target_type == DataProposal.TARGET_COURSE and proposal.target_course_id:
        live = Course.objects.select_related('degree', 'specialization__stream').get(pk=proposal.target_course_id)
        live_snap = snapshot_course(live)
        live_ver = int(live.version or 1)
    else:
        _raise_err('validation_error', 'Conflicted target cannot be rebased.', status_code=400)

    merged_payload = dict(resolved_payload if resolved_payload is not None else proposal.proposed_payload or {})
    reconciled = DataProposal.objects.create(
        target_type=proposal.target_type,
        action=proposal.action,
        status=DataProposal.STATUS_DRAFT,
        source_type=proposal.source_type,
        target_college=proposal.target_college,
        target_course=proposal.target_course,
        target_college_course=proposal.target_college_course,
        target_state=proposal.target_state,
        title=f"{proposal.title} (Reconciled v{live_ver})"[:255],
        summary_note=proposal.summary_note,
        proposal_revision=proposal.proposal_revision + 1,
        parent_proposal=proposal,
        base_core_version=live_ver,
        base_snapshot=live_snap,
        proposed_payload=merged_payload,
        edited_by_user_ids=_append_contributor(proposal, actor),
        created_by=actor,
    )
    for ev in proposal.evidences.all():
        ProposalEvidence.objects.create(
            proposal=reconciled,
            field_path=ev.field_path,
            claim_statement=ev.claim_statement,
            source_url=ev.source_url,
            source_type=ev.source_type,
            applicable_year=ev.applicable_year,
            captured_asset=ev.captured_asset,
            created_by=ev.created_by,
        )

    EditorialAuditLog.objects.create(
        actor=actor,
        actor_username=actor.username,
        actor_role=format_actor_role_label(get_user_cms_roles(actor), is_superuser=bool(getattr(actor, 'is_superuser', False))),
        action='data_proposal_reconciled',
        proposal_id=reconciled.id,
        target_type=reconciled.target_type,
        target_id=reconciled.target_college_course_id or reconciled.target_college_id,
        reason=f"Rebased conflicted proposal #{proposal.id} onto live Core v{live_ver}.",
        metadata={'source_conflict_id': proposal.id, 'live_base_version': live_ver},
    )
    return reconciled


def publish_data_proposal(proposal_id: int, publisher, *, override_reason: str = '',
                          idempotency_key: str | None = None, expected_digest: str | None = None) -> dict:
    proposal = DataProposal.objects.filter(pk=proposal_id).first()
    if not proposal:
        _raise_err('not_found', 'Proposal not found.', status_code=404)
    if proposal.target_type == 'core_v2':
        from core_v2.publication import publish
        return publish(proposal_id, publisher, idempotency_key=idempotency_key, expected_digest=expected_digest)

    roles = get_user_cms_roles(publisher)
    if not (roles & {ROLE_PUBLISHER, ROLE_SUPER_ADMIN}):
        _raise_err('permission_denied', 'Only Publisher or Super Admin can publish Core changes.', status_code=403)

    _assert_proposal_scope(publisher, proposal)
    is_override = _is_privileged_super_admin_override(publisher, proposal, override_reason)

    try:
        res = CoreCatalogApplyService.apply_proposal(
            proposal_id,
            publisher,
            expected_base_version=proposal.base_core_version,
            override_reason=override_reason,
        )
    except CatalogConflictError as exc:
        DataProposal.objects.filter(pk=proposal_id).update(
            status=DataProposal.STATUS_CONFLICT,
            conflict_context=exc.conflict_context,
            updated_at=timezone.now(),
        )
        _raise_err(
            'version_conflict',
            str(exc),
            status_code=409,
            details=exc.conflict_context,
        )
    except Exception as exc:
        _raise_err('publish_error', str(exc), status_code=400)

    if is_override:
        notify_other_super_admins(
            acting_user=publisher,
            title=f"Super Admin self-publish override on Proposal #{proposal.id}",
            body=f"{publisher.username} published own proposal #{proposal.id}. Reason: {override_reason}",
            link_path='/studio/audit-logs',
        )
    return res


def publish_owner_direct_proposal(proposal_id: int, actor, *, idempotency_key: str | None = None,
                                  expected_digest: str | None = None, override_reason: str = '') -> dict:
    """Explicitly authorized Super Admin direct publication for manual studio Core V2 proposals."""
    proposal = DataProposal.objects.filter(pk=proposal_id).first()
    if not proposal:
        _raise_err('not_found', 'Proposal not found.', status_code=404)
    if proposal.target_type != 'core_v2':
        _raise_err('unsupported_target', 'Owner direct publication is only supported for Core V2 catalog proposals.')
    from core_v2.publication import publish_owner_direct
    return publish_owner_direct(
        proposal_id,
        actor,
        idempotency_key=idempotency_key,
        expected_digest=expected_digest,
        override_reason=override_reason,
    )


@transaction.atomic
def approve_and_publish_proposal(proposal_id: int, actor, *, review_note: str = '', override_reason: str = '') -> dict:
    """For users holding BOTH Data Reviewer + Publisher (and non-contributor) to complete Screen 9 one-click flow."""
    roles = get_user_cms_roles(actor)
    if not ((ROLE_DATA_REVIEWER in roles and ROLE_PUBLISHER in roles) or ROLE_SUPER_ADMIN in roles):
        _raise_err(
            'permission_denied',
            'Approve & Publish requires holding both Data Reviewer and Publisher roles (or Super Admin override).',
            status_code=403,
        )
    proposal = DataProposal.objects.select_for_update().filter(pk=proposal_id).first()
    if not proposal:
        _raise_err('not_found', 'Proposal not found.', status_code=404)

    # Verify all remaining evidences cleanly only if reviewer holds dual authority & isn't a contributor
    _is_privileged_super_admin_override(actor, proposal, override_reason)
    if proposal.status == DataProposal.STATUS_IN_REVIEW:
        for ev in proposal.evidences.filter(is_verified=False):
            verify_proposal_evidence(ev.id, actor, is_verified=True, override_reason=override_reason)
        decide_proposal_review(
            proposal.id,
            actor,
            decision=DataProposal.STATUS_APPROVED,
            review_note=review_note or 'Approved and queued for immediate publication.',
            override_reason=override_reason,
        )
    return publish_data_proposal(proposal.id, actor, override_reason=override_reason)
