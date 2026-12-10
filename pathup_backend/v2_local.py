"""Windows-local backup, restore rehearsal and V2 provisioning. No legacy writes."""

import argparse
import ast
import ctypes
from ctypes import wintypes
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys

import pymysql

from v2_test_targets import PHASE_2A_TEST_NAMES, PHASE_2B_TEST_NAMES, PHASE_2C_TEST_NAMES, PHASE_3A_TEST_NAMES, TEST_NAMES


HERE = Path(__file__).resolve().parent
PRIVATE = HERE.parents[1] / '.pathup-v2-local'
LEGACY = 'pathup_db'
V2 = 'pathup_db_v2'
LEGACY_PORT = 3306
PORT = 13306
HOST = '127.0.0.1'
RESTORE_NAME = re.compile(r'pathup_db_v2_restore_[0-9]{14}')
IDENTIFIER = re.compile(r'[a-zA-Z_][a-zA-Z_0-9]*')


def identifier(value):
    if not IDENTIFIER.fullmatch(value):
        raise ValueError('Unexpected MySQL identifier')
    return f'`{value}`'


def legacy_credentials():
    """Read the local settings literal without loading Django or its environment."""
    tree = ast.parse((HERE / 'pathup_backend/settings.py').read_text(encoding='utf-8'))
    assignment = next(
        row for row in tree.body if isinstance(row, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == 'DATABASES' for target in row.targets)
    )
    cfg = ast.literal_eval(assignment.value)['default']
    if cfg['NAME'] != LEGACY or cfg['HOST'] not in ('localhost', HOST):
        raise ValueError('Legacy database identity does not match the local allowlist')
    return {'user': cfg['USER'], 'password': cfg['PASSWORD']}


def connect(credentials, database=None, *, port=PORT):
    return pymysql.connect(
        host=HOST, port=port, database=database, charset='utf8mb4',
        connect_timeout=5, read_timeout=90, autocommit=True, **credentials,
    )


class DataBlob(ctypes.Structure):
    _fields_ = [('length', wintypes.DWORD), ('data', ctypes.POINTER(ctypes.c_ubyte))]


def windows_protect(data, *, decrypt=False):
    """Use Windows user-scoped DPAPI, without a plaintext file or interactive prompt."""
    source = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
    incoming = DataBlob(len(data), source)
    outgoing = DataBlob()
    crypt32 = ctypes.WinDLL('crypt32', use_last_error=True)
    operation = crypt32.CryptUnprotectData if decrypt else crypt32.CryptProtectData
    if not operation(ctypes.byref(incoming), None, None, None, None, 1, ctypes.byref(outgoing)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(outgoing.data, outgoing.length)
    finally:
        local_free = ctypes.WinDLL('kernel32', use_last_error=True).LocalFree
        local_free.argtypes = [wintypes.HLOCAL]
        local_free.restype = wintypes.HLOCAL
        local_free(ctypes.cast(outgoing.data, wintypes.HLOCAL))


def digest(data):
    return hashlib.sha256(data).hexdigest()


def json_bytes(data):
    return json.dumps(data, sort_keys=True, ensure_ascii=False, default=str).encode('utf-8')


def archive(path, data):
    with path.open('xb') as handle:
        handle.write(windows_protect(data))


def mysql_command(command, credentials, arguments, *, stdin=None, port=PORT):
    executable = shutil.which(command)
    if executable is None:
        raise RuntimeError(f'{command} executable is unavailable')
    # The password is visible only to the child and goes neither on disk nor on its command line.
    environment = dict(os.environ, MYSQL_PWD=credentials['password'])
    result = subprocess.run(
        [executable, '--no-defaults', '--protocol=TCP', f'--host={HOST}', f'--port={port}',
         f"--user={credentials['user']}", *arguments],
        input=stdin, capture_output=True, check=False, timeout=180, env=environment,
    )
    if result.returncode:
        codes = re.findall(rb'(?i)(?:error|got error)\s*:?\s*([0-9]{3,5})', result.stderr)
        code = codes[0].decode() if codes else 'unavailable'
        raise RuntimeError(f'{command} failed, exit {result.returncode}, MySQL error {code}')
    return result.stdout


def inventory(credentials, database, *, port=PORT):
    """Capture schema, migration names, and row-level parity digests without returning row values."""
    with connect(credentials, database, port=port) as connection, connection.cursor() as cursor:
        cursor.execute('SELECT DATABASE(), VERSION()')
        schema, version = cursor.fetchone()
        if schema != database:
            raise RuntimeError('MySQL selected an unexpected database')
        cursor.execute('SET SESSION TRANSACTION ISOLATION LEVEL REPEATABLE READ')
        cursor.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY')
        cursor.execute('SHOW FULL TABLES')
        tables = cursor.fetchall()
        if not tables or any(kind != 'BASE TABLE' for _, kind in tables):
            raise RuntimeError('Backup rehearsal expects a nonempty schema of base tables')
        cursor.execute(
            'SELECT COUNT(*) FROM information_schema.KEY_COLUMN_USAGE '
            'WHERE TABLE_SCHEMA = %s AND REFERENCED_TABLE_SCHEMA <> %s', (database, database),
        )
        if cursor.fetchone()[0]:
            raise RuntimeError('Backup contains a reference to another schema')
        for query in (
            'SELECT COUNT(*) FROM information_schema.TRIGGERS WHERE TRIGGER_SCHEMA = %s',
            'SELECT COUNT(*) FROM information_schema.ROUTINES WHERE ROUTINE_SCHEMA = %s',
            'SELECT COUNT(*) FROM information_schema.EVENTS WHERE EVENT_SCHEMA = %s',
        ):
            cursor.execute(query, (database,))
            if cursor.fetchone()[0]:
                raise RuntimeError('Stored schema objects require a separate restore review')
        schema_ddl = {}
        fingerprints = {}
        for table, _ in tables:
            name = identifier(table)
            cursor.execute(f'SHOW CREATE TABLE {name}')
            schema_ddl[table] = cursor.fetchone()[1]
            with connection.cursor(pymysql.cursors.SSCursor) as rows:
                rows.execute(f'SELECT * FROM {name}')
                hashes = sorted(digest(json_bytes(row)) for row in rows)
            fingerprints[table] = {'rows': len(hashes), 'sha256': digest(''.join(hashes).encode())}
        cursor.execute('SELECT app, name, applied FROM django_migrations ORDER BY id')
        migrations = cursor.fetchall()
        connection.rollback()
    return {'server_version': version, 'schema': schema_ddl, 'tables': fingerprints,
            'migrations': migrations}


def create_schema(cursor, database):
    if database not in (V2, *TEST_NAMES) and not RESTORE_NAME.fullmatch(database):
        raise ValueError('Schema creation outside the V2 allowlist')
    cursor.execute(
        f'CREATE DATABASE {identifier(database)} CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci'
    )


def backup_and_restore():
    credentials = legacy_credentials()
    admin = load_vault()['admin']
    with connect(admin) as connection, connection.cursor() as cursor:
        assert_local_instance(cursor)
    stamp = datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')
    folder = PRIVATE / f'backup-{stamp}'
    folder.mkdir(parents=True, exist_ok=False)
    before = inventory(credentials, LEGACY, port=LEGACY_PORT)
    sql = mysql_command('mysqldump', credentials, [
        '--default-character-set=utf8mb4', '--single-transaction', '--skip-lock-tables',
        '--skip-add-locks', '--skip-add-drop-table', '--no-tablespaces', '--skip-triggers',
        '--set-gtid-purged=OFF', '--hex-blob', LEGACY,
    ], port=LEGACY_PORT)
    if not sql or not re.search(rb'(?m)^-- Dump completed', sql):
        raise RuntimeError('mysqldump output is incomplete')
    archive(folder / 'legacy.sql.dpapi', sql)
    archive(folder / 'legacy-inventory.json.dpapi', json_bytes(before))
    ciphertext_sha256 = digest((folder / 'legacy.sql.dpapi').read_bytes())
    plaintext_sha256 = digest(sql)
    manifest = {
        'backup_utc': stamp, 'source': LEGACY, 'server_version': before['server_version'],
        'dump_sha256': plaintext_sha256, 'encrypted_dump_sha256': ciphertext_sha256, 'dump_bytes': len(sql),
        'table_counts': {name: record['rows'] for name, record in before['tables'].items()},
        'migration_names': [(app, name) for app, name, _ in before['migrations']],
    }
    (folder / 'capture-manifest.json').write_bytes(json_bytes(manifest))
    after = inventory(credentials, LEGACY, port=LEGACY_PORT)
    if before != after:
        raise RuntimeError('Source changed during capture. Backup kept for review.')
    restore_name = f'pathup_db_v2_restore_{stamp}'
    with connect(admin) as connection, connection.cursor() as cursor:
        assert_local_instance(cursor)
        create_schema(cursor, restore_name)
    restored_sql = windows_protect((folder / 'legacy.sql.dpapi').read_bytes(), decrypt=True)
    if digest(restored_sql) != plaintext_sha256:
        raise RuntimeError('Backup integrity mismatch')
    if re.search(rb'(?im)^(?:USE\s|DROP\s|CREATE\s+DATABASE\s|ALTER\s+DATABASE\s)', restored_sql):
        raise RuntimeError('Restore input contains an unexpected top-level statement')
    mysql_command('mysql', admin, ['--binary-mode', f'--database={restore_name}'], stdin=restored_sql)
    restored = inventory(admin, restore_name)
    if before != restored:
        raise RuntimeError('Restore parity failed')
    manifest.update(restored_to=restore_name, source_and_restore_parity=True)
    (folder / 'manifest.json').write_bytes(json_bytes(manifest))
    print(json.dumps({**manifest, 'table_counts': len(before['tables']),
                      'migration_names': len(before['migrations']),
                      'rows': sum(record['rows'] for record in before['tables'].values())}))


VAULT = PRIVATE / 'local-settings.json.dpapi'
INSTANCE = PRIVATE / 'mysql'


def load_vault():
    return json.loads(windows_protect(VAULT.read_bytes(), decrypt=True))


def restrict_directory(folder):
    whoami = subprocess.run(['whoami', '/user', '/fo', 'csv', '/nh'], check=True, capture_output=True)
    sid = re.search(rb'S-1-[0-9-]+', whoami.stdout)
    if not sid:
        raise RuntimeError('Windows user identity unavailable')
    subprocess.run(
        ['icacls', str(folder), '/inheritance:r', '/grant:r', f'*{sid[0].decode()}:(OI)(CI)F',
         '*S-1-5-18:(OI)(CI)F'], check=True, capture_output=True,
    )


def mysql_server_args():
    executable = shutil.which('mysqld')
    if executable is None:
        raise RuntimeError('mysqld executable is unavailable')
    return [executable, '--no-defaults', f'--basedir={Path(executable).parent.parent}',
            f'--datadir={INSTANCE / "data"}', f'--log-error={INSTANCE / "server.log"}']


def assert_local_instance(cursor):
    cursor.execute('SELECT @@port, @@datadir, @@character_set_server, @@default_storage_engine, @@sql_mode')
    port, data, charset, engine, sql_mode = cursor.fetchone()
    if (port != PORT or Path(data).resolve() != (INSTANCE / 'data').resolve()
            or charset != 'utf8mb4' or engine != 'InnoDB' or 'STRICT_ALL_TABLES' not in sql_mode):
        raise RuntimeError('MySQL server identity or strict settings differ from the V2 instance')


def _mysql_datadir_pids(datadir):
    """Return PIDs of running mysqld processes targeting the isolated V2 data directory."""
    target = str(datadir.resolve()).lower()
    command = (
        "Get-CimInstance Win32_Process -Filter \"Name='mysqld.exe'\" -ErrorAction SilentlyContinue | "
        "ForEach-Object { \"$($_.ProcessId)|$($_.CommandLine)\" }"
    )
    output = subprocess.check_output(['powershell.exe', '-NoProfile', '-Command', command], text=True)
    pids = []
    for line in output.splitlines():
        if '|' not in line:
            continue
        pid_str, cmdline = line.split('|', 1)
        if target in cmdline.lower() and pid_str.strip().isdigit():
            pids.append(int(pid_str.strip()))
    return pids


def _pid_running(pid):
    command = f"if (Get-Process -Id {int(pid)} -ErrorAction SilentlyContinue) {{ '1' }} else {{ '0' }}"
    out = subprocess.check_output(['powershell.exe', '-NoProfile', '-Command', command], text=True).strip()
    return out == '1'


def wait_for_mysql(credentials, process=None, *, watch_pids=None):
    import time

    for _ in range(90):
        if process is not None and process.poll() is not None:
            raise RuntimeError('V2 MySQL exited during startup. Inspect its restricted log.')
        if watch_pids and not any(_pid_running(pid) for pid in watch_pids):
            raise RuntimeError('V2 MySQL exited during startup. Inspect its restricted log.')
        try:
            with connect(credentials) as connection, connection.cursor() as cursor:
                assert_local_instance(cursor)
                return
        except pymysql.MySQLError:
            time.sleep(0.5)
    raise RuntimeError('V2 MySQL did not become ready')


def start_instance(credentials, init_file=None):
    import msvcrt

    PRIVATE.mkdir(parents=True, exist_ok=True)
    lock_path = PRIVATE / 'mysql-v2-start.lock'
    with lock_path.open('a+b') as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            raise RuntimeError('Another V2 MySQL startup is already in progress') from None
        try:
            existing_pids = _mysql_datadir_pids(INSTANCE / 'data')
            if existing_pids:
                if init_file is not None:
                    raise RuntimeError('Cannot run init-file while V2 MySQL is already running')
                wait_for_mysql(credentials, watch_pids=existing_pids)
                return
            args = [*mysql_server_args(), f'--bind-address={HOST}', f'--port={PORT}', '--mysqlx=OFF',
                    '--default-storage-engine=InnoDB', '--character-set-server=utf8mb4',
                    '--collation-server=utf8mb4_0900_ai_ci', '--sql-mode=STRICT_ALL_TABLES,NO_ENGINE_SUBSTITUTION',
                    '--skip-log-bin', f'--pid-file={INSTANCE / "server.pid"}']
            if init_file is not None:
                args.append(f'--init-file={init_file}')
            process = subprocess.Popen(
                args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP,
            )
            wait_for_mysql(credentials, process)
        finally:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


def provision_instance():
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        listener.bind((HOST, PORT))
    if VAULT.exists() or INSTANCE.exists():
        raise RuntimeError('Existing V2 instance or vault found. Use start, or inspect partial provisioning.')
    PRIVATE.mkdir(parents=True, exist_ok=True)
    INSTANCE.mkdir()
    restrict_directory(INSTANCE)
    users = {role: {'user': username, 'password': secrets.token_urlsafe(40)} for role, username in
             [('admin', 'root'), ('migration', 'pathup_v2_migrate'), ('runtime', 'pathup_v2_runtime'),
              ('test', 'pathup_v2_test')]}
    vault = {**users, 'django_key': secrets.token_urlsafe(64)}
    archive(VAULT, json_bytes(vault))
    completed = subprocess.run([*mysql_server_args(), '--initialize-insecure'], capture_output=True,
                               check=False, timeout=180)
    if completed.returncode:
        raise RuntimeError('MySQL initialization failed. Inspect the restricted V2 server log.')
    init_file = INSTANCE / 'first-start.sql'
    try:
        with init_file.open('x', encoding='ascii') as handle:
            handle.write(f"ALTER USER 'root'@'localhost' IDENTIFIED BY '{users['admin']['password']}';\n")
        start_instance(users['admin'], init_file)
    finally:
        init_file.unlink(missing_ok=True)
    with connect(users['admin']) as connection, connection.cursor() as cursor:
        assert_local_instance(cursor)
        for database in (V2, *TEST_NAMES):
            create_schema(cursor, database)
        cursor.execute('SELECT @@partial_revokes')
        partial_revokes = cursor.fetchone()[0]
        grants = {
            'migration': ('SELECT, INSERT, UPDATE, DELETE, CREATE, ALTER, DROP, INDEX, REFERENCES', (V2,)),
            'runtime': ('SELECT, INSERT, UPDATE, DELETE', (V2,)),
            'test': ('SELECT, INSERT, UPDATE, DELETE, CREATE, ALTER, DROP, INDEX, REFERENCES', TEST_NAMES),
        }
        for role, (rights, databases) in grants.items():
            user, password = users[role]['user'], users[role]['password']
            cursor.execute("CREATE USER %s@'localhost' IDENTIFIED BY %s", (user, password))
            for database in databases:
                scope = database if partial_revokes else database.replace('_', r'\_')
                cursor.execute(f"GRANT {rights} ON `{scope}`.* TO %s@'localhost'", (user,))
    print(f'V2 MySQL provisioned on {HOST}:{PORT}. Runtime, migration and test users created.')


def verify_isolation():
    vault = load_vault()
    from v2_governance_grants import SERVING_VAULT, verify_serving
    if SERVING_VAULT.exists():
        verify_serving()
    for role, databases, can_migrate in [
        ('runtime', (V2,), False), ('migration', (V2,), True), ('test', TEST_NAMES, True),
    ]:
        if role == 'runtime' and SERVING_VAULT.exists():
            continue
        with connect(vault[role], databases[0]) as connection, connection.cursor() as cursor:
            assert_local_instance(cursor)
            cursor.execute('SHOW GRANTS')
            grants = [row[0] for row in cursor.fetchall()]
            grants_by_database = {}
            for grant in grants:
                if grant.startswith('GRANT USAGE ON *.* TO '):
                    continue
                result = re.match(r'^GRANT ([A-Z, ]+) ON `([^`]+)`\.\* TO ', grant)
                if result is None or 'WITH GRANT OPTION' in grant:
                    raise RuntimeError(f'Unexpected MySQL grant for {role}')
                rights, name = result.groups()
                grants_by_database[name.replace(r'\_', '_')] = set(rights.split(', '))
            expected = {'SELECT', 'INSERT', 'UPDATE', 'DELETE'}
            if can_migrate:
                expected |= {'CREATE', 'ALTER', 'DROP', 'INDEX', 'REFERENCES'}
            if grants_by_database != dict.fromkeys(databases, expected):
                raise RuntimeError(f'Unexpected MySQL privilege scope for {role}')
            cursor.execute('SELECT SCHEMA_NAME FROM information_schema.SCHEMATA WHERE SCHEMA_NAME = %s', (LEGACY,))
            if cursor.fetchone():
                raise RuntimeError('A V2 principal can see the legacy schema')
            print(f'{role}: exact schema scope verified ({", ".join(databases)})')


def provision_test_schemas(databases):
    vault = load_vault()
    with connect(vault['admin']) as connection, connection.cursor() as cursor:
        assert_local_instance(cursor)
        cursor.execute('SELECT @@partial_revokes')
        partial_revokes = cursor.fetchone()[0]
        for database in databases:
            cursor.execute('SELECT SCHEMA_NAME FROM information_schema.SCHEMATA WHERE SCHEMA_NAME = %s', (database,))
            if not cursor.fetchone():
                create_schema(cursor, database)
            scope = database if partial_revokes else database.replace('_', r'\_')
            cursor.execute(
                f'GRANT SELECT, INSERT, UPDATE, DELETE, CREATE, ALTER, DROP, INDEX, REFERENCES '
                f'ON `{scope}`.* TO %s@\'localhost\'', (vault['test']['user'],),
            )
    print('Disposable test schemas provisioned on the isolated instance.')


def checkpoint_serving_v2():
    vault = load_vault()
    with connect(vault['admin'], V2) as connection, connection.cursor() as cursor:
        assert_local_instance(cursor)
    baseline = inventory(vault['migration'], V2, port=PORT)
    if any(name.startswith(('cv2_', 'cms_v2_', 'colleges_v2_')) and entry['rows']
           for name, entry in baseline['tables'].items()):
        raise RuntimeError('The Phase 2C serving checkpoint expects an empty catalog')
    sql = mysql_command('mysqldump', vault['migration'], [
        '--default-character-set=utf8mb4', '--single-transaction', '--skip-lock-tables',
        '--skip-add-locks', '--skip-add-drop-table', '--no-tablespaces', '--skip-triggers',
        '--set-gtid-purged=OFF', '--hex-blob', V2,
    ], port=PORT)
    if not sql or not re.search(rb'(?m)^-- Dump completed', sql):
        raise RuntimeError('The isolated V2 checkpoint is incomplete')
    stamp = datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')
    backup = PRIVATE / f'phase-2c-v2-before-{stamp}.sql.dpapi'
    archive(backup, sql)
    archive(PRIVATE / f'phase-2c-v2-before-{stamp}.json.dpapi', json_bytes(baseline))
    print(f'{V2} recovery dump saved as {backup.name}, SHA-256 {digest(backup.read_bytes())}.')


def drift_profile(restore_name):
    if not RESTORE_NAME.fullmatch(restore_name):
        raise ValueError('Drift profiling requires the isolated restore schema')
    with connect(load_vault()['admin'], restore_name) as connection, connection.cursor() as cursor:
        assert_local_instance(cursor)
        cursor.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY')
        cursor.execute(
            'SELECT c.TABLE_NAME, c.COLUMN_NAME, c.COLUMN_TYPE, c.DATA_TYPE '
            'FROM information_schema.COLUMNS c LEFT JOIN information_schema.COLUMNS b '
            'ON b.TABLE_SCHEMA = %s AND b.TABLE_NAME = c.TABLE_NAME AND b.COLUMN_NAME = c.COLUMN_NAME '
            'WHERE c.TABLE_SCHEMA = %s AND c.TABLE_NAME IN (%s,%s,%s) AND b.COLUMN_NAME IS NULL '
            'ORDER BY c.TABLE_NAME,c.ORDINAL_POSITION',
            (TEST_NAMES[0], restore_name, 'colleges_course', 'colleges_career', 'colleges_entranceexam'),
        )
        columns = cursor.fetchall()
        if len(columns) != 39:
            raise RuntimeError('Expected 39 drift columns after the disposable baseline is migrated')
        for table, column, column_type, data_type in columns:
            table_name, field = identifier(table), identifier(column)
            populated = f'{field} IS NOT NULL'
            if data_type == 'json':
                populated = f"{populated} AND JSON_TYPE({field}) <> 'NULL' AND JSON_LENGTH({field}) > 0"
            if data_type in {'varchar', 'text', 'longtext'}:
                populated = f'{populated} AND CHAR_LENGTH(TRIM({field})) > 0'
            cursor.execute(f'SELECT COUNT(*), COUNT({field}), COALESCE(SUM({populated}),0) FROM {table_name}')
            print(table, column, column_type, *cursor.fetchone(), sep='\t')
        connection.rollback()


def verify_source(backup_id):
    if not re.fullmatch(r'[0-9]{14}', backup_id):
        raise ValueError('Expected backup timestamp YYYYMMDDHHMMSS')
    path = PRIVATE / f'backup-{backup_id}' / 'legacy-inventory.json.dpapi'
    captured = windows_protect(path.read_bytes(), decrypt=True)
    current = inventory(legacy_credentials(), LEGACY, port=LEGACY_PORT)
    if digest(captured) != digest(json_bytes(current)):
        raise RuntimeError('Source differs from the captured schema or row fingerprints')
    print('Legacy schema, row fingerprints and migration history still match the verified backup.')


REDIS_PORT = 16379
TEST_REDIS_PORT = 16380
REDIS_ROOT = PRIVATE / 'redis'
REDIS_VAULT = PRIVATE / 'redis-password.dpapi'
MEILI_PORT = 17700
MEILI_ROOT = PRIVATE / 'meili'
MEILI_VAULT = PRIVATE / 'meili-key.dpapi'
MEILI_RELEASE = '1.58.0'
MEILI_SHA256 = '9199197db4a260ca079296de89364a1e2e725703dcefc44340c36f62d3bcf8fe'


def launch_redis(port, directory, password, *, restrict=True):
    import socket
    import time

    import redis

    default_executable = Path(os.environ.get('ProgramFiles', 'C:/Program Files')) / 'Memurai/memurai.exe'
    executable = shutil.which('memurai') or default_executable
    if not Path(executable).is_file():
        raise RuntimeError('Memurai executable is unavailable')
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        listener.bind((HOST, port))
    directory.mkdir(exist_ok=True)
    if restrict:
        restrict_directory(directory)
    config = directory / 'start.conf'
    process = None
    try:
        with config.open('x', encoding='ascii') as handle:
            handle.write(f'bind {HOST}\nport {port}\nprotected-mode yes\n'
                         f'requirepass {password}\nsave ""\nappendonly no\ndatabases 16\n')
        process = subprocess.Popen(
            [str(executable), str(config)], cwd=directory, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP,
        )
        client = redis.Redis(host=HOST, port=port, password=password, socket_connect_timeout=1)
        for _ in range(20):
            if process.poll() is not None:
                raise RuntimeError('V2 Memurai exited during startup')
            try:
                if client.ping():
                    unauthenticated = redis.Redis(host=HOST, port=port, socket_timeout=1)
                    try:
                        unauthenticated.ping()
                    except redis.AuthenticationError:
                        return process
                    raise RuntimeError('V2 Memurai accepted anonymous access')
            except redis.ConnectionError:
                time.sleep(0.5)
        raise RuntimeError('V2 Memurai did not become ready')
    except BaseException:
        if process is not None and process.poll() is None:
            process.terminate()
        raise
    finally:
        config.unlink(missing_ok=True)


def start_redis():
    if not REDIS_VAULT.exists():
        archive(REDIS_VAULT, secrets.token_urlsafe(40).encode('ascii'))
    password = windows_protect(REDIS_VAULT.read_bytes(), decrypt=True).decode('ascii')
    launch_redis(REDIS_PORT, REDIS_ROOT, password)
    print('Dedicated V2 Memurai accepted authenticated PING and refused anonymous access.')


def launch_meili(port, directory, key, *, restrict=True):
    import socket
    import time

    import requests

    executable = PRIVATE / f'meilisearch-verified-v{MEILI_RELEASE}.exe'
    if not executable.is_file():
        raise RuntimeError('Place the checksum-verified Windows release in the private V2 folder')
    with executable.open('rb') as handle:
        if hashlib.file_digest(handle, 'sha256').hexdigest() != MEILI_SHA256:
            raise RuntimeError('Meilisearch release does not match the pinned SHA-256')
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        listener.bind((HOST, port))
    directory.mkdir(exist_ok=True)
    if restrict:
        restrict_directory(directory)
    host = f'{HOST}:{port}'
    url = f'http://{host}'
    environment = dict(os.environ, MEILI_MASTER_KEY=key)
    process = subprocess.Popen(
        [str(executable), '--env', 'production', '--no-analytics', '--http-addr', host,
         '--db-path', str(directory / 'data.ms')], cwd=directory,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        env=environment, creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP,
    )
    try:
        for _ in range(50):
            if process.poll() is not None:
                raise RuntimeError('V2 Meilisearch exited during startup')
            try:
                if requests.get(f'{url}/health', timeout=1).ok:
                    return process, url
            except requests.ConnectionError:
                time.sleep(0.5)
        raise RuntimeError('V2 Meilisearch did not become ready')
    except BaseException:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=5)
        raise


def start_meili():
    import meilisearch
    import requests

    if not MEILI_VAULT.exists():
        archive(MEILI_VAULT, secrets.token_urlsafe(48).encode('ascii'))
    key = windows_protect(MEILI_VAULT.read_bytes(), decrypt=True).decode('ascii')
    _, url = launch_meili(MEILI_PORT, MEILI_ROOT, key)
    client = meilisearch.Client(url, key, timeout=5)
    index_name = 'pathup_v2_colleges'
    try:
        index = client.get_index(index_name)
    except meilisearch.errors.MeilisearchApiError as error:
        if error.code != 'index_not_found':
            raise RuntimeError('Meilisearch index lookup failed') from None
        task = client.create_index(index_name, {'primaryKey': 'id'})
        status = client.wait_for_task(task.task_uid, timeout_in_ms=20000)
        if status.status != 'succeeded':
            raise RuntimeError('Meilisearch did not create the V2 index')
        index = client.get_index(index_name)
    if index.primary_key != 'id' or not index.get_stats().number_of_documents == 0:
        raise RuntimeError('Found unexpected data in the V2 foundation index')
    if requests.get(f'{url}/indexes/{index_name}', timeout=5).status_code != 401:
        raise RuntimeError('Meilisearch does not enforce the V2 key')
    print(f'Meilisearch v{MEILI_RELEASE}: authenticated V2 index {index_name}, 0 documents.')


def run_django(role, arguments):
    if not arguments:
        raise ValueError('Supply a Django management command after the role')
    if role != 'test' and arguments[0] == 'test':
        raise ValueError('Tests require the isolated test principal')
    if role == 'runtime' and arguments[0] == 'migrate':
        raise ValueError('Migrations require the migration principal')
    if arguments[0] == 'test' and '--keepdb' not in arguments:
        raise ValueError('Disposable test schemas are retained with --keepdb')
    vault = load_vault()
    (PRIVATE / 'staticfiles').mkdir(exist_ok=True)
    (PRIVATE / ('media-test' if role == 'test' else 'media')).mkdir(exist_ok=True)
    credentials = vault[role]
    database = os.environ.get('PATHUP_V2_TEST_DATABASE', TEST_NAMES[0]) if role == 'test' else V2
    if role == 'test' and database not in TEST_NAMES:
        raise ValueError('Invalid V2 test database name')
    settings_module = 'pathup_backend.settings_v2'
    environment = dict(os.environ, DJANGO_SETTINGS_MODULE=settings_module,
                       PATHUP_V2_DB_NAME=database, PATHUP_V2_DB_PORT=str(PORT),
                       PATHUP_V2_DB_USER=credentials['user'], PATHUP_V2_DB_PASSWORD=credentials['password'],
                       PATHUP_V2_DJANGO_SECRET_KEY=vault['django_key'], PYTHONDONTWRITEBYTECODE='1')
    test_process = None
    test_meili = None
    bench_services = (role == 'test' and database == 'test_pathup_db_v2_phase3a_bench'
                      and arguments[0] == 'shell' and os.environ.get('PATHUP_PHASE3A_BENCH_SERVICES') == '1')
    if role == 'test' and (arguments[0] == 'test' or bench_services):
        password = secrets.token_urlsafe(40)
        test_process = launch_redis(TEST_REDIS_PORT, PRIVATE / 'redis-test', password)
        for variable, number in zip(('CACHE', 'BROKER', 'RESULTS'), (11, 12, 13)):
            environment[f'PATHUP_V2_REDIS_{variable}_URL'] = f'redis://:{password}@{HOST}:{TEST_REDIS_PORT}/{number}'
    elif role != 'test' and REDIS_VAULT.exists():
        password = windows_protect(REDIS_VAULT.read_bytes(), decrypt=True).decode('ascii')
        for variable, number in zip(('CACHE', 'BROKER', 'RESULTS'), (8, 9, 10)):
            environment[f'PATHUP_V2_REDIS_{variable}_URL'] = f'redis://:{password}@{HOST}:{REDIS_PORT}/{number}'
    if role != 'test' and MEILI_VAULT.exists():
        environment['PATHUP_V2_MEILI_KEY'] = windows_protect(MEILI_VAULT.read_bytes(), decrypt=True).decode('ascii')
    try:
        if test_process is not None and (os.environ.get('PATHUP_PHASE2C_TEST_SERVICES') == '1' or bench_services):
            key = secrets.token_urlsafe(48)
            directory = PRIVATE / f'phase-2c-meili-test-{secrets.token_hex(6)}'
            test_meili, url = launch_meili(MEILI_PORT + 1, directory, key)
            environment['PATHUP_V2_MEILI_KEY'] = key
            environment['PATHUP_V2_MEILI_URL'] = url
        if any(argument.startswith('--settings') for argument in arguments):
            raise ValueError('Django settings selection is fixed for local V2 commands')
        result = subprocess.run([sys.executable, '-B', 'manage.py', *arguments], cwd=HERE, env=environment)
        return result.returncode
    finally:
        if test_meili is not None and test_meili.poll() is None:
            test_meili.terminate()
            test_meili.wait(timeout=5)
        if test_process is not None and test_process.poll() is None:
            test_process.terminate()
            test_process.wait(timeout=5)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=(
        'probe', 'init', 'start', 'start-redis', 'start-meili', 'backup-restore', 'isolation', 'drift-profile',
        'verify-source', 'smoke', 'django', 'provision-phase2a-tests', 'provision-phase2b-tests', 'provision-phase2c-tests',
        'phase2c-test-grants', 'phase2c-backup-v2', 'phase2c-apply-serving-grants', 'provision-phase3a-tests',
        'phase3a-test-boundaries',
    ))
    parser.add_argument('arguments', nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if args.action == 'probe':
        with connect(legacy_credentials(), LEGACY, port=LEGACY_PORT) as connection, connection.cursor() as cursor:
            cursor.execute('SELECT DATABASE(), VERSION()')
            print('Local source and server verified:', *cursor.fetchone())
    if args.action == 'backup-restore':
        backup_and_restore()
    if args.action == 'init':
        provision_instance()
    if args.action == 'start':
        start_instance(load_vault()['admin'])
    if args.action == 'start-redis':
        start_redis()
    if args.action == 'start-meili':
        start_meili()
    if args.action == 'isolation':
        verify_isolation()
    if args.action == 'provision-phase2a-tests':
        provision_test_schemas(PHASE_2A_TEST_NAMES)
    if args.action == 'provision-phase2b-tests':
        provision_test_schemas(PHASE_2B_TEST_NAMES)
    if args.action == 'provision-phase2c-tests':
        provision_test_schemas(PHASE_2C_TEST_NAMES)
    if args.action == 'provision-phase3a-tests':
        provision_test_schemas(PHASE_3A_TEST_NAMES)
    if args.action == 'phase3a-test-boundaries':
        from v2_phase3a_guards import verify
        verify()
    if args.action == 'phase2c-test-grants':
        from v2_governance_grants import verify
        verify()
    if args.action == 'phase2c-backup-v2':
        checkpoint_serving_v2()
    if args.action == 'phase2c-apply-serving-grants':
        from v2_governance_grants import apply_serving
        apply_serving()
    if args.action in ('drift-profile', 'verify-source'):
        if len(args.arguments) != 1:
            raise ValueError('Supply one restore schema name or backup timestamp as appropriate')
        if args.action == 'drift-profile':
            drift_profile(args.arguments[0])
        else:
            verify_source(args.arguments[0])
    if args.action == 'django':
        if len(args.arguments) < 2 or args.arguments[0] not in ('migration', 'runtime', 'test'):
            raise ValueError('Expected django ROLE COMMAND, with role migration, runtime or test')
        return run_django(args.arguments[0], args.arguments[1:])
    if args.action == 'smoke':
        return run_django('runtime', ['shell', '-c', 'from v2_checks import run; run()'])
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except pymysql.MySQLError as error:
        print(f'MySQL operation failed with error {error.args[0]}', file=sys.stderr)
        sys.exit(1)
    except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as error:
        print(f'{type(error).__name__}: {error}', file=sys.stderr)
        sys.exit(1)
