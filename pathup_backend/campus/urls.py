from django.urls import path
from .views import (
    CampusOverviewAPIView,
    MarkAttendanceAPIView,
    AttendanceExportCSVAPIView,
    InstitutionDemoLeadAPIView,
)

urlpatterns = [
    path('api/campus/overview/', CampusOverviewAPIView.as_view(), name='campus-overview'),
    path('api/campus/attendance/mark/', MarkAttendanceAPIView.as_view(), name='campus-attendance-mark'),
    path('api/campus/attendance/export/', AttendanceExportCSVAPIView.as_view(), name='campus-attendance-export'),
    path('api/campus/leads/', InstitutionDemoLeadAPIView.as_view(), name='campus-demo-lead'),
]
