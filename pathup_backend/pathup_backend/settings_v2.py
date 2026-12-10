"""Opt-in PathUp V2 profile for the dedicated local MySQL instance."""

from copy import deepcopy
import logging
import os
from pathlib import Path
import re
from urllib.parse import urlsplit

from django.core.exceptions import ImproperlyConfigured
from django.db.backends.signals import connection_created
from django.views.debug import SafeExceptionReporterFilter
from v2_test_targets import TEST_NAMES
from .pilot import PROCESS_PORTS, REHEARSAL_SCHEMA, REVALIDATE_URL, SERVING_SCHEMA, principal


if os.environ.get('DJANGO_SETTINGS_MODULE') != 'pathup_backend.settings_v2':
    raise ImproperlyConfigured('Select pathup_backend.settings_v2 explicitly')

from .settings import *  # noqa: E402,F403


def required(name):
    value = os.environ.get(name)
    if not value:
        raise ImproperlyConfigured(f'{name} is required')
    return value


DATABASE_NAME = required('PATHUP_V2_DB_NAME')
DATABASE_PORT = required('PATHUP_V2_DB_PORT')
DATABASE_USER = required('PATHUP_V2_DB_USER')
ISOLATED_TEST_DATABASES = set(TEST_NAMES)
IS_TEST_DATABASE = DATABASE_NAME in ISOLATED_TEST_DATABASES
PILOT_MODE = os.environ.get('PATHUP_V2_PRIVATE_PILOT', '')
PATHUP_PRIVATE_PILOT = bool(PILOT_MODE)
PILOT_REHEARSAL = PILOT_MODE == 'rehearsal'
PILOT_ROLE = os.environ.get('PATHUP_V2_PILOT_ROLE', '')
if PATHUP_PRIVATE_PILOT and (
    PILOT_MODE not in {'serving', 'rehearsal'}
    or DATABASE_NAME != (REHEARSAL_SCHEMA if PILOT_REHEARSAL else SERVING_SCHEMA)
    or PILOT_ROLE not in PROCESS_PORTS
    or DATABASE_USER != principal(PILOT_ROLE, PILOT_REHEARSAL)
):
    raise ImproperlyConfigured('Private pilot database and process do not match the fixed allowlist')
allowed_users = {'pathup_v2_test'} if IS_TEST_DATABASE else {'pathup_v2_runtime', 'pathup_v2_migrate'}
if PATHUP_PRIVATE_PILOT:
    allowed_users = {principal(PILOT_ROLE, PILOT_REHEARSAL)}
if DATABASE_NAME == 'test_pathup_db_v2_phase2c_security':
    allowed_users |= {f'pathup_v2_sec_{role}' for role in
                      ('runtime', 'public', 'editor', 'publisher', 'projector', 'research')}
if DATABASE_NAME in {'test_pathup_db_v2_phase3a_security', 'test_pathup_db_v2_phase3a_app'}:
    allowed_users |= {'pathup_v3a_editor', 'pathup_v3a_reviewer', 'pathup_v3a_publisher', 'pathup_v3a_projector'}
if DATABASE_NAME == 'test_pathup_db_v2_phase3a_app':
    allowed_users.add('pathup_v3a_campus')
    allowed_users.update(f'pathup_v3a_web_{role}' for role in ('runtime', 'editor', 'reviewer', 'publisher', 'prepare', 'projector'))
if DATABASE_NAME not in {*ISOLATED_TEST_DATABASES, 'pathup_db_v2'} or DATABASE_PORT != '13306':
    raise ImproperlyConfigured('Database target is outside the V2 loopback allowlist')
if DATABASE_USER not in allowed_users:
    raise ImproperlyConfigured('Database role is outside the V2 allowlist for this schema')

DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.mysql',
        'NAME': DATABASE_NAME,
        'USER': DATABASE_USER,
        'PASSWORD': required('PATHUP_V2_DB_PASSWORD'),
        'HOST': '127.0.0.1',
        'PORT': DATABASE_PORT,
        'OPTIONS': {'charset': 'utf8mb4', 'init_command': "SET SESSION sql_mode='STRICT_ALL_TABLES,NO_ENGINE_SUBSTITUTION'"},
        'TEST': {'NAME': DATABASE_NAME} if IS_TEST_DATABASE else {},
    },
}
INSTALLED_APPS = [*INSTALLED_APPS, 'core_v2.apps.CoreV2Config']


def check_v2_connection(sender, connection, **kwargs):
    with connection.connection.cursor() as cursor:
        cursor.execute('SELECT DATABASE(), @@port, CURRENT_USER()')
        database, port, principal = cursor.fetchone()
    # Django's test runner uses a connection without a default schema for test setup.
    expected = connection.settings_dict['USER']
    principal_mismatch = principal != f'{expected}@localhost' if PATHUP_PRIVATE_PILOT else principal.split('@', 1)[0] != expected
    if principal_mismatch or str(port) != DATABASE_PORT or (
        database != DATABASE_NAME and not (IS_TEST_DATABASE and database is None and connection.alias == '__no_db__')
    ):
        connection.close()
        raise ImproperlyConfigured('Connected server, database or authenticated principal differs from the V2 target')


connection_created.connect(check_v2_connection, weak=False, dispatch_uid='pathup_v2_database_guard')

SECRET_KEY = required('PATHUP_V2_DJANGO_SECRET_KEY')
if len(SECRET_KEY) < 50:
    raise ImproperlyConfigured('Use a strong V2 signing key')
DEBUG = False
ALLOWED_HOSTS = ['127.0.0.1', 'localhost'] + (['testserver'] if IS_TEST_DATABASE else [])
CSRF_TRUSTED_ORIGINS = []
CORS_ALLOWED_ORIGINS = []
CORS_ALLOW_ALL_ORIGINS = False
SESSION_COOKIE_NAME = 'pathup_v2_session'
CSRF_COOKIE_NAME = 'pathup_v2_csrf'
CMS_MFA_ISSUER = 'PathUp V2 Local'
# Temporarily disabled across all V2 profiles until MFA issue is fixed (set 'True' or default True to re-enable)
CMS_ENFORCE_PRIVILEGED_MFA = os.environ.get('PATHUP_V2_CMS_ENFORCE_PRIVILEGED_MFA', 'False').lower() == 'true'
CMS_NEXT_REVALIDATE_URL = ''
CMS_REVALIDATE_SECRET = os.environ.get('PATHUP_V2_CMS_REVALIDATE_SECRET', '')
CMS_WEBHOOK_ENCRYPTION_KEYS = os.environ.get('PATHUP_V2_CMS_WEBHOOK_ENCRYPTION_KEYS', '')

PRIVATE_ROOT = BASE_DIR.parents[1] / '.pathup-v2-local'
MEDIA_ROOT = (PRIVATE_ROOT / ('media-test' if IS_TEST_DATABASE else 'media')).resolve()
MEDIA_URL = '/v2-media/'
SERVE_MEDIA_LOCALLY = False
STATIC_ROOT = PRIVATE_ROOT / 'staticfiles'
PATHUP_PHASE3A_COMPATIBILITY = os.environ.get('PATHUP_V2_PHASE3A_COMPATIBILITY') == '1'
PATHUP_PHASE3A_SHADOW_PUBLICATION = os.environ.get('PATHUP_V2_PHASE3A_SHADOW_PUBLICATION') == '1'
if PATHUP_PHASE3A_SHADOW_PUBLICATION and DATABASE_NAME not in {
    'test_pathup_db_v2_phase3a_app', 'test_pathup_db_v2_phase3a_bench', 'test_pathup_db_v2_phase3a_shadow',
    'test_pathup_db_v2_phase3a_security',
}:
    raise ImproperlyConfigured('Shadow publication requires its designated disposable Phase 3A schema')
if PATHUP_PHASE3A_COMPATIBILITY and DATABASE_NAME != 'test_pathup_db_v2_phase3a_app':
    raise ImproperlyConfigured('The Phase 3A application requires its dedicated disposable schema')
PATHUP_PHASE3A_WEB_ROLE = DATABASE_USER.removeprefix('pathup_v3a_web_') if DATABASE_USER.startswith('pathup_v3a_web_') else None
if PATHUP_PHASE3A_WEB_ROLE and not PATHUP_PHASE3A_COMPATIBILITY:
    raise ImproperlyConfigured('Restricted web accounts require the isolated Phase 3A profile')
if PATHUP_PHASE3A_WEB_ROLE and PATHUP_PHASE3A_WEB_ROLE != 'runtime':
    ROOT_URLCONF = 'pathup_backend.urls_phase3a_governance'
elif DATABASE_USER == 'pathup_v3a_campus':
    if not PATHUP_PHASE3A_COMPATIBILITY:
        raise ImproperlyConfigured('The Campus process requires the isolated Phase 3A profile')
    ROOT_URLCONF = 'pathup_backend.urls_phase3a_campus'
elif PATHUP_PHASE3A_COMPATIBILITY:
    ROOT_URLCONF = 'pathup_backend.urls_phase3a'
    CORS_ALLOWED_ORIGINS = ['http://127.0.0.1:3100']
    CORS_EXPOSE_HEADERS = ['X-PathUp-Release', 'X-PathUp-Catalog']
    if os.environ.get('PATHUP_V2_PHASE3A_PUBLIC_PASSWORD'):
        DATABASES['phase3a_public'] = deepcopy(DATABASES['default'])
        DATABASES['phase3a_public'].update(
            USER='pathup_v3a_public', PASSWORD=required('PATHUP_V2_PHASE3A_PUBLIC_PASSWORD'),
        )
    elif PATHUP_PHASE3A_WEB_ROLE == 'runtime':
        raise ImproperlyConfigured('The restricted runtime requires its public reader connection')
elif not IS_TEST_DATABASE:
    ROOT_URLCONF = 'pathup_backend.urls_v2'

if PATHUP_PRIVATE_PILOT:
    PATHUP_PHASE3A_COMPATIBILITY = True
    PATHUP_PHASE3A_SHADOW_PUBLICATION = True
    PATHUP_PHASE3A_WEB_ROLE = None if PILOT_ROLE == 'campus' else PILOT_ROLE
    ROOT_URLCONF = {
        'runtime': 'pathup_backend.urls_phase3a',
        'campus': 'pathup_backend.urls_phase3a_campus',
    }.get(PILOT_ROLE, 'pathup_backend.urls_phase3a_governance')
    if PILOT_ROLE == 'runtime':
        DATABASES['phase3a_public'] = deepcopy(DATABASES['default'])
        DATABASES['phase3a_public'].update(
            USER=principal('public', PILOT_REHEARSAL), PASSWORD=required('PATHUP_V2_PILOT_PUBLIC_PASSWORD'),
        )
    PATHUP_PILOT_BRIDGE_SECRET = required('PATHUP_V2_PILOT_BRIDGE_SECRET')
    if len(PATHUP_PILOT_BRIDGE_SECRET) < 50:
        raise ImproperlyConfigured('Use a strong private pilot bridge secret')
    MIDDLEWARE = ['pathup_backend.pilot.PilotIngress', *MIDDLEWARE]
    EMAIL_BACKEND = 'django.core.mail.backends.dummy.EmailBackend'
    PATHUP_PILOT_CURATOR = 'admin'
    PATHUP_PILOT_OPERATIONS = 'pathup_operations'
    PATHUP_PILOT_INDEPENDENT_REVIEWER = 'pathup_reviewer'
    PATHUP_PILOT_PUBLISHER = 'pathup_publisher'
    CMS_NEXT_REVALIDATE_URL = REVALIDATE_URL
    CSRF_TRUSTED_ORIGINS = ['http://127.0.0.1:3100']
    CORS_EXPOSE_HEADERS = ['X-PathUp-Release', 'X-PathUp-Catalog']


# Explicitly authorized Super Admin / owner direct-publication exception (disabled by default)
PATHUP_V2_OWNER_DIRECT_PUBLISH_ENABLED = (
    os.environ.get('PATHUP_V2_OWNER_DIRECT_PUBLISH_ENABLED', 'False').strip().lower() in {'1', 'true', 'yes'}
)
PATHUP_V2_OWNER_DIRECT_PUBLISH_ACCOUNT = (os.environ.get('PATHUP_V2_OWNER_DIRECT_PUBLISH_ACCOUNT') or '').strip() or None


_REDACT_PATTERNS = (
    (re.compile(r'(?i)(bearer\s+)[A-Za-z0-9._-]+'), r'\1[REDACTED]'),
    (re.compile(r'(?i)(basic\s+)[A-Za-z0-9+/=]+'), r'\1[REDACTED]'),
    (re.compile(r'(?i)((?:password|secret|token|cookie|authorization|x-pathup-pilot-bridge|x-cms-revalidate-secret)["\']?\s*[:=]\s*["\']?)[^"\',\s}]+'), r'\1[REDACTED]'),
)


def _scrub_log_text(text: str) -> str:
    for pattern, repl in _REDACT_PATTERNS:
        text = pattern.sub(repl, text)
    return text


class SensitiveInfoRedactingFilter(logging.Filter):
    """Scrub credentials, bearer tokens, cookies, and pilot secrets from V2 logs."""

    def filter(self, record):
        if isinstance(record.msg, str):
            record.msg = _scrub_log_text(record.msg)
        if record.args:
            if isinstance(record.args, dict):
                record.args = {
                    k: (_scrub_log_text(v) if isinstance(v, str) else v)
                    for k, v in record.args.items()
                }
            elif isinstance(record.args, tuple):
                record.args = tuple(
                    _scrub_log_text(v) if isinstance(v, str) else v
                    for v in record.args
                )
        return True


class V2ExceptionReporterFilter(SafeExceptionReporterFilter):
    hidden_settings = re.compile(
        r'API|TOKEN|KEY|SECRET|PASS|SIGNATURE|BRIDGE|REVALIDATE|COOKIE|AUTH|MEILI|REDIS|DATABASE',
        flags=re.IGNORECASE,
    )


DEFAULT_EXCEPTION_REPORTER_FILTER = 'pathup_backend.settings_v2.V2ExceptionReporterFilter'

LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'filters': {
        'redact_sensitive': {
            '()': 'pathup_backend.settings_v2.SensitiveInfoRedactingFilter',
        },
    },
    'formatters': {
        'v2_diagnostic': {
            'format': '[%(asctime)s] %(levelname)s %(name)s: %(message)s',
        },
        'celery_json': {
            'format': '{"time": "%(asctime)s", "level": "%(levelname)s", "name": "%(name)s", "message": "%(message)s"}',
        },
    },
    'handlers': {
        'v2_console': {
            'class': 'logging.StreamHandler',
            'formatter': 'v2_diagnostic',
            'filters': ['redact_sensitive'],
        },
        'console_json': {
            'class': 'logging.StreamHandler',
            'formatter': 'celery_json',
            'filters': ['redact_sensitive'],
        },
    },
    'loggers': {
        'django.request': {
            'handlers': ['v2_console'],
            'level': 'ERROR',
            'propagate': False,
        },
        'cms': {
            'handlers': ['v2_console'],
            'level': 'WARNING',
            'propagate': False,
        },
        'core_v2': {
            'handlers': ['v2_console'],
            'level': 'WARNING',
            'propagate': False,
        },
        'celery.task': {
            'handlers': ['console_json'],
            'level': 'INFO',
            'propagate': True,
        },
    },
}


def local_service_url(name, default, scheme, port, path):
    value = os.environ.get(name, default)
    parsed = urlsplit(value)
    if (parsed.scheme, parsed.hostname, parsed.port, parsed.path) != (scheme, '127.0.0.1', port, path):
        raise ImproperlyConfigured(f'{name} must use the dedicated V2 loopback service endpoint')
    if parsed.query or parsed.fragment:
        raise ImproperlyConfigured(f'{name} cannot include query or fragment options')
    return value


def redis_url(name, number):
    port = 16380 if IS_TEST_DATABASE else 16379
    return local_service_url(f'PATHUP_V2_REDIS_{name}_URL', f'redis://127.0.0.1:{port}/{number}',
                             'redis', port, f'/{number}')


SERVICE_NAMESPACE = 'pathup_v2_test' if IS_TEST_DATABASE else 'pathup_v2'
cache_db, broker_db, result_db = (11, 12, 13) if IS_TEST_DATABASE else (8, 9, 10)
CACHES = deepcopy(CACHES)
CACHES['default']['LOCATION'] = redis_url('CACHE', cache_db)
CACHES['default']['KEY_PREFIX'] = SERVICE_NAMESPACE
CELERY_BROKER_URL = redis_url('BROKER', broker_db)
CELERY_RESULT_BACKEND = redis_url('RESULTS', result_db)
CELERY_TASK_DEFAULT_QUEUE = f'{SERVICE_NAMESPACE}_default'
PATHUP_SEARCH_QUEUE = f'{SERVICE_NAMESPACE}_search_indexing'
CELERY_TASK_ROUTES = {
    'colleges.tasks.*': {'queue': PATHUP_SEARCH_QUEUE},
    'cms.tasks.*': {'queue': CELERY_TASK_DEFAULT_QUEUE},
}
CELERY_BROKER_TRANSPORT_OPTIONS = {'global_keyprefix': f'{SERVICE_NAMESPACE}:'}
CELERY_RESULT_BACKEND_TRANSPORT_OPTIONS = {'global_keyprefix': f'{SERVICE_NAMESPACE}:'}
# Phase 1 reserves the resources and proves the migration baseline without enabling publishers.
CELERY_BEAT_SCHEDULE = {}
if IS_TEST_DATABASE:
    CELERY_TASK_ALWAYS_EAGER = True
    CELERY_TASK_STORE_EAGER_RESULT = False
    PASSWORD_HASHERS = ['django.contrib.auth.hashers.MD5PasswordHasher']
meili_port = 17701 if IS_TEST_DATABASE else 17700
MEILISEARCH_URL = local_service_url('PATHUP_V2_MEILI_URL', f'http://127.0.0.1:{meili_port}',
                                    'http', meili_port, '')
MEILISEARCH_MASTER_KEY = os.environ.get('PATHUP_V2_MEILI_KEY', '')
PATHUP_COLLEGES_INDEX = f'{SERVICE_NAMESPACE}_colleges'
