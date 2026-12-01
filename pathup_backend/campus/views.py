import csv
from collections import defaultdict
from django.db import transaction
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from rest_framework import views, status
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle
from .models import (
    Institution, AcademicBatch, CampusStudent,
    AttendanceSession, AttendanceRecord
)
from .serializers import (
    InstitutionSerializer, AcademicBatchSerializer,
    AttendanceSessionSerializer, InstitutionDemoLeadSerializer
)


def _compute_batch_roster_summary(batch):
    """Compute per-student attendance counts and eligibility against institution threshold."""
    threshold = float(batch.institution.min_attendance_pct or 75.0)
    students = list(batch.students.filter(is_active=True))
    records = AttendanceRecord.objects.filter(session__batch=batch).values('student_id', 'status')

    stats = defaultdict(lambda: {'present': 0, 'late': 0, 'absent': 0})
    for rec in records:
        st_key = rec['status'].lower()
        if st_key in ('present', 'late', 'absent'):
            stats[rec['student_id']][st_key] += 1

    roster = []
    shortage_count = 0
    for student in students:
        s = stats[student.id]
        total = s['present'] + s['late'] + s['absent']
        attended = s['present'] + s['late']
        pct = round((attended / total) * 100, 2) if total > 0 else 100.0
        below_threshold = total > 0 and pct < threshold
        if below_threshold:
            shortage_count += 1
        roster.append({
            'id': student.id,
            'roll_number': student.roll_number,
            'full_name': student.full_name,
            'present': s['present'],
            'late': s['late'],
            'absent': s['absent'],
            'total_sessions': total,
            'attendance_pct': pct,
            'below_threshold': below_threshold,
        })

    return {
        'threshold_pct': threshold,
        'student_count': len(roster),
        'shortage_count': shortage_count,
        'roster': roster,
    }


def _csv_safe(val):
    s = str(val)
    if s and s[0] in ('=', '+', '-', '@'):
        return "'" + s
    return s


class CampusOverviewAPIView(views.APIView):
    """Fetch institutions, batches, student attendance summary, and recent sessions."""
    throttle_classes = [AnonRateThrottle]

    def get(self, request, *args, **kwargs):
        institutions = list(Institution.objects.all())
        inst_slug = request.query_params.get('institution_slug', '').strip()
        batch_id_raw = request.query_params.get('batch_id', '').strip()

        active_inst = None
        if inst_slug:
            active_inst = Institution.objects.filter(slug=inst_slug).first()
        if not active_inst and institutions:
            active_inst = institutions[0]

        batches = list(active_inst.batches.all()) if active_inst else []
        active_batch = None
        if batch_id_raw.isdigit():
            active_batch = AcademicBatch.objects.filter(id=int(batch_id_raw)).first()
            if active_batch and not active_inst:
                active_inst = active_batch.institution
        if not active_batch and batches:
            active_batch = batches[0]

        summary = _compute_batch_roster_summary(active_batch) if active_batch else {
            'threshold_pct': 75.0,
            'student_count': 0,
            'shortage_count': 0,
            'roster': [],
        }
        recent_sessions = (
            AttendanceSession.objects.filter(batch=active_batch)[:10]
            if active_batch else []
        )

        return Response({
            'institutions': InstitutionSerializer(institutions, many=True).data,
            'active_institution': InstitutionSerializer(active_inst).data if active_inst else None,
            'batches': AcademicBatchSerializer(batches, many=True).data,
            'active_batch': AcademicBatchSerializer(active_batch).data if active_batch else None,
            'summary': summary,
            'recent_sessions': AttendanceSessionSerializer(recent_sessions, many=True).data,
        })


class MarkAttendanceAPIView(views.APIView):
    """Atomically create/update an AttendanceSession and its student records."""
    throttle_classes = [AnonRateThrottle]

    def post(self, request, *args, **kwargs):
        data = request.data or {}
        batch_id = data.get('batch_id')
        date_val = data.get('date')
        subject_name = (data.get('subject_name') or '').strip()
        period_label = (data.get('period_label') or 'Period 1').strip()
        marked_by = (data.get('marked_by') or 'Faculty').strip()
        records_payload = data.get('records') or []

        if not batch_id or not date_val or not subject_name:
            return Response(
                {'error': 'batch_id, date, and subject_name are required.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        batch = get_object_or_404(AcademicBatch, pk=batch_id)
        valid_student_ids = set(batch.students.values_list('id', flat=True))
        valid_statuses = {'Present', 'Absent', 'Late'}

        cleaned_records = []
        for item in records_payload:
            sid = item.get('student_id')
            st = item.get('status', 'Present')
            if sid not in valid_student_ids:
                return Response(
                    {'error': f'Student {sid} does not belong to batch {batch.id}.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if st not in valid_statuses:
                return Response(
                    {'error': f'Invalid status "{st}". Must be Present, Absent, or Late.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            cleaned_records.append((sid, st, (item.get('remarks') or '')[:255]))

        with transaction.atomic():
            session, _created = AttendanceSession.objects.update_or_create(
                batch=batch,
                date=date_val,
                subject_name=subject_name,
                period_label=period_label,
                defaults={'marked_by': marked_by},
            )
            for sid, st, remarks in cleaned_records:
                AttendanceRecord.objects.update_or_create(
                    session=session,
                    student_id=sid,
                    defaults={'status': st, 'remarks': remarks},
                )

        summary = _compute_batch_roster_summary(batch)
        return Response(
            {
                'session': AttendanceSessionSerializer(session).data,
                'summary': summary,
            },
            status=status.HTTP_201_CREATED,
        )


class AttendanceExportCSVAPIView(views.APIView):
    """Export batch attendance summary register as a CSV file."""
    throttle_classes = [AnonRateThrottle]

    def get(self, request, *args, **kwargs):
        batch_id = request.query_params.get('batch_id', '').strip()
        if not batch_id.isdigit():
            return Response({'error': 'batch_id is required.'}, status=status.HTTP_400_BAD_REQUEST)

        batch = get_object_or_404(AcademicBatch, pk=int(batch_id))
        summary = _compute_batch_roster_summary(batch)

        response = HttpResponse(content_type='text/csv')
        response['Content-Disposition'] = f'attachment; filename="attendance-{batch.id}.csv"'

        writer = csv.writer(response)
        writer.writerow(['Roll Number', 'Student Name', 'Present', 'Late', 'Absent', 'Total Sessions', 'Attendance %', 'Eligibility Status'])
        for row in summary['roster']:
            writer.writerow([
                _csv_safe(row['roll_number']),
                _csv_safe(row['full_name']),
                row['present'],
                row['late'],
                row['absent'],
                row['total_sessions'],
                f"{row['attendance_pct']}%",
                'Shortage (<75%)' if row['below_threshold'] else 'Eligible',
            ])
        return response


class InstitutionDemoLeadAPIView(views.APIView):
    """Capture institution ERP / Attendance onboarding inquiries."""
    throttle_classes = [AnonRateThrottle]

    def post(self, request, *args, **kwargs):
        serializer = InstitutionDemoLeadSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(
            {
                'message': 'Demo request received. Our campus onboarding team will contact you shortly.',
                'lead': serializer.data,
            },
            status=status.HTTP_201_CREATED,
        )
