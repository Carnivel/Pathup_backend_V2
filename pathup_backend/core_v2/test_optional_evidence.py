from datetime import timedelta
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from cms.models import DataProposal, UserEditorialScope
from cms.proposal_services import (
    CMSError, create_data_proposal, decide_proposal_review, publish_data_proposal, submit_proposal_for_review,
)

from .evidence import (
    VerificationStatus, approve_registry_entry, digest, register_document, register_locator,
    register_url_document, versions_verification_summary,
)
from .governance import AssertionEvidence, CatalogPublication, FieldAssertion, PublicationCursor, RecordVersion
from .models import CatalogObject, Organization, Stream
from .publication import CURSOR
from .test_phase2c import GovernanceFixture


class OptionalEvidenceTests(GovernanceFixture, TestCase):
    def _studio_client(self, user):
        client = APIClient()
        client.force_authenticate(user=user)
        return client

    def test_ten_consecutive_records_without_evidence_default_unverified(self):
        for i in range(10):
            key = str(uuid4())
            payload = {
                "targets": [{
                    "object_key": key,
                    "kind": "stream",
                    "action": "create",
                    "base_version_id": None,
                    "fields": {"code": f"STR{i}", "title": f"Stream {i}"},
                    "claims": {},
                }]
            }
            proposal = self.approve(self.stage_payload(payload))
            result = self.publish(proposal, key=f"ten-{i}")
            self.assertEqual(result["status"], "PUBLISHED")
            version = RecordVersion.objects.filter(object__public_key=key).latest("version_no")
            summary = versions_verification_summary([version])
            self.assertEqual(summary["overall_statuses"][version.pk], VerificationStatus.UNVERIFIED)
            self.assertEqual(summary["field_statuses"][version.pk]["code"], VerificationStatus.UNVERIFIED)
            self.assertEqual(summary["field_statuses"][version.pk]["title"], VerificationStatus.UNVERIFIED)

    def test_modify_verified_field_resets_only_changed_field(self):
        # First publish with both fields verified
        target = self.target()
        key = target["object_key"]
        self.publish(self.approve(self.stage(target)), key="v1-verified")
        v1 = RecordVersion.objects.filter(object__public_key=key).latest("version_no")
        s1 = versions_verification_summary([v1])
        self.assertEqual(s1["overall_statuses"][v1.pk], VerificationStatus.VERIFIED)

        # Update only 'title' without providing new evidence; 'code' is unchanged
        update_payload = {
            "targets": [{
                "object_key": key,
                "kind": "stream",
                "action": "update",
                "base_version_id": v1.pk,
                "fields": {"code": target["fields"]["code"], "title": "Updated Unverified Title"},
                "claims": {},
            }]
        }
        self.publish(self.approve(self.stage_payload(update_payload)), key="v2-partial")
        v2 = RecordVersion.objects.filter(object__public_key=key).latest("version_no")
        s2 = versions_verification_summary([v2])
        self.assertEqual(s2["field_statuses"][v2.pk]["code"], VerificationStatus.VERIFIED)
        self.assertEqual(s2["field_statuses"][v2.pk]["title"], VerificationStatus.UNVERIFIED)
        self.assertEqual(s2["overall_statuses"][v2.pk], VerificationStatus.PARTIALLY_VERIFIED)

    def test_post_publish_attach_evidence_and_rbac_verification(self):
        key = str(uuid4())
        payload = {
            "targets": [{
                "object_key": key,
                "kind": "stream",
                "action": "create",
                "base_version_id": None,
                "fields": {"code": "BIO", "title": "Biotech"},
            }]
        }
        self.publish(self.approve(self.stage_payload(payload)), key="bio-create")
        version = RecordVersion.objects.filter(object__public_key=key).latest("version_no")

        # Create a non-superuser editor with ONLY ROLE_DATA_EDITOR to verify RBAC enforcement
        users = get_user_model()
        strict_editor = users.objects.create(username="strict-editor", is_staff=True, is_superuser=False)
        from django.contrib.auth.models import Group
        group, _ = Group.objects.get_or_create(name="CMS_DataEditor")
        strict_editor.groups.add(group)
        UserEditorialScope.objects.create(user=strict_editor, all_states=True)

        # Editor can attach evidence -> PENDING_VERIFICATION
        editor_client = self._studio_client(strict_editor)
        with override_settings(ROOT_URLCONF="pathup_backend.urls_phase3a", PATHUP_PHASE3A_COMPATIBILITY=True, SETTINGS_MODULE="pathup_backend.settings_v2"):
            res = editor_client.post("/api/cms/studio/catalog-v2/", {
                "operation": "attach_evidence",
                "version_id": version.pk,
                "field_code": "title",
                "locator_id": self.locator.pk,
                "role": "supports",
                "note": "Attached prospectus URL",
            }, format="json")
            self.assertEqual(res.status_code, 200, res.data)
            self.assertEqual(res.data["verification_status"], VerificationStatus.PENDING_VERIFICATION)

            # Editor CANNOT verify a field
            res_denied = editor_client.post("/api/cms/studio/catalog-v2/", {
                "operation": "verify_field",
                "version_id": version.pk,
                "field_code": "title",
                "locator_id": self.locator.pk,
            }, format="json")
            self.assertEqual(res_denied.status_code, 403, res_denied.data)

            # Reviewer CAN verify a field -> VERIFIED
            reviewer_client = self._studio_client(self.reviewer)
            res_ok = reviewer_client.post("/api/cms/studio/catalog-v2/", {
                "operation": "verify_field",
                "version_id": version.pk,
                "field_code": "title",
                "locator_id": self.locator.pk,
                "note": "Confirmed against official source",
            }, format="json")
            self.assertEqual(res_ok.status_code, 200, res_ok.data)
            self.assertEqual(res_ok.data["verification_status"], VerificationStatus.VERIFIED)

        summary = versions_verification_summary([version])
        self.assertEqual(summary["field_statuses"][version.pk]["title"], VerificationStatus.VERIFIED)
        self.assertEqual(summary["field_statuses"][version.pk]["code"], VerificationStatus.UNVERIFIED)

    def test_conflicting_and_outdated_states_and_verification_queue(self):
        target = self.target()
        key = target["object_key"]
        self.publish(self.approve(self.stage(target)), key="conflict-check")
        version = RecordVersion.objects.filter(object__public_key=key).latest("version_no")

        # Add a contradicting evidence edge -> CONFLICTING
        contradiction = register_locator(document=self.document, locator_key="contradict-1", page=9)
        assertion = FieldAssertion.objects.get(version=version, field_code="title")
        AssertionEvidence.objects.create(
            assertion=assertion, locator=contradiction, evidence_role="contradicts", decision_ref="mismatch-1",
        )
        summary = versions_verification_summary([version])
        self.assertEqual(summary["field_statuses"][version.pk]["title"], VerificationStatus.CONFLICTING)
        self.assertEqual(summary["overall_statuses"][version.pk], VerificationStatus.CONFLICTING)

        # Verification queue filter returns this record
        editor_client = self._studio_client(self.editor)
        with override_settings(ROOT_URLCONF="pathup_backend.urls_phase3a", PATHUP_PHASE3A_COMPATIBILITY=True, IS_TEST_DATABASE=True):
            q_res = editor_client.get("/api/cms/studio/catalog-v2/?resource=verification_queue&kind=stream&status=CONFLICTING")
            self.assertEqual(q_res.status_code, 200)
            self.assertTrue(any(row["object_key"] == key for row in q_res.data["results"]))

        # Remove contradiction and suspend source -> OUTDATED
        AssertionEvidence.objects.filter(assertion=assertion, locator=contradiction).delete()
        self.source.status = "suspended"
        self.source.save(update_fields=["status"])
        summary_outdated = versions_verification_summary([version])
        self.assertEqual(summary_outdated["field_statuses"][version.pk]["title"], VerificationStatus.OUTDATED)

    def test_url_document_registration_without_binary_upload(self):
        doc = register_url_document(
            source=self.source,
            canonical_url="https://example.edu/official-fee-notice-2026",
        )
        self.assertEqual(doc.canonical_url, "https://example.edu/official-fee-notice-2026")
        self.assertTrue(doc.artifact_ref.startswith("url:"))
        # Calling again reuses the same SourceDocument
        doc2 = register_url_document(
            source=self.source,
            canonical_url="https://example.edu/official-fee-notice-2026",
        )
        self.assertEqual(doc.pk, doc2.pk)

    def test_cms_proposal_submit_and_approve_without_evidence(self):
        proposal = create_data_proposal(
            target_type=DataProposal.TARGET_COLLEGE,
            action="create",
            actor=self.editor,
            title="New Unverified College",
            proposed_payload={"name": "Sample Institute", "state": "Kerala", "ownership_type": "Private"},
            summary_note="Added without evidence",
        )
        submitted = submit_proposal_for_review(proposal.pk, self.editor)
        self.assertEqual(submitted.status, DataProposal.STATUS_IN_REVIEW)
        approved, _ = decide_proposal_review(
            proposal.pk, self.reviewer, decision=DataProposal.STATUS_APPROVED, review_note="Approved as unverified",
        )
        self.assertEqual(approved.status, DataProposal.STATUS_APPROVED)
