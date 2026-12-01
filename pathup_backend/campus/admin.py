from django.contrib import admin
from .models import (
    Institution, AcademicBatch, CampusStudent,
    AttendanceSession, AttendanceRecord, InstitutionDemoLead
)

admin.site.register(Institution)
admin.site.register(AcademicBatch)
admin.site.register(CampusStudent)
admin.site.register(AttendanceSession)
admin.site.register(AttendanceRecord)
admin.site.register(InstitutionDemoLead)
