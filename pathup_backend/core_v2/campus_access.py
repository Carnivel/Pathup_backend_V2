"""Institution-scoped attendance for the disposable Phase 3A application."""

import csv

from django.conf import settings
from django.db import connection, transaction
from django.db.models import Count, Q
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404
from django.urls import path
from rest_framework import permissions, serializers
from rest_framework.authentication import SessionAuthentication
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from campus.models import AcademicBatch, AttendanceRecord, AttendanceSession, Institution
from campus.serializers import AcademicBatchSerializer, AttendanceSessionSerializer, InstitutionSerializer
from campus.views import InstitutionDemoLeadAPIView, _compute_batch_roster_summary
from cms.auth import CMSJWTAuthentication
from pathup_backend.pilot import compatibility_enabled

from .application import CampusMembership, TenantRole
from .public_catalog import integer


class SessionCounts(AttendanceSessionSerializer):
    def get_present_count(self, obj):
        return obj.present_count

    def get_absent_count(self, obj):
        return obj.absent_count

    def get_late_count(self, obj):
        return obj.late_count


class CampusJWTAuthentication(CMSJWTAuthentication):
    # Session validation stays durable, while activity bookkeeping belongs to the authentication runtime.
    record_activity = False


def sessions(batch):
    return AttendanceSession.objects.filter(batch=batch).annotate(**{
        status.lower() + "_count": Count("records", filter=Q(records__status=status, records__student__batch=batch))
        for status in ("Present", "Absent", "Late")
    })


class CampusAccess(APIView):
    authentication_classes = (CampusJWTAuthentication, SessionAuthentication)
    permission_classes = (permissions.IsAuthenticated,)

    def initial(self, request, *args, **kwargs):
        if not compatibility_enabled():
            raise Http404
        super().initial(request, *args, **kwargs)

    @staticmethod
    def memberships(user):
        return CampusMembership.objects.filter(user=user, is_active=True, user__is_active=True)

    def tenant_batch(self, request, batch_id, *, roles, lock=False):
        memberships = self.memberships(request.user)
        batches = AcademicBatch.objects.select_related("institution").filter(
            institution_id__in=memberships.values("institution_id"),
        )
        batch = get_object_or_404(batches, pk=batch_id)
        if lock:
            # Keep reference rows stable without granting the Campus principal permission to update them.
            with connection.cursor() as cursor:
                cursor.execute("SELECT institution_id FROM campus_academicbatch WHERE id=%s FOR SHARE", (batch.pk,))
                if cursor.fetchone() != (batch.institution_id,):
                    raise Http404
                cursor.execute("SELECT role FROM cv2_campus_membership "
                               "WHERE user_id=%s AND institution_id=%s AND is_active=1 FOR SHARE",
                               (request.user.pk, batch.institution_id))
                current = cursor.fetchone()
            if current is None:
                raise Http404
            allowed = current[0] in roles
        else:
            allowed = memberships.filter(institution_id=batch.institution_id, role__in=roles).exists()
        if not allowed:
            raise PermissionDenied("Your institution role cannot perform this action.")
        return batch

    @staticmethod
    def private_output(payload, *, status=200):
        response = Response(payload, status=status)
        response["Cache-Control"] = "private, no-store"
        return response


class Overview(CampusAccess):
    def get(self, request):
        institution_slug = request.query_params.get("institution_slug")
        batch_id = integer(request.query_params, "batch_id")
        members = self.memberships(request.user)
        allowed = Institution.objects.filter(pk__in=members.values("institution_id"))
        institutions = list(allowed.order_by("name", "pk"))
        if institution_slug:
            institution = get_object_or_404(allowed, slug=institution_slug)
        else:
            institution = institutions[0] if institutions else None
        if batch_id is not None:
            batch = self.tenant_batch(request, batch_id, roles=TenantRole.values)
            if institution_slug and batch.institution_id != institution.pk:
                raise Http404
            institution = batch.institution
        else:
            batch = None
        batches = list(AcademicBatch.objects.select_related("institution").filter(institution=institution)
                       .order_by("name", "pk")) if institution else []
        batch = batch or (batches[0] if batches else None)
        summary = _compute_batch_roster_summary(batch) if batch else {
            "threshold_pct": 75.0, "student_count": 0, "shortage_count": 0, "roster": [],
        }
        return self.private_output({
            "institutions": InstitutionSerializer(institutions, many=True).data,
            "active_institution": InstitutionSerializer(institution).data if institution else None,
            "batches": AcademicBatchSerializer(batches, many=True).data,
            "active_batch": AcademicBatchSerializer(batch).data if batch else None,
            "summary": summary,
            "recent_sessions": SessionCounts(sessions(batch)[:10], many=True).data if batch else [],
        })


class AttendanceLine(serializers.Serializer):
    student_id = serializers.IntegerField(min_value=1, max_value=2147483647)
    status = serializers.ChoiceField(choices=["Present", "Absent", "Late"], default="Present")
    remarks = serializers.CharField(max_length=255, allow_blank=True, default="")


class AttendanceInput(serializers.Serializer):
    batch_id = serializers.IntegerField(min_value=1, max_value=2147483647)
    date = serializers.DateField()
    subject_name = serializers.CharField(max_length=150)
    period_label = serializers.CharField(max_length=50, default="Period 1")
    records = AttendanceLine(many=True, min_length=1, max_length=1000)


class Mark(CampusAccess):
    @transaction.atomic
    def post(self, request):
        payload = AttendanceInput(data=request.data)
        payload.is_valid(raise_exception=True)
        fields = dict(payload.validated_data)
        batch = self.tenant_batch(request, fields.pop("batch_id"), roles=(TenantRole.FACULTY, TenantRole.MANAGER), lock=True)
        records = fields.pop("records")
        ids = {row["student_id"] for row in records}
        placeholders = ", ".join(["%s"] * len(ids))
        with connection.cursor() as cursor:
            cursor.execute("SELECT id FROM campus_campusstudent WHERE batch_id=%s AND is_active=1 "
                           f"AND id IN ({placeholders}) ORDER BY id FOR SHARE", (batch.pk, *sorted(ids)))
            eligible = {row[0] for row in cursor.fetchall()}
        if len(ids) != len(records) or eligible != ids:
            raise ValidationError({"records": "Use unique active students from the selected batch."})
        session, _ = AttendanceSession.objects.update_or_create(
            batch=batch, **fields, defaults={"marked_by": request.user.get_username()[:150]},
        )
        AttendanceRecord.objects.bulk_create(
            [AttendanceRecord(session=session, **row) for row in records],
            update_conflicts=True, update_fields=["status", "remarks"],
        )
        return self.private_output({"session": SessionCounts(sessions(batch).get(pk=session.pk)).data,
                                    "summary": _compute_batch_roster_summary(batch)}, status=201)


def safe_cell(value):
    text = str(value)
    cleaned = text.lstrip()
    return "'" + text if text.startswith(("\t", "\r", "\n")) or cleaned.startswith(("=", "+", "-", "@")) else text


class Export(CampusAccess):
    def get(self, request):
        batch_id = integer(request.query_params, "batch_id")
        if batch_id is None:
            raise ValidationError({"batch_id": "Choose a batch."})
        batch = self.tenant_batch(request, batch_id, roles=(TenantRole.MANAGER,))
        summary = _compute_batch_roster_summary(batch)
        response = HttpResponse(content_type="text/csv")
        response["Content-Disposition"] = f'attachment; filename="attendance-{batch.pk}.csv"'
        response["Cache-Control"] = "private, no-store"
        writer = csv.writer(response)
        writer.writerow(["Roll Number", "Student Name", "Present", "Late", "Absent", "Total Sessions",
                         "Attendance %", "Eligibility Status"])
        for row in summary["roster"]:
            writer.writerow([safe_cell(row["roll_number"]), safe_cell(row["full_name"]), row["present"],
                             row["late"], row["absent"], row["total_sessions"], f'{row["attendance_pct"]}%',
                             f'Shortage (<{summary["threshold_pct"]:g}%)' if row["below_threshold"] else "Eligible"])
        return response


urlpatterns = [
    path("api/campus/overview/", Overview.as_view()),
    path("api/campus/attendance/mark/", Mark.as_view()),
    path("api/campus/attendance/export/", Export.as_view()),
    path("api/campus/leads/", InstitutionDemoLeadAPIView.as_view()),
]
