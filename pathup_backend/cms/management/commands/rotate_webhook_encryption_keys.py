from django.core.management.base import BaseCommand
from django.db import transaction

from cms.models import WebhookEndpoint
from cms.webhooks import rotate_webhook_ciphertext


class Command(BaseCommand):
    help = 'Re-encrypts all WebhookEndpoint signing secrets under the current primary CMS_WEBHOOK_ENCRYPTION_KEYS entry.'

    def handle(self, *args, **kwargs):
        rotated = 0
        with transaction.atomic():
            endpoints = list(WebhookEndpoint.objects.select_for_update().all())
            for ep in endpoints:
                ep.encrypted_secret = rotate_webhook_ciphertext(ep.encrypted_secret)
                ep.save(update_fields=['encrypted_secret', 'updated_at'])
                rotated += 1
        self.stdout.write(self.style.SUCCESS(f"Rotated encryption key for {rotated} webhook endpoint(s)."))
