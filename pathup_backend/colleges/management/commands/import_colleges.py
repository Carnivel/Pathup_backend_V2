from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from colleges.importers import direct_seed_import, parse_import_rows, preview_import_rows, stage_import_proposals


class Command(BaseCommand):
    help = 'Import colleges and courses from CSV via governed DataProposal staging (default) or audited draft seed.'

    def add_arguments(self, parser):
        parser.add_argument('csv_file_path', type=str, help='The path to the CSV file to be imported')
        parser.add_argument('--mode', choices=['stage', 'direct-seed', 'dry-run'], default='stage')
        parser.add_argument('--actor', type=str, default='', help='CMS staff username author for staged proposals')
        parser.add_argument('--source-label', type=str, default='csv_cli_import')
        parser.add_argument('--reason', type=str, default='')

    def handle(self, *args, **options):
        csv_path = options['csv_file_path']
        mode = options['mode']

        with open(csv_path, 'rb') as fh:
            rows = parse_import_rows(fh, filename=csv_path)

        if mode == 'dry-run':
            preview = preview_import_rows(rows)
            self.stdout.write(self.style.SUCCESS(f"Dry-run: {preview['valid_count']} valid, {preview['error_count']} errors, {preview['protected_live_count']} protected live rows."))
            return

        User = get_user_model()
        actor = User.objects.filter(username=options['actor']).first() if options['actor'] else User.objects.filter(is_superuser=True).first()
        if not actor:
            raise CommandError("Provide a valid --actor <username> or ensure a superuser exists.")

        try:
            if mode == 'direct-seed':
                res = direct_seed_import(rows, actor=actor, reason=options['reason'], source_label=options['source_label'])
                self.stdout.write(self.style.SUCCESS(f"Direct seed batch={res['batch_id']}: created_colleges={res['created_colleges']}, created_offerings={res['created_offerings']}"))
            else:
                res = stage_import_proposals(rows, actor=actor, source_label=options['source_label'], filename=csv_path)
                self.stdout.write(self.style.SUCCESS(f"Staged {res['staged_count']} proposals (batch={res['batch_id']}). Live catalog untouched pending review."))
        except Exception as exc:
            raise CommandError(str(exc)) from exc
