from django.core.management.base import BaseCommand, CommandError

from cms.models import SearchReindexJob
from colleges.search_service import (
    acquire_rebuild_lock_token,
    get_colleges_index_uid,
    rebuild_colleges_index,
    reconcile_stale_search_reindex_jobs,
    release_rebuild_lock_token,
)


class Command(BaseCommand):
    help = 'Safely synchronizes all Colleges to Meilisearch using zero-downtime versioned index swapping.'

    def handle(self, *args, **kwargs):
        reconcile_stale_search_reindex_jobs()
        if SearchReindexJob.objects.filter(
            status__in=[
                SearchReindexJob.STATUS_QUEUED,
                SearchReindexJob.STATUS_RUNNING,
                SearchReindexJob.STATUS_SWAPPING,
            ]
        ).exists():
            raise CommandError("Another Meilisearch rebuild job is already active.")

        lock_token = acquire_rebuild_lock_token()
        if not lock_token:
            raise CommandError("Could not acquire Meilisearch rebuild lock (another rebuild is running).")

        job = SearchReindexJob.objects.create(
            status=SearchReindexJob.STATUS_QUEUED,
            trigger_source=SearchReindexJob.TRIGGER_CLI,
            index_name=get_colleges_index_uid(),
        )
        self.stdout.write(f"Started SearchReindexJob #{job.id}...")
        try:
            summary = rebuild_colleges_index(job.id, lock_token=lock_token)
            self.stdout.write(
                self.style.SUCCESS(
                    f"Rebuilt Meilisearch index '{summary['temp_index_name']}' -> '{job.index_name}' "
                    f"({summary['indexed_documents']}/{summary['total_documents']} docs, swap task {summary['swap_task_uid']})."
                )
            )
        finally:
            release_rebuild_lock_token(lock_token)
