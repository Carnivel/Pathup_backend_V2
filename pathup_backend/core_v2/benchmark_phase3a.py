"""Phase 3A publication rehearsal on a disposable production-shaped fixture."""

from datetime import date, timedelta
from concurrent.futures import ThreadPoolExecutor
from statistics import median
from time import monotonic, perf_counter

import json

from django.db import connection, connections, transaction
from django.db.models import Max
from django.utils import timezone

from cms.models import DataProposal

from .academic import FeeComponent, FeeDisplayPolicy, FeeSchedule
from .benchmark import FixtureLoader, load_cohort
from .benchmark_phase2b import dimensions
from .evidence import digest
from .governance import (AssertionEvidence, CatalogPublication, EffectiveSelection, FieldAssertion,
                         PublicationCursor, RecordVersion, VersionDependency)
from .models import Campus, CatalogObject, Offering
from .proposal import fields_for
from .publication import _normalized, _reference
from .services import TYPED_RECORDS, require_disposable_database
from .test_phase2c import GovernanceFixture

SCHEMA = "test_pathup_db_v2_phase3a_bench"
BATCH = 1000


def _check_scope():
    require_disposable_database()
    if connection.settings_dict["NAME"] != SCHEMA:
        raise RuntimeError("Use the disposable Phase 3A rehearsal schema.")


def _seed_fees(loader, years):
    catalog_keys = dict(CatalogObject.objects.values_list("pk", "public_key"))
    scopes = []
    for year in years:
        for audience in year["audiences"][:3]:
            scopes.append((year["id"], audience))
    loader.load(FeeDisplayPolicy, (
        {"scope_key": f"{year}:annual-{audience}", "academic_year_id": year, "fee_audience_id": audience,
         "cohort_rule": f"cohort:{catalog_keys[year]}", "study_year_rule": "year-1",
         "measurement_basis": "annual", "policy_version": 1, "effective_from": date(2024, 1, 1)}
        for year, audience in scopes
    ))
    offering_ids = list(Offering.objects.order_by("pk").values_list("pk", flat=True))
    schedules = loader.load(FeeSchedule, (
        {"offering_id": offering, "academic_year_id": scope[0], "cohort_year_id": scope[0],
         "fee_audience_id": scope[1], "study_year_scope": "year-1", "tariff_code": "standard",
         "currency": "INR", "effective_from": date(2024, 1, 1)}
        for i, offering in enumerate(offering_ids) for scope in [scopes[i % len(scopes)]]
    ))
    loader.load(FeeComponent, (
        {"schedule_id": key, "component_code": name, "variant_code": "main", "billing_unit": unit,
         "amount": value, "status": "known", "required_flag": name == "tuition", "refundable_flag": False}
        for index, key in enumerate(schedules)
        for name, unit, value in (("tuition", "year", 20000 + index * 4), ("registration", "one_time", 500))
    ))


def _seed_history(fixture, publication):
    catalog_keys = dict(CatalogObject.objects.values_list("pk", "public_key"))
    relationship_rows = []
    now = publication.committed_at
    for kind, model in TYPED_RECORDS.items():
        field_map = fields_for(kind)
        records = model.objects.order_by("pk").values_list("pk", *field_map)
        versions = []
        selected = []
        assertions = []
        links = []

        def flush():
            RecordVersion.objects.bulk_create(versions, batch_size=BATCH)
            EffectiveSelection.objects.bulk_create(selected, batch_size=BATCH)
            FieldAssertion.objects.bulk_create(assertions, batch_size=BATCH)
            AssertionEvidence.objects.bulk_create(links, batch_size=BATCH)
            versions.clear()
            selected.clear()
            assertions.clear()
            links.clear()

        for key, *values in records.iterator(chunk_size=1000):
            fields = {}
            parents = {}
            for name, raw in zip(field_map, values):
                field = field_map[name]
                if raw is not None and _reference(field):
                    parents[name] = int(raw) * 2
                    raw = str(catalog_keys[raw])
                fields[name] = _normalized(field, raw)
            snapshot = {"kind": kind, "object_key": str(catalog_keys[key]), "fields": fields,
                        "dependency_versions": parents}
            before, current = key * 2 - 1, key * 2
            for row_id, number, action, previous in ((before, 1, "create", None), (current, 2, "update", before)):
                versions.append(RecordVersion(id=row_id, object_id=key, version_no=number,
                                               previous_version_id=previous, publication=publication,
                                               effective_from=now - timedelta(days=1), action=action, schema_version=1,
                                               payload_hash=digest({"schema_version": 1, "action": action, "snapshot": snapshot}),
                                               typed_snapshot=snapshot))
            selected.append(EffectiveSelection(object_id=key, version_id=current, valid_from=now - timedelta(days=1),
                                               selected_by_publication=publication))
            relationship_rows.extend(VersionDependency(version_id=current, required_version_id=parent, relation_code=name)
                                     for name, parent in parents.items() if parent != current)
            for index, (name, value) in enumerate(fields.items(), 1):
                if value is None:
                    continue
                assertion_id = current * 64 + index
                assertions.append(FieldAssertion(id=assertion_id, version_id=current, field_code=name,
                                                  value_digest=digest(value), status="accepted",
                                                  verified_by=fixture.reviewer, verified_at=now,
                                                  review_due_at=fixture.source.review_due_at, method_code="synthetic_fixture"))
                links.append(AssertionEvidence(assertion_id=assertion_id, locator=fixture.locator, evidence_role="supports"))
            if len(versions) >= BATCH:
                flush()
        flush()
    VersionDependency.objects.bulk_create(relationship_rows, batch_size=BATCH)


@transaction.atomic
def seed():
    _check_scope()
    if CatalogObject.objects.exists():
        raise RuntimeError("Use an empty isolated Phase 3A benchmark schema.")
    start = perf_counter()
    fixture = GovernanceFixture()
    fixture.setUpTestData()
    fixture.setUp()
    fixture.source.trust_scope = {kind: sorted(fields_for(kind)) for kind in TYPED_RECORDS}
    fixture.source.save(update_fields=["trust_scope"])
    loader = FixtureLoader()
    loader.next_anchor = CatalogObject.objects.aggregate(last=Max("pk"))["last"] + 1
    location, courses, scheme, years, _ = dimensions(loader)
    load_cohort(loader, 0, 400, 5000, location, courses, scheme)
    _seed_fees(loader, years)
    proposal = DataProposal.objects.create(target_type="core_v2", status="PUBLISHED", title="Synthetic pre-state for rehearsal")
    now = timezone.now()
    publication = CatalogPublication.objects.create(
        proposal=proposal, idempotency_key="phase-3a-bench-base", payload_hash=digest({}), publisher=fixture.publisher,
        approved_at=now, committed_at=now, change_reason="Synthetic evidence and history input fixture", commit_position=1,
    )
    _seed_history(fixture, publication)
    PublicationCursor.objects.create(environment="catalog", last_position=1, updated_at=now)
    print(json.dumps({"campuses": Campus.objects.count(), "offerings": Offering.objects.count(),
                      "fee_schedules": FeeSchedule.objects.count(), "versions": RecordVersion.objects.count(),
                      "assertions": FieldAssertion.objects.count(), "seed_seconds": perf_counter() - start}), flush=True)


def measure():
    from django.conf import settings
    from django.contrib.auth import get_user_model
    from django.test import Client, override_settings
    from django.test.utils import CaptureQueriesContext
    from .generation_effects import sync_generation
    from .governance import SourceLocator
    from .releases import activate, rebuild

    _check_scope()
    actor = get_user_model().objects
    fixture = GovernanceFixture()
    fixture.editor, fixture.reviewer, fixture.publisher = [
        actor.get(username=f"phase2c-{role}") for role in ("editor", "reviewer", "publisher")
    ]
    fixture.locator = SourceLocator.objects.get(locator_key="one")
    campuses = list(Campus.objects.order_by("pk")[:5])
    label = str(PublicationCursor.objects.get(environment="catalog").last_position)
    samples = {}

    def concurrent_reader():
        measured = []
        try:
            client = Client()
            for _ in range(20):
                begin = perf_counter()
                response = client.get("/api/colleges/", {"limit": 20}, REMOTE_ADDR="127.0.0.2")
                if response.status_code != 200:
                    raise RuntimeError(f"Concurrent public endpoint returned {response.status_code}")
                measured.append((perf_counter() - begin) * 1000)
        finally:
            connections.close_all()
        return {"median_ms": median(measured), "p95_ms": sorted(measured)[18], "requests": len(measured)}

    def measure_commit(approved):
        begin = perf_counter()
        with CaptureQueriesContext(connection) as queries:
            result = fixture.publish(approved)
        if result["status"] != "PUBLISHED":
            raise RuntimeError("Real publication did not commit.")
        return result, {"ms": (perf_counter() - begin) * 1000, "sql": len(queries)}

    for size in (1, 5):
        changes = []
        for campus in campuses[:size]:
            version = RecordVersion.objects.filter(object_id=campus.pk).order_by("-version_no").first()
            changes.append(fixture.target(
                "campus", key=version.typed_snapshot["object_key"], base=version.pk, action="update",
                fields={"display_name": f"{campus.display_name} Rehearsal {label} {size}"},
            ))
        approved = fixture.approve(fixture.stage(*changes))
        if size == 1:
            from .governance import PublishedRelease
            result, samples[f"publish_{size}"] = measure_commit(approved)
            activate(fixture.publisher, PublishedRelease.objects.get(commit_position=result["position"]).release_key)
        else:
            with override_settings(ROOT_URLCONF="pathup_backend.urls_phase3a",
                                   PATHUP_PHASE3A_COMPATIBILITY=True, SETTINGS_MODULE="pathup_backend.settings_v2"):
                with ThreadPoolExecutor(max_workers=1) as pool:
                    reader = pool.submit(concurrent_reader)
                    _, samples[f"publish_{size}"] = measure_commit(approved)
                    samples["concurrent_college_requests"] = reader.result()
    start = perf_counter()
    release = rebuild(fixture.publisher)
    samples["rebuild_ms"] = (perf_counter() - start) * 1000
    activate(fixture.publisher, release.release_key)
    if settings.MEILISEARCH_MASTER_KEY:
        from colleges.search_service import get_meilisearch_client
        start = perf_counter()
        sync_generation(release, monotonic() + 120)
        samples["search_and_cache_delivery_ms"] = (perf_counter() - start) * 1000
        client = get_meilisearch_client()
        for suffix, count_key in (("campuses", "colleges"), ("offerings", "offerings")):
            index = client.get_index(f"pathup_v2_test_{release.release_key.hex}_{suffix}")
            if index.get_stats().number_of_documents != release.selection_manifest["counts"][count_key]:
                raise RuntimeError("The isolated search index count does not agree with SQL")

    with override_settings(ROOT_URLCONF="pathup_backend.urls_phase3a",
                           PATHUP_PHASE3A_COMPATIBILITY=True, SETTINGS_MODULE="pathup_backend.settings_v2"):
        client = Client()
        for path in ("/api/colleges/", "/api/colleges/search/?q=synthetic", "/api/seo/courses/",
                     "/api/v2/catalog/scopes/", "/api/predictor/?rank=1234"):
            duration, sql = [], []
            for _ in range(20):
                start = perf_counter()
                with CaptureQueriesContext(connection) as queries:
                    response = client.get(path)
                if response.status_code != 200:
                    raise RuntimeError(f"{path} returned {response.status_code}")
                duration.append((perf_counter() - start) * 1000)
                sql.append(len(queries))
            samples[path] = {"median_ms": median(duration), "p95_ms": sorted(duration)[18], "requests": 20,
                             "query_count": max(sql)}
    samples["release_counts"] = release.selection_manifest["counts"]
    with connection.cursor() as cursor:
        cursor.execute("SET SESSION information_schema_stats_expiry=0")
        cursor.execute("SELECT SUM(DATA_LENGTH), SUM(INDEX_LENGTH) FROM information_schema.TABLES "
                       "WHERE TABLE_SCHEMA=DATABASE() AND LEFT(TABLE_NAME,4)='cv2_'")
        samples["storage_bytes"] = [int(value) for value in cursor.fetchone()]
    print(json.dumps(samples), flush=True)


def shadow_rehearsal():
    """Exercise consistent generation preparation without holding the publication cursor."""
    from django.contrib.auth import get_user_model
    from .releases import activate, prepare_locked

    _check_scope()
    actor = get_user_model().objects.get(username="phase2c-publisher")
    lock_times = []

    def lock_probe():
        try:
            for _ in range(20):
                started = perf_counter()
                with transaction.atomic():
                    PublicationCursor.objects.select_for_update().get(environment="catalog")
                lock_times.append((perf_counter() - started) * 1000)
        finally:
            connections.close_all()

    begin = perf_counter()
    with connection.cursor() as cursor:
        cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            baseline = PublicationCursor.objects.get(environment="catalog")
            future = pool.submit(lock_probe)
            release = prepare_locked(baseline, actor, timezone.now())
            future.result()
            fence_at = perf_counter()
            with transaction.atomic():
                fence = PublicationCursor.objects.select_for_update().get(environment="catalog")
                if (fence.last_position, fence.updated_at) != (baseline.last_position, baseline.updated_at):
                    raise RuntimeError("The catalog changed during the shadow rebuild. Retry from the new cursor.")
        prepared = perf_counter()
    start_switch = perf_counter()
    activate(actor, release.release_key)
    print(json.dumps({
        "rebuild_ms": (prepared - begin) * 1000, "commit_fence_ms": (prepared - fence_at) * 1000,
        "activation_ms": (perf_counter() - start_switch) * 1000, "lock_samples": len(lock_times),
        "concurrent_cursor_probe_p95_ms": sorted(lock_times)[18],
        "counts": release.selection_manifest["counts"],
    }), flush=True)


def deferred_publication_rehearsal():
    """Measure real short canonical commits and the separate generation path."""
    from django.contrib.auth import get_user_model
    from django.test.utils import CaptureQueriesContext
    from cms.models import DeliveryOutboxEvent
    from .governance import SourceLocator
    from .releases import activate
    from .shadow_publication import prepare_for_event, shadow_enabled

    _check_scope()
    if not shadow_enabled():
        raise RuntimeError("Enable deferred shadow publication explicitly for this rehearsal.")
    fixture = GovernanceFixture()
    fixture.editor, fixture.reviewer, fixture.publisher = [
        get_user_model().objects.get(username=f"phase2c-{role}") for role in ("editor", "reviewer", "publisher")
    ]
    fixture.locator = SourceLocator.objects.get(locator_key="one")
    samples = {}
    for count in (1, 5):
        targets = []
        for campus in Campus.objects.order_by("pk")[:count]:
            version = RecordVersion.objects.filter(object_id=campus.pk).order_by("-version_no").first()
            fields = {"display_name": f"{campus.display_name.split(' · ')[0]} · Scoped rehearsal {version.version_no}"}
            targets.append(fixture.target("campus", key=version.typed_snapshot["object_key"], base=version.pk,
                                          action="update", fields=fields))
        proposal = fixture.approve(fixture.stage(*targets))
        start = perf_counter()
        with CaptureQueriesContext(connection) as queries:
            result = fixture.publish(proposal)
        if not result.get("release_pending"):
            raise RuntimeError("The canonical transaction did not commit a pending release event.")
        samples[f"publish_{count}"] = {"ms": (perf_counter() - start) * 1000, "sql": len(queries)}
    event = DeliveryOutboxEvent.objects.get(dedupe_key=f"core-v2:{result['position']}")
    start = perf_counter()
    built = prepare_for_event(event.pk, fixture.publisher)
    samples["shadow_ms"] = (perf_counter() - start) * 1000
    samples["commit_fence_ms"] = built.fence_ms
    start = perf_counter()
    activate(fixture.publisher, built.release.release_key)
    samples["activate_ms"] = (perf_counter() - start) * 1000
    samples["release_counts"] = built.release.selection_manifest["counts"]
    print(json.dumps(samples), flush=True)
