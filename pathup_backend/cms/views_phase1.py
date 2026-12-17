import csv
import hashlib
import secrets
from datetime import timedelta
from types import SimpleNamespace

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import OperationalError, connection, transaction
from django.db.models import Count, Q
from django.http import StreamingHttpResponse
from django.utils import timezone
from django.utils.dateparse import parse_date
from django_redis import get_redis_connection
from rest_framework import status, views
from rest_framework.authentication import SessionAuthentication
from rest_framework.pagination import LimitOffsetPagination
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle, UserRateThrottle

from colleges.models import College, CollegeCorrectionReport, CollegeCourse, Course
from colleges.search_service import get_meilisearch_client

from .auth import (
    CMSJWTAuthentication,
    CMSPreAuthJWTAuthentication,
    decode_cms_token,
    ensure_security_profile,
    issue_cms_tokens,
    record_login_event,
    resolve_cms_user_from_payload,
    revoke_all_user_sessions,
    revoke_session_by_id,
)
from .mfa import (
    build_otpauth_uri,
    decrypt_totp_secret,
    encrypt_totp_secret,
    generate_backup_codes,
    generate_qr_svg,
    generate_totp_secret,
    hash_backup_code,
    verify_totp_code,
)
from .models import (
    CMSNotification,
    CMSSetting,
    ClaimEvidence,
    ContentCategory,
    ContentTag,
    DataProposal,
    DeliveryOutboxEvent,
    EditorialArticle,
    EditorialAsset,
    EditorialAuditLog,
    EditorialTask,
    LoginAuditEvent,
    PasswordResetRequest,
    RolePermissionMatrix,
    UserEditorialScope,
    UserInvitation,
    UserSecurityProfile,
    UserSessionRecord,
)
from .permissions import (
    ALL_CMS_ROLES,
    DEFAULT_ROLE_MATRIX,
    PRIVILEGED_MFA_ROLES,
    ROLE_ANALYST,
    ROLE_DATA_REVIEWER,
    ROLE_DEFINITIONS,
    ROLE_PUBLISHER,
    ROLE_SEO_MANAGER,
    ROLE_SUPER_ADMIN,
    ROLE_TO_GROUP,
    CanExportAuditLogs,
    CanManageCMSUsers,
    CanManageTasks,
    IsCMSStaff,
    clear_user_roles_cache,
    ensure_cms_groups,
    get_user_cms_roles,
    normalize_role_list,
    user_requires_mfa,
)
from .scoping import (
    DEFAULT_KEY_REGIONS,
    assert_states_authorized,
    get_user_region_scope,
    normalize_state_list,
    sanitize_csv_cell,
    scope_college_queryset,
    scope_task_queryset,
)
from .serializers import (
    CMSNotificationSerializer,
    EditorialAuditLogSerializer,
    EditorialTaskSerializer,
    LoginAuditEventSerializer,
    UserInvitationSerializer,
    UserSessionRecordSerializer,
    serialize_studio_user,
)
from .services import notify_other_super_admins, record_audit_log


class Phase1StudioThrottle(UserRateThrottle):
    scope = 'cms_studio'


class Phase1StudioBaseView(views.APIView):
    authentication_classes = [CMSJWTAuthentication, SessionAuthentication]
    permission_classes = [IsCMSStaff]
    throttle_classes = [Phase1StudioThrottle]


class Phase1LoginThrottle(AnonRateThrottle):
    scope = 'cms_login'


def _hash_token(raw_token: str) -> str:
    return hashlib.sha256((raw_token or '').strip().encode('utf-8')).hexdigest()


# ─── MFA Enrollment & Verification (Pre-Auth + Authenticated) ────────────────


class CMSMFAEnrollView(views.APIView):
    authentication_classes = [CMSPreAuthJWTAuthentication, SessionAuthentication]
    permission_classes = [IsCMSStaff]

    def post(self, request):
        user = request.user
        profile = ensure_security_profile(user)
        regenerate = bool((request.data or {}).get('regenerate'))

        if profile.mfa_enabled and not (isinstance(request.auth, dict) and request.auth.get('mfa_ok')):
            return Response(
                {'code': 'mfa_already_enabled', 'message': 'MFA is already enabled. Verify your current 6-digit code first.'},
                status=400,
            )

        secret = ''
        if profile.pending_totp_secret_encrypted and not regenerate:
            secret = decrypt_totp_secret(profile.pending_totp_secret_encrypted)
        if not secret:
            secret = generate_totp_secret()
            profile.pending_totp_secret_encrypted = encrypt_totp_secret(secret)
            profile.save(update_fields=['pending_totp_secret_encrypted', 'updated_at'])

        otpauth_uri = build_otpauth_uri(user.username, secret)
        try:
            qr_svg = generate_qr_svg(otpauth_uri)
        except Exception:
            qr_svg = ''

        return Response({
            'secret': secret,
            'otpauth_uri': otpauth_uri,
            'qr_svg': qr_svg,
            'issuer': getattr(settings, 'CMS_MFA_ISSUER', 'PathUp CMS Studio'),
            'already_enabled': profile.mfa_enabled,
            'server_time_utc': timezone.now().strftime('%Y-%m-%d %H:%M:%S UTC'),
        })


class CMSMFAVerifyView(views.APIView):
    authentication_classes = [CMSPreAuthJWTAuthentication, SessionAuthentication]
    permission_classes = [IsCMSStaff]

    @transaction.atomic
    def post(self, request):
        user = request.user
        data = request.data or {}
        code = str(data.get('code') or '').strip()
        if not code:
            return Response({'code': 'missing_code', 'message': 'Enter a 6-digit authenticator code or recovery code.'}, status=400)

        profile = UserSecurityProfile.objects.select_for_update().filter(user=user).first()
        if profile is None:
            profile = UserSecurityProfile.objects.create(user=user)

        generated_backup_codes = None

        if profile.pending_totp_secret_encrypted and (not profile.mfa_enabled or data.get('confirm_reenroll')):
            pending_secret = decrypt_totp_secret(profile.pending_totp_secret_encrypted)
            if not verify_totp_code(pending_secret, code):
                record_login_event(request, user=user, event_type='mfa_failed', details={'stage': 'enrollment'})
                return Response({'code': 'invalid_mfa_code', 'message': 'Invalid 6-digit setup code.'}, status=400)

            plain_codes, hashed_codes = generate_backup_codes()
            profile.totp_secret_encrypted = profile.pending_totp_secret_encrypted
            profile.pending_totp_secret_encrypted = ''
            profile.mfa_enabled = True
            profile.mfa_enrolled_at = timezone.now()
            profile.last_mfa_verified_at = timezone.now()
            profile.backup_codes_hashes = hashed_codes
            profile.save()
            generated_backup_codes = plain_codes
            record_login_event(request, user=user, event_type='mfa_enrolled')
            record_audit_log(action='mfa_enrolled', actor=user, reason='Enabled TOTP MFA for Studio account.')
        else:
            if not profile.mfa_enabled or not profile.totp_secret_encrypted:
                return Response(
                    {'code': 'mfa_not_enrolled', 'message': 'Initialize MFA setup via /auth/mfa/enroll/ first.'},
                    status=400,
                )
            active_secret = decrypt_totp_secret(profile.totp_secret_encrypted)
            valid = verify_totp_code(active_secret, code)
            used_backup = False

            if not valid:
                candidate_hash = hash_backup_code(code)
                stored_hashes = list(profile.backup_codes_hashes or [])
                if candidate_hash in stored_hashes:
                    stored_hashes.remove(candidate_hash)
                    profile.backup_codes_hashes = stored_hashes
                    valid = True
                    used_backup = True

            if not valid:
                record_login_event(request, user=user, event_type='mfa_failed', details={'stage': 'challenge'})
                return Response({'code': 'invalid_mfa_code', 'message': 'Invalid authenticator or recovery code.'}, status=400)

            profile.last_mfa_verified_at = timezone.now()
            profile.save(update_fields=['backup_codes_hashes', 'last_mfa_verified_at', 'updated_at'])
            record_login_event(
                request,
                user=user,
                event_type='mfa_verified',
                details={'used_backup_code': used_backup},
            )

        # Revoke the prior pre-auth setup/challenge session and issue full operational tokens
        if isinstance(request.auth, dict) and request.auth.get('sid'):
            revoke_session_by_id(request.auth['sid'], actor=user, reason='mfa_upgraded')

        tokens = issue_cms_tokens(user, request=request, mfa_verified=True)
        resp = {**tokens, 'user': serialize_studio_user(user)}
        if generated_backup_codes is not None:
            resp['backup_codes'] = generated_backup_codes
        return Response(resp)


class CMSPasswordResetRequestView(views.APIView):
    permission_classes = [AllowAny]
    throttle_classes = [Phase1LoginThrottle]

    def post(self, request):
        identifier = (request.data or {}).get('identifier') or (request.data or {}).get('username') or ''
        identifier = str(identifier).strip()
        if not identifier:
            return Response({'code': 'validation_error', 'message': 'Username or email is required.'}, status=400)

        User = get_user_model()
        user = User.objects.filter(Q(username__iexact=identifier) | Q(email__iexact=identifier), is_active=True).first()
        if user and (user.is_superuser or get_user_cms_roles(user)):
            raw_token = secrets.token_urlsafe(32)
            PasswordResetRequest.objects.create(
                user=user,
                token_hash=_hash_token(raw_token),
                expires_at=timezone.now() + timedelta(minutes=30),
            )
            record_login_event(request, user=user, event_type='password_reset_requested')

        return Response({
            'message': 'If an active CMS staff account matches that username or email, reset instructions have been issued.',
        })


class CMSPasswordResetConfirmView(views.APIView):
    permission_classes = [AllowAny]
    throttle_classes = [Phase1LoginThrottle]

    @transaction.atomic
    def post(self, request):
        data = request.data or {}
        raw_token = (data.get('token') or '').strip()
        new_password = data.get('new_password') or ''
        if not raw_token or not new_password:
            return Response({'code': 'validation_error', 'message': 'Reset token and new password are required.'}, status=400)

        req = PasswordResetRequest.objects.select_for_update().select_related('user').filter(token_hash=_hash_token(raw_token)).first()
        if not req or not req.is_active():
            return Response({'code': 'invalid_token', 'message': 'Reset link is invalid or expired.'}, status=400)

        try:
            validate_password(new_password, user=req.user)
        except DjangoValidationError as exc:
            return Response({'code': 'weak_password', 'message': ' '.join(exc.messages)}, status=400)

        req.user.set_password(new_password)
        req.user.save(update_fields=['password'])
        req.used_at = timezone.now()
        req.save(update_fields=['used_at'])
        revoke_all_user_sessions(req.user, actor=req.user, reason='password_reset')
        record_audit_log(action='password_reset', actor=req.user, reason='Password reset confirmed via token.')
        return Response({'message': 'Password updated and all prior sessions revoked. You may now sign in.'})


class CMSInvitationAcceptView(views.APIView):
    permission_classes = [AllowAny]
    throttle_classes = [Phase1LoginThrottle]

    def get(self, request):
        raw_token = (request.query_params.get('token') or '').strip()
        inv = UserInvitation.objects.filter(token_hash=_hash_token(raw_token)).first()
        if not inv or not inv.is_active():
            return Response({'code': 'invalid_invite', 'message': 'Invitation link is invalid, revoked, or expired.'}, status=404)
        return Response({'invitation': UserInvitationSerializer(inv).data})

    @transaction.atomic
    def post(self, request):
        data = request.data or {}
        raw_token = (data.get('token') or '').strip()
        username = (data.get('username') or '').strip()
        password = data.get('password') or ''
        full_name = (data.get('full_name') or '').strip()
        if not raw_token or not username or not password:
            return Response({'code': 'validation_error', 'message': 'Token, username, and password are required.'}, status=400)

        inv = UserInvitation.objects.select_for_update().filter(token_hash=_hash_token(raw_token)).first()
        if not inv or not inv.is_active():
            return Response({'code': 'invalid_invite', 'message': 'Invitation link is invalid, revoked, or expired.'}, status=400)

        User = get_user_model()
        if User.objects.filter(username__iexact=username).exists():
            return Response({'code': 'username_taken', 'message': 'That username is already registered.'}, status=409)

        parts = (full_name or inv.full_name or '').split(None, 1)
        new_user = User(
            username=username,
            email=inv.email,
            first_name=parts[0] if parts else '',
            last_name=parts[1] if len(parts) > 1 else '',
            is_staff=True,
            is_active=True,
        )
        try:
            validate_password(password, user=new_user)
        except DjangoValidationError as exc:
            return Response({'code': 'weak_password', 'message': ' '.join(exc.messages)}, status=400)

        new_user.set_password(password)
        new_user.save()

        groups_map = ensure_cms_groups()
        for role_key in normalize_role_list(inv.roles):
            if role_key in groups_map:
                new_user.groups.add(groups_map[role_key])

        UserEditorialScope.objects.update_or_create(
            user=new_user,
            defaults={
                'all_states': bool(inv.all_states),
                'allowed_states': normalize_state_list(inv.allowed_states),
                'updated_by': inv.invited_by,
            },
        )
        UserSecurityProfile.objects.get_or_create(user=new_user)

        inv.accepted_by = new_user
        inv.accepted_at = timezone.now()
        inv.save(update_fields=['accepted_by', 'accepted_at'])
        record_login_event(request, user=new_user, event_type='invite_accepted', details={'invite_id': inv.id})
        record_audit_log(
            action='accept_invitation',
            actor=new_user,
            metadata={'invite_id': inv.id, 'roles': inv.roles, 'allowed_states': inv.allowed_states},
        )
        tokens = issue_cms_tokens(new_user, request=request)
        return Response({**tokens, 'user': serialize_studio_user(new_user)}, status=201)


# ─── Profile & Active Session / Security Self-Service ────────────────────────


class StudioProfileView(Phase1StudioBaseView):
    def get(self, request):
        return Response({'user': serialize_studio_user(request.user)})

    @transaction.atomic
    def patch(self, request):
        user = request.user
        data = request.data or {}
        profile = ensure_security_profile(user)
        sec_fields = []
        user_fields = []

        if 'first_name' in data:
            user.first_name = str(data['first_name'] or '').strip()[:150]
            user_fields.append('first_name')
        if 'last_name' in data:
            user.last_name = str(data['last_name'] or '').strip()[:150]
            user_fields.append('last_name')
        if 'theme_preference' in data and data['theme_preference'] in ('light', 'dark'):
            profile.theme_preference = data['theme_preference']
            sec_fields.append('theme_preference')
        if 'dashboard_layout' in data and isinstance(data['dashboard_layout'], dict):
            profile.dashboard_layout = data['dashboard_layout']
            sec_fields.append('dashboard_layout')

        if data.get('new_password'):
            cur_pwd = data.get('current_password') or ''
            if not user.check_password(cur_pwd):
                return Response({'code': 'invalid_password', 'message': 'Current password is incorrect.'}, status=400)
            try:
                validate_password(data['new_password'], user=user)
            except DjangoValidationError as exc:
                return Response({'code': 'weak_password', 'message': ' '.join(exc.messages)}, status=400)
            user.set_password(data['new_password'])
            user_fields.append('password')
            current_sid = request.auth.get('sid') if isinstance(request.auth, dict) else None
            revoke_all_user_sessions(user, actor=user, reason='self_password_change', except_session_id=current_sid)
            record_audit_log(action='self_password_change', actor=user)

        if user_fields:
            user.save(update_fields=user_fields)
        if sec_fields:
            profile.save(update_fields=sec_fields + ['updated_at'])

        return Response({'user': serialize_studio_user(user)})


class StudioSecuritySessionsView(Phase1StudioBaseView):
    def get(self, request):
        sessions = UserSessionRecord.objects.filter(user=request.user).order_by('-created_at')[:30]
        events = LoginAuditEvent.objects.filter(user=request.user).order_by('-created_at')[:25]
        current_sid = request.auth.get('sid') if isinstance(request.auth, dict) else None
        return Response({
            'current_session_id': current_sid,
            'sessions': UserSessionRecordSerializer(sessions, many=True).data,
            'login_events': LoginAuditEventSerializer(events, many=True).data,
            'user': serialize_studio_user(request.user),
        })


class StudioSecuritySessionRevokeView(Phase1StudioBaseView):
    def post(self, request, session_id):
        if str(session_id) == 'all':
            keep_current = bool((request.data or {}).get('keep_current', True))
            current_sid = request.auth.get('sid') if (keep_current and isinstance(request.auth, dict)) else None
            count = revoke_all_user_sessions(
                request.user, actor=request.user, reason='user_revoked_all', except_session_id=current_sid
            )
            record_login_event(request, user=request.user, event_type='session_revoked', details={'count': count, 'all': True})
            return Response({'revoked_count': count})

        target = UserSessionRecord.objects.filter(session_id=session_id, user=request.user).first()
        if not target:
            return Response({'code': 'not_found', 'message': 'Session not found.'}, status=404)
        revoke_session_by_id(str(target.session_id), actor=request.user, reason='user_revoked_session')
        record_login_event(
            request, user=request.user, event_type='session_revoked', details={'session_id': str(target.session_id)}
        )
        return Response({'revoked': True, 'session_id': str(target.session_id)})


# ─── Scoped Real-Data Dashboard & Global Search ──────────────────────────────


def _is_mysql_access_denied(exc: OperationalError) -> bool:
    return bool(getattr(exc, 'args', None) and exc.args[0] in (1142, 1143))


def _runtime_governance_isolated() -> bool:
    return bool(
        getattr(settings, 'PATHUP_PRIVATE_PILOT', False)
        or getattr(settings, 'PATHUP_PHASE3A_WEB_ROLE', None) == 'runtime'
    )


def _compute_real_system_health(user) -> list[dict]:
    alerts = []
    # MySQL check
    mysql_ok = True
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            cursor.fetchone()
    except Exception as exc:
        mysql_ok = False
        alerts.append({'service': 'MySQL', 'status': 'degraded', 'message': str(exc)[:120]})

    # Redis check
    redis_ok = True
    try:
        conn = get_redis_connection('default')
        conn.ping()
    except Exception:
        redis_ok = False
        alerts.append({
            'service': 'Redis Cache',
            'status': 'warning',
            'message': 'Redis unreachable; session revocation is operating via fail-closed DB fallback.',
        })

    # Meilisearch check
    meili_ok = False
    try:
        client = get_meilisearch_client()
        meili_ok = bool(client.is_healthy())
    except Exception:
        meili_ok = False
    if not meili_ok:
        alerts.append({
            'service': 'Meilisearch',
            'status': 'warning',
            'message': 'Search node unreachable or not running locally.',
        })

    # Outbox Dead-Letter / Failed Queue check (explicitly unavailable in isolated ordinary runtime)
    outbox_available = not _runtime_governance_isolated()
    dlq_count = None
    failed_outbox_count = None
    if outbox_available:
        try:
            dlq_count = DeliveryOutboxEvent.objects.filter(status=DeliveryOutboxEvent.STATUS_DEAD_LETTER).count()
            failed_outbox_count = DeliveryOutboxEvent.objects.filter(status=DeliveryOutboxEvent.STATUS_FAILED).count()
        except OperationalError as exc:
            if not _is_mysql_access_denied(exc):
                raise
            outbox_available = False
            dlq_count = None
            failed_outbox_count = None

    if outbox_available:
        if dlq_count > 0:
            alerts.append({
                'service': 'Delivery Outbox',
                'status': 'critical',
                'message': f"{dlq_count} outbox delivery event(s) reached DEAD_LETTER; inspect /studio/verification.",
            })
        elif failed_outbox_count > 0:
            alerts.append({
                'service': 'Delivery Outbox',
                'status': 'warning',
                'message': f"{failed_outbox_count} outbox event(s) queued for automatic retry.",
            })

    # MFA reminder for active user
    sec = ensure_security_profile(user)
    if user_requires_mfa(user) and not sec.mfa_enabled:
        alerts.append({
            'service': 'Account MFA',
            'status': 'critical',
            'message': 'Your role requires TOTP Multi-Factor Authentication enrollment.',
        })

    return {
        'services': {
            'mysql': 'connected' if mysql_ok else 'degraded',
            'redis': 'connected' if redis_ok else 'degraded',
            'meilisearch': 'connected' if meili_ok else 'offline',
            'outbox_dead_letter': dlq_count,
            'outbox_available': outbox_available,
            'outbox_status': 'connected' if outbox_available else 'isolated_unavailable',
        },
        'alerts': alerts,
    }


def _collect_v2_catalog_dashboard_metrics(user, region_filter: str, all_states: bool, allowed_states: list[str]) -> dict:
    """Read active-release Core V2 catalog metrics via runtime-accessible public projections."""
    from core_v2.governance import PublicCollegeProjection, PublicFeeProjection, PublicOfferingProjection
    from core_v2.public_catalog import CatalogRead

    catalog = CatalogRead(SimpleNamespace(query_params={}, headers={}))
    all_colleges_qs = scope_college_queryset(
        catalog.rows(PublicCollegeProjection),
        user,
        state_field='payload__state',
    )
    all_college_rows = list(all_colleges_qs.values_list('campus_id', 'payload'))

    if region_filter:
        scoped_college_rows = [
            (cid, p) for cid, p in all_college_rows
            if (p.get('state') or '').strip().lower() == region_filter.lower()
        ]
    else:
        scoped_college_rows = all_college_rows

    total_colleges = len(scoped_college_rows)
    published_colleges = total_colleges
    draft_colleges = 0

    campus_ids = [cid for cid, _ in scoped_college_rows]
    offering_rows = (
        list(
            catalog.rows(PublicOfferingProjection)
            .filter(campus_id__in=campus_ids)
            .values_list('offering_id', 'campus_id', 'course_id', 'payload')
        )
        if campus_ids
        else []
    )
    total_offerings = len(offering_rows)
    offering_ids = [oid for oid, _, _, _ in offering_rows]
    fee_offering_ids = (
        set(
            catalog.rows(PublicFeeProjection)
            .filter(offering_id__in=offering_ids)
            .values_list('offering_id', flat=True)
        )
        if offering_ids
        else set()
    )
    offerings_with_fees = sum(
        1
        for oid, _, _, payload in offering_rows
        if oid in fee_offering_ids
        or any(
            any(c.get('status') in ('known', 'confirmed_zero') for c in (s.get('components') or []))
            for s in (payload.get('fee_schedules') or [])
        )
    )

    if region_filter or not all_states:
        total_courses = len({course_id for _, _, course_id, _ in offering_rows})
    else:
        total_courses = catalog.references('course').count()

    if total_colleges > 0:
        with_web = sum(1 for _, p in scoped_college_rows if p.get('website_url'))
        with_univ = sum(
            1 for _, p in scoped_college_rows
            if p.get('university_name') or ((p.get('detail') or {}).get('university'))
        )
        with_courses = sum(1 for _, p in scoped_college_rows if (p.get('course_count') or 0) > 0)
        with_accred = sum(
            1 for _, p in scoped_college_rows
            if p.get('accreditation_facets') or ((p.get('detail') or {}).get('accreditations'))
        )
        college_cov = round(((with_web + with_univ + with_courses + with_accred) / (4 * total_colleges)) * 100)
    else:
        college_cov = 0

    all_campus_ids = [cid for cid, _ in all_college_rows]
    offerings_per_campus: dict[int, int] = {}
    if all_campus_ids:
        for cid in (
            catalog.rows(PublicOfferingProjection)
            .filter(campus_id__in=all_campus_ids)
            .values_list('campus_id', flat=True)
        ):
            offerings_per_campus[cid] = offerings_per_campus.get(cid, 0) + 1

    region_rows = []
    target_regions = [region_filter] if region_filter else DEFAULT_KEY_REGIONS
    allowed_lower = {s.lower() for s in allowed_states}
    for reg in target_regions:
        if not all_states and reg.lower() not in allowed_lower:
            continue
        reg_colleges = [
            (cid, p) for cid, p in all_college_rows
            if (p.get('state') or '').strip().lower() == reg.lower()
        ]
        r_col_cnt = len(reg_colleges)
        r_course_cnt = sum(offerings_per_campus.get(cid, 0) for cid, _ in reg_colleges)
        if r_col_cnt > 0:
            rw = sum(1 for _, p in reg_colleges if p.get('website_url'))
            ru = sum(
                1 for _, p in reg_colleges
                if p.get('university_name') or ((p.get('detail') or {}).get('university'))
            )
            rc = sum(1 for _, p in reg_colleges if (p.get('course_count') or 0) > 0)
            r_cov = round(((rw + ru + rc) / (3 * r_col_cnt)) * 100)
        else:
            r_cov = 0
        region_rows.append({
            'region': reg,
            'colleges': r_col_cnt,
            'courses': r_course_cnt,
            'coverage': r_cov,
        })

    return {
        'total_colleges': total_colleges,
        'published_colleges': published_colleges,
        'draft_colleges': draft_colleges,
        'total_offerings': total_offerings,
        'offerings_with_fees': offerings_with_fees,
        'total_courses': total_courses,
        'college_cov': college_cov,
        'region_rows': region_rows,
    }


class StudioDashboardV2View(Phase1StudioBaseView):
    def get(self, request):
        from pathup_backend.pilot import compatibility_enabled

        days_raw = request.query_params.get('days', '30')
        try:
            days = max(1, min(int(days_raw), 365))
        except ValueError:
            days = 30

        region_filter = (request.query_params.get('region') or '').strip()
        if region_filter:
            try:
                assert_states_authorized(request.user, region_filter)
            except Exception as exc:
                return Response({'code': 'permission_denied', 'message': str(exc)}, status=403)

        all_states, allowed_states = get_user_region_scope(request.user)
        use_v2_catalog = compatibility_enabled()
        v2_metrics = None
        if use_v2_catalog:
            try:
                v2_metrics = _collect_v2_catalog_dashboard_metrics(
                    request.user, region_filter, all_states, allowed_states
                )
            except OperationalError as exc:
                if not _is_mysql_access_denied(exc):
                    raise
                v2_metrics = {
                    'total_colleges': 0,
                    'published_colleges': 0,
                    'draft_colleges': 0,
                    'total_offerings': 0,
                    'offerings_with_fees': 0,
                    'total_courses': 0,
                    'college_cov': 0,
                    'region_rows': [],
                }

        if v2_metrics is not None:
            total_colleges = v2_metrics['total_colleges']
            published_colleges = v2_metrics['published_colleges']
            draft_colleges = v2_metrics['draft_colleges']
            total_offerings = v2_metrics['total_offerings']
            offerings_with_fees = v2_metrics['offerings_with_fees']
            total_courses = v2_metrics['total_courses']
        else:
            colleges_qs = scope_college_queryset(College.objects.filter(is_archived=False), request.user)
            if region_filter:
                colleges_qs = colleges_qs.filter(state__iexact=region_filter)

            total_colleges = colleges_qs.count()
            published_colleges = colleges_qs.filter(status='completed').count()
            draft_colleges = colleges_qs.filter(status='draft').count()

            offerings_qs = CollegeCourse.objects.filter(college__in=colleges_qs, is_offered=True)
            total_offerings = offerings_qs.count()
            offerings_with_fees = offerings_qs.filter(tuition_status__in=('known', 'confirmed_zero')).count()
            total_courses = Course.objects.filter(colleges_offering__in=offerings_qs).distinct().count() if region_filter or not all_states else Course.objects.count()

        articles_qs = EditorialArticle.objects.select_related('category', 'owner', 'working_revision', 'published_revision')
        counts_raw = articles_qs.values('status').annotate(total=Count('id'))
        art_counts = {row['status']: row['total'] for row in counts_raw}

        now = timezone.now()
        window_start = now - timedelta(days=days)
        published_articles_count = art_counts.get('PUBLISHED', 0)
        published_in_period = articles_qs.filter(status='PUBLISHED', published_at__gte=window_start).count()

        in_review_articles = list(
            articles_qs.filter(Q(status='IN_REVIEW') | Q(working_revision__workflow_status='IN_REVIEW'))
            .distinct()
            .order_by('-updated_at')[:10]
        )
        proposals_available = not _runtime_governance_isolated()
        pending_proposals = []
        pending_proposals_count = None
        if proposals_available:
            try:
                proposals_qs = scope_college_queryset(
                    DataProposal.objects.select_related('target_college', 'submitted_by', 'created_by')
                    .filter(status__in=(DataProposal.STATUS_IN_REVIEW, DataProposal.STATUS_APPROVED, DataProposal.STATUS_CONFLICT)),
                    request.user,
                    state_field='target_state',
                )
                if region_filter:
                    proposals_qs = proposals_qs.filter(target_state__iexact=region_filter)
                pending_proposals_count = proposals_qs.count()
                pending_proposals = list(proposals_qs.order_by('-updated_at')[:10])
            except OperationalError as exc:
                if not _is_mysql_access_denied(exc):
                    raise
                proposals_available = False
                pending_proposals = []
                pending_proposals_count = None

        corrections_qs = scope_college_queryset(
            CollegeCorrectionReport.objects.select_related('college').filter(status='pending'),
            request.user,
            state_field='college__state',
        )
        if region_filter:
            corrections_qs = corrections_qs.filter(college__state__iexact=region_filter)
        pending_corrections = list(corrections_qs.order_by('-created_at')[:10])
        pending_claims_count = ClaimEvidence.objects.filter(status='pending').count()
        pending_reviews_count = len(in_review_articles) + (pending_proposals_count or 0) + corrections_qs.count()

        # Real College profile field completeness on scoped colleges (Phase 1 / Core V2 baseline)
        if v2_metrics is not None:
            college_cov = v2_metrics['college_cov']
        elif total_colleges > 0:
            with_web = colleges_qs.exclude(Q(website_url__isnull=True) | Q(website_url='')).count()
            with_univ = colleges_qs.filter(university__isnull=False).count()
            with_courses = colleges_qs.filter(offered_courses__isnull=False).distinct().count()
            with_accred = colleges_qs.filter(accreditations__isnull=False).distinct().count()
            college_cov = round(((with_web + with_univ + with_courses + with_accred) / (4 * total_colleges)) * 100)
        else:
            college_cov = 0
        course_cov = round((offerings_with_fees / total_offerings) * 100) if total_offerings > 0 else 0
        total_articles_non_arch = max(1, sum(v for k, v in art_counts.items() if k != 'ARCHIVED'))
        article_cov = round((published_articles_count / total_articles_non_arch) * 100) if sum(art_counts.values()) else 0
        overall_cov = round((college_cov + course_cov + article_cov) / 3)

        # Weekly publishing activity over last 8 weeks (real published_at + audit activity counts)
        weekly_series = []
        today_date = now.date()
        start_of_this_week = today_date - timedelta(days=today_date.weekday())
        for w in range(7, -1, -1):
            wk_start = start_of_this_week - timedelta(days=w * 7)
            wk_end = wk_start + timedelta(days=7)
            pub_cnt = EditorialArticle.objects.filter(
                published_at__date__gte=wk_start, published_at__date__lt=wk_end
            ).count()
            edit_cnt = EditorialAuditLog.objects.filter(
                created_at__date__gte=wk_start, created_at__date__lt=wk_end
            ).count()
            weekly_series.append({
                'label': wk_start.strftime('%b %d'),
                'articles': pub_cnt,
                'updates': edit_cnt,
                'seo_pages': 0,  # Unlocks in Phase 4
            })

        # Key region breakdown (Kerala, Karnataka, Tamil Nadu filtered by user's authorized scope)
        if v2_metrics is not None:
            region_rows = v2_metrics['region_rows']
        else:
            region_rows = []
            target_regions = [region_filter] if region_filter else DEFAULT_KEY_REGIONS
            for reg in target_regions:
                if not all_states and reg.lower() not in {s.lower() for s in allowed_states}:
                    continue
                r_cols = College.objects.filter(state__iexact=reg)
                r_col_cnt = r_cols.count()
                r_course_cnt = CollegeCourse.objects.filter(college__state__iexact=reg).count()
                if r_col_cnt > 0:
                    rw = r_cols.exclude(Q(website_url__isnull=True) | Q(website_url='')).count()
                    ru = r_cols.filter(university__isnull=False).count()
                    rc = r_cols.filter(offered_courses__isnull=False).distinct().count()
                    r_cov = round(((rw + ru + rc) / (3 * r_col_cnt)) * 100)
                else:
                    r_cov = 0
                region_rows.append({
                    'region': reg,
                    'colleges': r_col_cnt,
                    'courses': r_course_cnt,
                    'coverage': r_cov,
                })

        # Review queue combined list
        review_queue = []
        for art in in_review_articles:
            rev = art.working_revision
            review_queue.append({
                'id': f"article-{art.id}",
                'item_id': art.id,
                'title': rev.title if rev else art.slug,
                'type': 'Article',
                'submitted_by': (rev.submitted_by.username if (rev and rev.submitted_by) else (art.owner.username if art.owner else 'editor')),
                'created_at': (rev.submitted_at or art.updated_at).isoformat(),
                'href': f"/studio/articles/{art.id}/edit",
            })
        for prop in pending_proposals:
            review_queue.append({
                'id': f"proposal-{prop.id}",
                'item_id': prop.id,
                'title': prop.title,
                'type': f"Data ({prop.status})",
                'submitted_by': (prop.submitted_by.username if prop.submitted_by else (prop.created_by.username if prop.created_by else 'editor')),
                'created_at': (prop.submitted_at or prop.updated_at).isoformat(),
                'href': f"/studio/verification?proposal={prop.id}",
            })
        for cr in pending_corrections:
            review_queue.append({
                'id': f"correction-{cr.id}",
                'item_id': cr.id,
                'title': f"{cr.college.name} ({cr.field_name})",
                'type': 'Correction',
                'submitted_by': cr.reporter_email or 'Public Report',
                'created_at': cr.created_at.isoformat(),
                'href': f"/studio/colleges/{cr.college_id}/edit" if cr.college_id else '/studio/verification',
            })
        review_queue.sort(key=lambda r: r['created_at'], reverse=True)

        recent_activity = EditorialAuditLogSerializer(
            EditorialAuditLog.objects.all()[:10], many=True
        ).data

        tasks_qs = scope_task_queryset(EditorialTask.objects.select_related('assigned_to', 'linked_article', 'linked_college'), request.user)
        tasks_list = EditorialTaskSerializer(tasks_qs.order_by('status', 'due_date', '-id')[:10], many=True).data

        scheduled_dates = list(
            EditorialArticle.objects.filter(status='SCHEDULED', scheduled_publish_at__isnull=False)
            .values('id', 'slug', 'scheduled_publish_at')[:15]
        )

        # Preserve Phase-0 queue fields as well so existing dashboard consumers stay working
        queues = {
            'my_drafts': [
                {'id': a.id, 'slug': a.slug, 'status': a.status, 'title': a.working_revision.title if a.working_revision else a.slug}
                for a in articles_qs.filter(owner=request.user, status__in=['DRAFT', 'CHANGES_REQUESTED'])[:12]
            ],
            'pending_review': review_queue[:12],
            'ready_to_publish': [
                {'id': a.id, 'slug': a.slug, 'status': a.status, 'title': a.working_revision.title if a.working_revision else a.slug}
                for a in articles_qs.filter(status='APPROVED')[:12]
            ],
        }

        return Response({
            'period_days': days,
            'scope': {
                'all_states': all_states,
                'allowed_states': allowed_states,
                'active_region': region_filter or 'All',
                'available_regions': DEFAULT_KEY_REGIONS if all_states else allowed_states,
            },
            'kpis': {
                'total_colleges': total_colleges,
                'published_colleges': published_colleges,
                'draft_colleges': draft_colleges,
                'total_courses': total_courses,
                'total_offerings': total_offerings,
                'offerings_with_fees': offerings_with_fees,
                'published_articles': published_articles_count,
                'published_articles_in_period': published_in_period,
                'pending_reviews': pending_reviews_count,
                'pending_proposals': pending_proposals_count,
                'proposals_available': proposals_available,
                'pending_claims': pending_claims_count,
                'pending_corrections': corrections_qs.count(),
            },
            'counts': {
                'DRAFT': art_counts.get('DRAFT', 0),
                'IN_REVIEW': art_counts.get('IN_REVIEW', 0),
                'CHANGES_REQUESTED': art_counts.get('CHANGES_REQUESTED', 0),
                'APPROVED': art_counts.get('APPROVED', 0),
                'SCHEDULED': art_counts.get('SCHEDULED', 0),
                'PUBLISHED': published_articles_count,
                'ARCHIVED': art_counts.get('ARCHIVED', 0),
                'total': sum(art_counts.values()),
            },
            'coverage': {
                'overall_percent': overall_cov,
                'colleges_percent': college_cov,
                'courses_percent': course_cov,
                'articles_percent': article_cov,
                'seo_pages_percent': None,  # Phase 4 feature
                'phase_note': 'Core Data Governance & Offering Fee Schedules active; SEO landing pages activate in Phase 4.',
            },
            'weekly_publishing': weekly_series,
            'region_breakdown': region_rows,
            'recent_activity': recent_activity,
            'review_queue': review_queue[:8],
            'tasks': tasks_list,
            'scheduled_deadlines': [
                {'id': s['id'], 'slug': s['slug'], 'date': s['scheduled_publish_at'].isoformat()}
                for s in scheduled_dates
            ],
            'system_health': _compute_real_system_health(request.user),
            'queues': queues,
            'user': serialize_studio_user(request.user),
        })


class StudioGlobalSearchView(Phase1StudioBaseView):
    def get(self, request):
        q = (request.query_params.get('q') or '').strip()
        if not q:
            return Response({'colleges': [], 'courses': [], 'articles': [], 'assets': [], 'tasks': [], 'users': []})

        colleges = scope_college_queryset(College.objects.all(), request.user).filter(
            Q(name__icontains=q) | Q(city__icontains=q) | Q(state__icontains=q) | Q(aicte_id__icontains=q)
        )[:5]

        courses = Course.objects.select_related('degree', 'specialization').filter(
            Q(degree__name__icontains=q) | Q(specialization__name__icontains=q) | Q(slug__icontains=q)
        )[:5]

        articles = EditorialArticle.objects.select_related('working_revision', 'published_revision').filter(
            Q(slug__icontains=q)
            | Q(working_revision__title__icontains=q)
            | Q(published_revision__title__icontains=q)
        )[:5]

        assets = EditorialAsset.objects.filter(Q(title__icontains=q) | Q(alt_text__icontains=q))[:4]
        tasks = scope_task_queryset(EditorialTask.objects.filter(title__icontains=q), request.user)[:4]

        users_res = []
        roles = get_user_cms_roles(request.user)
        if request.user.is_superuser or ROLE_SUPER_ADMIN in roles:
            User = get_user_model()
            matched_users = User.objects.filter(is_active=True).filter(
                Q(username__icontains=q) | Q(email__icontains=q) | Q(first_name__icontains=q) | Q(last_name__icontains=q)
            )[:4]
            users_res = [
                {'id': u.id, 'username': u.username, 'full_name': u.get_full_name() or u.username, 'email': u.email}
                for u in matched_users
            ]

        return Response({
            'colleges': [
                {'id': c.id, 'name': c.name, 'city': c.city, 'state': c.state, 'status': c.status}
                for c in colleges
            ],
            'courses': [
                {'id': c.id, 'name': str(c), 'slug': c.slug}
                for c in courses
            ],
            'articles': [
                {
                    'id': a.id,
                    'title': (a.working_revision.title if a.working_revision else (a.published_revision.title if a.published_revision else a.slug)),
                    'slug': a.slug,
                    'status': a.status,
                }
                for a in articles
            ],
            'assets': [{'id': a.id, 'title': a.title, 'status': a.status} for a in assets],
            'tasks': [{'id': t.id, 'title': t.title, 'status': t.status, 'due_date': t.due_date} for t in tasks],
            'users': users_res,
        })


# ─── Tasks & Notifications Endpoints ─────────────────────────────────────────


class StudioTaskListCreateView(Phase1StudioBaseView):
    def get_permissions(self):
        if self.request.method == 'POST':
            return [IsCMSStaff(), CanManageTasks()]
        return [IsCMSStaff()]

    def get(self, request):
        qs = scope_task_queryset(
            EditorialTask.objects.select_related('assigned_to', 'created_by', 'linked_article', 'linked_college'),
            request.user,
        )
        status_q = (request.query_params.get('status') or '').strip()
        if status_q:
            qs = qs.filter(status=status_q)
        if request.query_params.get('mine') == 'true':
            qs = qs.filter(Q(assigned_to=request.user) | Q(created_by=request.user))
        return Response({'results': EditorialTaskSerializer(qs[:60], many=True).data})

    def post(self, request):
        data = request.data or {}
        title = (data.get('title') or '').strip()
        if not title:
            return Response({'code': 'validation_error', 'message': 'Task title is required.'}, status=400)

        target_state = (data.get('target_state') or '').strip()
        if target_state:
            try:
                assert_states_authorized(request.user, target_state)
            except Exception as exc:
                return Response({'code': 'permission_denied', 'message': str(exc)}, status=403)

        assigned_to = None
        if data.get('assigned_to'):
            User = get_user_model()
            assigned_to = User.objects.filter(pk=data['assigned_to'], is_active=True).first()
            if not assigned_to:
                return Response({'code': 'validation_error', 'message': 'Assignee user not found.'}, status=400)

        task = EditorialTask.objects.create(
            title=title[:220],
            description=(data.get('description') or '').strip(),
            priority=data.get('priority', 'medium') if data.get('priority') in ('high', 'medium', 'low') else 'medium',
            status=data.get('status', 'todo') if data.get('status') in ('todo', 'in_progress', 'completed') else 'todo',
            due_date=parse_date(str(data['due_date'])) if data.get('due_date') else None,
            target_state=target_state[:100],
            assigned_to=assigned_to or request.user,
            created_by=request.user,
        )
        if task.status == 'completed':
            task.completed_at = timezone.now()
            task.save(update_fields=['completed_at'])

        if task.assigned_to and task.assigned_to_id != request.user.id:
            CMSNotification.objects.create(
                recipient=task.assigned_to,
                category='task',
                severity='info',
                title=f"New Editorial Task Assigned: {task.title}",
                body=f"Assigned by {request.user.username}" + (f" • Due {task.due_date}" if task.due_date else ''),
                link_path='/studio/dashboard',
                metadata={'task_id': task.id},
            )
        return Response(EditorialTaskSerializer(task).data, status=201)


class StudioTaskDetailView(Phase1StudioBaseView):
    def get_permissions(self):
        return [IsCMSStaff(), CanManageTasks()]

    def patch(self, request, task_id):
        task = EditorialTask.objects.filter(pk=task_id).first()
        if not task:
            return Response({'code': 'not_found', 'message': 'Task not found.'}, status=404)
        if task.target_state:
            try:
                assert_states_authorized(request.user, task.target_state)
            except Exception as exc:
                return Response({'code': 'permission_denied', 'message': str(exc)}, status=403)

        data = request.data or {}
        if 'title' in data and str(data['title']).strip():
            task.title = str(data['title']).strip()[:220]
        if 'description' in data:
            task.description = str(data['description'] or '').strip()
        if 'priority' in data and data['priority'] in ('high', 'medium', 'low'):
            task.priority = data['priority']
        if 'status' in data and data['status'] in ('todo', 'in_progress', 'completed'):
            task.status = data['status']
            task.completed_at = timezone.now() if data['status'] == 'completed' else None
        if 'due_date' in data:
            task.due_date = parse_date(str(data['due_date'])) if data['due_date'] else None
        task.save()
        return Response(EditorialTaskSerializer(task).data)

    def delete(self, request, task_id):
        task = EditorialTask.objects.filter(pk=task_id).first()
        if not task:
            return Response({'code': 'not_found', 'message': 'Task not found.'}, status=404)
        task.delete()
        return Response(status=204)


class StudioNotificationListView(Phase1StudioBaseView):
    def get(self, request):
        qs = CMSNotification.objects.filter(recipient=request.user)
        unread_count = qs.filter(is_read=False).count()
        if request.query_params.get('unread') == 'true':
            qs = qs.filter(is_read=False)
        return Response({
            'unread_count': unread_count,
            'results': CMSNotificationSerializer(qs[:40], many=True).data,
        })


class StudioNotificationMarkReadView(Phase1StudioBaseView):
    def post(self, request):
        data = request.data or {}
        now = timezone.now()
        if data.get('all'):
            updated = CMSNotification.objects.filter(recipient=request.user, is_read=False).update(
                is_read=True, read_at=now
            )
            return Response({'marked_read': updated})
        ids = data.get('ids') or []
        if not isinstance(ids, list):
            return Response({'code': 'validation_error', 'message': 'ids list required.'}, status=400)
        updated = CMSNotification.objects.filter(recipient=request.user, id__in=ids, is_read=False).update(
            is_read=True, read_at=now
        )
        return Response({'marked_read': updated})


# ─── Users, Invitations, Role Matrix & System Settings (Super Admin) ─────────


def _enforce_matrix_invariants(raw_matrix: dict) -> dict:
    """Apply non-overridable governance safeguards onto permission matrix updates."""
    sanitized = {}
    for role_key, base_perms in DEFAULT_ROLE_MATRIX.items():
        incoming = raw_matrix.get(role_key) if isinstance(raw_matrix, dict) else {}
        if not isinstance(incoming, dict):
            incoming = {}
        row = {k: bool(incoming.get(k, base_perms[k])) for k in base_perms}
        if role_key == ROLE_SUPER_ADMIN:
            row = {k: True for k in base_perms}
        else:
            row['settings'] = False  # Only Super Admin manages users/settings
        if role_key == ROLE_ANALYST:
            row['colleges'] = False
            row['courses'] = False
            row['articles'] = False
            row['verification'] = False
            row['settings'] = False
        sanitized[role_key] = row
    return sanitized


class StudioUserDirectoryManageView(Phase1StudioBaseView):
    permission_classes = [IsCMSStaff, CanManageCMSUsers]

    def get(self, request):
        User = get_user_model()
        ensure_cms_groups()
        qs = (
            User.objects.filter(Q(is_staff=True) | Q(groups__name__startswith='CMS_') | Q(is_superuser=True))
            .prefetch_related('groups')
            .select_related('cms_security', 'cms_scope')
            .distinct()
            .order_by('username')
        )
        q = (request.query_params.get('q') or '').strip()
        if q:
            qs = qs.filter(Q(username__icontains=q) | Q(email__icontains=q) | Q(first_name__icontains=q) | Q(last_name__icontains=q))
        status_f = (request.query_params.get('status') or '').strip().lower()
        if status_f == 'active':
            qs = qs.filter(is_active=True)
        elif status_f == 'inactive':
            qs = qs.filter(is_active=False)

        users_all = list(qs[:150])
        serialized = [serialize_studio_user(u) for u in users_all]

        role_filter = (request.query_params.get('role') or '').strip()
        if role_filter:
            serialized = [u for u in serialized if role_filter in u['roles']]
        region_filter = (request.query_params.get('region') or '').strip()
        if region_filter:
            serialized = [
                u for u in serialized
                if u['scope']['all_states'] or any(s.lower() == region_filter.lower() for s in u['scope']['allowed_states'])
            ]

        role_counts = {r['key']: 0 for r in ROLE_DEFINITIONS}
        all_staff_serialized = [serialize_studio_user(u) for u in User.objects.filter(is_staff=True).prefetch_related('groups')]
        for item in all_staff_serialized:
            for r in item['roles']:
                if r in role_counts:
                    role_counts[r] += 1

        matrix_rows = {m.role_key: m.permissions for m in RolePermissionMatrix.objects.all()}
        effective_matrix = {
            r: matrix_rows.get(r, DEFAULT_ROLE_MATRIX[r]) for r in DEFAULT_ROLE_MATRIX
        }
        settings_map = {s.key: s.value for s in CMSSetting.objects.all()}
        states_db = sorted(
            {s for s in College.objects.values_list('state', flat=True) if (s or '').strip()}
            | set(DEFAULT_KEY_REGIONS)
        )
        invitations = UserInvitationSerializer(
            UserInvitation.objects.filter(accepted_at__isnull=True, revoked_at__isnull=True)[:25], many=True
        ).data

        return Response({
            'results': serialized,
            'summary': {
                'total_users': len(all_staff_serialized),
                'active_users': sum(1 for u in all_staff_serialized if u['is_active']),
                'roles_count': len(ROLE_DEFINITIONS),
                'mfa_enabled_users': sum(1 for u in all_staff_serialized if u['mfa_enabled']),
                'custom_permissions_count': sum(1 for row in effective_matrix.values() for val in row.values() if val),
            },
            'available_roles': sorted(ALL_CMS_ROLES),
            'role_definitions': [{**r, 'user_count': role_counts.get(r['key'], 0)} for r in ROLE_DEFINITIONS],
            'role_matrix': effective_matrix,
            'settings': settings_map,
            'invitations': invitations,
            'states_catalog': states_db,
        })

    @transaction.atomic
    def post(self, request):
        User = get_user_model()
        data = request.data or {}
        user_id = data.get('user_id')
        reason = (data.get('reason') or '').strip()
        if not user_id:
            return Response({'code': 'validation_error', 'message': 'user_id is required.'}, status=400)

        target_user = User.objects.select_for_update().filter(pk=user_id).first()
        if not target_user:
            return Response({'code': 'not_found', 'message': 'User not found.'}, status=404)

        old_roles = sorted(get_user_cms_roles(target_user))
        old_all_states, old_allowed_states = get_user_region_scope(target_user)
        should_revoke = False

        # Roles update
        if 'roles' in data and isinstance(data['roles'], list):
            new_roles = normalize_role_list(data['roles'])
            if set(data['roles']) - ALL_CMS_ROLES - {'author', 'fact_reviewer', 'cms_admin'}:
                return Response({'code': 'validation_error', 'message': 'Invalid role key in payload.'}, status=400)
            if target_user.id == request.user.id and ROLE_SUPER_ADMIN not in new_roles and not target_user.is_superuser:
                return Response({'code': 'self_lockout', 'message': 'You cannot remove your own Super Admin role.'}, status=400)

            groups_map = ensure_cms_groups()
            for role_key, grp in groups_map.items():
                if role_key in new_roles:
                    target_user.groups.add(grp)
                else:
                    target_user.groups.remove(grp)
            clear_user_roles_cache(target_user)
            if new_roles and not target_user.is_staff:
                target_user.is_staff = True
                target_user.save(update_fields=['is_staff'])
            if set(old_roles) - set(new_roles):
                should_revoke = True

        # Active/Suspend update
        if 'is_active' in data:
            next_active = bool(data['is_active'])
            if target_user.id == request.user.id and not next_active:
                return Response({'code': 'self_lockout', 'message': 'You cannot suspend your own account.'}, status=400)
            if not next_active and target_user.is_active:
                should_revoke = True
            target_user.is_active = next_active
            target_user.save(update_fields=['is_active'])

        # Regional scope update
        if 'all_states' in data or 'allowed_states' in data:
            next_all = bool(data.get('all_states', old_all_states))
            next_states = [] if next_all else normalize_state_list(data.get('allowed_states', old_allowed_states))
            UserEditorialScope.objects.update_or_create(
                user=target_user,
                defaults={'all_states': next_all, 'allowed_states': next_states, 'updated_by': request.user},
            )
            if (old_all_states and not next_all) or (set(old_allowed_states) - set(next_states)):
                should_revoke = True

        if should_revoke:
            revoke_all_user_sessions(target_user, actor=request.user, reason='permissions_or_scope_changed')

        audit_action = (
            'role_change'
            if ('roles' in data and 'allowed_states' not in data and 'all_states' not in data and 'is_active' not in data)
            else 'user_access_change'
        )
        record_audit_log(
            action=audit_action,
            actor=request.user,
            reason=reason or 'Updated Studio user access/roles/scope.',
            metadata={
                'target_user_id': target_user.id,
                'target_username': target_user.username,
                'old_roles': old_roles,
                'new_roles': sorted(get_user_cms_roles(target_user)),
                'revoked_sessions': should_revoke,
            },
        )
        notify_other_super_admins(
            acting_user=request.user,
            title=f"Access Changed for @{target_user.username}",
            body=f"{request.user.username} modified roles/scope for @{target_user.username}.",
            link_path='/studio/users',
        )
        return Response({'user': serialize_studio_user(target_user)})


class StudioUserInviteCreateView(Phase1StudioBaseView):
    permission_classes = [IsCMSStaff, CanManageCMSUsers]

    def post(self, request):
        data = request.data or {}
        email = (data.get('email') or '').strip().lower()
        roles = normalize_role_list(data.get('roles') or [])
        all_states = bool(data.get('all_states', False))
        allowed_states = [] if all_states else normalize_state_list(data.get('allowed_states') or [])
        if not email or '@' not in email:
            return Response({'code': 'validation_error', 'message': 'A valid staff email is required.'}, status=400)
        if not roles:
            return Response({'code': 'validation_error', 'message': 'Select at least one CMS role.'}, status=400)
        if not all_states and not allowed_states:
            return Response({'code': 'validation_error', 'message': 'Select All Regions or at least one state scope.'}, status=400)

        raw_token = secrets.token_urlsafe(32)
        inv = UserInvitation.objects.create(
            email=email,
            username_suggestion=(data.get('username_suggestion') or email.split('@')[0])[:150],
            full_name=(data.get('full_name') or '').strip()[:150],
            token_hash=_hash_token(raw_token),
            roles=roles,
            all_states=all_states,
            allowed_states=allowed_states,
            invited_by=request.user,
            expires_at=timezone.now() + timedelta(days=3),
        )
        record_audit_log(
            action='invite_user',
            actor=request.user,
            metadata={'invite_id': inv.id, 'email': email, 'roles': roles, 'all_states': all_states, 'allowed_states': allowed_states},
        )
        return Response({
            'invitation': UserInvitationSerializer(inv).data,
            'invite_token': raw_token,
            'accept_path': f"/studio/invite?token={raw_token}",
        }, status=201)


class StudioUserAdminSecurityActionView(Phase1StudioBaseView):
    permission_classes = [IsCMSStaff, CanManageCMSUsers]

    def post(self, request, user_id, action_kind):
        User = get_user_model()
        target = User.objects.filter(pk=user_id).first()
        if not target:
            return Response({'code': 'not_found', 'message': 'User not found.'}, status=404)

        reason = ((request.data or {}).get('reason') or '').strip()
        if action_kind == 'revoke-sessions':
            count = revoke_all_user_sessions(target, actor=request.user, reason=reason or 'admin_force_logout')
            record_audit_log(
                action='admin_revoke_sessions',
                actor=request.user,
                reason=reason,
                metadata={'target_user_id': target.id, 'target_username': target.username, 'count': count},
            )
            return Response({'revoked_count': count})

        if action_kind == 'reset-mfa':
            profile = ensure_security_profile(target)
            profile.mfa_enabled = False
            profile.totp_secret_encrypted = ''
            profile.pending_totp_secret_encrypted = ''
            profile.backup_codes_hashes = []
            profile.save()
            revoke_all_user_sessions(target, actor=request.user, reason=reason or 'admin_mfa_reset')
            record_audit_log(
                action='admin_reset_mfa',
                actor=request.user,
                reason=reason or 'Reset user MFA.',
                metadata={'target_user_id': target.id, 'target_username': target.username, 'severity': 'CRITICAL'},
            )
            notify_other_super_admins(
                acting_user=request.user,
                title=f"MFA Reset Triggered for @{target.username}",
                body=f"{request.user.username} reset MFA for @{target.username}. Sessions revoked.",
                link_path='/studio/audit-logs',
            )
            return Response({'mfa_reset': True})

        return Response({'code': 'bad_action', 'message': 'Unsupported security action.'}, status=400)


class StudioRoleSettingsView(Phase1StudioBaseView):
    def get_permissions(self):
        if self.request.method == 'PATCH':
            return [IsCMSStaff(), CanManageCMSUsers()]
        return [IsCMSStaff()]

    def get(self, request):
        matrix_rows = {m.role_key: m.permissions for m in RolePermissionMatrix.objects.all()}
        effective_matrix = {r: matrix_rows.get(r, DEFAULT_ROLE_MATRIX[r]) for r in DEFAULT_ROLE_MATRIX}
        settings_map = {s.key: s.value for s in CMSSetting.objects.all()}
        return Response({
            'role_matrix': effective_matrix,
            'role_definitions': ROLE_DEFINITIONS,
            'settings': settings_map,
        })

    @transaction.atomic
    def patch(self, request):
        data = request.data or {}
        changed_sections = []

        if 'role_matrix' in data and isinstance(data['role_matrix'], dict):
            enforced = _enforce_matrix_invariants(data['role_matrix'])
            for role_key, perms in enforced.items():
                RolePermissionMatrix.objects.update_or_create(
                    role_key=role_key,
                    defaults={'permissions': perms, 'updated_by': request.user},
                )
            changed_sections.append('role_matrix')

        if 'settings' in data and isinstance(data['settings'], dict):
            for key in ('notifications', 'workflow', 'site'):
                if key in data['settings'] and isinstance(data['settings'][key], dict):
                    val = dict(data['settings'][key])
                    if key == 'workflow':
                        # Lock non-negotiable governance policies decided for PathUp
                        val['allow_reviewer_publish'] = False
                        val['seo_manager_requires_publisher'] = True
                        val['require_super_admin_override_reason'] = True
                    CMSSetting.objects.update_or_create(
                        key=key,
                        defaults={'value': val, 'updated_by': request.user},
                    )
                    changed_sections.append(key)

        if changed_sections:
            record_audit_log(
                action='update_studio_settings',
                actor=request.user,
                reason=str(data.get('reason') or 'Updated Studio permissions/settings.'),
                metadata={'sections': changed_sections, 'severity': 'CRITICAL'},
            )
            notify_other_super_admins(
                acting_user=request.user,
                title='Studio Governance Settings Updated',
                body=f"{request.user.username} updated: {', '.join(changed_sections)}.",
                link_path='/studio/users',
            )

        return self.get(request)


# ─── Audit Logs & Formula-Safe Streaming CSV Export ──────────────────────────


def _filter_audit_logs(request):
    qs = EditorialAuditLog.objects.select_related('article', 'revision', 'actor').all()
    action_q = (request.query_params.get('action') or '').strip()
    if action_q:
        qs = qs.filter(action=action_q)
    actor_q = (request.query_params.get('actor') or '').strip()
    if actor_q:
        qs = qs.filter(actor_username__icontains=actor_q)
    date_from = parse_date(str(request.query_params.get('date_from') or ''))
    if date_from:
        qs = qs.filter(created_at__date__gte=date_from)
    date_to = parse_date(str(request.query_params.get('date_to') or ''))
    if date_to:
        qs = qs.filter(created_at__date__lte=date_to)
    q = (request.query_params.get('q') or '').strip()
    if q:
        qs = qs.filter(Q(reason__icontains=q) | Q(actor_username__icontains=q) | Q(action__icontains=q) | Q(article__slug__icontains=q))
    return qs


class AuditLogPagination(LimitOffsetPagination):
    default_limit = 40
    max_limit = 100


class StudioAuditLogListView(Phase1StudioBaseView):
    permission_classes = [IsCMSStaff, CanExportAuditLogs]

    def get(self, request):
        qs = _filter_audit_logs(request)
        paginator = AuditLogPagination()
        page = paginator.paginate_queryset(qs, request, view=self)
        actions_list = list(EditorialAuditLog.objects.values_list('action', flat=True).distinct()[:50])
        resp = paginator.get_paginated_response(EditorialAuditLogSerializer(page, many=True).data)
        resp.data['available_actions'] = sorted(actions_list)
        return resp


class _CSVBuffer:
    def write(self, value):
        return value


class StudioAuditLogExportCSVView(Phase1StudioBaseView):
    permission_classes = [IsCMSStaff, CanExportAuditLogs]

    def get(self, request):
        qs = _filter_audit_logs(request)[:5000]
        record_audit_log(
            action='export_audit_logs_csv',
            actor=request.user,
            metadata={'filters': dict(request.query_params)},
        )

        def row_iterator():
            writer = csv.writer(_CSVBuffer())
            yield writer.writerow(['ID', 'Timestamp (UTC)', 'Actor', 'Role', 'Action', 'Article ID', 'Revision ID', 'Reason', 'Severity'])
            for log in qs.iterator(chunk_size=250):
                severity = (log.metadata or {}).get('severity', 'INFO')
                yield writer.writerow([
                    log.id,
                    log.created_at.isoformat(),
                    sanitize_csv_cell(log.actor_username),
                    sanitize_csv_cell(log.actor_role),
                    sanitize_csv_cell(log.action),
                    log.article_id or '',
                    log.revision_id or '',
                    sanitize_csv_cell(log.reason),
                    sanitize_csv_cell(severity),
                ])

        resp = StreamingHttpResponse(row_iterator(), content_type='text/csv; charset=utf-8')
        resp['Content-Disposition'] = 'attachment; filename="pathup-cms-audit-logs.csv"'
        resp['Cache-Control'] = 'private, no-store'
        resp['X-Content-Type-Options'] = 'nosniff'
        return resp
