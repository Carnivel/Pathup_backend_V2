"""Local launch and identity probes for the disposable private pilot profile."""

import json
import os
import secrets
import subprocess
import sys
import base64
from time import monotonic, sleep

from pathup_backend.pilot import PROCESS_PORTS, REHEARSAL_SCHEMA, SERVING_SCHEMA, principal
from v2_local import (HERE, HOST, MEILI_VAULT, PORT, PRIVATE, REDIS_VAULT, archive, connect,
                      json_bytes, launch_meili, launch_redis, run_django, windows_protect)
from v2_governance_grants import _denied


def read_vault(path):
    return json.loads(windows_protect(path.read_bytes(), decrypt=True))


def rehearsal_secrets():
    path = PRIVATE / "phase-3b0-rehearsal-services.dpapi"
    if not path.exists():
        archive(path, json_bytes({name: secrets.token_urlsafe(48) for name in (
            "bridge", "redis", "search", "signing", "revalidate", "browser",
        )}))
    return read_vault(path)


def pilot_env(role, vault, services, *, rehearsal):
    if role not in PROCESS_PORTS or vault[role]["user"] != principal(role, rehearsal):
        raise ValueError("Use the exact private pilot process role")
    environment = dict(os.environ, DJANGO_SETTINGS_MODULE="pathup_backend.settings_v2",
                       PYTHONDONTWRITEBYTECODE="1")
    for key in list(environment):
        if key.startswith("PATHUP_V2_"):
            del environment[key]
    environment.update(
        PATHUP_V2_PRIVATE_PILOT="rehearsal" if rehearsal else "serving", PATHUP_V2_PILOT_ROLE=role,
        PATHUP_V2_DB_NAME=REHEARSAL_SCHEMA if rehearsal else SERVING_SCHEMA, PATHUP_V2_DB_PORT=str(PORT),
        PATHUP_V2_DB_USER=vault[role]["user"], PATHUP_V2_DB_PASSWORD=vault[role]["password"],
        PATHUP_V2_DJANGO_SECRET_KEY=services["signing"],
        PATHUP_V2_PILOT_BRIDGE_SECRET=services["bridge"], PATHUP_V2_MEILI_KEY=services["search"],
        PATHUP_V2_CMS_REVALIDATE_SECRET=services["revalidate"],
    )
    if not rehearsal:
        environment["PATHUP_V2_OWNER_DIRECT_PUBLISH_ENABLED"] = "True"
        environment["PATHUP_V2_OWNER_DIRECT_PUBLISH_ACCOUNT"] = "admin"
    if role == "runtime":
        environment["PATHUP_V2_PILOT_PUBLIC_PASSWORD"] = vault["public"]["password"]
    redis_port, databases = (16380, (11, 12, 13)) if rehearsal else (16379, (8, 9, 10))
    for name, index in zip(("CACHE", "BROKER", "RESULTS"), databases):
        environment[f"PATHUP_V2_REDIS_{name}_URL"] = f"redis://:{services['redis']}@{HOST}:{redis_port}/{index}"
    return environment


def rehearsal_env(role, vault, services):
    return pilot_env(role, vault, services, rehearsal=True)


def serving_secrets():
    path = PRIVATE / "phase-3b0-serving-services.dpapi"
    if not path.exists():
        archive(path, json_bytes({name: secrets.token_urlsafe(48) for name in (
            "bridge", "signing", "revalidate", "browser",
        )}))
    values = read_vault(path)
    return {
        **values, "redis": windows_protect(REDIS_VAULT.read_bytes(), decrypt=True).decode("ascii"),
        "search": windows_protect(MEILI_VAULT.read_bytes(), decrypt=True).decode("ascii"),
    }


def serving_command(role, *args, services=None):
    vault = read_vault(PRIVATE / "phase-3b0-serving-principals.dpapi")
    env = pilot_env(role, vault, services or serving_secrets(), rehearsal=False)
    return subprocess.run([sys.executable, "-B", "manage.py", *args], cwd=HERE, env=env, check=True)


def sync_serving_generation(*, services=None):
    """Restore the active release's Redis and Meilisearch parity as the projector principal."""
    code = (
        "from core_v2.pilot_baseline import sync_active_generation; "
        "release = sync_active_generation(); "
        "print('synced', release.release_key, release.commit_position) "
        "if release else print('no active release')"
    )
    serving_command("projector", "shell", "-c", code, services=services)


def rehearsal_command(role, *args, services=None):
    vault = read_vault(PRIVATE / "phase-3b0-rehearsal-principals.dpapi")
    return subprocess.run([sys.executable, "-B", "manage.py", *args], cwd=HERE,
                          env=rehearsal_env(role, vault, services or rehearsal_secrets()), check=True)


def verify_identities(*, rehearsal=True):
    probe = """
from django.conf import settings
from django.db import connections
from pathup_backend.pilot import principal, REHEARSAL_SCHEMA, SERVING_SCHEMA
for alias in connections:
    with connections[alias].cursor() as q:
        q.execute('SELECT DATABASE(), CURRENT_USER()')
        role = 'public' if alias == 'phase3a_public' else settings.PILOT_ROLE
        target = REHEARSAL_SCHEMA if settings.PILOT_REHEARSAL else SERVING_SCHEMA
        assert q.fetchone() == (target, principal(role, settings.PILOT_REHEARSAL) + '@localhost')
        print(role, 'authenticated against', target)
"""
    for role in PROCESS_PORTS:
        command = rehearsal_command if rehearsal else serving_command
        command(role, "shell", "-c", probe)


DENIALS = {
    "runtime": ["SELECT id FROM cv2_record_version", "UPDATE cms_deliveryoutboxevent SET status='SUCCEEDED' WHERE id=-1"],
    "public": ["SELECT id FROM cv2_public_college", "UPDATE v3a_public_college SET payload=payload WHERE id=-1"],
    "editor": ["UPDATE cms_dataproposal SET status='APPROVED' WHERE id=-1",
               "UPDATE v3a_editor_proposal SET reviewed_by_id=NULL WHERE id=-1"],
    "reviewer": ["UPDATE v3a_reviewer_proposal SET proposed_payload='{}' WHERE id=-1"],
    "publisher": ["UPDATE cv2_record_version SET typed_snapshot='{}' WHERE id=-1",
                  "SELECT id FROM cv2_campus_membership"],
    "prepare": ["UPDATE cv2_publication_cursor SET active_release_id=NULL WHERE id=-1",
                "UPDATE cms_deliveryoutboxevent SET status='SUCCEEDED' WHERE id=-1"],
    "projector": ["UPDATE cv2_publication_cursor SET active_release_id=NULL WHERE id=-1",
                  "SELECT id FROM cv2_record_version"],
    "campus": ["UPDATE cv2_campus_membership SET role='manager' WHERE id=-1",
               "UPDATE campus_campusstudent SET batch_id=0 WHERE id=-1", "SELECT id FROM cv2_record_version"],
}


def verify_denials(*, rehearsal=True):
    import pymysql

    label, schema = ("rehearsal", REHEARSAL_SCHEMA) if rehearsal else ("serving", SERVING_SCHEMA)
    vault = read_vault(PRIVATE / f"phase-3b0-{label}-principals.dpapi")
    for role, queries in DENIALS.items():
        with connect(vault[role], schema) as db, db.cursor() as cursor:
            for query in queries:
                _denied(cursor, query)
            if role == "runtime":
                db.begin()
                try:
                    cursor.execute(
                        "INSERT INTO cms_deliveryoutboxevent (event_type,dedupe_key,payload,status,attempts,"
                        "max_attempts,next_retry_at,last_error,claim_token,created_at) VALUES "
                        "('core_v2_publication','pilot-forbidden-runtime','{}','PENDING',0,5,UTC_TIMESTAMP(6),'','',UTC_TIMESTAMP(6))",
                    )
                except pymysql.MySQLError as error:
                    if error.args[0] != 1644:
                        raise
                else:
                    raise RuntimeError("The private runtime could forge a governed outbox event")
                finally:
                    db.rollback()
            for target in ("pathup_db", SERVING_SCHEMA if rehearsal else REHEARSAL_SCHEMA):
                try:
                    with connect(vault[role], target):
                        raise RuntimeError(f"Private pilot role {role} reached a protected schema")
                except pymysql.err.OperationalError as denial:
                    if denial.args[0] != 1044:
                        raise
    print("All cross-role, schema isolation and governed-outbox denial probes passed")


def frontend_env(credentials, *, rehearsal):
    browser = base64.b64encode(f"pilot-{ 'rehearsal' if rehearsal else 'operations'}:{credentials['browser']}".encode()).decode()
    return browser, dict(
        os.environ, PATHUP_V2_PRIVATE_PILOT="rehearsal" if rehearsal else "serving",
        PATHUP_V2_PILOT_BRIDGE_SECRET=credentials["bridge"], PATHUP_V2_PILOT_GATEWAY_AUTH=browser,
        CMS_REVALIDATE_SECRET=credentials["revalidate"], INTERNAL_API_URL=f"http://{HOST}:18100/api",
        NEXT_PUBLIC_API_URL=f"http://{HOST}:3100/pilot-backend/api", NEXT_PUBLIC_PATHUP_CORE_V2="1",
        PATHUP_V2_GOVERNANCE_SPLIT="1", PATHUP_V2_CAMPUS_API_URL=f"http://{HOST}:18101/api",
        NEXT_TELEMETRY_DISABLED="1",
    )


def build_serving_gateway():
    _, environment = frontend_env(serving_secrets(), rehearsal=False)
    frontend = HERE.parents[1] / "next_frontend"
    subprocess.run(["node", "node_modules/next/dist/bin/next", "build"], cwd=frontend, env=environment, check=True)


def verify_gateway(*, rehearsal=True, keep=False, existing=None):
    import requests

    credentials = rehearsal_secrets() if rehearsal else serving_secrets()
    label = "rehearsal" if rehearsal else "serving"
    vault = read_vault(PRIVATE / f"phase-3b0-{label}-principals.dpapi")
    existing = existing or {}
    processes = list(existing.items())
    started = []
    accepted = False
    normalized_noindex = "noindex, nofollow, noarchive"

    def start(name, command, cwd, environment):
        log = PRIVATE / f"phase-3b0-{label}-{name}.log"
        with log.open("wb") as handle:
            process = subprocess.Popen(command, cwd=cwd, env=dict(environment, PYTHONUNBUFFERED="1"), stdout=handle,
                                       stderr=subprocess.STDOUT, creationflags=subprocess.CREATE_NO_WINDOW)
        processes.append((name, process))
        started.append(process)

    def probe(port, path, status, headers=None):
        deadline = monotonic() + 45
        while monotonic() < deadline:
            exited = [(name, process.returncode) for name, process in processes if process.poll() is not None]
            if exited:
                raise RuntimeError(f"Private listeners exited: {exited}; see the private startup logs")
            try:
                response = requests.get(f"http://{HOST}:{port}{path}", allow_redirects=False,
                                        headers=headers, timeout=2)
            except (requests.ConnectionError, requests.Timeout):
                sleep(0.2)
                continue
            if response.status_code != status or response.headers.get("X-Robots-Tag") != normalized_noindex:
                raise RuntimeError(f"Private HTTP check failed on {port}{path}: HTTP {response.status_code}")
            return response
        raise RuntimeError(f"Private listener did not become ready on {port}{path}; see the private startup logs")

    try:
        for role, port in PROCESS_PORTS.items():
            if role in existing:
                continue
            env = pilot_env(role, vault, credentials, rehearsal=rehearsal)
            start(role,
                [sys.executable, "-B", "manage.py", "runserver", f"{HOST}:{port}", "--noreload"],
                HERE, env,
            )
        bridge_headers = {"X-PathUp-Pilot-Bridge": credentials["bridge"]}
        for role, port in PROCESS_PORTS.items():
            ready = probe(port, "/api/health/", 200, bridge_headers)
            if ready.json() != {"database": "ready"}:
                raise RuntimeError(f"Unexpected private Django health response for {role}")
            probe(port, "/api/health/", 403)
            print(f"{role} at {HOST}:{port}: authenticated Django database health and unauthenticated denial verified")
        _verify_loopback_listeners(processes)

        frontend = HERE.parents[1] / "next_frontend"
        browser, environment = frontend_env(credentials, rehearsal=rehearsal)
        if "gateway" not in existing:
            start("gateway", ["node", "pilot-server.mjs"], frontend, environment)

        probe(3100, "/", 200)
        probe(3100, "/studio/login/", 200)
        browser_headers = {"Authorization": f"Basic {browser}"}
        if "Disallow: /" not in probe(3100, "/robots.txt", 200).text:
            raise RuntimeError("The private gateway robots policy does not disallow crawling")
        probe(3100, "/api/cms/revalidate/", 401)
        if probe(3100, "/pilot-backend/api/health/", 200, browser_headers).json() != {"database": "ready"}:
            raise RuntimeError("The private gateway returned an unexpected Django health response")
        probe(3100, "/pilot-backend/api/cms/studio/catalog-v2/", 404, browser_headers)
        probe(3100, "/pilot-backend/api/campus/overview/", 404, browser_headers)
        catalog = probe(3100, "/pilot-backend/api/colleges/", 200)
        if catalog.headers.get("X-PathUp-Catalog") != "core-v2":
            raise RuntimeError("The private gateway returned an unexpected college catalog")
        _verify_loopback_listeners(processes)
        accepted = True
        print("Local preview access, Studio gateway authentication, robots exclusion, and direct backend denials passed")
    finally:
        if keep and accepted:
            pids = {name: process.pid for name, process in processes}
            (PRIVATE / f"phase-3b0-{label}-processes.json").write_bytes(json_bytes(pids))
            print("Verified processes remain running on the approved loopback ports")
        else:
            for process in reversed(started):
                if process.poll() is None:
                    process.terminate()
                    process.wait(timeout=10)


def _verify_loopback_listeners(processes):
    data = subprocess.check_output(["netstat", "-ano", "-p", "TCP"], text=True)
    expected = {process.pid: PROCESS_PORTS.get(role, 3100) for role, process in processes}
    observed = set()
    for line in data.splitlines():
        fields = line.split()
        if len(fields) != 5 or fields[3] != "LISTENING" or not fields[4].isdigit():
            continue
        pid = int(fields[4])
        if pid in expected:
            if fields[1] != f"{HOST}:{expected[pid]}":
                raise RuntimeError("An approved private process listens on an unexpected endpoint")
            observed.add(pid)
    if observed != expected.keys():
        raise RuntimeError("Could not confirm every private process's loopback listener")


def verify_releases():
    services = rehearsal_secrets()
    processes = []
    try:
        processes.append(launch_redis(16380, PRIVATE / "phase-3b0-redis-test", services["redis"]))
        processes.append(launch_meili(17701, PRIVATE / "phase-3b0-search-test", services["search"])[0])
        os.environ["PATHUP_V2_TEST_DATABASE"] = REHEARSAL_SCHEMA
        if run_django("test", ["shell", "-c", "from core_v2.phase3a_privilege_workflow import seed; seed()"]):
            raise RuntimeError("Disposable pilot seed failed")

        actor = """
from django.contrib.auth import get_user_model
actor = get_user_model().objects.get(username='phase3a-db-publisher')
"""
        baseline_key = """
from core_v2.governance import PublishedRelease
key = PublishedRelease.objects.get(commit_position=0).release_key
"""
        for role, code in (
            ("publisher", actor + "from core_v2.pilot_baseline import initialize_cursor; initialize_cursor(actor)"),
            ("prepare", actor + "from core_v2.pilot_baseline import seal; print('sealed', seal(actor))"),
            ("projector", baseline_key + "from core_v2.pilot_baseline import deliver; deliver(key)"),
            ("publisher", actor + baseline_key + "from core_v2.pilot_baseline import activate_baseline; print('activated', activate_baseline(actor, key).release_key)"),
            ("editor", "from core_v2.phase3a_privilege_workflow import submit; submit('pilot-release')"),
            ("reviewer", "from core_v2.phase3a_privilege_workflow import review; review('pilot-release')"),
            ("publisher", actor + """
from cms.models import DataProposal
from core_v2.publication import publish
proposal = DataProposal.objects.get(title='Scoped editor and reviewer pilot-release')
result = publish(proposal.pk, actor, idempotency_key='pilot-release-one', expected_digest=proposal.payload_hash)
assert result['position'] == 1 and result['release_pending']
"""),
            ("prepare", actor + """
from cms.models import DeliveryOutboxEvent
from core_v2.shadow_publication import prepare_for_event
event = DeliveryOutboxEvent.objects.get(dedupe_key='core-v2:1')
assert prepare_for_event(event.pk, actor).release.commit_position == 1
"""),
            ("projector", """
from cms.models import DeliveryOutboxEvent
from core_v2.delivery import deliver
from core_v2.generation_effects import sync_generation
event = DeliveryOutboxEvent.objects.get(dedupe_key='core-v2:1')
assert deliver(event.pk, apply_generation=sync_generation)['succeeded']
"""),
            ("publisher", actor + baseline_key + """
from core_v2.pilot_baseline import activate_baseline, assert_release_parity
from core_v2.releases import activate
first_release = PublishedRelease.objects.get(commit_position=1)
assert_release_parity(first_release, require_delivery=False)
activate(actor, first_release.release_key)
assert_release_parity(PublishedRelease.objects.get(pk=first_release.pk))
assert activate_baseline(actor, key, recovery_reason='Disposable pilot rollback rehearsal').commit_position == 0
"""),
        ):
            rehearsal_command(role, "shell", "-c", code, services=services)
        print("Empty baseline, ordered delivery, genuine activation checks and rollback passed in the disposable pilot")
    finally:
        for process in reversed(processes):
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=10)


def initialize_serving_baseline():
    """Record the approved founder operations identity and an empty infrastructure baseline."""
    from v2_local import assert_local_instance, load_vault
    from v2_pilot_grants import preview, verify_approved_preview, verify_installed

    with connect(load_vault()["admin"], SERVING_SCHEMA) as db, db.cursor() as cursor:
        assert_local_instance(cursor)
        grants = preview(cursor, SERVING_SCHEMA)
        verify_approved_preview(grants)
        verify_installed(cursor, SERVING_SCHEMA, grants)
        for table in ("cv2_catalog_object", "cv2_catalog_publication", "cv2_publication_cursor", "cv2_published_release"):
            cursor.execute(f"SELECT COUNT(*) FROM {table}")
            if cursor.fetchone() != (0,):
                raise RuntimeError("Inspect the existing serving catalog before attempting empty bootstrap")

    create_actor = """
from django.contrib.auth import get_user_model
from django.db import transaction
with transaction.atomic():
    user, created = get_user_model().objects.get_or_create(username='pathup_operations')
    if created:
        user.set_unusable_password()
        user.save(update_fields=['password'])
    assert user.is_active and not user.is_staff and not user.is_superuser and not user.has_usable_password()
    assert not user.groups.exists() and not user.user_permissions.exists()
"""
    if run_django("runtime", ["shell", "-c", create_actor]):
        raise RuntimeError("The approved founder operations identity could not be recorded")

    actor = """
from django.conf import settings
from django.contrib.auth import get_user_model
actor = get_user_model().objects.get(username=settings.PATHUP_PILOT_OPERATIONS)
"""
    baseline = """
from core_v2.governance import PublishedRelease
key = PublishedRelease.objects.get(commit_position=0).release_key
"""
    steps = (
        ("publisher", actor + "from core_v2.pilot_baseline import initialize_cursor; initialize_cursor(actor, operations=True)"),
        ("prepare", actor + "from core_v2.pilot_baseline import seal; print('sealed', seal(actor, operations=True))"),
        ("projector", baseline + "from core_v2.pilot_baseline import deliver; deliver(key)"),
        ("publisher", actor + baseline + """
from core_v2.pilot_baseline import activate_baseline, assert_release_parity
release = activate_baseline(actor, key, operations=True)
assert_release_parity(release)
print('active empty rollback release', release.release_key, release.commit_position, release.selection_manifest_hash)
"""),
    )
    for role, code in steps:
        serving_command(role, "shell", "-c", code)


if __name__ == "__main__":
    commands = {"verify-identities": verify_identities, "verify-denials": verify_denials,
                "verify-gateway": verify_gateway, "verify-releases": verify_releases}
    if len(sys.argv) != 2 or sys.argv[1] not in commands:
        raise SystemExit("Choose verify-identities, verify-denials, verify-gateway or verify-releases for the disposable rehearsal")
    commands[sys.argv[1]]()
