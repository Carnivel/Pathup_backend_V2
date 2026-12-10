"""Observe the disposable production-shaped run without changing MySQL configuration."""

from collections import defaultdict
from contextlib import ExitStack
import json
import os
from pathlib import Path
from statistics import median
from threading import Event, Thread
from time import perf_counter
from unittest.mock import patch

import psutil

from v2_local import assert_local_instance, connect, load_vault

from . import releases
from .benchmark_phase3a import SCHEMA, _check_scope
from .phase3a_capacity import run

METRICS = (
    "Innodb_buffer_pool_reads", "Innodb_buffer_pool_read_requests", "Innodb_buffer_pool_wait_free",
    "Innodb_buffer_pool_pages_dirty", "Innodb_data_read", "Innodb_data_written", "Innodb_os_log_written",
    "Innodb_row_lock_waits", "Innodb_row_lock_time", "Threads_connected", "Threads_running",
    "Max_used_connections", "Created_tmp_disk_tables",
)


def status(cursor):
    cursor.execute("SHOW GLOBAL STATUS WHERE Variable_name IN %s", (METRICS,))
    return {key: int(value) for key, value in cursor.fetchall()}


def statements(cursor):
    cursor.execute("SELECT DIGEST, LEFT(DIGEST_TEXT, 200), COUNT_STAR, SUM_TIMER_WAIT, SUM_LOCK_TIME, "
                   "SUM_ROWS_EXAMINED FROM performance_schema.events_statements_summary_by_digest "
                   "WHERE SCHEMA_NAME=%s AND DIGEST IS NOT NULL", (SCHEMA,))
    return {key: (sql, count, time, lock, rows) for key, sql, count, time, lock, rows in cursor.fetchall()}


def explain_active_reads():
    from .governance import PublicCollegeProjection, PublicFeeProjection, PublicationCursor

    release_id = PublicationCursor.objects.get(environment="catalog").active_release_id
    for name, query in {
        "directory": PublicCollegeProjection.objects.filter(release_id=release_id).order_by("payload__name", "campus_id")[:30],
        "scope_facets": PublicFeeProjection.objects.filter(release_id=release_id).order_by().values(
            "academic_year_id", "audience_id", "currency", "fee_basis", "study_year_scope", "cohort_year_id").distinct(),
    }.items():
        parsed = json.loads(query.explain(format="JSON"))
        if isinstance(parsed, str):
            parsed = json.loads(parsed)
        print(json.dumps({"plan": name, "detail": parsed}), flush=True)


def profile(rounds=3):
    _check_scope()
    admin = load_vault()["admin"]
    with connect(admin, SCHEMA) as database, database.cursor() as cursor:
        assert_local_instance(cursor)
        cursor.execute("SELECT DATABASE(), @@pid_file, @@innodb_buffer_pool_size, @@max_connections, @@performance_schema")
        schema, pid_file, pool_size, max_connections, performance_schema = cursor.fetchone()
        if schema != SCHEMA or not performance_schema:
            raise RuntimeError("Profiling requires the exact disposable schema and Performance Schema.")
        mysql = psutil.Process(int(Path(pid_file).read_text().strip()))
        if mysql.name().lower() not in {"mysqld.exe", "mysqld"}:
            raise RuntimeError("Unexpected database process for profiling.")
        process = psutil.Process(os.getpid())
        start = perf_counter()
        start_cpu = mysql.cpu_times()
        start_io = mysql.io_counters()
        initial = status(cursor)
        initial_statements = statements(cursor)
    samples = defaultdict(list)
    done = Event()
    observer_errors = []

    def observe():
        try:
            with connect(admin, SCHEMA) as database, database.cursor() as cursor:
                while not done.is_set():
                    for key, value in status(cursor).items():
                        samples[key].append(value)
                    samples["mysql_cpu_percent_one_core"].append(mysql.cpu_percent())
                    samples["django_rss_bytes"].append(process.memory_info().rss)
                    done.wait(1)
        except Exception as error:
            observer_errors.append(type(error).__name__)

    def measured(operation):
        def call(*args, **kwargs):
            start = perf_counter()
            try:
                return operation(*args, **kwargs)
            finally:
                print(json.dumps({"stage": operation.__name__, "ms": round((perf_counter() - start) * 1000, 2),
                                  "django_rss_bytes": process.memory_info().rss}), flush=True)
        return call

    observer = Thread(target=observe, daemon=True)
    observer.start()
    try:
        explain_active_reads()
        with ExitStack() as stack:
            for name in ("_verified_versions", "_project"):
                stack.enter_context(patch.object(releases, name, measured(getattr(releases, name))))
            run(rounds)
    finally:
        done.set()
        observer.join()
        with connect(admin, SCHEMA) as database, database.cursor() as cursor:
            final = status(cursor)
            top = []
            for key, (sql, count, timer, lock, rows) in statements(cursor).items():
                _, prev_count, prev_timer, prev_lock, prev_rows = initial_statements.get(key, ("", 0, 0, 0, 0))
                if count > prev_count:
                    top.append({"sql": sql, "calls": count - prev_count, "total_ms": (timer - prev_timer) / 10**9,
                                "lock_ms": (lock - prev_lock) / 10**9, "rows_examined": rows - prev_rows})
        final_cpu = mysql.cpu_times()
        final_io = mysql.io_counters()
        print(json.dumps({
            "profile_seconds": round(perf_counter() - start, 2), "buffer_pool_bytes": pool_size,
            "max_connections": max_connections, "mysql_cpu_seconds": final_cpu.user + final_cpu.system - start_cpu.user - start_cpu.system,
            "mysql_process_read_bytes": final_io.read_bytes - start_io.read_bytes,
            "mysql_process_written_bytes": final_io.write_bytes - start_io.write_bytes,
            "status_delta": {key: final[key] - value for key, value in initial.items()},
            "samples": {name: {"n": len(values), "median": median(values), "max": max(values)} for name, values in samples.items()},
            "observer_errors": observer_errors,
            "top_sql": sorted(top, key=lambda row: row["total_ms"], reverse=True)[:12],
        }), flush=True)
