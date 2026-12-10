from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import resolve

from .api_parity import LEGACY, PREVIEW, contract, inventory


class ApiParityMatrixTests(SimpleTestCase):
    def test_every_legacy_api_route_resolves_and_has_a_disposition(self):
        rows = list(inventory())
        self.assertEqual(len(rows), 140)
        self.assertEqual(len({row["route"] for row in rows}), len(rows))
        for row in rows:
            with self.subTest(path=row["route"]):
                self.assertEqual("/" + resolve(row["uri"], urlconf=LEGACY).route, row["route"])
                self.assertTrue(row["legacy"]["handler"])
                if row["classification"] == "Preserved through an existing handler":
                    self.assertEqual(row["resolved_route"], row["route"])
                    self.assertEqual(row["legacy"], row["preview"])
                if row["classification"] == "Intentionally adapted":
                    self.assertEqual(row["resolved_route"], row["route"])
                    self.assertTrue(row["preview"])

    def test_sensitive_overrides_resolve_to_the_guarded_handlers(self):
        guarded = {
            "/api/campus/overview/": ("core_v2.campus_access.Overview", ["GET"]),
            "/api/colleges/probe/report-correction/": ("core_v2.catalog_api.Correction", ["POST"]),
            "/api/predictor/": ("core_v2.catalog_api.Predictor", ["GET", "POST"]),
            "/api/cms/studio/catalog-v2/": ("core_v2.studio_compatibility.CatalogStudio", ["GET", "POST"]),
        }
        for path, (handler, methods) in guarded.items():
            with self.subTest(path=path):
                actual = contract(resolve(path, urlconf=PREVIEW).func)
                self.assertEqual(actual["handler"], handler)
                self.assertEqual(actual["methods"], methods)


@override_settings(ROOT_URLCONF=PREVIEW, SETTINGS_MODULE="pathup_backend.settings_v2", PATHUP_PHASE3A_COMPATIBILITY=True)
class ApiAuthenticationMatrixTests(TestCase):
    def test_protected_legacy_studio_routes_reject_anonymous_requests(self):
        cms_routes = [row for row in inventory() if row["route"].startswith("/api/cms/studio/")
                      and row["preview"] and "IsCMSStaff" in row["preview"]["permissions"]]
        self.assertGreaterEqual(len(cms_routes), 75)
        for row in cms_routes:
            with self.subTest(path=row["route"]):
                self.assertEqual(self.client.options(row["uri"]).status_code, 401)
