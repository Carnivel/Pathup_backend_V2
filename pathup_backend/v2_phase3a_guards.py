"""Local SQL boundaries for the Phase 3A disposable security rehearsal."""

import json
import os
import secrets
import subprocess
import sys

import pymysql

from v2_local import HERE, PORT, PRIVATE, archive, assert_local_instance, connect, identifier, json_bytes, load_vault, windows_protect
from v2_governance_grants import _apply_table_grants, _matrix, _read_grants, _tables

SCHEMA = "test_pathup_db_v2_phase3a_security"
APPLICATION_SCHEMA = "test_pathup_db_v2_phase3a_app"
VAULT = PRIVATE / "phase-3a-security-principals.dpapi"
DELIVERY_VAULT = PRIVATE / "phase-3a-delivery-principals.dpapi"
CAMPUS_VAULT = PRIVATE / "phase-3a-campus-principal.dpapi"
WEB_VAULT = PRIVATE / "phase-3a-web-principals.dpapi"
WEB_ROLES = ("runtime", "editor", "reviewer", "publisher", "prepare", "projector")
VIEWS = {
    "v3a_active_release": (
        "SELECT r.id, r.release_key, r.selection_manifest_hash, r.commit_position, r.selection_at, r.valid_until "
        "FROM cv2_publication_cursor c JOIN cv2_published_release r ON r.id=c.active_release_id "
        "WHERE c.environment='catalog' AND r.activated_at IS NOT NULL AND r.selection_at <= UTC_TIMESTAMP(6) "
        "AND (r.valid_until IS NULL OR r.valid_until > UTC_TIMESTAMP(6)) "
        "AND (r.invalidated_at IS NULL OR r.invalidated_at > UTC_TIMESTAMP(6))"
    ),
    **{
        f"v3a_public_{name}": (
            f"SELECT p.* FROM cv2_public_{name} p JOIN v3a_active_release r ON r.id=p.release_id"
        ) for name in ("college", "offering", "reference", "fee")
    },
    "v3a_editor_new_proposal": (
        "SELECT * FROM cms_dataproposal WHERE target_type='core_v2' AND source_type='studio' "
        "AND status='DRAFT' AND is_frozen=0 AND reviewed_by_id IS NULL AND reviewed_at IS NULL "
        "AND published_by_id IS NULL AND published_at IS NULL WITH CASCADED CHECK OPTION"
    ),
    "v3a_editor_proposal": (
        "SELECT * FROM cms_dataproposal WHERE target_type='core_v2' AND "
        "status IN ('DRAFT','IN_REVIEW','CHANGES_REQUESTED','CONFLICT','SUPERSEDED') "
        "WITH CASCADED CHECK OPTION"
    ),
    "v3a_reviewer_proposal": (
        "SELECT * FROM cms_dataproposal WHERE target_type='core_v2' AND "
        "status IN ('IN_REVIEW','APPROVED','REJECTED','CHANGES_REQUESTED') "
        "WITH CASCADED CHECK OPTION"
    ),
}
EDITOR_FIELDS = {"title", "summary_note", "base_snapshot", "proposed_payload", "payload_hash",
                 "edited_by_user_ids", "is_frozen", "status", "submitted_at", "submitted_by_id", "updated_at"}
REVIEWER_FIELDS = {"status", "reviewed_by_id", "reviewed_at", "review_note", "updated_at"}
TRIGGERS = {}
for statement in ("INSERT", "UPDATE"):
    name = "v3a_check_attendance_" + statement.lower()
    TRIGGERS[name] = (
        f"BEFORE {statement} ON campus_attendancerecord FOR EACH ROW "
        "BEGIN "
        "DECLARE session_batch BIGINT; DECLARE student_batch BIGINT; "
        "SELECT batch_id INTO session_batch FROM campus_attendancesession WHERE id=NEW.session_id FOR UPDATE; "
        "SELECT batch_id INTO student_batch FROM campus_campusstudent WHERE id=NEW.student_id FOR UPDATE; "
        "IF session_batch IS NULL OR student_batch IS NULL OR session_batch <> student_batch THEN "
        "SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='Attendance student must belong to session batch'; "
        "END IF; END"
    )
for table, field in (("attendancesession", "session_id"), ("campusstudent", "student_id")):
    TRIGGERS[f"v3a_prevent_{table}_move"] = (
        f"BEFORE UPDATE ON campus_{table} FOR EACH ROW "
        "BEGIN "
        "IF OLD.batch_id <> NEW.batch_id AND EXISTS "
        f"(SELECT 1 FROM campus_attendancerecord WHERE {field}=OLD.id) THEN "
        "SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='A record with attendance cannot move across batches'; "
        "END IF; END"
    )


def _accounts(vault=VAULT, roles=("public", "editor", "reviewer"), *, prefix=""):
    if vault.exists():
        accounts = json.loads(windows_protect(vault.read_bytes(), decrypt=True))
    else:
        accounts = {role: {"user": f"pathup_v3a_{prefix}{role}", "password": secrets.token_urlsafe(40)}
                    for role in roles}
        archive(vault, json_bytes(accounts))
    if set(accounts) != set(roles) or any(
        value["user"] != f"pathup_v3a_{prefix}{role}" for role, value in accounts.items()
    ):
        raise RuntimeError("Phase 3A security accounts do not match the test profile")
    return accounts


def install(cursor):
    cursor.execute("SELECT DATABASE()")
    if cursor.fetchone() != (SCHEMA,):
        raise RuntimeError("The Phase 3A security rehearsal is confined to its disposable schema")
    cursor.execute("SELECT 1 FROM django_migrations WHERE app='core_v2' AND name='0007_application_compatibility'")
    if not cursor.fetchone():
        raise RuntimeError("Migrate the Phase 3A security schema first")
    for view, query in VIEWS.items():
        cursor.execute(f"CREATE OR REPLACE SQL SECURITY DEFINER VIEW {identifier(view)} AS {query}")
    _install_attendance(cursor, SCHEMA)


def _install_attendance(cursor, schema):
    for trigger, shape in TRIGGERS.items():
        cursor.execute("SELECT 1 FROM information_schema.TRIGGERS WHERE TRIGGER_SCHEMA=%s AND TRIGGER_NAME=%s",
                       (schema, trigger))
        if not cursor.fetchone():
            cursor.execute(f"CREATE TRIGGER {identifier(trigger)} {shape}")


def _deny(cursor, sql, params=()):
    try:
        cursor.execute(sql, params)
    except pymysql.MySQLError as exc:
        if exc.args[0] in {1142, 1143, 1369}:
            return
        raise
    raise RuntimeError("A prohibited Phase 3A SQL operation was accepted")


def _check_attendance(connection):
    connection.begin()
    try:
        with connection.cursor() as cursor:
            stamp = secrets.token_hex(5)
            cursor.execute("INSERT INTO campus_institution "
                           "(name,slug,code,city,state,institution_type,min_attendance_pct,created_at) "
                           "VALUES (%s,%s,%s,'','','College',75,UTC_TIMESTAMP(6))",
                           (stamp, stamp, stamp))
            institution = cursor.lastrowid
            batches = []
            for label in ("one", "two"):
                cursor.execute("INSERT INTO campus_academicbatch (institution_id,name,department,academic_year) "
                               "VALUES (%s,%s,'','2026')", (institution, label))
                batches.append(cursor.lastrowid)
            students = []
            for batch in batches:
                cursor.execute("INSERT INTO campus_campusstudent (batch_id,roll_number,full_name,email,phone,is_active) "
                               "VALUES (%s,'1','Synthetic Student','','',1)", (batch,))
                students.append(cursor.lastrowid)
            cursor.execute("INSERT INTO campus_attendancesession (batch_id,date,subject_name,period_label,marked_by,created_at) "
                           "VALUES (%s,'2026-01-01','Synthetic Subject','One','Fixture',UTC_TIMESTAMP(6))", (batches[0],))
            session = cursor.lastrowid
            statement = "INSERT INTO campus_attendancerecord (session_id,student_id,status,remarks) VALUES (%s,%s,'Present','')"
            try:
                cursor.execute(statement, (session, students[1]))
            except pymysql.MySQLError as exc:
                if exc.args[0] != 1644:
                    raise
            else:
                raise RuntimeError("MySQL accepted a cross-batch attendance record")
            cursor.execute(statement, (session, students[0]))
            try:
                cursor.execute("UPDATE campus_campusstudent SET batch_id=%s WHERE id=%s", (batches[1], students[0]))
            except pymysql.MySQLError as exc:
                if exc.args[0] != 1644:
                    raise
            else:
                raise RuntimeError("MySQL allowed a student with attendance to move batches")
    finally:
        connection.rollback()


def _check_proposal_transition(accounts):
    vault = load_vault()
    environment = dict(os.environ, DJANGO_SETTINGS_MODULE="pathup_backend.settings_v2",
                       PATHUP_V2_DB_NAME=SCHEMA, PATHUP_V2_DB_PORT=str(PORT),
                       PATHUP_V2_DB_USER=vault["test"]["user"], PATHUP_V2_DB_PASSWORD=vault["test"]["password"],
                       PATHUP_V2_DJANGO_SECRET_KEY=vault["django_key"], PATHUP_V2_PHASE3A_COMPATIBILITY="0",
                       PYTHONDONTWRITEBYTECODE="1")
    result = subprocess.run(
        [sys.executable, "-B", "-c",
         "import django; django.setup(); from cms.models import DataProposal; "
         "p=DataProposal.objects.create(target_type='core_v2', source_type='studio', status='DRAFT', "
         "title='Disposable Phase 3A SQL transition fixture'); print(p.pk)"],
        cwd=HERE, env=environment, check=True, capture_output=True, text=True, timeout=25,
    )
    key = int(result.stdout.strip().splitlines()[-1])
    with connect(accounts["editor"], SCHEMA) as connection, connection.cursor() as cursor:
        _deny(cursor, "UPDATE v3a_editor_proposal SET status='APPROVED' WHERE id=%s", (key,))
        cursor.execute("UPDATE v3a_editor_proposal SET status='IN_REVIEW', is_frozen=1 WHERE id=%s", (key,))
        if cursor.rowcount != 1:
            raise RuntimeError("The scoped editor could not submit its synthetic draft")
    with connect(accounts["reviewer"], SCHEMA) as connection, connection.cursor() as cursor:
        _deny(cursor, "UPDATE v3a_reviewer_proposal SET proposed_payload='{}' WHERE id=%s", (key,))
        cursor.execute("UPDATE v3a_reviewer_proposal SET status='APPROVED', review_note='Synthetic privilege probe' "
                       "WHERE id=%s", (key,))
        if cursor.rowcount != 1:
            raise RuntimeError("The scoped reviewer could not record a synthetic decision")
    with connect(accounts["editor"], SCHEMA) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT id FROM v3a_editor_proposal WHERE id=%s", (key,))
        if cursor.fetchone():
            raise RuntimeError("The editor retained its draft-level SQL access after approval")


def _verify_django_workflow(accounts):
    vault = load_vault()
    run_key = secrets.token_hex(8)
    for operation, credentials in (("seed", vault["test"]), ("submit", accounts["editor"]),
                                   ("review", accounts["reviewer"]), ("publish", accounts["publisher"]),
                                   ("project", accounts["projector"]), ("activate", accounts["publisher"])):
        env = dict(os.environ, DJANGO_SETTINGS_MODULE="pathup_backend.settings_v2",
                   PATHUP_V2_DB_NAME=SCHEMA, PATHUP_V2_DB_PORT=str(PORT),
                   PATHUP_V2_DB_USER=credentials["user"], PATHUP_V2_DB_PASSWORD=credentials["password"],
                   PATHUP_V2_DJANGO_SECRET_KEY=vault["django_key"], PATHUP_V2_PHASE3A_COMPATIBILITY="0",
                   PATHUP_V2_PHASE3A_SHADOW_PUBLICATION="1", PYTHONDONTWRITEBYTECODE="1")
        process = subprocess.run([sys.executable, "-B", "-c", "import django; django.setup(); import sys; "
                                  "from core_v2.phase3a_privilege_workflow import run; run(*sys.argv[1:])",
                                  operation, run_key], cwd=HERE, env=env, check=False, timeout=35)
        if process.returncode:
            raise RuntimeError(f"Restricted Django proposal step failed: {operation}")


def _grant_studio(cursor, schema, accounts):
    scope = identifier(schema)
    common = {
        "auth_user", "auth_user_groups", "auth_group", "cms_usereditorialscope", "cms_dataproposal",
        "cv2_catalog_object", "cv2_record_version", "cv2_effective_selection", "cv2_catalog_publication",
        "cv2_source_registry", "cv2_source_document", "cv2_source_locator", "cv2_field_assertion",
        "cv2_assertion_evidence", "cv2_merge_decision", "cv2_version_dependency", "cv2_correction_report",
        "cv2_identity_binding", "cv2_organization", "colleges_career",
    }
    for role, fields in (("editor", EDITOR_FIELDS), ("reviewer", REVIEWER_FIELDS)):
        who = accounts[role]["user"]
        rights = ", ".join(identifier(field) for field in sorted(fields))
        cursor.execute(f"GRANT SELECT, UPDATE ({rights}) ON {scope}.v3a_{role}_proposal TO %s@'localhost'", (who,))
        for table in sorted(common):
            cursor.execute(f"GRANT SELECT ON {scope}.{identifier(table)} TO %s@'localhost'", (who,))
        cursor.execute(f"GRANT INSERT ON {scope}.cms_editorialauditlog TO %s@'localhost'", (who,))
    editor = accounts["editor"]["user"]
    cursor.execute(f"GRANT SELECT, INSERT ON {scope}.v3a_editor_new_proposal TO %s@'localhost'", (editor,))
    for table in ("cms_v2_proposal_target", "cms_v2_proposal_correction"):
        cursor.execute(f"GRANT SELECT, INSERT, DELETE ON {scope}.{identifier(table)} TO %s@'localhost'", (editor,))


def _grant_web(cursor):
    accounts = _accounts(WEB_VAULT, WEB_ROLES, prefix="web_")
    tables = _tables(cursor, APPLICATION_SCHEMA)
    grants = _matrix(tables)
    scope = identifier(APPLICATION_SCHEMA)
    for account in accounts.values():
        cursor.execute("CREATE USER IF NOT EXISTS %s@'localhost' IDENTIFIED BY %s", (account["user"], account["password"]))
    for name in ("v3a_editor_new_proposal", "v3a_editor_proposal", "v3a_reviewer_proposal"):
        cursor.execute(f"CREATE OR REPLACE SQL SECURITY DEFINER VIEW {identifier(name)} AS {VIEWS[name]}")
    _grant_studio(cursor, APPLICATION_SCHEMA, accounts)
    auth = {"auth_user", "auth_user_groups", "auth_group", "cms_usereditorialscope", "cms_usersessionrecord",
            "cms_usersecurityprofile", "django_session"}
    for role in ("editor", "reviewer", "publisher", "prepare", "projector"):
        for table in sorted(auth):
            cursor.execute(f"GRANT SELECT ON {scope}.{identifier(table)} TO %s@'localhost'", (accounts[role]["user"],))
    cursor.execute(f"GRANT SELECT ON {scope}.cv2_published_release TO %s@'localhost'", (accounts["editor"]["user"],))

    runtime = {table: rights for table, rights in grants["runtime"].items()
               if not table.startswith(("cv2_", "campus_"))}
    runtime.update({table: {"SELECT"} for table in tables if table.startswith("colleges_")})
    runtime.update({"cv2_correction_report": {"INSERT"}, "cms_deliveryoutboxevent": {"INSERT"},
                    "cms_editorialauditlog": {"SELECT", "INSERT"}, "campus_institutiondemolead": {"INSERT"}})
    publisher = {table: rights for table, rights in grants["publisher"].items()
                 if table not in {"cv2_campus_membership", "cv2_proposal_receipt"}}
    projector = {table: rights for table, rights in grants["projector"].items()}
    prepare = {table: {"SELECT"} for table in tables if table.startswith(("cv2_", "cms_v2_", "colleges_v2_"))
               and table not in {"cv2_campus_membership", "cv2_proposal_receipt"}}
    for table in ("cv2_published_release", "cv2_public_college", "cv2_public_offering", "cv2_public_fee",
                  "cv2_public_reference", "cv2_projection_watermark"):
        prepare[table].add("INSERT")
    prepare["cms_deliveryoutboxevent"] = {"SELECT"}
    prepare["colleges_career"] = {"SELECT"}
    for role, permissions in (("runtime", runtime), ("publisher", publisher), ("prepare", prepare), ("projector", projector)):
        user = accounts[role]["user"]
        for table, rights in sorted(permissions.items()):
            if table in tables:
                cursor.execute(f"GRANT {', '.join(sorted(rights))} ON {scope}.{identifier(table)} TO %s@'localhost'", (user,))
    preparer = accounts["prepare"]["user"]
    for table, column in (("cms_v2_publication_outbox", "release_id"), ("cms_deliveryoutboxevent", "payload")):
        cursor.execute("SELECT 1 FROM information_schema.TABLE_PRIVILEGES WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s "
                       "AND GRANTEE=%s AND PRIVILEGE_TYPE='UPDATE'", (APPLICATION_SCHEMA, table, f"'{preparer}'@'localhost'"))
        if cursor.fetchone():
            cursor.execute(f"REVOKE UPDATE ON {scope}.{identifier(table)} FROM %s@'localhost'", (preparer,))
        cursor.execute(f"GRANT UPDATE ({identifier(column)}) ON {scope}.{identifier(table)} TO %s@'localhost'", (preparer,))
    cursor.execute(f"GRANT UPDATE (valid_until, policy_versions, selection_manifest, selection_manifest_hash) "
                   f"ON {scope}.cv2_published_release TO %s@'localhost'", (accounts["prepare"]["user"],))
    cursor.execute("SELECT 1 FROM information_schema.TRIGGERS WHERE TRIGGER_SCHEMA=%s AND TRIGGER_NAME=%s",
                   (APPLICATION_SCHEMA, "v3a_runtime_outbox"))
    if not cursor.fetchone():
        cursor.execute("CREATE TRIGGER v3a_runtime_outbox BEFORE INSERT ON cms_deliveryoutboxevent FOR EACH ROW "
                       "BEGIN IF SUBSTRING_INDEX(USER(),'@',1)='pathup_v3a_web_runtime' "
                       "AND NEW.event_type NOT IN ('next_revalidate','webhook_dispatch') "
                       "THEN SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='Use the governed publication process'; END IF; END")
    return accounts


def verify():
    admin = load_vault()["admin"]
    with connect(admin, SCHEMA) as connection, connection.cursor() as cursor:
        assert_local_instance(cursor)
        install(cursor)
        accounts = _accounts()
        accounts.update(_accounts(DELIVERY_VAULT, ("publisher", "projector")))
        for account in accounts.values():
            cursor.execute("CREATE USER IF NOT EXISTS %s@'localhost' IDENTIFIED BY %s", (account["user"], account["password"]))
        for view in [name for name in VIEWS if name.startswith(("v3a_public_", "v3a_active_"))]:
            cursor.execute(f"GRANT SELECT ON {identifier(SCHEMA)}.{identifier(view)} TO %s@'localhost'", (accounts["public"]["user"],))
        _grant_studio(cursor, SCHEMA, accounts)
        grants = _matrix(_tables(cursor, SCHEMA))
        grants["publisher"].pop("cv2_campus_membership", None)
        for role in ("publisher", "projector"):
            user = accounts[role]["user"]
            _apply_table_grants(cursor, SCHEMA, user, grants[role], _read_grants(cursor, user, SCHEMA))
        _check_attendance(connection)

    with connect(admin, APPLICATION_SCHEMA) as connection, connection.cursor() as cursor:
        assert_local_instance(cursor)
        campus = _accounts(CAMPUS_VAULT, ("campus",))["campus"]
        cursor.execute("CREATE USER IF NOT EXISTS %s@'localhost' IDENTIFIED BY %s", (campus["user"], campus["password"]))
        _install_attendance(cursor, APPLICATION_SCHEMA)
        web = _grant_web(cursor)
        campus_grants = {table: {"SELECT"} for table in (
            "auth_user", "auth_user_groups", "auth_group", "django_session", "cms_usersecurityprofile",
            "cms_usereditorialscope", "cms_usersessionrecord", "cv2_campus_membership", "campus_institution",
            "campus_academicbatch", "campus_campusstudent",
        )}
        for table in ("campus_attendancerecord", "campus_attendancesession"):
            campus_grants[table] = {"SELECT", "INSERT", "UPDATE"}
        user = campus["user"]
        _apply_table_grants(cursor, APPLICATION_SCHEMA, user, campus_grants, _read_grants(cursor, user, APPLICATION_SCHEMA))
        for name, query in VIEWS.items():
            if name.startswith(("v3a_public_", "v3a_active_")):
                cursor.execute(f"CREATE OR REPLACE SQL SECURITY DEFINER VIEW {identifier(name)} AS {query}")
                cursor.execute(f"GRANT SELECT ON {identifier(APPLICATION_SCHEMA)}.{identifier(name)} TO %s@'localhost'",
                               (accounts["public"]["user"],))

    for role, query in (
        ("runtime", "SELECT id FROM cv2_record_version LIMIT 1"),
        ("runtime", "UPDATE cms_deliveryoutboxevent SET status='SUCCEEDED' WHERE id=-1"),
        ("editor", "UPDATE cms_dataproposal SET status='APPROVED' WHERE id=-1"),
        ("reviewer", "UPDATE v3a_reviewer_proposal SET proposed_payload='{}' WHERE id=-1"),
        ("publisher", "UPDATE cv2_record_version SET typed_snapshot='{}' WHERE id=-1"),
        ("prepare", "UPDATE cv2_publication_cursor SET active_release_id=NULL WHERE id=-1"),
        ("prepare", "UPDATE cms_deliveryoutboxevent SET status='SUCCEEDED' WHERE id=-1"),
        ("projector", "SELECT id FROM cv2_record_version LIMIT 1"),
    ):
        with connect(web[role], APPLICATION_SCHEMA) as connection, connection.cursor() as cursor:
            _deny(cursor, query)

    with connect(web["runtime"], APPLICATION_SCHEMA) as connection, connection.cursor() as cursor:
        connection.begin()
        try:
            cursor.execute("INSERT INTO cms_deliveryoutboxevent "
                           "(event_type,dedupe_key,payload,status,attempts,max_attempts,next_retry_at,last_error,claim_token,created_at) "
                           "VALUES ('core_v2_publication','probe-forbidden-ordinary','{}','PENDING',0,5,UTC_TIMESTAMP(6),'','',UTC_TIMESTAMP(6))")
        except pymysql.MySQLError as error:
            if error.args[0] != 1644:
                raise
        else:
            raise RuntimeError("The ordinary runtime could forge a governed publication event")
        finally:
            connection.rollback()

    with connect(campus, APPLICATION_SCHEMA) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT id FROM cv2_campus_membership LIMIT 1")
        _deny(cursor, "UPDATE cv2_campus_membership SET role='manager' WHERE id=-1")
        _deny(cursor, "UPDATE campus_campusstudent SET batch_id=0 WHERE id=-1")
        _deny(cursor, "UPDATE cms_usersessionrecord SET last_seen_at=UTC_TIMESTAMP(6) WHERE id=-1")
        _deny(cursor, "SELECT id FROM cv2_record_version")
    with connect(accounts["public"], SCHEMA) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT id FROM v3a_active_release LIMIT 1")
        _deny(cursor, "SELECT typed_snapshot FROM cv2_record_version")
        _deny(cursor, "SELECT id FROM cv2_published_release")
        _deny(cursor, "SELECT id FROM cv2_public_college")
        _deny(cursor, "UPDATE v3a_public_college SET payload=payload WHERE id=-1")
    with connect(accounts["editor"], SCHEMA) as connection, connection.cursor() as cursor:
        _deny(cursor, "UPDATE cms_dataproposal SET status='APPROVED' WHERE id=-1")
        _deny(cursor, "UPDATE v3a_editor_proposal SET reviewed_by_id=NULL WHERE id=-1")
    with connect(accounts["reviewer"], SCHEMA) as connection, connection.cursor() as cursor:
        _deny(cursor, "UPDATE cms_dataproposal SET status='APPROVED' WHERE id=-1")
        _deny(cursor, "UPDATE v3a_reviewer_proposal SET proposed_payload='{}' WHERE id=-1")
    with connect(accounts["projector"], SCHEMA) as connection, connection.cursor() as cursor:
        _deny(cursor, "UPDATE cv2_publication_cursor SET active_release_id=NULL WHERE id=-1")
        _deny(cursor, "SELECT typed_snapshot FROM cv2_record_version")
    with connect(accounts["publisher"], SCHEMA) as connection, connection.cursor() as cursor:
        _deny(cursor, "SELECT id FROM cv2_campus_membership")
        _deny(cursor, "UPDATE cv2_record_version SET typed_snapshot='{}' WHERE id=-1")
    _check_proposal_transition(accounts)
    _verify_django_workflow(accounts)
    with connect(accounts["public"], SCHEMA) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT id FROM v3a_active_release LIMIT 1")
        if not cursor.fetchone():
            raise RuntimeError("The public role could not see the activated synthetic release")
    print("Active-generation views, scoped Django workflow roles, and same-batch SQL triggers verified.")
