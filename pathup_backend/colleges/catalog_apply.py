import hashlib
import json
import logging
import re
from decimal import Decimal
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from .cache_version import bump_core_cache_version
from .models import (
    Accreditation,
    College,
    CollegeCourse,
    Course,
    CourseAlias,
    CoursePublicMapping,
    Degree,
    EntranceExam,
    Facility,
    OfferingFeeSchedule,
    Specialization,
    Stream,
    University,
    compute_normalized_annual_tuition,
)

logger = logging.getLogger(__name__)


def _canonical_json_hash(data) -> str:
    encoded = json.dumps(data, sort_keys=True, default=str).encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()


def _normalize_name(val: str) -> str:
    return re.sub(r'[^a-z0-9]+', ' ', (val or '').lower()).strip()


def compute_dict_diff(before: dict, after: dict) -> list[str]:
    """Return sorted top-level keys that differ between two snapshot dictionaries."""
    keys = set((before or {}).keys()) | set((after or {}).keys())
    return sorted(k for k in keys if (before or {}).get(k) != (after or {}).get(k))


def snapshot_college(college: College) -> dict:
    """Capture complete canonical state of a Core College for optimistic locks & rollback."""
    return {
        'id': college.id,
        'name': college.name,
        'slug': college.slug or '',
        'aicte_id': college.aicte_id or '',
        'city': college.city or '',
        'district': college.district or '',
        'state': college.state or '',
        'country': college.country or 'India',
        'address_line': college.address_line or '',
        'latitude': str(college.latitude) if college.latitude is not None else None,
        'longitude': str(college.longitude) if college.longitude is not None else None,
        'established_year': college.established_year,
        'university_id': college.university_id,
        'university_name': college.university.name if college.university else '',
        'ownership_type': college.ownership_type or 'Private',
        'description': college.description or '',
        'nirf_rank': college.nirf_rank,
        'nirf_year': college.nirf_year,
        'nirf_category': college.nirf_category or '',
        'website_url': college.website_url or '',
        'email': college.email or '',
        'phone_number': college.phone_number or '',
        'admissions_info': college.admissions_info or {},
        'scholarships_info': college.scholarships_info or [],
        'college_faqs': college.college_faqs or [],
        'placement_rate': str(college.placement_rate) if college.placement_rate is not None else None,
        'average_salary': str(college.average_salary) if college.average_salary is not None else None,
        'highest_salary': str(college.highest_salary) if college.highest_salary is not None else None,
        'placement_year': college.placement_year or '',
        'major_recruiters': college.major_recruiters or '',
        'placement_image_url': college.placement_image_url or '',
        'seo_title': college.seo_title or '',
        'seo_description': college.seo_description or '',
        'rating': str(college.rating) if college.rating is not None else None,
        'status': college.status,
        'is_archived': bool(college.is_archived),
        'next_review_date': college.next_review_date.isoformat() if college.next_review_date else None,
        'accreditation_ids': sorted(college.accreditations.values_list('id', flat=True)),
        'facility_ids': sorted(college.facilities.values_list('id', flat=True)),
        'version': int(college.version or 1),
    }


def snapshot_college_course(cc: CollegeCourse) -> dict:
    """Capture canonical state of a CollegeCourse offering and its current fee schedule."""
    current_sched = cc.fee_schedules.filter(is_current=True).order_by('-updated_at').first()
    return {
        'id': cc.id,
        'college_id': cc.college_id,
        'course_id': cc.course_id,
        'aicte_id': cc.aicte_id or '',
        'seat_intake': cc.seat_intake,
        'entrance_exam_id': cc.entrance_exam_id,
        'entrance_exam_requirements': cc.entrance_exam_requirements or '',
        'cutoff_rank': cc.cutoff_rank or '',
        'course_duration': str(cc.course_duration) if cc.course_duration is not None else None,
        'study_mode': cc.study_mode or 'Full-Time',
        'tuition_status': cc.tuition_status,
        'tuition_amount': str(cc.tuition_fee) if cc.tuition_fee is not None else None,
        'hostel_status': cc.hostel_status,
        'hostel_amount': str(cc.hostel_fee) if cc.hostel_fee is not None else None,
        'fee_billing_period': cc.fee_billing_period,
        'fee_academic_year': cc.fee_academic_year or '',
        'normalized_annual_tuition': (
            str(cc.normalized_annual_tuition) if cc.normalized_annual_tuition is not None else None
        ),
        'development_fee': str(current_sched.development_fee) if current_sched and current_sched.development_fee is not None else None,
        'exam_fee': str(current_sched.exam_fee) if current_sched and current_sched.exam_fee is not None else None,
        'other_fee': str(current_sched.other_fee) if current_sched and current_sched.other_fee is not None else None,
        'source_url': current_sched.source_url if current_sched else '',
        'placement_rate': str(cc.placement_rate) if cc.placement_rate is not None else None,
        'average_salary': str(cc.average_salary) if cc.average_salary is not None else None,
        'highest_salary': str(cc.highest_salary) if cc.highest_salary is not None else None,
        'is_offered': bool(cc.is_offered),
        'version': int(cc.version or 1),
    }


def normalize_course_key(text: str) -> str:
    """Normalize punctuation, abbreviations, and trailing stream suffixes for duplicate detection."""
    cleaned = (text or '').lower().strip()
    cleaned = cleaned.replace('&', ' and ')
    cleaned = re.sub(r'\bcomm\.?\b', 'communication', cleaned)
    cleaned = re.sub(r'\beng\.?\b', 'engineering', cleaned)
    cleaned = re.sub(r'\btech\.?\b', 'technology', cleaned)
    cleaned = re.sub(r'\b(b\.?\s*tech|bachelor of technology)\b', 'btech', cleaned)
    cleaned = re.sub(r'\b(m\.?\s*tech|master of technology)\b', 'mtech', cleaned)
    cleaned = re.sub(r'\b(b\.?\s*e\.?|bachelor of engineering)\b', 'be', cleaned)
    cleaned = re.sub(r'\b(b\.?\s*sc|bachelor of science)\b', 'bsc', cleaned)
    cleaned = re.sub(r'\b(m\.?\s*sc|master of science)\b', 'msc', cleaned)
    cleaned = re.sub(r'\b(b\.?\s*com|bachelor of commerce)\b', 'bcom', cleaned)
    cleaned = re.sub(r'\b(m\.?\s*com|master of commerce)\b', 'mcom', cleaned)
    cleaned = re.sub(r'\b(b\.?\s*a\.?|bachelor of arts)\b', 'ba', cleaned)
    cleaned = re.sub(r'\b(m\.?\s*a\.?|master of arts)\b', 'ma', cleaned)
    cleaned = re.sub(r'\b(b\.?\s*pharm|bachelor of pharmacy)\b', 'bpharm', cleaned)
    cleaned = re.sub(r'\b(ll\.?\s*b|bachelor of laws)\b', 'llb', cleaned)
    cleaned = re.sub(r'\baero\s+space\b', 'aerospace', cleaned)
    cleaned = re.sub(r'\bcomputer\s+science\s+and\s+engineering\b', 'computer science', cleaned)
    cleaned = re.sub(r'\bai\s+and\s+ds\b', 'artificial intelligence and data science', cleaned)
    cleaned = re.sub(r'\b(engineering|technology)\b', '', cleaned)
    cleaned = re.sub(r'[^a-z0-9]+', '', cleaned)
    return cleaned


def snapshot_course(course: Course) -> dict:
    """Capture canonical state of a shared Core Course template for versioning, diffing & rollback."""
    deg = course.degree
    spec = course.specialization
    stream = spec.stream if spec else None
    return {
        'id': course.id,
        'degree_id': course.degree_id,
        'degree_name': deg.name if deg else '',
        'specialization_id': course.specialization_id,
        'specialization_name': spec.name if spec else '',
        'stream_id': stream.id if stream else None,
        'stream_name': stream.name if stream else '',
        'duration_years': str(course.duration_years) if course.duration_years is not None else '4.0',
        'slug': course.slug or '',
        'overview_summary': course.overview_summary or '',
        'eligibility_summary': course.eligibility_summary or '',
        'career_outcomes': list(course.career_outcomes or []),
        'is_archived': bool(course.is_archived),
        'public_course_ids': list(
            course.public_mappings.filter(is_active=True).values_list('public_course_id', flat=True)
        ),
        'alias_slugs': list(course.aliases.values_list('alias_slug', flat=True)),
        'version': int(course.version or 1),
    }


def validate_fee_schedule_payload(payload: dict, *, has_verified_evidence: bool = False) -> dict:
    """
    Normalize & enforce invariant fee rules:
      - confirmed_zero requires amount == 0 AND verified evidence citation
      - known requires amount > 0
      - unknown / on_enquiry requires amount == None
    """
    t_status = (payload.get('tuition_status') or 'unknown').strip()
    valid_t = {'known', 'confirmed_zero', 'unknown', 'on_enquiry'}
    if t_status not in valid_t:
        raise ValidationError(f"Invalid tuition_status '{t_status}'.")

    b_period = (payload.get('fee_billing_period') or payload.get('billing_period') or 'per_year').strip()
    if b_period not in {'per_year', 'per_semester', 'total_program', 'one_time'}:
        raise ValidationError(f"Invalid billing period '{b_period}'.")

    raw_t_amt = payload.get('tuition_amount', payload.get('tuition_fee'))
    if raw_t_amt in ('', None):
        t_amt = None
    else:
        t_amt = Decimal(str(raw_t_amt))

    if t_status == 'confirmed_zero':
        if t_amt is None:
            t_amt = Decimal('0.00')
        if t_amt != Decimal('0'):
            raise ValidationError("confirmed_zero tuition_status requires tuition_amount of 0.00.")
        if not has_verified_evidence:
            raise ValidationError(
                "confirmed_zero fee claims require verified supporting evidence before approval/publish."
            )
    elif t_status == 'known':
        if t_amt is None or t_amt <= Decimal('0'):
            raise ValidationError("known tuition_status requires a positive tuition_amount > 0.")
    else:
        t_amt = None

    h_status = (payload.get('hostel_status') or 'unknown').strip()
    if h_status not in {'known', 'confirmed_zero', 'unknown', 'not_applicable'}:
        raise ValidationError(f"Invalid hostel_status '{h_status}'.")

    raw_h_amt = payload.get('hostel_amount', payload.get('hostel_fee'))
    if raw_h_amt in ('', None):
        h_amt = None
    else:
        h_amt = Decimal(str(raw_h_amt))

    if h_status == 'confirmed_zero':
        h_amt = Decimal('0.00') if h_amt is None else h_amt
        if h_amt != Decimal('0'):
            raise ValidationError("confirmed_zero hostel_status requires hostel_amount of 0.00.")
    elif h_status == 'known':
        if h_amt is None or h_amt <= Decimal('0'):
            raise ValidationError("known hostel_status requires a positive hostel_amount > 0.")
    else:
        h_amt = None

    return {
        'tuition_status': t_status,
        'tuition_amount': t_amt,
        'hostel_status': h_status,
        'hostel_amount': h_amt,
        'billing_period': b_period,
        'academic_year': (payload.get('fee_academic_year') or payload.get('academic_year') or '').strip()[:16] or '2026-27',
    }


def _dec_or_none(val):
    if val in ('', None):
        return None
    return Decimal(str(val))


def _int_or_none(val):
    if val in ('', None):
        return None
    return int(val)


def _date_or_none(val):
    if not val:
        return None
    from django.utils.dateparse import parse_date
    return parse_date(str(val)[:10])


class CatalogConflictError(Exception):
    def __init__(self, message: str, conflict_context: dict):
        super().__init__(message)
        self.conflict_context = conflict_context


class CoreCatalogApplyService:
    """
    Single canonical transactional entrypoint for all live mutations to Core catalog tables
    (`colleges_college`, `colleges_course`, `colleges_collegecourse`, `colleges_offeringfeeschedule`).
    Guarantees pessimistic row locking, optimistic version concurrency checking,
    immutable CoreVersionSnapshot capture, EditorialAuditLog append, and DeliveryOutboxEvent emission.
    """

    @classmethod
    @transaction.atomic
    def apply_proposal(
        cls,
        proposal_id: int,
        actor,
        *,
        expected_base_version: int | None = None,
        override_reason: str = '',
    ) -> dict:
        from cms.models import (
            CMSNotification,
            CoreVersionSnapshot,
            DataProposal,
            DeliveryOutboxEvent,
            EditorialAuditLog,
        )
        from cms.outbox import schedule_outbox_delivery
        from cms.webhooks import queue_webhooks_for_event
        from .search_service import record_search_mutation

        proposal = DataProposal.objects.select_for_update().get(pk=proposal_id)

        if proposal.status == DataProposal.STATUS_PUBLISHED:
            return {
                'already_published': True,
                'proposal_id': proposal.id,
                'target_type': proposal.target_type,
                'target_id': (
                    proposal.target_college_id
                    or proposal.target_college_course_id
                    or proposal.target_course_id
                ),
            }

        if proposal.status not in (DataProposal.STATUS_APPROVED,):
            raise ValidationError(
                f"Only APPROVED proposals can be published cleanly (current status: {proposal.status})."
            )

        now = timezone.now()
        payload = dict(proposal.proposed_payload or {})
        outbox_events = []
        affected_college_ids = set()

        if proposal.target_type == DataProposal.TARGET_COLLEGE:
            target, new_snapshot, prev_version = cls._apply_college_mutation(
                proposal,
                payload,
                expected_base_version=expected_base_version,
                now=now,
            )
            target_id = target.id
            affected_college_ids.add(target.id)
            if target.status == 'completed' and not target.is_archived:
                outbox_events.append((DeliveryOutboxEvent.EVENT_MEILI_UPSERT, {'college_id': target.id}, f"meili:col:{target.id}:v{target.version}"))
                record_search_mutation([target.id], action='upsert')
            else:
                outbox_events.append((DeliveryOutboxEvent.EVENT_MEILI_DELETE, {'college_id': target.id}, f"meili_del:col:{target.id}:v{target.version}"))
                record_search_mutation([target.id], action='delete')
            revalidate_paths = ['/colleges', '/compare', '/fee-atlas', '/predictor', '/sitemap.xml']
            if target.slug:
                revalidate_paths.append(f"/colleges/{target.slug}")
            outbox_events.append((DeliveryOutboxEvent.EVENT_NEXT_REVALIDATE, {'paths': revalidate_paths}, f"next:col:{target.id}:v{target.version}"))

        elif proposal.target_type == DataProposal.TARGET_COLLEGE_COURSE:
            has_verified_ev = proposal.evidences.filter(is_verified=True).exists()
            target, new_snapshot, prev_version = cls._apply_college_course_mutation(
                proposal,
                payload,
                expected_base_version=expected_base_version,
                has_verified_evidence=has_verified_ev,
                now=now,
            )
            target_id = target.id
            if target.college_id:
                affected_college_ids.add(target.college_id)
                College.objects.filter(pk=target.college_id).update(updated_at=now)
                parent_col = College.objects.filter(pk=target.college_id).first()
                if parent_col and parent_col.status == 'completed' and not parent_col.is_archived:
                    outbox_events.append((DeliveryOutboxEvent.EVENT_MEILI_UPSERT, {'college_id': parent_col.id}, f"meili:col:{parent_col.id}:cc{target.id}:v{target.version}"))
                    record_search_mutation([parent_col.id], action='upsert')
                if parent_col and parent_col.slug:
                    outbox_events.append((DeliveryOutboxEvent.EVENT_NEXT_REVALIDATE, {'paths': [f"/colleges/{parent_col.slug}", '/compare', '/fee-atlas', '/predictor']}, f"next:cc:{target.id}:v{target.version}"))

        elif proposal.target_type == DataProposal.TARGET_COURSE:
            target, new_snapshot, prev_version, col_ids = cls._apply_course_mutation(
                proposal,
                payload,
                expected_base_version=expected_base_version,
                now=now,
            )
            target_id = target.id
            affected_college_ids.update(col_ids)
            revalidate_paths = ['/courses', '/sitemap.xml']
            if target.slug:
                revalidate_paths.append(f"/courses/{target.slug}")
            for pub_id in new_snapshot.get('public_course_ids', []):
                revalidate_paths.append(f"/courses/{pub_id}")
            outbox_events.append((DeliveryOutboxEvent.EVENT_NEXT_REVALIDATE, {'paths': revalidate_paths}, f"next:crs:{target.id}:v{target.version}"))
            sorted_col_ids = sorted(col_ids)
            if sorted_col_ids:
                record_search_mutation(sorted_col_ids, action='upsert')
            for cid in sorted_col_ids:
                outbox_events.append((DeliveryOutboxEvent.EVENT_MEILI_UPSERT, {'college_id': cid}, f"meili:crs:{target.id}:col:{cid}:v{target.version}"))

        else:
            raise ValidationError(f"Unsupported target_type for publish: '{proposal.target_type}'.")

        # Always bump public core cache namespace and schedule SEO aggregate refresh
        outbox_events.append((DeliveryOutboxEvent.EVENT_CORE_CACHE_BUMP, {'namespace': 'colleges_public'}, f"cache:{proposal.id}:{now.timestamp()}"))
        if affected_college_ids:
            outbox_events.append((DeliveryOutboxEvent.EVENT_SEO_AGGREGATES, {'college_ids': sorted(affected_college_ids)}, f"seo:{proposal.id}:{now.timestamp()}"))

        # Mark proposal published atomically
        proposal.status = DataProposal.STATUS_PUBLISHED
        proposal.published_by = actor
        proposal.published_at = now
        if override_reason:
            proposal.override_reason = override_reason
        proposal.conflict_context = None
        proposal.save(
            update_fields=[
                'status',
                'published_by',
                'published_at',
                'override_reason',
                'conflict_context',
                'updated_at',
            ]
        )

        # Resolve linked public student correction report if present
        if proposal.source_correction_report_id:
            from .models import CollegeCorrectionReport
            CollegeCorrectionReport.objects.filter(pk=proposal.source_correction_report_id).update(status='resolved')

        # Immutable snapshot & audit log
        snapshot_row = CoreVersionSnapshot.objects.create(
            target_type=proposal.target_type,
            target_id=target_id,
            version=new_snapshot['version'],
            snapshot_data=new_snapshot,
            source='rollback' if proposal.source_type == 'rollback' else 'proposal_publish',
            proposal=proposal,
            actor=actor,
            reason=override_reason or proposal.summary_note or proposal.title,
        )

        from cms.permissions import get_user_cms_roles
        roles = get_user_cms_roles(actor) if actor else []
        changed_fields = compute_dict_diff(proposal.base_snapshot, new_snapshot)
        EditorialAuditLog.objects.create(
            actor=actor,
            actor_username=actor.username if actor else 'system',
            actor_role=','.join(roles),
            action='core_proposal_published',
            proposal_id=proposal.id,
            target_type=proposal.target_type,
            target_id=target_id,
            reason=override_reason or proposal.summary_note or proposal.title,
            metadata={
                'action': proposal.action,
                'from_version': prev_version,
                'to_version': new_snapshot['version'],
                'changed_fields': changed_fields,
                'snapshot_id': snapshot_row.id,
            },
        )

        created_outbox_ids = []
        for ev_type, ev_payload, d_key in outbox_events:
            ob = DeliveryOutboxEvent.objects.create(
                event_type=ev_type,
                dedupe_key=d_key[:160],
                payload=ev_payload,
                status=DeliveryOutboxEvent.STATUS_PENDING,
                next_retry_at=now,
            )
            created_outbox_ids.append(ob.id)

        if proposal.target_type == DataProposal.TARGET_COLLEGE and target.status == 'completed' and not target.is_archived:
            created_outbox_ids.extend(
                queue_webhooks_for_event(
                    'college.published',
                    f"college.published:col:{target.id}:v{target.version}",
                    {'college_id': target.id, 'slug': target.slug, 'version': target.version},
                )
            )

        # Notify proposer/contributors cleanly
        recipient_ids = {cid for cid in [proposal.created_by_id, proposal.submitted_by_id] if cid and cid != (actor.id if actor else None)}
        for rid in recipient_ids:
            CMSNotification.objects.create(
                recipient_id=rid,
                category='verification',
                severity='info',
                title=f"Proposal published: {proposal.title}",
                body=f"{actor.username if actor else 'Publisher'} published changes to {proposal.target_type} #{target_id} (v{new_snapshot['version']}).",
                link_path='/studio/verification',
                metadata={'proposal_id': proposal.id, 'target_id': target_id},
            )

        transaction.on_commit(lambda ids=list(created_outbox_ids): schedule_outbox_delivery(ids))
        # Bump durable version synchronously inside transaction as well so immediate reads see fresh cache namespace
        bump_core_cache_version('colleges_public')

        return {
            'proposal_id': proposal.id,
            'target_type': proposal.target_type,
            'target_id': target_id,
            'version': new_snapshot['version'],
            'snapshot_id': snapshot_row.id,
            'outbox_event_ids': created_outbox_ids,
        }

    @classmethod
    def _apply_college_mutation(cls, proposal, payload: dict, *, expected_base_version, now):
        from cms.models import DataProposal

        if proposal.action == 'create':
            name = (payload.get('name') or '').strip()
            city = (payload.get('city') or '').strip()
            state = (payload.get('state') or '').strip()
            aicte_id = (payload.get('aicte_id') or '').strip() or None
            if not name or not state:
                raise ValidationError("Creating a college requires 'name' and 'state'.")

            if aicte_id and College.objects.filter(aicte_id=aicte_id).exists():
                raise ValidationError(f"Duplicate AICTE ID detected: '{aicte_id}' already exists.")

            norm_new = _normalize_name(name)
            dup_candidates = College.objects.filter(state__iexact=state, city__iexact=city).values('id', 'name')
            for cand in dup_candidates:
                if _normalize_name(cand['name']) == norm_new:
                    raise ValidationError(
                        f"Potential duplicate college '{cand['name']}' (#{cand['id']}) already exists in {city}, {state}."
                    )

            college = College(
                name=name,
                city=city,
                district=(payload.get('district') or '').strip() or None,
                state=state,
                country=(payload.get('country') or 'India').strip(),
                aicte_id=aicte_id,
                status='completed',
                is_archived=False,
                version=1,
                last_verified_at=now,
            )
            cls._assign_college_fields(college, payload, now=now)
            college._skip_core_signals = True
            college.save()
            cls._sync_college_m2m(college, payload)
            proposal.target_college = college
            proposal.target_state = college.state
            proposal.save(update_fields=['target_college', 'target_state'])
            return college, snapshot_college(college), 0

        # Update / Archive / Unarchive existing College with optimistic concurrency check
        college = College.objects.select_for_update().filter(pk=proposal.target_college_id).first()
        if not college:
            raise ValidationError("Target College no longer exists.")

        exp_ver = expected_base_version if expected_base_version is not None else proposal.base_core_version
        live_snapshot = snapshot_college(college)
        if exp_ver is not None and int(college.version or 1) != int(exp_ver):
            conflict_ctx = {
                'live_version': int(college.version or 1),
                'expected_version': int(exp_ver),
                'changed_fields': compute_dict_diff(proposal.base_snapshot, live_snapshot),
                'base_snapshot': proposal.base_snapshot,
                'current_live_snapshot': live_snapshot,
                'proposed_payload': payload,
            }
            proposal.status = DataProposal.STATUS_CONFLICT
            proposal.conflict_context = conflict_ctx
            proposal.save(update_fields=['status', 'conflict_context', 'updated_at'])
            raise CatalogConflictError(
                f"Core College #{college.id} modified concurrently (expected v{exp_ver}, live v{college.version}).",
                conflict_ctx,
            )

        prev_ver = int(college.version or 1)
        if proposal.action == 'archive':
            college.is_archived = True
            college.archived_at = now
            college.status = 'draft'
        elif proposal.action == 'unarchive':
            college.is_archived = False
            college.archived_at = None
            college.status = payload.get('status') if payload.get('status') in ('draft', 'completed') else 'completed'
        else:
            cls._assign_college_fields(college, payload, now=now)
            if payload.get('status') in ('draft', 'completed'):
                college.status = payload['status']
            elif college.status == 'draft' and not college.is_archived:
                college.status = 'completed'

        college.last_verified_at = now
        college.version = prev_ver + 1
        college._skip_core_signals = True
        college.save()
        if proposal.action == 'update':
            cls._sync_college_m2m(college, payload)

        college.refresh_from_db()
        return college, snapshot_college(college), prev_ver

    @classmethod
    def _assign_college_fields(cls, college: College, payload: dict, *, now):
        scalar_str = [
            'name', 'city', 'district', 'state', 'country', 'address_line',
            'ownership_type', 'description', 'nirf_category', 'website_url',
            'email', 'phone_number', 'seo_title', 'seo_description',
        ]
        for field in scalar_str:
            if field in payload:
                val = payload[field]
                if field in ('district', 'website_url', 'email', 'phone_number'):
                    setattr(college, field, (val or '').strip() or None)
                else:
                    setattr(college, field, (val or '').strip())

        if 'slug' in payload and (payload['slug'] or '').strip():
            college.slug = payload['slug'].strip()[:255]
        if 'aicte_id' in payload:
            college.aicte_id = (payload['aicte_id'] or '').strip() or None
        if 'established_year' in payload:
            college.established_year = _int_or_none(payload['established_year'])
        if 'nirf_rank' in payload:
            college.nirf_rank = _int_or_none(payload['nirf_rank'])
        if 'nirf_year' in payload:
            college.nirf_year = _int_or_none(payload['nirf_year'])
        if 'latitude' in payload:
            college.latitude = _dec_or_none(payload['latitude'])
        if 'longitude' in payload:
            college.longitude = _dec_or_none(payload['longitude'])
        if 'rating' in payload:
            college.rating = _dec_or_none(payload['rating'])
        if 'next_review_date' in payload:
            college.next_review_date = _date_or_none(payload['next_review_date'])
        if 'university_id' in payload:
            college.university_id = _int_or_none(payload['university_id'])
        elif 'university_name' in payload and (payload['university_name'] or '').strip():
            uni, _ = University.objects.get_or_create(name=payload['university_name'].strip()[:255])
            college.university = uni

        if 'admissions_info' in payload and isinstance(payload['admissions_info'], dict):
            college.admissions_info = payload['admissions_info']
        if 'scholarships_info' in payload and isinstance(payload['scholarships_info'], list):
            college.scholarships_info = payload['scholarships_info']
        if 'college_faqs' in payload and isinstance(payload['college_faqs'], list):
            college.college_faqs = payload['college_faqs']
        if 'placement_rate' in payload:
            college.placement_rate = _dec_or_none(payload['placement_rate'])
        if 'average_salary' in payload:
            college.average_salary = _dec_or_none(payload['average_salary'])
        if 'highest_salary' in payload:
            college.highest_salary = _dec_or_none(payload['highest_salary'])
        if 'placement_year' in payload:
            college.placement_year = (str(payload['placement_year'] or '').strip())[:16]
        if 'major_recruiters' in payload:
            college.major_recruiters = str(payload['major_recruiters'] or '').strip()
        if 'placement_image_url' in payload:
            raw_img = str(payload['placement_image_url'] or '').strip()
            if raw_img and not (raw_img.startswith(('http://', 'https://', '/')) and not raw_img.startswith('//')):
                raise ValueError("placement_image_url must be a valid http(s) or relative path.")
            college.placement_image_url = raw_img[:500]

    @classmethod
    def _sync_college_m2m(cls, college: College, payload: dict):
        if 'accreditation_ids' in payload and isinstance(payload['accreditation_ids'], list):
            valid_acc = Accreditation.objects.filter(id__in=[int(i) for i in payload['accreditation_ids'] if str(i).isdigit()])
            college.accreditations.set(valid_acc)
        if 'facility_ids' in payload and isinstance(payload['facility_ids'], list):
            valid_fac = Facility.objects.filter(id__in=[int(i) for i in payload['facility_ids'] if str(i).isdigit()])
            college.facilities.set(valid_fac)

    @classmethod
    def _apply_college_course_mutation(
        cls,
        proposal,
        payload: dict,
        *,
        expected_base_version,
        has_verified_evidence: bool,
        now,
    ):
        from cms.models import DataProposal

        if proposal.action == 'create':
            col_id = _int_or_none(payload.get('college_id')) or proposal.target_college_id
            crs_id = _int_or_none(payload.get('course_id')) or proposal.target_course_id
            if not col_id or not crs_id:
                raise ValidationError("Creating an offering requires both college_id and course_id.")
            college = College.objects.select_for_update().filter(pk=col_id).first()
            course = Course.objects.filter(pk=crs_id).first()
            if not college or not course:
                raise ValidationError("Target College or Course does not exist.")
            if CollegeCourse.objects.filter(college=college, course=course).exists():
                raise ValidationError(f"Offering ({college.name} - {course}) already exists.")
            cc = CollegeCourse(college=college, course=course, is_offered=True, version=1)
            prev_ver = 0
        else:
            cc = (
                CollegeCourse.objects.select_for_update()
                .select_related('college', 'course')
                .filter(pk=proposal.target_college_course_id)
                .first()
            )
            if not cc:
                raise ValidationError("Target CollegeCourse offering no longer exists.")

            exp_ver = expected_base_version if expected_base_version is not None else proposal.base_core_version
            live_snap = snapshot_college_course(cc)
            if exp_ver is not None and int(cc.version or 1) != int(exp_ver):
                conflict_ctx = {
                    'live_version': int(cc.version or 1),
                    'expected_version': int(exp_ver),
                    'changed_fields': compute_dict_diff(proposal.base_snapshot, live_snap),
                    'base_snapshot': proposal.base_snapshot,
                    'current_live_snapshot': live_snap,
                    'proposed_payload': payload,
                }
                proposal.status = DataProposal.STATUS_CONFLICT
                proposal.conflict_context = conflict_ctx
                proposal.save(update_fields=['status', 'conflict_context', 'updated_at'])
                raise CatalogConflictError(
                    f"CollegeCourse #{cc.id} modified concurrently (expected v{exp_ver}, live v{cc.version}).",
                    conflict_ctx,
                )
            prev_ver = int(cc.version or 1)

        if proposal.action == 'remove_offering':
            cc.is_offered = False
            cc.version = prev_ver + 1
            cc._skip_core_signals = True
            cc.save()
            return cc, snapshot_college_course(cc), prev_ver

        # Update offering metadata
        if 'seat_intake' in payload:
            cc.seat_intake = _int_or_none(payload['seat_intake'])
        if 'entrance_exam_id' in payload:
            ex_id = _int_or_none(payload['entrance_exam_id'])
            cc.entrance_exam_id = ex_id if ex_id and EntranceExam.objects.filter(pk=ex_id).exists() else None
        if 'entrance_exam_requirements' in payload:
            cc.entrance_exam_requirements = (payload['entrance_exam_requirements'] or '').strip() or None
        if 'cutoff_rank' in payload:
            cc.cutoff_rank = (payload['cutoff_rank'] or '').strip()[:100] or None
        if 'course_duration' in payload:
            cc.course_duration = _dec_or_none(payload['course_duration'])
        if 'study_mode' in payload:
            cc.study_mode = (payload['study_mode'] or 'Full-Time').strip()[:30]
        if 'placement_rate' in payload:
            cc.placement_rate = _dec_or_none(payload['placement_rate'])
        if 'average_salary' in payload:
            cc.average_salary = _dec_or_none(payload['average_salary'])
        if 'highest_salary' in payload:
            cc.highest_salary = _dec_or_none(payload['highest_salary'])
        if 'aicte_id' in payload:
            cc.aicte_id = (payload['aicte_id'] or '').strip()[:50] or None

        cc.is_offered = True
        has_fee_fields = any(
            k in payload
            for k in (
                'tuition_status', 'tuition_amount', 'tuition_fee',
                'hostel_status', 'hostel_amount', 'hostel_fee',
                'fee_billing_period', 'billing_period', 'fee_academic_year', 'academic_year',
            )
        )
        if has_fee_fields:
            fee_norm = validate_fee_schedule_payload(payload, has_verified_evidence=has_verified_evidence)
            duration = cc.course_duration or (cc.course.duration_years if cc.course else Decimal('4.0'))
            norm_annual = None
            if fee_norm['tuition_status'] in ('known', 'confirmed_zero'):
                norm_annual = compute_normalized_annual_tuition(
                    fee_norm['tuition_amount'],
                    fee_norm['billing_period'],
                    duration,
                )

            cc.tuition_fee = fee_norm['tuition_amount']
            cc.hostel_fee = fee_norm['hostel_amount']
            cc.tuition_status = fee_norm['tuition_status']
            cc.hostel_status = fee_norm['hostel_status']
            cc.fee_billing_period = fee_norm['billing_period']
            cc.fee_academic_year = fee_norm['academic_year']
            cc.normalized_annual_tuition = norm_annual
            cc.version = (prev_ver + 1) if prev_ver else 1
            cc._skip_core_signals = True
            cc.save()

            OfferingFeeSchedule.objects.filter(college_course=cc, is_current=True).exclude(
                academic_year=fee_norm['academic_year']
            ).update(is_current=False)

            OfferingFeeSchedule.objects.update_or_create(
                college_course=cc,
                academic_year=fee_norm['academic_year'],
                defaults={
                    'billing_period': fee_norm['billing_period'],
                    'tuition_status': fee_norm['tuition_status'],
                    'tuition_amount': fee_norm['tuition_amount'],
                    'hostel_status': fee_norm['hostel_status'],
                    'hostel_amount': fee_norm['hostel_amount'],
                    'development_fee': _dec_or_none(payload.get('development_fee')),
                    'exam_fee': _dec_or_none(payload.get('exam_fee')),
                    'other_fee': _dec_or_none(payload.get('other_fee')),
                    'normalized_annual_tuition': norm_annual,
                    'is_current': True,
                    'source_url': (payload.get('fee_source_url') or payload.get('source_url') or '')[:500],
                    'source_proposal_id': proposal.id,
                    'verified_at': now,
                },
            )
        else:
            cc.version = (prev_ver + 1) if prev_ver else 1
            cc._skip_core_signals = True
            cc.save()

        if proposal.action == 'create':
            proposal.target_college_course = cc
            proposal.target_college = cc.college
            proposal.target_course = cc.course
            proposal.target_state = cc.college.state if cc.college else ''
            proposal.save(update_fields=['target_college_course', 'target_college', 'target_course', 'target_state'])

        cc.refresh_from_db()
        return cc, snapshot_college_course(cc), prev_ver

    @classmethod
    def _apply_course_mutation(cls, proposal, payload: dict, *, expected_base_version, now):
        from cms.models import DataProposal

        if proposal.action == 'create':
            deg_name = (payload.get('degree_name') or '').strip()
            spec_name = (payload.get('specialization_name') or '').strip()
            stream_name = (payload.get('stream_name') or 'General').strip()
            deg_id = _int_or_none(payload.get('degree_id'))
            spec_id = _int_or_none(payload.get('specialization_id'))

            deg = Degree.objects.filter(pk=deg_id).first() if deg_id else None
            if not deg and deg_name:
                deg, _ = Degree.objects.get_or_create(name=deg_name[:50])
            spec = Specialization.objects.filter(pk=spec_id).first() if spec_id else None
            if not spec and spec_name:
                stream_obj, _ = Stream.objects.get_or_create(name=stream_name[:100])
                spec, _ = Specialization.objects.get_or_create(
                    name=spec_name[:200],
                    defaults={'stream': stream_obj},
                )
            if not deg or not spec:
                raise ValidationError("Creating a Course template requires Degree and Specialization.")

            if Course.objects.filter(degree=deg, specialization=spec).exists():
                raise ValidationError(f"Course template '{deg.name} in {spec.name}' already exists.")

            norm_new = normalize_course_key(f"{deg.name} {spec.name}")
            if norm_new and not payload.get('allow_normalized_duplicate'):
                for existing in Course.objects.select_related('degree', 'specialization').filter(is_archived=False):
                    ex_label = f"{existing.degree.name if existing.degree else ''} {existing.specialization.name if existing.specialization else ''}"
                    if normalize_course_key(ex_label) == norm_new:
                        raise ValidationError(
                            f"Potential normalized duplicate Course '{ex_label.strip()}' (#{existing.id}) already exists."
                        )

            course = Course(
                degree=deg,
                specialization=spec,
                duration_years=_dec_or_none(payload.get('duration_years')) or Decimal('4.0'),
                overview_summary=(payload.get('overview_summary') or '').strip(),
                eligibility_summary=(payload.get('eligibility_summary') or '').strip(),
                career_outcomes=list(payload.get('career_outcomes') or []),
                is_archived=False,
                version=1,
            )
            if (payload.get('slug') or '').strip():
                course.slug = payload['slug'].strip()[:255]
            course.save()
            proposal.target_course = course
            proposal.save(update_fields=['target_course'])
            return course, snapshot_course(course), 0, set()

        course = (
            Course.objects.select_for_update()
            .select_related('degree', 'specialization__stream')
            .filter(pk=proposal.target_course_id)
            .first()
        )
        if not course:
            raise ValidationError("Target Course template no longer exists.")

        exp_ver = expected_base_version if expected_base_version is not None else proposal.base_core_version
        live_snap = snapshot_course(course)
        if exp_ver is not None and int(course.version or 1) != int(exp_ver):
            conflict_ctx = {
                'live_version': int(course.version or 1),
                'expected_version': int(exp_ver),
                'changed_fields': compute_dict_diff(proposal.base_snapshot, live_snap),
                'base_snapshot': proposal.base_snapshot,
                'current_live_snapshot': live_snap,
                'proposed_payload': payload,
            }
            proposal.status = DataProposal.STATUS_CONFLICT
            proposal.conflict_context = conflict_ctx
            proposal.save(update_fields=['status', 'conflict_context', 'updated_at'])
            raise CatalogConflictError(
                f"Core Course #{course.id} modified concurrently (expected v{exp_ver}, live v{course.version}).",
                conflict_ctx,
            )

        prev_ver = int(course.version or 1)
        if proposal.action == 'archive':
            course.is_archived = True
        elif proposal.action == 'unarchive':
            course.is_archived = False
        elif proposal.action == 'merge_alias':
            dup_id = _int_or_none(payload.get('duplicate_course_id'))
            if not dup_id or dup_id == course.id:
                raise ValidationError("merge_alias requires a distinct duplicate_course_id.")
            dup = Course.objects.select_for_update().filter(pk=dup_id).first()
            if not dup:
                raise ValidationError("Duplicate Course to merge no longer exists.")
            if dup.slug and not CourseAlias.objects.filter(alias_slug=dup.slug).exists():
                CourseAlias.objects.create(course=dup, duplicate_of=course, alias_slug=dup.slug)
            for cc in CollegeCourse.objects.filter(course=dup).select_for_update():
                if not CollegeCourse.objects.filter(college=cc.college, course=course).exists():
                    cc.course = course
                    cc._skip_core_signals = True
                    cc.save(update_fields=['course'])
            dup.is_archived = True
            dup.version = int(dup.version or 1) + 1
            dup.save(update_fields=['is_archived', 'version', 'updated_at'])
        else:
            if 'duration_years' in payload:
                course.duration_years = _dec_or_none(payload['duration_years']) or course.duration_years
            if 'overview_summary' in payload:
                course.overview_summary = (payload['overview_summary'] or '').strip()
            if 'eligibility_summary' in payload:
                course.eligibility_summary = (payload['eligibility_summary'] or '').strip()
            if 'career_outcomes' in payload and isinstance(payload['career_outcomes'], list):
                course.career_outcomes = payload['career_outcomes']
            if 'slug' in payload and (payload['slug'] or '').strip():
                course.slug = payload['slug'].strip()[:255]
            if 'degree_name' in payload and (payload['degree_name'] or '').strip():
                deg, _ = Degree.objects.get_or_create(name=payload['degree_name'].strip()[:50])
                course.degree = deg
            if 'specialization_name' in payload and (payload['specialization_name'] or '').strip():
                stream_name = (payload.get('stream_name') or '').strip()
                stream_obj = None
                if stream_name:
                    stream_obj, _ = Stream.objects.get_or_create(name=stream_name[:100])
                elif course.specialization and course.specialization.stream:
                    stream_obj = course.specialization.stream
                spec, _ = Specialization.objects.get_or_create(
                    name=payload['specialization_name'].strip()[:200],
                    defaults={'stream': stream_obj},
                )
                course.specialization = spec
            if 'is_archived' in payload:
                course.is_archived = bool(payload['is_archived'])

        course.version = prev_ver + 1
        course.save()
        course.refresh_from_db()

        affected_col_ids = set(
            CollegeCourse.objects.filter(
                course=course, is_offered=True, college__status='completed', college__is_archived=False
            ).values_list('college_id', flat=True)
        )
        return course, snapshot_course(course), prev_ver, affected_col_ids

    @classmethod
    @transaction.atomic
    def apply_direct_admin_change(cls, actor, target, changes: dict, reason: str) -> dict:
        """
        Audited emergency Superuser-only exception for Django Admin mutations.
        Enforces reason, snapshots state, emits outbox events, and notifies CMS governance roles.
        """
        from django.contrib.auth import get_user_model
        from cms.models import CMSNotification, CoreVersionSnapshot, DeliveryOutboxEvent, EditorialAuditLog
        from cms.outbox import schedule_outbox_delivery
        from cms.webhooks import queue_webhooks_for_event
        from .search_service import record_search_mutation

        if not actor or not getattr(actor, 'is_superuser', False):
            raise PermissionError("Direct admin Core mutations are restricted strictly to Superusers.")
        cleaned_reason = (reason or '').strip()
        if len(cleaned_reason) < 8:
            raise ValidationError("A substantive audit reason (>= 8 characters) is required for direct admin changes.")

        now = timezone.now()
        outbox_events = []

        if isinstance(target, College):
            college = College.objects.select_for_update().get(pk=target.pk)
            before_snap = snapshot_college(college)
            prev_ver = int(college.version or 1)
            cls._assign_college_fields(college, changes, now=now)
            if changes.get('status') in ('draft', 'completed'):
                college.status = changes['status']
            if 'is_archived' in changes:
                college.is_archived = bool(changes['is_archived'])
                college.archived_at = now if college.is_archived else None
            college.version = prev_ver + 1
            college.last_verified_at = now
            college._skip_core_signals = True
            college.save()
            if any(k in changes for k in ('accreditation_ids', 'facility_ids')):
                cls._sync_college_m2m(college, changes)
            after_snap = snapshot_college(college)
            target_type = 'college'
            target_id = college.id
            if college.status == 'completed' and not college.is_archived:
                outbox_events.append((DeliveryOutboxEvent.EVENT_MEILI_UPSERT, {'college_id': college.id}, f"adm:meili:{college.id}:v{college.version}"))
                record_search_mutation([college.id], action='upsert')
            else:
                outbox_events.append((DeliveryOutboxEvent.EVENT_MEILI_DELETE, {'college_id': college.id}, f"adm:mdel:{college.id}:v{college.version}"))
                record_search_mutation([college.id], action='delete')
            if college.slug:
                outbox_events.append((DeliveryOutboxEvent.EVENT_NEXT_REVALIDATE, {'paths': ['/colleges', f"/colleges/{college.slug}", '/sitemap.xml']}, f"adm:next:{college.id}:v{college.version}"))
        elif isinstance(target, CollegeCourse):
            cc = CollegeCourse.objects.select_for_update().select_related('college', 'course').get(pk=target.pk)
            before_snap = snapshot_college_course(cc)
            prev_ver = int(cc.version or 1)
            for k in ('seat_intake', 'cutoff_rank', 'study_mode'):
                if k in changes:
                    setattr(cc, k, changes[k])
            cc.version = prev_ver + 1
            cc._skip_core_signals = True
            cc.save()
            after_snap = snapshot_college_course(cc)
            target_type = 'college_course'
            target_id = cc.id
            if cc.college_id:
                outbox_events.append((DeliveryOutboxEvent.EVENT_MEILI_UPSERT, {'college_id': cc.college_id}, f"adm:meili_cc:{cc.id}:v{cc.version}"))
                record_search_mutation([cc.college_id], action='upsert')
        elif isinstance(target, Course):
            crs = Course.objects.select_for_update().select_related('degree', 'specialization__stream').get(pk=target.pk)
            before_snap = snapshot_course(crs)
            prev_ver = int(crs.version or 1)
            for k in ('overview_summary', 'eligibility_summary', 'is_archived'):
                if k in changes:
                    setattr(crs, k, changes[k])
            if 'duration_years' in changes:
                crs.duration_years = _dec_or_none(changes['duration_years']) or crs.duration_years
            crs.version = prev_ver + 1
            crs.save()
            after_snap = snapshot_course(crs)
            target_type = 'course'
            target_id = crs.id
            outbox_events.append((DeliveryOutboxEvent.EVENT_SEO_AGGREGATES, {'course_ids': [crs.id]}, f"adm:seo_crs:{crs.id}:v{crs.version}"))
            affected_col_ids = sorted(
                CollegeCourse.objects.filter(
                    course=crs, is_offered=True, college__status='completed', college__is_archived=False
                ).values_list('college_id', flat=True).distinct()
            )
            if affected_col_ids:
                record_search_mutation(affected_col_ids, action='upsert')
                for cid in affected_col_ids:
                    outbox_events.append((DeliveryOutboxEvent.EVENT_MEILI_UPSERT, {'college_id': cid}, f"adm:meili_crs:{crs.id}:col:{cid}:v{crs.version}"))
        else:
            raise ValidationError("Unsupported Core model for apply_direct_admin_change.")

        outbox_events.append((DeliveryOutboxEvent.EVENT_CORE_CACHE_BUMP, {'namespace': 'colleges_public'}, f"adm:cache:{target_id}:{now.timestamp()}"))

        snap = CoreVersionSnapshot.objects.create(
            target_type=target_type,
            target_id=target_id,
            version=after_snap['version'],
            snapshot_data=after_snap,
            source='admin_emergency_override',
            actor=actor,
            reason=cleaned_reason,
        )

        EditorialAuditLog.objects.create(
            actor=actor,
            actor_username=actor.username,
            actor_role='superuser_admin_override',
            action='admin_direct_core_override',
            target_type=target_type,
            target_id=target_id,
            reason=cleaned_reason,
            metadata={
                'from_version': prev_ver,
                'to_version': after_snap['version'],
                'changed_fields': compute_dict_diff(before_snap, after_snap),
                'snapshot_id': snap.id,
            },
        )

        # Notify active Super Admins and Publishers of admin emergency override
        User = get_user_model()
        notify_users = User.objects.filter(is_active=True).exclude(pk=actor.pk).filter(
            groups__name__in=['CMS_SuperAdmin', 'CMS_Publisher']
        ).distinct()
        for recipient in notify_users:
            CMSNotification.objects.create(
                recipient=recipient,
                category='security',
                severity='warning',
                title=f"Django Admin override on {target_type} #{target_id}",
                body=f"{actor.username} modified {target_type} #{target_id} via Django Admin. Reason: {cleaned_reason}",
                link_path='/studio/audit-logs',
                metadata={'target_type': target_type, 'target_id': target_id, 'snapshot_id': snap.id},
            )

        outbox_ids = []
        for ev_type, ev_payload, d_key in outbox_events:
            ob = DeliveryOutboxEvent.objects.create(
                event_type=ev_type,
                dedupe_key=d_key[:160],
                payload=ev_payload,
                status=DeliveryOutboxEvent.STATUS_PENDING,
                next_retry_at=now,
            )
            outbox_ids.append(ob.id)

        if target_type == 'college' and college.status == 'completed' and not college.is_archived:
            outbox_ids.extend(
                queue_webhooks_for_event(
                    'college.published',
                    f"college.published:col:{college.id}:v{college.version}",
                    {'college_id': college.id, 'slug': college.slug, 'version': college.version},
                )
            )

        transaction.on_commit(lambda ids=list(outbox_ids): schedule_outbox_delivery(ids))
        bump_core_cache_version('colleges_public')
        return {'snapshot_id': snap.id, 'version': after_snap['version'], 'outbox_event_ids': outbox_ids}

    @classmethod
    @transaction.atomic
    def rollback_to_snapshot(cls, snapshot_id: int, actor, reason: str) -> dict:
        """
        Compensating rollback: creates and executes an audited rollback DataProposal
        restoring a prior CoreVersionSnapshot while monotonically advancing `version`.
        """
        from cms.models import CoreVersionSnapshot, DataProposal

        cleaned_reason = (reason or '').strip()
        if len(cleaned_reason) < 8:
            raise ValidationError("A clear rollback reason (>= 8 characters) is required.")

        snap = CoreVersionSnapshot.objects.get(pk=snapshot_id)
        data = dict(snap.snapshot_data or {})

        if snap.target_type == DataProposal.TARGET_COLLEGE:
            live = College.objects.select_for_update().get(pk=snap.target_id)
            live_snap = snapshot_college(live)
            action = 'archive' if data.get('is_archived') else ('unarchive' if live.is_archived and not data.get('is_archived') else 'update')
            proposal = DataProposal.objects.create(
                target_type=DataProposal.TARGET_COLLEGE,
                action=action,
                status=DataProposal.STATUS_APPROVED,
                source_type='rollback',
                target_college=live,
                target_state=live.state,
                title=f"Rollback College #{live.id} to v{snap.version}",
                summary_note=cleaned_reason,
                base_core_version=live.version,
                base_snapshot=live_snap,
                proposed_payload=data,
                payload_hash=_canonical_json_hash(data),
                is_frozen=True,
                created_by=actor,
                submitted_by=actor,
                reviewed_by=actor,
                override_reason=cleaned_reason,
                submitted_at=timezone.now(),
                reviewed_at=timezone.now(),
            )
        elif snap.target_type == DataProposal.TARGET_COLLEGE_COURSE:
            live_cc = CollegeCourse.objects.select_for_update().select_related('college', 'course').get(pk=snap.target_id)
            live_snap = snapshot_college_course(live_cc)
            action = 'remove_offering' if not data.get('is_offered', True) else 'update'
            proposal = DataProposal.objects.create(
                target_type=DataProposal.TARGET_COLLEGE_COURSE,
                action=action,
                status=DataProposal.STATUS_APPROVED,
                source_type='rollback',
                target_college=live_cc.college,
                target_course=live_cc.course,
                target_college_course=live_cc,
                target_state=live_cc.college.state if live_cc.college else '',
                title=f"Rollback Offering #{live_cc.id} to v{snap.version}",
                summary_note=cleaned_reason,
                base_core_version=live_cc.version,
                base_snapshot=live_snap,
                proposed_payload=data,
                payload_hash=_canonical_json_hash(data),
                is_frozen=True,
                created_by=actor,
                submitted_by=actor,
                reviewed_by=actor,
                override_reason=cleaned_reason,
                submitted_at=timezone.now(),
                reviewed_at=timezone.now(),
            )
        elif snap.target_type == DataProposal.TARGET_COURSE:
            live_crs = Course.objects.select_for_update().select_related('degree', 'specialization__stream').get(pk=snap.target_id)
            live_snap = snapshot_course(live_crs)
            action = 'archive' if data.get('is_archived') else 'update'
            proposal = DataProposal.objects.create(
                target_type=DataProposal.TARGET_COURSE,
                action=action,
                status=DataProposal.STATUS_APPROVED,
                source_type='rollback',
                target_course=live_crs,
                target_state='',
                title=f"Rollback Course #{live_crs.id} to v{snap.version}",
                summary_note=cleaned_reason,
                base_core_version=live_crs.version,
                base_snapshot=live_snap,
                proposed_payload=data,
                payload_hash=_canonical_json_hash(data),
                is_frozen=True,
                created_by=actor,
                submitted_by=actor,
                reviewed_by=actor,
                override_reason=cleaned_reason,
                submitted_at=timezone.now(),
                reviewed_at=timezone.now(),
            )
        else:
            raise ValidationError(f"Unsupported snapshot target_type '{snap.target_type}'.")

        return cls.apply_proposal(
            proposal.id,
            actor,
            expected_base_version=proposal.base_core_version,
            override_reason=f"Rollback to v{snap.version}: {cleaned_reason}",
        )
