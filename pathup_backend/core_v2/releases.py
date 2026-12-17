"""Immutable SQL generations and explicitly scoped public read models."""

from collections import defaultdict
from datetime import datetime, time, timezone as utc
from decimal import Decimal
from uuid import uuid4

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Min, Q
from django.utils import timezone

from cms.models import EditorialAuditLog
from cms.permissions import ROLE_PUBLISHER

from .catalog_payloads import CompatibilityPayloads, pick
from .evidence import VerificationStatus, assess_authority, canonical_value, digest, versions_verification_summary
from .fee_math import BASES, RECURRING
from .governance import (
    AssertionEvidence, EffectiveSelection, FieldAssertion, ProjectionWatermark, PublicCollegeProjection,
    PublicFeeProjection, PublicOfferingProjection, PublicationCursor, PublishedRelease, SourceDocument, SourceRegistry,
)
from .proposal import authorize, require_process


def _verified_versions(versions, at):
    expected = {}
    verified = defaultdict(set)
    deadlines = {}
    for version in versions:
        fields = version.typed_snapshot["fields"]
        expected[version.pk] = {field for field, value in fields.items() if value is not None}
    version_ids = list(expected)
    for offset in range(0, len(version_ids), 2000):
        chunk = version_ids[offset:offset + 2000]
        by_id = {version.pk: version for version in versions[offset:offset + 2000]}
        eligible = FieldAssertion.objects.filter(version_id__in=chunk, status="accepted", verified_at__lte=at).filter(
            Q(review_due_at__isnull=True) | Q(review_due_at__gt=at),
        )
        claims = {}
        for pk, version_id, field, fingerprint, due in eligible.values_list(
            "pk", "version_id", "field_code", "value_digest", "review_due_at",
        ):
            version = by_id[version_id].typed_snapshot
            if field in version["fields"] and fingerprint == digest(version["fields"][field]):
                claims[pk] = (version_id, version["kind"], field, due)
        # Fetch each document and source once per chunk instead of sending their JSON and text with every edge.
        edges = list(AssertionEvidence.objects.filter(assertion_id__in=claims).values_list(
            "assertion_id", "evidence_role", "locator__document_id",
        ))
        documents = {row[0]: row[1:] for row in SourceDocument.objects.filter(pk__in={edge[2] for edge in edges}).values_list(
            "pk", "source__status", "source__trust_scope", "source__rights_code", "source__review_due_at",
            "rights_code", "fetched_at", "artifact_ref", "content_sha256",
        )}
        failed = set()
        supports = set()
        for assertion_id, role, document_id in edges:
            version_id, kind, field, due = claims[assertion_id]
            try:
                deadline = assess_authority(kind, field, at, *documents[document_id])
            except ValidationError:
                failed.add(assertion_id)
                continue
            if role == "supports":
                supports.add(assertion_id)
            for boundary in (deadline, due):
                if boundary is not None:
                    deadlines[version_id] = min(deadlines.get(version_id, boundary), boundary)
        for key in supports - failed:
            version_id, _, field, _ = claims[key]
            verified[version_id].add(field)
    available = [version for version in versions if expected[version.pk] and
                 expected[version.pk] <= verified[version.pk]]
    return available, deadlines


def _supported_versions(rows):
    by_key = {item.typed_snapshot["object_key"]: item for item in rows}
    by_id = {item.pk: item for item in rows}
    states = {}

    def visible(item, visited):
        key = item.typed_snapshot["object_key"]
        if key in visited:
            return False
        if key in states:
            return states[key]
        snapshot = item.typed_snapshot
        ref_fields = snapshot["dependency_versions"]
        for relation in ref_fields:
            parent = by_key.get(snapshot["fields"][relation])
            if parent is None or not visible(parent, visited | {key}):
                states[key] = False
                return False
        states[key] = True
        return True

    return [item for item in by_id.values() if visible(item, set())]


def _academic_date(value):
    return datetime.combine(datetime.fromisoformat(value).date(), time(), tzinfo=utc.utc)


def _period_contains(fields, at, boundaries):
    start = _academic_date(fields["effective_from"])
    end = _academic_date(fields["effective_to"]) if fields["effective_to"] else None
    boundaries.extend(date for date in (start, end) if date is not None and date > at)
    return start <= at and (end is None or at < end)


def comparable_fee(components, basis):
    parts = [component for component in components if component["required_flag"] and
             not component["refundable_flag"] and component["billing_unit"] != "one_time"]
    if not parts or len(parts) != len({item["component_code"] for item in parts}):
        return None
    amount = Decimal("0")
    for line in parts:
        if line["status"] not in ("known", "confirmed_zero") or line["amount"] is None:
            return None
        value = Decimal(line["amount"])
        unit = line["billing_unit"]
        if basis == "annual" and unit in RECURRING:
            if unit == "year" or line["status"] == "confirmed_zero":
                amount += value
            elif line["cadence_count"] is not None:
                amount += value * line["cadence_count"]
            else:
                return None
        elif basis == "full_program" and unit == "full_program":
            amount += value
        else:
            return None
    return amount if amount < Decimal("100000000000000") else None


def _project(release, available, selected, *, verification=None):
    verification = verification or versions_verification_summary(available, release.selection_at)
    overall_statuses = verification["overall_statuses"]
    last_verified_map = verification["last_verified_at"]
    by_kind = defaultdict(list)
    lookup = {}
    for version in available:
        snapshot = version.typed_snapshot
        by_kind[snapshot["kind"]].append(version)
        lookup[snapshot["object_key"]] = version.object_id

    compatibility = CompatibilityPayloads(release, by_kind, verification=verification)
    colleges = {}
    for version in by_kind["campus"]:
        fields = version.typed_snapshot["fields"]
        campus = PublicCollegeProjection(
            release=release, campus_id=version.object_id, version=version,
            state_id=lookup[fields["state_id"]], city_id=lookup.get(fields["city_id"]),
            payload=compatibility.college(version),
        )
        colleges[version.typed_snapshot["object_key"]] = campus
    course_keys = {row.typed_snapshot["object_key"] for row in by_kind["course"]}
    offerings = {}
    for version in by_kind["offering"]:
        fields = version.typed_snapshot["fields"]
        campus = colleges.get(fields["campus_id"])
        if campus is None or fields["course_id"] not in course_keys or fields["offering_status"] != "active":
            continue
        row = PublicOfferingProjection(
            release=release, offering_id=version.object_id, version=version, campus_id=campus.campus_id,
            state_id=campus.state_id, course_id=lookup[fields["course_id"]],
            payload=compatibility.offering(version),
        )
        offerings[version.typed_snapshot["object_key"]] = row
        campus.payload["course_count"] += 1
        row.payload["fee_schedules"] = []

    at = release.selection_at
    boundaries = []
    policies = defaultdict(list)
    for version in by_kind["fee_display_policy"]:
        fields = version.typed_snapshot["fields"]
        if fields["measurement_basis"] in BASES and _period_contains(fields, at, boundaries):
            policies[(fields["academic_year_id"], fields["fee_audience_id"], fields["cohort_rule"],
                      fields["study_year_rule"], fields["measurement_basis"])].append(version)
    components = defaultdict(list)
    component_versions = defaultdict(list)
    rejected_schedules = {
        row.typed_snapshot["fields"]["schedule_id"] for row in selected
        if row.typed_snapshot["kind"] == "fee_component"
        and row.typed_snapshot["object_key"] not in lookup
        and row.typed_snapshot["fields"]["required_flag"]
    }
    for version in by_kind["fee_component"]:
        fields = version.typed_snapshot["fields"]
        components[fields["schedule_id"]].append(fields)
        component_versions[fields["schedule_id"]].append(version)

    projected = []
    for version in by_kind["fee_schedule"]:
        snapshot = version.typed_snapshot
        fields = snapshot["fields"]
        offering = offerings.get(fields["offering_id"])
        if (offering is None or snapshot["object_key"] in rejected_schedules
                or not _period_contains(fields, at, boundaries)):
            continue
        if fields["review_due_at"]:
            due = datetime.fromisoformat(fields["review_due_at"])
            if due <= at:
                continue
            boundaries.append(due)
        lines = components[snapshot["object_key"]]
        comp_vers = component_versions[snapshot["object_key"]]
        req_comp_vers = [cv for cv in comp_vers if cv.typed_snapshot["fields"].get("required_flag")]
        sched_status = overall_statuses.get(version.pk, VerificationStatus.UNVERIFIED)
        schedule_verified = (
            sched_status == VerificationStatus.VERIFIED
            and bool(lines)
            and all(overall_statuses.get(cv.pk) == VerificationStatus.VERIFIED for cv in req_comp_vers)
        )
        if not schedule_verified and sched_status == VerificationStatus.VERIFIED:
            # Required components are unverified/outdated/conflicting.
            comp_states = {overall_statuses.get(cv.pk, VerificationStatus.UNVERIFIED) for cv in req_comp_vers}
            if VerificationStatus.CONFLICTING in comp_states:
                sched_status = VerificationStatus.CONFLICTING
            elif VerificationStatus.OUTDATED in comp_states:
                sched_status = VerificationStatus.OUTDATED
            elif VerificationStatus.PENDING_VERIFICATION in comp_states:
                sched_status = VerificationStatus.PENDING_VERIFICATION
            else:
                sched_status = VerificationStatus.UNVERIFIED
        sched_verified_at = last_verified_map.get(version.pk) if schedule_verified else None
        ay_label = compatibility.year(fields["academic_year_id"])
        v_label = (
            f"Fee verified for academic year {ay_label}" if (schedule_verified and ay_label)
            else ("Fee verified" if schedule_verified else "Reported fee — not independently verified")
        )
        offering.payload["fee_schedules"].append({
            "schedule": snapshot["object_key"], "version": version.pk,
            "academic_year": ay_label,
            "audience": compatibility.label(fields["fee_audience_id"]),
            "cohort": compatibility.year(fields["cohort_year_id"]),
            "verification_status": sched_status,
            "is_verified": schedule_verified,
            "last_verified_at": sched_verified_at.isoformat() if sched_verified_at else None,
            "verification_label": v_label,
            **pick(fields, "currency", "study_year_scope", "effective_from", "effective_to"),
            "components": [pick(line, "component_code", "variant_code", "billing_unit", "amount",
                                "cadence_count", "status", "required_flag", "refundable_flag") for line in lines],
        })
        # Safeguard: only verified fee schedules enter PublicFeeProjection for comparison/affordability/filtering.
        if not schedule_verified:
            continue
        for basis in sorted(BASES):
            policy_key = (fields["academic_year_id"], fields["fee_audience_id"],
                          f'cohort:{fields["cohort_year_id"]}', fields["study_year_scope"], basis)
            candidates = policies.get(policy_key, [])
            if len(candidates) != 1:
                continue
            policy = candidates[0]
            amount = comparable_fee(lines, basis)
            if amount is None:
                continue
            projected.append(PublicFeeProjection(
                release=release, schedule_id=version.object_id, version=version,
                policy_id=policy.object_id, policy_version=policy, offering_id=offering.offering_id,
                academic_year_id=lookup[fields["academic_year_id"]], audience_id=lookup[fields["fee_audience_id"]],
                cohort_year_id=lookup[fields["cohort_year_id"]], study_year_scope=fields["study_year_scope"],
                fee_basis=basis, currency=fields["currency"],
                annual_amount=amount if basis == "annual" else None,
                total_amount=amount if basis == "full_program" else None,
            ))
    PublicCollegeProjection.objects.bulk_create(colleges.values(), batch_size=500)
    PublicOfferingProjection.objects.bulk_create(offerings.values(), batch_size=500)
    PublicFeeProjection.objects.bulk_create(projected, batch_size=500)
    compatibility.add_references()
    return {"colleges": len(colleges), "offerings": len(offerings), "fees": len(projected)}, boundaries


def prepare_locked(cursor, actor, at):
    from .publication import CURSOR
    if cursor.environment != CURSOR:
        raise ValidationError("Invalid release cursor.")
    versions = [selection.version for selection in EffectiveSelection.objects.filter(
        Q(valid_to__isnull=True) | Q(valid_to__gt=at), valid_from__lte=at,
    ).exclude(version__action="withdraw").select_related("version__publication").order_by("object_id")]
    verification = versions_verification_summary(versions, at)
    expiry = verification["deadlines"]
    available = _supported_versions(versions)
    boundaries = [expiry[item.pk] for item in available if item.pk in expiry]
    for field in ("valid_from", "valid_to"):
        boundary = EffectiveSelection.objects.filter(**{field + "__gt": at}).aggregate(
            first=Min(field),
        )["first"]
        if boundary:
            boundaries.append(boundary)

    key = uuid4()
    release = PublishedRelease.objects.create(
        release_key=key, commit_position=cursor.last_position, selection_at=at,
        selection_manifest={}, selection_manifest_ref=f"mysql:cv2_published_release:{key}",
        selection_manifest_hash=digest({}), policy_versions=[], created_by=actor, created_at=timezone.now(),
    )
    counts, policy_boundaries = _project(release, available, versions, verification=verification)
    boundaries.extend(policy_boundaries)
    release.valid_until = min(boundaries, default=None)
    release.policy_versions = sorted(item.pk for item in available
                                     if item.typed_snapshot["kind"] == "fee_display_policy")
    release.selection_manifest = {
        "schema": 1, "position": cursor.last_position, "selected_at": canonical_value(at),
        "valid_until": canonical_value(release.valid_until),
        "versions": [[item.object_id, item.pk, item.payload_hash] for item in available],
        "policies": release.policy_versions, "counts": counts,
    }
    release.selection_manifest_hash = digest(release.selection_manifest)
    release.save(update_fields=["valid_until", "policy_versions", "selection_manifest", "selection_manifest_hash"])
    ProjectionWatermark.objects.create(consumer="sql", release=release, last_position=cursor.last_position,
                                       last_success_at=timezone.now())
    return release


@transaction.atomic
def rebuild(actor, *, at=None):
    from .publication import CURSOR
    authorize(actor, ROLE_PUBLISHER)
    cursor = PublicationCursor.objects.select_for_update().get(environment=CURSOR)
    return prepare_locked(cursor, actor, at or timezone.now())


@transaction.atomic
def activate(actor, release_key, *, recovery_reason=None):
    from .proposal import authorize_publisher_or_owner
    authorize_publisher_or_owner(actor)
    return _activate(actor, release_key, recovery_reason=recovery_reason)


def _activate(actor, release_key, *, recovery_reason=None, empty_operations=False):
    from .publication import CURSOR
    now = timezone.now()
    cursor = PublicationCursor.objects.select_for_update().get(environment=CURSOR)
    release = PublishedRelease.objects.select_for_update().get(release_key=release_key)
    if empty_operations:
        from .pilot_baseline import _assert_empty_operations
        _assert_empty_operations(actor, cursor, release)
    if getattr(settings, "PATHUP_PHASE3A_WEB_ROLE", None) == "publisher" and not ProjectionWatermark.objects.filter(
        release=release, consumer="projection", last_position=release.commit_position,
    ).exists():
        raise ValidationError("Deliver the sealed projection before activating its release.")
    if (release.selection_at > now or (release.invalidated_at is not None and release.invalidated_at <= now) or
            (release.valid_until is not None and release.valid_until <= now)
            or release.selection_manifest_hash != digest(release.selection_manifest)
            or not ProjectionWatermark.objects.filter(
                release=release, consumer="sql", last_position=release.commit_position,
            ).exists()
            or (release.commit_position != cursor.last_position and
                (release.activated_at is None or not (recovery_reason or "").strip()))):
        raise ValidationError("The release is unavailable, premature, incomplete, or stale.")
    if release.activated_at is None:
        release.activated_at = now
        release.save(update_fields=["activated_at"])
    cursor.active_release = release
    cursor.updated_at = now
    cursor.save(update_fields=["active_release", "updated_at"])
    EditorialAuditLog.objects.create(
        actor=actor, actor_username=actor.get_username(),
        action="v2_empty_pilot_initialized" if empty_operations else "v2_release_activated",
        target_type="core_v2", reason=recovery_reason or "", metadata={"release": str(release.release_key)},
    )
    return release


@transaction.atomic
def set_source_status(actor, source_id, status):
    from .publication import CURSOR
    authorize(actor, ROLE_PUBLISHER)
    if status not in {"suspended", "retired"}:
        raise ValidationError("Restoring source authority requires independent source approval.")
    cursor = PublicationCursor.objects.select_for_update().get(environment=CURSOR)
    source = SourceRegistry.objects.select_for_update().get(pk=source_id)
    source.status = status
    source.full_clean()
    source.save(update_fields=["status"])
    now = timezone.now()
    PublishedRelease.objects.filter(Q(invalidated_at__isnull=True) | Q(invalidated_at__gt=now)).update(
        invalidated_at=now,
    )
    cursor.active_release = None
    cursor.updated_at = now
    cursor.save(update_fields=["active_release", "updated_at"])
    EditorialAuditLog.objects.create(
        actor=actor, actor_username=actor.get_username(), action="v2_source_unavailable",
        target_type="core_v2", metadata={"source_id": source.pk, "status": status},
    )
    return source


def public_release(key=None):
    from .publication import CURSOR
    require_process("public", "runtime", "publisher", "projector")
    if key is None:
        key = PublicationCursor.objects.filter(environment=CURSOR).values_list("active_release__release_key", flat=True).first()
    now = timezone.now()
    return PublishedRelease.objects.filter(
        Q(valid_until__isnull=True) | Q(valid_until__gt=now),
        Q(invalidated_at__isnull=True) | Q(invalidated_at__gt=now),
        release_key=key, activated_at__isnull=False, selection_at__lte=now,
    ).first()


def public_page(release_key, *, projection, after=0, limit=50, state_id=None, course_id=None):
    if projection not in {"colleges", "offerings"} or not 1 <= limit <= 100 or after < 0:
        raise ValidationError("Choose a projection and a valid page size and cursor.")
    release = public_release(release_key)
    if release is None:
        return {"release": None, "items": [], "next": None}
    model, key = ((PublicCollegeProjection, "campus_id") if projection == "colleges"
                  else (PublicOfferingProjection, "offering_id"))
    rows = model.objects.filter(_still_valid(), release=release, **{key + "__gt": after})
    if state_id is not None:
        rows = rows.filter(state_id=state_id)
    if course_id is not None:
        if projection != "offerings":
            raise ValidationError("The course filter applies to offerings.")
        rows = rows.filter(course_id=course_id)
    page = list(rows.order_by(key).values_list(key, "payload")[:limit + 1])
    return {"release": str(release.release_key), "items": [payload for _, payload in page[:limit]],
            "next": page[limit - 1][0] if len(page) > limit else None}


def budget_rows(release_key, *, academic_year_id, audience_id, currency, fee_basis, cohort_year_id,
                study_year_scope, maximum):
    if fee_basis not in BASES:
        raise ValidationError("Choose a supported fee basis.")
    release = public_release(release_key)
    if release is None:
        return PublicFeeProjection.objects.none()
    amount = "annual_amount" if fee_basis == "annual" else "total_amount"
    return PublicFeeProjection.objects.filter(
        _still_valid(),
        release=release, academic_year_id=academic_year_id, audience_id=audience_id, currency=currency,
        fee_basis=fee_basis, cohort_year_id=cohort_year_id, study_year_scope=study_year_scope,
        **{amount + "__lte": maximum},
    ).order_by(amount, "offering_id", "schedule_id")


def budget_page(release_key, *, limit=50, after=None, **scope):
    if not 1 <= limit <= 100:
        raise ValidationError("Choose a budget page size between one and 100.")
    if release_key is None:
        release = public_release()
        if release is None:
            return {"release": None, "items": [], "next": None}
        release_key = release.release_key
    rows = budget_rows(release_key, **scope)
    amount = "annual_amount" if scope["fee_basis"] == "annual" else "total_amount"
    if after is not None:
        previous_amount, offering, schedule = after
        rows = rows.filter(
            Q(**{amount + "__gt": previous_amount}) |
            Q(**{amount: previous_amount}, offering_id__gt=offering) |
            Q(**{amount: previous_amount}, offering_id=offering, schedule_id__gt=schedule),
        )
    page = list(rows.values_list(amount, "offering_id", "schedule_id")[:limit + 1])
    return {"release": str(release_key), "items": page[:limit],
            "next": page[limit - 1] if len(page) > limit else None}


def _still_valid():
    now = timezone.now()
    expiry = Q(release__valid_until__isnull=True) | Q(release__valid_until__gt=now)
    active = Q(release__invalidated_at__isnull=True) | Q(release__invalidated_at__gt=now)
    return expiry & active
