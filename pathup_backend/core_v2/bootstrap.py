"""Establish the first evidence issuer in a disposable governed catalog."""

from django.core import signing
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from cms.models import EditorialAuditLog
from cms.permissions import ROLE_DATA_REVIEWER, ROLE_PUBLISHER

from .evidence import register_document, register_locator
from .governance import PublicationCursor, RecordVersion, SourceRegistry
from .models import CatalogObject, CatalogState, Organization, OrganizationKind
from .proposal import authorize, fields_for
from .services import validate_record

ISSUER_KIND = "bootstrap_charter"
BOOTSTRAP_SALT = "pathup.cms.bootstrap-first-issuer.v1"


def pending_issuer(anchor, kind):
    return bool(anchor and kind == Organization.object_kind and anchor.object_kind == kind
                and anchor.state == CatalogState.RETIRED
                and SourceRegistry.objects.filter(publisher_id=anchor.pk, source_kind=ISSUER_KIND).exists()
                and not RecordVersion.objects.filter(object=anchor).exists())


def sign_first_issuer_review(reviewer, *, organization, charter_sha256, review_due_at, reason):
    authorize(reviewer, ROLE_DATA_REVIEWER)
    return signing.dumps(
        {
            "reviewer": reviewer.pk,
            "organization": organization,
            "charter_sha256": charter_sha256,
            "review_due_at": review_due_at.isoformat(),
            "reason": reason,
        },
        salt=BOOTSTRAP_SALT,
        compress=True,
    )


def stage_first_issuer_from_approval(publisher, *, approval, charter, artifact_ref):
    from datetime import datetime
    from django.contrib.auth import get_user_model

    authorize(publisher, ROLE_PUBLISHER)
    try:
        data = signing.loads(approval, salt=BOOTSTRAP_SALT, max_age=900)
    except signing.BadSignature:
        raise ValidationError("The founding issuer review approval is invalid or expired.") from None
    reviewer = get_user_model().objects.get(pk=data["reviewer"], is_active=True)
    return stage_first_issuer(
        reviewer=reviewer,
        publisher=publisher,
        organization=data["organization"],
        charter=charter,
        charter_sha256=data["charter_sha256"],
        artifact_ref=artifact_ref,
        review_due_at=datetime.fromisoformat(data["review_due_at"]),
        reason=data["reason"],
        reviewed_in_process=True,
    )


@transaction.atomic
def stage_first_issuer(*, reviewer, publisher, organization, charter, charter_sha256, artifact_ref,
                       review_due_at, reason, reviewed_in_process=False):
    if reviewed_in_process:
        authorize(reviewer, ROLE_DATA_REVIEWER, processes=("publisher",))
    else:
        authorize(reviewer, ROLE_DATA_REVIEWER)
    authorize(publisher, ROLE_PUBLISHER)
    from .publication import CURSOR
    PublicationCursor.objects.select_for_update().get_or_create(
        environment=CURSOR, defaults={"last_position": 0, "updated_at": timezone.now()},
    )
    if (reviewer.pk == publisher.pk or SourceRegistry.objects.exists() or CatalogObject.objects.exists()
            or organization.get("organization_kind") not in {OrganizationKind.REGULATOR, OrganizationKind.AWARDING_BODY}
            or not isinstance(reason, str) or not reason.strip() or review_due_at <= timezone.now()):
        raise ValidationError("First issuer staging requires two actors, a charter, an eligible issuer, and an empty catalog.")
    anchor = CatalogObject.objects.create(object_kind=Organization.object_kind, state=CatalogState.RETIRED)
    issuer = Organization(id=anchor, **organization)
    validate_record(issuer)
    issuer.save(force_insert=True)
    source = SourceRegistry.objects.create(
        publisher=issuer, source_kind=ISSUER_KIND, source_code="pathup-first-issuer",
        trust_scope={Organization.object_kind: sorted(fields_for(Organization.object_kind))},
        status="approved", rights_code="internal_only", review_due_at=review_due_at,
    )
    document = register_document(
        content=charter, expected_sha256=charter_sha256, source=source, document_key="founding-charter",
        fetched_at=timezone.now(), artifact_ref=artifact_ref, mime_type="application/pdf",
        rights_code="internal_only",
    )
    locator = register_locator(document=document, locator_key="issuer-identity", page=1, section="Issuer identity")
    EditorialAuditLog.objects.create(
        actor=publisher, actor_username=publisher.get_username(), action="v2_first_issuer_staged",
        target_type="core_v2", reason=reason, metadata={"reviewer_id": reviewer.pk, "locator_id": locator.pk,
                                                        "object_key": str(anchor.public_key),
                                                        "content_sha256": charter_sha256},
    )
    return issuer, locator
