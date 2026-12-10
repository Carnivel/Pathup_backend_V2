"""Inspect and validate the applied Phase 2A physical schema on the V2 connection."""

from collections import defaultdict
import json

from django.apps import apps
from django.conf import settings
from django.db import connection
from django.db.models import CheckConstraint, UniqueConstraint


ACADEMIC_FOREIGN_KEYS = (
    ('cv2_cycle_scheme_fk', 'cv2_counselling_cycle', 'cv2_seat_scheme', [["seat_scheme_id","id"],["authority_id","authority_id"],["scheme_code","scheme_code"]]),
    ('cv2_class_quota_fk', 'cv2_seat_class', 'cv2_quota', [["quota_id","id"],["scheme_id","scheme_id"]]),
    ('cv2_class_category_fk', 'cv2_seat_class', 'cv2_category', [["category_id","id"],["scheme_id","scheme_id"]]),
    ('cv2_class_seat_pool_fk', 'cv2_seat_class', 'cv2_seat_pool', [["seat_pool_id","id"],["scheme_id","scheme_id"]]),
    ('cv2_scope_cycle_fk', 'cv2_admission_scope', 'cv2_counselling_cycle', [["counselling_cycle_id","id"],["seat_scheme_id","seat_scheme_id"]]),
    ('cv2_scope_class_fk', 'cv2_admission_scope', 'cv2_seat_class', [["seat_class_id","id"],["seat_scheme_id","scheme_id"]]),
    ('cv2_cutoff_scope_fk', 'cv2_cutoff', 'cv2_admission_scope', [["admission_scope_id","id"],["counselling_cycle_id","counselling_cycle_id"]]),
    ('cv2_cutoff_round_fk', 'cv2_cutoff', 'cv2_counselling_round', [["round_id","id"],["counselling_cycle_id","cycle_id"]]),
    ('cv2_audience_scheme_fk', 'cv2_fee_audience', 'cv2_seat_scheme', [["seat_scheme_id","id"],["authority_id","authority_id"],["scheme_code","scheme_code"]]),
    ('cv2_audience_quota_fk', 'cv2_fee_audience', 'cv2_quota', [["quota_id","id"],["seat_scheme_id","scheme_id"]]),
)

GOVERNANCE_FOREIGN_KEYS = (
    ("cv2_version_previous_fk", "cv2_record_version", "cv2_record_version", [["previous_version_id","id"],["object_id","object_id"]]),
    ("cv2_selection_version_fk", "cv2_effective_selection", "cv2_record_version", [["version_id","id"],["object_id","object_id"]]),
    ("cv2_target_version_fk", "cms_v2_proposal_target", "cv2_record_version", [["base_version_id","id"],["object_id","object_id"]]),
    ("cv2_article_campus_version_fk", "cms_v2_article_campus", "cv2_record_version", [["version_id","id"],["campus_id","object_id"]]),
    ("cv2_article_course_version_fk", "cms_v2_article_course", "cv2_record_version", [["version_id","id"],["course_id","object_id"]]),
    ("cv2_college_version_fk", "cv2_public_college", "cv2_record_version", [["version_id","id"],["campus_id","object_id"]]),
    ("cv2_offering_version_fk", "cv2_public_offering", "cv2_record_version", [["version_id","id"],["offering_id","object_id"]]),
    ("cv2_fee_version_fk", "cv2_public_fee", "cv2_record_version", [["version_id","id"],["schedule_id","object_id"]]),
    ("cv2_fee_policy_version_fk", "cv2_public_fee", "cv2_record_version", [["policy_version_id","id"],["policy_id","object_id"]]),
    ("cv2_pub_ref_version_fk", "cv2_public_reference", "cv2_record_version", [["version_id","id"],["object_id","object_id"]]),
)

def inspect_schema():
    if settings.SETTINGS_MODULE != 'pathup_backend.settings_v2' or connection.vendor != 'mysql':
        raise RuntimeError('Phase 2A schema inspection requires the isolated V2 MySQL profile.')
    with connection.cursor() as cursor:
        cursor.execute("SELECT TABLE_NAME, ENGINE, TABLE_COLLATION FROM information_schema.TABLES "
                       "WHERE TABLE_SCHEMA=DATABASE() AND (LEFT(TABLE_NAME,4)='cv2_' OR LEFT(TABLE_NAME,7)='cms_v2_' OR LEFT(TABLE_NAME,12)='colleges_v2_') ORDER BY TABLE_NAME")
        tables = {table: {'engine': engine, 'collation': collation, 'indexes': {}, 'checks': [],
                          'check_expressions': {}, 'foreign_keys': {}}
                  for table, engine, collation in cursor.fetchall()}
        cursor.execute("SELECT TABLE_NAME, INDEX_NAME, NON_UNIQUE, COLUMN_NAME "
                       "FROM information_schema.STATISTICS WHERE TABLE_SCHEMA=DATABASE() AND (LEFT(TABLE_NAME,4)='cv2_' OR LEFT(TABLE_NAME,7)='cms_v2_' OR LEFT(TABLE_NAME,12)='colleges_v2_') "
                       "ORDER BY TABLE_NAME,INDEX_NAME,SEQ_IN_INDEX")
        for table, name, non_unique, column in cursor.fetchall():
            index = tables[table]['indexes'].setdefault(name, {'unique': not non_unique, 'columns': []})
            index['columns'].append(column)
        cursor.execute("SELECT t.TABLE_NAME, t.CONSTRAINT_NAME, c.CHECK_CLAUSE "
                       "FROM information_schema.TABLE_CONSTRAINTS t JOIN information_schema.CHECK_CONSTRAINTS c "
                       "ON c.CONSTRAINT_SCHEMA=t.CONSTRAINT_SCHEMA AND c.CONSTRAINT_NAME=t.CONSTRAINT_NAME "
                       "WHERE t.TABLE_SCHEMA=DATABASE() AND (LEFT(t.TABLE_NAME,4)='cv2_' OR LEFT(t.TABLE_NAME,7)='cms_v2_' OR LEFT(t.TABLE_NAME,12)='colleges_v2_') "
                       "AND t.CONSTRAINT_TYPE='CHECK' AND t.ENFORCED='YES' ORDER BY t.TABLE_NAME,t.CONSTRAINT_NAME")
        for table, name, clause in cursor.fetchall():
            tables[table]['checks'].append(name)
            tables[table]['check_expressions'][name] = clause
        cursor.execute(
            "SELECT k.TABLE_NAME,k.CONSTRAINT_NAME,k.COLUMN_NAME,k.REFERENCED_TABLE_NAME,"
            "k.REFERENCED_COLUMN_NAME,k.REFERENCED_TABLE_SCHEMA,r.DELETE_RULE "
            "FROM information_schema.KEY_COLUMN_USAGE k JOIN information_schema.REFERENTIAL_CONSTRAINTS r "
            "ON k.CONSTRAINT_SCHEMA=r.CONSTRAINT_SCHEMA AND k.CONSTRAINT_NAME=r.CONSTRAINT_NAME "
            "AND k.TABLE_NAME=r.TABLE_NAME WHERE k.TABLE_SCHEMA=DATABASE() AND (LEFT(k.TABLE_NAME,4)='cv2_' OR LEFT(k.TABLE_NAME,7)='cms_v2_' OR LEFT(k.TABLE_NAME,12)='colleges_v2_') "
            "AND k.REFERENCED_TABLE_NAME IS NOT NULL ORDER BY k.TABLE_NAME,k.CONSTRAINT_NAME,k.ORDINAL_POSITION"
        )
        for table, name, column, remote, remote_column, schema, rule in cursor.fetchall():
            foreign_key = tables[table]['foreign_keys'].setdefault(name, {'target': remote, 'target_schema': schema,
                                                                          'delete': rule, 'columns': []})
            foreign_key['columns'].append([column, remote_column])
        cursor.execute("SELECT TABLE_NAME,COLUMN_NAME,IS_NULLABLE,COLLATION_NAME,EXTRA "
                       "FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=DATABASE() AND (LEFT(TABLE_NAME,4)='cv2_' OR LEFT(TABLE_NAME,7)='cms_v2_' OR LEFT(TABLE_NAME,12)='colleges_v2_')")
        columns = defaultdict(dict)
        for table, column, nullable, collation, extra in cursor.fetchall():
            columns[table][column] = {'nullable': nullable == 'YES', 'collation': collation, 'extra': extra}
    return tables, columns


def verify_schema():
    tables, columns = inspect_schema()
    models = list(apps.get_app_config('core_v2').get_models())
    if set(tables) != {model._meta.db_table for model in models}:
        raise AssertionError('Installed Core V2 tables do not match the model set.')
    for model in models:
        options = model._meta
        table = tables[options.db_table]
        if table['engine'] != 'InnoDB' or table['collation'] != 'utf8mb4_0900_ai_ci':
            raise AssertionError(f'{options.db_table}: incorrect engine or table collation.')
        expected = {'PRIMARY': {'unique': True, 'columns': [options.pk.column]}}
        for constraint in (*options.indexes, *options.constraints):
            if isinstance(constraint, CheckConstraint):
                if constraint.name not in table['checks']:
                    raise AssertionError(f'{options.db_table}: missing enforced check {constraint.name}.')
            else:
                expected[constraint.name] = {'unique': isinstance(constraint, UniqueConstraint),
                                             'columns': [options.get_field(name).column for name in constraint.fields]}
        for name, definition in expected.items():
            if table['indexes'].get(name) != definition:
                raise AssertionError(f'{options.db_table}: {name} does not match the model index definition.')
        if set(columns[options.db_table]) != {field.column for field in options.local_fields}:
            raise AssertionError(f'{options.db_table}: column mismatch.')
        for field in options.local_fields:
            column = columns[options.db_table][field.column]
            if column['nullable'] != field.null:
                raise AssertionError(f'{options.db_table}.{field.column}: unexpected nullability.')
            collation = getattr(field, 'db_collation', None) or getattr(getattr(field, 'output_field', None),
                                                                      'db_collation', None)
            if collation and column['collation'] != collation:
                raise AssertionError(f'{options.db_table}.{field.column}: unexpected field collation.')
            if field.generated and column['extra'] != 'STORED GENERATED':
                raise AssertionError(f'{options.db_table}.{field.column}: expected a stored generated column.')
            if field.unique and not any(index == {'unique': True, 'columns': [field.column]}
                                        for index in table['indexes'].values()):
                raise AssertionError(f'{options.db_table}.{field.column}: missing column-level uniqueness.')
            if field.is_relation:
                expected_fk = {'target': field.remote_field.model._meta.db_table,
                               'target_schema': connection.settings_dict['NAME'],
                               'columns': [[field.column, field.target_field.column]]}
                if not any(fk['delete'] in {'NO ACTION', 'RESTRICT'} and all(fk[key] == value
                           for key, value in expected_fk.items()) for fk in table['foreign_keys'].values()):
                    raise AssertionError(f'{options.db_table}.{field.column}: missing protected local FK.')
    for name, child, parent, pairs in ACADEMIC_FOREIGN_KEYS + GOVERNANCE_FOREIGN_KEYS:
        actual = tables[child]['foreign_keys'].get(name)
        if (actual is None or actual['target'] != parent or actual['columns'] != pairs
                or actual['target_schema'] != connection.settings_dict['NAME']
                or actual['delete'] not in {'NO ACTION', 'RESTRICT'}):
            raise AssertionError(f'{child}: missing or incompatible composite foreign key {name}.')
    return tables


def report():
    tables = verify_schema()
    print(json.dumps(tables, indent=2))
