"""Provision and verify the Phase 2C privilege matrix on disposable MySQL."""

from collections import defaultdict
import json
import os
import re
import secrets
import subprocess
import sys

import pymysql

from v2_local import (
    HERE, LEGACY, PORT, PRIVATE, V2, archive, assert_local_instance, connect, identifier, json_bytes,
    load_vault, windows_protect,
)

SECURITY_SCHEMA = "test_pathup_db_v2_phase2c_security"
ROLE_VAULT = PRIVATE / "phase-2c-test-principals.dpapi"
SERVING_VAULT = PRIVATE / "phase-2c-serving-principals.dpapi"
RESEARCH_VIEW = "v2_research_cms_draft"
ROLES = ("runtime", "public", "editor", "publisher", "projector", "research")
CORE_PREFIXES = ("cv2_", "cms_v2_", "colleges_v2_")
PUBLIC = {"cv2_public_college", "cv2_public_offering", "cv2_public_fee",
          "cv2_published_release", "cv2_publication_cursor"}
IMMUTABLE = {"cv2_source_document", "cv2_source_locator", "cv2_catalog_publication", "cv2_record_version",
             "cv2_version_dependency", "cv2_field_assertion", "cv2_assertion_evidence", "cv2_public_change",
             "cv2_merge_decision"}
PROPOSAL = {"cms_dataproposal", "cms_v2_proposal_target", "cms_editorialauditlog"}
OUTBOX = {"cms_deliveryoutboxevent", "cms_deliveryoutboxattempt", "cms_v2_publication_outbox"}
ACTOR = {"auth_group", "auth_permission", "auth_group_permissions", "cms_usereditorialscope"}
SCOPED = {"django_migrations", *PROPOSAL, *OUTBOX, "cms_proposalevidence", "cms_coreversionsnapshot", RESEARCH_VIEW}


def _tables(cursor, schema=SECURITY_SCHEMA):
    cursor.execute(
        "SELECT TABLE_NAME FROM information_schema.TABLES WHERE TABLE_SCHEMA=%s AND TABLE_TYPE='BASE TABLE'",
        (schema,),
    )
    return {row[0] for row in cursor.fetchall()}


def _matrix(tables):
    scopes = {role: defaultdict(set) for role in ROLES}
    core = {table for table in tables if table.startswith(CORE_PREFIXES)}
    ordinary = tables - core - SCOPED
    auth = ACTOR | {table for table in tables if table.endswith(("_user", "_user_groups"))}

    def allow(role, privileges, names):
        for name in names & tables:
            scopes[role][name].update(privileges.split())

    for role in ("runtime", "public"):
        allow(role, "SELECT", PUBLIC)
    allow("runtime", "SELECT INSERT UPDATE DELETE", ordinary)
    allow("runtime", "SELECT", {"django_migrations"})
    for role in ("editor", "publisher"):
        allow(role, "SELECT", auth | PROPOSAL | {"cv2_catalog_object", "cv2_record_version",
                                                  "cv2_source_registry", "cv2_source_document", "cv2_source_locator"})
        allow(role, "INSERT", PROPOSAL)
    allow("editor", "UPDATE", {"cms_dataproposal"})
    allow("editor", "DELETE", {"cms_v2_proposal_target"})
    allow("editor", "SELECT", {"cv2_effective_selection", "cv2_field_assertion", "cv2_assertion_evidence",
                                "cv2_catalog_publication", "cv2_merge_decision", "cv2_correction_report",
                                "cv2_identity_binding", "cms_v2_proposal_correction", "colleges_career"})
    allow("editor", "INSERT DELETE", {"cms_v2_proposal_correction"})
    allow("research", "SELECT", auth | {"cv2_catalog_object", "cv2_record_version",
                                          "cv2_source_registry", "cv2_source_document", "cv2_source_locator"})
    allow("research", "SELECT INSERT", {"cv2_proposal_receipt", RESEARCH_VIEW})
    allow("research", "INSERT", {"cms_v2_proposal_target"})
    allow("publisher", "SELECT", core)
    allow("publisher", "SELECT INSERT UPDATE", {"cms_dataproposal", "cms_deliveryoutboxevent"})
    allow("publisher", "SELECT INSERT", {"cms_coreversionsnapshot"})
    allow("publisher", "SELECT", {"colleges_career"})
    allow("publisher", "INSERT", core - {"cv2_proposal_receipt"})
    allow("publisher", "UPDATE", core - IMMUTABLE - {"cv2_proposal_receipt"})
    allow("publisher", "DELETE", {"cv2_effective_selection", "cv2_public_route_canonical"})
    allow("projector", "SELECT", PUBLIC | OUTBOX | {"cv2_catalog_publication", "cv2_public_change"})
    allow("projector", "SELECT", auth)
    allow("projector", "INSERT", {"cms_cmsnotification"})
    allow("projector", "SELECT INSERT UPDATE", {"cv2_projection_watermark", "cms_deliveryoutboxattempt"})
    allow("projector", "UPDATE", {"cms_deliveryoutboxevent"})
    return scopes


def _ensure_accounts(cursor):
    if ROLE_VAULT.exists():
        credentials = json.loads(windows_protect(ROLE_VAULT.read_bytes(), decrypt=True))
    else:
        credentials = {role: {"user": f"pathup_v2_sec_{role}", "password": secrets.token_urlsafe(40)}
                       for role in ROLES}
        archive(ROLE_VAULT, json_bytes(credentials))
    for role in ROLES:
        account = credentials[role]
        if account["user"] != f"pathup_v2_sec_{role}":
            raise RuntimeError("Unexpected disposable account identity")
        cursor.execute("CREATE USER IF NOT EXISTS %s@'localhost' IDENTIFIED BY %s",
                       (account["user"], account["password"]))
    return credentials


def _ensure_checked_draft_view(cursor):
    cursor.execute(
        "CREATE OR REPLACE SQL SECURITY DEFINER VIEW v2_research_cms_draft AS "
        "SELECT * FROM cms_dataproposal WHERE target_type='core_v2' AND source_type='research' "
        "AND status='DRAFT' AND is_frozen=0 AND reviewed_by_id IS NULL AND reviewed_at IS NULL "
        "AND submitted_by_id IS NULL AND submitted_at IS NULL AND published_by_id IS NULL "
        "AND published_at IS NULL AND parent_proposal_id IS NULL AND assigned_reviewer_id IS NULL "
        "AND override_reason='' AND review_note='' AND conflict_context IS NULL "
        "WITH CASCADED CHECK OPTION"
    )


def _read_grants(cursor, user, schema=SECURITY_SCHEMA, *, runtime_schema_grant=False):
    cursor.execute("SHOW GRANTS FOR %s@'localhost'", (user,))
    actual = {}
    for grant, in cursor.fetchall():
        if grant.startswith("GRANT USAGE ON *.* TO "):
            continue
        if runtime_schema_grant and re.match(r"^GRANT SELECT, INSERT, UPDATE, DELETE ON `([^`]+)`\.\* TO ", grant):
            scope = grant.split("`")[1].replace(r"\_", "_")
            if scope != schema:
                raise RuntimeError("Unexpected serving runtime schema grant")
            actual["*"] = {"SELECT", "INSERT", "UPDATE", "DELETE"}
            continue
        match = re.match(r"^GRANT ([A-Z, ]+) ON `([^`]+)`\.\x60([^`]+)` TO ", grant)
        if not match or match[2] != schema or "WITH GRANT OPTION" in grant:
            raise RuntimeError(f"Unexpected privilege scope for {user}")
        actual[match[3]] = set(match[1].split(", "))
    return actual


def _apply_table_grants(cursor, schema, user, grants, current):
    for table, rights in sorted(current.items()):
        if table == "*":
            continue
        stale = rights - grants.get(table, set())
        if stale:
            cursor.execute(f"REVOKE {', '.join(sorted(stale))} ON {identifier(schema)}."
                           f"{identifier(table)} FROM %s@'localhost'", (user,))
    for table, rights in sorted(grants.items()):
        missing = rights - current.get(table, set())
        if missing:
            cursor.execute(f"GRANT {', '.join(sorted(missing))} ON {identifier(schema)}."
                           f"{identifier(table)} TO %s@'localhost'", (user,))


def _denied(cursor, query):
    try:
        cursor.execute(query)
    except pymysql.err.OperationalError as exc:
        if exc.args[0] in (1044, 1142, 1143):
            return
        raise
    raise RuntimeError("An unauthorized SQL operation was accepted")


def probe_orm(role, credentials):
    environment = dict(
        os.environ, DJANGO_SETTINGS_MODULE="pathup_backend.settings_v2",
        PATHUP_V2_DB_NAME=SECURITY_SCHEMA, PATHUP_V2_DB_PORT=str(PORT), PATHUP_V2_DB_USER="pathup_v2_test",
        PATHUP_V2_DB_PASSWORD=load_vault()["test"]["password"],
        PATHUP_V2_DJANGO_SECRET_KEY=load_vault()["django_key"], PYTHONDONTWRITEBYTECODE="1",
        PATHUP_TEST_PROBE_USER=credentials["user"], PATHUP_TEST_PROBE_PASSWORD=credentials["password"],
    )
    completed = subprocess.run(
        [sys.executable, "-B", "-c", "import django; django.setup(); "
                                     "from core_v2.privilege_probe import probe; probe()"],
        cwd=HERE, env=environment, check=False, timeout=30,
    )
    if completed.returncode:
        raise RuntimeError(f"Unauthorized ORM privilege probe failed for {role}")


def probe_workflow(credentials):
    vault = load_vault()
    run_key = secrets.token_hex(8)
    for step, account in (("seed", vault["test"]), ("research", credentials["research"]), ("review", credentials["editor"]),
                          ("publish", credentials["publisher"]), ("read", credentials["public"]),
                          ("deliver", credentials["projector"])):
        environment = dict(
            os.environ, DJANGO_SETTINGS_MODULE="pathup_backend.settings_v2",
            PATHUP_V2_DB_NAME=SECURITY_SCHEMA, PATHUP_V2_DB_PORT=str(PORT),
            PATHUP_V2_DB_USER=account["user"], PATHUP_V2_DB_PASSWORD=account["password"],
            PATHUP_V2_DJANGO_SECRET_KEY=vault["django_key"], PYTHONDONTWRITEBYTECODE="1",
            PATHUP_PHASE2C_PROBE_ID=run_key,
        )
        result = subprocess.run(
            [sys.executable, "-B", "-c", "import django; django.setup(); "
             "from core_v2.privilege_workflow_probe import run; import sys; run(sys.argv[1])", step],
            cwd=HERE, env=environment, check=False, timeout=40,
        )
        if result.returncode:
            raise RuntimeError(f"Restricted workflow step failed: {step}")
    print("Restricted research, editor, publisher, public read and outbox workflows verified")


def verify():
    vault = load_vault()
    with connect(vault["admin"], SECURITY_SCHEMA) as connection, connection.cursor() as cursor:
        assert_local_instance(cursor)
        tables = _tables(cursor)
        if not (PUBLIC | IMMUTABLE | PROPOSAL) <= tables or "cv2_stream" not in tables:
            raise RuntimeError("Migrate the disposable privilege test schema first")
        _ensure_checked_draft_view(cursor)
        tables.add(RESEARCH_VIEW)
        credentials = _ensure_accounts(cursor)
        for role, grants in _matrix(tables).items():
            user = credentials[role]["user"]
            current = _read_grants(cursor, user)
            _apply_table_grants(cursor, SECURITY_SCHEMA, user, grants, current)
            if _read_grants(cursor, user) != grants:
                raise RuntimeError(f"Table privileges differ from the checked matrix for {user}")

    for role in ROLES:
        with connect(credentials[role], SECURITY_SCHEMA) as connection, connection.cursor() as cursor:
            assert_local_instance(cursor)
            cursor.execute("SELECT SCHEMA_NAME FROM information_schema.SCHEMATA WHERE SCHEMA_NAME IN (%s,%s)",
                           (LEGACY, "pathup_db_v2"))
            if cursor.fetchall():
                raise RuntimeError("A disposable account can see a serving database")
            _denied(cursor, "UPDATE cv2_record_version SET version_no=version_no WHERE id=-1")
            _denied(cursor, "DELETE FROM cv2_field_assertion WHERE id=-1")
            if role != "publisher":
                _denied(cursor, "UPDATE cv2_stream SET title=title WHERE id=-1")
                _denied(cursor, "DELETE FROM cv2_effective_selection WHERE id=-1")
                _denied(cursor, "INSERT INTO cv2_record_version SELECT * FROM cv2_record_version WHERE id=-1")
            else:
                cursor.execute("UPDATE cv2_stream SET title=title WHERE id=-1")
                cursor.execute("INSERT INTO cv2_record_version SELECT * FROM cv2_record_version WHERE id=-1")
            if role in ("runtime", "public"):
                cursor.execute("SELECT id FROM cv2_public_college LIMIT 1")
                _denied(cursor, "UPDATE cv2_public_college SET campus_id=campus_id WHERE id=-1")
        probe_orm(role, credentials[role])
        print(f"{role}: exact MySQL table grants, SQL checks and ORM denials verified")
    probe_workflow(credentials)


def _serving_roles(vault, create=False):
    if SERVING_VAULT.exists():
        roles = json.loads(windows_protect(SERVING_VAULT.read_bytes(), decrypt=True))
    elif create:
        roles = {role: {"user": f"pathup_v2_{role}", "password": secrets.token_urlsafe(40)}
                 for role in ROLES if role != "runtime"}
        archive(SERVING_VAULT, json_bytes(roles))
    else:
        raise RuntimeError("The Phase 2C serving privilege package has not been provisioned")
    for role in ROLES:
        if role != "runtime" and roles[role]["user"] != f"pathup_v2_{role}":
            raise RuntimeError("Unexpected serving role identity")
    return {**roles, "runtime": vault["runtime"]}


def apply_serving():
    vault = load_vault()
    with connect(vault["admin"], V2) as connection, connection.cursor() as cursor:
        assert_local_instance(cursor)
        cursor.execute("SELECT DATABASE()")
        if cursor.fetchone() != (V2,):
            raise RuntimeError("Serving privilege updates require the exact isolated V2 schema")
        cursor.execute("SELECT name FROM django_migrations WHERE app='core_v2'")
        if "0006_budget_covering_indexes" not in {name for name, in cursor.fetchall()}:
            raise RuntimeError("Serving privilege updates require the accepted Phase 2C migration graph")
        tables = _tables(cursor, V2)
        for table in sorted(name for name in tables if name.startswith(CORE_PREFIXES)):
            cursor.execute(f"SELECT 1 FROM {identifier(table)} LIMIT 1")
            if cursor.fetchone():
                raise RuntimeError("This cutover requires the empty serving Core V2 catalog")
        _ensure_checked_draft_view(cursor)
        tables.add(RESEARCH_VIEW)
        accounts = _serving_roles(vault, create=True)
        for role, grants in _matrix(tables).items():
            account = accounts[role]
            user = account["user"]
            if role != "runtime":
                cursor.execute("CREATE USER IF NOT EXISTS %s@'localhost' IDENTIFIED BY %s",
                               (user, account["password"]))
            current = _read_grants(cursor, user, V2, runtime_schema_grant=role == "runtime")
            _apply_table_grants(cursor, V2, user, grants, current)
            if "*" in current:
                cursor.execute("SELECT @@partial_revokes")
                scope = V2 if cursor.fetchone()[0] else V2.replace("_", r"\_")
                cursor.execute(f"REVOKE SELECT, INSERT, UPDATE, DELETE ON `{scope}`.* FROM %s@'localhost'", (user,))
    verify_serving()


def verify_serving():
    vault = load_vault()
    accounts = _serving_roles(vault)
    with connect(vault["admin"], V2) as connection, connection.cursor() as cursor:
        assert_local_instance(cursor)
        tables = _tables(cursor, V2) | {RESEARCH_VIEW}
        for role, expected in _matrix(tables).items():
            if _read_grants(cursor, accounts[role]["user"], V2) != expected:
                raise RuntimeError(f"Unexpected serving table grants for {role}")
    for role, account in accounts.items():
        with connect(account, V2) as connection, connection.cursor() as cursor:
            assert_local_instance(cursor)
            cursor.execute("SELECT SCHEMA_NAME FROM information_schema.SCHEMATA WHERE SCHEMA_NAME=%s", (LEGACY,))
            if cursor.fetchone():
                raise RuntimeError("A serving V2 credential can see the legacy schema")
            _denied(cursor, "UPDATE cv2_record_version SET version_no=version_no WHERE id=-1")
            if role != "publisher":
                _denied(cursor, "UPDATE cv2_stream SET title=title WHERE id=-1")
        print(f"{role}: serving V2 table scope and write denials verified")
