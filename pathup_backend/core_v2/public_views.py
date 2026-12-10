"""Read-only ORM mappings for the active-generation SQL views."""

from django.db import models


class ActiveCatalogRelease(models.Model):
    release_key = models.UUIDField()
    selection_manifest_hash = models.CharField(max_length=64)

    class Meta:
        app_label = "core_v2_public_views"
        db_table = "v3a_active_release"
        managed = False


class ActiveProjection(models.Model):
    release_id = models.BigIntegerField()

    class Meta:
        abstract = True
        app_label = "core_v2_public_views"
        managed = False


class ActiveCollege(ActiveProjection):
    campus_id = models.BigIntegerField()
    version_id = models.BigIntegerField()
    payload = models.JSONField()

    class Meta(ActiveProjection.Meta):
        db_table = "v3a_public_college"


class ActiveOffering(ActiveProjection):
    offering_id = models.BigIntegerField()
    campus_id = models.BigIntegerField()
    course_id = models.BigIntegerField()
    payload = models.JSONField()

    class Meta(ActiveProjection.Meta):
        db_table = "v3a_public_offering"


class ActiveReference(ActiveProjection):
    object_id = models.BigIntegerField()
    version_id = models.BigIntegerField()
    kind = models.CharField(max_length=64)
    public_key = models.CharField(max_length=255)
    payload = models.JSONField()

    class Meta(ActiveProjection.Meta):
        db_table = "v3a_public_reference"


class ActiveFee(ActiveProjection):
    schedule_id = models.BigIntegerField()
    version_id = models.BigIntegerField()
    policy_version_id = models.BigIntegerField()
    academic_year_id = models.BigIntegerField()
    audience_id = models.BigIntegerField()
    cohort_year_id = models.BigIntegerField()
    offering_id = models.BigIntegerField()
    study_year_scope = models.CharField(max_length=24)
    fee_basis = models.CharField(max_length=32)
    currency = models.CharField(max_length=3)
    annual_amount = models.DecimalField(max_digits=16, decimal_places=2, null=True)
    total_amount = models.DecimalField(max_digits=16, decimal_places=2, null=True)

    class Meta(ActiveProjection.Meta):
        db_table = "v3a_public_fee"
