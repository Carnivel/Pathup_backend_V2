from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase
from rest_framework.exceptions import ValidationError

from cms.models import DataProposal
from cms.services import CMSError

from .evidence import digest
from .proposal import edit, reconcile
from .studio_compatibility import guided_claims


def new_target(kind, fields, claims):
    return {
        "object_key": str(uuid4()), "kind": kind, "action": "create", "base_version_id": None,
        "fields": fields, "claims": claims,
    }


class GuidedClaimTests(SimpleTestCase):
    def test_canonical_decimal_claim(self):
        record = new_target("fee_component", {"amount": "85"}, {"amount": {"locator_id": 12}})
        self.assertEqual(guided_claims({"targets": [record]})["targets"][0]["claims"], {
            "amount": {"value_digest": digest("85.00"), "links": [{"locator_id": 12, "role": "supports"}]},
        })

    def test_explicit_zero_does_not_hash_as_unknown(self):
        record = new_target("fee_component", {"amount": 0}, {"amount": {"locator_id": 12}})
        guided_claims({"targets": [record]})
        self.assertEqual(record["fields"]["amount"], "0.00")
        self.assertNotEqual(record["claims"]["amount"]["value_digest"], digest(None))

    def test_locator_must_reference_a_supplied_field_and_be_a_positive_integer(self):
        for fields, locator in [({}, 12), ({"amount": "85"}, True), ({"amount": "85"}, 0)]:
            with self.subTest(fields=fields, locator=locator), self.assertRaises(ValidationError):
                guided_claims({"targets": [new_target("fee_component", fields, {"amount": {"locator_id": locator}})]})

    def test_reject_more_than_five_guided_targets(self):
        with self.assertRaisesMessage(ValidationError, "maximum of five targets"):
            guided_claims({"targets": [new_target("fee_component", {}, {}) for _ in range(6)]})

    def test_college_course_capacity(self):
        from .proposal import exceeds_guided_limit
        campus = new_target("campus", {}, {})
        offerings = [new_target("offering", {"campus_id": campus["object_key"]}, {}) for _ in range(51)]
        self.assertFalse(exceeds_guided_limit([campus, *offerings[:50]]))
        self.assertTrue(exceeds_guided_limit([campus, *offerings]))
        offerings[0]["fields"]["campus_id"] = "other"
        self.assertTrue(exceeds_guided_limit([campus, *offerings[:5]]))

    def test_allow_same_proposal_route_dependency(self):
        course = new_target("course", {"title": "Example"}, {})
        route = new_target("public_route", {"object_id": course["object_key"]}, {"object_id": {"locator_id": 7}})
        guided_claims({"targets": [course, route]})
        self.assertEqual(route["claims"]["object_id"]["value_digest"], digest(course["object_key"]))


class GuidedProposalConcurrencyTests(SimpleTestCase):
    def _actor(self):
        users = get_user_model()
        return users(pk=1, username="editor", is_staff=True, is_active=True)

    def test_edit_rejects_stale_payload_hash_with_conflict(self):
        proposal = DataProposal(
            pk=10,
            status=DataProposal.STATUS_DRAFT,
            is_frozen=False,
            title="Old title",
            summary_note="Old note",
            payload_hash="current-hash",
            edited_by_user_ids=[1],
        )
        with patch("core_v2.proposal.authorize"):
            with self.assertRaises(CMSError) as ctx:
                edit(
                    proposal,
                    self._actor(),
                    title="New title",
                    note="New note",
                    payload=None,
                    expected_digest="stale-hash",
                )
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(ctx.exception.code, "version_conflict")

    def test_reconcile_rejects_stale_payload_hash_and_forwards_updated_title_and_note(self):
        proposal = DataProposal(
            pk=11,
            status=DataProposal.STATUS_CHANGES_REQUESTED,
            title="Original title",
            summary_note="Original note",
            source_type="studio",
            payload_hash="current-hash",
        )
        actor = self._actor()
        with patch("core_v2.proposal.authorize"):
            with self.assertRaises(CMSError) as ctx:
                reconcile(
                    proposal,
                    actor,
                    {"targets": []},
                    title="Revised title",
                    note="Revised note",
                    expected_digest="stale-hash",
                )
            self.assertEqual(ctx.exception.status_code, 409)

            replacement = DataProposal(pk=12)
            with patch("core_v2.proposal.create_draft", return_value=replacement) as create_mock, \
                    patch("core_v2.proposal.save_proposal_fields"), \
                    patch("core_v2.proposal.audit"):
                child = reconcile(
                    proposal,
                    actor,
                    {"targets": []},
                    title="Revised title",
                    note="Revised note",
                    expected_digest="current-hash",
                )
        self.assertIs(child, replacement)
        create_mock.assert_called_once_with(
            actor,
            {"targets": []},
            title="Revised title",
            note="Revised note",
            source="studio",
            parent=proposal,
        )
        self.assertEqual(proposal.status, DataProposal.STATUS_SUPERSEDED)
