"""Read V2 bridges without substituting mutable catalog values into an article."""

from django.core.exceptions import ValidationError

from .governance import ArticleCampusLink, ArticleCourseLink, EducationalSnapshotVersion, RecordVersion
from .publication import historical_snapshot
from .services import require_disposable_database


def render_snapshot(snapshot):
    require_disposable_database()
    bridge = EducationalSnapshotVersion.objects.filter(snapshot=snapshot).select_related("catalog_version").first()
    if bridge is None:
        return {"legacy_entity_id": snapshot.entity_id, "legacy_payload": snapshot.snapshot_payload,
                "verified_core_v2": False}
    expected_kind = {"college": "campus", "course": "course"}.get(snapshot.entity_type)
    if bridge.catalog_version.typed_snapshot.get("kind") != expected_kind:
        raise ValidationError("The snapshot bridge type does not match the original block.")
    return {"legacy_entity_id": snapshot.entity_id, "legacy_payload": snapshot.snapshot_payload,
            "verified_core_v2": True, "core_v2": historical_snapshot(bridge.catalog_version)}


def frozen_article(revision):
    require_disposable_database()
    if not revision.is_frozen:
        raise ValidationError("Historical rendering requires a frozen article revision.")
    entities = []
    for model in (ArticleCampusLink, ArticleCourseLink):
        links = model.objects.filter(revision=revision).select_related("version").order_by("pk")
        entities.extend(historical_snapshot(link.version) for link in links if link.version_id)
    return {"revision_id": revision.pk, "slug": revision.proposed_slug, "title": revision.title,
            "body_blocks": revision.body_blocks, "catalog_versions": entities,
            "educational_snapshots": [render_snapshot(snapshot)
                                      for snapshot in revision.educational_snapshots.order_by("pk")]}


def core_version_snapshot(snapshot):
    require_disposable_database()
    if snapshot.target_type != "core_v2":
        return snapshot.snapshot_data
    version = RecordVersion.objects.get(
        pk=snapshot.snapshot_data.get("record_version_id"), object_id=snapshot.target_id,
        version_no=snapshot.version,
    )
    return historical_snapshot(version)
