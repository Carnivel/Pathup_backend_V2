from rest_framework import serializers
from .models import (
    Institution, AcademicBatch, CampusStudent,
    AttendanceSession, AttendanceRecord, InstitutionDemoLead
)


class InstitutionSerializer(serializers.ModelSerializer):
    class Meta:
        model = Institution
        fields = ['id', 'name', 'slug', 'code', 'city', 'state', 'institution_type', 'min_attendance_pct']


class AcademicBatchSerializer(serializers.ModelSerializer):
    institution_name = serializers.CharField(source='institution.name', read_only=True)

    class Meta:
        model = AcademicBatch
        fields = ['id', 'institution', 'institution_name', 'name', 'department', 'academic_year']


class CampusStudentSerializer(serializers.ModelSerializer):
    class Meta:
        model = CampusStudent
        fields = ['id', 'roll_number', 'full_name', 'email', 'phone', 'is_active']


class AttendanceSessionSerializer(serializers.ModelSerializer):
    present_count = serializers.SerializerMethodField()
    absent_count = serializers.SerializerMethodField()
    late_count = serializers.SerializerMethodField()

    class Meta:
        model = AttendanceSession
        fields = [
            'id', 'batch', 'date', 'subject_name', 'period_label', 'marked_by',
            'present_count', 'absent_count', 'late_count', 'created_at'
        ]

    def get_present_count(self, obj):
        return obj.records.filter(status='Present').count()

    def get_absent_count(self, obj):
        return obj.records.filter(status='Absent').count()

    def get_late_count(self, obj):
        return obj.records.filter(status='Late').count()


class InstitutionDemoLeadSerializer(serializers.ModelSerializer):
    class Meta:
        model = InstitutionDemoLead
        fields = [
            'id', 'institution_name', 'contact_name', 'email', 'phone',
            'institution_type', 'student_count', 'notes', 'created_at'
        ]
        read_only_fields = ['id', 'created_at']
