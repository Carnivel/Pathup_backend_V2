"""Phase 3A release read models and private Campus authorization."""

from django.conf import settings
from django.db import models

from .academic import protected
from .models import binary_text, choice_check


class PublicReferenceProjection(models.Model):
    release = protected("PublishedRelease", related_name="+")
    object = protected("CatalogObject", related_name="+")
    version = protected("RecordVersion", related_name="+")
    kind = binary_text(64)
    public_key = binary_text(255)
    payload = models.JSONField()

    class Meta:
        db_table = "cv2_public_reference"
        constraints = [
            models.UniqueConstraint(fields=["release", "object"], name="cv2_pub_ref_object_uq"),
            models.UniqueConstraint(fields=["release", "kind", "public_key"], name="cv2_pub_ref_key_uq"),
        ]


class TenantRole(models.TextChoices):
    VIEWER = "viewer"
    FACULTY = "faculty"
    MANAGER = "manager"


class CampusMembership(models.Model):
    user = protected(settings.AUTH_USER_MODEL, related_name="+")
    institution = protected("campus.Institution", related_name="+")
    role = binary_text(24, choices=TenantRole)
    is_active = models.BooleanField(default=True)

    class Meta:
        db_table = "cv2_campus_membership"
        constraints = [
            models.UniqueConstraint(fields=["user", "institution"], name="cv2_campus_member_uq"),
            choice_check("role", TenantRole, "cv2_campus_member_role_ck"),
        ]
