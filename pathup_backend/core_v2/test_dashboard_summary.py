from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from cms.models import DataProposal, UserEditorialScope, UserSecurityProfile
from cms.permissions import ROLE_DATA_EDITOR, ensure_cms_groups
from cms.proposal_services import create_data_proposal, submit_proposal_for_review

from .governance import CorrectionReport
from .models import CatalogObject
from .test_phase3a_application import VerifiedApplicationFixture, V2_ROUTES


@override_settings(ROOT_URLCONF=V2_ROUTES, PATHUP_PHASE3A_COMPATIBILITY=True, SETTINGS_MODULE="pathup_backend.settings_v2")
class V2DashboardSummaryTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        fixture = VerifiedApplicationFixture()
        fixture.setUpTestData()
        fixture.setUp()
        fixture.seed()
        cls.fixture = fixture

        groups = ensure_cms_groups()
        User = get_user_model()
        cls.kerala_editor = User.objects.create_user(
            username=f"ke_dash_{uuid4().hex[:6]}",
            email="ke_dash@pathup.in",
            password="StrongPassword#2026!",
            is_staff=True,
        )
        cls.kerala_editor.groups.add(groups[ROLE_DATA_EDITOR])
        UserEditorialScope.objects.create(user=cls.kerala_editor, all_states=False, allowed_states=["Kerala"])
        UserSecurityProfile.objects.create(user=cls.kerala_editor, mfa_enabled=True)

        cls.global_editor = User.objects.create_user(
            username=f"gl_dash_{uuid4().hex[:6]}",
            email="gl_dash@pathup.in",
            password="StrongPassword#2026!",
            is_staff=True,
        )
        cls.global_editor.groups.add(groups[ROLE_DATA_EDITOR])
        UserEditorialScope.objects.create(user=cls.global_editor, all_states=True)
        UserSecurityProfile.objects.create(user=cls.global_editor, mfa_enabled=True)

    def setUp(self):
        self.addCleanup(patch.stopall)
        patch("core_v2.services.require_disposable_database", return_value=None).start()
        patch("core_v2.proposal.require_disposable_database", return_value=None).start()

    def test_studio_dashboard_reads_active_v2_catalog_and_enforces_region_scope(self):
        client = APIClient()
        client.force_authenticate(user=self.global_editor)
        res = client.get("/api/cms/studio/dashboard/?days=30")
        self.assertEqual(res.status_code, 200, res.content)
        data = res.json()
        self.assertEqual(data["kpis"]["total_colleges"], 2)
        self.assertEqual(data["kpis"]["published_colleges"], 2)
        self.assertEqual(data["kpis"]["total_courses"], 2)
        self.assertEqual(data["kpis"]["total_offerings"], 3)
        self.assertEqual(data["kpis"]["offerings_with_fees"], 3)
        self.assertEqual(data["coverage"]["courses_percent"], 100)

        by_region = {row["region"]: row for row in data["region_breakdown"]}
        self.assertEqual(by_region["Karnataka"]["colleges"], 2)
        self.assertEqual(by_region["Karnataka"]["courses"], 3)
        self.assertEqual(by_region["Kerala"]["colleges"], 0)

        # State-scoped user cannot read unauthorized region and sees scoped counts
        ke_client = APIClient()
        ke_client.force_authenticate(user=self.kerala_editor)
        self.assertEqual(ke_client.get("/api/cms/studio/dashboard/?region=Karnataka").status_code, 403)
        ke_res = ke_client.get("/api/cms/studio/dashboard/?days=30")
        self.assertEqual(ke_res.status_code, 200)
        ke_data = ke_res.json()
        self.assertEqual(ke_data["kpis"]["total_colleges"], 0)
        self.assertEqual(ke_data["kpis"]["total_offerings"], 0)
        self.assertEqual([row["region"] for row in ke_data["region_breakdown"]], ["Kerala"])

    def test_catalog_v2_dashboard_summary_includes_drafts_pending_proposals_and_corrections(self):
        # Draft college creation proposal
        create_data_proposal(
            target_type="core_v2",
            action="update",
            actor=self.fixture.editor,
            title="Draft Kerala College",
            proposed_payload={
                "targets": [{
                    "object_key": str(uuid4()),
                    "kind": "campus",
                    "action": "create",
                    "base_version_id": None,
                    "fields": {"display_name": "Draft Campus"},
                    "claims": {},
                }]
            },
        )
        # Submitted course creation proposal
        in_review = create_data_proposal(
            target_type="core_v2",
            action="update",
            actor=self.fixture.editor,
            title="Submitted New Course",
            proposed_payload={
                "targets": [{
                    "object_key": str(uuid4()),
                    "kind": "course",
                    "action": "create",
                    "base_version_id": None,
                    "fields": {"title": "B.Tech AI"},
                    "claims": {},
                }]
            },
        )
        submit_proposal_for_review(in_review.pk, self.fixture.editor)

        campus_obj = CatalogObject.objects.get(public_key=self.fixture.key("north"))
        CorrectionReport.objects.create(
            campus_id=campus_obj.pk,
            field_name="website_url",
            current_value="",
            suggested_value="https://north.example.edu",
            status="pending",
            created_at=timezone.now(),
        )

        client = APIClient()
        client.force_authenticate(user=self.global_editor)
        res = client.get("/api/cms/studio/catalog-v2/?resource=dashboard_summary")
        self.assertEqual(res.status_code, 200, res.content)
        body = res.json()

        self.assertEqual(body["kpis"]["committed_colleges"], 2)
        self.assertEqual(body["kpis"]["draft_colleges"], 1)
        self.assertEqual(body["kpis"]["committed_courses"], 2)
        self.assertEqual(body["kpis"]["draft_courses"], 1)
        self.assertEqual(body["kpis"]["committed_offerings"], 3)
        self.assertEqual(body["kpis"]["offerings_with_fees"], 3)
        self.assertEqual(body["kpis"]["pending_proposals"], 1)
        self.assertEqual(body["kpis"]["draft_proposals"], 1)
        self.assertEqual(body["kpis"]["pending_corrections"], 1)
        self.assertFalse(body["pending_release_activation"])

        queue_types = {item["type"]: item for item in body["review_queue"]}
        self.assertIn(f"Data ({DataProposal.STATUS_IN_REVIEW})", queue_types)
        self.assertEqual(
            queue_types[f"Data ({DataProposal.STATUS_IN_REVIEW})"]["href"],
            f"/studio/catalog-v2/{in_review.pk}",
        )
        self.assertIn("Correction", queue_types)
        self.assertIn("North Synthetic Campus", queue_types["Correction"]["title"])

        # State-scoped user cannot access CatalogStudio governance summary
        ke_client = APIClient()
        ke_client.force_authenticate(user=self.kerala_editor)
        self.assertEqual(ke_client.get("/api/cms/studio/catalog-v2/?resource=dashboard_summary").status_code, 403)
