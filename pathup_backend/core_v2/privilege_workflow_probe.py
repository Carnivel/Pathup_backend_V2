"""Exercise an actual reviewed publication under separate scoped test accounts."""

from datetime import timedelta
from hashlib import sha256
import hmac
import os
from uuid import NAMESPACE_URL, uuid5

from django.contrib.auth import get_user_model
from django.db import DatabaseError, connection
from django.utils import timezone

from cms.models import DataProposal, DeliveryOutboxEvent, UserEditorialScope
from cms.proposal_services import (
    create_data_proposal, decide_proposal_review, publish_data_proposal, submit_proposal_for_review,
)

from .delivery import deliver
from .evidence import canonical_bytes, canonical_value, digest, register_document, register_locator
from .governance import PublishedRelease, SourceLocator, SourceRegistry
from .handoff import Producer, receive
from .models import Organization
from .proposal import insert_research_draft
from .releases import activate, public_release
from .services import create_fixture

RUN_ID = os.environ.get("PATHUP_PHASE2C_PROBE_ID", "explicit")
KEY = str(uuid5(NAMESPACE_URL, f"https://privilege-probe.invalid/{RUN_ID}"))
TITLE = f"Disposable database privilege workflow {RUN_ID}"


def _seed():
    get_user_model().objects.get_or_create(username="scoped-research-actor")
    for name in ("scoped-editor", "scoped-reviewer", "scoped-publisher"):
        user, _ = get_user_model().objects.get_or_create(
            username=name, defaults={"is_staff": True, "is_superuser": True},
        )
        UserEditorialScope.objects.get_or_create(user=user, defaults={"all_states": True})
    if SourceRegistry.objects.filter(source_code="privilege-probe").exists():
        return
    issuer = create_fixture(Organization, legal_name="Privilege Probe", display_name="Privilege Probe",
                            organization_kind="regulator", country_code="IN")
    source = SourceRegistry.objects.create(
        publisher=issuer, source_code="privilege-probe", source_kind="regulator",
        trust_scope={"stream": ["code", "title"]}, status="approved", rights_code="internal_only",
        review_due_at=timezone.now() + timedelta(days=365),
    )
    content = b"Synthetic privilege scope only"
    document = register_document(
        content=content, expected_sha256=sha256(content).hexdigest(), source=source, document_key="probe",
        fetched_at=timezone.now(), artifact_ref="synthetic/privilege-probe", mime_type="text/plain",
        rights_code="internal_only",
    )
    register_locator(document=document, locator_key="privilege-probe", line_no=1)


def _research():
    actor = get_user_model().objects.get(username="scoped-research-actor")
    forged = DataProposal(
        target_type="core_v2", source_type="research", title="Forbidden test-only status",
        status=DataProposal.STATUS_APPROVED, created_by=actor,
    )
    try:
        insert_research_draft(forged)
    except DatabaseError as error:
        if error.args[0] != 1369:
            raise
    else:
        raise RuntimeError("The draft-only database view permitted forged approval")

    key = str(uuid5(NAMESPACE_URL, f"https://privilege-probe.invalid/research/{RUN_ID}"))
    locator = SourceLocator.objects.select_related("document__source").get(locator_key="privilege-probe")
    fields = {"code": f"db-research-{RUN_ID}", "title": "Research synthetic draft"}
    target = {"object_key": key, "kind": "stream", "action": "create",
              "base_version_id": None, "fields": fields, "claims": {
                  field: {"value_digest": digest(value), "links": [
                      {"locator_id": locator.pk, "role": "supports"}]} for field, value in fields.items()},
              }
    producer = Producer("synthetic", b"synthetic-probe-key-synthetic-probe-key", actor.pk, frozenset({"stream"}))
    body = canonical_bytes({
        "producer": producer.name, "candidate_id": RUN_ID, "candidate_revision": 1, "idempotency_key": RUN_ID,
        "proposal": {"targets": [target]}, "validation": {},
        "sources": [{"locator_id": locator.pk, "source_code": locator.document.source.source_code,
                     "document_key": locator.document.document_key, "locator_key": locator.locator_key,
                     "content_sha256": locator.document.content_sha256, "excerpt_digest": None}],
    })
    issued = canonical_value(timezone.now())
    signature = hmac.new(producer.secret, issued.encode() + b"\n" + body, sha256).hexdigest()
    result = receive(body, producer=producer, issued_at=issued, signature=signature)
    replay = receive(body, producer=producer, issued_at=issued, signature=signature)
    if result["code"] != "draft_received" or not replay["replay"]:
        raise RuntimeError(f"Restricted research could not create and replay a draft: {result['code']}")


def _review():
    existing = DataProposal.objects.filter(title=TITLE, target_type="core_v2").first()
    if existing and existing.status in {DataProposal.STATUS_APPROVED, DataProposal.STATUS_PUBLISHED}:
        return
    users = get_user_model().objects
    editor = users.get(username="scoped-editor")
    reviewer = users.get(username="scoped-reviewer")
    locator = SourceLocator.objects.get(locator_key="privilege-probe")
    fields = {"code": f"db-privilege-{RUN_ID}", "title": TITLE}
    target = {"object_key": KEY, "kind": "stream", "action": "create",
              "base_version_id": None, "fields": fields, "claims": {
                  field: {"value_digest": digest(value), "links": [
                      {"locator_id": locator.pk, "role": "supports"}]} for field, value in fields.items()},
              }
    proposal = existing or create_data_proposal(
        target_type="core_v2", action="update", actor=editor, title=TITLE,
        proposed_payload={"targets": [target]},
    )
    if proposal.status == DataProposal.STATUS_DRAFT:
        submit_proposal_for_review(proposal.pk, editor)
    decide_proposal_review(proposal.pk, reviewer, decision=DataProposal.STATUS_APPROVED,
                           review_note="Reviewed the synthetic artifact.")


def _publish():
    actor = get_user_model().objects.get(username="scoped-publisher")
    proposal = DataProposal.objects.get(title=TITLE, target_type="core_v2")
    result = publish_data_proposal(proposal.pk, actor, idempotency_key=f"privilege-workflow-{RUN_ID}",
                                   expected_digest=proposal.payload_hash)
    if result["status"] != "PUBLISHED":
        raise RuntimeError("The restricted publisher could not commit")
    release = PublishedRelease.objects.get(commit_position=result["position"])
    activate(actor, release.release_key)


def _read():
    release = public_release()
    if release is None or release.selection_manifest["counts"] != {"colleges": 0, "offerings": 0, "fees": 0}:
        raise RuntimeError("The authorized public SQL role could not read the activated fixture")


def _deliver():
    events = DeliveryOutboxEvent.objects.filter(event_type="core_v2_publication").order_by("id")
    for event in events:
        outcome = deliver(event.pk, apply_generation=lambda release, deadline: public_release(release.release_key))
        if not outcome["succeeded"]:
            raise RuntimeError(f"The restricted projector could not process its event: {outcome['outcome']}")


def run(step):
    if connection.settings_dict["NAME"] != "test_pathup_db_v2_phase2c_security":
        raise RuntimeError("The positive privilege probe is disposable")
    {"seed": _seed, "research": _research, "review": _review, "publish": _publish, "read": _read,
     "deliver": _deliver}[step]()
