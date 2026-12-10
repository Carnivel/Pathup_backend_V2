from datetime import timedelta
from hashlib import sha256

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from campus.models import AcademicBatch, AttendanceRecord, CampusStudent, Institution
from .application import CampusMembership
from .evidence import canonical_value
from .evidence import digest
from .governance import PublishedRelease, RecordVersion
from .models import CatalogObject
from .proposal import fields_for
from .outcomes import StudentReview
from .releases import activate, rebuild
from .services import TYPED_RECORDS
from .test_phase2c import GovernanceFixture


V2_ROUTES = "pathup_backend.urls_phase3a"


class VerifiedApplicationFixture(GovernanceFixture):
    def seed(self):
        self.source.trust_scope = {kind: sorted(fields_for(kind)) for kind in TYPED_RECORDS}
        self.source.save(update_fields=["trust_scope"])
        self.entries = {}
        organization = self.add("organization", "organization", organization_kind="institution",
                                legal_name="Synthetic Education Trust", display_name="Synthetic Education Trust",
                                normalized_name="synthetic education trust", country_code="IN")
        country = self.add("country", "geography", kind="country", code_system="synthetic", external_code="IN", label="India")
        state = self.add("state", "geography", kind="state", code_system="synthetic",
                         external_code="KA", label="Karnataka", parent_id=country)
        stream = self.add("stream", "stream", code="technology", title="Technology")
        degree = self.add("degree", "degree", code="btech", title="B.Tech",
                          qualification_level="undergraduate", award_type="bachelor")
        for key, title in (("computing", "Computing"), ("design", "Design")):
            disc = self.add(key + "-discipline", "discipline", stream_id=stream, code=key, title=title)
            self.add(key, "course", degree_id=degree, discipline_id=disc, title=title)
        at = timezone.now() - timedelta(minutes=1)
        self.add("public-id", "identity_binding", namespace="public_course_id", external_key="1",
                 object_id=self.key("computing"), status="mapped", decided_at=canonical_value(at))
        self.route("course-route", "/courses/synthetic-computing", self.key("computing"))
        for name, label in (("north", "North Synthetic Campus"), ("south", "South Synthetic Campus")):
            campus = self.add(name, "campus", organization_id=organization, campus_code=name,
                              display_name=label, country_id=country, state_id=state,
                              ownership_type="public" if name == "south" else "private",
                              **({"established_year": 1998} if name == "south" else {}))
            self.route(name + "-route", f"/colleges/synthetic-{name}", campus)
            self.add(name + "-computing", "offering", campus_id=campus, course_id=self.key("computing"),
                     mode_code="full_time", delivery_variant_code="main", offering_status="active")
        self.add("north-design", "offering", campus_id=self.key("north"), course_id=self.key("design"),
                 mode_code="part_time", delivery_variant_code="main", offering_status="active")
        year = self.add("year", "academic_year", start_year=2026, end_year=2027)
        self.add("audience", "fee_audience", authority_id=organization, scheme_code="common", category_scope="all",
                 residency_scope="all", label="Standard synthetic tariff", definition="One explicit audience")
        self.publish(self.approve(self.stage(*self.entries.values())))
        self.first_release = PublishedRelease.objects.get(commit_position=1)
        year_id = CatalogObject.objects.get(public_key=year).pk
        self.audience_id = CatalogObject.objects.get(public_key=self.key("audience")).pk
        new = self.entries
        old = set(new)
        self.add("annual-policy", "fee_display_policy", scope_key=f"{year_id}:synthetic",
                 academic_year_id=year, fee_audience_id=self.key("audience"), cohort_rule=f"cohort:{year}",
                 study_year_rule="year-1", measurement_basis="annual", policy_version=1, effective_from="2026-01-01")
        for offering, amount in (("north-computing", "100000.00"), ("south-computing", "30000.00"), ("north-design", "0.00")):
            schedule = self.add(offering + "-fees", "fee_schedule", offering_id=self.key(offering),
                                academic_year_id=year, cohort_year_id=year, fee_audience_id=self.key("audience"),
                                study_year_scope="year-1", tariff_code="standard", effective_from="2026-01-01", currency="INR")
            self.add(offering + "-tuition", "fee_component", schedule_id=schedule,
                     component_code="tuition", variant_code="main", billing_unit="year", required_flag=True,
                     refundable_flag=False, status="known" if amount != "0.00" else "confirmed_zero", amount=amount)
        self.publish(self.approve(self.stage(*(target for key, target in new.items() if key not in old))))
        self.active_release = PublishedRelease.objects.get(commit_position=2)
        activate(self.publisher, self.active_release.release_key)
        self.fee_scope = {"academic_year_id": year_id, "audience_id": self.audience_id, "cohort_year_id": year_id,
                          "study_year_scope": "year-1", "currency": "INR"}

    def add(self, entry, object_kind, **fields):
        self.entries[entry] = self.target(object_kind, fields=fields)
        return self.key(entry)

    def key(self, entry):
        return self.entries[entry]["object_key"]

    def route(self, name, path, key):
        return self.add(name, "public_route", site="main", normalized_path=path,
                        path_hash=sha256(path.encode()).hexdigest(), object_id=key, route_state="serve",
                        effective_at=canonical_value(timezone.now() - timedelta(minutes=1)),
                        canonical_group=name, is_canonical=True)


@override_settings(ROOT_URLCONF=V2_ROUTES, PATHUP_PHASE3A_COMPATIBILITY=True, SETTINGS_MODULE="pathup_backend.settings_v2")
class CatalogApplicationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        fixture = VerifiedApplicationFixture()
        fixture.setUpTestData()
        fixture.setUp()
        fixture.seed()
        cls.fixture = fixture

    def test_same_offering_filter_insufficient_scope_and_pinned_pages(self):
        response = self.client.get("/api/colleges/", {"public_course_id": "1", "max_budget": "40000",
                                                     **self.fixture.fee_scope})
        self.assertEqual(response.status_code, 200)
        self.assertEqual([item["name"] for item in response.json()["results"]], ["South Synthetic Campus"])
        response = self.client.get("/api/colleges/", {"max_budget": "40000"})
        self.assertEqual(response.json()["coverage"], "fee_scope_required")
        page = self.client.get("/api/colleges/", {"limit": 1}).json()
        self.assertIn("release=", page["next"])
        self.assertEqual(page["next"].count("limit="), 1)
        self.assertEqual(page["next"].count("offset="), 1)
        rejected = self.client.get("/api/colleges/", {"release": self.fixture.first_release.release_key})
        self.assertEqual(rejected.status_code, 409)

    def test_finder_ownership_filters_and_pinned_numeric_sorts(self):
        finder = "/api/colleges/"
        for ownership, expected in [
            ("Government", ["synthetic-south"]), ("private", ["synthetic-north"]),
            ("public,private", ["synthetic-north", "synthetic-south"]),
        ]:
            with self.subTest(ownership=ownership):
                page = self.client.get(finder, {"ownership_type": ownership, "state": "Karnataka"}).json()
                self.assertEqual([row["slug"] for row in page["results"]], expected)
        first = self.client.get(finder, {"ordering": "established_year", "limit": 1}).json()
        self.assertEqual(first["results"][0]["slug"], "synthetic-south")
        self.assertEqual(self.client.get(first["next"]).json()["results"][0]["slug"], "synthetic-north")
        for field, course, expected in [
            ("min_fee", None, ["synthetic-north", "synthetic-south"]),
            ("-min_fee", None, ["synthetic-south", "synthetic-north"]),
            ("min_fee", "1", ["synthetic-south", "synthetic-north"]),
        ]:
            with self.subTest(ordering=field, course=course):
                filters = {"public_course_id": course} if course else {}
                page = self.client.get(finder, {"ordering": field, **self.fixture.fee_scope, **filters}).json()
                self.assertEqual([row["slug"] for row in page["results"]], expected)
        self.assertEqual(self.client.get(finder, {"ordering": "-rating"}).status_code, 400)
        self.assertEqual(self.client.get(finder, {"ordering": "min_fee"}).json()["coverage"], "fee_scope_required")

    def test_detail_and_compared_fees_use_release_and_preserve_zero(self):
        payload = self.client.get("/api/colleges/synthetic-north/").json()
        self.assertEqual(payload["name"], "North Synthetic Campus")
        self.assertEqual(len(payload["courses"]), 2)
        self.assertNotIn("typed_snapshot", payload)
        self.assertIsNone(payload["rating"])
        atlas = self.client.get("/api/insights/fee-atlas/", {"mode": "annual", **self.fixture.fee_scope,
                                                          "max_budget": 40000, "sort": "fee_asc"}).json()
        self.assertEqual(atlas["total_count"], 2)
        self.assertEqual(atlas["total_offerings"], 3)
        self.assertEqual(atlas["state_stats"][0]["state"], "Karnataka")
        results = atlas["results"]
        self.assertEqual(results[0]["effective_fee"], 0)
        self.assertEqual(results[0]["tuition_status"], "confirmed_zero")
        compare = self.client.get("/api/colleges/compare/", {"slugs": "synthetic-south,synthetic-north"}).json()
        self.assertEqual([row["slug"] for row in compare["colleges"]], ["synthetic-south", "synthetic-north"])
        self.assertTrue(all(row["min_fee"] is None for row in compare["colleges"]))

    def test_course_identity_search_and_predictor_do_not_infer_data(self):
        course = self.client.get("/api/seo/courses/1/").json()
        self.assertEqual(course["canonical_path"], "/courses/synthetic-computing")
        self.assertEqual(course["total_colleges"], 2)
        self.assertEqual(self.client.get("/api/seo/courses/78/").status_code, 404)
        response = self.client.get("/api/colleges/search/", {"q": "north"}).json()
        self.assertEqual(response["count"], 1)
        response = self.client.get("/api/predictor/", {"rank": 1000}).json()
        self.assertEqual(response["coverage"], "insufficient_data")
        self.assertEqual(response["results"], [])
        self.assertEqual(self.client.get("/api/predictor/", {"rank": 1000, "seat_class_key": "unreviewed"}).status_code, 400)

    def test_only_moderated_review_content_enters_release(self):
        campus = CatalogObject.objects.get(public_key=self.fixture.key("north"))
        now = timezone.now()
        StudentReview.objects.create(campus_id=campus.pk, review_text="Approved test review", rating_score="4.5",
                                     reviewer_role="Student", created_at=now, updated_at=now,
                                     moderation_status="approved", moderated_at=now, moderated_by=self.fixture.reviewer)
        StudentReview.objects.create(campus_id=campus.pk, review_text="Private draft review", rating_score="3.5",
                                     reviewer_role="Student", created_at=now, updated_at=now, moderation_status="pending")
        release = rebuild(self.fixture.publisher)
        activate(self.fixture.publisher, release.release_key)
        body = self.client.get("/api/colleges/synthetic-north/").json()
        self.assertEqual(body["reviews_summary"]["avg_rating"], "4.50")
        self.assertEqual([row["review_text"] for row in body["reviews"]], ["Approved test review"])
        self.assertNotIn("moderated_by", body["reviews"][0])

    def test_verified_university_media_and_correction_staging(self):
        fixture = self.fixture
        university = fixture.target("organization", fields={"organization_kind": "university", "country_code": "IN",
                                                            "legal_name": "Synthetic University",
                                                            "display_name": "Synthetic University",
                                                            "normalized_name": "synthetic university"})
        campus = fixture.key("north")
        affiliation = fixture.target("affiliation", fields={"campus_id": campus, "awarding_org_id": university["object_key"],
                                                            "role": "affiliating", "scope_kind": "campus",
                                                            "scope_key": "campus", "start_on": "2026-01-01"})
        images = [fixture.target("campus_media", fields={"campus_id": campus, "kind": "image",
                                                         "asset_key": f"https://pathup.invalid/{rights}.png",
                                                         "rights_code": rights, "sort_order": index, "is_primary": index == 0})
                  for index, rights in enumerate(("licensed_public", "internal_only"))]
        publication = fixture.publish(fixture.approve(fixture.stage(university, affiliation, *images)))
        release = PublishedRelease.objects.get(commit_position=publication["position"])
        activate(fixture.publisher, release.release_key)
        route = "/api/colleges/synthetic-north/"
        body = self.client.get(route).json()
        self.assertEqual(body["university"]["name"], "Synthetic University")
        reference = self.client.get("/api/v2/catalog" + body["university"]["path"] + "/")
        self.assertEqual(reference.status_code, 200)
        self.assertEqual(reference.json()["name"], "Synthetic University")
        self.assertEqual([item["image"] for item in body["images"]], ["https://pathup.invalid/licensed_public.png"])

        report = self.client.post(route + "report-correction/", {"field_name": "website_url",
                                  "suggested_value": "https://pathup.invalid/proposed"}, content_type="application/json")
        self.assertEqual(report.status_code, 201, report.content)
        self.assertNotEqual(self.client.get(route).json()["website_url"], "https://pathup.invalid/proposed")
        client = APIClient()
        studio = "/api/cms/studio/catalog-v2/?resource=corrections"
        self.assertEqual(client.get(studio).status_code, 401)
        client.force_authenticate(user=fixture.editor)
        self.assertEqual(client.get(studio).json()["results"][0]["id"], report.json()["report"]["id"])

    def test_editorial_seo_page_uses_active_verified_colleges(self):
        from cms.models import SEOLandingPage

        prefix = "/api/cms/public/seo-pages/"
        page = SEOLandingPage.objects.create(slug="synthetic-landing", title="Synthetic Karnataka directory",
                                             status="PUBLISHED", filter_criteria={"state": "Karnataka", "q": "north"})
        body = self.client.get(prefix + page.slug + "/").json()
        self.assertEqual(body["total_count"], 1)
        self.assertEqual(body["colleges"][0]["slug"], "synthetic-north")
        self.assertTrue(body["seo"]["noindex"])
        self.assertEqual(self.client.get(prefix).json()["results"], [])
        page.filter_criteria = {"unsafe_legacy_criterion": "anything"}
        page.save(update_fields=["filter_criteria"])
        self.assertEqual(self.client.get(prefix + page.slug + "/").json()["total_count"], 0)

    def test_article_cards_pin_public_version_and_invalidated_release_fails_closed(self):
        from django.core.exceptions import ValidationError
        from cms.blocks import validate_and_normalize_blocks
        from cms.models import ArticleRevision, EditorialArticle
        from cms.serializers import _enrich_blocks_for_output

        client = APIClient()
        picker = "/api/cms/studio/core-references/courses/"
        self.assertEqual(client.get(picker).status_code, 401)
        client.force_authenticate(user=self.fixture.editor)
        result = client.get(picker, {"q": "Computing"}).json()["results"][0]
        token = result["catalog_reference"]
        card = {"id": "verified-course", "type": "course_card", "catalog_reference": token, "note": "Verified pathway"}
        with self.assertRaises(ValidationError):
            validate_and_normalize_blocks([{**card, "catalog_reference": token + "invalid"}])
        with self.assertRaises(ValidationError):
            validate_and_normalize_blocks([{**card, "course_id": 99}])
        with self.assertRaises(ValidationError):
            validate_and_normalize_blocks([{**card, "type": "college_card"}])
        blocks = validate_and_normalize_blocks([card])
        rendered = _enrich_blocks_for_output(blocks)[0]
        self.assertNotIn("catalog_reference", rendered)
        self.assertEqual(rendered["course"]["catalog_version"], result["catalog_version"])
        with self.settings(PATHUP_PHASE3A_COMPATIBILITY=False):
            self.assertFalse(_enrich_blocks_for_output(blocks)[0]["course"]["available"])
        article = EditorialArticle.objects.create(slug="pinned-catalog-card", status="PUBLISHED")
        article.published_revision = ArticleRevision.objects.create(
            article=article, revision_number=1, proposed_slug=article.slug, title="Synthetic historical guide",
            body_blocks=blocks, is_frozen=True, workflow_status="APPROVED",
        )
        article.save(update_fields=["published_revision"])
        article_url = f"/api/cms/public/articles/{article.slug}/"
        before = self.client.get(article_url)
        self.assertEqual(before["Cache-Control"], "no-store")
        self.assertEqual(before.json()["body_blocks"][0]["course"]["name"], "Computing")
        version = RecordVersion.objects.get(pk=result["catalog_version"])
        target = self.fixture.target("course", action="update", key=version.typed_snapshot["object_key"],
                                     base=version.pk, fields={"title": "Synthetic Updated Course"})
        publication = self.fixture.publish(self.fixture.approve(self.fixture.stage(target)))
        release = PublishedRelease.objects.get(commit_position=publication["position"])
        activate(self.fixture.publisher, release.release_key)
        self.assertEqual(client.get(picker, {"q": "Synthetic Updated Course"}).json()["results"][0]["name"], "Synthetic Updated Course")
        self.assertEqual(_enrich_blocks_for_output(blocks)[0]["course"]["name"], "Computing")
        release.invalidated_at = timezone.now()
        release.save(update_fields=["invalidated_at"])
        self.assertFalse(_enrich_blocks_for_output(blocks)[0]["course"]["available"])
        self.assertFalse(self.client.get(article_url).json()["body_blocks"][0]["course"]["available"])

    def test_populated_scholarship_and_career_links_share_the_activated_release(self):
        from colleges.models import Career

        fixture = self.fixture
        fixture.source.trust_scope["course"].append("career_link")
        fixture.source.save(update_fields=["trust_scope"])
        career = Career.objects.create(career_name="Synthetic Computing Analyst", slug="synthetic-computing-analyst")
        course = RecordVersion.objects.get(object__public_key=fixture.key("computing"))
        target = fixture.target("course", action="update", key=fixture.key("computing"), base=course.pk,
                                fields={"title": "Computing Pathway"})
        scholarship = fixture.target("scholarship", fields={"provider_id": fixture.key("organization"), "code": "award-test",
                                                           "name": "Synthetic Verified Scholarship"})
        window = fixture.target("scholarship_window", fields={"scholarship_id": scholarship["object_key"],
                                                              "academic_year_id": fixture.key("year"), "window_code": "main",
                                                              "benefit_kind": "fixed", "amount": "10000.00", "currency": "INR"})
        link = {"career_id": career.pk, "course_key": fixture.key("computing"), "link_kind": "recommended", "active": True}
        claim = {"value_digest": digest(link), "links": [{"locator_id": fixture.locator.pk, "role": "supports"}]}
        result = fixture.publish(fixture.approve(fixture.stage_payload({"targets": [scholarship, window, target],
                                                                      "career_links": [{**link, "claim": claim}]})))
        release = PublishedRelease.objects.get(commit_position=result["position"])
        activate(fixture.publisher, release.release_key)
        response = self.client.get("/api/v2/catalog/scholarships/")
        row = response.json()["results"][0]
        self.assertEqual(row["name"], "Synthetic Verified Scholarship")
        self.assertEqual(row["windows"][0]["amount"], "10000.00")
        related = self.client.get("/api/v2/catalog/career-courses/", {"career_slug": career.slug, "release": release.release_key})
        self.assertEqual(related.json()["results"][0]["name"], "Computing Pathway")

    def test_withdrawn_campus_and_stale_selected_release(self):
        fixture = self.fixture
        version = RecordVersion.objects.get(object__public_key=fixture.key("south"))
        withdrawal = fixture.target("campus", action="withdraw", key=fixture.key("south"), base=version.pk, fields={})
        submitted = fixture.approve(fixture.stage(withdrawal))
        self.assertEqual(self.client.get("/api/colleges/synthetic-south/").status_code, 200)
        result = fixture.publish(submitted)
        self.assertEqual(self.client.get("/api/colleges/synthetic-south/").status_code, 404)
        release = PublishedRelease.objects.get(commit_position=result["position"])
        activate(fixture.publisher, release.release_key)
        self.assertEqual(self.client.get("/api/colleges/", {"release": fixture.active_release.release_key}).status_code, 409)
        self.assertEqual(self.client.get("/api/colleges/").json()["count"], 1)

    def test_serving_gate_must_be_explicit(self):
        with self.settings(PATHUP_PHASE3A_COMPATIBILITY=False):
            self.assertEqual(self.client.get("/api/colleges/").status_code, 404)

    def test_studio_uses_the_existing_governed_proposal_and_independent_reviewer(self):
        fixture = self.fixture
        family = fixture.target("stream", fields={"code": "studio-synthetic", "title": "Studio Synthetic"})
        client = APIClient()
        url = "/api/cms/studio/catalog-v2/"
        self.assertEqual(client.get(url).status_code, 401)
        client.force_authenticate(user=fixture.editor)
        locators = client.get(url, {"resource": "locators", "ids": fixture.locator.pk})
        self.assertEqual(locators.status_code, 200)
        self.assertEqual(locators.data["results"][0]["id"], fixture.locator.pk)
        countries = client.get(url, {"resource": "entities", "kind": "geography", "geography_kind": "country"})
        self.assertEqual(countries.status_code, 200)
        self.assertEqual([item["fields"]["label"] for item in countries.data["results"]], ["India"])
        states = client.get(url, {"resource": "entities", "kind": "geography", "geography_kind": "state",
                                  "parent_id": fixture.key("country")})
        self.assertEqual([item["fields"]["label"] for item in states.data["results"]], ["Karnataka"])
        campuses = client.get(url, {"resource": "entities", "kind": "campus"})
        self.assertEqual(campuses.status_code, 200)
        self.assertEqual(campuses.data["with_pending"], 0)
        self.assertEqual({item["fields"]["display_name"]: item["offering_count"] for item in campuses.data["results"]},
                         {"North Synthetic Campus": 2, "South Synthetic Campus": 1})
        created = client.post(url, {"operation": "create", "title": "Studio contract",
                                    "payload": {"targets": [family]}}, format="json")
        self.assertEqual(created.status_code, 201, created.data)
        detail_url = url + f"{created.data['id']}/"
        self.assertEqual(client.post(detail_url, {"operation": "submit"}, format="json").status_code, 200)
        decision = {"operation": "review", "decision": "APPROVED", "review_note": "Verified exact fixture values."}
        self.assertEqual(client.post(detail_url, decision, format="json").status_code, 403)
        client.force_authenticate(user=fixture.reviewer)
        self.assertEqual(client.post(detail_url, decision, format="json").status_code, 200)
        client.force_authenticate(user=fixture.publisher)
        response = client.post(detail_url, {"operation": "publish", "idempotency_key": "v3-studio-test",
                                           "payload_hash": digest({"targets": [family]})}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        history = client.get(url, {"resource": "versions", "key": family["object_key"]})
        self.assertEqual(history.data["results"][0]["action"], "create")


@override_settings(ROOT_URLCONF=V2_ROUTES, PATHUP_PHASE3A_COMPATIBILITY=True, SETTINGS_MODULE="pathup_backend.settings_v2")
class TenantApplicationTests(TestCase):
    def test_tenant_scope_roles_and_session_actor(self):
        user = get_user_model().objects.create_user("synthetic-campus-user")
        org = Institution.objects.create(name="Synthetic Tenant", code="tenant-a")
        another = Institution.objects.create(name="Other Synthetic Tenant", code="tenant-b")
        own = AcademicBatch.objects.create(institution=org, name="Group 1")
        foreign = AcademicBatch.objects.create(institution=another, name="Group 1")
        local_student = CampusStudent.objects.create(batch=own, roll_number="001", full_name="  =Synthetic")
        other_student = CampusStudent.objects.create(batch=foreign, roll_number="001", full_name="Hidden Student")
        membership = CampusMembership.objects.create(user=user, institution=org, role="faculty")
        client = APIClient()
        self.assertEqual(client.get("/api/campus/overview/").status_code, 401)
        client.force_authenticate(user=user)
        self.assertEqual(client.get("/api/campus/overview/", {"batch_id": foreign.pk}).status_code, 404)
        self.assertEqual(client.get("/api/campus/attendance/export/", {"batch_id": own.pk}).status_code, 403)
        mark = {"batch_id": own.pk, "date": "2026-12-01", "subject_name": "Demo",
                "marked_by": "Forged Actor", "records": [{"student_id": other_student.pk, "status": "Present"}]}
        self.assertEqual(client.post("/api/campus/attendance/mark/", mark, format="json").status_code, 400)
        mark["records"][0]["student_id"] = local_student.pk
        result = client.post("/api/campus/attendance/mark/", mark, format="json")
        self.assertEqual(result.status_code, 201, result.data)
        self.assertEqual(result.data["session"]["marked_by"], user.username)
        self.assertEqual(AttendanceRecord.objects.count(), 1)
        membership.role = "manager"
        membership.save(update_fields=["role"])
        export = client.get("/api/campus/attendance/export/", {"batch_id": own.pk})
        self.assertEqual(export.status_code, 200)
        self.assertIn(b"'  =Synthetic", export.content)
        self.assertNotIn(b"Hidden Student", export.content)
