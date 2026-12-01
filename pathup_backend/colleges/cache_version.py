import hashlib
import logging
from django.core.cache import cache
from django.db import transaction
from django.db.models import F

logger = logging.getLogger(__name__)

DEFAULT_CORE_NAMESPACE = 'colleges_public'


def _redis_version_key(namespace: str) -> str:
    return f'pathup:ns_version:{namespace}'


def get_core_cache_version(namespace: str = DEFAULT_CORE_NAMESPACE) -> int:
    """
    Read the active cache namespace version, falling back cleanly to MySQL
    SystemVersionCounter when Redis is empty or temporarily unreachable.
    """
    redis_key = _redis_version_key(namespace)
    try:
        cached = cache.get(redis_key)
        if cached is not None:
            return int(cached)
    except Exception:
        pass

    from .models import SystemVersionCounter

    try:
        counter, _ = SystemVersionCounter.objects.get_or_create(
            namespace=namespace,
            defaults={'version': 1},
        )
        ver = int(counter.version)
    except Exception:
        ver = 1

    try:
        cache.set(redis_key, ver, timeout=None)
    except Exception:
        pass
    return ver


def bump_core_cache_version(namespace: str = DEFAULT_CORE_NAMESPACE) -> int:
    """
    Atomically increment the durable version counter in MySQL and synchronize Redis.
    Eliminates fragile wildcard pattern deletions across MD5-hashed cache keys.
    """
    from .models import SystemVersionCounter

    with transaction.atomic():
        counter = SystemVersionCounter.objects.select_for_update().filter(namespace=namespace).first()
        if counter is None:
            counter = SystemVersionCounter.objects.create(namespace=namespace, version=2)
            new_ver = 2
        else:
            SystemVersionCounter.objects.filter(pk=counter.pk).update(version=F('version') + 1)
            counter.refresh_from_db(fields=['version'])
            new_ver = int(counter.version)

    try:
        cache.set(_redis_version_key(namespace), new_ver, timeout=None)
    except Exception as exc:
        logger.warning("Redis unavailable while updating namespace version %s: %s", namespace, exc)

    return new_ver


def build_versioned_cache_key(prefix: str, *parts, namespace: str = DEFAULT_CORE_NAMESPACE) -> str:
    """Build a short deterministic Redis/cache key namespaced by the current durable version."""
    ver = get_core_cache_version(namespace)
    raw = '|'.join(str(p or '') for p in parts)
    digest = hashlib.sha256(raw.encode('utf-8')).hexdigest()[:24]
    return f"pathup:v{ver}:{prefix}:{digest}"
