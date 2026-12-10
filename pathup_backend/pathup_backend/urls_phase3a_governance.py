"""Loopback-only, credential-scoped educational publication entry points."""

from django.urls import include, path

from .urls_v2 import urlpatterns as health_patterns

urlpatterns = [*health_patterns, path("", include("core_v2.studio_compatibility"))]
