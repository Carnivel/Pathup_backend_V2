"""Build public DTOs exclusively from verified versions in a single release."""

from collections import defaultdict
from decimal import Decimal
from urllib.parse import urlsplit

from django.db.models import F, Q
from django.utils import timezone

from .application import PublicReferenceProjection
from .evidence import VerificationStatus, canonical_value
from .governance import AssertionEvidence, CareerCourse
from .outcomes import StudentReview

PREDICTOR_REFERENCE_FIELDS = {
    "exam_cycle": ("exam_id", "cycle_year", "cycle_code"),
    "counselling_cycle": ("authority_id", "academic_year_id", "seat_scheme_id", "scheme_code"),
    "seat_scheme": ("authority_id", "scheme_code", "edition_code"),
    "seat_class": ("scheme_id", "quota_id", "category_id", "seat_pool_id"),
    "quota": ("scheme_id", "code", "label"),
    "category": ("scheme_id", "code", "label"),
    "seat_pool": ("scheme_id", "code", "label"),
    "rank_list": ("exam_cycle_id", "authority_id", "list_code", "rank_order"),
    "counselling_round": ("cycle_id", "round_code", "round_type", "sort_order"),
}


def pick(fields, *names):
    return {name: fields.get(name) for name in names}


def public_url(value):
    if not value:
        return None
    try:
        url = urlsplit(value)
    except ValueError:
        return None
    return value if url.scheme == "https" and url.hostname and not url.username and not url.password else None


class CompatibilityPayloads:
    def __init__(self, release, by_kind, *, verification=None):
        self.release = release
        self.by_kind = by_kind
        self.verification = verification or {
            "field_statuses": {}, "overall_statuses": {}, "last_verified_at": {}, "deadlines": {},
        }
        self.version_by_key = {}
        self.objects = {}
        self.children = defaultdict(list)
        self.routes = {}
        self.canonical_routes = defaultdict(list)
        self.legacy_keys = defaultdict(list)
        self.course_states = defaultdict(dict)
        self.reviews = defaultdict(list)
        self.career_links = defaultdict(list)
        self.day = release.selection_at.date().isoformat()
        for group in by_kind.values():
            for version in group:
                record = version.typed_snapshot
                self.version_by_key[record["object_key"]] = version
                self.objects[record["object_key"]] = record["fields"]
                for relation in record["dependency_versions"]:
                    self.children[(record["kind"], relation, record["fields"][relation])].append(record)
        for version in by_kind["public_route"]:
            key, fields = self.snapshot(version)
            if fields["site"] == "main" and fields["effective_at"] <= canonical_value(release.selection_at):
                self.routes[key] = fields
                if fields["is_canonical"]:
                    self.canonical_routes[fields["object_id"]].append(fields["normalized_path"])
        for version in by_kind["identity_binding"]:
            _, fields = self.snapshot(version)
            if fields["status"] == "mapped" and fields["namespace"] in {
                "legacy:college", "legacy:college_slug", "public_course_id", "core_course_slug",
            }:
                self.legacy_keys[(fields["namespace"], fields["object_id"])].append(fields["external_key"])
        self.sources = self._citations()
        self._review_payloads()
        self._career_payloads()

    @staticmethod
    def snapshot(version):
        record = version.typed_snapshot
        return record["object_key"], record["fields"]

    def _citations(self):
        citations = defaultdict(dict)
        version_ids = [row.pk for kind in ("campus", "course", "offering") for row in self.by_kind[kind]]
        fresh = Q(locator__document__source__review_due_at__isnull=True) | Q(locator__document__source__review_due_at__gt=timezone.now())
        for start in range(0, len(version_ids), 500):
            links = AssertionEvidence.objects.filter(
                fresh,
                assertion__version_id__in=version_ids[start:start + 500],
                assertion__status="accepted", evidence_role="supports",
                locator__document__rights_code="citation", locator__document__source__rights_code="citation",
                locator__document__source__status="approved",
            ).values_list("assertion__version_id", "locator_id", "locator__document__canonical_url", "locator__page",
                          "locator__section", "locator__table_label", "locator__row_no", "locator__column_no", "locator__anchor")
            for version_id, locator_id, url, page, section, table, row, column, anchor in links.iterator(chunk_size=500):
                if public_url(url):
                    citations[version_id][locator_id] = {"url": url, "page": page, "section": section, "table": table,
                                                        "row": row, "column": column, "anchor": anchor}
        return {key: list(values.values()) for key, values in citations.items()}

    def fields(self, key):
        return self.objects.get(key, {})

    def linked(self, kind, relation, key):
        return [row["fields"] for row in self.children[(kind, relation, key)]]

    def _review_payloads(self):
        campus_keys = {version.object_id: version.typed_snapshot["object_key"] for version in self.by_kind["campus"]}
        if not campus_keys:
            return
        courses = {version.object_id: version.typed_snapshot["object_key"] for version in self.by_kind["course"]}
        offering_scope = {
            version.object_id: (fields["campus_id"], fields["course_id"])
            for version in self.by_kind["offering"] for key, fields in [self.snapshot(version)]
            if fields["offering_status"] == "active"
        }
        allowed_pairs = set(offering_scope.values())
        reviews = StudentReview.objects.filter(
            moderation_status="approved", moderated_by__isnull=False, moderated_at__lte=self.release.selection_at,
            updated_at__lte=F("moderated_at"), campus_id__in=campus_keys,
        ).order_by("-moderated_at", "-pk")
        for row in reviews.iterator(chunk_size=500):
            campus = campus_keys.get(row.campus_id)
            course = courses.get(row.course_id)
            if not campus or len(self.reviews[campus]) == 50:
                continue
            if row.course_id and (campus, course) not in allowed_pairs:
                continue
            if row.offering_id:
                offered_campus, offered_course = offering_scope.get(row.offering_id, (None, None))
                if offered_campus != campus or (course and offered_course != course):
                    continue
            self.reviews[campus].append({
                "id": row.pk, "rating_score": canonical_value(row.rating_score), "review_text": row.review_text[:1000],
                "created_at": canonical_value(row.created_at), "course_name": self.label(course),
                "reviewer_role": row.reviewer_role if row.reviewer_role in {"Student", "Alumni"} else "Reviewer",
            })

    def _career_payloads(self):
        courses = {version.object_id for version in self.by_kind["course"]}
        relationships = CareerCourse.objects.filter(active=True, publication__commit_position__lte=self.release.commit_position)
        relationships = relationships.select_related("career").order_by("course_id", "career_id", "link_kind")
        for row in relationships.iterator(chunk_size=500):
            if row.course_id in courses:
                self.career_links[row.course_id].append({"id": row.career_id, "name": row.career.career_name,
                                                         "slug": row.career.slug, "kind": row.link_kind})

    def label(self, key):
        fields = self.fields(key)
        return fields.get("display_name") or fields.get("label") or fields.get("title") or fields.get("name")

    def _identity(self, key, collection, namespace):
        prefix = f"/{collection}/"
        canonicals = [path[len(prefix):] for path in self.canonical_routes[key]
                      if path.startswith(prefix) and "/" not in path[len(prefix):]]
        aliases = sorted(set(self.legacy_keys[(namespace, key)]))
        numeric = next((value for value in aliases if value.isascii() and value.isdecimal()), None)
        slug = sorted(canonicals)[0] if canonicals else numeric if collection == "courses" else key
        return {"id": int(numeric) if numeric else key, "public_key": key,
                "slug": slug or key, "canonical_path": prefix + (slug or key),
                "aliases": aliases + sorted(set(canonicals))}

    def is_verified_key(self, object_key):
        version = self.version_by_key.get(object_key)
        if version is None:
            return False
        return self.verification["overall_statuses"].get(version.pk) == VerificationStatus.VERIFIED

    def _version_verification_meta(self, version, identity_fields=()):
        statuses = self.verification["field_statuses"].get(version.pk, {})
        overall = self.verification["overall_statuses"].get(version.pk, VerificationStatus.UNVERIFIED)
        last_verified = self.verification["last_verified_at"].get(version.pk)
        identity_verified = bool(identity_fields) and all(
            statuses.get(f) == VerificationStatus.VERIFIED for f in identity_fields if statuses.get(f) is not None
        )
        return {
            "verification_status": overall,
            "is_verified": overall == VerificationStatus.VERIFIED,
            "identity_verified": identity_verified,
            "last_verified_at": last_verified.isoformat() if last_verified else None,
            "field_statuses": statuses,
        }

    def college(self, version):
        key, fields = self.snapshot(version)
        identity = self._identity(key, "colleges", "legacy:college")
        identity["aliases"] += self.legacy_keys[("legacy:college_slug", key)]
        # Safeguard: only expose verified affiliations as established facts on public college records.
        affiliations = [{"name": self.label(row["awarding_org_id"]), "role": row["role"],
                         "university_path": f"/universities/{row['awarding_org_id']}"
                         if self.fields(row["awarding_org_id"]).get("organization_kind") == "university" else None,
                         "from": row["start_on"], "until": row["end_on"]}
                        for rec in self.children[("affiliation", "campus_id", key)]
                        for row in [rec["fields"]]
                        if self.is_verified_key(rec["object_key"])
                        and row["scope_kind"] == "campus" and row["start_on"] <= self.day
                        and (not row["end_on"] or self.day < row["end_on"])]
        v_meta = self._version_verification_meta(version, ("display_name", "state_id", "organization_id"))
        college = {
            **identity, "name": fields["display_name"], "state": self.label(fields["state_id"]),
            "district": self.label(fields["district_id"]), "city": self.label(fields["city_id"]),
            "ownership_type": fields["ownership_type"], "website_url": public_url(fields["website_url"]),
            "established_year": fields["established_year"], "university_name": affiliations[0]["name"] if affiliations else None,
            "course_count": 0, "min_fee": None, "nirf_rank": None, "rating": None, "logo_url": None,
            "institution_type": self.fields(fields["organization_id"]).get("organization_kind"),
            "verification_status": v_meta["verification_status"],
            "identity_verified": v_meta["identity_verified"],
            "last_verified_at": v_meta["last_verified_at"],
        }
        facilities = [self.label(row["facility_id"]) for row in self.linked("campus_facility", "campus_id", key)
                      if row["availability"] == "available"]
        accreditation = self.accreditation(key)
        identifiers = []
        for row in self.linked("campus_identifier", "owner_id", key):
            if row["verification_status"] == "verified" and row["valid_from"] <= self.day and (
                row["valid_to"] is None or self.day < row["valid_to"]
            ):
                identifiers.append({"value": row["raw_value"], "valid_from": row["valid_from"]})
        college["accreditation_facets"] = [row["body_name"] for row in accreditation if row["body_name"]]
        images = []
        for row in sorted(self.linked("campus_media", "campus_id", key), key=lambda item: item["sort_order"]):
            if row["rights_code"] not in {"public_display", "licensed_public"} or not public_url(row["asset_key"]):
                continue
            if row["kind"] == "logo" and row["is_primary"]:
                college["logo_url"] = row["asset_key"]
            if row["kind"] == "image":
                images.append({"image": row["asset_key"], "caption": row["caption"], "is_primary": row["is_primary"]})
        reviews = self.reviews.get(key, [])
        review_summary = None if not reviews else {
            "total_reviews": len(reviews),
            "avg_rating": canonical_value((sum(Decimal(row["rating_score"]) for row in reviews) / len(reviews))
                                          .quantize(Decimal("0.01"))),
        }
        if fields.get("campus_image"):
            images.insert(0, {"image": fields["campus_image"], "caption": fields["display_name"], "is_primary": True})
        college["detail"] = {
            "campus_image": fields.get("campus_image"),
            "maps_url": public_url(fields.get("maps_url")),
            "youtube_url": public_url(fields.get("youtube_url")),
            "country": self.label(fields["country_id"]), "email": fields["public_email"],
            "phone_number": fields["public_phone"], "latitude": fields["latitude"], "longitude": fields["longitude"],
            "address_line": ", ".join(value for value in (fields["address_line1"], fields["address_line2"]) if value) or None,
            "campus_code": fields["campus_code"], "university": {"name": college["university_name"],
                                                                 "path": affiliations[0]["university_path"]}
            if college["university_name"] else None,
            "status": "completed", "version": version.version_no, "affiliations": affiliations,
            "institutional_identifiers": identifiers,
            "accreditations": accreditation, "facilities": [item for item in facilities if item],
            "images": images, "reviews": reviews, "reviews_summary": review_summary,
            "description": next((row["body"] for row in self.linked("campus_content", "campus_id", key)
                                 if row["content_code"] == "overview" and row["locale"] in {"en", "en-IN"}), None),
            "placements": self.placements(key), "scholarships": self.scholarships(key),
            "ratings": [pick(row, "rating_source", "raw_value", "scale_min", "scale_max", "sample_count", "period_code")
                        for row in self.linked("rating_observation", "subject_id", key)],
            "rankings": [{**pick(row, "rank_low", "rank_high"), **pick(self.fields(row["edition_id"]),
                                                                      "scheme_code", "edition_year", "category_code")}
                         for rec in self.children[("ranking_result", "subject_id", key)]
                         for row in [rec["fields"]]
                         if self.is_verified_key(rec["object_key"])],
            "sources": self.sources.get(version.pk, []),
            "verification": v_meta,
            "last_verified_at": v_meta["last_verified_at"],
        }
        return college

    def accreditation(self, key):
        result = []
        for rec in self.children[("accreditation_award", "subject_id", key)]:
            # Safeguard: never display unsupported accreditation/regulatory claims as established facts.
            if not self.is_verified_key(rec["object_key"]):
                continue
            row = rec["fields"]
            if row["award_status"] == "active" and row["valid_from"] <= self.day and (
                row["valid_to"] is None or self.day < row["valid_to"]
            ):
                scheme = self.fields(row["scheme_id"])
                result.append({"body_name": self.label(scheme.get("body_id")), "name": scheme.get("name"),
                               "grade": row["grade_code"], **pick(row, "valid_from", "valid_to", "score")})
        return result

    def placements(self, key):
        result = []
        for record in self.children[("placement_cohort", "subject_id", key)]:
            fields = record["fields"]
            metrics = self.linked("placement_metric", "cohort_id", record["object_key"])
            result.append({**pick(fields, "cohort_code", "reporting_basis", "period_start", "period_end"),
                           "academic_year": self.year(fields["academic_year_id"]),
                           "metrics": [pick(value, "metric_code", "value", "unit", "currency", "population_code",
                                            "basis_code", "denominator", "denominator_definition") for value in metrics]})
        return result

    def year(self, key):
        fields = self.fields(key)
        return f'{fields["start_year"]}-{fields["end_year"]}' if fields else None

    def scholarships(self, key):
        result = []
        for scope in self.linked("scholarship_scope", "target_id", key):
            if scope["disposition"] == "include":
                window = self.fields(scope["window_id"])
                result.append({"name": self.label(window.get("scholarship_id")),
                               **pick(window, "benefit_kind", "amount", "currency", "opens_at", "closes_at")})
        return result

    def course(self, key):
        fields = self.fields(key)
        discipline = self.fields(fields["discipline_id"])
        identity = self._identity(key, "courses", "public_course_id")
        identity["aliases"] += self.legacy_keys[("core_course_slug", key)]
        return {**identity, "name": fields["title"], "title": fields["title"],
                "degree": {"name": self.label(fields["degree_id"])},
                "specialization": {"name": discipline.get("title"), "stream": {"name": self.label(discipline.get("stream_id"))}},
                "duration_months": fields["standard_duration_months"], "overview": fields["overview"]}

    def offering(self, version):
        key, fields = self.snapshot(version)
        course = self.course(fields["course_id"])
        exam_slugs = set()
        admissions = []
        for scope in self.children[("admission_scope", "offering_id", key)]:
            scope_key = scope["object_key"]
            grain = scope["fields"]
            for requirement in self.linked("admission_requirement", "scope_id", scope_key):
                cycle = self.fields(requirement.get("exam_cycle_id"))
                exam = self.fields(cycle.get("exam_id"))
                if exam.get("slug"):
                    exam_slugs.add(exam["slug"])
            seat = self.fields(grain["seat_class_id"])
            cycle = self.fields(grain["counselling_cycle_id"])
            admissions.append({
                "id": scope_key, "pathway": grain["pathway_code"], "seat_scheme": grain["seat_scheme_id"],
                "academic_year": self.year(cycle.get("academic_year_id")), "authority": self.label(cycle.get("authority_id")),
                "quota": self.label(seat.get("quota_id")), "category": self.label(seat.get("category_id")),
                "seat_pool": self.label(seat.get("seat_pool_id")),
                "intake": self.linked("intake", "admission_scope_id", scope_key),
                "requirements": [pick(row, "requirement_code", "operator_code", "threshold", "threshold_unit",
                                      "qualification_level", "subject_code", "source_text")
                                 for row in self.linked("admission_requirement", "scope_id", scope_key)],
                "cutoffs": [{**pick(row, "opening_rank", "closing_rank", "observation_status"),
                             "round": self.fields(row["round_id"]).get("round_code"),
                             "rank_list": self.fields(row["rank_list_id"]).get("list_code")}
                            for row in self.linked("cutoff", "admission_scope_id", scope_key)],
            })
        course_version = self.version_by_key.get(fields["course_id"])
        course_v_meta = (
            self._version_verification_meta(course_version, ("title", "degree_id"))
            if course_version else {"verification_status": VerificationStatus.UNVERIFIED, "is_verified": False, "last_verified_at": None}
        )
        offering_v_meta = self._version_verification_meta(version, ("campus_id", "course_id"))
        entry = {
            "id": key, "campus": fields["campus_id"], "course": course,
            "title": fields["official_title"] or course["name"], "mode": fields["mode_code"],
            "duration_months": fields["duration_months"], "is_offered": True, "exam_slugs": sorted(exam_slugs),
            "tuition_fee": None, "tuition_status": "unknown", "admission_scopes": admissions,
            "placements": self.placements(key), "accreditations": self.accreditation(key),
            "sources": self.sources.get(version.pk, []),
            "verification": offering_v_meta,
            "course_verification": course_v_meta,
        }
        geo_key = self.fields(fields["campus_id"]).get("state_id")
        if geo_key:
            self.course_states[fields["course_id"]].setdefault(self.label(geo_key), set()).add(fields["campus_id"])
        return entry

    def add_references(self):
        rows = []
        reference_kinds = ("course", "public_route", "exam", "scholarship", "organization", "academic_year",
                           "fee_audience", *PREDICTOR_REFERENCE_FIELDS)
        for kind in reference_kinds:
            for version in self.by_kind[kind]:
                key, fields = self.snapshot(version)
                if kind == "course":
                    payload = self.course(key)
                    payload["state_breakdown"] = [{"name": name, "state": name, "count": len(campuses)}
                                                  for name, campuses in sorted(self.course_states[key].items())]
                    payload["total_colleges"] = len(set().union(*self.course_states[key].values()))
                    payload["career_links"] = self.career_links.get(version.object_id, [])
                    public_key = payload["slug"]
                elif kind == "public_route":
                    if key not in self.routes:
                        continue
                    destination = self.routes.get(fields["redirect_to_route_id"], {})
                    payload = {"path": fields["normalized_path"], "state": fields["route_state"],
                               "object": fields["object_id"], "redirect": destination.get("normalized_path"),
                               "canonical": fields["is_canonical"]}
                    public_key = fields["normalized_path"]
                else:
                    payload = {"id": key, "name": self.label(key)}
                    exposed = {
                        "exam": ("slug", "code"), "scholarship": ("code",),
                        "organization": ("organization_kind", "country_code"), "academic_year": ("start_year", "end_year"),
                        "fee_audience": ("label", "definition", "residency_scope", "category_scope"),
                        **PREDICTOR_REFERENCE_FIELDS,
                    }
                    payload.update(pick(fields, *exposed[kind]))
                    if kind == "fee_audience":
                        payload["quota"] = self.label(fields["quota_id"])
                    if kind == "exam":
                        payload["authority"] = self.label(fields["authority_id"])
                        payload["official_url"] = public_url(fields["official_url"])
                        payload["cycles"] = [pick(cycle, "cycle_year", "cycle_code", "registration_opens",
                                                  "registration_closes", "exam_on", "result_on")
                                             for cycle in self.linked("exam_cycle", "exam_id", key)]
                    if kind == "scholarship":
                        payload["provider"] = self.label(fields["provider_id"])
                        payload["official_url"] = public_url(fields["official_url"])
                        payload["windows"] = [
                            {**pick(window, "opens_at", "closes_at", "benefit_kind", "amount", "currency", "percentage"),
                             "academic_year": self.year(window["academic_year_id"]),
                             "application_url": public_url(window["application_url"])}
                            for window in self.linked("scholarship_window", "scholarship_id", key)
                        ]
                    if kind in {"academic_year", "fee_audience"}:
                        payload["scope_id"] = version.object_id
                    public_key = key
                rows.append(PublicReferenceProjection(release=self.release, object_id=version.object_id,
                                                      version=version, kind=kind, public_key=public_key, payload=payload))
        PublicReferenceProjection.objects.bulk_create(rows, batch_size=500)
