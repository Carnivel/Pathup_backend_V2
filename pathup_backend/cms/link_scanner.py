import http.client
import ipaddress
import socket
import ssl
from urllib.parse import urljoin, urlparse

CGNAT_NET = ipaddress.ip_network('100.64.0.0/10')
METADATA_V4 = ipaddress.ip_network('169.254.169.254/32')
METADATA_V6 = ipaddress.ip_network('fd00:ec2::254/128')


class SSRFBlockedError(ValueError):
    """Raised whenever a target URL or resolved IP/redirect violates SSRF safeguards."""


def is_ip_blocked(ip_str: str) -> bool:
    """Return True if an IPv4/IPv6 address is private, loopback, link-local, CGNAT, or cloud metadata."""
    try:
        ip_obj = ipaddress.ip_address(ip_str)
    except ValueError:
        return True

    if (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    ):
        return True

    if ip_obj.version == 4 and (ip_obj in CGNAT_NET or ip_obj in METADATA_V4):
        return True
    if ip_obj.version == 6 and ip_obj in METADATA_V6:
        return True

    # Also check IPv4-mapped IPv6 addresses (e.g., ::ffff:127.0.0.1)
    if ip_obj.version == 6 and ip_obj.ipv4_mapped:
        return is_ip_blocked(str(ip_obj.ipv4_mapped))

    return False


def validate_and_resolve_ssrf_safe_url(raw_url: str) -> tuple[object, str, int]:
    """
    Validate URL scheme, credentials, port, and every DNS-resolved IP before opening a socket.
    Returns (parsed_url, validated_ip, port).
    """
    cleaned = (raw_url or '').strip()
    if not cleaned:
        raise SSRFBlockedError("Empty URL.")
    parsed = urlparse(cleaned)

    if parsed.scheme not in ('http', 'https') or not parsed.hostname:
        raise SSRFBlockedError("Only http:// and https:// URLs with valid hostnames are allowed.")

    if parsed.username or parsed.password:
        raise SSRFBlockedError("Embedded URL credentials are prohibited.")

    port = parsed.port or (443 if parsed.scheme == 'https' else 80)
    if port not in (80, 443):
        raise SSRFBlockedError(f"Non-standard port {port} blocked by SSRF policy (only 80/443 permitted).")

    host = parsed.hostname
    # Direct IP literal check first
    try:
        ipaddress.ip_address(host)
        resolved_ips = [host]
    except ValueError:
        try:
            addr_info = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            raise SSRFBlockedError(f"DNS resolution failed for '{host}'.") from exc
        resolved_ips = [info[4][0] for info in addr_info if info and len(info) >= 5 and info[4]]

    if not resolved_ips:
        raise SSRFBlockedError(f"No DNS records found for '{host}'.")

    for ip_candidate in resolved_ips:
        if is_ip_blocked(ip_candidate):
            raise SSRFBlockedError(f"Target host '{host}' resolved to blocked internal/private IP {ip_candidate}.")

    return parsed, resolved_ips[0], port


def _request_pinned_ip(
    parsed,
    target_ip: str,
    port: int,
    *,
    method: str = 'HEAD',
    connect_timeout: float = 3.0,
    read_timeout: float = 5.0,
    max_bytes: int = 512 * 1024,
) -> tuple[int, str | None]:
    """
    Connect directly to `target_ip` while sending SNI and Host for `parsed.hostname`
    to eliminate DNS rebinding TOCTOU races.
    """
    path = parsed.path or '/'
    if parsed.query:
        path = f"{path}?{parsed.query}"

    headers = {
        'Host': parsed.netloc,
        'User-Agent': 'PathUpCMSLinkScanner/1.0 (+https://pathup.in)',
        'Accept': '*/*',
        'Connection': 'close',
    }

    if parsed.scheme == 'https':
        ctx = ssl.create_default_context()
        raw_sock = socket.create_connection((target_ip, port), timeout=connect_timeout)
        raw_sock.settimeout(read_timeout)
        conn = http.client.HTTPSConnection(parsed.hostname, port=port, timeout=read_timeout, context=ctx)
        conn.sock = ctx.wrap_socket(raw_sock, server_hostname=parsed.hostname)
    else:
        conn = http.client.HTTPConnection(target_ip, port=port, timeout=connect_timeout)

    try:
        conn.request(method, path, headers=headers)
        resp = conn.getresponse()
        resp.read(max_bytes if method == 'GET' else 1024)
        loc = resp.getheader('Location')
        return resp.status, loc
    finally:
        conn.close()


def ssrf_safe_check_url(
    raw_url: str,
    *,
    max_redirects: int = 3,
    connect_timeout: float = 3.0,
    read_timeout: float = 5.0,
    max_bytes: int = 512 * 1024,
) -> dict:
    """
    Safely verify an external URL (max 3 manual redirects, re-checking DNS/IP at each hop).
    """
    current_url = raw_url
    hops = []

    try:
        for hop in range(max_redirects + 1):
            parsed, ip_addr, port = validate_and_resolve_ssrf_safe_url(current_url)
            status_code, location = _request_pinned_ip(
                parsed,
                ip_addr,
                port,
                method='HEAD',
                connect_timeout=connect_timeout,
                read_timeout=read_timeout,
                max_bytes=max_bytes,
            )
            if status_code in (405, 501):
                status_code, location = _request_pinned_ip(
                    parsed,
                    ip_addr,
                    port,
                    method='GET',
                    connect_timeout=connect_timeout,
                    read_timeout=read_timeout,
                    max_bytes=max_bytes,
                )

            hops.append({'url': current_url, 'status': status_code, 'resolved_ip': ip_addr})
            if status_code in (301, 302, 303, 307, 308) and location:
                if hop >= max_redirects:
                    return {
                        'url': raw_url,
                        'ok': False,
                        'status_code': status_code,
                        'error': f'Exceeded max {max_redirects} redirects.',
                        'hops': hops,
                    }
                current_url = urljoin(current_url, location)
                continue

            return {
                'url': raw_url,
                'final_url': current_url,
                'ok': 200 <= status_code < 400,
                'status_code': status_code,
                'error': '' if 200 <= status_code < 400 else f'HTTP {status_code}',
                'hops': hops,
            }
    except SSRFBlockedError as exc:
        return {'url': raw_url, 'ok': False, 'status_code': None, 'blocked': True, 'error': str(exc), 'hops': hops}
    except Exception as exc:
        return {'url': raw_url, 'ok': False, 'status_code': None, 'blocked': False, 'error': str(exc), 'hops': hops}

    return {'url': raw_url, 'ok': False, 'status_code': None, 'error': 'Redirect loop', 'hops': hops}
