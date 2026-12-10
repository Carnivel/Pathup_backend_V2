"""Routes exposed by the isolated Phase 3A Campus process."""

from django.urls import path

from core_v2.campus_access import Export, Mark, Overview

from .urls_v2 import urlpatterns as health_patterns

urlpatterns = [
    *health_patterns,
    path("api/campus/overview/", Overview.as_view()),
    path("api/campus/attendance/mark/", Mark.as_view()),
    path("api/campus/attendance/export/", Export.as_view()),
]
