"""Authenticated, size-bounded draft handoff for synthetic producers."""

from dataclasses import dataclass
from hashlib import sha256
import hmac
import json
import re

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import connection, transaction
from django.db.models import Q
from django.utils import timezone

from .evidence import canonical_bytes, digest
from .governance import ProposalReceipt, SourceLocator
from .proposal import create_draft, require_process, timestamp, validate_payload

MAX_BODY = 262144
KEY = re.compile(r"[A-Za-z0-9_.:-]{1,96}\Z")


@dataclass(frozen=True)
class Producer:
    name: str
    secret: bytes
    actor_id: int
    kinds: frozenset


def _reject_duplicates(items):
    value = dict(items)
    if len(items) != len(value):
        raise ValidationError("Duplicate JSON members.")
    return value


def _decode(body):
    value = json.loads(body, object_pairs_hook=_reject_duplicates)
    if not isinstance(value, dict) or set(value) != {"producer", "candidate_id", "candidate_revision",
                                                    "idempotency_key", "proposal", "sources", "validation"}:
        raise ValidationError("Invalid handoff envelope.")
    if not all(isinstance(value[key], str) and KEY.fullmatch(value[key])
               for key in ("producer", "candidate_id", "idempotency_key")):
        raise ValidationError("Invalid producer, candidate, or idempotency identifier.")
    if type(value["candidate_revision"]) is not int or not 1 <= value["candidate_revision"] <= 4294967295:
        raise ValidationError("Invalid candidate revision.")
    if not isinstance(value["validation"], dict) or len(canonical_bytes(value["validation"])) > 16384:
        raise ValidationError("Invalid producer validation results.")
    return value


def _validate_sources(value, targets):
    if (not isinstance(value, list) or len(value) > 512
            or any(not isinstance(row, dict) for row in value)):
        raise ValidationError("Invalid source manifest.")
    by_id = {}
    for row in value:
        if set(row) != {"locator_id", "source_code", "document_key", "content_sha256", "locator_key", "excerpt_digest"}:
            raise ValidationError("Invalid source manifest entry.")
        key = row["locator_id"]
        if type(key) is not int or key in by_id:
            raise ValidationError("A source locator ID must be unique and numeric.")
        by_id[key] = row
    required = set()
    for target in targets:
        for claim in target["claims"].values():
            if not isinstance(claim, dict) or not isinstance(claim.get("links"), list):
                raise ValidationError("Invalid evidence claim.")
            for edge in claim["links"]:
                if not isinstance(edge, dict) or type(edge.get("locator_id")) is not int:
                    raise ValidationError("Invalid evidence locator.")
                required.add(edge["locator_id"])
    if required != set(by_id):
        raise ValidationError("The manifest must identify every cited locator exactly once.")
    for locator_id, meta in by_id.items():
        locator = SourceLocator.objects.select_related("document__source").filter(pk=locator_id).first()
        if locator is None or (locator.document.source.source_code, locator.document.document_key,
                               locator.document.content_sha256, locator.locator_key, locator.excerpt_digest) != (
                                   meta["source_code"], meta["document_key"], meta["content_sha256"],
                                   meta["locator_key"], meta["excerpt_digest"]):
            raise ValidationError("Source metadata does not match the registered artifact and locator.")


@transaction.atomic
def _receive(envelope, producer):
    actor = get_user_model().objects.filter(pk=producer.actor_id, is_active=True,
                                          is_staff=False, is_superuser=False).first()
    if actor is None or actor.groups.exists():
        return {"code": "producer_forbidden"}
    payload_hash = digest(envelope)
    prior = list(ProposalReceipt.objects.filter(producer=producer.name).filter(
        Q(idempotency_key=envelope["idempotency_key"]) |
        Q(candidate_id=envelope["candidate_id"], candidate_revision=envelope["candidate_revision"]),
    ).order_by("pk"))
    if prior:
        if len(prior) != 1 or prior[0].body_hash != payload_hash:
            return {"code": "replay_conflict"}
        return {"code": prior[0].result_code, "proposal_id": prior[0].proposal_id, "replay": True}
    if ProposalReceipt.objects.filter(producer=producer.name, candidate_id=envelope["candidate_id"],
                                      candidate_revision__gt=envelope["candidate_revision"]).exists():
        return {"code": "stale_candidate_revision"}
    payload = envelope["proposal"]
    targets = validate_payload(payload)
    if set(payload) != {"targets"} or any(
        target["kind"] not in producer.kinds or target["action"] not in {"create", "update"} for target in targets
    ):
        return {"code": "producer_forbidden"}
    _validate_sources(envelope["sources"], targets)
    proposal = create_draft(actor, payload, title=f"Research candidate {envelope['candidate_id']}", source="research")
    ProposalReceipt.objects.create(
        producer=producer.name, candidate_id=envelope["candidate_id"], candidate_revision=envelope["candidate_revision"],
        idempotency_key=envelope["idempotency_key"], body_hash=payload_hash, proposal=proposal,
        received_at=timezone.now(), result_code="draft_received",
    )
    return {"code": "draft_received", "proposal_id": proposal.pk, "replay": False}


def receive(body, *, producer, issued_at, signature):
    # This adapter has no URL, configured credentials, queue, or live process.
    require_process("research")
    if not isinstance(body, bytes) or not 1 <= len(body) <= MAX_BODY:
        return {"code": "invalid_payload_size"}
    try:
        issued = timestamp(issued_at)
    except ValidationError:
        return {"code": "authentication_failed"}
    if (not isinstance(producer, Producer) or not isinstance(producer.secret, bytes) or len(producer.secret) < 32
            or not isinstance(signature, str) or len(signature) != 64
            or not signature.isascii()
            or abs((timezone.now() - issued).total_seconds()) > 300):
        return {"code": "authentication_failed"}
    signed = issued_at.encode("utf-8") + b"\n" + body
    if not hmac.compare_digest(hmac.new(producer.secret, signed, sha256).hexdigest(), signature):
        return {"code": "authentication_failed"}
    try:
        envelope = _decode(body)
        if envelope["producer"] != producer.name:
            return {"code": "authentication_failed"}
        lock = digest([connection.settings_dict["NAME"], producer.name])
        with connection.cursor() as cursor:
            cursor.execute("SELECT GET_LOCK(%s, 3)", [lock])
            if cursor.fetchone()[0] != 1:
                return {"code": "producer_busy"}
            try:
                return _receive(envelope, producer)
            finally:
                cursor.execute("SELECT RELEASE_LOCK(%s)", [lock])
    except ValidationError as exc:
        return {"code": "invalid_payload", "errors": exc.messages}
    except (ValueError, TypeError, RecursionError):
        return {"code": "invalid_payload"}
