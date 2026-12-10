"""Fixed local private pilot identities and process endpoints."""

from secrets import compare_digest

from django.conf import settings
from django.http import HttpResponse


SERVING_SCHEMA = "pathup_db_v2"
REHEARSAL_SCHEMA = "test_pathup_db_v2_phase3b0"
PROCESS_PORTS = {
    "runtime": 18100, "campus": 18101, "editor": 18102, "reviewer": 18103,
    "publisher": 18104, "prepare": 18105, "projector": 18106,
}
REVALIDATE_URL = "http://127.0.0.1:3100/api/cms/revalidate/"


def principal(role, rehearsal):
    return f"pathup_pilot_{'test_' if rehearsal else ''}{role}"


def compatibility_enabled():
    return getattr(settings, "PATHUP_PHASE3A_COMPATIBILITY", False) and (
        getattr(settings, "IS_TEST_DATABASE", False) or getattr(settings, "PATHUP_PRIVATE_PILOT", False)
    )


class PilotIngress:
    """Allow only the local gateway to call private Django HTTP routes."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        provided = request.headers.get("X-PathUp-Pilot-Bridge", "").encode("utf-8")
        allowed = request.META.get("REMOTE_ADDR") == "127.0.0.1" and compare_digest(
            provided, settings.PATHUP_PILOT_BRIDGE_SECRET.encode("utf-8"),
        )
        response = self.get_response(request) if allowed else HttpResponse(status=403)
        response["X-Robots-Tag"] = "noindex, nofollow, noarchive"
        response["Cache-Control"] = "private, no-store"
        return response
