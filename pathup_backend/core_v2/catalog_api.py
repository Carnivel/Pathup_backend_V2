"""Compatibility endpoints available only on the disposable Phase 3A profile."""

from collections import Counter, defaultdict
from math import ceil
from statistics import median

from django.conf import settings
from django.core.cache import cache
from django.db import OperationalError, transaction
from django.db.models import Count, Exists, OuterRef, Q
from django.http import Http404
from django.urls import path
from django.utils import timezone
from django.utils.text import slugify
from rest_framework import permissions
from rest_framework.exceptions import APIException, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from colleges.serializers import CollegeCorrectionReportSerializer
from pathup_backend.pilot import compatibility_enabled

from .governance import CorrectionReport, PublicCollegeProjection, PublicFeeProjection, PublicOfferingProjection
from .catalog_payloads import PREDICTOR_REFERENCE_FIELDS
from .public_catalog import CatalogRead, detail, fee_scope, integer, money, ownership_values, summarize


class CatalogUnavailable(APIException):
    status_code = 503
    default_detail = "Verified catalog data is temporarily unavailable."


class CatalogView(APIView):
    authentication_classes = ()
    permission_classes = [permissions.AllowAny]

    def initial(self, request, *args, **kwargs):
        if not compatibility_enabled():
            raise Http404
        super().initial(request, *args, **kwargs)

    def handle_exception(self, exc):
        return super().handle_exception(CatalogUnavailable() if isinstance(exc, OperationalError) else exc)

    def output(self, catalog, payload, *, status=200):
        catalog.assert_current()
        response = Response(payload, status=status)
        response["Cache-Control"] = "no-store"
        response["X-PathUp-Catalog"] = "core-v2"
        if catalog.key:
            response["X-PathUp-Release"] = catalog.key
        return response


def release_cached(catalog, section, load):
    if not catalog.key:
        return load()
    key = f"phase3a_public:{catalog.key}:{section}"
    try:
        hit = cache.get(key)
    except Exception:
        return load()
    if hit is not None:
        return hit
    value = load()
    catalog.assert_current()
    try:
        cache.set(key, value, timeout=120)
    except Exception:
        pass
    return value


class CollegeList(CatalogView):
    def get(self, request):
        catalog = CatalogRead(request)
        rows, coverage = catalog.colleges()
        query = request.query_params.get("q", "").strip()
        if len(query) > 160:
            raise ValidationError({"q": "Enter at most 160 characters."})
        _, limit, offset = catalog.pages(rows)
        indexed = catalog.search(rows, query, offset, limit)
        if indexed is not None:
            count = indexed["count"]
            results = indexed["results"]
        else:
            if query:
                rows = rows.filter(Q(payload__name__icontains=query) | Q(payload__city__icontains=query) |
                                   Q(payload__state__icontains=query))
            scope = fee_scope(request.query_params) if request.query_params.get("ordering") in {"min_fee", "-min_fee"} else None
            def page_values():
                results = []
                for row in rows[offset:offset + limit]:
                    item = summarize(row.payload)
                    if scope is not None:
                        item.update(min_fee=row.comparable_fee, fee_basis=scope["fee_basis"], fee_currency=scope["currency"])
                    results.append(item)
                return rows.count(), results

            if not offset and limit == 30 and set(request.query_params) <= {"limit", "offset", "release"}:
                count, results = release_cached(catalog, "directory_first_page", page_values)
            else:
                count, results = page_values()
        result = catalog.page(count, results, limit, offset)
        result["coverage"] = coverage if catalog.key else "insufficient_data"
        return self.output(catalog, result)


def route_result(view, catalog, route):
    if route and route["state"] == "redirect" and route["redirect"]:
        return view.output(catalog, {"redirect": route["redirect"]}, status=308)
    if route and route["state"] == "withdrawn":
        return view.output(catalog, {"detail": "Route withdrawn."}, status=410)
    return None


class CollegeDetail(CatalogView):
    def get(self, request, slug):
        catalog = CatalogRead(request)
        route = catalog.route(f"/colleges/{slug}")
        redirect = route_result(self, catalog, route)
        if redirect is not None:
            return redirect
        row = catalog.college(route["object"] if route and route["state"] == "serve" and route["object"] else slug)
        if row is None:
            raise Http404
        return self.output(catalog, detail(catalog, row))


class CollegeCompare(CatalogView):
    def get(self, request):
        catalog = CatalogRead(request)
        raw = request.query_params.get("ids") or request.query_params.get("slugs")
        if not raw:
            return self.output(catalog, {"error": "Provide 'ids' or 'slugs' query parameter."}, status=400)
        if len(raw) > 1280:
            raise ValidationError({"ids": "Choose up to five colleges."})
        requested = [value.strip() for value in raw.split(",") if value.strip()][:5]
        candidates = Q()
        for value in requested:
            candidates |= (Q(payload__public_key=value) | Q(payload__slug=value) |
                           Q(payload__aliases__contains=[value]))
        records = list(catalog.rows(PublicCollegeProjection).filter(candidates)) if requested else []
        by_key = {}
        for row in records:
            for alias in [row.payload["public_key"], row.payload["slug"], *row.payload["aliases"]]:
                by_key[alias] = row
        ordered = [by_key[key] for key in requested if key in by_key]
        if not ordered:
            return self.output(catalog, {"error": "No matching published colleges found."}, status=404)

        offering_rows = list(catalog.rows(PublicOfferingProjection).filter(
            campus_id__in=[row.campus_id for row in ordered],
        ).order_by("offering_id"))
        scope = fee_scope(request.query_params)
        price = "annual_amount" if scope and scope["fee_basis"] == "annual" else "total_amount"
        fees = list(catalog.fees(scope).filter(offering_id__in=[row.offering_id for row in offering_rows])
                    .values_list("offering_id", price))
        results, feature_sets = [], []
        for row in ordered:
            selected = [offering for offering in offering_rows if offering.campus_id == row.campus_id]
            offering_ids = {offering.offering_id for offering in selected}
            prices = [amount for offering, amount in fees if offering in offering_ids and amount is not None]
            facilities = row.payload["detail"]["facilities"]
            feature_sets.append(set(facilities))
            results.append({
                **summarize(row.payload), "min_fee": min(prices, default=None), "max_fee": max(prices, default=None),
                "degrees": sorted({x.payload["course"]["degree"]["name"] for x in selected if x.payload["course"]["degree"]["name"]}),
                "top_courses": [{"id": x.payload["id"], "name": x.payload["title"], "tuition_fee": None} for x in selected[:8]],
                "accreditations": row.payload["detail"]["accreditations"], "facilities": facilities,
                "reviews_summary": None, "placements_summary": None,
                "placement_cohorts": row.payload["detail"]["placements"],
            })
        return self.output(catalog, {"count": len(results), "colleges": results, "fee_scope": scope,
                                     "facilities_matrix": {"all_facilities": sorted(set.union(*feature_sets)),
                                                           "common_facilities": sorted(set.intersection(*feature_sets))}})


class RankedColleges(CatalogView):
    trending = False

    def get(self, request, location=None):
        catalog = CatalogRead(request)
        rows, _ = catalog.colleges()
        if location:
            name = location.replace("-", " ")
            rows = rows.filter(Q(payload__state__iexact=name) | Q(payload__city__iexact=name))
        limit = integer(request.query_params, "limit", default=10 if location else 20, maximum=100)
        results = [summarize(row.payload) for row in rows[:limit]] if not self.trending else []
        envelope = {"results": results, "count": len(results), "dimension": "unavailable" if self.trending else "name"}
        if not self.trending:
            envelope["seo"] = {"meta_title": "Verified colleges", "meta_description": "Browse verified college profiles.",
                               "canonical_url": "/top-colleges" + (f"/{slugify(location)}" if location else "")}
        return self.output(catalog, envelope)


def course_summary(payload):
    return {
        **{key: payload[key] for key in ("id", "name", "slug", "canonical_path", "state_breakdown", "total_colleges")},
        "public_key": payload["public_key"],
        "course_slug": payload["slug"], "public_course_id": payload["id"] if isinstance(payload["id"], int) else None,
        "degree": payload["degree"]["name"], "specialization": payload["specialization"]["name"],
        "stream": payload["specialization"]["stream"]["name"],
        "duration_years": payload["duration_months"] / 12 if payload["duration_months"] else None,
        "overview_summary": payload["overview"] or "", "eligibility_summary": "", "career_outcomes": [],
        "career_links": payload.get("career_links", []),
        "min_annual_fee": None, "max_annual_fee": None, "updated_at": None,
    }


class ReferenceView(CatalogView):
    kind = "course"

    def get(self, request, slug=None):
        catalog = CatalogRead(request)
        if self.kind == "course" and slug:
            route = catalog.route(f"/courses/{slug}")
            response = route_result(self, catalog, route)
            if response is not None:
                return response
            record = catalog.course(route["object"] if route and route["state"] == "serve" and route["object"] else slug)
            if record is None:
                raise Http404
            return self.output(catalog, {**course_summary(record.payload), "release": catalog.key})
        references = catalog.references(self.kind).order_by("public_key")
        if self.kind == "exam" and slug:
            records = list(references.filter(Q(public_key=slug) | Q(payload__slug=slug))[:2])
            if len(records) != 1:
                raise Http404
            return self.output(catalog, records[0].payload)
        if self.kind == "organization":
            references = references.filter(payload__organization_kind="university")
            if slug:
                record = references.filter(public_key=slug).first()
                if record is None:
                    raise Http404
                return self.output(catalog, {**record.payload, "release": catalog.key})
        if query := request.query_params.get("q", "").strip():
            references = references.filter(payload__name__icontains=query[:160])
        rows, limit, offset = catalog.pages(references)
        results = [course_summary(row.payload) if self.kind == "course" else row.payload for row in rows]
        return self.output(catalog, catalog.page(references.count(), results, limit, offset))


class GeographyView(CatalogView):
    field = "state"

    def get(self, request, state=None, city=None):
        catalog = CatalogRead(request)
        name_key = "payload__" + self.field
        rows = catalog.rows(PublicCollegeProjection).exclude(**{name_key: None})
        groups = rows.order_by().values(name_key).annotate(count=Count("campus_id"))
        results = [{"name": row[name_key], self.field: row[name_key], "count": row["count"],
                    "slug": slugify(row[name_key] or "")} for row in groups if row[name_key]]
        results.sort(key=lambda row: (-row["count"], row["name"]))
        key = state or city
        if key:
            result = next((row for row in results if row["slug"] == key), None)
            if result is None:
                raise Http404
            return self.output(catalog, result)
        return self.output(catalog, {"results": results})


class FeeScopes(CatalogView):
    def get(self, request):
        catalog = CatalogRead(request)

        def scope_values():
            years = list(catalog.references("academic_year").values_list("payload", flat=True))
            audiences = list(catalog.references("fee_audience").values_list("payload", flat=True))
            fields = ("academic_year_id", "audience_id", "cohort_year_id", "study_year_scope", "fee_basis", "currency")
            grains = catalog.rows(PublicFeeProjection).order_by(*fields).values(*fields).distinct()
            return {"results": list(grains), "years": years, "audiences": audiences, "release": catalog.key}

        return self.output(catalog, release_cached(catalog, "fee_scopes", scope_values))


class CareerCourses(CatalogView):
    def get(self, request):
        catalog = CatalogRead(request)
        career = integer(request.query_params, "career_id")
        slug = request.query_params.get("career_slug")
        if (career is None) == (not slug) or (slug and (len(slug) > 255 or slugify(slug) != slug)):
            raise ValidationError({"career": "Choose one approved career identifier or slug."})
        match = {"id": career} if career is not None else {"slug": slug}
        rows = catalog.references("course").filter(payload__career_links__contains=[match]).order_by("public_key")
        selected, limit, offset = catalog.pages(rows)
        return self.output(catalog, catalog.page(rows.count(), [course_summary(row.payload) for row in selected], limit, offset))


class FeeAtlas(CatalogView):
    @staticmethod
    def facets(fees, amount_field, matching, colleges, maximum):
        prices = list(fees.values_list("offering_id", amount_field))
        offered = dict(matching.filter(offering_id__in={key for key, _ in prices}).values_list("offering_id", "campus_id"))
        locations = {key: (state, owner) for key, state, owner in
                     colleges.filter(campus_id__in=set(offered.values()))
                     .values_list("campus_id", "payload__state", "payload__ownership_type")}
        minima = {}
        for offering, value in prices:
            campus = offered.get(offering)
            if value is not None and campus in locations:
                minima[campus] = min(value, minima.get(campus, value))
        states = defaultdict(list)
        ownership = Counter()
        for campus, value in minima.items():
            state, owner = locations[campus]
            if state:
                states[state].append(value)
            if owner:
                ownership[owner] += 1
        return {
            "total_count": len(minima),
            "matching_count": sum(1 for amount in minima.values() if maximum is None or amount <= maximum),
            "total_offerings": len(prices),
            "ownership_counts": dict(ownership),
            "state_stats": [{"state": name, "count": len(values), "median_fee": median(values),
                             "min_fee": min(values), "max_fee": max(values)}
                            for name, values in sorted(states.items())],
        }

    def get(self, request):
        catalog = CatalogRead(request)
        mode = request.query_params.get("mode", "total")
        if mode not in {"annual", "total"}:
            raise ValidationError({"mode": "Choose annual or total."})
        basis = "annual" if mode == "annual" else "full_program"
        scope = fee_scope(request.query_params, default_basis=basis)
        if scope and scope["fee_basis"] != basis:
            raise ValidationError({"mode": "The display mode must match the approved comparison basis."})
        degree = request.query_params.get("degree", "")
        envelope = {"degree": degree, "mode": mode, "total_count": 0, "matching_count": 0, "matching_percent": 0,
                    "ownership_counts": {}, "degree_summary": [], "state_stats": [], "results": [],
                    "coverage": "scope_required" if catalog.key else "insufficient_data", "release": catalog.key}
        maximum = money(request.query_params, "max_budget")
        if scope is None:
            return self.output(catalog, envelope)
        colleges = catalog.rows(PublicCollegeProjection)
        if state := request.query_params.get("state"):
            colleges = colleges.filter(payload__state__iexact=state)
        if ownership := ownership_values(request.query_params):
            colleges = colleges.filter(payload__ownership_type__in=ownership)
        if accreditation := request.query_params.get("accreditation"):
            colleges = colleges.filter(payload__accreditation_facets__contains=[accreditation])
        matching = catalog.rows(PublicOfferingProjection).filter(
            campus_id__in=colleges.order_by().values("campus_id"),
        )
        if degree:
            matching = matching.filter(payload__course__degree__name__icontains=degree)
        field = "annual_amount" if mode == "annual" else "total_amount"
        fees = catalog.fees(scope).filter(Exists(matching.filter(offering_id=OuterRef("offering_id"))))
        envelope.update(self.facets(fees, field, matching, colleges, maximum))
        if maximum is not None:
            fees = fees.filter(**{field + "__lte": maximum})
        order = request.query_params.get("sort", "closest")
        reverse = order == "fee_desc" or (order == "closest" and maximum is not None)
        ordered = fees.order_by(("-" if reverse else "") + field, "offering_id", "schedule_id")
        page, _, _ = catalog.pages(ordered, default=24)
        page = list(page)
        by_offering = {row.offering_id: row for row in matching.filter(offering_id__in=[row.offering_id for row in page])}
        by_campus = {row.campus_id: row.payload for row in colleges.filter(
            campus_id__in={row.campus_id for row in by_offering.values()})}
        for row in page:
            offered = by_offering.get(row.offering_id)
            if offered is None or offered.campus_id not in by_campus:
                continue
            offering = offered.payload
            value = getattr(row, field)
            envelope["results"].append({
                **summarize(by_campus[offered.campus_id]), "course_name": offering["title"],
                "annual_fee": row.annual_amount, "total_fee": row.total_amount, "effective_fee": value,
                "duration_years": offering["duration_months"] / 12 if offering["duration_months"] else None,
                "billing_period": mode, "tuition_status": "confirmed_zero" if value == 0 else "known",
                "schedule_version": row.version_id, "policy_version": row.policy_version_id, **scope,
            })
        total, count = envelope["total_count"], envelope["matching_count"]
        envelope.update(matching_percent=round(count * 100 / total, 1) if total else 0,
                        coverage="verified" if total else "insufficient_data")
        return self.output(catalog, envelope)


class Predictor(CatalogView):
    def predict(self, request, params):
        catalog = CatalogRead(request)
        rank = integer(params, "rank", minimum=1)
        available = list(catalog.references("exam").order_by("public_key").values_list("payload", flat=True)[:150])
        scope = self.scope(catalog, params)
        return self.output(catalog, {"rank": rank, "exam": params.get("exam", "all"),
                                     "category": params.get("category", "OPEN"), "gender": params.get("gender", "Gender-Neutral"),
                                     "home_state": params.get("home_state", ""), "available_exams": available, "results": [],
                                     "coverage": "insufficient_data", "scope": scope,
                                     "counts": {"safe": 0, "moderate": 0, "ambitious": 0, "total": 0}})

    @staticmethod
    def scope(catalog, params):
        kinds = ("exam", "academic_year", *PREDICTOR_REFERENCE_FIELDS)
        scope = {}
        for kind in kinds:
            param = f"{kind}_key"
            if key := params.get(param):
                if not isinstance(key, str) or len(key) > 40:
                    raise ValidationError({param: "Choose an approved scope identity."})
                payload = catalog.references(kind).filter(public_key=key).values_list("payload", flat=True).first()
                if payload is None:
                    raise ValidationError({param: "The selected scope is unavailable in this release."})
                scope[kind] = payload
        links = (
            ("exam_cycle", "exam_id", "exam"), ("rank_list", "exam_cycle_id", "exam_cycle"),
            ("counselling_cycle", "academic_year_id", "academic_year"),
            ("counselling_round", "cycle_id", "counselling_cycle"),
            ("counselling_cycle", "seat_scheme_id", "seat_scheme"),
            ("seat_class", "scheme_id", "seat_scheme"), ("quota", "scheme_id", "seat_scheme"),
            ("category", "scheme_id", "seat_scheme"), ("seat_pool", "scheme_id", "seat_scheme"),
            ("seat_class", "quota_id", "quota"), ("seat_class", "category_id", "category"),
            ("seat_class", "seat_pool_id", "seat_pool"),
        )
        for subject, field, target in links:
            if subject in scope and target in scope and scope[subject].get(field) != scope[target]["id"]:
                raise ValidationError({f"{subject}_key": "The selected scopes do not belong to the same approved combination."})
        return {name: data["id"] for name, data in scope.items()}

    def get(self, request):
        return self.predict(request, request.query_params)

    def post(self, request):
        if not hasattr(request.data, "get"):
            raise ValidationError("Submit an object.")
        return self.predict(request, request.data)


class Correction(CatalogView):
    @transaction.atomic
    def post(self, request, slug):
        catalog = CatalogRead(request)
        row = catalog.college(slug)
        if row is None:
            raise Http404
        serializer = CollegeCorrectionReportSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        report = CorrectionReport.objects.create(campus_id=row.campus_id, created_at=timezone.now(), status="pending",
                                                  **serializer.validated_data)
        return self.output(catalog, {"message": "Thank you. Your correction report has been queued for review.",
                                     "report": CollegeCorrectionReportSerializer(report).data}, status=201)


class Sitemap(CatalogView):
    index = False

    def get(self, request):
        catalog = CatalogRead(request)
        if self.index:
            count = catalog.rows(PublicCollegeProjection).count()
            return self.output(catalog, {"sitemaps": [{"url": f"/api/sitemap/?type=colleges&page={page}"}
                                                      for page in range(1, ceil(count / 1000) + 1)] +
                                                     [{"url": "/api/sitemap/?type=courses"}]})
        kind = request.query_params.get("type", "colleges")
        if kind not in {"colleges", "courses"}:
            return self.output(catalog, {"urls": []})
        rows = catalog.rows(PublicCollegeProjection).order_by("campus_id") if kind == "colleges" else (
            catalog.references("course").order_by("object_id"))
        page = integer(request.query_params, "page", default=1)
        records = rows.values_list("payload", flat=True)[(page - 1) * 1000:page * 1000]
        return self.output(catalog, {"urls": [{"loc": row["canonical_path"], "priority": 0.8} for row in records]})


class Robots(CatalogView):
    def get(self, request):
        return Response({"rules": [{"user_agent": "*", "allow": [], "disallow": ["/"]}], "sitemap": None})


urlpatterns = [
    path("api/colleges/", CollegeList.as_view(), name="v2-college-list"),
    path("api/colleges/search/", CollegeList.as_view(), name="v2-college-search"),
    path("api/colleges/trending/", RankedColleges.as_view(trending=True)),
    path("api/colleges/compare/", CollegeCompare.as_view()),
    path("api/colleges/<slug:slug>/report-correction/", Correction.as_view()),
    path("api/colleges/<slug:slug>/", CollegeDetail.as_view()),
    path("api/seo/courses/", ReferenceView.as_view()),
    path("api/seo/courses/<slug:slug>/", ReferenceView.as_view()),
    path("api/seo/states/", GeographyView.as_view()),
    path("api/seo/states/<str:state>/", GeographyView.as_view()),
    path("api/seo/cities/", GeographyView.as_view(field="city")),
    path("api/seo/cities/<str:city>/", GeographyView.as_view(field="city")),
    path("api/seo/top-colleges/", RankedColleges.as_view()),
    path("api/seo/top-colleges/<str:location>/", RankedColleges.as_view()),
    path("api/insights/fee-atlas/", FeeAtlas.as_view()),
    path("api/predictor/", Predictor.as_view()),
    path("api/sitemap/index/", Sitemap.as_view(index=True)),
    path("api/sitemap/", Sitemap.as_view()),
    path("api/robots/", Robots.as_view()),
    path("api/v2/catalog/scopes/", FeeScopes.as_view()),
    path("api/v2/catalog/exams/", ReferenceView.as_view(kind="exam")),
    path("api/v2/catalog/exams/<slug:slug>/", ReferenceView.as_view(kind="exam")),
    path("api/v2/catalog/universities/", ReferenceView.as_view(kind="organization")),
    path("api/v2/catalog/universities/<uuid:slug>/", ReferenceView.as_view(kind="organization")),
    path("api/v2/catalog/scholarships/", ReferenceView.as_view(kind="scholarship")),
    path("api/v2/catalog/career-courses/", CareerCourses.as_view()),
]
