from datetime import timedelta
from hashlib import sha256
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from django.utils import timezone

from cms.models import CoreVersionSnapshot, DataProposal, EditorialAuditLog, UserEditorialScope
from cms.permissions import (
    ROLE_DATA_EDITOR, ROLE_DATA_REVIEWER, ROLE_PUBLISHER, ROLE_SUPER_ADMIN, ROLE_TO_GROUP,
)
from cms.proposal_services import (
    create_data_proposal, decide_proposal_review, publish_data_proposal,
    publish_owner_direct_proposal, submit_proposal_for_review,
)
from cms.services import CMSError

from .evidence import digest, register_document, register_locator
from .governance import CatalogPublication, FieldAssertion, SourceRegistry
from .proposal import authorize_publisher_or_owner, is_authorized_owner_direct_publisher
from .studio_compatibility import CatalogStudio
from .tests import organization


def _grant_role(user, role_name):
    group, _ = Group.objects.get_or_create(name=ROLE_TO_GROUP[role_name])
    user.groups.add(group)


def _stream_payload(code, title, locator_id, *, action="create", object_key=None, base_version_id=None):
    key = object_key or str(uuid4())
    fields = {"code": code, "title": title} if action != "withdraw" else {}
    claims = (
        {
            "code": {"value_digest": digest(code), "links": [{"locator_id": locator_id, "role": "supports"}]},
            "title": {"value_digest": digest(title), "links": [{"locator_id": locator_id, "role": "supports"}]},
        }
        if action != "withdraw"
        else {}
    )
    return {
        "targets": [{
            "object_key": key,
            "kind": "stream",
            "action": action,
            "base_version_id": base_version_id,
            "fields": fields,
            "claims": claims,
        }]
    }


@override_settings(
    PATHUP_V2_OWNER_DIRECT_PUBLISH_ENABLED=True,
    PATHUP_V2_OWNER_DIRECT_PUBLISH_ACCOUNT="owner_admin",
)
class OwnerDirectPublishTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model()
        cls.owner = users.objects.create(username="owner_admin", is_staff=True, is_superuser=False)
        cls.other_super = users.objects.create(username="other_super", is_staff=True, is_superuser=True)
        cls.editor = users.objects.create(username="std_editor", is_staff=True, is_superuser=False)
        cls.reviewer = users.objects.create(username="std_reviewer", is_staff=True, is_superuser=False)
        cls.publisher = users.objects.create(username="std_publisher", is_staff=True, is_superuser=False)

        _grant_role(cls.owner, ROLE_SUPER_ADMIN)
        _grant_role(cls.owner, ROLE_DATA_EDITOR)
        _grant_role(cls.owner, ROLE_PUBLISHER)

        _grant_role(cls.other_super, ROLE_SUPER_ADMIN)
        _grant_role(cls.other_super, ROLE_DATA_EDITOR)
        _grant_role(cls.other_super, ROLE_DATA_REVIEWER)
        _grant_role(cls.other_super, ROLE_PUBLISHER)

        _grant_role(cls.editor, ROLE_DATA_EDITOR)
        _grant_role(cls.reviewer, ROLE_DATA_REVIEWER)
        _grant_role(cls.publisher, ROLE_PUBLISHER)

        for user in (cls.owner, cls.other_super, cls.editor, cls.reviewer, cls.publisher):
            UserEditorialScope.objects.create(user=user, all_states=True)

    def setUp(self):
        self.addCleanup(patch.stopall)
        patch("core_v2.services.require_disposable_database", return_value=None).start()
        patch("core_v2.proposal.require_disposable_database", return_value=None).start()
        issuer = organization("Owner test regulator", "regulator")
        self.source = SourceRegistry.objects.create(
            publisher=issuer,
            source_code=f"src-{uuid4().hex[:8]}",
            source_kind="regulator",
            trust_scope={"stream": ["code", "title"]},
            status="approved",
            rights_code="citation",
            review_due_at=timezone.now() + timedelta(days=30),
        )
        content = b"owner direct publish fixture"
        self.document = register_document(
            content=content,
            expected_sha256=sha256(content).hexdigest(),
            source=self.source,
            document_key=f"doc-{uuid4().hex[:8]}",
            fetched_at=timezone.now(),
            artifact_ref="test/owner-direct",
            mime_type="text/plain",
            rights_code="citation",
        )
        self.locator = register_locator(document=self.document, locator_key="p1", page=1)

    @override_settings(PATHUP_V2_OWNER_DIRECT_PUBLISH_ENABLED=False)
    def test_disabled_by_default_blocks_owner_direct_publish(self):
        self.assertFalse(is_authorized_owner_direct_publisher(self.owner))
        self.assertFalse(CatalogStudio.capabilities(self.owner)["owner_direct_publish"])
        proposal = create_data_proposal(
            target_type="core_v2", action="update", actor=self.owner,
            title="Disabled check", proposed_payload=_stream_payload("ENG", "Engineering", self.locator.pk),
        )
        with self.assertRaises(CMSError) as ctx:
            publish_owner_direct_proposal(
                proposal.pk, self.owner,
                idempotency_key=f"key-{uuid4().hex}", expected_digest=proposal.payload_hash,
                override_reason="Should fail while disabled",
            )
        self.assertEqual(ctx.exception.status_code, 403)

    def test_non_owner_superuser_and_multi_role_user_cannot_direct_publish(self):
        self.assertFalse(is_authorized_owner_direct_publisher(self.other_super))
        self.assertFalse(CatalogStudio.capabilities(self.other_super)["owner_direct_publish"])
        proposal = create_data_proposal(
            target_type="core_v2", action="update", actor=self.other_super,
            title="Other super check", proposed_payload=_stream_payload("MED", "Medicine", self.locator.pk),
        )
        with self.assertRaises(CMSError) as ctx:
            publish_owner_direct_proposal(
                proposal.pk, self.other_super,
                idempotency_key=f"key-{uuid4().hex}", expected_digest=proposal.payload_hash,
                override_reason="Unauthorized superuser attempt",
            )
        self.assertEqual(ctx.exception.status_code, 403)

    def test_owner_can_direct_publish_draft_with_audit_and_no_fabricated_review(self):
        self.assertTrue(CatalogStudio.capabilities(self.owner)["owner_direct_publish"])
        payload = _stream_payload("SCI", "Science", self.locator.pk)
        proposal = create_data_proposal(
            target_type="core_v2", action="update", actor=self.owner,
            title="Owner draft stream", proposed_payload=payload,
        )
        result = publish_owner_direct_proposal(
            proposal.pk, self.owner,
            idempotency_key=f"owner-{proposal.pk}-1", expected_digest=proposal.payload_hash,
            override_reason="Owner verified initial catalog stream",
        )
        self.assertEqual(result["status"], "PUBLISHED")
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, DataProposal.STATUS_PUBLISHED)
        self.assertIsNone(proposal.reviewed_by)
        self.assertIsNone(proposal.reviewed_at)
        self.assertEqual(proposal.published_by_id, self.owner.pk)

        pub = CatalogPublication.objects.get(pk=result["publication_id"])
        self.assertEqual(pub.change_reason, "Owner verified initial catalog stream")
        snapshot = CoreVersionSnapshot.objects.get(proposal=proposal)
        self.assertEqual(snapshot.source, "v2_owner_direct_publish")
        assertion = FieldAssertion.objects.filter(version__publication=pub).first()
        self.assertEqual(assertion.method_code, "cms_owner_direct_publish")
        audit = EditorialAuditLog.objects.get(proposal_id=proposal.pk, action="v2_proposal_owner_direct_published")
        self.assertEqual(audit.metadata["publication_method"], "owner_direct_publish")
        self.assertEqual(audit.metadata["prior_status"], DataProposal.STATUS_DRAFT)
        self.assertEqual(audit.metadata["override_reason"], "Owner verified initial catalog stream")

    def test_owner_can_direct_publish_in_review_and_changes_requested_and_withdraw(self):
        key = str(uuid4())
        p1 = create_data_proposal(
            target_type="core_v2", action="update", actor=self.editor,
            title="In review proposal", proposed_payload=_stream_payload("ART", "Arts", self.locator.pk, object_key=key),
        )
        submit_proposal_for_review(p1.pk, self.editor)
        res1 = publish_owner_direct_proposal(
            p1.pk, self.owner,
            idempotency_key=f"owner-{p1.pk}-1", expected_digest=p1.payload_hash,
            override_reason="Owner publishing pending review item",
        )
        self.assertEqual(res1["status"], "PUBLISHED")

        # Changes requested then owner direct publish withdraw
        snap = CoreVersionSnapshot.objects.get(proposal=p1)
        p2 = create_data_proposal(
            target_type="core_v2", action="update", actor=self.editor,
            title="Withdraw stream",
            proposed_payload=_stream_payload("", "", self.locator.pk, action="withdraw", object_key=key,
                                         base_version_id=snap.snapshot_data["record_version_id"]),
        )
        submit_proposal_for_review(p2.pk, self.editor)
        decide_proposal_review(p2.pk, self.reviewer, decision=DataProposal.STATUS_CHANGES_REQUESTED, review_note="Needs check")
        res2 = publish_owner_direct_proposal(
            p2.pk, self.owner,
            idempotency_key=f"owner-{p2.pk}-1", expected_digest=p2.payload_hash,
            override_reason="Owner withdrawing discontinued stream",
        )
        self.assertEqual(res2["status"], "PUBLISHED")

    def test_non_studio_proposal_blocked_for_owner_direct_publish(self):
        proposal = create_data_proposal(
            target_type="core_v2", action="update", actor=self.owner,
            title="Automated import", proposed_payload=_stream_payload("COM", "Commerce", self.locator.pk),
        )
        DataProposal.objects.filter(pk=proposal.pk).update(source_type="csv_import")
        with self.assertRaises(CMSError) as ctx:
            publish_owner_direct_proposal(
                proposal.pk, self.owner,
                idempotency_key=f"owner-{proposal.pk}-1", expected_digest=proposal.payload_hash,
                override_reason="Attempted bypass on automated source",
            )
        self.assertEqual(ctx.exception.status_code, 403)

    def test_requires_override_reason_and_evidence(self):
        proposal = create_data_proposal(
            target_type="core_v2", action="update", actor=self.owner,
            title="Short reason", proposed_payload=_stream_payload("LAW", "Law", self.locator.pk),
        )
        with self.assertRaises(ValidationError):
            publish_owner_direct_proposal(
                proposal.pk, self.owner,
                idempotency_key=f"owner-{proposal.pk}-1", expected_digest=proposal.payload_hash,
                override_reason="no",
            )
        no_evidence = {
            "targets": [{
                "object_key": str(uuid4()), "kind": "stream", "action": "create",
                "base_version_id": None, "fields": {"code": "DES", "title": "Design"}, "claims": {},
            }]
        }
        p_unverified = create_data_proposal(
            target_type="core_v2", action="update", actor=self.owner,
            title="Optional evidence direct publish", proposed_payload=no_evidence,
        )
        res = publish_owner_direct_proposal(
            p_unverified.pk, self.owner,
            idempotency_key=f"owner-{p_unverified.pk}-1", expected_digest=p_unverified.payload_hash,
            override_reason="Valid length reason",
        )
        self.assertEqual(res["status"], "PUBLISHED")

        bad_digest = {
            "targets": [{
                "object_key": str(uuid4()), "kind": "stream", "action": "create",
                "base_version_id": None, "fields": {"code": "BAD", "title": "Bad"},
                "claims": {"code": {"value_digest": "0" * 64, "links": [{"locator_id": self.locator.pk, "role": "supports"}]}},
            }]
        }
        p_bad = create_data_proposal(
            target_type="core_v2", action="update", actor=self.owner,
            title="Invalid digest", proposed_payload=bad_digest,
        )
        with self.assertRaises(ValidationError):
            publish_owner_direct_proposal(
                p_bad.pk, self.owner,
                idempotency_key=f"owner-{p_bad.pk}-1", expected_digest=p_bad.payload_hash,
                override_reason="Valid length reason",
            )

    def test_standard_governed_workflow_preserved_and_owner_cannot_bypass_via_standard_publish(self):
        p_own = create_data_proposal(
            target_type="core_v2", action="update", actor=self.owner,
            title="Standard self publish blocked", proposed_payload=_stream_payload("ARC", "Architecture", self.locator.pk),
        )
        with self.assertRaises(CMSError) as ctx:
            publish_data_proposal(
                p_own.pk, self.owner,
                idempotency_key=f"std-{p_own.pk}-1", expected_digest=p_own.payload_hash,
            )
        self.assertEqual(ctx.exception.status_code, 403)

        # Normal 3-role governed flow works intact
        p_std = create_data_proposal(
            target_type="core_v2", action="update", actor=self.editor,
            title="Standard governed", proposed_payload=_stream_payload("PHM", "Pharmacy", self.locator.pk),
        )
        submit_proposal_for_review(p_std.pk, self.editor)
        decide_proposal_review(p_std.pk, self.reviewer, decision=DataProposal.STATUS_APPROVED, review_note="Verified")
        res = publish_data_proposal(
            p_std.pk, self.publisher,
            idempotency_key=f"std-{p_std.pk}-1", expected_digest=p_std.payload_hash,
        )
        self.assertEqual(res["status"], "PUBLISHED")

    def test_authorize_publisher_or_owner_allows_owner_and_blocks_editor(self):
        authorize_publisher_or_owner(self.owner, processes=("prepare",))
        authorize_publisher_or_owner(self.publisher, processes=("projector",))
        with self.assertRaises(CMSError) as ctx:
            authorize_publisher_or_owner(self.editor, processes=("prepare",))
        self.assertEqual(ctx.exception.status_code, 403)
