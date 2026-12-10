"""Read-only database and disposable-service checks for the local V2 foundation."""

from secrets import token_hex

from django.conf import settings
from django.core.cache import cache
from django.db import connection
from django.test import Client
from django_redis import get_redis_connection

from colleges.search_service import get_colleges_index_uid, get_meilisearch_client
from pathup_backend.celery import app


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def run():
    require(settings.DATABASES['default']['NAME'] == 'pathup_db_v2', 'Unexpected smoke database')
    with connection.cursor() as cursor:
        cursor.execute('SELECT DATABASE(), @@port, @@default_storage_engine, @@character_set_connection, @@sql_mode')
        name, port, storage, charset, sql_mode = cursor.fetchone()
        require((name, port, storage, charset) == ('pathup_db_v2', 13306, 'InnoDB', 'utf8mb4'),
                'Unexpected database configuration')
        require('STRICT_ALL_TABLES' in sql_mode, 'Strict session SQL mode is missing')
        cursor.execute('SELECT COUNT(*) FROM django_migrations')
        migration_count = cursor.fetchone()[0]
        for table in ('colleges_college', 'colleges_course', 'colleges_career', 'cms_editorialarticle', 'auth_user'):
            cursor.execute(f'SELECT COUNT(*) FROM `{table}`')
            require(cursor.fetchone()[0] == 0, f'Unexpected imported data in {table}')
    client = Client(HTTP_HOST='localhost')
    response = client.get('/api/health/')
    require(response.status_code == 200 and response.json() == {'database': 'ready'}, 'V2 health did not pass')
    require(client.get('/api/colleges/').status_code == 404, 'Unreleased catalog routes are exposed')
    print(f'Django runtime: {name}, {storage}, {charset}, strict mode, {migration_count} migrations, HTTP health 200.')

    nonce = token_hex(12)
    key = f'foundation-smoke:{nonce}'
    cache.set(key, nonce, timeout=15)
    require(cache.get(key) == nonce, 'V2 cache round trip failed')
    raw = get_redis_connection('default')
    require(raw.connection_pool.connection_kwargs['db'] == 8 and raw.exists(cache.make_key(key)) == 1,
            'Redis DB or physical cache prefix differs from V2 configuration')
    require(cache.make_key(key).startswith('pathup_v2:'), 'Missing V2 cache prefix')
    for task_name, queue in [('cms.tasks.publish_scheduled_articles', 'pathup_v2_default'),
                             ('colleges.tasks.calculate_trending_scores', 'pathup_v2_search_indexing')]:
        route = app.amqp.router.route({}, task_name)
        require(route['queue'].name == queue, f'Unexpected queue for {task_name}')
    require(settings.CELERY_BEAT_SCHEDULE == {}, 'Publication workers must stay disabled during foundation')
    print('Redis cache round trip succeeded. Celery publisher and search routes use their V2 queues.')

    if settings.MEILISEARCH_MASTER_KEY:
        stats = get_meilisearch_client().get_index(get_colleges_index_uid()).get_stats()
        require(stats.number_of_documents == 0, 'Expected an empty V2 search index')
        print('Dedicated Meilisearch runtime index is reachable and empty.')
    else:
        print('Meilisearch namespace configured. Live index verification requires the local service and key.')
