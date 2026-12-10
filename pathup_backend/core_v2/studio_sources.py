"""Independent, time-bounded authority approval for the disposable Studio processes."""

from uuid import UUID

from django.contrib.auth import get_user_model
from django.core import signing
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from cms.permissions import ROLE_DATA_REVIEWER, ROLE_PUBLISHER

from .catalog_payloads import public_url
from .evidence import approve_registry_entry, register_locator
from .governance import SourceDocument
from .models import Organization
from .proposal import authorize, timestamp

SALT = "pathup.cms.approved-source.v1"
FIELDS = {"issuer", "source_code", "source_kind", "review_due_at", "rights_code", "trust_scope", "canonical_url", "reason"}


def create_locator(actor, fields):
    authorize(actor, ROLE_PUBLISHER)
    numbers = {"page", "line_no", "row_no", "column_no"}
    text = {"locator_key", "section", "table_label", "anchor"}
    if not isinstance(fields, dict) or set(fields) - (numbers | text | {"document_id"}):
        raise ValidationError("Provide a registered document and precise coordinates.")
    document_id = fields.get("document_id")
    if type(document_id) is not int or document_id < 1 or not fields.get("locator_key"):
        raise ValidationError("Choose a document and enter a locator name.")
    for name, value in fields.items():
        if name in numbers and (type(value) is not int or not 0 < value < 2147483648):
            raise ValidationError({name: "Enter a positive integer."})
        if name in text and (not isinstance(value, str) or not value.strip() or len(value) > 255):
            raise ValidationError({name: "Enter up to 255 characters."})
    document = get_object_or_404(SourceDocument.objects.select_related("source"), pk=document_id, source__status="approved")
    if (not document.artifact_ref or len(document.content_sha256) != 64 or document.fetched_at > timezone.now()
            or "restricted" in (document.rights_code, document.source.rights_code)
            or (document.source.review_due_at and document.source.review_due_at <= timezone.now())):
        raise ValidationError("The document does not have a current and usable approved source.")
    locator = register_locator(document=document, **{key: value for key, value in fields.items() if key != "document_id"})
    return Response({"id": locator.pk, "locator": locator.locator_key}, status=201)


def register_source(actor, operation, body):
    if operation == "review_source":
        authorize(actor, ROLE_DATA_REVIEWER)
        metadata = body.get("source")
        if (not isinstance(metadata, dict) or set(metadata) != FIELDS or
                not all(isinstance(metadata[key], str) for key in FIELDS - {"trust_scope"}) or
                not metadata["reason"].strip() or len(metadata["reason"]) > 1000 or
                metadata["source_kind"] not in {"institution", "regulator", "counselling_authority"} or
                not public_url(metadata["canonical_url"]) or len(str(metadata["trust_scope"])) > 10000):
            raise ValidationError("Provide a reviewed source authority, HTTPS address, scope, rights and reason.")
        try:
            UUID(metadata["issuer"])
        except ValueError:
            raise ValidationError("The source issuer must be a governed organization.") from None
        timestamp(metadata["review_due_at"])
        signed = signing.dumps({"reviewer": actor.pk, "source": metadata}, salt=SALT, compress=True)
        return Response({"approval": signed})
    authorize(actor, ROLE_PUBLISHER)
    approval = body.get("approval")
    if not isinstance(approval, str) or len(approval) > 16000:
        raise ValidationError("A current independent source approval is required.")
    try:
        approved = signing.loads(approval, salt=SALT, max_age=900)
    except signing.BadSignature:
        raise ValidationError("The source approval is invalid or expired.") from None
    reviewer = get_object_or_404(get_user_model(), pk=approved["reviewer"], is_active=True)
    metadata = dict(approved["source"])
    issuer = get_object_or_404(Organization, id__public_key=metadata.pop("issuer"))
    metadata["review_due_at"] = timestamp(metadata["review_due_at"])
    source = approve_registry_entry(reviewer, actor, publisher=issuer, reviewed_in_process=True, **metadata)
    return Response({"id": source.pk, "status": source.status, "source_code": source.source_code}, status=201)
