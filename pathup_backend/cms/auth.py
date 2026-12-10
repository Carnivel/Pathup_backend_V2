import hashlib
import uuid
from datetime import timedelta

import jwt
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import transaction
from django.db.models import F
from django.utils import timezone
from django_redis import get_redis_connection
from rest_framework.authentication import BaseAuthentication
from rest_framework.exceptions import AuthenticationFailed

from .models import LoginAuditEvent, UserSecurityProfile, UserSessionRecord
from .permissions import get_user_cms_roles, user_requires_mfa

CMS_JWT_ISSUER = 'pathup-cms'
CMS_JWT_AUDIENCE = 'pathup-cms-studio'
ACCESS_TOKEN_LIFETIME = timedelta(minutes=30)
REFRESH_TOKEN_LIFETIME = timedelta(days=7)
PREAUTH_TOKEN_LIFETIME = timedelta(minutes=15)


def _signing_key() -> bytes:
    """Derive a domain-separated HMAC signing key from Django SECRET_KEY."""
    return hashlib.sha256(f"pathup-cms-jwt:{settings.SECRET_KEY}".encode('utf-8')).digest()


def _password_sig(user) -> str:
    return hashlib.sha256((user.password or '').encode('utf-8')).hexdigest()[:16]


def _revoked_cache_key(jti: str) -> str:
    return f"cms:jwt:revoked:{jti}"


def _revoked_session_key(session_id: str) -> str:
    return f"cms:session:revoked:{session_id}"


def get_client_meta(request) -> tuple[str | None, str]:
    if not request:
        return None, ''
    xff = (request.META.get('HTTP_X_FORWARDED_FOR') or '').strip()
    ip = xff.split(',')[0].strip() if xff else (request.META.get('REMOTE_ADDR') or None)
    ua = (request.META.get('HTTP_USER_AGENT') or '')[:300]
    return ip or None, ua


def record_login_event(request, *, user=None, username_attempted: str = '', event_type: str, details: dict | None = None):
    ip, ua = get_client_meta(request)
    LoginAuditEvent.objects.create(
        user=user if (user and getattr(user, 'pk', None)) else None,
        username_attempted=(username_attempted or getattr(user, 'username', '') or '')[:150],
        event_type=event_type[:48],
        ip_address=ip,
        user_agent=ua,
        details=details or {},
    )


def ensure_security_profile(user) -> UserSecurityProfile:
    profile, _ = UserSecurityProfile.objects.get_or_create(user=user)
    return profile


def _redis_probe_get(raw_key: str) -> tuple[bool, object]:
    """
    Query Redis explicitly without django-redis IGNORE_EXCEPTIONS masking connection failures.
    Returns (redis_reachable, value_or_none).
    """
    try:
        conn = get_redis_connection('default')
        if hasattr(conn, 'get'):
            val = cache.get(raw_key)
            return True, val
    except Exception:
        return False, None
    return False, None


def _build_token(
    user,
    *,
    token_type: str,
    lifetime: timedelta,
    session_id: str,
    token_epoch: int,
    mfa_ok: bool,
    jti: str | None = None,
) -> tuple[str, str, timezone.datetime]:
    now = timezone.now()
    exp = now + lifetime
    resolved_jti = jti or uuid.uuid4().hex
    payload = {
        'sub': str(user.id),
        'username': user.username,
        'typ': token_type,
        'sid': str(session_id),
        'jti': resolved_jti,
        'epoch': int(token_epoch),
        'mfa_ok': bool(mfa_ok),
        'iss': CMS_JWT_ISSUER,
        'aud': CMS_JWT_AUDIENCE,
        'iat': int(now.timestamp()),
        'exp': int(exp.timestamp()),
    }
    encoded = jwt.encode(payload, _signing_key(), algorithm='HS256')
    return encoded, resolved_jti, exp


@transaction.atomic
def issue_cms_tokens(user, *, request=None, mfa_verified: bool | None = None) -> dict:
    """
    Issue either full Studio session tokens (`access` + `refresh`) or, when a privileged
    role has MFA enabled/required and not yet verified for this session, a restricted
    pre-auth token (`mfa_challenge` or `mfa_setup`) good only for MFA endpoints.
    """
    profile = UserSecurityProfile.objects.select_for_update().filter(user=user).first()
    if profile is None:
        profile = UserSecurityProfile.objects.create(user=user)

    ip, ua = get_client_meta(request)
    now = timezone.now()
    profile.last_active_at = now
    if mfa_verified:
        profile.last_mfa_verified_at = now
    profile.save(update_fields=['last_active_at', 'last_mfa_verified_at', 'updated_at'])

    requires_mfa = user_requires_mfa(user)
    if mfa_verified is None:
        # Non-privileged account with optional MFA disabled needs no MFA step
        effective_mfa = not (requires_mfa or profile.mfa_enabled)
    else:
        effective_mfa = bool(mfa_verified)

    session_uuid = uuid.uuid4()

    # Check if MFA enrollment or challenge step is required before issuing operational tokens
    if (requires_mfa or profile.mfa_enabled) and not effective_mfa:
        token_type = 'mfa_challenge' if profile.mfa_enabled else 'mfa_setup'
        pre_token, pre_jti, pre_exp = _build_token(
            user,
            token_type=token_type,
            lifetime=PREAUTH_TOKEN_LIFETIME,
            session_id=str(session_uuid),
            token_epoch=profile.token_epoch,
            mfa_ok=False,
        )
        UserSessionRecord.objects.create(
            session_id=session_uuid,
            user=user,
            access_jti=pre_jti,
            refresh_jti='',
            token_epoch=profile.token_epoch,
            ip_address=ip,
            user_agent=ua,
            is_mfa_verified=False,
            expires_at=pre_exp,
        )
        return {
            'access': pre_token,
            'refresh': '',
            'expires_in': int(PREAUTH_TOKEN_LIFETIME.total_seconds()),
            'token_type': token_type,
            'session_id': str(session_uuid),
            'mfa_required': True,
            'mfa_setup_required': not profile.mfa_enabled,
            'mfa_challenge_required': profile.mfa_enabled,
        }

    access_token, access_jti, _ = _build_token(
        user,
        token_type='access',
        lifetime=ACCESS_TOKEN_LIFETIME,
        session_id=str(session_uuid),
        token_epoch=profile.token_epoch,
        mfa_ok=effective_mfa,
    )
    refresh_token, refresh_jti, refresh_exp = _build_token(
        user,
        token_type='refresh',
        lifetime=REFRESH_TOKEN_LIFETIME,
        session_id=str(session_uuid),
        token_epoch=profile.token_epoch,
        mfa_ok=effective_mfa,
    )
    UserSessionRecord.objects.create(
        session_id=session_uuid,
        user=user,
        access_jti=access_jti,
        refresh_jti=refresh_jti,
        token_epoch=profile.token_epoch,
        ip_address=ip,
        user_agent=ua,
        is_mfa_verified=effective_mfa,
        expires_at=refresh_exp,
    )
    return {
        'access': access_token,
        'refresh': refresh_token,
        'expires_in': int(ACCESS_TOKEN_LIFETIME.total_seconds()),
        'token_type': 'access',
        'session_id': str(session_uuid),
        'mfa_required': False,
        'mfa_setup_required': False,
        'mfa_challenge_required': False,
    }


@transaction.atomic
def rotate_cms_session_tokens(user, *, old_refresh_payload: dict, request=None) -> dict:
    sid = old_refresh_payload.get('sid')
    profile = UserSecurityProfile.objects.select_for_update().filter(user=user).first()
    if profile is None:
        profile = UserSecurityProfile.objects.create(user=user)

    session = UserSessionRecord.objects.select_for_update().filter(session_id=sid, user=user).first()
    if not session or not session.is_active():
        raise AuthenticationFailed('Session has been revoked or expired.')
    if session.token_epoch != profile.token_epoch:
        raise AuthenticationFailed('Session invalidated due to security state change.')

    mfa_ok = bool(old_refresh_payload.get('mfa_ok') and session.is_mfa_verified)
    if user_requires_mfa(user) and not mfa_ok:
        raise AuthenticationFailed('MFA verification required for this session.')

    access_token, access_jti, _ = _build_token(
        user,
        token_type='access',
        lifetime=ACCESS_TOKEN_LIFETIME,
        session_id=str(session.session_id),
        token_epoch=profile.token_epoch,
        mfa_ok=mfa_ok,
    )
    refresh_token, refresh_jti, refresh_exp = _build_token(
        user,
        token_type='refresh',
        lifetime=REFRESH_TOKEN_LIFETIME,
        session_id=str(session.session_id),
        token_epoch=profile.token_epoch,
        mfa_ok=mfa_ok,
    )
    ip, ua = get_client_meta(request)
    session.access_jti = access_jti
    session.refresh_jti = refresh_jti
    session.expires_at = refresh_exp
    session.last_seen_at = timezone.now()
    if ip:
        session.ip_address = ip
    if ua:
        session.user_agent = ua
    session.save(update_fields=['access_jti', 'refresh_jti', 'expires_at', 'last_seen_at', 'ip_address', 'user_agent'])

    return {
        'access': access_token,
        'refresh': refresh_token,
        'expires_in': int(ACCESS_TOKEN_LIFETIME.total_seconds()),
        'token_type': 'access',
        'session_id': str(session.session_id),
        'mfa_required': False,
        'mfa_setup_required': False,
        'mfa_challenge_required': False,
    }


def decode_cms_token(raw_token: str, *, expected_types: tuple[str, ...] = ('access',), record_activity=True) -> dict:
    try:
        payload = jwt.decode(
            raw_token,
            _signing_key(),
            algorithms=['HS256'],
            issuer=CMS_JWT_ISSUER,
            audience=CMS_JWT_AUDIENCE,
        )
    except jwt.ExpiredSignatureError as exc:
        raise AuthenticationFailed('CMS token has expired.') from exc
    except jwt.InvalidTokenError as exc:
        raise AuthenticationFailed('Invalid CMS token.') from exc

    if payload.get('typ') not in expected_types:
        if payload.get('typ') in ('mfa_setup', 'mfa_challenge') and 'access' in expected_types:
            raise AuthenticationFailed('Multi-factor authentication verification is required.')
        raise AuthenticationFailed('Unexpected token type.')

    jti = payload.get('jti')
    sid = payload.get('sid')
    if not jti or not sid:
        raise AuthenticationFailed('Malformed CMS token.')

    # 1. Fast Redis blacklist check (best-effort when Redis reachable)
    redis_ok, revoked_jti = _redis_probe_get(_revoked_cache_key(jti))
    if redis_ok and revoked_jti:
        raise AuthenticationFailed('CMS token has been revoked.')
    if redis_ok:
        _, revoked_sid = _redis_probe_get(_revoked_session_key(sid))
        if revoked_sid:
            raise AuthenticationFailed('CMS session has been revoked.')

    # 2. Durable DB session & epoch check (always enforced, guaranteeing fail-closed during Redis outage)
    session = (
        UserSessionRecord.objects.select_related('user__cms_security')
        .filter(session_id=sid)
        .first()
    )
    if not session or not session.is_active():
        raise AuthenticationFailed('CMS session has been revoked or expired.')

    sec = getattr(session.user, 'cms_security', None)
    if sec and int(payload.get('epoch', 0)) != sec.token_epoch:
        raise AuthenticationFailed('CMS session invalidated; please sign in again.')

    if payload.get('typ') == 'refresh' and session.refresh_jti and session.refresh_jti != jti:
        raise AuthenticationFailed('Refresh token already rotated or revoked.')

    # Update activity timestamps conservatively (max once every 60s)
    now = timezone.now()
    if record_activity and (now - session.last_seen_at).total_seconds() >= 60:
        UserSessionRecord.objects.filter(pk=session.pk).update(last_seen_at=now)
        if sec:
            UserSecurityProfile.objects.filter(pk=sec.pk).update(last_active_at=now)

    return payload


def resolve_cms_user_from_payload(payload: dict, *, allow_preauth: bool = False):
    User = get_user_model()
    try:
        user_id = int(payload.get('sub', 0))
    except (TypeError, ValueError) as exc:
        raise AuthenticationFailed('Invalid subject in CMS token.') from exc

    user = User.objects.select_related('cms_security', 'cms_scope').filter(pk=user_id, is_active=True).first()
    if not user:
        raise AuthenticationFailed('User account is inactive or missing.')

    roles = get_user_cms_roles(user)
    if not (user.is_superuser or roles):
        raise AuthenticationFailed('User lacks CMS editorial permissions.')

    if not allow_preauth and user_requires_mfa(user):
        sec = ensure_security_profile(user)
        if not sec.mfa_enabled or not payload.get('mfa_ok'):
            raise AuthenticationFailed('MFA setup and verification required for this role.')

    return user


def revoke_cms_token(raw_token: str, *, actor=None, reason: str = 'logout') -> None:
    if not raw_token:
        return
    try:
        payload = jwt.decode(
            raw_token,
            _signing_key(),
            algorithms=['HS256'],
            issuer=CMS_JWT_ISSUER,
            audience=CMS_JWT_AUDIENCE,
            options={'verify_exp': False},
        )
    except jwt.InvalidTokenError:
        return

    jti = payload.get('jti')
    sid = payload.get('sid')
    exp = payload.get('exp')
    ttl = max(60, int(exp - timezone.now().timestamp())) if exp else 86400 * 7
    if jti:
        try:
            cache.set(_revoked_cache_key(jti), '1', timeout=ttl)
        except Exception:
            pass
    if sid:
        revoke_session_by_id(sid, actor=actor, reason=reason, ttl=ttl)


def revoke_session_by_id(session_id: str, *, actor=None, reason: str = 'revoked', ttl: int = 86400 * 7) -> bool:
    session = UserSessionRecord.objects.filter(session_id=session_id, revoked_at__isnull=True).first()
    if not session:
        return False
    now = timezone.now()
    session.revoked_at = now
    session.revoked_by = actor if (actor and getattr(actor, 'pk', None)) else None
    session.revoked_reason = (reason or 'revoked')[:255]
    session.save(update_fields=['revoked_at', 'revoked_by', 'revoked_reason'])
    try:
        cache.set(_revoked_session_key(str(session.session_id)), '1', timeout=ttl)
        if session.access_jti:
            cache.set(_revoked_cache_key(session.access_jti), '1', timeout=ttl)
        if session.refresh_jti:
            cache.set(_revoked_cache_key(session.refresh_jti), '1', timeout=ttl)
    except Exception:
        pass
    return True


@transaction.atomic
def revoke_all_user_sessions(user, *, actor=None, reason: str = 'security_epoch_bump', except_session_id: str | None = None) -> int:
    profile = ensure_security_profile(user)
    if not except_session_id:
        UserSecurityProfile.objects.filter(pk=profile.pk).update(token_epoch=F('token_epoch') + 1)

    qs = UserSessionRecord.objects.filter(user=user, revoked_at__isnull=True)
    if except_session_id:
        qs = qs.exclude(session_id=except_session_id)

    now = timezone.now()
    sessions = list(qs)
    for s in sessions:
        s.revoked_at = now
        s.revoked_by = actor if (actor and getattr(actor, 'pk', None)) else None
        s.revoked_reason = (reason or 'revoked')[:255]
        s.save(update_fields=['revoked_at', 'revoked_by', 'revoked_reason'])
        try:
            cache.set(_revoked_session_key(str(s.session_id)), '1', timeout=86400 * 7)
            if s.access_jti:
                cache.set(_revoked_cache_key(s.access_jti), '1', timeout=3600)
            if s.refresh_jti:
                cache.set(_revoked_cache_key(s.refresh_jti), '1', timeout=86400 * 7)
        except Exception:
            pass
    return len(sessions)


class CMSJWTAuthentication(BaseAuthentication):
    """Bearer JWT authentication dedicated to PathUp CMS Studio operational endpoints."""

    keyword = 'Bearer'
    allow_preauth = False
    expected_types = ('access',)
    record_activity = True

    def authenticate(self, request):
        auth_header = request.META.get('HTTP_AUTHORIZATION', '')
        if not auth_header:
            return None
        parts = auth_header.split(' ', 1)
        if len(parts) != 2 or parts[0] != self.keyword:
            return None
        token = parts[1].strip()
        if not token:
            raise AuthenticationFailed('Empty Bearer token.')

        payload = decode_cms_token(token, expected_types=self.expected_types, record_activity=self.record_activity)
        user = resolve_cms_user_from_payload(payload, allow_preauth=self.allow_preauth)
        return (user, payload)

    def authenticate_header(self, request):
        return f'{self.keyword} realm="pathup-cms"'


class CMSPreAuthJWTAuthentication(CMSJWTAuthentication):
    """Permits access, mfa_setup, and mfa_challenge tokens strictly on MFA/me/logout endpoints."""

    allow_preauth = True
    expected_types = ('access', 'mfa_setup', 'mfa_challenge')
