"""Repeatable disposable Phase 3A publication capacity and convergence rehearsal."""

from concurrent.futures import ThreadPoolExecutor
from math import ceil
from statistics import median
from threading import Event
from time import monotonic, perf_counter, sleep
from unittest.mock import patch

import json

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import connections
from django.test import Client, override_settings

from cms.models import DeliveryOutboxEvent
from colleges.search_service import get_meilisearch_client

from . import releases
from .benchmark_phase3a import _check_scope
from .delivery import deliver
from .generation_effects import sync_generation
from .governance import (CatalogPublication, ProjectionWatermark, PublicCollegeProjection, PublicationOutboxLink,
                         PublishedRelease, RecordVersion, SourceLocator)
from .models import Campus
from .shadow_publication import prepare_for_event, shadow_enabled
from .test_phase2c import GovernanceFixture


def summary(values):
    return {"n": len(values), "median_ms": round(median(values), 2),
            "p95_ms": round(sorted(values)[ceil(len(values) * .95) - 1], 2)}


def approved_change(fixture, keys):
    targets = []
    for campus in Campus.objects.filter(pk__in=keys).order_by("pk"):
        version = RecordVersion.objects.filter(object_id=campus.pk).order_by("-version_no").first()
        name = f"{campus.display_name.split(' · ')[0]} · Capacity {version.version_no}"
        targets.append(fixture.target("campus", key=version.typed_snapshot["object_key"], base=version.pk,
                                      action="update", fields={"display_name": name}))
    return fixture.approve(fixture.stage(*targets))


def commit(fixture, proposal):
    started = perf_counter()
    result = fixture.publish(proposal)
    duration = (perf_counter() - started) * 1000
    position = result["position"]
    event = DeliveryOutboxEvent.objects.get(dedupe_key=f"core-v2:{position}")
    link = PublicationOutboxLink.objects.get(event=event, consumer="projection")
    if not result["release_pending"] or link.release_id is not None or link.publication.commit_position != position:
        raise RuntimeError("Expected a durable pending event with no sealed release.")
    return position, event.pk, started, duration


def read_until(done, latency, release_conflicts, *, interval=10):
    client = Client()
    try:
        while not done.is_set():
            for client_number, path in enumerate(latency, start=2):
                start = perf_counter()
                response = client.get(path, REMOTE_ADDR=f"127.0.0.{client_number}")
                if response.status_code == 409:
                    release_conflicts.append(path)
                    continue
                if response.status_code != 200 or not response.headers.get("X-PathUp-Release"):
                    raise RuntimeError(f"Public API failed during publication: {path}, {response.status_code}")
                latency[path].append((perf_counter() - start) * 1000)
            done.wait(interval)
    finally:
        connections.close_all()


def converge(fixture, committed, *, ordered_delivery=False):
    position, event_id, started, _ = committed
    begin = perf_counter()
    built = prepare_for_event(event_id, fixture.publisher)
    prepare_ms = (perf_counter() - begin) * 1000
    release = built.release
    if release.commit_position != position or release.selection_manifest["counts"] != {
        "colleges": 400, "offerings": 5000, "fees": 5000,
    }:
        raise RuntimeError("Unexpected sealed release content.")
    if prepare_for_event(event_id, fixture.publisher).release.pk != release.pk:
        raise RuntimeError("Replayed preparation changed the sealed release.")
    begin = perf_counter()
    if ordered_delivery:
        drain_projection_queue(position, fixture.publisher)
        if not ProjectionWatermark.objects.filter(release=release, consumer="projection", last_position=position).exists():
            raise RuntimeError("The sealed release did not receive its ordered delivery watermark.")
    else:
        sync_generation(release, monotonic() + 120)
    client = get_meilisearch_client()
    for suffix, count in (("campuses", 400), ("offerings", 5000)):
        index = client.get_index(f"pathup_v2_test_{release.release_key.hex}_{suffix}")
        if index.get_stats().number_of_documents != count:
            raise RuntimeError("Search documents do not match the sealed release.")
    if cache.get(f"public_generation:{release.release_key}") != release.selection_manifest_hash:
        raise RuntimeError("Cache watermark does not match the sealed release.")
    delivery_ms = (perf_counter() - begin) * 1000
    releases.activate(fixture.publisher, release.release_key)
    response = Client().get("/api/colleges/", REMOTE_ADDR="127.0.0.5")
    if response.headers.get("X-PathUp-Release") != str(release.release_key):
        raise RuntimeError(f"The public API did not converge on the activated generation: {response.status_code}.")
    return {"position": position, "prepare_ms": round(prepare_ms, 2), "fence_ms": round(built.fence_ms, 2),
            "search_cache_ms": round(delivery_ms, 2), "activation_elapsed_ms": round((perf_counter() - started) * 1000, 2)}


def drain_projection_queue(through, publisher):
    queued = PublicationOutboxLink.objects.filter(consumer="projection", publication__commit_position__lte=through)
    queued = queued.exclude(event__status=DeliveryOutboxEvent.STATUS_SUCCEEDED).order_by("publication__commit_position")
    for event_id in queued.values_list("event_id", flat=True):
        result = deliver(event_id, apply_generation=sync_generation, initiated_by=publisher, replay_dead_letter=True)
        if not result["succeeded"]:
            raise RuntimeError(f"Ordered delivery stopped at a {result['outcome']} event.")


def bootstrap_benchmark_outbox():
    from django.db import transaction
    from django.utils import timezone

    with transaction.atomic():
        first = CatalogPublication.objects.get(commit_position=1, idempotency_key="phase-3a-bench-base")
        event, _ = DeliveryOutboxEvent.objects.get_or_create(
            dedupe_key="core-v2:1", defaults={"event_type": "core_v2_publication", "next_retry_at": timezone.now(),
                                              "payload": {"publication_id": first.pk, "position": 1, "release_key": None}},
        )
        PublicationOutboxLink.objects.get_or_create(publication=first, consumer="projection", event_key="core-v2:1",
                                                   defaults={"event": event})


@override_settings(ROOT_URLCONF="pathup_backend.urls_phase3a", PATHUP_PHASE3A_COMPATIBILITY=True,
                   SETTINGS_MODULE="pathup_backend.settings_v2")
def run_bursts(rounds=5):
    """Commit repeated bounded bursts during preparation, then drain the real outbox in order."""
    _check_scope()
    if not shadow_enabled() or rounds < 3:
        raise RuntimeError("Enable shadow publication and use at least three bounded bursts.")
    fixture = GovernanceFixture()
    fixture.editor, fixture.reviewer, fixture.publisher = [
        get_user_model().objects.get(username=f"phase2c-{role}") for role in ("editor", "reviewer", "publisher")
    ]
    fixture.locator = SourceLocator.objects.get(locator_key="one")
    keys = list(Campus.objects.order_by("pk").values_list("pk", flat=True)[:6])
    bootstrap_benchmark_outbox()
    # Old rehearsal events predate this test. Process remaining old events through the same real consumer first.
    from .governance import PublicationCursor
    prior_head = PublicationCursor.objects.get(environment="catalog").last_position
    print(json.dumps({"draining_existing_events_through": prior_head}), flush=True)
    drain_projection_queue(prior_head, fixture.publisher)
    latency = {path: [] for path in ("/api/colleges/", "/api/v2/catalog/scopes/", "/api/colleges/search/?q=capacity")}
    commits = {1: [], 5: []}
    done = Event()
    record, releases_seen, conflicts = [], [], []
    prepare_locked = releases.prepare_locked

    def preparing(snapshot, event):
        def mark(*args, **kwargs):
            snapshot.set()
            return prepare_locked(*args, **kwargs)

        try:
            with patch.object(releases, "prepare_locked", side_effect=mark):
                prepare_for_event(event, fixture.publisher)
        finally:
            connections.close_all()

    def publish_size(size):
        change = commit(fixture, approved_change(fixture, keys[:1] if size == 1 else keys[1:]))
        commits[size].append(change[3])
        record.append(change[0])
        return change

    with ThreadPoolExecutor(max_workers=2) as pool:
        reader = pool.submit(read_until, done, latency, conflicts, interval=4)
        try:
            for attempt in range(rounds):
                first = publish_size(1)
                snapshot = Event()
                stale = pool.submit(preparing, snapshot, first[1])
                if not snapshot.wait(15):
                    stale.result()
                    raise RuntimeError("No preparation snapshot was taken.")
                for size in (5, 1, 5, 1, 5, 1, 5):
                    head = publish_size(size)
                    sleep(.25)
                try:
                    stale.result()
                except ValidationError as error:
                    if "changed during shadow preparation" not in str(error):
                        raise
                else:
                    raise RuntimeError("A superseded build accepted its stale head.")
                before = PublicationCursor.objects.get(environment="catalog").active_release_id
                if PublishedRelease.objects.filter(commit_position=first[0]).exists():
                    raise RuntimeError("A rejected build left a sealed release behind.")
                result = converge(fixture, head, ordered_delivery=True)
                active = PublicationCursor.objects.get(environment="catalog").active_release_id
                if active == before:
                    raise RuntimeError("The latest eligible release did not become active.")
                approved_names = dict(Campus.objects.filter(pk__in=keys).values_list("pk", "display_name"))
                projected_names = {
                    campus: payload["name"] for campus, payload in PublicCollegeProjection.objects.filter(
                        release_id=active, campus_id__in=keys,
                    ).values_list("campus_id", "payload")
                }
                if projected_names != approved_names:
                    raise RuntimeError("The activated generation did not contain the latest approved facts.")
                result["first_covered_commit_elapsed_ms"] = round((perf_counter() - first[2]) * 1000, 2)
                releases_seen.append(result)
                print(json.dumps({"burst": attempt + 1, **result}), flush=True)
        finally:
            done.set()
            reader.result()
    observed = PublicationOutboxLink.objects.filter(publication__commit_position__in=record,
                                                    event__status=DeliveryOutboxEvent.STATUS_SUCCEEDED)
    if observed.count() != len(record) or CatalogPublication.objects.filter(commit_position__in=record).count() != len(record):
        raise RuntimeError("A committed publication or its ordered delivery state was lost.")
    if RecordVersion.objects.filter(publication__commit_position__in=record).count() != rounds * 24:
        raise RuntimeError("A committed change is missing from immutable history.")
    print(json.dumps({"canonical_commit": {size: summary(values) for size, values in commits.items()},
                      "api": {path: summary(values) for path, values in latency.items()},
                      "durable_delivered_publications": observed.count(), "stale_preparations_rejected": rounds,
                      "fail_closed_release_conflicts": len(conflicts), "activation": summary(
                          [value["first_covered_commit_elapsed_ms"] for value in releases_seen])}), flush=True)


@override_settings(ROOT_URLCONF="pathup_backend.urls_phase3a", PATHUP_PHASE3A_COMPATIBILITY=True,
                   SETTINGS_MODULE="pathup_backend.settings_v2")
def run(rounds=4):
    _check_scope()
    if not shadow_enabled() or rounds < 3:
        raise RuntimeError("Use explicitly enabled shadow publication and at least three rounds.")
    fixture = GovernanceFixture()
    fixture.editor, fixture.reviewer, fixture.publisher = [
        get_user_model().objects.get(username=f"phase2c-{role}") for role in ("editor", "reviewer", "publisher")
    ]
    fixture.locator = SourceLocator.objects.get(locator_key="one")
    keys = list(Campus.objects.order_by("pk").values_list("pk", flat=True)[:6])
    latency = {path: [] for path in ("/api/colleges/", "/api/v2/catalog/scopes/",
                                     "/api/colleges/search/?q=capacity")}
    commits = {1: [], 5: []}
    all_committed, activations, release_conflicts = [], [], []
    snapshot = Event()
    done = Event()
    orig_prepare = releases.prepare_locked

    def observed_prepare(*args, **kwargs):
        snapshot.set()
        return orig_prepare(*args, **kwargs)

    def prepare_in_thread(event_id):
        try:
            return prepare_for_event(event_id, fixture.publisher)
        finally:
            connections.close_all()

    def recorded(size, result):
        all_committed.append(result[0])
        commits[size].append(result[3])

    with ThreadPoolExecutor(max_workers=2) as pool:
        reader = pool.submit(read_until, done, latency, release_conflicts)
        try:
            for index in range(rounds):
                single = approved_change(fixture, keys[:1])
                multi = approved_change(fixture, keys[1:])
                first = commit(fixture, single)
                recorded(1, first)
                if index == 0:
                    with patch.object(releases, "prepare_locked", side_effect=observed_prepare):
                        stale = pool.submit(prepare_in_thread, first[1])
                        if not snapshot.wait(15):
                            stale.result()
                            raise RuntimeError("The shadow build never opened its snapshot.")
                        latest = commit(fixture, multi)
                        try:
                            stale.result()
                        except ValidationError as error:
                            if "changed during shadow preparation" not in str(error):
                                raise
                        else:
                            raise RuntimeError("A stale shadow preparation was accepted.")
                    if PublishedRelease.objects.filter(commit_position=first[0]).exists():
                        raise RuntimeError("The stale build left a persisted release.")
                else:
                    latest = commit(fixture, multi)
                recorded(5, latest)
                result = converge(fixture, latest)
                result["first_covered_commit_elapsed_ms"] = round((perf_counter() - first[2]) * 1000, 2)
                activations.append(result)
                print(json.dumps({"round": index + 1, "single_ms": first[3], "five_ms": latest[3], **result}), flush=True)
        finally:
            done.set()
            reader.result()
    durable = PublicationOutboxLink.objects.filter(publication__commit_position__in=all_committed).count()
    if durable != len(all_committed):
        raise RuntimeError("A committed publication lost its outbox link.")
    print(json.dumps({"canonical_commit": {size: summary(values) for size, values in commits.items()},
                      "api": {path: summary(values) for path, values in latency.items()},
                      "first_covered_commit_to_activation": summary([item["first_covered_commit_elapsed_ms"] for item in activations]),
                      "durable_publications": durable, "fail_closed_release_conflicts": len(release_conflicts),
                      "stale_preparation_rolled_back": True}), flush=True)
