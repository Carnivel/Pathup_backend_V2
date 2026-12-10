"""Foundation-only health check for the opt-in V2 runtime."""

from django.db import DatabaseError, connection
from django.http import JsonResponse
from django.urls import path


def health(request):
    try:
        with connection.cursor() as cursor:
            cursor.execute('SELECT 1')
            ready = cursor.fetchone() == (1,)
    except DatabaseError:
        ready = False
    return JsonResponse({'database': 'ready' if ready else 'unavailable'}, status=200 if ready else 503)


urlpatterns = [path('api/health/', health, name='v2-health')]
