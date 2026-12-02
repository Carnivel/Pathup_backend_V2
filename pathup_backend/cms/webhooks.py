import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import re
import secrets
import socket
import time
from urllib.parse import urlparse

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone
import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
from urllib3.poolmanager import PoolManager

logger = logging.getLogger(__name__)

_SECRET_REDACT_RE = re.compile(
    r'(?i)(bearer\s+[a-z0-9._\-+/=]+|(?:api[_-]?key|token|secret|password|signature)["\']?\s*[:=]\s*["\']?[a-z0-9._\-+/=]+)'
)


class WebhookSecurityError(ValidationError):
    """Raised when a webhook URL fails scheme, DNS, or IP SSRF validation."""


def get_webhook_fernet() -> MultiFernet:
    """
    Build a MultiFernet instance from settings.CMS_WEBHOOK_ENCRYPTION_KEYS (primary key first).
    Production requires explicit CMS_WEBHOOK_ENCRYPTION_KEYS; DEBUG falls back to SECRET_KEY-derived dev key.
    """
    raw_keys = (getattr(settings, 'CMS_WEBHOOK_ENCRYPTION_KEYS', '') or '').strip()
    if raw_keys:
        keys = [k.strip() for k in raw_keys.split(',') if k.strip()]
        try:
            return MultiFernet([Fernet(k.encode('utf-8')) for k in keys])
        except Exception as exc:
            raise ImproperlyConfigured(f"Invalid CMS_WEBHOOK_ENCRYPTION_KEYS entry: {exc}") from exc

    if not getattr(settings, 'DEBUG', False):
        raise ImproperlyConfigured(
            "CMS_WEBHOOK_ENCRYPTION_KEYS must be configured when DEBUG=False."
        )

    digest = hashlib.sha256(f"pathup-cms-webhook-dev:{settings.SECRET_KEY}".encode('utf-8')).digest()
    return MultiFernet([Fernet(base64.urlsafe_b64encode(digest))])


def generate_webhook_secret() -> str:
    return f"whsec_{secrets.token_hex(24)}"


def encrypt_webhook_secret(plaintext: str) -> str:
    return get_webhook_fernet().encrypt(plaintext.encode('utf-8')).decode('utf-8')


def decrypt_webhook_secret(ciphertext: str) -> str:
    if not ciphertext:
        return ''
    try:
        return get_webhook_fernet().decrypt(ciphertext.encode('utf-8')).decode('utf-8')
    except InvalidToken as exc:
        raise ImproperlyConfigured("Failed to decrypt webhook signing secret with configured keys.") from exc


def rotate_webhook_ciphertext(ciphertext: str) -> str:
    """Re-encrypt stored ciphertext under the current primary Fernet key without changing the plaintext secret."""
    return get_webhook_fernet().rotate(ciphertext.encode('utf-8')).decode('utf-8')


def redact_webhook_text(raw_text: str, max_len: int = 512) -> str:
    cleaned = _SECRET_REDACT_RE.sub('[REDACTED]', raw_text or '')
    return cleaned[:max_len]


def _is_ip_publicly_routable(ip_str: str) -> bool:
    try:
        ip_obj = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    return bool(
        ip_obj.is_global
        and not ip_obj.is_private
        and not ip_obj.is_loopback
        and not ip_obj.is_link_local
        and not ip_obj.is_multicast
        and not ip_obj.is_reserved
        and not ip_obj.is_unspecified
    )


def validate_webhook_destination(url: str) -> tuple[str, str, int, str]:
    """
    Validate webhook URL scheme, reject credentials, resolve DNS, and ensure all returned
    IPs are globally routable public addresses. Returns (validated_ip, hostname, port, scheme).
    """
    parsed = urlparse((url or '').strip())
    scheme = (parsed.scheme or '').lower()
    allowed_schemes = ('https', 'http') if getattr(settings, 'DEBUG', False) else ('https',)
    if scheme not in allowed_schemes:
        raise WebhookSecurityError(f"Webhook URL scheme must be {' or '.join(allowed_schemes)}.")
    if parsed.username or parsed.password:
        raise WebhookSecurityError("Webhook URL must not include embedded credentials.")
    hostname = parsed.hostname
    if not hostname:
        raise WebhookSecurityError("Webhook URL requires a valid hostname.")

    port = parsed.port or (443 if scheme == 'https' else 80)

    # Reject literal non-global IPs immediately
    try:
        ipaddress.ip_address(hostname)
    except ValueError:
        pass
    else:
        if not _is_ip_publicly_routable(hostname):
            raise WebhookSecurityError(f"Webhook target IP '{hostname}' is not publicly routable.")
        return hostname, hostname, port, scheme

    try:
        addr_info = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise WebhookSecurityError(f"Unable to resolve webhook hostname '{hostname}': {exc}") from exc

    resolved_ips = []
    for entry in addr_info:
        sockaddr = entry[4]
        if not sockaddr:
            continue
        ip_str = sockaddr[0].split('%')[0]
        if not _is_ip_publicly_routable(ip_str):
            raise WebhookSecurityError(
                f"Webhook hostname '{hostname}' resolved to blocked non-public IP '{ip_str}'."
            )
        if ip_str not in resolved_ips:
            resolved_ips.append(ip_str)

    if not resolved_ips:
        raise WebhookSecurityError(f"Webhook hostname '{hostname}' returned no usable public IP addresses.")

    return resolved_ips[0], hostname, port, scheme


class PinnedIPHTTPAdapter(HTTPAdapter):
    """
    Requests HTTPAdapter pinning TCP connections to the validated `resolved_ip`
    while keeping `original_host` for TLS SNI, certificate hostname verification, and HTTP Host.
    """

    def __init__(self, *, resolved_ip: str, original_host: str, **kwargs):
        self._resolved_ip = resolved_ip
        self._original_host = original_host
        super().__init__(**kwargs)

    def init_poolmanager(self, connections, maxsize, block=False, **pool_kwargs):
        pinned_ip = self._resolved_ip

        class _PinnedHTTPConnection(HTTPConnection):
            def _new_conn(self):
                self._dns_host = pinned_ip
                return super()._new_conn()

        class _PinnedHTTPSConnection(HTTPSConnection):
            def _new_conn(self):
                self._dns_host = pinned_ip
                return super()._new_conn()

        class _PinnedHTTPPool(HTTPConnectionPool):
            ConnectionCls = _PinnedHTTPConnection

        class _PinnedHTTPSPool(HTTPSConnectionPool):
            ConnectionCls = _PinnedHTTPSConnection

        pm = PoolManager(num_pools=connections, maxsize=maxsize, block=block, **pool_kwargs)
        pm.pool_classes_by_scheme = {
            'http': _PinnedHTTPPool,
            'https': _PinnedHTTPSPool,
        }
        self.poolmanager = pm


def build_webhook_signature(secret: str, timestamp: int, raw_body: str) -> str:
    mac = hmac.new(
        secret.encode('utf-8'),
        f"{timestamp}.{raw_body}".encode('utf-8'),
        hashlib.sha256,
    ).hexdigest()
    return f"t={timestamp},v1={mac}"


def queue_webhooks_for_event(event_name: str, source_event_key: str, payload: dict) -> list[int]:
    """
    Create one WebhookDelivery + one DeliveryOutboxEvent per matching active WebhookEndpoint
    inside the caller's transaction. Idempotent on (endpoint, source_event_key).
    """
    from cms.models import DeliveryOutboxEvent, WebhookDelivery, WebhookEndpoint

    if event_name not in WebhookEndpoint.SUPPORTED_EVENTS:
        return []

    now = timezone.now()
    endpoints = list(WebhookEndpoint.objects.filter(is_active=True).order_by('id'))
    created_outbox_ids: list[int] = []

    for ep in endpoints:
        if event_name not in (ep.events or []):
            continue
        existing = WebhookDelivery.objects.filter(endpoint=ep, source_event_key=source_event_key).first()
        if existing:
            continue

        dedupe_key = f"wh:{ep.id}:{source_event_key}"[:160]
        try:
            with transaction.atomic():
                outbox_ev = DeliveryOutboxEvent.objects.create(
                    event_type=DeliveryOutboxEvent.EVENT_WEBHOOK_DISPATCH,
                    dedupe_key=dedupe_key,
                    payload={'event_name': event_name, 'endpoint_id': ep.id},
                    status=DeliveryOutboxEvent.STATUS_PENDING,
                    next_retry_at=now,
                )
                wd = WebhookDelivery.objects.create(
                    endpoint=ep,
                    source_event_key=source_event_key[:160],
                    outbox_event=outbox_ev,
                    event_name=event_name,
                    payload=payload,
                    status=DeliveryOutboxEvent.STATUS_PENDING,
                )
                outbox_ev.payload = {
                    'webhook_delivery_id': wd.id,
                    'delivery_id': str(wd.delivery_id),
                    'endpoint_id': ep.id,
                    'event_name': event_name,
                }
                outbox_ev.save(update_fields=['payload'])
                created_outbox_ids.append(outbox_ev.id)
        except IntegrityError:
            # Another concurrent commit created this (endpoint, source_event_key) pair
            continue

    return created_outbox_ids


def deliver_webhook_for_outbox(outbox_event, *, deadline: float) -> None:
    """
    Execute a single WebhookDelivery tied to `outbox_event` with delivery-time DNS/IP validation,
    IP-pinned transport, disabled redirects, HMAC signing, and redacted attempt logging.
    """
    from cms.models import DeliveryOutboxEvent, WebhookDelivery, WebhookDeliveryAttempt
    from cms.outbox import _remaining_seconds

    wd = WebhookDelivery.objects.select_related('endpoint').filter(outbox_event=outbox_event).first()
    if not wd:
        raise ValueError(f"No WebhookDelivery found for outbox event #{outbox_event.id}")

    ep = wd.endpoint
    if not ep.is_active and wd.event_name != 'webhook.test':
        raise ValueError(f"Webhook endpoint #{ep.id} is disabled.")

    attempt_num = int(wd.attempts or 0) + 1
    started_mon = time.monotonic()
    resolved_ip = ''
    status_code = None
    snippet = ''
    err_msg = ''

    try:
        _remaining_seconds(deadline, 'webhook_dns_validate')
        resolved_ip, hostname, port, scheme = validate_webhook_destination(ep.url)
        signing_secret = decrypt_webhook_secret(ep.encrypted_secret)
        ts = int(time.time())
        raw_body = json.dumps(
            {
                'delivery_id': str(wd.delivery_id),
                'event': wd.event_name,
                'timestamp': ts,
                'data': wd.payload,
            },
            separators=(',', ':'),
            sort_keys=True,
        )
        sig_header = build_webhook_signature(signing_secret, ts, raw_body)

        headers = {
            'Content-Type': 'application/json',
            'User-Agent': 'PathUp-Webhook/1.0',
            'X-PathUp-Delivery': str(wd.delivery_id),
            'X-PathUp-Event': wd.event_name,
            'X-PathUp-Signature': sig_header,
        }

        rem = _remaining_seconds(deadline, 'webhook_http_post')
        conn_timeout = min(3.0, max(0.5, rem / 2.0))
        read_timeout = min(7.0, max(0.5, rem - 0.5))

        session = requests.Session()
        adapter = PinnedIPHTTPAdapter(resolved_ip=resolved_ip, original_host=hostname)
        session.mount('https://', adapter)
        session.mount('http://', adapter)

        try:
            resp = session.post(
                ep.url,
                data=raw_body,
                headers=headers,
                timeout=(conn_timeout, read_timeout),
                allow_redirects=False,
            )
        finally:
            session.close()

        status_code = resp.status_code
        snippet = redact_webhook_text(resp.text or '', max_len=512)
        if 300 <= status_code < 400:
            raise ValueError(f"Webhook endpoint returned HTTP {status_code} redirect (redirects blocked).")
        if not (200 <= status_code < 300):
            raise ValueError(f"Webhook endpoint returned HTTP {status_code}: {snippet}")

        duration_ms = int((time.monotonic() - started_mon) * 1000)
        WebhookDeliveryAttempt.objects.create(
            delivery=wd,
            attempt_number=attempt_num,
            status_code=status_code,
            success=True,
            resolved_ip=resolved_ip,
            duration_ms=duration_ms,
            response_snippet=snippet,
            error_message='',
        )
        wd.status = DeliveryOutboxEvent.STATUS_SUCCEEDED
        wd.attempts = attempt_num
        wd.last_status_code = status_code
        wd.last_error = ''
        wd.delivered_at = timezone.now()
        wd.save(update_fields=['status', 'attempts', 'last_status_code', 'last_error', 'delivered_at'])

    except Exception as exc:
        duration_ms = int((time.monotonic() - started_mon) * 1000)
        err_msg = redact_webhook_text(str(exc), max_len=1000)
        max_att = max(1, int(outbox_event.max_attempts or 5))
        terminal_dlq = attempt_num >= max_att
        WebhookDeliveryAttempt.objects.create(
            delivery=wd,
            attempt_number=attempt_num,
            status_code=status_code,
            success=False,
            resolved_ip=resolved_ip,
            duration_ms=duration_ms,
            response_snippet=snippet,
            error_message=err_msg,
        )
        wd.status = DeliveryOutboxEvent.STATUS_DEAD_LETTER if terminal_dlq else DeliveryOutboxEvent.STATUS_FAILED
        wd.attempts = attempt_num
        if status_code is not None:
            wd.last_status_code = status_code
        wd.last_error = err_msg
        wd.save(update_fields=['status', 'attempts', 'last_status_code', 'last_error'])
        raise
