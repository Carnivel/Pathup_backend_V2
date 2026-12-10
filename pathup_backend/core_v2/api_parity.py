"""Executable inventory of registered legacy API contracts and Phase 3A routes."""

import json
import re
from collections import Counter

from django.urls import Resolver404, URLPattern, get_resolver, resolve


LEGACY = "pathup_backend.urls"
PREVIEW = "pathup_backend.urls_phase3a"
DISABLED = {
    "/api/colleges/trending/": "No approved trending measure",
    "/api/robots/": "Preview indexing is disabled",
    "/api/cms/public/seo-pages/": "Preview indexing keeps editorial directories unlisted",
    "/api/cms/studio/seo/precompute/": "Legacy catalog materialization",
}
PROBE_PARAMETERS = {"int": "1", "uuid": "00000000-0000-0000-0000-000000000001"}


def routes(patterns, parent=""):
    for item in patterns:
        route = parent + str(item.pattern)
        if isinstance(item, URLPattern):
            yield f"/{route}", item
        else:
            yield from routes(item.url_patterns, route)


def probe(route):
    return re.sub(r"<(?:(\w+):)?\w+>", lambda match: PROBE_PARAMETERS.get(match[1], "parity-probe"), route)


def contract(callback):
    cls = getattr(callback, "cls", getattr(callback, "view_class", None))
    if cls is None:
        return {"handler": f"{callback.__module__}.{callback.__name__}", "methods": [], "permissions": [],
                "authentication": [], "actions": {}, "options": {}}
    actions = getattr(callback, "actions", {})
    arguments = getattr(callback, "initkwargs", getattr(callback, "view_initkwargs", {}))
    methods = [method.upper() for method in cls.http_method_names
               if method not in {"head", "options", "trace"} and (method in actions or hasattr(cls, method))]
    return {
        "handler": f"{cls.__module__}.{cls.__name__}", "methods": methods,
        "permissions": [entry.__name__ for entry in getattr(cls, "permission_classes", ())],
        "authentication": [entry.__name__ for entry in getattr(cls, "authentication_classes", ())],
        "actions": dict(actions), "options": {key: str(value) for key, value in arguments.items()},
    }


def inventory():
    preview = {}
    for route, pattern in routes(get_resolver(PREVIEW).url_patterns):
        preview.setdefault(route, pattern)
    for route, pattern in routes(get_resolver(LEGACY).url_patterns):
        if not route.startswith("/api/"):
            continue
        source = contract(pattern.callback)
        uri = probe(route)
        try:
            matching = resolve(uri, urlconf=PREVIEW)
        except Resolver404:
            matching = None
        destination = preview.get(route)
        served = contract(matching.func) if destination and matching else None
        if route in DISABLED:
            status, reason = "Intentionally disabled", DISABLED[route]
        elif served and served["handler"].endswith(".LegacyCatalogStudioUnavailable"):
            status, reason = "Intentionally disabled", "Legacy catalog operations use the governed Studio replacement"
        elif served is None:
            status, reason = "Implementation incomplete", "No matching preview registration"
        elif served == source:
            status, reason = "Preserved through an existing handler", "Same class, methods, permissions and options"
        else:
            status, reason = "Intentionally adapted", "Explicit V2 handler and release or tenant semantics"
        yield {"route": route, "uri": uri, "legacy": source, "preview": served, "classification": status,
               "reason": reason, "resolved_route": "/" + matching.route if matching else None}


def report():
    rows = list(inventory())
    print(json.dumps({"total": len(rows), "classifications": Counter(row["classification"] for row in rows),
                      "routes": rows}, indent=2))
