import json
import re
from pathlib import Path
from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils.text import slugify

from colleges.catalog_apply import normalize_course_key
from colleges.models import (
    CollegeCourse,
    Course,
    CourseAlias,
    CoursePublicMapping,
    Degree,
    Specialization,
    Stream,
)


def load_public_courses_source(json_path: str | None = None) -> list[dict]:
    """Load public course descriptors either from a JSON file or by parsing frontend coursesData.js."""
    if json_path:
        data = json.loads(Path(json_path).read_text(encoding='utf-8'))
        return [
            {'id': int(item['id']), 'name': str(item['name']), 'stream': str(item.get('stream', ''))}
            for item in data
            if isinstance(item, dict) and 'id' in item and 'name' in item
        ]

    # Locate next_frontend/src/data/coursesData.js relative to repository root
    repo_root = Path(__file__).resolve().parents[5]
    js_path = repo_root / 'next_frontend' / 'src' / 'data' / 'coursesData.js'
    if not js_path.exists():
        return []
    raw = js_path.read_text(encoding='utf-8')
    # Extract id/name/stream pairs cleanly from structured top-level entries
    entries = []
    pattern = re.compile(
        r'"id"\s*:\s*(\d+)\s*,\s*"name"\s*:\s*"([^"]+)"\s*,\s*"stream"\s*:\s*"([^"]*)"',
        re.MULTILINE,
    )
    for m in pattern.finditer(raw):
        entries.append({'id': int(m.group(1)), 'name': m.group(2), 'stream': m.group(3)})
    return entries


def split_degree_and_spec(raw_name: str) -> tuple[str, str]:
    """Parse names like 'B.Tech (Computer Science)' or 'MBA in Finance' into (degree, specialization)."""
    text = (raw_name or '').strip()
    paren = re.match(r'^([^()]+?)\s*\(([^()]+)\)\s*$', text)
    if paren:
        return paren.group(1).strip(), paren.group(2).strip()
    in_match = re.match(r'^(.+?)\s+in\s+(.+)$', text, re.IGNORECASE)
    if in_match:
        return in_match.group(1).strip(), in_match.group(2).strip()
    parts = text.split(None, 1)
    if len(parts) == 2:
        return parts[0].strip(), parts[1].strip()
    return text, 'General'


class Command(BaseCommand):
    help = (
        'Reconciles legacy numeric public course IDs onto Core Course records via CoursePublicMapping '
        'and safely collapses duplicate slug variants into CourseAlias without data loss.'
    )

    def add_arguments(self, parser):
        parser.add_argument('--courses-json', type=str, default=None)
        parser.add_argument('--apply', action='store_true', help='Persist mappings and alias consolidations (default is dry-run).')
        parser.add_argument('--create-missing', action='store_true', help='Create missing Core Course templates for unmatched public entries when --apply is set.')

    def handle(self, *args, **options):
        apply_changes = bool(options['apply'])
        create_missing = bool(options['create_missing'])
        public_items = load_public_courses_source(options['courses_json'])

        all_courses = list(
            Course.objects.select_related('degree', 'specialization__stream').order_by('id')
        )
        norm_index: dict[str, Course] = {}
        slug_base_buckets: dict[str, list[Course]] = {}

        # Detect duplicates by either trailing numeric suffix (-1, -2) OR normalized key equivalence
        seen_by_norm: dict[str, list[Course]] = {}
        for course in all_courses:
            label = f"{course.degree.name if course.degree else ''} {course.specialization.name if course.specialization else ''}"
            norm = normalize_course_key(label)
            if norm:
                seen_by_norm.setdefault(norm, []).append(course)
                if norm not in norm_index:
                    norm_index[norm] = course
            base_slug = re.sub(r'-\d+$', '', course.slug or '')
            if base_slug:
                slug_base_buckets.setdefault(base_slug, []).append(course)

        duplicate_map: dict[int, Course] = {}
        for group in list(slug_base_buckets.values()) + list(seen_by_norm.values()):
            if len(group) > 1:
                canonical = sorted(group, key=lambda c: (1 if re.search(r'-\d+$', c.slug or '') else 0, len(c.slug or ''), c.id))[0]
                for dup in group:
                    if dup.id != canonical.id and dup.id not in duplicate_map:
                        duplicate_map[dup.id] = canonical
        duplicate_pairs = [(Course.objects.get(pk=did) if False else next(c for c in all_courses if c.id == did), canon) for did, canon in duplicate_map.items()]

        # Match public entries dynamically
        matched_public = []
        unmatched_public = []
        for item in public_items:
            norm = normalize_course_key(item['name'])
            target = norm_index.get(norm)
            if not target:
                deg, spec = split_degree_and_spec(item['name'])
                target = norm_index.get(normalize_course_key(f"{deg} {spec}"))
            if target:
                matched_public.append((item, target))
            else:
                unmatched_public.append(item)

        self.stdout.write(
            f"[reconcile_courses_mapping] dry_run={not apply_changes} | core_courses={len(all_courses)} | "
            f"public_entries={len(public_items)} | matched={len(matched_public)} | unmatched={len(unmatched_public)} | "
            f"duplicate_courses={len(duplicate_pairs)}"
        )

        if not apply_changes:
            if unmatched_public[:5]:
                self.stdout.write("Sample unmatched public items: " + json.dumps(unmatched_public[:5]))
            return

        created_mappings = 0
        merged_aliases = 0
        created_courses = 0
        collisions = 0

        with transaction.atomic():
            if create_missing:
                for item in unmatched_public:
                    deg_name, spec_name = split_degree_and_spec(item['name'])
                    stream_label = (item.get('stream') or 'General').strip().title()
                    stream_obj, _ = Stream.objects.get_or_create(name=stream_label)
                    deg_obj, _ = Degree.objects.get_or_create(name=deg_name[:50])
                    spec_obj, _ = Specialization.objects.get_or_create(
                        name=spec_name[:200],
                        defaults={'stream': stream_obj},
                    )
                    course_obj, c_created = Course.objects.get_or_create(
                        degree=deg_obj,
                        specialization=spec_obj,
                    )
                    if c_created:
                        created_courses += 1
                    matched_public.append((item, course_obj))

            for item, course_obj in matched_public:
                canonical_slug = slugify(item['name'])[:255] or f"course-{item['id']}"
                # Guarantee canonical_slug uniqueness if two items simplify similarly
                if CoursePublicMapping.objects.filter(canonical_slug=canonical_slug).exclude(
                    public_course_id=item['id']
                ).exists():
                    canonical_slug = f"{canonical_slug}-{item['id']}"[:255]
                _, m_created = CoursePublicMapping.objects.update_or_create(
                    public_course_id=item['id'],
                    defaults={
                        'canonical_slug': canonical_slug,
                        'primary_course': course_obj,
                        'display_name_override': item['name'][:255],
                        'stream_slug': (item.get('stream') or '')[:80],
                        'is_active': True,
                    },
                )
                if m_created:
                    created_mappings += 1

            for dup, canonical in duplicate_pairs:
                if dup.slug and not CourseAlias.objects.filter(alias_slug=dup.slug).exists():
                    CourseAlias.objects.create(course=dup, duplicate_of=canonical, alias_slug=dup.slug)
                    merged_aliases += 1
                # Move non-conflicting CollegeCourse offerings safely
                for cc in CollegeCourse.objects.filter(course=dup).select_for_update():
                    if CollegeCourse.objects.filter(college=cc.college, course=canonical).exists():
                        collisions += 1
                    else:
                        cc.course = canonical
                        cc.save(update_fields=['course'])

        self.stdout.write(
            self.style.SUCCESS(
                f"Applied mappings={created_mappings}, created_courses={created_courses}, "
                f"aliases={merged_aliases}, skipped_collisions={collisions}."
            )
        )
