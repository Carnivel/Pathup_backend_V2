import re
from urllib.parse import parse_qs, urlsplit

from django.core.exceptions import ValidationError


def validate_link(name, value):
    if name == "campus_image":
        if not isinstance(value, str) or not re.fullmatch(
            r"/v2-media/cms/assets/(?:[\w-]+/)*[\w.-]+\.(?:jpe?g|png|webp)", value, re.I
        ):
            raise ValidationError({name: "Upload a JPEG, PNG or WebP campus photo."})
        return
    try:
        url = urlsplit(value)
        host = url.hostname or ""
        if url.scheme != "https" or url.netloc.lower() != host or "\\" in value:
            raise ValueError
        if name == "maps_url":
            if (host in {"maps.app.goo.gl", "maps.google.com", "maps.google.co.in"} and url.path.strip("/")) or (
                host in {"google.com", "www.google.com", "google.co.in", "www.google.co.in", "goo.gl"}
                and re.match(r"^/maps(?:/|$)", url.path)
            ) or (host in {"maps.google.com", "maps.google.co.in"} and url.query):
                return
        elif host in {"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"}:
            video = parse_qs(url.query).get("v", [""])[0] if url.path == "/watch" else url.path.rstrip("/").split("/")[-1]
            if re.fullmatch(r"[\w-]{11}", video, re.ASCII):
                return
    except (ValueError, TypeError, AttributeError):
        pass
    raise ValidationError({name: "Enter a valid HTTPS Google Maps or YouTube link."})
