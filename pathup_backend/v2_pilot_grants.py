"""Preview and install the reviewed Phase 3B.0 MySQL object grants."""

from collections import defaultdict
from hashlib import sha256
from pathlib import Path
import secrets

from pathup_backend.pilot import REHEARSAL_SCHEMA, SERVING_SCHEMA, principal
from v2_governance_grants import RESEARCH_VIEW, ROLES, _matrix, _serving_roles, _tables
from v2_local import PRIVATE, archive, assert_local_instance, connect, digest, identifier, json_bytes, load_vault
from v2_phase3a_guards import EDITOR_FIELDS, REVIEWER_FIELDS, TRIGGERS, VIEWS


AUTH = {
    "auth_user", "auth_user_groups", "auth_group", "cms_usereditorialscope",
    "cms_usersessionrecord", "cms_usersecurityprofile", "django_session",
}
STUDIO_READS = AUTH | {
    "cms_dataproposal", "cv2_catalog_object", "cv2_record_version", "cv2_effective_selection",
    "cv2_catalog_publication", "cv2_source_registry", "cv2_source_document", "cv2_source_locator",
    "cv2_field_assertion", "cv2_assertion_evidence", "cv2_merge_decision", "cv2_version_dependency",
    "cv2_correction_report", "cv2_identity_binding", "cv2_organization", "colleges_career",
}
NEW_TABLES = {"cv2_campus_membership", "cv2_public_reference"}
PINNED_FILES = {
    "core_v2/migrations/0007_application_compatibility.py": "5254784b1f9cde8d002da52ff506c9c8dfd8878caf4fc12b944e6a5541446b37",
    "v2_phase3a_guards.py": "98d1bb9602dea69c2e248662bfd49e39915146b889c7ca5527f17f6efc50375f",
    "v2_governance_grants.py": "a5f7b94b3484a01d8e75157708325097951f44fd88857fd01d44718d8d8caa4b",
}


def verify_pins():
    here = Path(__file__).resolve().parent
    for name, expected in PINNED_FILES.items():
        if sha256((here / name).read_bytes()).hexdigest() != expected:
            raise RuntimeError(f"Reviewed source hash changed for {name}")


def table_grants(tables):
    base = _matrix(tables)
    excluded = {"cv2_campus_membership", "cv2_proposal_receipt"}
    runtime = {name: rights for name, rights in base["runtime"].items()
               if not name.startswith(("cv2_", "campus_"))}
    runtime.update({name: {"SELECT"} for name in tables if name.startswith("colleges_")})
    runtime.update({
        "cv2_correction_report": {"INSERT"}, "cms_deliveryoutboxevent": {"INSERT"},
        "cms_editorialauditlog": {"SELECT", "INSERT"}, "campus_institutiondemolead": {"INSERT"},
    })
    prepare = {name: {"SELECT"} for name in tables - excluded
               if name.startswith(("cv2_", "cms_v2_", "colleges_v2_"))}
    for name in ("cv2_published_release", "cv2_public_college", "cv2_public_offering", "cv2_public_fee",
                 "cv2_public_reference", "cv2_projection_watermark"):
        prepare[name].add("INSERT")
    prepare.update({name: {"SELECT"} for name in ("cms_deliveryoutboxevent", "colleges_career")})
    editor = {name: {"SELECT"} for name in STUDIO_READS | {"cv2_published_release"}}
    editor.update({name: {"SELECT", "INSERT", "DELETE"}
                   for name in ("cms_v2_proposal_target", "cms_v2_proposal_correction")})
    editor["v3a_editor_new_proposal"] = {"SELECT", "INSERT"}
    editor["v3a_editor_proposal"] = {"SELECT"}
    reviewer = {name: {"SELECT"} for name in STUDIO_READS | {"v3a_reviewer_proposal"}}
    for grants in (editor, reviewer):
        grants["cms_editorialauditlog"] = {"INSERT"}
    campus = {name: {"SELECT"} for name in AUTH | {
        "cv2_campus_membership", "campus_institution", "campus_academicbatch", "campus_campusstudent",
    }}
    campus.update({name: {"SELECT", "INSERT", "UPDATE"}
                   for name in ("campus_attendancerecord", "campus_attendancesession")})
    result = {
        "runtime": runtime, "public": {name: {"SELECT"} for name in VIEWS
                                        if name == "v3a_active_release" or name.startswith("v3a_public_")},
        "editor": editor, "reviewer": reviewer,
        "publisher": {name: rights for name, rights in base["publisher"].items() if name not in excluded},
        "prepare": prepare, "projector": dict(base["projector"]), "campus": campus,
    }
    for name in ("publisher", "projector", "prepare"):
        for table in AUTH:
            result[name].setdefault(table, set()).add("SELECT")
    if any(set(rights) - tables - VIEWS.keys() for rights in result.values()):
        raise RuntimeError("The planned grant matrix names a missing MySQL object")
    return result


COLUMN_GRANTS = {
    "editor": {"v3a_editor_proposal": EDITOR_FIELDS},
    "reviewer": {"v3a_reviewer_proposal": REVIEWER_FIELDS},
    "prepare": {
        "cms_v2_publication_outbox": {"release_id"},
        "cms_deliveryoutboxevent": {"payload"},
        "cv2_published_release": {"valid_until", "policy_versions", "selection_manifest", "selection_manifest_hash"},
    },
}
APPROVED_PREVIEW = "f46923272a4d3fc8712440d86e76773301eceb345473db9c34a0ef91cd9787f7"


def preview(cursor, schema):
    verify_pins()
    assert_local_instance(cursor)
    cursor.execute("SELECT DATABASE()")
    if schema not in (REHEARSAL_SCHEMA, SERVING_SCHEMA) or cursor.fetchone() != (schema,):
        raise RuntimeError("Grant preview requires the exact isolated pilot database")
    return table_grants(_tables(cursor, schema) | NEW_TABLES)


def grouped_preview(grants):
    for role, objects in sorted(grants.items()):
        grouped = defaultdict(list)
        for name, rights in sorted(objects.items()):
            grouped[", ".join(sorted(rights))].append(name)
        yield role, dict(sorted(grouped.items())), COLUMN_GRANTS.get(role, {})


def verify_approved_preview(grants):
    payload = [(role, groups, {name: sorted(fields) for name, fields in columns.items()})
               for role, groups, columns in grouped_preview(grants)]
    if digest(json_bytes(payload)) != APPROVED_PREVIEW:
        raise RuntimeError("The expanded pilot grant matrix differs from the approved preview")


def grant_statements(schema, grants):
    scope = identifier(schema)
    for role, objects in sorted(grants.items()):
        who = principal(role, schema == REHEARSAL_SCHEMA)
        for name, rights in sorted(objects.items()):
            yield f"GRANT {', '.join(sorted(rights))} ON {scope}.{identifier(name)} TO %s@'localhost'", who
        for name, columns in sorted(COLUMN_GRANTS.get(role, {}).items()):
            fields = ", ".join(identifier(name) for name in sorted(columns))
            yield f"GRANT UPDATE ({fields}) ON {scope}.{identifier(name)} TO %s@'localhost'", who


def verify_installed(cursor, schema, grants):
    for role, objects in grants.items():
        grantee = f"'{principal(role, schema == REHEARSAL_SCHEMA)}'@'localhost'"
        cursor.execute(
            "SELECT TABLE_NAME,PRIVILEGE_TYPE,IS_GRANTABLE FROM information_schema.TABLE_PRIVILEGES "
            "WHERE TABLE_SCHEMA=%s AND GRANTEE=%s", (schema, grantee),
        )
        expected = {(name, right, "NO") for name, rights in objects.items() for right in rights}
        if set(cursor.fetchall()) != expected:
            raise RuntimeError(f"Unexpected table grants for {role}")
        cursor.execute(
            "SELECT TABLE_NAME,COLUMN_NAME,PRIVILEGE_TYPE,IS_GRANTABLE FROM information_schema.COLUMN_PRIVILEGES "
            "WHERE TABLE_SCHEMA=%s AND GRANTEE=%s", (schema, grantee),
        )
        expected = {(name, column, "UPDATE", "NO") for name, cols in COLUMN_GRANTS.get(role, {}).items() for column in cols}
        if set(cursor.fetchall()) != expected:
            raise RuntimeError(f"Unexpected column grants for {role}")
        cursor.execute("SHOW GRANTS FOR %s@'localhost'", (principal(role, schema == REHEARSAL_SCHEMA),))
        quoted = f"ON {identifier(schema)}."
        for row, in cursor.fetchall():
            if not row.startswith("GRANT USAGE ON *.* TO ") and (quoted not in row or "WITH GRANT OPTION" in row):
                raise RuntimeError(f"Unexpected database or global privileges for {role}")


def _install(schema):
    rehearsal = schema == REHEARSAL_SCHEMA
    with connect(load_vault()["admin"], schema) as db, db.cursor() as cursor:
        grants = preview(cursor, schema)
        verify_approved_preview(grants)
        cursor.execute("SELECT COUNT(*) FROM django_migrations WHERE app='core_v2' AND name='0007_application_compatibility'")
        if cursor.fetchone() != (1,) or not NEW_TABLES <= _tables(cursor, schema):
            raise RuntimeError("Apply the reviewed migration to the approved target first")
        if not rehearsal:
            for table in sorted(_tables(cursor, schema) - {"django_migrations", "django_content_type", "auth_permission"}):
                cursor.execute(f"SELECT 1 FROM {identifier(table)} LIMIT 1")
                if cursor.fetchone():
                    raise RuntimeError(f"Unexpected serving rows in {table}")
        cursor.execute("SELECT TABLE_NAME FROM information_schema.VIEWS WHERE TABLE_SCHEMA=%s", (schema,))
        if set(cursor.fetchall()) != (set() if rehearsal else {(RESEARCH_VIEW,)}):
            raise RuntimeError("Unexpected views in the pilot installation target")
        cursor.execute("SELECT TRIGGER_NAME FROM information_schema.TRIGGERS WHERE TRIGGER_SCHEMA=%s", (schema,))
        if cursor.fetchone():
            raise RuntimeError("Unexpected triggers in the pilot installation target")
        accounts = {role: {"user": principal(role, rehearsal), "password": secrets.token_urlsafe(48)} for role in grants}
        for auth in accounts.values():
            cursor.execute("SELECT 1 FROM mysql.user WHERE User=%s AND Host='localhost'", (auth["user"],))
            if cursor.fetchone():
                raise RuntimeError("A pilot account already exists")
        artifact = "rehearsal" if rehearsal else "serving"
        archive(PRIVATE / f"phase-3b0-{artifact}-principals.dpapi", json_bytes(accounts))
        for auth in accounts.values():
            cursor.execute("CREATE USER %s@'localhost' IDENTIFIED BY %s", (auth["user"], auth["password"]))
        for name, definition in VIEWS.items():
            cursor.execute(f"CREATE SQL SECURITY DEFINER VIEW {identifier(name)} AS {definition}")
        for name, definition in TRIGGERS.items():
            cursor.execute(f"CREATE TRIGGER {identifier(name)} {definition}")
        cursor.execute(
            "CREATE TRIGGER v3a_runtime_outbox BEFORE INSERT ON cms_deliveryoutboxevent FOR EACH ROW "
            "BEGIN IF SUBSTRING_INDEX(USER(),'@',1)=%s "
            "AND NEW.event_type NOT IN ('next_revalidate','webhook_dispatch') "
            "THEN SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='Use the governed publication process'; END IF; END",
            (accounts["runtime"]["user"],),
        )
        for sql, who in grant_statements(schema, grants):
            cursor.execute(sql, (who,))
        verify_installed(cursor, schema, grants)
    print(f"{schema}: exact grants verified for {len(accounts)} accounts")


def install_rehearsal():
    _install(REHEARSAL_SCHEMA)


def install_serving():
    _install(SERVING_SCHEMA)


def lock_superseded_serving_accounts():
    vault = load_vault()
    with connect(vault["admin"], SERVING_SCHEMA) as db, db.cursor() as cursor:
        grants = preview(cursor, SERVING_SCHEMA)
        verify_approved_preview(grants)
        verify_installed(cursor, SERVING_SCHEMA, grants)
        old = _serving_roles(vault)
        if set(old) != set(ROLES):
            raise RuntimeError("Superseded serving identity set changed")
        for role in ROLES:
            who = old[role]["user"]
            if who != f"pathup_v2_{role}":
                raise RuntimeError("Superseded serving identity changed")
        for who in old.values():
            cursor.execute("ALTER USER %s@'localhost' ACCOUNT LOCK", (who["user"],))
