"""Compare equivalent budget queries on the isolated high-coverage synthetic workload."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone as utc
from decimal import Decimal
from hashlib import sha256
from statistics import median, quantiles
from threading import Barrier
from time import perf_counter
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.db import connection, connections
from django.db.models import Max
from django.utils import timezone

from cms.models import DataProposal

from . import academic as a, models as m
from .benchmark import FixtureLoader, _measure, load_cohort
from .benchmark_phase2b import dimensions
from .evidence import digest
from .governance import (
    CatalogPublication, PublicCollegeProjection, PublicFeeProjection, PublicOfferingProjection,
    PublishedRelease, RecordVersion,
)
from .services import require_disposable_database

SCHEMA = "test_pathup_db_v2_phase2c_bench"
AS_OF = date(2026, 12, 3)
AT = datetime(2026, 12, 3, tzinfo=utc.utc)
BATCH = 1000


def _versions(publication, rows, *, two=False):
    versions = []
    for object_id, snapshot in rows:
        version_id = object_id * 2
        if two:
            first = {**snapshot, "fixture_generation": 1}
            versions.append(RecordVersion(
                id=version_id - 1, object_id=object_id, version_no=1, publication=publication,
                effective_from=AT, action="create", schema_version=1, payload_hash=digest(first),
                typed_snapshot=first,
            ))
        versions.append(RecordVersion(
            id=version_id, object_id=object_id, version_no=2 if two else 1, publication=publication,
            previous_version_id=version_id - 1 if two else None, effective_from=AT,
            action="update" if two else "create", schema_version=1, payload_hash=digest(snapshot),
            typed_snapshot=snapshot,
        ))
    RecordVersion.objects.bulk_create(versions, batch_size=BATCH)


def _release(actor, position):
    return PublishedRelease.objects.create(
        release_key=uuid4(), commit_position=position, selection_manifest_ref="synthetic-query-workload",
        selection_manifest_hash=digest({}), policy_versions=[], created_at=timezone.now(),
        created_by=actor, selection_at=AT,
    )


def _cohort(loader, publication, location, courses, scheme, years, first, size, offering_count):
    _, campuses = load_cohort(loader, first, size, offering_count, location, courses, scheme)
    by_campus = dict(m.Campus.objects.filter(pk__in=campuses).values_list("pk", "state_id"))
    offerings = list(m.Offering.objects.filter(campus_id__in=campuses).values_list("pk", "campus_id", "course_id"))
    versions = [(key, {"kind": "offering", "campus": campus, "course": course})
                for key, campus, course in offerings]
    versions.extend((key, {"kind": "campus", "state": state}) for key, state in by_campus.items())
    for offset in range(0, len(versions), BATCH):
        _versions(publication, versions[offset:offset + BATCH], two=True)

    schedules = []
    for index, (offering, _, _) in enumerate(offerings):
        year = years[index % len(years)]
        audience = year["audiences"][(index // len(years)) % 3]
        schedules.append({
            "offering_id": offering, "academic_year_id": year["id"], "cohort_year_id": year["id"],
            "fee_audience_id": audience, "study_year_scope": "year-1", "tariff_code": "standard",
            "currency": "INR", "effective_from": date(2024, 1, 1),
        })
    ids = loader.load(a.FeeSchedule, schedules)
    loader.load(a.FeeComponent, (
        {"schedule_id": schedule_id, "component_code": code, "variant_code": "main", "billing_unit": unit,
         "cadence_count": cadence, "amount": amount, "status": "known", "required_flag": True,
         "refundable_flag": code == "deposit"}
        for index, schedule_id in enumerate(ids)
        for code, unit, cadence, amount in (
            ("tuition", "semester", 2, 9000 + index % 30000),
            ("library", "year", None, 1300),
            ("deposit", "one_time", None, 500),
        )
    ))
    for offset in range(0, len(ids), BATCH):
        _versions(publication, [(key, {"kind": "fee_schedule"}) for key in ids[offset:offset + BATCH]], two=True)
    return by_campus, offerings, list(zip(ids, schedules))


def _materialize(release, cohorts, policies):
    for campuses, offerings, schedules in cohorts:
        PublicCollegeProjection.objects.bulk_create([
            PublicCollegeProjection(release=release, campus_id=campus, state_id=state,
                                   version_id=campus * 2, payload={})
            for campus, state in campuses.items()
        ], batch_size=BATCH)
        PublicOfferingProjection.objects.bulk_create([
            PublicOfferingProjection(release=release, offering_id=offering, campus_id=campus,
                                     course_id=course, state_id=campuses[campus], version_id=offering * 2, payload={})
            for offering, campus, course in offerings
        ], batch_size=BATCH)
        for offset in range(0, len(schedules), BATCH):
            rows = []
            for index, (key, scope) in enumerate(schedules[offset:offset + BATCH], offset):
                policy = policies[(scope["academic_year_id"], scope["fee_audience_id"])]
                rows.append(PublicFeeProjection(
                    release=release, schedule_id=key, version_id=key * 2, policy_id=policy,
                    policy_version_id=policy * 2, academic_year_id=scope["academic_year_id"],
                    audience_id=scope["fee_audience_id"], cohort_year_id=scope["cohort_year_id"],
                    study_year_scope=scope["study_year_scope"], offering_id=scope["offering_id"],
                    fee_basis="annual", currency="INR", annual_amount=19300 + 2 * (index % 30000),
                ))
            PublicFeeProjection.objects.bulk_create(rows, batch_size=BATCH)


NORMALIZED = """
SELECT s.offering_id,
       SUM(CASE WHEN f.billing_unit = 'semester' THEN f.amount*f.cadence_count ELSE f.amount END) AS amount,
       s.id
FROM cv2_fee_schedule s JOIN cv2_fee_component f ON f.schedule_id=s.id
WHERE s.academic_year_id=%s AND s.fee_audience_id=%s AND s.currency=%s
  AND s.cohort_year_id=%s AND s.study_year_scope=%s
  AND s.offering_id<=%s
  AND s.effective_from <= %s AND (s.effective_to IS NULL OR s.effective_to > %s)
  AND f.required_flag AND NOT f.refundable_flag AND f.billing_unit <> 'one_time'
GROUP BY s.id, s.offering_id
HAVING COUNT(*)=COUNT(DISTINCT f.component_code)
   AND SUM(f.status NOT IN ('known','confirmed_zero') OR f.amount IS NULL
           OR f.billing_unit NOT IN ('year','semester')
           OR (f.billing_unit='semester' AND f.cadence_count IS NULL)) = 0
   AND amount <= %s
ORDER BY amount, s.offering_id, s.id LIMIT 50
"""
PROJECTED = """
SELECT offering_id, annual_amount, schedule_id
FROM cv2_public_fee
WHERE release_id=%s AND academic_year_id=%s AND audience_id=%s AND currency=%s
  AND fee_basis='annual' AND cohort_year_id=%s AND study_year_scope=%s AND annual_amount<=%s
ORDER BY annual_amount, offering_id, schedule_id LIMIT 50
"""


def _report(label, release, years, elapsed, refresh):
    year = years[0]
    grain = (year["id"], year["audiences"][0], "INR", year["id"], "year-1")
    maximum = Decimal("40000")
    upper_offering = PublicOfferingProjection.objects.filter(release=release).aggregate(
        upper=Max("offering_id"),
    )["upper"]
    readings = {
        "normalized_budget": (NORMALIZED, (*grain, upper_offering, AS_OF, AS_OF, maximum)),
        "projected_budget": (PROJECTED, (release.pk, *grain, maximum)),
    }
    with connection.cursor() as cursor:
        cursor.execute("ANALYZE TABLE cv2_fee_schedule, cv2_fee_component, cv2_public_fee, "
                       "cv2_public_offering, cv2_public_college, cv2_record_version")
        cursor.fetchall()
        fetched = []
        results = {}
        for name, (sql, params) in readings.items():
            cursor.execute(sql, params)
            fetched.append(cursor.fetchall())
            results[name] = _measure(cursor, sql, params)
            cursor.execute("EXPLAIN ANALYZE " + sql, params)
            results[name]["actual_plan"] = cursor.fetchone()[0]
        if fetched[0] != fetched[1] or not fetched[0]:
            raise RuntimeError("Budget results must be identical and nonempty.")
        curriculum = PublicOfferingProjection.objects.filter(release=release).values_list("course_id", "state_id").first()
        course, state = curriculum
        results["colleges"] = _measure(cursor, "SELECT campus_id FROM cv2_public_college WHERE release_id=%s "
                                      "AND state_id=%s ORDER BY campus_id LIMIT 50", (release.pk, state))
        results["courses"] = _measure(cursor, "SELECT offering_id FROM cv2_public_offering WHERE release_id=%s "
                                     "AND course_id=%s AND state_id=%s ORDER BY campus_id LIMIT 50",
                                     (release.pk, course, state))
        key = fetched[0][0][2]
        results["history"] = _measure(cursor, "SELECT typed_snapshot FROM cv2_record_version WHERE "
                                     "object_id=%s AND version_no=%s", (key, 1))
        cursor.execute("SET SESSION information_schema_stats_expiry=0")
        cursor.execute("SELECT SUM(DATA_LENGTH),SUM(INDEX_LENGTH) FROM information_schema.TABLES "
                       "WHERE TABLE_SCHEMA=DATABASE() AND LEFT(TABLE_NAME,4)='cv2_'")
        data, indexes = map(int, cursor.fetchone())
    print(json.dumps({
        "cohort": label, "campuses": PublicCollegeProjection.objects.filter(release=release).count(),
        "offerings": PublicOfferingProjection.objects.filter(release=release).count(),
        "fees": PublicFeeProjection.objects.filter(release=release).count(), "load_seconds": round(elapsed, 3),
        "projection_load_seconds": round(refresh, 3), "data_bytes": data, "index_bytes": indexes,
        "measurements": results, "budget_parity": True,
    }), flush=True)


def run():
    require_disposable_database()
    if connection.settings_dict["NAME"] != SCHEMA or m.CatalogObject.objects.exists():
        raise RuntimeError("Use the empty disposable Phase 2C benchmark schema.")
    loader = FixtureLoader()
    location, courses, scheme, years, _ = dimensions(loader)
    actor = get_user_model().objects.create(username="synthetic-benchmark")
    proposal = DataProposal.objects.create(target_type="core_v2", status="PUBLISHED", title="Synthetic query workload")
    now = timezone.now()
    publication = CatalogPublication.objects.create(
        proposal=proposal, idempotency_key="benchmark", payload_hash=digest({}), publisher=actor,
        approved_at=now, committed_at=now, change_reason="Synthetic SQL comparison only", commit_position=1,
    )
    policy_scopes = [(year["id"], audience) for year in years for audience in year["audiences"][:3]]
    policy_ids = loader.load(a.FeeDisplayPolicy, (
        {"scope_key": f"{year}:{audience}", "academic_year_id": year, "fee_audience_id": audience,
         "cohort_rule": "fixture", "study_year_rule": "year-1", "measurement_basis": "annual",
         "policy_version": 1, "effective_from": date(2024, 1, 1)} for year, audience in policy_scopes
    ))
    _versions(publication, [(key, {"kind": "fee_display_policy"}) for key in policy_ids])
    policies = dict(zip(policy_scopes, policy_ids))
    cohorts = []
    for label, first, size, offering_count in (("initial", 0, 400, 5000), ("stress", 400, 9600, 95000)):
        start = perf_counter()
        cohorts.append(_cohort(loader, publication, location, courses, scheme, years, first, size, offering_count))
        elapsed = perf_counter() - start
        release = _release(actor, len(cohorts))
        start = perf_counter()
        _materialize(release, cohorts, policies)
        _report(label, release, years, elapsed, perf_counter() - start)


def run_workflow():
    """Measure the governed path on a small disposable catalog with real evidence."""
    from cms.models import DeliveryOutboxEvent
    from .delivery import deliver
    from .releases import rebuild
    from .test_phase2c import GovernanceFixture

    require_disposable_database()
    if (connection.settings_dict["NAME"] != "test_pathup_db_v2_phase2c_clean"
            or m.CatalogObject.objects.exists()):
        raise RuntimeError("The workflow measurements require the empty Phase 2C acceptance schema.")
    fixture = GovernanceFixture()
    fixture.setUpTestData()
    fixture.setUp()
    samples = {}

    def timed(name, fn):
        start = perf_counter()
        result = fn()
        samples.setdefault(name, []).append((perf_counter() - start) * 1000)
        return result

    def synthetic_dispatch(release, deadline):
        with connection.cursor() as cursor:
            cursor.execute("SELECT COUNT(*) FROM cv2_public_offering WHERE release_id=%s", (release.pk,))
            cursor.fetchone()

    for width in (1, 8):
        for number in range(15):
            targets = [fixture.target(fields={"code": f"bench-{width}-{number}-{i}", "title": "Synthetic Stream"})
                       for i in range(width)]
            proposal = fixture.approve(fixture.stage(*targets))
            result = timed(f"publish_{width}", lambda: fixture.publish(proposal))
            event = DeliveryOutboxEvent.objects.get(dedupe_key=f"core-v2:{result['position']}")
            outcome = timed("outbox_handler", lambda: deliver(event.pk, apply_generation=synthetic_dispatch))
            if not outcome["succeeded"]:
                raise RuntimeError("Synthetic dispatch did not complete.")
            samples.setdefault("commit_to_outbox", []).append((timezone.now() - event.created_at).total_seconds() * 1000)
    for _ in range(15):
        timed("rebuild", lambda: rebuild(fixture.publisher))
    with connection.cursor() as cursor:
        version = RecordVersion.objects.first()
        evidence = _measure(cursor, "SELECT e.locator_id FROM cv2_field_assertion a "
                            "JOIN cv2_assertion_evidence e ON e.assertion_id=a.id "
                            "WHERE a.version_id=%s AND a.field_code=%s", (version.pk, "title"))
    print(json.dumps({"cohort": "governed_micro_workload", "records": RecordVersion.objects.count(),
                      "queries": {"evidence": evidence}, "timings": {
        name: {"samples": len(values), "median_ms": round(median(values), 3),
               "p95_ms": round(quantiles(values, n=20)[18], 3)} for name, values in samples.items()
    }}), flush=True)


def run_readback():
    require_disposable_database()
    if connection.settings_dict["NAME"] != SCHEMA:
        raise RuntimeError("Use the disposable Phase 2C budget benchmark schema.")
    year = a.AcademicYear.objects.get(start_year=2024)
    audience = a.FeeAudience.objects.get(category_scope="category-0", seat_scheme__edition_code="2024")
    for label, position in (("initial", 1), ("stress", 2)):
        release = PublishedRelease.objects.get(commit_position=position)
        _report(label, release, [{"id": year.pk, "audiences": [audience.pk]}], 0, 0)


def run_contention():
    from .governance import SourceLocator
    from .publication import selected_version
    from .test_phase2c import GovernanceFixture

    require_disposable_database()
    if connection.settings_dict["NAME"] != "test_pathup_db_v2_phase2c_clean":
        raise RuntimeError("Use the disposable governed workflow benchmark schema.")
    probe = GovernanceFixture()
    actor = get_user_model().objects
    probe.editor, probe.reviewer, probe.publisher = (actor.get(username=f"phase2c-{role}")
                                                    for role in ("editor", "reviewer", "publisher"))
    probe.locator = SourceLocator.objects.get(locator_key="one")
    stream = m.Stream.objects.get(code="bench-1-0-0")
    samples = {"publication_commit": [], "publication_conflict": [], "concurrent_history": []}

    def lock_waits():
        with connection.cursor() as cursor:
            cursor.execute("SHOW GLOBAL STATUS LIKE 'Innodb_row_lock_waits'")
            return int(cursor.fetchone()[1])

    before = lock_waits()
    with ThreadPoolExecutor(max_workers=3) as pool:
        for number in range(12):
            version = RecordVersion.objects.filter(object_id=stream.pk).order_by("-version_no").first()
            key = version.typed_snapshot["object_key"]
            targets = [probe.target(key=key, action="update", base=version.pk,
                                    fields={"title": f"Synthetic contention {number}-{i}"}) for i in (1, 2)]
            proposals = [probe.approve(probe.stage(target)) for target in targets]
            barrier = Barrier(3)

            def publish(proposal):
                try:
                    barrier.wait(timeout=10)
                    started = perf_counter()
                    result = probe.publish(proposal)
                    return result["status"], (perf_counter() - started) * 1000
                finally:
                    connections.close_all()

            def read():
                try:
                    barrier.wait(timeout=10)
                    durations = []
                    for _ in range(10):
                        started = perf_counter()
                        if selected_version(stream.pk, timezone.now()) is None:
                            raise RuntimeError("The stable initial history disappeared during an update.")
                        durations.append((perf_counter() - started) * 1000)
                    return durations
                finally:
                    connections.close_all()

            writers = [pool.submit(publish, candidate) for candidate in proposals]
            reader = pool.submit(read)
            results = dict(item.result() for item in writers)
            if set(results) != {"PUBLISHED", "CONFLICT"}:
                raise RuntimeError("Expected one commit and one stale-base conflict for each sample.")
            samples["publication_commit"].append(results["PUBLISHED"])
            samples["publication_conflict"].append(results["CONFLICT"])
            samples["concurrent_history"].extend(reader.result())
    print(json.dumps({"cohort": "same_object_contention", "global_innodb_row_lock_waits_delta": lock_waits() - before,
                      "timings": {name: {"samples": len(values), "median_ms": round(median(values), 3),
                                         "p95_ms": round(quantiles(values, n=20)[18], 3)}
                                  for name, values in samples.items()}}), flush=True)


def run_evidence_scale():
    from datetime import timedelta
    from .evidence import register_document
    from .governance import AssertionEvidence, FieldAssertion, SourceLocator, SourceRegistry

    require_disposable_database()
    if connection.settings_dict["NAME"] != SCHEMA or FieldAssertion.objects.exists():
        raise RuntimeError("Use the loaded Phase 2C fee benchmark schema before its evidence load.")
    publication = CatalogPublication.objects.get(idempotency_key="benchmark")
    issuer = m.Organization.objects.get(normalized_name="synthetic authority")
    now = timezone.now()
    source = SourceRegistry.objects.create(
        publisher=issuer, source_code="scaled-synthetic-amounts", source_kind="bench_fixture",
        trust_scope={"fee_component": ["amount"]}, status="approved", rights_code="internal_only",
        review_due_at=now + timedelta(days=30),
    )
    amounts = list(a.FeeComponent.objects.filter(component_code="tuition").order_by("pk")
                   .values_list("pk", "schedule_id", "amount"))
    content = ("schedule_id,amount\n" + "".join(f"{schedule},{amount}\n" for _, schedule, amount in amounts)).encode()
    document = register_document(
        content=content, expected_sha256=sha256(content).hexdigest(), source=source,
        document_key="tuition-amounts", fetched_at=now, artifact_ref="synthetic/tuition-amounts",
        mime_type="text/csv", rights_code="internal_only",
    )
    start = perf_counter()
    for offset in range(0, len(amounts), BATCH):
        batch = amounts[offset:offset + BATCH]
        _versions(publication, [(key, {"kind": "fee_component", "fields": {"amount": str(amount)},
                                       "dependency_versions": {"schedule_id": schedule * 2}})
                                for key, schedule, amount in batch])
        SourceLocator.objects.bulk_create([
            SourceLocator(id=key, document=document, locator_key=f"tuition-schedule-{schedule}",
                          table_label="tuition-amounts", row_no=index + 2, column_no=2)
            for index, (key, schedule, _) in enumerate(batch, offset)
        ], batch_size=BATCH)
        FieldAssertion.objects.bulk_create([
            FieldAssertion(id=key, version_id=key * 2, field_code="amount", value_digest=digest(amount),
                           status="accepted", verified_by=publication.publisher, verified_at=now,
                           review_due_at=source.review_due_at, method_code="benchmark_fixture")
            for key, _, amount in batch
        ], batch_size=BATCH)
        AssertionEvidence.objects.bulk_create([
            AssertionEvidence(assertion_id=key, locator_id=key, evidence_role="supports")
            for key, _, _ in batch
        ], batch_size=BATCH)
    elapsed = perf_counter() - start
    with connection.cursor() as cursor:
        cursor.execute("ANALYZE TABLE cv2_field_assertion, cv2_assertion_evidence, cv2_source_locator, cv2_record_version")
        cursor.fetchall()
        result = _measure(cursor, "SELECT l.row_no, l.column_no, d.content_sha256, a.value_digest "
                          "FROM cv2_field_assertion a JOIN cv2_assertion_evidence e ON e.assertion_id=a.id "
                          "JOIN cv2_source_locator l ON l.id=e.locator_id JOIN cv2_source_document d ON d.id=l.document_id "
                          "WHERE a.version_id=%s AND a.field_code=%s", (amounts[-1][0] * 2, "amount"))
        cursor.execute("SET SESSION information_schema_stats_expiry=0")
        cursor.execute("SELECT SUM(DATA_LENGTH), SUM(INDEX_LENGTH) FROM information_schema.TABLES "
                       "WHERE TABLE_SCHEMA=DATABASE() AND LEFT(TABLE_NAME,4)='cv2_'")
        allocated = tuple(map(int, cursor.fetchone()))
    print(json.dumps({"cohort": "large_evidence_lookup", "locators": len(amounts), "assertions": len(amounts),
                      "load_seconds": round(elapsed, 3), "data_bytes": allocated[0], "index_bytes": allocated[1],
                      "queries": {"evidence_locators": result}}), flush=True)
