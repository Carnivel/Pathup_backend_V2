from uuid import uuid4

from django.test import SimpleTestCase
from rest_framework.exceptions import ValidationError

from .evidence import digest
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

    def test_allow_same_proposal_route_dependency(self):
        course = new_target("course", {"title": "Example"}, {})
        route = new_target("public_route", {"object_id": course["object_key"]}, {"object_id": {"locator_id": 7}})
        guided_claims({"targets": [course, route]})
        self.assertEqual(route["claims"]["object_id"]["value_digest"], digest(course["object_key"]))
