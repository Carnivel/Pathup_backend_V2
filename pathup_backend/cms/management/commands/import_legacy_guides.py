import json
from datetime import datetime
from pathlib import Path
from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone
from django.utils.text import slugify

from colleges.models import Course
from cms.blocks import convert_legacy_sections_to_blocks
from cms.models import (
    ArticleRevision,
    ContentCategory,
    EditorialArticle,
    EditorialAsset,
    EditorialAuditLog,
    EditorialAuthorProfile,
)
from cms.services import bump_public_cms_cache_version


class Command(BaseCommand):
    help = 'Idempotently import legacy static guides from cms/fixtures/legacy_guides.json into PathUp CMS.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='Validate and preview conversion counts without writing to the database.',
        )

    def handle(self, *args, **options):
        fixture_path = Path(__file__).resolve().parents[2] / 'fixtures' / 'legacy_guides.json'
        if not fixture_path.exists():
            self.stderr.write(self.style.ERROR(f"Fixture not found: {fixture_path}"))
            return

        guides = json.loads(fixture_path.read_text(encoding='utf-8'))
        dry_run = bool(options.get('dry_run'))
        created_count = 0
        skipped_count = 0

        for item in guides:
            slug = item['slug']
            blocks = convert_legacy_sections_to_blocks(item.get('contentSections') or [])
            faqs = [
                {'question': f['question'], 'answer': f['answer']}
                for f in (item.get('faqs') or [])
                if f.get('question') and f.get('answer')
            ]

            if dry_run:
                self.stdout.write(f"[DRY-RUN] {slug}: {len(blocks)} blocks, {len(faqs)} FAQs")
                continue

            if EditorialArticle.objects.filter(slug=slug).exists():
                skipped_count += 1
                self.stdout.write(f"Skipped existing guide: {slug}")
                continue

            with transaction.atomic():
                cat_name = (item.get('category') or 'Courses').strip()
                category, _ = ContentCategory.objects.get_or_create(
                    slug=slugify(cat_name),
                    defaults={'name': cat_name},
                )

                author_data = item.get('author') or {}
                author_name = (author_data.get('name') or 'PathUp Editorial Team').strip()
                author_profile, _ = EditorialAuthorProfile.objects.get_or_create(
                    display_name=author_name,
                    defaults={
                        'bio': (author_data.get('bio') or '').strip(),
                        'avatar_url': (author_data.get('avatar') or '').strip(),
                    },
                )

                featured_url = (item.get('featuredImage') or '').strip()
                featured_asset = None
                if featured_url:
                    featured_asset, _ = EditorialAsset.objects.get_or_create(
                        external_url=featured_url,
                        defaults={
                            'title': f"Cover: {item['title'][:180]}",
                            'alt_text': item['title'][:255],
                            'license_type': 'Legacy Guide Asset',
                            'status': 'cleared',
                        },
                    )

                pub_dt = timezone.now()
                if item.get('publishDate'):
                    try:
                        parsed = datetime.strptime(item['publishDate'], '%Y-%m-%d')
                        pub_dt = timezone.make_aware(parsed, timezone.get_current_timezone())
                    except ValueError:
                        pass

                article = EditorialArticle.objects.create(
                    slug=slug,
                    content_type='guide',
                    status='PUBLISHED',
                    category=category,
                    is_featured=bool(item.get('isFeatured', False)),
                    is_popular=bool(item.get('isPopular', False)),
                    first_published_at=pub_dt,
                    published_at=pub_dt,
                )

                rev = ArticleRevision.objects.create(
                    article=article,
                    revision_number=1,
                    draft_version=1,
                    is_frozen=True,
                    workflow_status='APPROVED',
                    proposed_slug=slug,
                    title=item['title'][:260],
                    description=(item.get('description') or '').strip(),
                    reading_time=(item.get('readingTime') or '5 min read')[:40],
                    category=category,
                    author_profile=author_profile,
                    featured_asset=featured_asset,
                    featured_image_url=featured_url,
                    body_blocks=blocks,
                    faqs=faqs,
                    related_guide_slugs=item.get('relatedGuides') or [],
                    seo_title=f"{item['title']} | PathUp Guides"[:160],
                    seo_description=(item.get('description') or '')[:320],
                    canonical_path=f"/guides/{slug}",
                    submitted_at=pub_dt,
                    reviewed_at=pub_dt,
                    review_decision_note='Migrated from legacy guides.js baseline.',
                )

                related_course_slugs = [
                    c.get('slug') for c in (item.get('relatedCourses') or []) if c.get('slug')
                ]
                if related_course_slugs:
                    matched_courses = list(Course.objects.filter(slug__in=related_course_slugs))
                    if matched_courses:
                        rev.related_courses.set(matched_courses)

                article.published_revision = rev
                article.working_revision = rev
                article.save(update_fields=['published_revision', 'working_revision', 'updated_at'])

                EditorialAuditLog.objects.create(
                    article=article,
                    revision=rev,
                    actor_username='migration',
                    actor_role='system',
                    action='import_legacy_guide',
                    reason='Imported from next_frontend/src/lib/data/guides.js',
                    metadata={'slug': slug, 'blocks_count': len(blocks), 'faqs_count': len(faqs)},
                )
                created_count += 1

        if not dry_run and created_count:
            bump_public_cms_cache_version()
            self.stdout.write(
                self.style.SUCCESS(f"Imported {created_count} legacy guide(s); skipped {skipped_count}.")
            )
        elif not dry_run:
            self.stdout.write(f"No new guides imported (skipped {skipped_count}).")
