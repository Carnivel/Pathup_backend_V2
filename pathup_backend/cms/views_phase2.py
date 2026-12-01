from django.db.models import Count, Exists, OuterRef, Q
from django.utils import timezone
from rest_framework import status, views
from rest_framework.pagination import LimitOffsetPagination
from rest_framework.response import Response

from colleges.catalog_apply import (
    CoreCatalogApplyService,
    compute_dict_diff,
    snapshot_college,
    snapshot_college_course,
    snapshot_course,
)
from colleges.models import (
    Accreditation,
    College,
    CollegeCorrectionReport,
    CollegeCourse,
    Course,
    EntranceExam,
    Facility,
    OfferingFeeSchedule,
    University,
)

from .models import (
    CoreVersionSnapshot,
    DataProposal,
    DeliveryOutboxEvent,
    ProposalEvidence,
    VerificationComment,
)
from .outbox import sweep_due_outbox_events
from .permissions import (
    ROLE_CONTENT_MANAGER,
    ROLE_DATA_EDITOR,
    ROLE_DATA_REVIEWER,
    ROLE_PUBLISHER,
    ROLE_SEO_MANAGER,
    ROLE_SUPER_ADMIN,
    CanFactReview,
    CanPublishCMS,
    get_user_cms_roles,
)
from .proposal_services import (
    approve_and_publish_proposal,
    create_data_proposal,
    decide_proposal_review,
    detect_college_duplicates,
    publish_data_proposal,
    reconcile_conflicted_proposal,
    save_draft_proposal,
    scope_proposal_queryset,
    submit_proposal_for_review,
    verify_proposal_evidence,
)
from .scoping import assert_states_authorized, get_user_region_scope, scope_college_queryset
from .views import handle_cms_errors
from .views_phase1 import Phase1StudioBaseView


class StudioCatalogPagination(LimitOffsetPagination):
    default_limit = 25
    max_limit = 100


def _compute_college_completeness(col: College, offering_count: int, fee_count: int) -> dict:
    checks = [
        ('description', bool((col.description or '').strip())),
        ('website_url', bool((col.website_url or '').strip())),
        ('email', bool((col.email or '').strip())),
        ('coordinates', col.latitude is not None and col.longitude is not None),
        ('university', col.university_id is not None),
        ('accreditations', len(list(col.accreditations.all())) > 0),
        ('facilities', len(list(col.facilities.all())) > 0),
        ('courses', offering_count > 0),
        ('verified_fees', fee_count > 0),
    ]
    passed = sum(1 for _, ok in checks if ok)
    missing = [label for label, ok in checks if not ok]
    return {
        'completeness_percent': round((passed / len(checks)) * 100),
        'missing_fields': missing,
    }


def _serialize_proposal(prop: DataProposal, *, include_diff: bool = False) -> dict:
    live_ver = None
    live_snap = None
    if prop.target_type == DataProposal.TARGET_COLLEGE and prop.target_college_id:
        live_col = College.objects.select_related('university').filter(pk=prop.target_college_id).first()
        if live_col:
            live_ver = int(live_col.version or 1)
            if include_diff:
                live_snap = snapshot_college(live_col)
    elif prop.target_type == DataProposal.TARGET_COLLEGE_COURSE and prop.target_college_course_id:
        live_cc = CollegeCourse.objects.filter(pk=prop.target_college_course_id).first()
        if live_cc:
            live_ver = int(live_cc.version or 1)
            if include_diff:
                live_snap = snapshot_college_course(live_cc)
    elif prop.target_type == DataProposal.TARGET_COURSE and prop.target_course_id:
        live_crs = Course.objects.select_related('degree', 'specialization__stream').filter(pk=prop.target_course_id).first()
        if live_crs:
            live_ver = int(live_crs.version or 1)
            if include_diff:
                live_snap = snapshot_course(live_crs)

    is_stale = (
        prop.action != 'create'
        and prop.base_core_version is not None
        and live_ver is not None
        and int(prop.base_core_version) != int(live_ver)
    )

    out = {
        'id': prop.id,
        'target_type': prop.target_type,
        'action': prop.action,
        'status': prop.status,
        'source_type': prop.source_type,
        'target_college_id': prop.target_college_id,
        'target_college_name': prop.target_college.name if prop.target_college else None,
        'target_college_slug': prop.target_college.slug if prop.target_college else None,
        'target_course_id': prop.target_course_id,
        'target_course_name': str(prop.target_course) if prop.target_course else None,
        'target_college_course_id': prop.target_college_course_id,
        'target_state': prop.target_state,
        'title': prop.title,
        'summary_note': prop.summary_note,
        'proposal_revision': prop.proposal_revision,
        'parent_proposal_id': prop.parent_proposal_id,
        'base_core_version': prop.base_core_version,
        'live_core_version': live_ver,
        'is_stale_against_live': is_stale,
        'is_frozen': prop.is_frozen,
        'payload_hash': prop.payload_hash,
        'batch_id': prop.batch_id,
        'created_by': prop.created_by.username if prop.created_by else None,
        'created_by_id': prop.created_by_id,
        'submitted_by': prop.submitted_by.username if prop.submitted_by else None,
        'reviewed_by': prop.reviewed_by.username if prop.reviewed_by else None,
        'published_by': prop.published_by.username if prop.published_by else None,
        'edited_by_user_ids': prop.edited_by_user_ids or [],
        'review_note': prop.review_note,
        'submitted_at': prop.submitted_at.isoformat() if prop.submitted_at else None,
        'reviewed_at': prop.reviewed_at.isoformat() if prop.reviewed_at else None,
        'published_at': prop.published_at.isoformat() if prop.published_at else None,
        'updated_at': prop.updated_at.isoformat(),
        'created_at': prop.created_at.isoformat(),
        'evidence_count': prop.evidences.count(),
        'verified_evidence_count': prop.evidences.filter(is_verified=True).count(),
    }

    if include_diff:
        merged_after = dict(prop.base_snapshot or {})
        merged_after.update(prop.proposed_payload or {})
        out['base_snapshot'] = prop.base_snapshot or {}
        out['proposed_payload'] = prop.proposed_payload or {}
        out['changed_fields'] = compute_dict_diff(prop.base_snapshot or {}, merged_after)
        out['current_live_snapshot'] = live_snap
        out['conflict_context'] = prop.conflict_context
        out['evidences'] = [
            {
                'id': ev.id,
                'field_path': ev.field_path,
                'claim_statement': ev.claim_statement,
                'source_url': ev.source_url,
                'source_type': ev.source_type,
                'applicable_year': ev.applicable_year,
                'captured_asset_id': ev.captured_asset_id,
                'is_verified': ev.is_verified,
                'verified_by': ev.verified_by.username if ev.verified_by else None,
                'verified_at': ev.verified_at.isoformat() if ev.verified_at else None,
                'is_frozen': ev.is_frozen,
            }
            for ev in prop.evidences.select_related('verified_by').all()
        ]
        out['comments'] = [
            {
                'id': cm.id,
                'author': cm.author.username if cm.author else 'System',
                'field_path': cm.field_path,
                'body': cm.body,
                'created_at': cm.created_at.isoformat(),
            }
            for cm in prop.comments.select_related('author').all()
        ]
    return out


class StudioCollegeListView(Phase1StudioBaseView):
    def get(self, request):
        qs = scope_college_queryset(
            College.objects.select_related('university')
            .prefetch_related('accreditations', 'facilities')
            .annotate(
                offerings_total=Count('offered_courses', filter=Q(offered_courses__is_offered=True), distinct=True),
                offerings_with_fee=Count(
                    'offered_courses',
                    filter=Q(
                        offered_courses__is_offered=True,
                        offered_courses__tuition_status__in=('known', 'confirmed_zero'),
                    ),
                    distinct=True,
                ),
                pending_proposals_count=Count(
                    'data_proposals',
                    filter=Q(data_proposals__status__in=('DRAFT', 'IN_REVIEW', 'APPROVED', 'CONFLICT')),
                    distinct=True,
                ),
            ),
            request.user,
        )

        q = (request.query_params.get('q') or '').strip()
        if q:
            q_filter = Q(name__icontains=q) | Q(city__icontains=q) | Q(slug__icontains=q) | Q(aicte_id__icontains=q)
            if q.isdigit():
                q_filter |= Q(pk=int(q))
            qs = qs.filter(q_filter)

        state_f = (request.query_params.get('state') or '').strip()
        if state_f:
            qs = qs.filter(state__iexact=state_f)
        district_f = (request.query_params.get('district') or '').strip()
        if district_f:
            qs = qs.filter(district__icontains=district_f)
        city_f = (request.query_params.get('city') or '').strip()
        if city_f:
            qs = qs.filter(city__icontains=city_f)
        owner_f = (request.query_params.get('ownership_type') or '').strip()
        if owner_f:
            qs = qs.filter(ownership_type__iexact=owner_f)
        acc_f = (request.query_params.get('accreditation') or '').strip()
        if acc_f:
            qs = qs.filter(accreditations__body_name__icontains=acc_f).distinct()

        ver_f = (request.query_params.get('verification') or '').strip()
        if ver_f == 'verified':
            qs = qs.filter(status='completed', is_archived=False, last_verified_at__isnull=False)
        elif ver_f == 'pending':
            qs = qs.filter(pending_proposals_count__gt=0)
        elif ver_f == 'draft':
            qs = qs.filter(status='draft', is_archived=False)
        elif ver_f == 'archived':
            qs = qs.filter(is_archived=True)
        elif ver_f == 'incomplete':
            qs = qs.filter(Q(description='') | Q(website_url__isnull=True) | Q(website_url='') | Q(offerings_total=0))

        status_f = (request.query_params.get('status') or '').strip()
        if status_f == 'archived':
            qs = qs.filter(is_archived=True)
        elif status_f in ('draft', 'completed'):
            qs = qs.filter(status=status_f, is_archived=False)

        missing_f = (request.query_params.get('missing') or '').strip()
        if missing_f == 'fees':
            qs = qs.filter(offerings_total__gt=0, offerings_with_fee=0)
        elif missing_f == 'website':
            qs = qs.filter(Q(website_url__isnull=True) | Q(website_url=''))
        elif missing_f == 'geo':
            qs = qs.filter(Q(latitude__isnull=True) | Q(longitude__isnull=True))

        qs = qs.order_by('-updated_at', 'name')

        # Dynamic facets strictly within user's permitted scope (no hardcoded test data!)
        base_scope_qs = scope_college_queryset(College.objects.all(), request.user)
        facet_states = sorted({s for s in base_scope_qs.exclude(state='').values_list('state', flat=True).distinct() if s})

        paginator = StudioCatalogPagination()
        page = paginator.paginate_queryset(qs, request, view=self)
        results = []
        for col in page:
            comp = _compute_college_completeness(col, col.offerings_total, col.offerings_with_fee)
            results.append({
                'id': col.id,
                'name': col.name,
                'slug': col.slug,
                'aicte_id': col.aicte_id,
                'city': col.city,
                'district': col.district,
                'state': col.state,
                'ownership_type': col.ownership_type,
                'status': col.status,
                'is_archived': col.is_archived,
                'version': col.version,
                'rating': float(col.rating) if col.rating is not None else None,
                'nirf_rank': col.nirf_rank,
                'university_name': col.university.name if col.university else None,
                'accreditations': [f"{a.body_name} {a.grade}".strip() for a in col.accreditations.all()],
                'offerings_count': col.offerings_total,
                'offerings_with_fee': col.offerings_with_fee,
                'pending_proposals_count': col.pending_proposals_count,
                'last_verified_at': col.last_verified_at.isoformat() if col.last_verified_at else None,
                'updated_at': col.updated_at.isoformat() if col.updated_at else None,
                **comp,
            })

        resp = paginator.get_paginated_response(results)
        resp.data['facets'] = {
            'states': facet_states,
            'ownership_types': [c[0] for c in College.GOVT_OR_PVT_CHOICES],
        }
        return resp


class StudioCollegeDuplicateCheckView(Phase1StudioBaseView):
    def get(self, request):
        matches = detect_college_duplicates(
            name=request.query_params.get('name', ''),
            city=request.query_params.get('city', ''),
            state=request.query_params.get('state', ''),
            aicte_id=request.query_params.get('aicte_id', ''),
            exclude_id=int(request.query_params['exclude_id']) if (request.query_params.get('exclude_id') or '').isdigit() else None,
        )
        return Response({'duplicates': matches})


class StudioCollegeDetailView(Phase1StudioBaseView):
    @handle_cms_errors
    def get(self, request, college_id: int):
        college = (
            College.objects.select_related('university')
            .prefetch_related(
                'accreditations',
                'facilities',
                'images',
                'videos',
                'offered_courses__course__degree',
                'offered_courses__course__specialization__stream',
                'offered_courses__entrance_exam',
                'offered_courses__fee_schedules',
            )
            .filter(pk=college_id)
            .first()
        )
        if not college:
            return Response({'code': 'not_found', 'message': 'College not found.'}, status=404)

        assert_states_authorized(request.user, college.state or '')

        offerings = []
        fee_count = 0
        for cc in college.offered_courses.all():
            if cc.tuition_status in ('known', 'confirmed_zero'):
                fee_count += 1
            offerings.append({
                'id': cc.id,
                'course_id': cc.course_id,
                'course_name': str(cc.course) if cc.course else 'Course',
                'degree': cc.course.degree.name if cc.course and cc.course.degree else None,
                'specialization': cc.course.specialization.name if cc.course and cc.course.specialization else None,
                'seat_intake': cc.seat_intake,
                'entrance_exam_id': cc.entrance_exam_id,
                'entrance_exam_name': cc.entrance_exam.name if cc.entrance_exam else None,
                'cutoff_rank': cc.cutoff_rank,
                'course_duration': str(cc.course_duration) if cc.course_duration is not None else None,
                'study_mode': cc.study_mode,
                'tuition_status': cc.tuition_status,
                'tuition_amount': str(cc.tuition_fee) if cc.tuition_fee is not None else None,
                'hostel_status': cc.hostel_status,
                'hostel_amount': str(cc.hostel_fee) if cc.hostel_fee is not None else None,
                'fee_billing_period': cc.fee_billing_period,
                'fee_academic_year': cc.fee_academic_year,
                'normalized_annual_tuition': (
                    str(cc.normalized_annual_tuition) if cc.normalized_annual_tuition is not None else None
                ),
                'placement_rate': str(cc.placement_rate) if cc.placement_rate is not None else None,
                'average_salary': str(cc.average_salary) if cc.average_salary is not None else None,
                'highest_salary': str(cc.highest_salary) if cc.highest_salary is not None else None,
                'is_offered': cc.is_offered,
                'version': cc.version,
                'fee_history': [
                    {
                        'id': fs.id,
                        'academic_year': fs.academic_year,
                        'billing_period': fs.billing_period,
                        'tuition_status': fs.tuition_status,
                        'tuition_amount': str(fs.tuition_amount) if fs.tuition_amount is not None else None,
                        'hostel_status': fs.hostel_status,
                        'hostel_amount': str(fs.hostel_amount) if fs.hostel_amount is not None else None,
                        'normalized_annual_tuition': (
                            str(fs.normalized_annual_tuition) if fs.normalized_annual_tuition is not None else None
                        ),
                        'is_current': fs.is_current,
                        'source_url': fs.source_url,
                    }
                    for fs in cc.fee_schedules.all()[:8]
                ],
            })

        comp = _compute_college_completeness(college, len(offerings), fee_count)

        snapshots = [
            {
                'id': s.id,
                'version': s.version,
                'source': s.source,
                'actor': s.actor.username if s.actor else 'system',
                'reason': s.reason,
                'created_at': s.created_at.isoformat(),
                'proposal_id': s.proposal_id,
            }
            for s in CoreVersionSnapshot.objects.filter(target_type='college', target_id=college.id).select_related('actor')[:20]
        ]

        proposals = [
            _serialize_proposal(p, include_diff=False)
            for p in DataProposal.objects.filter(target_college=college).select_related('target_college', 'target_course', 'created_by', 'submitted_by', 'reviewed_by', 'published_by')[:25]
        ]

        reports = [
            {
                'id': r.id,
                'field_name': r.field_name,
                'current_value': r.current_value,
                'suggested_value': r.suggested_value,
                'source_url': r.source_url,
                'notes': r.notes,
                'status': r.status,
                'created_at': r.created_at.isoformat(),
            }
            for r in CollegeCorrectionReport.objects.filter(college=college).order_by('-created_at')[:15]
        ]

        return Response({
            'college': {
                **snapshot_college(college),
                'logo_url': college.logo.url if college.logo else None,
                'last_verified_at': college.last_verified_at.isoformat() if college.last_verified_at else None,
                'images': [{'id': img.id, 'url': img.image.url if img.image else None, 'caption': img.caption, 'is_primary': img.is_primary} for img in college.images.all()],
                'videos': [{'id': v.id, 'video_url': v.video_url, 'title': v.title} for v in college.videos.all()],
                **comp,
            },
            'offerings': offerings,
            'snapshots': snapshots,
            'proposals': proposals,
            'correction_reports': reports,
            'lookups': {
                'accreditations': [{'id': a.id, 'label': str(a)} for a in Accreditation.objects.all()[:200]],
                'facilities': [{'id': f.id, 'name': f.name} for f in Facility.objects.all()[:200]],
                'universities': [{'id': u.id, 'name': u.name} for u in University.objects.all()[:300]],
                'entrance_exams': [{'id': e.id, 'name': e.name} for e in EntranceExam.objects.all()[:200]],
                'courses': [{'id': c.id, 'label': str(c)} for c in Course.objects.select_related('degree', 'specialization').filter(is_archived=False)[:500]],
            },
        })


class StudioCollegeCorrectionConvertView(Phase1StudioBaseView):
    @handle_cms_errors
    def post(self, request, report_id: int):
        report = CollegeCorrectionReport.objects.select_related('college').filter(pk=report_id).first()
        if not report:
            return Response({'code': 'not_found', 'message': 'Correction report not found.'}, status=404)

        payload = {report.field_name: report.suggested_value} if report.field_name else {}
        evidence = []
        if report.source_url:
            evidence.append({
                'field_path': report.field_name or 'general',
                'claim_statement': f"Public report: {report.suggested_value}"[:300],
                'source_url': report.source_url,
                'source_type': 'official_website',
            })

        proposal = create_data_proposal(
            target_type=DataProposal.TARGET_COLLEGE,
            action='update',
            actor=request.user,
            target_college_id=report.college_id,
            source_correction_report_id=report.id,
            title=f"Student Correction: {report.college.name} ({report.field_name})",
            summary_note=report.notes or f"Converted correction report #{report.id}.",
            proposed_payload=payload,
            evidence_items=evidence,
            source_type='correction_report',
        )
        return Response(_serialize_proposal(proposal, include_diff=True), status=201)


class StudioDataProposalListCreateView(Phase1StudioBaseView):
    def get(self, request):
        qs = scope_proposal_queryset(
            DataProposal.objects.select_related(
                'target_college',
                'target_course',
                'target_college_course',
                'created_by',
                'submitted_by',
                'reviewed_by',
                'published_by',
            ),
            request.user,
        )

        status_f = (request.query_params.get('status') or '').strip().upper()
        if status_f == 'QUEUE':
            qs = qs.filter(status__in=(DataProposal.STATUS_IN_REVIEW, DataProposal.STATUS_APPROVED, DataProposal.STATUS_CONFLICT))
        elif status_f:
            qs = qs.filter(status=status_f)

        target_type_f = (request.query_params.get('target_type') or '').strip()
        if target_type_f:
            qs = qs.filter(target_type=target_type_f)

        state_f = (request.query_params.get('state') or '').strip()
        if state_f:
            qs = qs.filter(target_state__iexact=state_f)

        college_id = (request.query_params.get('college_id') or '').strip()
        if college_id.isdigit():
            qs = qs.filter(target_college_id=int(college_id))

        q = (request.query_params.get('q') or '').strip()
        if q:
            qs = qs.filter(Q(title__icontains=q) | Q(target_college__name__icontains=q) | Q(target_state__icontains=q))

        status_counts_raw = scope_proposal_queryset(DataProposal.objects.all(), request.user).values('status').annotate(total=Count('id'))
        counts = {row['status']: row['total'] for row in status_counts_raw}

        paginator = StudioCatalogPagination()
        page = paginator.paginate_queryset(qs, request, view=self)
        data = [_serialize_proposal(p, include_diff=False) for p in page]
        resp = paginator.get_paginated_response(data)
        resp.data['status_counts'] = counts
        return resp

    @handle_cms_errors
    def post(self, request):
        data = request.data or {}
        proposal = create_data_proposal(
            target_type=(data.get('target_type') or DataProposal.TARGET_COLLEGE).strip(),
            action=(data.get('action') or 'update').strip(),
            actor=request.user,
            target_college_id=data.get('target_college_id'),
            target_college_course_id=data.get('target_college_course_id'),
            source_correction_report_id=data.get('source_correction_report_id'),
            title=data.get('title') or '',
            summary_note=data.get('summary_note') or '',
            proposed_payload=data.get('proposed_payload') or {},
            evidence_items=data.get('evidences'),
        )
        return Response(_serialize_proposal(proposal, include_diff=True), status=201)


class StudioDataProposalDetailView(Phase1StudioBaseView):
    @handle_cms_errors
    def get(self, request, proposal_id: int):
        proposal = (
            DataProposal.objects.select_related(
                'target_college',
                'target_course',
                'target_college_course',
                'created_by',
                'submitted_by',
                'reviewed_by',
                'published_by',
            )
            .filter(pk=proposal_id)
            .first()
        )
        if not proposal:
            return Response({'code': 'not_found', 'message': 'Proposal not found.'}, status=404)
        assert_states_authorized(request.user, proposal.target_state or '')
        return Response(_serialize_proposal(proposal, include_diff=True))

    @handle_cms_errors
    def patch(self, request, proposal_id: int):
        data = request.data or {}
        proposal = save_draft_proposal(
            proposal_id,
            request.user,
            title=data.get('title'),
            summary_note=data.get('summary_note'),
            proposed_payload=data.get('proposed_payload'),
            evidence_items=data.get('evidences'),
        )
        return Response(_serialize_proposal(proposal, include_diff=True))


class StudioDataProposalSubmitView(Phase1StudioBaseView):
    @handle_cms_errors
    def post(self, request, proposal_id: int):
        proposal = submit_proposal_for_review(proposal_id, request.user)
        return Response(_serialize_proposal(proposal, include_diff=True))


class StudioDataProposalVerifyEvidenceView(Phase1StudioBaseView):
    permission_classes = [CanFactReview]

    @handle_cms_errors
    def post(self, request, proposal_id: int):
        data = request.data or {}
        ev_id = data.get('evidence_id')
        if not ev_id:
            return Response({'code': 'validation_error', 'message': 'evidence_id is required.'}, status=400)
        ev = verify_proposal_evidence(
            int(ev_id),
            request.user,
            is_verified=bool(data.get('is_verified', True)),
            override_reason=data.get('override_reason') or '',
        )
        return Response({'id': ev.id, 'is_verified': ev.is_verified, 'verified_at': ev.verified_at.isoformat() if ev.verified_at else None})


class StudioDataProposalReviewView(Phase1StudioBaseView):
    permission_classes = [CanFactReview]

    @handle_cms_errors
    def post(self, request, proposal_id: int):
        data = request.data or {}
        decision = (data.get('decision') or '').strip().upper()
        prop, next_draft = decide_proposal_review(
            proposal_id,
            request.user,
            decision=decision,
            review_note=data.get('review_note') or '',
            override_reason=data.get('override_reason') or '',
        )
        return Response({
            'proposal': _serialize_proposal(prop, include_diff=True),
            'next_draft': _serialize_proposal(next_draft, include_diff=True) if next_draft else None,
        })


class StudioDataProposalPublishView(Phase1StudioBaseView):
    permission_classes = [CanPublishCMS]

    @handle_cms_errors
    def post(self, request, proposal_id: int):
        data = request.data or {}
        res = publish_data_proposal(
            proposal_id,
            request.user,
            override_reason=data.get('override_reason') or '',
        )
        prop = DataProposal.objects.get(pk=proposal_id)
        return Response({'result': res, 'proposal': _serialize_proposal(prop, include_diff=True)})


class StudioDataProposalApproveAndPublishView(Phase1StudioBaseView):
    permission_classes = [CanPublishCMS]

    @handle_cms_errors
    def post(self, request, proposal_id: int):
        data = request.data or {}
        res = approve_and_publish_proposal(
            proposal_id,
            request.user,
            review_note=data.get('review_note') or '',
            override_reason=data.get('override_reason') or '',
        )
        prop = DataProposal.objects.get(pk=proposal_id)
        return Response({'result': res, 'proposal': _serialize_proposal(prop, include_diff=True)})


class StudioDataProposalReconcileView(Phase1StudioBaseView):
    @handle_cms_errors
    def post(self, request, proposal_id: int):
        data = request.data or {}
        reconciled = reconcile_conflicted_proposal(
            proposal_id,
            request.user,
            resolved_payload=data.get('resolved_payload'),
        )
        return Response(_serialize_proposal(reconciled, include_diff=True), status=201)


class StudioDataProposalCommentView(Phase1StudioBaseView):
    def post(self, request, proposal_id: int):
        proposal = DataProposal.objects.filter(pk=proposal_id).first()
        if not proposal:
            return Response({'code': 'not_found', 'message': 'Proposal not found.'}, status=404)
        try:
            assert_states_authorized(request.user, [proposal.target_state] if proposal.target_state else [])
        except Exception as exc:
            return Response({'code': 'permission_denied', 'message': str(exc)}, status=403)
        body = ((request.data or {}).get('body') or '').strip()
        if not body:
            return Response({'code': 'validation_error', 'message': 'Comment body is required.'}, status=400)
        cm = VerificationComment.objects.create(
            proposal=proposal,
            author=request.user,
            field_path=((request.data or {}).get('field_path') or '')[:120],
            body=body[:2000],
        )
        return Response(
            {'id': cm.id, 'author': request.user.username, 'field_path': cm.field_path, 'body': cm.body, 'created_at': cm.created_at.isoformat()},
            status=201,
        )


class StudioCoreSnapshotRollbackView(Phase1StudioBaseView):
    permission_classes = [CanPublishCMS]

    @handle_cms_errors
    def post(self, request, snapshot_id: int):
        snap = CoreVersionSnapshot.objects.filter(pk=snapshot_id).first()
        if not snap:
            return Response({'code': 'not_found', 'message': 'Snapshot not found.'}, status=404)
        if snap.target_type == 'college':
            col = College.objects.filter(pk=snap.target_id).first()
            if col and col.state:
                assert_states_authorized(request.user, [col.state])
        reason = ((request.data or {}).get('reason') or '').strip()
        try:
            res = CoreCatalogApplyService.rollback_to_snapshot(snapshot_id, request.user, reason)
        except Exception as exc:
            return Response({'code': 'rollback_error', 'message': str(exc)}, status=400)
        return Response(res)


class StudioDeliveryOutboxView(Phase1StudioBaseView):
    def get(self, request):
        counts_raw = DeliveryOutboxEvent.objects.values('status').annotate(total=Count('id'))
        counts = {row['status']: row['total'] for row in counts_raw}
        events = [
            {
                'id': ev.id,
                'event_type': ev.event_type,
                'status': ev.status,
                'attempts': ev.attempts,
                'last_error': ev.last_error,
                'next_retry_at': ev.next_retry_at.isoformat(),
                'created_at': ev.created_at.isoformat(),
                'processed_at': ev.processed_at.isoformat() if ev.processed_at else None,
            }
            for ev in DeliveryOutboxEvent.objects.all()[:50]
        ]
        return Response({'counts': counts, 'events': events})

    def post(self, request):
        roles = get_user_cms_roles(request.user)
        if not (roles & {ROLE_SUPER_ADMIN, ROLE_PUBLISHER}):
            return Response({'code': 'permission_denied', 'message': 'Publisher or Super Admin required.'}, status=403)
        summary = sweep_due_outbox_events(limit=100)
        return Response({'message': 'Outbox retry sweep completed.', **summary})
