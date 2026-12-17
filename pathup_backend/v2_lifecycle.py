"""Daily Windows lifecycle for the already provisioned local V2 pilot."""

import json
import msvcrt
import subprocess
import sys
from time import monotonic, sleep
from types import SimpleNamespace

import redis
import requests

from v2_local import (
    HOST, INSTANCE, MEILI_PORT, MEILI_ROOT, MEILI_VAULT, PORT, PRIVATE,
    REDIS_PORT, REDIS_ROOT, REDIS_VAULT, V2, _mysql_datadir_pids, assert_local_instance, connect,
    launch_meili, launch_redis, load_vault, mysql_command, start_instance, wait_for_mysql, windows_protect,
)
from v2_pilot import PROCESS_PORTS, frontend_env, serving_secrets, sync_serving_generation, verify_gateway


PORTS = {"mysql-v2": PORT, "redis-v2": REDIS_PORT, "meilisearch-v2": MEILI_PORT,
         **PROCESS_PORTS, "gateway": 3100}
MANIFEST = PRIVATE / "phase-3b0-serving-processes.json"


def listeners():
    result = {port: [] for port in PORTS.values()}
    output = subprocess.check_output(["netstat", "-ano", "-p", "TCP"], text=True)
    for line in output.splitlines():
        fields = line.split()
        if len(fields) == 5 and fields[3] == "LISTENING":
            port = int(fields[1].rsplit(":", 1)[-1])
            if port in result:
                result[port].append((fields[1], int(fields[4])))
    return result


def owned(service, entries, manifest):
    port = PORTS[service]
    if len(entries) != 1 or entries[0][0] != f"{HOST}:{port}":
        return False
    pid = entries[0][1]
    markers = {
        "mysql-v2": ("mysqld", str(INSTANCE / "data"), f"--port={PORT}"),
        "redis-v2": ("memurai", str(REDIS_ROOT / "start.conf")),
        "meilisearch-v2": ("meilisearch", str(MEILI_ROOT / "data.ms"), f"{HOST}:{port}"),
        "gateway": ("node", "pilot-server.mjs"),
    }
    if service not in ("mysql-v2", "redis-v2", "meilisearch-v2") and manifest.get(service) != pid:
        return False
    command = f"(Get-CimInstance Win32_Process -Filter 'ProcessId={pid}' -ErrorAction Stop).CommandLine"
    words = subprocess.check_output(["powershell.exe", "-NoProfile", "-Command", command], text=True).lower()
    return all(marker.lower() in words for marker in markers.get(
        service, ("python", "manage.py", f"runserver {HOST}:{port} --noreload"),
    ))


class Pilot:
    def __init__(self):
        if not (PRIVATE / "phase-3b0-serving-services.dpapi").is_file():
            raise RuntimeError("Existing encrypted serving credentials are required")
        self.credentials = serving_secrets()
        self.admin = load_vault()["admin"]
        self.manifest = json.loads(MANIFEST.read_bytes()) if MANIFEST.exists() else {}
        self.http = requests.Session()
        self.http.trust_env = False
        self.redis = redis.Redis(host=HOST, port=REDIS_PORT, password=self.credentials["redis"],
                                 socket_timeout=3, socket_connect_timeout=3)

    def health(self, service):
        if service == "mysql-v2":
            with connect(self.admin, V2) as database, database.cursor() as cursor:
                assert_local_instance(cursor)
                cursor.execute("SELECT DATABASE()")
                return cursor.fetchone() == (V2,)
        if service == "redis-v2":
            return self.redis.ping()
        if service == "meilisearch-v2":
            response = self.http.get(f"http://{HOST}:{MEILI_PORT}/indexes",
                                     headers={"Authorization": "Bearer " + self.credentials["search"]}, timeout=3)
            return response.status_code == 200
        headers = {"X-PathUp-Pilot-Bridge": self.credentials["bridge"]}
        path = "/api/health/"
        if service == "gateway":
            basic, _ = frontend_env(self.credentials, rehearsal=False)
            headers = {"Authorization": f"Basic {basic}"}
            path = "/pilot-backend/api/health/"
        response = self.http.get(f"http://{HOST}:{PORTS[service]}{path}", headers=headers, timeout=3)
        return response.status_code == 200 and response.json() == {"database": "ready"}

    def confirm(self, service):
        try:
            return self.health(service)
        except (OSError, ValueError, RuntimeError, requests.RequestException, redis.RedisError):
            return False

    def start(self):
        planned = listeners()
        for service, port in PORTS.items():
            if planned[port] and not owned(service, planned[port], self.manifest):
                raise RuntimeError(f"Unexpected listener on {port}. Startup stopped without replacing it.")
        for folder in (INSTANCE / "data", REDIS_ROOT, MEILI_ROOT):
            if not folder.is_dir():
                raise RuntimeError(f"Existing V2 service directory is missing: {folder.name}")
        if not planned[PORT]:
            existing_mysql = _mysql_datadir_pids(INSTANCE / "data")
            if existing_mysql:
                wait_for_mysql(self.admin, watch_pids=existing_mysql)
            else:
                start_instance(self.admin)
        if not self.confirm("mysql-v2"):
            raise RuntimeError("MySQL V2 is not ready")
        if not planned[REDIS_PORT]:
            launch_redis(REDIS_PORT, REDIS_ROOT, self.credentials["redis"], restrict=False)
        if not self.confirm("redis-v2"):
            raise RuntimeError("Redis V2 is not ready")
        if not planned[MEILI_PORT]:
            launch_meili(MEILI_PORT, MEILI_ROOT, self.credentials["search"], restrict=False)
        if not self.confirm("meilisearch-v2"):
            raise RuntimeError("Meilisearch V2 is not ready")
        sync_serving_generation(services=self.credentials)
        existing = {role: SimpleNamespace(pid=planned[PORTS[role]][0][1], poll=lambda: None)
                    for role in (*PROCESS_PORTS, "gateway") if planned[PORTS[role]]}
        verify_gateway(rehearsal=False, keep=True, existing=existing)
        self.manifest = json.loads(MANIFEST.read_bytes())

    def stop(self):
        for service, port in reversed(list(PORTS.items())):
            entries = listeners()[port]
            if not entries:
                continue
            if not owned(service, entries, self.manifest):
                raise RuntimeError(f"Cannot confirm the owner of port {port}. It was left running.")
            pid = entries[0][1]
            if service == "mysql-v2":
                if not self.confirm(service):
                    raise RuntimeError("MySQL V2 identity could not be verified for shutdown")
                mysql_command("mysqladmin", self.admin, ["shutdown"])
            elif service == "redis-v2":
                self.redis.shutdown(nosave=True)
            else:
                subprocess.run(["powershell.exe", "-NoProfile", "-Command",
                                f"Stop-Process -Id {pid} -ErrorAction Stop"], check=True)
            deadline = monotonic() + 30
            while listeners()[port] or (service == "mysql-v2" and _mysql_datadir_pids(INSTANCE / "data")):
                if monotonic() >= deadline:
                    raise RuntimeError(f"{service} did not release port {port}")
                sleep(0.25)
            print(f"Stopped {service} on {port}")

    def status(self):
        active = listeners()
        print(f'{"Service":<18} {"Port":>6} {"PID":>12}  Health')
        for service, port in PORTS.items():
            entries = active[port]
            pids = ",".join(str(pid) for _, pid in entries) or "-"
            if not entries:
                state = "Stopped"
            elif not owned(service, entries, self.manifest):
                state = "Unverified listener"
            else:
                state = "Healthy" if self.confirm(service) else "Unhealthy"
            print(f"{service:<18} {port:>6} {pids:>12}  {state}")


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in ("start", "stop", "status"):
        raise SystemExit("Choose start, stop or status")
    with (PRIVATE / "pathup-v2-lifecycle.lock").open("a+b") as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            raise SystemExit("Another PathUp V2 lifecycle command is running") from None
        pilot = Pilot()
        getattr(pilot, sys.argv[1])()
        if sys.argv[1] != "status":
            pilot.status()
