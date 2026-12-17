"""Generation-scoped effects for the gated V2 publication outbox."""

from urllib.parse import urlsplit
from time import monotonic

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError
from meilisearch.errors import MeilisearchApiError

from cms.outbox import _remaining_seconds
from colleges.search_service import get_meilisearch_client
from pathup_backend.pilot import REVALIDATE_URL

from .governance import PublicChange, PublicCollegeProjection, PublicOfferingProjection
from .proposal import require_process


def generation_index(release, kind):
    namespace = settings.SERVICE_NAMESPACE if getattr(settings, "PATHUP_PRIVATE_PILOT", False) else "pathup_v2_test"
    return f"{namespace}_{release.release_key.hex}_{kind}"


def _search_documents(release, deadline):
    client = get_meilisearch_client()
    for kind, model in (("campuses", PublicCollegeProjection), ("offerings", PublicOfferingProjection)):
        name = generation_index(release, kind)
        index = (_ensure_index(client, name, deadline) if getattr(settings, "PATHUP_PRIVATE_PILOT", False)
                 else client.index(name))
        records = model.objects.filter(release=release).order_by("pk").values_list("payload", flat=True)
        batch = []
        for payload in records.iterator(chunk_size=500):
            if kind == "campuses":
                batch.append({name: payload.get(name) for name in ("name", "city", "state", "slug")} |
                             {"id": payload.get("public_key", payload["id"])})
            else:
                batch.append({name: payload.get(name) for name in ("id", "title", "campus", "mode")})
            if len(batch) == 500:
                _upsert(client, index, batch, deadline)
                batch = []
        if batch:
            _upsert(client, index, batch, deadline)


def sync_empty_baseline(release, deadline):
    """Create and verify the two empty indexes before sealing the delivery watermark."""
    require_process("projector")
    if not getattr(settings, "PATHUP_PRIVATE_PILOT", False):
        raise ValidationError("Position-zero delivery requires the private pilot profile.")
    client = get_meilisearch_client()
    for kind in ("campuses", "offerings"):
        name = generation_index(release, kind)
        index = _ensure_index(client, name, deadline)
        if index.primary_key != "id" or index.get_stats().number_of_documents != 0:
            raise ValidationError("The pilot baseline search index is not empty.")
    if monotonic() >= deadline:
        raise ValidationError("Position-zero delivery exceeded its deadline.")
    cache.set(f"public_generation:{release.release_key}", release.selection_manifest_hash, timeout=None)


def _ensure_index(client, name, deadline):
    try:
        return client.get_index(name)
    except MeilisearchApiError as error:
        if error.code != "index_not_found":
            raise
    task = client.create_index(name, {"primaryKey": "id"})
    remaining = _remaining_seconds(deadline, "pilot_search_index")
    result = client.wait_for_task(task.task_uid, timeout_in_ms=max(1, int(remaining * 1000)))
    if result.status != "succeeded":
        raise ValidationError("The pilot search index could not be created.")
    return client.get_index(name)


def _upsert(client, index, documents, deadline):
    _remaining_seconds(deadline, "v2_meili_dispatch")
    task = index.add_documents(documents, primary_key="id")
    uid = task.get("taskUid") if isinstance(task, dict) else task.task_uid
    remaining = _remaining_seconds(deadline, "v2_meili_wait")
    result = client.wait_for_task(uid, timeout_in_ms=max(1, int(remaining * 1000)))
    status = result.get("status") if isinstance(result, dict) else result.status
    if status != "succeeded":
        raise RuntimeError("The isolated V2 search generation was not indexed.")


def _revalidate(release, deadline, url, secret):
    import requests

    destination = urlsplit(url)
    if (destination.scheme, destination.netloc, destination.path, destination.query, destination.fragment) != (
        "http", urlsplit(REVALIDATE_URL).netloc, urlsplit(REVALIDATE_URL).path, "", "",
    ) or not secret:
        raise ValidationError("Use the isolated Next.js revalidation endpoint and credential.")
    paths = {path for collection in PublicChange.objects.filter(
        publication__commit_position=release.commit_position,
    ).values_list("affected_paths", flat=True) for path in collection}
    paths = sorted(paths)
    for offset in range(0, len(paths), 25):
        response = requests.post(
            url, json={"paths": paths[offset:offset + 25]}, allow_redirects=False,
            headers={"X-CMS-Revalidate-Secret": secret},
            timeout=min(5.0, _remaining_seconds(deadline, "v2_next_revalidate")),
        )
        if response.status_code != 200 or not response.json().get("revalidated"):
            raise RuntimeError("The isolated Next.js instance rejected generation revalidation.")


def sync_generation(release, deadline, *, next_url=None, next_secret=None):
    require_process("projector")
    serving = getattr(settings, "PATHUP_PRIVATE_PILOT", False) and not settings.PILOT_REHEARSAL
    expected = ("http://127.0.0.1:17700", "pathup_v2_default") if serving else (
        "http://127.0.0.1:17701", "pathup_v2_test_default",
    )
    if (settings.MEILISEARCH_URL, settings.CELERY_TASK_DEFAULT_QUEUE) != expected:
        raise ValidationError("Generation effects require the fixed local V2 service profile.")
    _search_documents(release, deadline)
    if next_url:
        _revalidate(release, deadline, next_url, next_secret)
    _remaining_seconds(deadline, "v2_cache_generation_marker")
    cache.set(f"public_generation:{release.release_key}", release.selection_manifest_hash, timeout=None)
