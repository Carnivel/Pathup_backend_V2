import csv
import io
import math
import re
import uuid
from decimal import Decimal
import pandas as pd
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from colleges.catalog_apply import CoreCatalogApplyService, normalize_course_key, snapshot_college, snapshot_college_course
from colleges.models import (
    College,
    CollegeCourse,
    Course,
    Degree,
    OfferingFeeSchedule,
    Specialization,
    Stream,
    University,
)


from cms.scoping import sanitize_csv_cell  # reuse shared formula-injection sanitizer


def _is_blank(val) -> bool:
    if val is None:
        return True
    if isinstance(val, float) and math.isnan(val):
        return True
    return str(val).strip() == ''


def _clean_str(val) -> str:
    return '' if _is_blank(val) else str(val).strip()


def _parse_pos_decimal(val) -> Decimal | None:
    if _is_blank(val):
        return None
    try:
        d = Decimal(str(val).replace(',', '').strip())
        return d if d > 0 else None
    except Exception:
        return None


def _parse_pos_int(val) -> int | None:
    if _is_blank(val):
        return None
    try:
        v = int(float(str(val).replace(',', '').strip()))
        return v if v > 0 else None
    except Exception:
        return None


def _parse_aicte_id(raw: str) -> str:
    text = _clean_str(raw)
    if not text:
        return ''
    match = re.search(r'1-\d+', text)
    return match.group(0) if match else text[:50]


def _normalize_ownership(raw: str) -> str:
    val = (raw or '').strip().lower()
    if 'government' in val or val == 'govt':
        return 'Government'
    if 'aided' in val:
        return 'Aided'
    return 'Private'


def parse_import_rows(file_obj, filename: str = '') -> list[dict]:
    """
    Parse either a flat CSV or multi-sheet/single-sheet Excel (.xlsx/.xls) import file
    into normalized staged records.
    """
    lower_name = (filename or getattr(file_obj, 'name', '') or '').lower()
    rows = []

    if lower_name.endswith('.xlsx') or lower_name.endswith('.xls'):
        xls = pd.ExcelFile(file_obj)
        col_by_aicte = {}
        if 'colleges' in xls.sheet_names:
            df_col = xls.parse('colleges')
            for idx, r in df_col.iterrows():
                cname = _clean_str(r.get('colleges') or r.get('college_name') or r.get('College Name'))
                if not cname:
                    continue
                aicte = _parse_aicte_id(r.get('aicte_id'))
                item = {
                    'row_num': int(idx) + 2,
                    'sheet': 'colleges',
                    'entity': 'college',
                    'college_name': cname,
                    'aicte_id': aicte,
                    'city': _clean_str(r.get('city') or r.get('Location') or r.get('adress')),
                    'district': _clean_str(r.get('district')),
                    'state': _clean_str(r.get('state') or r.get('Location')),
                    'ownership_type': _normalize_ownership(_clean_str(r.get('institution_type') or r.get('ownership_type'))),
                    'university_name': _clean_str(r.get('university')),
                    'website_url': _clean_str(r.get('website') or r.get('website_url')),
                    'email': _clean_str(r.get('email')),
                    'phone_number': _clean_str(r.get('phone') or r.get('phone_number')),
                    'rating': _parse_pos_decimal(r.get('Rating') or r.get('rating')),
                }
                if aicte:
                    col_by_aicte[aicte] = item
                rows.append(item)

        course_sheet = 'courses' if 'courses' in xls.sheet_names else (xls.sheet_names[0] if 'colleges' not in xls.sheet_names else None)
        if course_sheet:
            df_crs = xls.parse(course_sheet)
            for idx, r in df_crs.iterrows():
                deg = _clean_str(r.get('course_name') or r.get('Course Name (e.g. B.Tech)') or r.get('degree'))
                spec = _clean_str(r.get('Specializations') or r.get('Specialization') or r.get('specialization'))
                cname = _clean_str(r.get('College Name') or r.get('colleges') or r.get('college_name'))
                aicte = _parse_aicte_id(r.get('aicte_id'))
                if not deg and not spec and not cname:
                    continue
                linked = col_by_aicte.get(aicte, {})
                rows.append({
                    'row_num': int(idx) + 2,
                    'sheet': course_sheet,
                    'entity': 'offering',
                    'college_name': cname or linked.get('college_name', ''),
                    'aicte_id': aicte,
                    'city': _clean_str(r.get('city') or r.get('Location')) or linked.get('city', ''),
                    'state': _clean_str(r.get('state')) or linked.get('state', ''),
                    'ownership_type': _normalize_ownership(_clean_str(r.get('Type (Govt/Private/Aided)') or r.get('ownership_type') or linked.get('ownership_type'))),
                    'stream_name': _clean_str(r.get('programme') or r.get('Stream (e.g. Engineering)') or r.get('stream')) or 'Engineering',
                    'degree_name': deg,
                    'specialization_name': spec or 'General',
                    'duration_years': _parse_pos_decimal(r.get('duration') or r.get('Duration (Years)')) or Decimal('4.0'),
                    'seat_intake': _parse_pos_int(r.get('intake') or r.get('Total Seats')),
                    'tuition_amount': _parse_pos_decimal(r.get('Tuition Fee') or r.get('tuition_fee')),
                    'hostel_amount': _parse_pos_decimal(r.get('Hostel Fee') or r.get('hostel_fee')),
                    'fee_academic_year': _clean_str(r.get('academic_year')) or '2026-27',
                    'source_url': _clean_str(r.get('source_url')),
                })
        return rows

    raw_bytes = file_obj.read()
    text = raw_bytes.decode('utf-8-sig') if isinstance(raw_bytes, bytes) else str(raw_bytes)
    reader = csv.DictReader(io.StringIO(text))
    for idx, r in enumerate(reader, start=2):
        cname = _clean_str(r.get('College Name') or r.get('college_name') or r.get('name'))
        deg = _clean_str(r.get('Course Name (e.g. B.Tech)') or r.get('degree') or r.get('degree_name'))
        spec = _clean_str(r.get('Specialization') or r.get('specialization') or r.get('specialization_name'))
        if not cname and not deg:
            continue
        rows.append({
            'row_num': idx,
            'sheet': 'csv',
            'entity': 'offering' if deg else 'college',
            'college_name': cname,
            'aicte_id': _parse_aicte_id(r.get('aicte_id') or r.get('AICTE ID')),
            'city': _clean_str(r.get('Location') or r.get('city')),
            'district': _clean_str(r.get('district')),
            'state': _clean_str(r.get('state') or r.get('State') or r.get('Location')),
            'ownership_type': _normalize_ownership(_clean_str(r.get('Type (Govt/Private/Aided)') or r.get('ownership_type'))),
            'website_url': _clean_str(r.get('Website') or r.get('website_url')),
            'email': _clean_str(r.get('Email') or r.get('email')),
            'phone_number': _clean_str(r.get('Phone') or r.get('phone_number')),
            'stream_name': _clean_str(r.get('Stream (e.g. Engineering)') or r.get('stream')) or 'Engineering',
            'degree_name': deg,
            'specialization_name': spec or 'General',
            'duration_years': _parse_pos_decimal(r.get('Duration (Years)') or r.get('duration_years')) or Decimal('4.0'),
            'seat_intake': _parse_pos_int(r.get('Total Seats') or r.get('seat_intake')),
            'tuition_amount': _parse_pos_decimal(r.get('Tuition Fee') or r.get('tuition_fee')),
            'hostel_amount': _parse_pos_decimal(r.get('Hostel Fee') or r.get('hostel_fee')),
            'fee_academic_year': _clean_str(r.get('academic_year')) or '2026-27',
            'source_url': _clean_str(r.get('source_url') or r.get('Source URL')),
        })
    return rows


def preview_import_rows(rows: list[dict]) -> dict:
    """Validate rows, detect duplicates, and flag protected live records without mutating DB."""
    valid_rows = []
    error_rows = []
    duplicate_warnings = []
    protected_live_rows = []

    for row in rows:
        issues = []
        if not row.get('college_name') and not row.get('aicte_id'):
            issues.append('Missing college_name or aicte_id')
        if row.get('entity') == 'offering' and not row.get('degree_name'):
            issues.append('Missing degree_name for course offering row')

        matched_college = None
        if row.get('aicte_id'):
            matched_college = College.objects.filter(aicte_id=row['aicte_id']).first()
        if not matched_college and row.get('college_name'):
            qs = College.objects.filter(name__iexact=row['college_name'])
            if row.get('state'):
                qs = qs.filter(state__iexact=row['state'])
            matched_college = qs.first()

        is_protected_college = bool(matched_college and matched_college.status == 'completed' and not matched_college.is_archived)
        matched_course = None
        if row.get('degree_name'):
            norm = normalize_course_key(f"{row['degree_name']} {row.get('specialization_name') or 'General'}")
            for c in Course.objects.select_related('degree', 'specialization'):
                lbl = f"{c.degree.name if c.degree else ''} {c.specialization.name if c.specialization else ''}"
                if normalize_course_key(lbl) == norm:
                    matched_course = c
                    break

        is_protected_fee = False
        if matched_college and matched_course:
            cc = CollegeCourse.objects.filter(college=matched_college, course=matched_course).first()
            if cc and cc.tuition_status == 'known':
                is_protected_fee = True

        row_summary = {
            'row_num': row['row_num'],
            'entity': row['entity'],
            'college_name': row.get('college_name', ''),
            'state': row.get('state', ''),
            'course_label': f"{row.get('degree_name', '')} {row.get('specialization_name', '')}".strip(),
            'matched_college_id': matched_college.id if matched_college else None,
            'matched_course_id': matched_course.id if matched_course else None,
            'tuition_amount': str(row['tuition_amount']) if row.get('tuition_amount') else None,
            'tuition_status': 'known' if row.get('tuition_amount') else 'unknown',
            'will_stage_action': 'update' if matched_college else 'create',
            'is_protected_live': is_protected_college or is_protected_fee,
            'issues': issues,
        }

        if issues:
            error_rows.append(row_summary)
        else:
            valid_rows.append(row_summary)
            if is_protected_college or is_protected_fee:
                protected_live_rows.append(row_summary)
                duplicate_warnings.append(
                    f"Row {row['row_num']}: '{row.get('college_name')}' matches live published/verified record — must pass Verification Queue."
                )

    return {
        'total_rows': len(rows),
        'valid_count': len(valid_rows),
        'error_count': len(error_rows),
        'protected_live_count': len(protected_live_rows),
        'duplicate_warnings': duplicate_warnings[:50],
        'error_rows': error_rows[:50],
        'preview_rows': valid_rows[:100],
    }


@transaction.atomic
def stage_import_proposals(
    rows: list[dict],
    *,
    actor,
    source_label: str = 'csv_upload',
    filename: str = '',
    submit_for_review: bool = True,
) -> dict:
    """
    Create governed DataProposal rows (never mutating live Core records).
    Live `completed` colleges and `known` fees remain completely untouched until reviewed & published.
    """
    from cms.models import DataProposal, ImportBatchRecord, ProposalEvidence
    from cms.scoping import assert_states_authorized

    batch_id = f"imp-{uuid.uuid4().hex[:12]}"
    preview = preview_import_rows(rows)
    staged_ids = []
    warnings = list(preview['duplicate_warnings'])

    for row in rows:
        if not row.get('college_name') and not row.get('aicte_id'):
            continue
        state = row.get('state') or ''
        if state:
            assert_states_authorized(actor, state)

        matched_college = None
        if row.get('aicte_id'):
            matched_college = College.objects.filter(aicte_id=row['aicte_id']).first()
        if not matched_college and row.get('college_name'):
            qs = College.objects.filter(name__iexact=row['college_name'])
            if state:
                qs = qs.filter(state__iexact=state)
            matched_college = qs.first()

        # Check if we are proposing a college update/create or a college-course offering update/create
        if row.get('entity') == 'offering' and row.get('degree_name') and matched_college:
            norm = normalize_course_key(f"{row['degree_name']} {row.get('specialization_name') or 'General'}")
            matched_course = None
            for c in Course.objects.select_related('degree', 'specialization'):
                lbl = f"{c.degree.name if c.degree else ''} {c.specialization.name if c.specialization else ''}"
                if normalize_course_key(lbl) == norm:
                    matched_course = c
                    break
            if not matched_course:
                stream_obj, _ = Stream.objects.get_or_create(name=(row.get('stream_name') or 'Engineering')[:100])
                deg_obj, _ = Degree.objects.get_or_create(name=row['degree_name'][:50])
                spec_obj, _ = Specialization.objects.get_or_create(
                    name=(row.get('specialization_name') or 'General')[:200],
                    defaults={'stream': stream_obj},
                )
                matched_course, _ = Course.objects.get_or_create(
                    degree=deg_obj,
                    specialization=spec_obj,
                    defaults={'duration_years': row.get('duration_years') or Decimal('4.0')},
                )

            existing_cc = CollegeCourse.objects.filter(college=matched_college, course=matched_course).first()
            t_amt = row.get('tuition_amount')
            h_amt = row.get('hostel_amount')
            payload = {
                'college_id': matched_college.id,
                'course_id': matched_course.id,
                'seat_intake': row.get('seat_intake'),
                'course_duration': str(row.get('duration_years') or '4.0'),
                'tuition_status': 'known' if t_amt else 'unknown',
                'tuition_amount': str(t_amt) if t_amt else None,
                'hostel_status': 'known' if h_amt else 'unknown',
                'hostel_amount': str(h_amt) if h_amt else None,
                'fee_billing_period': 'per_year',
                'fee_academic_year': row.get('fee_academic_year') or '2026-27',
            }
            prop = DataProposal.objects.create(
                target_type=DataProposal.TARGET_COLLEGE_COURSE,
                action='update' if existing_cc else 'create',
                status=DataProposal.STATUS_IN_REVIEW if submit_for_review else DataProposal.STATUS_DRAFT,
                source_type='csv_import',
                target_college=matched_college,
                target_course=matched_course,
                target_college_course=existing_cc,
                target_state=matched_college.state or state,
                title=f"[Import {source_label}] {matched_college.name} — {matched_course}",
                summary_note=f"Staged from bulk import ({source_label}, batch {batch_id}).",
                base_core_version=existing_cc.version if existing_cc else None,
                base_snapshot=snapshot_college_course(existing_cc) if existing_cc else {},
                proposed_payload=payload,
                is_frozen=bool(submit_for_review),
                batch_id=batch_id,
                created_by=actor,
                submitted_by=actor if submit_for_review else None,
                submitted_at=timezone.now() if submit_for_review else None,
                edited_by_user_ids=[actor.id] if actor and actor.id else [],
            )
        else:
            payload = {
                'name': row.get('college_name') or (matched_college.name if matched_college else ''),
                'aicte_id': row.get('aicte_id', ''),
                'city': row.get('city', ''),
                'district': row.get('district', ''),
                'state': state,
                'ownership_type': row.get('ownership_type') or 'Private',
                'website_url': row.get('website_url', ''),
                'email': row.get('email', ''),
                'phone_number': row.get('phone_number', ''),
            }
            prop = DataProposal.objects.create(
                target_type=DataProposal.TARGET_COLLEGE,
                action='update' if matched_college else 'create',
                status=DataProposal.STATUS_IN_REVIEW if submit_for_review else DataProposal.STATUS_DRAFT,
                source_type='csv_import',
                target_college=matched_college,
                target_state=matched_college.state if matched_college else state,
                title=f"[Import {source_label}] {payload['name']}",
                summary_note=f"Staged from bulk import ({source_label}, batch {batch_id}).",
                base_core_version=matched_college.version if matched_college else None,
                base_snapshot=snapshot_college(matched_college) if matched_college else {},
                proposed_payload=payload,
                is_frozen=bool(submit_for_review),
                batch_id=batch_id,
                created_by=actor,
                submitted_by=actor if submit_for_review else None,
                submitted_at=timezone.now() if submit_for_review else None,
                edited_by_user_ids=[actor.id] if actor and actor.id else [],
            )

        if row.get('source_url'):
            ProposalEvidence.objects.create(
                proposal=prop,
                field_path='tuition_amount' if row.get('tuition_amount') else 'general',
                claim_statement=f"Imported source citation ({source_label})",
                source_url=row['source_url'][:500],
                source_type='official_website',
                applicable_year=row.get('fee_academic_year') or '2026-27',
                is_frozen=bool(submit_for_review),
                created_by=actor,
            )
        staged_ids.append(prop.id)

    ImportBatchRecord.objects.create(
        batch_id=batch_id,
        source_label=source_label[:120],
        mode='stage',
        filename=filename[:255],
        uploaded_by=actor if (actor and getattr(actor, 'pk', None)) else None,
        total_rows=preview['total_rows'],
        staged_proposals_count=len(staged_ids),
        warnings_count=len(warnings),
        errors_count=preview['error_count'],
        summary_json={'proposal_ids': staged_ids[:100], 'protected_live_count': preview['protected_live_count']},
    )

    return {
        'batch_id': batch_id,
        'staged_count': len(staged_ids),
        'proposal_ids': staged_ids,
        'warnings': warnings,
        'error_count': preview['error_count'],
    }


@transaction.atomic
def direct_seed_import(rows: list[dict], *, actor, reason: str, source_label: str = 'cli_seed') -> dict:
    """
    Audited CLI seed exception ONLY for unverified `draft` records.
    Strictly BLOCKED from overwriting any live `College(status='completed')` or `tuition_status='known'` row.
    """
    from cms.models import ImportBatchRecord

    if len((reason or '').strip()) < 8:
        raise ValidationError("Direct seed mode requires a substantive --reason (>= 8 chars).")

    created_colleges = 0
    created_offerings = 0

    for row in rows:
        cname = row.get('college_name') or ''
        if not cname:
            continue
        aicte = row.get('aicte_id') or None
        existing = College.objects.filter(aicte_id=aicte).first() if aicte else College.objects.filter(name__iexact=cname, state__iexact=row.get('state', '')).first()
        if existing and existing.status == 'completed' and not existing.is_archived:
            raise ValidationError(
                f"Direct-seed blocked: College '{existing.name}' (#{existing.id}) is already published ('completed'). Use --mode=stage."
            )

        if not existing:
            uni = None
            if row.get('university_name'):
                uni, _ = University.objects.get_or_create(name=row['university_name'][:255])
            existing = College(
                name=cname[:255],
                city=row.get('city', '')[:100],
                district=row.get('district') or None,
                state=row.get('state', '')[:100],
                ownership_type=row.get('ownership_type') or 'Private',
                aicte_id=aicte,
                university=uni,
                status='draft',
            )
            existing._skip_core_signals = True
            existing.save()
            created_colleges += 1
            if actor and getattr(actor, 'is_superuser', False):
                CoreCatalogApplyService.apply_direct_admin_change(
                    actor,
                    existing,
                    {'status': 'draft'},
                    f"Direct seed ({source_label}): {reason}",
                )

        if row.get('degree_name'):
            stream_obj, _ = Stream.objects.get_or_create(name=(row.get('stream_name') or 'Engineering')[:100])
            deg_obj, _ = Degree.objects.get_or_create(name=row['degree_name'][:50])
            spec_obj, _ = Specialization.objects.get_or_create(
                name=(row.get('specialization_name') or 'General')[:200],
                defaults={'stream': stream_obj},
            )
            course_obj, _ = Course.objects.get_or_create(
                degree=deg_obj,
                specialization=spec_obj,
                defaults={'duration_years': row.get('duration_years') or Decimal('4.0')},
            )
            cc_existing = CollegeCourse.objects.filter(college=existing, course=course_obj).first()
            if cc_existing and cc_existing.tuition_status == 'known':
                raise ValidationError(
                    f"Direct-seed blocked: Offering '{existing.name} / {course_obj}' already has known verified fees. Use --mode=stage."
                )
            if not cc_existing:
                t_amt = row.get('tuition_amount')
                h_amt = row.get('hostel_amount')
                cc_obj = CollegeCourse(
                    college=existing,
                    course=course_obj,
                    seat_intake=row.get('seat_intake'),
                    course_duration=row.get('duration_years') or Decimal('4.0'),
                    tuition_fee=t_amt if t_amt else None,
                    tuition_status='known' if t_amt else 'unknown',
                    hostel_fee=h_amt if h_amt else None,
                    hostel_status='known' if h_amt else 'unknown',
                    fee_billing_period='per_year',
                    fee_academic_year=row.get('fee_academic_year') or 'legacy-unverified',
                    normalized_annual_tuition=t_amt if t_amt else None,
                )
                cc_obj._skip_core_signals = True
                cc_obj.save()
                OfferingFeeSchedule.objects.create(
                    college_course=cc_obj,
                    academic_year=cc_obj.fee_academic_year,
                    billing_period='per_year',
                    tuition_status=cc_obj.tuition_status,
                    tuition_amount=t_amt if t_amt else None,
                    hostel_status=cc_obj.hostel_status,
                    hostel_amount=h_amt if h_amt else None,
                    normalized_annual_tuition=t_amt if t_amt else None,
                    is_current=True,
                )
                created_offerings += 1

    batch_id = f"seed-{uuid.uuid4().hex[:12]}"
    ImportBatchRecord.objects.create(
        batch_id=batch_id,
        source_label=source_label[:120],
        mode='direct-seed',
        uploaded_by=actor if (actor and getattr(actor, 'pk', None)) else None,
        total_rows=len(rows),
        staged_proposals_count=0,
        summary_json={'created_colleges': created_colleges, 'created_offerings': created_offerings},
    )
    return {'batch_id': batch_id, 'created_colleges': created_colleges, 'created_offerings': created_offerings}
