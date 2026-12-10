"""Interactive isolated rehearsal launcher for PathUp CMS + Next.js at localhost:3200.

Runs exclusively against disposable database ``test_pathup_db_v2_phase3b0`` using the
restricted rehearsal database roles (``pathup_pilot_test_runtime`` / ``pathup_pilot_test_public``)
and isolated ports (Django ``18200``, Next dev ``3201``, gateway ``3200``, Redis ``16380``).
Never touches serving ports (``3100``, ``18100-18106``, ``16379``, ``17700``), serving DB
``pathup_db_v2``, or legacy DB ``pathup_db`` (port ``3306``).
"""

import argparse
import base64
import hashlib
import hmac
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

BACKEND_DIR = Path(__file__).resolve().parent
REPO_ROOT = BACKEND_DIR.parent.parent
FRONTEND_DIR = REPO_ROOT / "next_frontend"

sys.path.insert(0, str(BACKEND_DIR))
import v2_pilot  # noqa: E402
from v2_local import PRIVATE, launch_meili, launch_redis, load_vault, start_instance  # noqa: E402

REHEARSAL_DB = v2_pilot.REHEARSAL_SCHEMA
DJANGO_PORT = 18200
ROLE_PORTS = {
    role: DJANGO_PORT + port - v2_pilot.PROCESS_PORTS["runtime"]
    for role, port in v2_pilot.PROCESS_PORTS.items()
}
GATEWAY_PORT = 3200
NEXT_PORT = 3201
REDIS_PORT = 16380
MEILI_PORT = 17701

ACCOUNTS_VAULT = PRIVATE / "cms-rehearsal-accounts.dpapi"
RUNTIME_STATE_FILE = PRIVATE / "cms-rehearsal-runtime.json"
LOG_DIR = PRIVATE / "cms-rehearsal-logs"

ROLE_SPECS = [
    ("rehearsal_writer", ["CMS_ContentWriter"], False),
    ("rehearsal_editor", ["CMS_DataEditor"], False),
    ("rehearsal_reviewer", ["CMS_ContentManager", "CMS_DataReviewer"], False),
    ("rehearsal_publisher", ["CMS_Publisher"], False),
    (
        "rehearsal_admin",
        [
            "CMS_Analyst",
            "CMS_ContentManager",
            "CMS_ContentWriter",
            "CMS_DataEditor",
            "CMS_DataReviewer",
            "CMS_Publisher",
            "CMS_SEOManager",
            "CMS_SuperAdmin",
        ],
        False,
    ),
]


def _totp_now(secret_b32: str, now_seconds: int | None = None) -> str:
    clean = "".join(ch for ch in secret_b32.upper() if ch in "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567")
    key = base64.b32decode(clean, casefold=True)
    counter = int((now_seconds or time.time()) // 30)
    digest = hmac.new(key, counter.to_bytes(8, "big"), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code = (int.from_bytes(digest[offset : offset + 4], "big") & 0x7FFFFFFF) % 1_000_000
    return f"{code:06d}"


def _rehearsal_django_env(redis_password: str, role: str = "runtime") -> tuple[dict, str, str]:
    principals = v2_pilot.read_vault(PRIVATE / "phase-3b0-rehearsal-principals.dpapi")
    svc = v2_pilot.rehearsal_secrets()
    svc = dict(svc, redis=redis_password)
    env = v2_pilot.rehearsal_env(role, principals, svc)
    for idx, name in enumerate(("CACHE", "BROKER", "RESULTS"), start=11):
        env[f"PATHUP_V2_REDIS_{name}_URL"] = f"redis://:{redis_password}@127.0.0.1:{REDIS_PORT}/{idx}"
    env["NEXT_PUBLIC_SITE_URL"] = f"http://localhost:{GATEWAY_PORT}"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PATHUP_V2_OWNER_DIRECT_PUBLISH_ENABLED"] = "True"
    env["PATHUP_V2_OWNER_DIRECT_PUBLISH_ACCOUNT"] = "rehearsal_admin"
    return env, svc["bridge"], svc["revalidate"]


def _rehearsal_next_env(revalidate_secret: str, bridge_secret: str) -> dict:
    env = dict(
        os.environ,
        PATHUP_V2_PRIVATE_PILOT="rehearsal",
        CMS_REVALIDATE_SECRET=revalidate_secret,
        INTERNAL_API_URL=f"http://127.0.0.1:{DJANGO_PORT}/api",
        NEXT_PUBLIC_API_URL=f"http://localhost:{GATEWAY_PORT}/pilot-backend/api",
        NEXT_PUBLIC_SITE_URL=f"http://localhost:{GATEWAY_PORT}",
        NEXT_PUBLIC_PATHUP_CORE_V2="1",
        PATHUP_V2_GOVERNANCE_SPLIT="1",
        PATHUP_V2_CAMPUS_API_URL=f"http://127.0.0.1:{ROLE_PORTS['campus']}/api",
        PATHUP_V2_PILOT_BRIDGE_SECRET=bridge_secret,
        NEXT_TELEMETRY_DISABLED="1",
        HOSTNAME="127.0.0.1",
        PORT=str(NEXT_PORT),
    )
    return env


def _new_account_entry(username: str, roles: list[str], mfa_enabled: bool) -> dict:
    return {
        "username": username,
        "roles": roles,
        "mfa_enabled": mfa_enabled,
        "password": secrets.token_urlsafe(18),
        "totp_secret": base64.b32encode(secrets.token_bytes(20)).decode("ascii") if mfa_enabled else "",
    }


def provision_accounts(*, rotate: bool = False) -> dict:
    """Create/sync dedicated DPAPI-encrypted rehearsal CMS accounts in test_pathup_db_v2_phase3b0."""
    if ACCOUNTS_VAULT.exists() and not rotate:
        accounts = v2_pilot.read_vault(ACCOUNTS_VAULT)
        changed = False
        for username, roles, mfa_enabled in ROLE_SPECS:
            entry = accounts.get(username)
            if not entry:
                accounts[username] = _new_account_entry(username, roles, mfa_enabled)
                changed = True
            elif entry.get("roles") != roles or bool(entry.get("mfa_enabled")) != mfa_enabled:
                entry["roles"] = roles
                entry["mfa_enabled"] = mfa_enabled
                if not mfa_enabled:
                    entry["totp_secret"] = ""
                elif not entry.get("totp_secret"):
                    entry["totp_secret"] = base64.b32encode(secrets.token_bytes(20)).decode("ascii")
                changed = True
        if changed:
            ACCOUNTS_VAULT.write_bytes(v2_pilot.windows_protect(v2_pilot.json_bytes(accounts)))
    else:
        accounts = {u: _new_account_entry(u, roles, mfa) for u, roles, mfa in ROLE_SPECS}
        ACCOUNTS_VAULT.write_bytes(v2_pilot.windows_protect(v2_pilot.json_bytes(accounts)))

    # Apply to disposable rehearsal DB using runtime identity
    redis_pw = secrets.token_urlsafe(32)
    env, _, _ = _rehearsal_django_env(redis_pw)
    env["CMS_REHEARSAL_ACCOUNTS_JSON"] = json.dumps(accounts)
    seed_code = """
import json, os
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db import connection, transaction
from django.utils import timezone
from cms.mfa import encrypt_totp_secret
from cms.models import ContentCategory, UserEditorialScope, UserSecurityProfile

assert connection.settings_dict["NAME"] == "test_pathup_db_v2_phase3b0", connection.settings_dict["NAME"]
accounts = json.loads(os.environ["CMS_REHEARSAL_ACCOUNTS_JSON"])
User = get_user_model()
with transaction.atomic():
    for username, spec in accounts.items():
        user, _ = User.objects.get_or_create(
            username=username,
            defaults={"email": f"{username}@example.invalid", "is_staff": True, "is_active": True},
        )
        user.is_staff = True
        user.is_active = True
        user.set_password(spec["password"])
        user.save(update_fields=["password", "is_staff", "is_active"])
        user.groups.set([Group.objects.get(name=r) for r in spec["roles"]])
        UserEditorialScope.objects.update_or_create(
            user=user, defaults={"all_states": True, "allowed_states": []}
        )
        mfa = bool(spec.get("mfa_enabled"))
        UserSecurityProfile.objects.update_or_create(
            user=user,
            defaults={
                "mfa_enabled": mfa,
                "mfa_enrolled_at": timezone.now() if mfa else None,
                "totp_secret_encrypted": encrypt_totp_secret(spec["totp_secret"]) if mfa else "",
            },
        )
    ContentCategory.objects.get_or_create(name="Engineering Admissions")
print("REHEARSAL_ACCOUNTS_SYNCED")
"""
    subprocess.run(
        [sys.executable, "-B", "manage.py", "shell", "-c", seed_code],
        cwd=BACKEND_DIR,
        env=env,
        check=True,
    )
    return accounts


def _check_ports_free() -> None:
    for port in (*ROLE_PORTS.values(), GATEWAY_PORT, NEXT_PORT, REDIS_PORT, MEILI_PORT):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            try:
                sock.bind(("127.0.0.1", port))
            except OSError as exc:
                raise RuntimeError(f"Rehearsal port 127.0.0.1:{port} is already in use: {exc}") from exc


def _kill_pid_tree(pid: int | None) -> None:
    if not pid:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    else:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass


def _wait_ready(url: str, *, headers: dict | None = None, proc: subprocess.Popen | None = None, label: str) -> None:
    opener = build_opener(ProxyHandler({}))
    for _ in range(90):
        if proc is not None and proc.poll() is not None:
            raise RuntimeError(f"{label} exited prematurely (code {proc.returncode}); check {LOG_DIR}.")
        try:
            with opener.open(Request(url, headers=headers or {}, method="GET"), timeout=3) as resp:
                if resp.status == 200:
                    return
        except (HTTPError, URLError, OSError):
            pass
        time.sleep(1)
    raise RuntimeError(f"Timed out waiting for {label} at {url}")


class _DualStackThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True


def _make_gateway_handler(bridge_secret: str):
    class GatewayHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format, *args):
            pass

        def _proxy(self):
            raw_path = self.path
            target_port = NEXT_PORT
            inject_bridge = False

            if raw_path == "/pilot-backend" or raw_path.startswith("/pilot-backend/"):
                target_port = DJANGO_PORT
                inject_bridge = True
                raw_path = raw_path[len("/pilot-backend") :] or "/"
                path = raw_path.partition("?")[0]
                if path.startswith(("/api/cms/studio/", "/api/cms/auth/", "/api/campus/")):
                    self.send_error(404)
                    return
            elif raw_path.startswith("/v2-media/"):
                target_port = DJANGO_PORT
                inject_bridge = True

            length = int(self.headers.get("Content-Length") or "0")
            body = self.rfile.read(length) if length > 0 else None

            headers = {}
            for k, v in self.headers.items():
                lk = k.lower()
                if lk in ("connection", "keep-alive", "transfer-encoding", "upgrade", "accept-encoding",
                          "x-pathup-pilot-bridge", "x-forwarded-host", "x-forwarded-proto"):
                    continue
                headers[k] = v
            if "Host" not in headers and "host" not in headers:
                headers["Host"] = f"localhost:{GATEWAY_PORT}"
            if inject_bridge:
                headers["X-PathUp-Pilot-Bridge"] = bridge_secret

            conn = http.client.HTTPConnection("127.0.0.1", target_port, timeout=60)
            try:
                conn.request(self.command, raw_path, body=body, headers=headers)
                resp = conn.getresponse()
                resp_body = resp.read()
                self.send_response(resp.status, resp.reason)
                for k, v in resp.getheaders():
                    lk = k.lower()
                    if lk in ("transfer-encoding", "connection", "keep-alive", "content-length"):
                        continue
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(resp_body)))
                self.send_header("Connection", "close")
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(resp_body)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass
            except Exception as exc:
                msg = json.dumps({"gateway_error": str(exc)}).encode("utf8")
                try:
                    self.send_response(502)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(msg)))
                    self.end_headers()
                    self.wfile.write(msg)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass
            finally:
                conn.close()

        def do_GET(self): self._proxy()
        def do_HEAD(self): self._proxy()
        def do_POST(self): self._proxy()
        def do_PUT(self): self._proxy()
        def do_PATCH(self): self._proxy()
        def do_DELETE(self): self._proxy()
        def do_OPTIONS(self): self._proxy()

    return GatewayHandler


def cmd_start(*, rotate_accounts: bool = False, skip_seed: bool = False) -> int:
    start_instance(load_vault()["admin"])
    _check_ports_free()
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    if not skip_seed or not ACCOUNTS_VAULT.exists():
        provision_accounts(rotate=rotate_accounts)

    svc = v2_pilot.rehearsal_secrets()
    redis_password = svc["redis"]
    meili_key = svc["search"]
    _, bridge_secret, revalidate_secret = _rehearsal_django_env(redis_password)
    next_env = _rehearsal_next_env(revalidate_secret, bridge_secret)

    def django_bootstrap(port):
        return f"""
from pathup_backend import pilot
pilot.REVALIDATE_URL = "http://127.0.0.1:{GATEWAY_PORT}/api/cms/revalidate/"
from pathup_backend import settings_v2
# Rehearsal-only override so all rehearsal users log in without MFA setup/challenge until MFA glitch is fixed
settings_v2.CMS_ENFORCE_PRIVILEGED_MFA = False
for origin in ("http://localhost:{GATEWAY_PORT}", "http://127.0.0.1:{GATEWAY_PORT}"):
    if origin not in settings_v2.CSRF_TRUSTED_ORIGINS:
        settings_v2.CSRF_TRUSTED_ORIGINS.append(origin)
    if origin not in settings_v2.CORS_ALLOWED_ORIGINS:
        settings_v2.CORS_ALLOWED_ORIGINS.append(origin)
from django.core.management import execute_from_command_line
execute_from_command_line(["manage.py", "runserver", "127.0.0.1:{port}", "--noreload"])
"""

    redis_proc = None
    meili_proc = None
    django_processes = {}
    next_proc = None
    servers = []
    stop_event = threading.Event()

    def _on_signal(_signum, _frame):
        stop_event.set()

    signal.signal(signal.SIGINT, _on_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _on_signal)

    try:
        redis_proc = launch_redis(REDIS_PORT, PRIVATE / "redis-test", redis_password)
        meili_proc = launch_meili(MEILI_PORT, PRIVATE / "phase-3b0-search-test", meili_key)[0]

        for role, port in ROLE_PORTS.items():
            env, _, _ = _rehearsal_django_env(redis_password, role)
            with (LOG_DIR / f"django-{role}.log").open("wb") as log:
                django_processes[role] = subprocess.Popen(
                    [sys.executable, "-B", "-c", django_bootstrap(port)],
                    cwd=BACKEND_DIR, env=env, stdout=log,
                    stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                )
        for role, port in ROLE_PORTS.items():
            _wait_ready(
                f"http://127.0.0.1:{port}/api/health/",
                headers={"X-PathUp-Pilot-Bridge": bridge_secret},
                proc=django_processes[role],
                label=f"Django rehearsal {role}",
            )

        nlog = (LOG_DIR / "next.log").open("wb")
        next_proc = subprocess.Popen(
            ["node", "node_modules/next/dist/bin/next", "dev", "--webpack", "-H", "127.0.0.1", "-p", str(NEXT_PORT)],
            cwd=FRONTEND_DIR,
            env=next_env,
            stdout=nlog,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
        )
        _wait_ready(f"http://127.0.0.1:{NEXT_PORT}/studio/login/", proc=next_proc, label="Next.js rehearsal dev")

        handler_cls = _make_gateway_handler(bridge_secret)
        srv_v4 = _DualStackThreadingHTTPServer(("127.0.0.1", GATEWAY_PORT), handler_cls)
        servers.append(srv_v4)
        threading.Thread(target=srv_v4.serve_forever, daemon=True).start()

        # Also bind IPv6 loopback (::1) when available so http://localhost:3200 connects immediately
        try:
            class _IPv6Gateway(_DualStackThreadingHTTPServer):
                address_family = socket.AF_INET6

            srv_v6 = _IPv6Gateway(("::1", GATEWAY_PORT), handler_cls)
            servers.append(srv_v6)
            threading.Thread(target=srv_v6.serve_forever, daemon=True).start()
        except OSError:
            pass

        _wait_ready(f"http://localhost:{GATEWAY_PORT}/studio/login/", label="Rehearsal gateway")

        state = {
            "launcher_pid": os.getpid(),
            "redis_pid": redis_proc.pid,
            "meili_pid": meili_proc.pid,
            "django_pid": django_processes["runtime"].pid,
            "service_pids": {role: process.pid for role, process in django_processes.items() if role != "runtime"},
            "next_pid": next_proc.pid,
            "database": REHEARSAL_DB,
            "gateway_url": f"http://localhost:{GATEWAY_PORT}",
            "django_url": f"http://127.0.0.1:{DJANGO_PORT}",
            "next_internal_url": f"http://127.0.0.1:{NEXT_PORT}",
            "redis_port": REDIS_PORT,
            "meili_port": MEILI_PORT,
        }
        RUNTIME_STATE_FILE.write_text(json.dumps(state, indent=2), encoding="utf8")

        print("=== PathUp CMS Isolated Rehearsal Running ===")
        print(f"Gateway URL     : http://localhost:{GATEWAY_PORT}")
        print(f"Studio Login    : http://localhost:{GATEWAY_PORT}/studio/login/")
        print(f"Dashboard       : http://localhost:{GATEWAY_PORT}/studio/dashboard/")
        print(f"Articles List   : http://localhost:{GATEWAY_PORT}/studio/articles/")
        print(f"New Article     : http://localhost:{GATEWAY_PORT}/studio/articles/new/")
        print(f"Public Guides   : http://localhost:{GATEWAY_PORT}/guides/")
        print(f"Database Schema : {REHEARSAL_DB} (restricted runtime + public roles)")
        print("Credentials     : run `python -B v2_rehearsal_cms.py show-accounts` in another shell")
        print("Stop Rehearsal  : press Ctrl+C here OR run `python -B v2_rehearsal_cms.py stop`")
        sys.stdout.flush()

        while not stop_event.is_set():
            if any(process.poll() is not None for process in django_processes.values()) or next_proc.poll() is not None:
                raise RuntimeError("A rehearsal backend/frontend child exited unexpectedly; check logs.")
            stop_event.wait(1.0)
        return 0
    finally:
        for srv in servers:
            try:
                srv.shutdown()
                srv.server_close()
            except Exception:
                pass
        _kill_pid_tree(next_proc.pid if next_proc else None)
        for process in django_processes.values():
            _kill_pid_tree(process.pid)
        _kill_pid_tree(meili_proc.pid if meili_proc else None)
        _kill_pid_tree(redis_proc.pid if redis_proc else None)
        if RUNTIME_STATE_FILE.exists():
            try:
                RUNTIME_STATE_FILE.unlink()
            except OSError:
                pass


def cmd_stop() -> int:
    if not RUNTIME_STATE_FILE.exists():
        print("No active CMS rehearsal runtime state file found.")
        return 0
    state = json.loads(RUNTIME_STATE_FILE.read_text(encoding="utf8"))
    for pid in state.get("service_pids", {}).values():
        _kill_pid_tree(pid)
    for key in ("next_pid", "django_pid", "meili_pid", "redis_pid", "launcher_pid"):
        _kill_pid_tree(state.get(key))
    try:
        RUNTIME_STATE_FILE.unlink()
    except OSError:
        pass
    print("Stopped isolated CMS rehearsal services cleanly.")
    return 0


def cmd_status() -> int:
    if not RUNTIME_STATE_FILE.exists():
        print("CMS Rehearsal: STOPPED")
        return 1
    state = json.loads(RUNTIME_STATE_FILE.read_text(encoding="utf8"))
    print(json.dumps(state, indent=2))
    return 0


def cmd_show_accounts(*, only_user: str | None = None) -> int:
    if not ACCOUNTS_VAULT.exists():
        print("No rehearsal accounts vault found; run `python -B v2_rehearsal_cms.py provision-accounts`.")
        return 1
    accounts = v2_pilot.read_vault(ACCOUNTS_VAULT)
    for username, spec in accounts.items():
        if only_user and username != only_user:
            continue
        code = _totp_now(spec["totp_secret"]) if spec.get("totp_secret") else "N/A"
        print(f"Username : {username}")
        print(f"Roles    : {', '.join(spec.get('roles', []))}")
        print(f"Password : {spec['password']}")
        print(f"MFA      : {'enabled (current TOTP=' + code + ')' if spec.get('mfa_enabled') else 'disabled'}")
        print("---")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="PathUp CMS isolated interactive rehearsal launcher")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_start = sub.add_parser("start", help="Start isolated rehearsal stack at http://localhost:3200")
    p_start.add_argument("--rotate-accounts", action="store_true")
    p_start.add_argument("--skip-seed", action="store_true")
    sub.add_parser("stop", help="Stop running rehearsal stack")
    sub.add_parser("status", help="Show rehearsal runtime status")
    p_prov = sub.add_parser("provision-accounts", help="Provision DPAPI-protected rehearsal CMS users")
    p_prov.add_argument("--rotate", action="store_true")
    p_show = sub.add_parser("show-accounts", help="Print rehearsal CMS credentials & live TOTP codes locally")
    p_show.add_argument("--user", default=None)

    args = parser.parse_args()
    if args.cmd == "start":
        return cmd_start(rotate_accounts=args.rotate_accounts, skip_seed=args.skip_seed)
    if args.cmd == "stop":
        return cmd_stop()
    if args.cmd == "status":
        return cmd_status()
    if args.cmd == "provision-accounts":
        provision_accounts(rotate=args.rotate)
        print("Provisioned DPAPI-protected rehearsal accounts in .pathup-v2-local/cms-rehearsal-accounts.dpapi")
        return 0
    if args.cmd == "show-accounts":
        return cmd_show_accounts(only_user=args.user)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
