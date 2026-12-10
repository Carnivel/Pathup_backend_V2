"""Freeze existing application contracts independently of the V2 read implementation."""

from django.test import SimpleTestCase
from django.urls import resolve

from colleges.serializers import CollegeComparisonSerializer, CollegeListSerializer, CollegeSerializer


LIST_FIELDS = {
    "id", "name", "slug", "city", "state", "district", "ownership_type", "rating",
    "nirf_rank", "established_year", "university_name", "course_count", "min_fee", "website_url", "logo_url",
}


class LegacyRouteContracts(SimpleTestCase):
    def test_public_and_campus_paths_resolve_without_the_v2_profile(self):
        routes = {
            "/api/colleges/": "college-list",
            "/api/colleges/search/": "college-search",
            "/api/colleges/compare/": "college-compare",
            "/api/colleges/sample/": "college-detail",
            "/api/colleges/sample/report-correction/": "college-report-correction",
            "/api/seo/courses/42/": "seo-course-detail",
            "/api/insights/fee-atlas/": "fee-atlas",
            "/api/predictor/": "cutoff-predictor",
            "/api/campus/overview/": "campus-overview",
            "/api/campus/attendance/mark/": "campus-attendance-mark",
            "/api/campus/attendance/export/": "campus-attendance-export",
        }
        for route, name in routes.items():
            with self.subTest(route=route):
                self.assertEqual(resolve(route, urlconf="pathup_backend.urls").url_name, name)

    def test_expected_legacy_college_fields(self):
        self.assertEqual(set(CollegeListSerializer().fields), LIST_FIELDS)
        self.assertTrue({"courses", "reviews", "placements", "cutoffs", "university"} <= set(CollegeSerializer().fields))
        self.assertTrue({"min_fee", "max_fee", "top_courses", "facilities"} <= set(CollegeComparisonSerializer().fields))
