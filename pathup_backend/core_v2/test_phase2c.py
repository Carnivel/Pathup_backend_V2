from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from hashlib import sha256
import hmac
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connections, transaction
from django.test import TestCase, TransactionTestCase
from django.utils import timezone

from cms.models import (
    ArticleRevision, CoreVersionSnapshot, DataProposal, DeliveryOutboxEvent, EditorialArticle,
    EducationalDataSnapshot, UserEditorialScope,
)
from cms.proposal_services import (
    create_data_proposal, decide_proposal_review, publish_data_proposal, reconcile_conflicted_proposal,
    submit_proposal_for_review,
)
from cms.services import CMSError

from .bootstrap import stage_first_issuer
from .delivery import deliver
from .evidence import canonical_bytes, canonical_value, digest, register_document, register_locator
from .governance import (
    CatalogPublication, EffectiveSelection, FieldAssertion, MergeDecision, PublishedRelease,
    RecordVersion, SourceRegistry,
)
from .handoff import Producer, receive
from .models import CatalogObject, Stream
from .publication import historical_snapshot, selected_version, timeline
from .releases import activate, budget_page, budget_rows, public_release, rebuild, set_source_status
from .tests import organization


class GovernanceFixture:
    @classmethod
    def setUpTestData(cls):
        users = get_user_model()
        cls.editor, cls.reviewer, cls.publisher = [
            users.objects.create(username=f"phase2c-{role}", is_staff=True, is_superuser=True)
            for role in ("editor", "reviewer", "publisher")
        ]
        for user in (cls.editor, cls.reviewer, cls.publisher):
            UserEditorialScope.objects.create(user=user, all_states=True)

    def setUp(self):
        issuer = organization("Synthetic regulator", "regulator")
        self.source = SourceRegistry.objects.create(
            publisher=issuer, source_code="fixture", source_kind="regulator",
            trust_scope={"stream": ["code", "title"], "discipline": ["stream_id", "code", "title"]},
            status="approved", rights_code="citation", review_due_at=timezone.now() + timedelta(days=30),
        )
        content = b"synthetic governance fixture"
        self.document = register_document(
            content=content, expected_sha256=sha256(content).hexdigest(), source=self.source,
            document_key="digest-test", fetched_at=timezone.now(), artifact_ref="test/digest-test",
            mime_type="text/plain", rights_code="citation",
        )
        self.locator = register_locator(document=self.document, locator_key="one", page=1, row_no=2)

    def target(self, kind="stream", *, key=None, action="create", base=None, fields=None, **extra):
        if fields is None:
            fields = {"code": "science", "title": "Science"}
        return {
            "object_key": key or str(uuid4()), "kind": kind, "action": action, "base_version_id": base,
            "fields": fields, "claims": {field: {"value_digest": digest(value), "links": [
                {"locator_id": self.locator.pk, "role": "supports"},
            ]} for field, value in fields.items()}, **extra,
        }

    def stage(self, *targets):
        return self.stage_payload({"targets": list(targets)})

    def stage_payload(self, payload):
        proposal = create_data_proposal(target_type="core_v2", actor=self.editor, action="update",
                                        title="Synthetic governance proposal", proposed_payload=payload)
        return submit_proposal_for_review(proposal.pk, self.editor)

    def approve(self, proposal):
        return decide_proposal_review(proposal.pk, self.reviewer, decision=DataProposal.STATUS_APPROVED,
                                      review_note="Verified synthetic source.")[0]

    def publish(self, proposal, key=None):
        return publish_data_proposal(proposal.pk, self.publisher, idempotency_key=key or f"test-{proposal.pk}",
                                     expected_digest=proposal.payload_hash)

class GovernanceTests(GovernanceFixture, TestCase):
    def test_missing_evidence_allowed_and_wrong_digest_rejected(self):
        from .evidence import VerificationStatus, versions_verification_summary
        from .governance import RecordVersion

        target = self.target()
        target["claims"].pop("code")
        pub_result = self.publish(self.approve(self.stage(target)))
        self.assertEqual(pub_result["status"], "PUBLISHED")
        version = RecordVersion.objects.filter(object__public_key=target["object_key"]).latest("version_no")
        summary = versions_verification_summary([version])
        self.assertEqual(summary["field_statuses"][version.pk]["code"], VerificationStatus.UNVERIFIED)
        self.assertEqual(summary["field_statuses"][version.pk]["title"], VerificationStatus.VERIFIED)

        bad_target = self.target()
        bad_target["claims"]["code"] = {"value_digest": "0" * 64, "links": [{"locator_id": self.locator.pk, "role": "supports"}]}
        with self.assertRaises(ValidationError):
            self.approve(self.stage(bad_target))
        with self.assertRaises(ValidationError):
            register_document(content=b"wrong", expected_sha256="0" * 64)

    def test_independent_review_and_publish_roles(self):
        proposal = self.stage(self.target())
        with self.assertRaises(CMSError):
            decide_proposal_review(proposal.pk, self.editor, decision=DataProposal.STATUS_APPROVED,
                                   review_note="This is my own proposal.")
        self.approve(proposal)
        with self.assertRaises(CMSError):
            publish_data_proposal(proposal.pk, self.reviewer, idempotency_key="different-actor",
                                  expected_digest=proposal.payload_hash)
        self.assertFalse(CatalogPublication.objects.exists())

    def test_suspension_after_approval_rolls_back_publication(self):
        proposal = self.approve(self.stage(self.target()))
        self.source.status = "suspended"
        self.source.save(update_fields=["status"])
        with self.assertRaises(ValidationError):
            self.publish(proposal)
        self.assertFalse(CatalogPublication.objects.exists())
        self.assertFalse(Stream.objects.exists())

    def test_expired_evidence_and_unresolved_contradiction(self):
        target = self.target()
        contradiction = register_locator(document=self.document, locator_key="contradiction", page=3)
        target["claims"]["title"]["links"].append({"locator_id": contradiction.pk, "role": "contradicts"})
        with self.assertRaises(ValidationError):
            self.approve(self.stage(target))
        target["claims"]["title"]["links"][-1]["decision_ref"] = "Line displaced by signed correction"
        proposal = self.approve(self.stage(target))
        self.source.review_due_at = timezone.now() - timedelta(seconds=1)
        self.source.save(update_fields=["review_due_at"])
        with self.assertRaises(ValidationError):
            self.publish(proposal)

    def test_same_object_constraint_rejects_another_versions_selection(self):
        first, second = [self.target(fields={"code": code, "title": code}) for code in ("first", "second")]
        self.publish(self.approve(self.stage(first, second)))
        a, b = [RecordVersion.objects.get(object__public_key=target["object_key"]) for target in (first, second)]
        with self.assertRaises(IntegrityError), transaction.atomic():
            EffectiveSelection.objects.create(object=a.object, version=b, selected_by_publication=a.publication,
                                              valid_from=timezone.now() + timedelta(days=1))

    def test_historical_cms_rendering_preserves_unresolved_ids_and_frozen_content(self):
        from .cms_history import core_version_snapshot, frozen_article
        target = self.target()
        self.publish(self.approve(self.stage(target)))
        mirror = CoreVersionSnapshot.objects.get(target_type="core_v2")
        self.assertEqual(core_version_snapshot(mirror)["fields"]["title"], "Science")
        article = EditorialArticle.objects.create(slug="historical-synthetic")
        revision = ArticleRevision.objects.create(
            article=article, revision_number=1, proposed_slug="historical-synthetic", title="Frozen title",
            is_frozen=True, body_blocks=[{"type": "paragraph", "text": "An older editorial reference."}],
        )
        reference = EducationalDataSnapshot.objects.create(
            article=article, revision=revision, block_id="synthetic", entity_type="college",
            entity_id=123456, snapshot_payload={"name": "Historical name"},
        )
        rendered = frozen_article(revision)
        self.assertEqual(rendered["body_blocks"], revision.body_blocks)
        self.assertEqual(rendered["educational_snapshots"],
                         [{"legacy_entity_id": reference.entity_id, "legacy_payload": reference.snapshot_payload,
                           "verified_core_v2": False}])

    def test_multi_target_historical_dependencies_and_replay(self):
        stream = self.target()
        discipline = self.target("discipline", fields={"stream_id": stream["object_key"],
                                                       "code": "math", "title": "Mathematics"})
        proposal = self.approve(self.stage(discipline, stream))
        result = self.publish(proposal)
        self.assertTrue(self.publish(proposal)["replay"])
        with self.assertRaises(ValidationError):
            self.publish(proposal, "other-key")
        self.assertEqual(DeliveryOutboxEvent.objects.filter(event_type="core_v2_publication").count(), 1)
        anchor = CatalogObject.objects.get(public_key=stream["object_key"])
        prior = RecordVersion.objects.get(object=anchor)
        child = RecordVersion.objects.get(object__public_key=discipline["object_key"])
        update = self.target(key=stream["object_key"], action="update", base=prior.pk,
                             fields={"title": "Natural Science"})
        self.publish(self.approve(self.stage(update)))
        frozen = historical_snapshot(child)["dependencies"][0]["snapshot"]["fields"]
        self.assertEqual(frozen["title"], "Science")
        self.assertEqual(Stream.objects.get(pk=anchor.pk).title, "Natural Science")
        self.assertEqual(FieldAssertion.objects.filter(version__object=anchor).count(), 4)
        self.assertEqual(result["position"], 1)

    def test_bitemporal_correction_and_future_activation(self):
        target = self.target()
        self.publish(self.approve(self.stage(target)))
        anchor = CatalogObject.objects.get(public_key=target["object_key"])
        prior = RecordVersion.objects.get(object=anchor)
        start = prior.effective_from + timedelta(microseconds=1)
        end = start + timedelta(microseconds=1)
        correction = self.target(key=target["object_key"], action="update", base=prior.pk,
                                 fields={"title": "Corrected"}, effective_from=canonical_value(start),
                                 effective_to=canonical_value(end))
        self.publish(self.approve(self.stage(correction)))
        self.assertEqual(len(timeline(anchor.pk)), 3)
        self.assertEqual(selected_version(anchor.pk, start).typed_snapshot["fields"]["title"], "Corrected")
        self.assertEqual(selected_version(anchor.pk, start, recorded_position=1).pk, prior.pk)
        self.assertEqual(selected_version(anchor.pk, end).pk, prior.pk)
        future = timezone.now() + timedelta(days=2)
        update = self.target(key=target["object_key"], action="update",
                             base=RecordVersion.objects.get(object=anchor, version_no=2).pk,
                             fields={"title": "Future"}, effective_from=canonical_value(future))
        self.publish(self.approve(self.stage(update)))
        self.assertEqual(Stream.objects.get(pk=anchor.pk).title, "Science")
        self.assertEqual(selected_version(anchor.pk, future).typed_snapshot["fields"]["title"], "Future")
        scheduled = rebuild(self.publisher, at=future)
        with self.assertRaises(ValidationError):
            activate(self.publisher, scheduled.release_key)
        with patch("core_v2.releases.timezone.now", return_value=future):
            activate(self.publisher, scheduled.release_key)
            self.assertEqual(public_release().pk, scheduled.pk)

    def test_rollback_after_outbox_failure(self):
        proposal = self.approve(self.stage(self.target()))
        with patch("core_v2.publication._enqueue", side_effect=RuntimeError("synthetic failure")):
            with self.assertRaises(RuntimeError):
                self.publish(proposal)
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, DataProposal.STATUS_APPROVED)
        self.assertFalse(CatalogPublication.objects.exists())
        self.assertEqual(self.publish(proposal)["position"], 1)

    def test_handoff_checks_signatures_scopes_sources_and_replay(self):
        actor = get_user_model().objects.create(username="synthetic-research")
        producer = Producer("synthetic", b"u" * 48, actor.pk, frozenset({"stream"}))
        target = self.target()
        envelope = {"producer": producer.name, "candidate_id": "test", "candidate_revision": 1,
                    "idempotency_key": "research-1", "proposal": {"targets": [target]}, "validation": {},
                    "sources": [{"locator_id": self.locator.pk, "source_code": self.source.source_code,
                                 "document_key": self.document.document_key, "locator_key": self.locator.locator_key,
                                 "content_sha256": self.document.content_sha256, "excerpt_digest": None}]}
        issued_at = canonical_value(timezone.now())

        def send():
            body = canonical_bytes(envelope)
            signature = hmac.new(producer.secret, issued_at.encode() + b"\n" + body, sha256).hexdigest()
            return receive(body, producer=producer, issued_at=issued_at, signature=signature)

        result = send()
        self.assertEqual(result["code"], "draft_received")
        self.assertEqual(DataProposal.objects.get(pk=result["proposal_id"]).status, "DRAFT")
        self.assertTrue(send()["replay"])
        envelope["validation"] = {"changed": "request"}
        self.assertEqual(send()["code"], "replay_conflict")
        envelope["candidate_revision"], envelope["idempotency_key"] = 2, "research-2"
        envelope["sources"][0]["content_sha256"] = "0" * 64
        self.assertEqual(send()["code"], "invalid_payload")
        target["kind"] = "discipline"
        self.assertEqual(send()["code"], "producer_forbidden")
        self.assertEqual(receive(b"{}", producer=producer, issued_at=issued_at,
                                 signature="0" * 64)["code"], "authentication_failed")
        self.assertFalse(Stream.objects.exists())

    def test_outbox_retries_failed_side_effect_and_waits_for_predecessor(self):
        for i in (1, 2):
            target = self.target(fields={"code": f"science-{i}", "title": f"Science {i}"})
            self.publish(self.approve(self.stage(target)))
        event_one, event_two = DeliveryOutboxEvent.objects.filter(event_type="core_v2_publication").order_by("id")
        effects = set()

        def dispatch(release, deadline):
            effects.add(release.commit_position)

        def crash_after_dispatch(release, deadline):
            dispatch(release, deadline)
            raise RuntimeError("Synthetic failure after dispatch")

        self.assertFalse(deliver(event_two.pk, apply_generation=dispatch)["succeeded"])
        self.assertEqual(effects, set())
        self.assertFalse(deliver(event_one.pk, apply_generation=crash_after_dispatch)["succeeded"])
        self.assertEqual(effects, {1})
        DeliveryOutboxEvent.objects.filter(pk__in=[event_one.pk, event_two.pk]).update(next_retry_at=timezone.now())
        self.assertTrue(deliver(event_one.pk, apply_generation=dispatch)["succeeded"])
        self.assertTrue(deliver(event_one.pk, apply_generation=crash_after_dispatch)["succeeded"])
        self.assertTrue(deliver(event_two.pk, apply_generation=dispatch)["succeeded"])
        self.assertEqual(effects, {1, 2})
        target = self.target(fields={"code": "science-3", "title": "Science 3"})
        self.publish(self.approve(self.stage(target)))
        event_three = DeliveryOutboxEvent.objects.get(dedupe_key="core-v2:3")
        event_three.max_attempts = 1
        event_three.save(update_fields=["max_attempts"])
        self.assertEqual(deliver(event_three.pk, apply_generation=crash_after_dispatch)["outcome"], "dead_letter")
        self.assertTrue(deliver(event_three.pk, apply_generation=dispatch, replay_dead_letter=True,
                                initiated_by=self.publisher)["succeeded"])

    def test_merge_requires_explicit_resolution_and_preserves_anchors_on_compensation(self):
        self.source.trust_scope = {"organization": ["organization_kind", "legal_name", "display_name",
                                                   "normalized_name", "country_code", "merge_identity"]}
        self.source.save(update_fields=["trust_scope"])
        targets = [self.target("organization", fields={"organization_kind": "institution", "legal_name": label,
                                                       "display_name": label, "normalized_name": label.lower(),
                                                       "country_code": "IN"}) for label in ("Duplicate", "Survivor")]
        self.publish(self.approve(self.stage(*targets)))
        key, survivor = (target["object_key"] for target in targets)
        initial = RecordVersion.objects.get(object__public_key=key)
        withdrawal = self.target("organization", key=key, action="withdraw", base=initial.pk, fields={})
        identity = {"loser": key, "survivor": survivor}
        merge = {**identity, "reason": "Synthetic duplicates share verified identity.", "claim": {
            "value_digest": digest(identity), "links": [{"locator_id": self.locator.pk, "role": "supports"}]}}
        result = self.publish(self.approve(self.stage_payload({"targets": [withdrawal], "merge": merge})))
        decision = MergeDecision.objects.get(publication_id=result["publication_id"])
        decision.loser.refresh_from_db()
        self.assertEqual(decision.loser.state, "merged")
        withdrawn = RecordVersion.objects.get(object=decision.loser, version_no=2)
        compensation = self.target("organization", key=key, action="restore", base=withdrawn.pk, fields={},
                                   restore_version_id=initial.pk)
        self.publish(self.approve(self.stage_payload({"targets": [compensation],
                                                     "reverts_publication_id": result["publication_id"]})))
        decision.loser.refresh_from_db()
        self.assertEqual(decision.loser.state, "active")
        self.assertEqual(RecordVersion.objects.filter(object=decision.loser).count(), 3)

    def test_fee_release_scopes_pin_history_and_fail_closed_on_suspension(self):
        from colleges.models import Career
        from .academic import AcademicYear
        from .fee_math import compare_required_fees
        from .governance import CareerCourse, CorrectionReport, PublicFeeProjection
        from .proposal import fields_for
        from .services import TYPED_RECORDS

        self.source.trust_scope = {kind: sorted(fields_for(kind)) for kind in TYPED_RECORDS}
        self.source.trust_scope["course"] += ["career_link"]
        self.source.save(update_fields=["trust_scope"])
        domain = {}

        def add(key, object_kind, **fields):
            domain[key] = self.target(object_kind, fields=fields)
            return domain[key]["object_key"]

        org = add("org", "organization", organization_kind="institution", legal_name="Synthetic School",
                  display_name="Synthetic School", normalized_name="synthetic school", country_code="IN")
        country = add("country", "geography", kind="country", code_system="fixture", external_code="IN", label="India")
        state = add("state", "geography", kind="state", code_system="fixture",
                    external_code="KL", label="Kerala", parent_id=country)
        campus = add("campus", "campus", organization_id=org, campus_code="main", display_name="Main Campus",
                     ownership_type="private", country_id=country, state_id=state)
        stream = add("stream", "stream", code="stem", title="STEM")
        discipline = add("discipline", "discipline", stream_id=stream, code="cs", title="Computer Science")
        degree = add("degree", "degree", code="bsc", title="BSc", qualification_level="undergraduate", award_type="bachelor")
        course = add("course", "course", degree_id=degree, discipline_id=discipline, title="BSc Computer Science")
        offerings = [add(f"offering-{i}", "offering", campus_id=campus, course_id=course, mode_code=mode,
                         delivery_variant_code="standard", offering_status="active")
                     for i, mode in enumerate(("full_time", "part_time"))]
        year = add("year", "academic_year", start_year=2026, end_year=2027)
        audience = add("audience", "fee_audience", authority_id=org, scheme_code="common", category_scope="all",
                       residency_scope="all", label="Common", definition="Explicit common tariff")
        career = Career.objects.create(career_name="Synthetic engineering career")
        link = {"career_id": career.pk, "course_key": course, "link_kind": "entry", "active": True}
        self.publish(self.approve(self.stage_payload({"targets": list(domain.values()), "career_links": [
            {**link, "claim": {"value_digest": digest(link), "links": [
                {"locator_id": self.locator.pk, "role": "supports"}]}}]})))
        self.assertEqual(CareerCourse.objects.get(career=career).course.pk,
                         CatalogObject.objects.get(public_key=course).pk)
        year_id = AcademicYear.objects.get(id__public_key=year).pk
        domain.clear()
        add("policy", "fee_display_policy", academic_year_id=year, fee_audience_id=audience,
            cohort_rule=f"cohort:{year}", study_year_rule="year-1", measurement_basis="annual",
            policy_version=1, scope_key=f"{year_id}:common-year-1", effective_from="2026-01-01")
        for i, offering in enumerate(offerings):
            schedule = add(f"schedule-{i}", "fee_schedule", offering_id=offering, academic_year_id=year,
                           cohort_year_id=year, fee_audience_id=audience, study_year_scope="year-1",
                           tariff_code="standard", effective_from="2026-01-01", currency="INR")
            add(f"tuition-{i}", "fee_component", schedule_id=schedule, component_code="tuition", variant_code="main",
                billing_unit="semester", cadence_count=2, required_flag=True, refundable_flag=False,
                status="known", amount=f"{11000 + 2000 * i}.00")
            add(f"deposit-{i}", "fee_component", schedule_id=schedule, component_code="deposit", variant_code="main",
                billing_unit="one_time", required_flag=True, refundable_flag=True, status="known", amount="500.00")
        campus_version = RecordVersion.objects.get(object__public_key=campus)
        correction = CorrectionReport.objects.create(
            campus_id=campus_version.object_id, field_name="display_name", current_value="Main Campus",
            suggested_value="Central Campus", status="pending", created_at=timezone.now(),
        )
        domain["campus-update"] = self.target("campus", key=campus, action="update", base=campus_version.pk,
                                              fields={"display_name": "Central Campus"})
        self.publish(self.approve(self.stage_payload({"targets": list(domain.values()), "correction_id": correction.pk})))
        correction.refresh_from_db()
        self.assertEqual(correction.status, "resolved")
        release = PublishedRelease.objects.get(commit_position=2)
        self.assertIsNone(public_release(release.release_key))
        activate(self.publisher, release.release_key)
        audience_id = CatalogObject.objects.get(public_key=audience).pk
        query = {"academic_year_id": year_id, "audience_id": audience_id, "currency": "INR", "fee_basis": "annual",
                 "cohort_year_id": year_id, "study_year_scope": "year-1", "maximum": 30000}
        rows = list(budget_rows(release.release_key, **query))
        normalized = compare_required_fees([row.schedule for row in rows], basis="annual", as_of=timezone.localdate())
        self.assertEqual(tuple(row.annual_amount for row in rows), normalized)
        self.assertEqual(normalized, (22000, 26000))
        page = budget_page(release.release_key, limit=1, **query)
        self.assertEqual(page["items"][0][0], 22000)
        self.assertEqual(budget_page(release.release_key, limit=1, after=page["next"], **query)["items"][0][0], 26000)
        self.assertFalse(budget_rows(release.release_key, **{**query, "study_year_scope": "year-2"}).exists())
        self.assertEqual(PublicFeeProjection.objects.filter(release=release).count(), 2)
        self.source.trust_scope["offering"] += ["merge_identity"]
        self.source.save(update_fields=["trust_scope"])
        loser = RecordVersion.objects.get(object__public_key=offerings[0])
        loser_schedule = RecordVersion.objects.get(object__public_key=domain["schedule-0"]["object_key"])
        identities = {"loser": offerings[0], "survivor": offerings[1]}
        merge = {**identities, "reason": "Synthetic conflicting tariffs", "claim": {
            "value_digest": digest(identities), "links": [{"locator_id": self.locator.pk, "role": "supports"}],
        }}
        withdrawal = self.target("offering", key=offerings[0], action="withdraw", base=loser.pk, fields={})
        with self.assertRaises(ValidationError):
            self.approve(self.stage_payload({"targets": [withdrawal], "merge": merge}))
        retarget = self.target("fee_schedule", key=domain["schedule-0"]["object_key"], action="update",
                               base=loser_schedule.pk, fields={"offering_id": offerings[1]})
        collision = self.approve(self.stage_payload({"targets": [withdrawal, retarget], "merge": merge}))
        with self.assertRaises(ValidationError):
            self.publish(collision)
        self.assertEqual(CatalogPublication.objects.count(), 2)
        self.assertEqual(CatalogObject.objects.get(pk=loser.object_id).state, "active")
        if settings.MEILISEARCH_MASTER_KEY:
            from colleges.search_service import get_meilisearch_client
            from .generation_effects import sync_generation
            events = DeliveryOutboxEvent.objects.filter(event_type="core_v2_publication").order_by("id")
            for event in events:
                self.assertTrue(deliver(event.pk, apply_generation=sync_generation)["succeeded"])
            self.assertEqual(cache.get(f"public_generation:{release.release_key}"), release.selection_manifest_hash)
            index = get_meilisearch_client().get_index(f"pathup_v2_test_{release.release_key.hex}_offerings")
            self.assertEqual(index.get_stats().number_of_documents, 2)
        set_source_status(self.publisher, self.source.pk, "suspended")
        self.assertIsNone(public_release(release.release_key))
        self.assertFalse(budget_rows(release.release_key, **query).exists())


class BootstrapTests(GovernanceFixture, TestCase):
    def setUp(self):
        pass

    def test_first_issuer_requires_frozen_charter_evidence(self):
        content = b"synthetic approved founding charter"
        fields = {"organization_kind": "regulator", "legal_name": "Example Authority",
                  "display_name": "Example Authority", "normalized_name": "example authority", "country_code": "IN"}
        issuer, self.locator = stage_first_issuer(
            reviewer=self.reviewer, publisher=self.publisher, organization=fields, charter=content,
            charter_sha256=sha256(content).hexdigest(), artifact_ref="test/charter",
            review_due_at=timezone.now() + timedelta(days=10), reason="Synthetic founding authority.",
        )
        target = self.target("organization", key=str(issuer.id.public_key), fields=fields)
        self.publish(self.approve(self.stage(target)))
        self.assertEqual(CatalogObject.objects.get(pk=issuer.pk).state, "active")


class ConcurrentPublicationTests(GovernanceFixture, TransactionTestCase):
    def setUp(self):
        self.setUpTestData()
        super().setUp()

    def test_parallel_publications_with_same_base_yield_one_conflict(self):
        first = self.target()
        self.publish(self.approve(self.stage(first)))
        initial = RecordVersion.objects.get(object__public_key=first["object_key"])
        proposals = [self.approve(self.stage(self.target(key=first["object_key"], action="update",
                     base=initial.pk, fields={"title": title}))) for title in ("Applied Science", "Life Science")]
        barrier = Barrier(2)

        def publish(proposal):
            try:
                barrier.wait(timeout=10)
                return self.publish(proposal)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(publish, proposals))
        self.assertCountEqual([outcome["status"] for outcome in outcomes], ["PUBLISHED", "CONFLICT"])
        self.assertEqual(RecordVersion.objects.filter(object=initial.object).count(), 2)
        latest = RecordVersion.objects.get(object=initial.object, version_no=2)
        conflict = next(result for result in outcomes if result["status"] == "CONFLICT")
        self.assertEqual(conflict["targets"][0]["actual_version_id"], latest.pk)
        conflicting_proposal = DataProposal.objects.get(status=DataProposal.STATUS_CONFLICT)
        refreshed = self.target(key=first["object_key"], action="update", base=latest.pk,
                                 fields={"title": "Reconciled Science"})
        revision = reconcile_conflicted_proposal(conflicting_proposal.pk, self.editor,
                                                 resolved_payload={"targets": [refreshed]})
        self.assertEqual(revision.parent_proposal_id, conflicting_proposal.pk)
        self.assertEqual(revision.status, DataProposal.STATUS_DRAFT)
