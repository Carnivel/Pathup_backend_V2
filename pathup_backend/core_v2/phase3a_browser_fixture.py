"""Synthetic identities and scope keys for the disposable Phase 3A browser flow."""

from datetime import timedelta
from hashlib import sha256
import json
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.db import connection, transaction
from django.utils import timezone

from campus.models import AcademicBatch, CampusStudent, Institution
from cms.auth import issue_cms_tokens
from cms.models import UserEditorialScope, UserSecurityProfile, UserSessionRecord
from cms.permissions import ROLE_ANALYST, ROLE_CONTENT_WRITER, ROLE_DATA_EDITOR, ROLE_DATA_REVIEWER, ROLE_PUBLISHER, ensure_cms_groups

from .application import CampusMembership
from .evidence import approve_registry_entry, register_document, register_locator
from .governance import RecordVersion
from .models import Campus, Course
from .services import require_disposable_database


@transaction.atomic
def prepare():
    require_disposable_database()
    if connection.settings_dict["NAME"] != "test_pathup_db_v2_phase3a_app":
        raise RuntimeError("Browser fixtures require the isolated Phase 3A application schema")
    stamp = uuid4().hex[:12]
    groups = ensure_cms_groups()
    actors = {}
    for role, group in {"editor": ROLE_DATA_EDITOR, "reviewer": ROLE_DATA_REVIEWER, "publisher": ROLE_PUBLISHER,
                        "viewer": ROLE_ANALYST, "faculty": ROLE_ANALYST, "manager": ROLE_ANALYST,
                        "outsider": ROLE_ANALYST, "writer": ROLE_CONTENT_WRITER}.items():
        actor = get_user_model().objects.create_user(f"phase3a-{role}-{stamp}", is_staff=True)
        actor.groups.add(groups[group])
        actors[role] = actor
        if role in {"editor", "reviewer", "publisher"}:
            UserEditorialScope.objects.create(user=actor, all_states=True)
    local = Institution.objects.create(name=f"Synthetic Campus Browser {stamp}", code=f"local-{stamp}")
    foreign = Institution.objects.create(name=f"Other Synthetic Campus {stamp}", code=f"other-{stamp}")
    own = AcademicBatch.objects.create(institution=local, name="Synthetic Batch A")
    other = AcademicBatch.objects.create(institution=foreign, name="Synthetic Batch B")
    student = CampusStudent.objects.create(batch=own, roll_number="001", full_name="=Synthetic Learner")
    foreign_student = CampusStudent.objects.create(batch=other, roll_number="002", full_name="Foreign Synthetic Learner")
    for role in ("viewer", "faculty", "manager"):
        CampusMembership.objects.create(user=actors[role], institution=local, role=role)

    campus = Campus.objects.get(campus_code="north")
    course = Course.objects.get(discipline__code="computing")
    record = RecordVersion.objects.filter(object_id=course.pk).order_by("-version_no").first()
    now = timezone.now()
    source = approve_registry_entry(
        actors["reviewer"], actors["publisher"], reason="Synthetic independent authority verification",
        publisher=campus.organization, source_code=f"browser-{stamp}", source_kind="institution",
        review_due_at=now + timedelta(days=30), rights_code="internal_only",
        trust_scope={"course": ["title"], "stream": ["code", "title"]},
        canonical_url=f"https://pathup.invalid/{stamp}",
    )
    locators = {}
    for rights in ("internal_only", "restricted"):
        content = f"Synthetic browser artifact {stamp} {rights}".encode()
        document = register_document(content=content, expected_sha256=sha256(content).hexdigest(), source=source,
                                     document_key=f"{stamp}-{rights}", fetched_at=now, artifact_ref=f"test/{stamp}",
                                     mime_type="text/plain", rights_code=rights)
        locators[rights] = register_locator(document=document, locator_key=f"{stamp}-{rights}", page=3, row_no=4).pk
    sessions = {}
    for role, actor in actors.items():
        if role in {"publisher", "reviewer"}:
            UserSecurityProfile.objects.create(user=actor, mfa_enabled=True)
        sessions[role] = issue_cms_tokens(actor, mfa_verified=True)["access"]
        if role in {"viewer", "faculty", "manager", "outsider"}:
            UserSessionRecord.objects.filter(user=actor).update(last_seen_at=now - timedelta(minutes=2))
    print(json.dumps({"stamp": stamp, "sessions": sessions, "batch": own.pk, "foreignBatch": other.pk,
                      "student": student.pk, "foreignStudent": foreign_student.pk, "course": record.typed_snapshot["object_key"],
                      "issuer": str(campus.organization.id.public_key),
                      "base": record.pk, "name": record.typed_snapshot["fields"]["title"], "locators": locators}), flush=True)
