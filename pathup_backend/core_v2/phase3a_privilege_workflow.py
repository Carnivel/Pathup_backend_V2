"""Exercise real Django proposal transitions with separate Phase 3A SQL identities."""

from datetime import timedelta
from hashlib import sha256
from uuid import NAMESPACE_URL, uuid5

from django.contrib.auth import get_user_model
from django.db import connection, transaction
from django.utils import timezone

from cms.models import DataProposal, DeliveryOutboxEvent, UserEditorialScope
from cms.proposal_services import (
    create_data_proposal, decide_proposal_review, publish_data_proposal, submit_proposal_for_review,
)

from .evidence import digest, register_document, register_locator
from .governance import PublishedRelease, SourceLocator, SourceRegistry
from .models import Organization
from .services import create_fixture


@transaction.atomic
def seed():
    for role in ("editor", "reviewer", "publisher"):
        user, _ = get_user_model().objects.get_or_create(
            username=f"phase3a-db-{role}", defaults={"is_staff": True, "is_superuser": True},
        )
        UserEditorialScope.objects.get_or_create(user=user, defaults={"all_states": True})
    if SourceLocator.objects.filter(locator_key="phase3a-db-synthetic").exists():
        return
    issuer = create_fixture(Organization, organization_kind="regulator", country_code="IN",
                            legal_name="Synthetic Phase 3A Authority", display_name="Synthetic Phase 3A Authority")
    now = timezone.now()
    source = SourceRegistry.objects.create(
        publisher=issuer, source_kind="synthetic", source_code="phase3a-db-synthetic",
        trust_scope={"stream": ["code", "title"]}, status="approved",
        review_due_at=now + timedelta(days=365), rights_code="internal_only",
    )
    content = b"Phase 3A scoped editor and reviewer fixture"
    document = register_document(
        content=content, expected_sha256=sha256(content).hexdigest(), source=source,
        document_key="synthetic", fetched_at=now, artifact_ref="synthetic/phase3a-db-boundary",
        mime_type="text/plain", rights_code="internal_only",
    )
    register_locator(document=document, locator_key="phase3a-db-synthetic", line_no=1)


def submit(run_key):
    actor = get_user_model().objects.get(username="phase3a-db-editor")
    locator = SourceLocator.objects.get(locator_key="phase3a-db-synthetic")
    fields = {"code": f"phase3a-db-{run_key}", "title": "Synthetic phase 3A stream"}
    target = {
        "kind": "stream", "action": "create", "object_key": str(uuid5(NAMESPACE_URL, f"https://pathup.invalid/{run_key}")),
        "base_version_id": None, "fields": fields, "claims": {
            name: {"value_digest": digest(value), "links": [{"locator_id": locator.pk, "role": "supports"}]}
            for name, value in fields.items()
        },
    }
    proposal = create_data_proposal(target_type="core_v2", action="update", actor=actor,
                                    title=f"Scoped editor and reviewer {run_key}", proposed_payload={"targets": [target]})
    staged = submit_proposal_for_review(proposal.pk, actor)
    if staged.status != DataProposal.STATUS_IN_REVIEW:
        raise RuntimeError("The scoped editor failed to submit its governed draft.")


def review(run_key):
    actor = get_user_model().objects.get(username="phase3a-db-reviewer")
    proposal = DataProposal.objects.get(target_type="core_v2", title=f"Scoped editor and reviewer {run_key}")
    approved, _ = decide_proposal_review(proposal.pk, actor, decision="APPROVED",
                                         review_note="Verified precise synthetic source under restricted SQL identity.")
    if approved.status != DataProposal.STATUS_APPROVED or approved.reviewed_by_id != actor.pk:
        raise RuntimeError("The scoped reviewer failed to approve the unchanged payload.")


def publish(run_key):
    from .shadow_publication import prepare_for_event

    actor = get_user_model().objects.get(username="phase3a-db-publisher")
    proposal = DataProposal.objects.get(target_type="core_v2", title=f"Scoped editor and reviewer {run_key}")
    result = publish_data_proposal(proposal.pk, actor, idempotency_key=f"phase3a-security-{run_key}",
                                   expected_digest=proposal.payload_hash)
    if not result.get("release_pending"):
        raise RuntimeError("The restricted publisher did not commit a pending release.")
    event = DeliveryOutboxEvent.objects.get(dedupe_key=f"core-v2:{result['position']}")
    prepare_for_event(event.pk, actor)


def project(run_key):
    from .delivery import deliver

    events = DeliveryOutboxEvent.objects.filter(event_type="core_v2_publication").order_by("id")
    for event in events:
        result = deliver(event.pk, apply_generation=lambda release, _: release.selection_manifest_hash)
        if not result["succeeded"]:
            raise RuntimeError("The restricted projector could not consume a sealed generation.")


def activate_release(run_key):
    from .releases import activate

    actor = get_user_model().objects.get(username="phase3a-db-publisher")
    release = PublishedRelease.objects.order_by("-commit_position", "-pk").first()
    activate(actor, release.release_key)


def run(operation, run_key):
    if connection.settings_dict["NAME"] != "test_pathup_db_v2_phase3a_security":
        raise RuntimeError("This role test is restricted to disposable Phase 3A MySQL.")
    if operation == "seed":
        seed()
    else:
        {"submit": submit, "review": review, "publish": publish,
         "project": project, "activate": activate_release}[operation](run_key)
