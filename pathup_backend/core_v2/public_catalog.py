"""Release-scoped catalog queries shared by the Finder, detail and insights APIs."""

import logging
from django.conf import settings
from decimal import Decimal, InvalidOperation
from uuid import UUID

from django.core.cache import cache
from django.db.models import Exists, F, IntegerField, OuterRef, Q, Subquery, Value
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast, NullIf
from django.utils import timezone
from rest_framework.exceptions import APIException, ValidationError

from .application import PublicReferenceProjection
from .governance import PublicCollegeProjection, PublicFeeProjection, PublicOfferingProjection, PublicationCursor
from .publication import CURSOR
from .public_views import ActiveCatalogRelease, ActiveCollege, ActiveFee, ActiveOffering, ActiveReference
from .releases import _still_valid

LOG = logging.getLogger(__name__)
SUMMARY = ("id", "name", "slug", "city", "state", "district", "ownership_type", "rating", "nirf_rank",
           "established_year", "university_name", "course_count", "min_fee", "website_url", "logo_url",
           "verification_status", "identity_verified", "last_verified_at")
VIEW_MODELS = {PublicCollegeProjection: ActiveCollege, PublicOfferingProjection: ActiveOffering,
               PublicReferenceProjection: ActiveReference, PublicFeeProjection: ActiveFee}

OWNERSHIP_ALIASES = {"government": "public", "public": "public", "private": "private", "aided": "aided",
                     "public-private": "public_private", "public_private": "public_private"}


def ownership_values(params):
    values = {value.strip().lower() for group in params.getlist("ownership_type") for value in group.split(",")
              if value.strip()}
    if values - OWNERSHIP_ALIASES.keys():
        raise ValidationError({"ownership_type": "Choose a supported ownership type."})
    return sorted({OWNERSHIP_ALIASES[value] for value in values})


class ReleaseChanged(APIException):
    status_code = 409
    default_code = "release_changed"
    default_detail = "The active catalog release changed. Reload the first page."


def integer(params, key, *, default=None, minimum=1, maximum=2147483647):
    raw = params.get(key)
    if raw in (None, ""):
        return default
    try:
        result = int(str(raw))
    except (TypeError, ValueError):
        result = 0 if minimum > 0 else -1
    if not minimum <= result <= maximum:
        raise ValidationError({key: f"Enter an integer between {minimum} and {maximum}."})
    return result


def money(params, key):
    raw = params.get(key)
    if raw in (None, ""):
        return None
    try:
        value = Decimal(str(raw))
    except InvalidOperation:
        value = Decimal("NaN")
    if not value.is_finite() or not 0 <= value < Decimal("100000000000000") or value.as_tuple().exponent < -2:
        raise ValidationError({key: "Enter a nonnegative amount with up to two decimal places."})
    return value


def fee_scope(params, *, default_basis="annual"):
    years = {field: integer(params, field) for field in ("academic_year_id", "audience_id", "cohort_year_id")}
    basis = params.get("fee_basis") or default_basis
    currency = params.get("currency")
    scope = params.get("study_year_scope")
    if basis not in {"annual", "full_program"}:
        raise ValidationError({"fee_basis": "Choose annual or full_program."})
    if currency and (len(currency) != 3 or not currency.isascii() or not currency.isalpha()):
        raise ValidationError({"currency": "Enter a three-letter currency code."})
    if scope and len(scope) > 24:
        raise ValidationError({"study_year_scope": "Choose an available study-year scope."})
    if any(value is None for value in years.values()) or not currency or not scope:
        return None
    return {**years, "study_year_scope": scope, "fee_basis": basis, "currency": currency.upper()}


def active_cursor():
    now = timezone.now()
    return PublicationCursor.objects.filter(
        Q(active_release__valid_until__isnull=True) | Q(active_release__valid_until__gt=now),
        Q(active_release__invalidated_at__isnull=True) | Q(active_release__invalidated_at__gt=now),
        environment=CURSOR, active_release__activated_at__isnull=False, active_release__selection_at__lte=now,
    )


class CatalogRead:
    def __init__(self, request):
        self.request = request
        self.params = request.query_params
        hint = self.params.get("release") or request.headers.get("X-PathUp-Release")
        self.use_views = "phase3a_public" in settings.DATABASES
        if self.use_views:
            self.release = ActiveCatalogRelease.objects.using("phase3a_public").first()
        else:
            release = active_cursor().select_related("active_release").defer("active_release__selection_manifest").first()
            self.release = release.active_release if release else None
        if hint:
            try:
                key = UUID(hint)
            except ValueError:
                raise ValidationError({"release": "Enter a valid release identifier."}) from None
            if self.release is None or key != self.release.release_key:
                raise ReleaseChanged()

    @property
    def key(self):
        return str(self.release.release_key) if self.release else None

    def assert_current(self):
        if self.release:
            reader = (ActiveCatalogRelease.objects.using("phase3a_public").filter(pk=self.release.pk)
                      if self.use_views else active_cursor().filter(active_release_id=self.release.pk))
            if not reader.exists():
                raise ReleaseChanged()

    def rows(self, model):
        if self.use_views:
            rows = VIEW_MODELS[model].objects.using("phase3a_public")
            return rows.filter(release_id=self.release.pk) if self.release else rows.none()
        if self.release is None:
            return model.objects.none()
        return model.objects.filter(_still_valid(), release_id=self.release.pk).filter(
            Exists(active_cursor().filter(active_release_id=OuterRef("release_id"))),
        )

    def references(self, kind):
        return self.rows(PublicReferenceProjection).filter(kind=kind)

    def route(self, path):
        return self.references("public_route").filter(public_key=path).values_list("payload", flat=True).first()

    def fees(self, scope):
        rows = self.rows(PublicFeeProjection)
        return rows.none() if scope is None else rows.filter(**scope)

    def pages(self, queryset, *, default=30, maximum=100):
        limit = integer(self.params, "limit", default=default, maximum=maximum)
        offset = integer(self.params, "offset", default=0, minimum=0, maximum=100000)
        return queryset[offset:offset + limit], limit, offset

    def link(self, offset, limit):
        params = self.params.copy()
        params["offset"] = offset
        params["limit"] = limit
        if self.key:
            params["release"] = self.key
        return self.request.build_absolute_uri(self.request.path + "?" + params.urlencode())

    def page(self, count, results, limit, offset):
        return {"count": count, "next": self.link(offset + limit, limit) if offset + limit < count else None,
                "previous": self.link(max(offset - limit, 0), limit) if offset else None,
                "release": self.key, "results": results}

    def college(self, identifier):
        return self.rows(PublicCollegeProjection).filter(
            Q(payload__slug=identifier) | Q(payload__public_key=identifier) | Q(payload__aliases__contains=[identifier]),
        ).order_by("campus_id").first()

    def course(self, identifier):
        return self.references("course").filter(
            Q(public_key=identifier) | Q(payload__public_key=identifier) | Q(payload__aliases__contains=[identifier]),
        ).order_by("object_id").first()

    def offering_filters(self):
        fields = {
            "stream": "course__specialization__stream__name__icontains",
            "degree": "course__degree__name__icontains",
            "course__degree": "course__degree__name__icontains",
            "discipline": "course__specialization__name__icontains",
            "course__specialization": "course__specialization__name__icontains",
            "study_mode": "mode__iexact",
        }
        offerings = self.rows(PublicOfferingProjection)
        applied = False
        for name, lookup in fields.items():
            if value := self.params.get(name, "").strip():
                offerings = offerings.filter(**{"payload__" + lookup: value})
                applied = True
        if exam := self.params.get("entrance_exam", "").strip().lower():
            offerings = offerings.filter(payload__exam_slugs__contains=[exam])
            applied = True
        if course := self.params.get("course_slug") or self.params.get("public_course_id") or self.params.get("course"):
            row = self.course(course)
            offerings = offerings.filter(course_id=row.object_id) if row else offerings.none()
            applied = True

        bounds = any(self.params.get(name) for name in ("min_tuition_fee", "max_tuition_fee",
                                                       "offered_courses__tuition_fee__gt", "max_budget"))
        wants_fee = bounds or (self.params.get("ordering") not in {"min_fee", "-min_fee"} and any(
            self.params.get(key) for key in ("academic_year_id", "audience_id", "cohort_year_id", "study_year_scope",
                                             "currency", "fee_basis"))
        )
        scope = fee_scope(self.params) if wants_fee else None
        if wants_fee:
            if scope is None:
                return offerings.none(), True, "fee_scope_required"
            _, fees = self.comparable_fees(scope)
            fees = fees.filter(offering_id=OuterRef("offering_id"))
            offerings = offerings.filter(Exists(fees))
        return offerings, applied or wants_fee, "available"

    def comparable_fees(self, scope):
        field = "annual_amount" if scope["fee_basis"] == "annual" else "total_amount"
        fees = self.fees(scope).filter(**{field + "__isnull": False})
        for name, operator in (("min_tuition_fee", "gte"), ("max_tuition_fee", "lte"),
                               ("offered_courses__tuition_fee__gt", "gt"), ("max_budget", "lte")):
            if (bound := money(self.params, name)) is not None:
                fees = fees.filter(**{f"{field}__{operator}": bound})
        return field, fees

    def colleges(self):
        colleges = self.rows(PublicCollegeProjection)
        for name in ("name", "state", "city", "district", "institution_type", "university"):
            if value := self.params.get(name, "").strip():
                field = "university_name" if name == "university" else name
                operator = "iexact" if name == "institution_type" else "icontains"
                colleges = colleges.filter(**{f"payload__{field}__{operator}": value})
        if ownership := ownership_values(self.params):
            colleges = colleges.filter(payload__ownership_type__in=ownership)
        if accreditation := self.params.get("accreditation", "").strip():
            colleges = colleges.filter(payload__accreditation_facets__contains=[accreditation])
        if (rating := money(self.params, "min_rating")) is not None:
            # Legacy rating has no approved common reporting scale.
            if rating > 5:
                raise ValidationError({"min_rating": "Enter a rating between 0 and 5."})
            colleges = colleges.none()
        offerings, has_offering_scope, coverage = self.offering_filters()
        if has_offering_scope:
            colleges = colleges.filter(Exists(offerings.filter(campus_id=OuterRef("campus_id"))))
        ordering = self.params.get("ordering", "name")
        names = {"name": "payload__name", "-name": "-payload__name",
                 "asc": "payload__name", "desc": "-payload__name"}
        if ordering in names:
            return colleges.order_by(names[ordering], "campus_id"), coverage
        if ordering == "established_year":
            year = Cast(NullIf(KeyTextTransform("established_year", "payload"), Value("null")), IntegerField())
            return colleges.order_by(year.asc(nulls_last=True), "payload__name", "campus_id"), coverage
        if ordering in {"min_fee", "-min_fee"}:
            scope = fee_scope(self.params)
            if scope is None:
                return colleges.none(), "fee_scope_required"
            field, fees = self.comparable_fees(scope)
            campus_offerings = offerings.filter(campus_id=OuterRef(OuterRef("campus_id"))).order_by()
            amounts = fees.filter(offering_id__in=Subquery(campus_offerings.values("offering_id")))
            colleges = colleges.annotate(comparable_fee=Subquery(amounts.order_by(field, "schedule_id").values(field)[:1]))
            fee = F("comparable_fee")
            return colleges.order_by(fee.desc(nulls_last=True) if ordering.startswith("-") else fee.asc(nulls_last=True),
                                     "payload__name", "campus_id"), coverage
        raise ValidationError({"ordering": "Choose a supported catalog sort."})

    def search(self, colleges, query, offset, limit):
        if not query:
            return None
        if any(param not in {"q", "offset", "limit", "release"} for param in self.params):
            return None
        if self.release is None:
            return None
        try:
            from colleges.search_service import get_meilisearch_client
            marker = cache.get(f"public_generation:{self.release.release_key}")
            if marker != self.release.selection_manifest_hash:
                return None
            client = get_meilisearch_client()
            from .generation_effects import generation_index
            index = client.index(generation_index(self.release, "campuses"))
            result = index.search(query, {"offset": offset, "limit": limit, "attributesToRetrieve": ["id"]})
        except Exception as error:
            LOG.debug("V2 generation search unavailable (%s)", type(error).__name__)
            return None
        ids = [row["id"] for row in result["hits"]]
        data = {obj.payload.get("public_key"): summarize(obj.payload)
                for obj in colleges.filter(payload__public_key__in=ids)}
        if any(key not in data for key in ids):
            return None
        return {"count": result["estimatedTotalHits"], "results": [data[key] for key in ids]}


def summarize(payload):
    return {name: payload.get(name) for name in SUMMARY} | {
        "public_key": payload.get("public_key"), "canonical_path": payload.get("canonical_path"),
    }


def detail(catalog, row):
    college = summarize(row.payload)
    college.update(row.payload.get("detail", {}))
    courses = list(catalog.rows(PublicOfferingProjection).filter(campus_id=row.campus_id)
                   .order_by("offering_id").values_list("payload", flat=True))
    college.update({
        "courses": courses, "videos": [],
        "placements_summary": None, "cutoffs": [cutoff for course in courses
                                                 for admission in course["admission_scopes"]
                                                 for cutoff in admission["cutoffs"]],
        "admissions_info": None, "scholarships_info": None, "college_faqs": [], "rating": None,
        "placement_rate": None, "average_salary": None, "highest_salary": None, "placement_year": None,
        "nirf_year": None, "nirf_category": None, "aicte_id": None, "logo": None,
        "seo_title": None, "seo_description": None, "placement_image_url": None, "major_recruiters": [],
    })
    return college
