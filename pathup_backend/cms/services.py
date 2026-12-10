import copy
import hashlib
import logging
import os
import secrets
from datetime import timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Max
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.utils.text import slugify

from django.contrib.auth import get_user_model
from colleges.models import College, Course
from .blocks import (
    V2_BLOCK_TYPES,
    extract_links_from_blocks,
    has_schema_v3_features,
    has_schema_v4_features,
    is_safe_url,
    validate_and_normalize_blocks,
    validate_and_normalize_faqs,
)
from .core_adapter import resolve_college_references, resolve_course_references
from .media_utils import validate_and_optimize_cms_image_v2, validate_cms_pdf
from .models import (
    ArticleComment,
    ArticleRevision,
    AssetFileVersion,
    CMSNotification,
    CMSSetting,
    ClaimEvidence,
    ContentCategory,
    ContentTag,
    EditorialArticle,
    EditorialAsset,
    EditorialAuditLog,
    EditorialAuthorProfile,
    EducationalDataSnapshot,
    PreviewGrant,
    SlugRedirect,
)
from .permissions import ROLE_CMS_ADMIN, ROLE_SUPER_ADMIN, get_user_cms_roles

logger = logging.getLogger(__name__)
PUBLIC_CACHE_VERSION_KEY = 'cms:public:cache_version'


class CMSError(Exception):
    status_code = 400
    code = 'cms_error'

    def __init__(self, message: str, details=None):
        super().__init__(message)
        self.message = message
        self.details = details or {}


class CMSValidationError(CMSError):
    status_code = 400
    code = 'validation_error'


class CMSPermissionError(CMSError):
    status_code = 403
    code = 'permission_denied'


class CMSConflictError(CMSError):
    status_code = 409
    code = 'conflict'


class CMSStateError(CMSError):
    status_code = 422
    code = 'invalid_state'


def get_public_cms_cache_version() -> int:
    try:
        val = cache.get(PUBLIC_CACHE_VERSION_KEY)
        if val is None:
            cache.set(PUBLIC_CACHE_VERSION_KEY, 1, timeout=None)
            return 1
        return int(val)
    except Exception:
        return 1


def get_editor_v2_policy_for_user(user) -> dict:
    """Resolve feature flag and canary allowlist for PathUp Article Editor V2."""
    env_override = os.environ.get('PATHUP_ARTICLE_EDITOR_V2_ENABLED')
    if env_override is not None and env_override.strip().lower() in ('0', 'false', 'no', 'off'):
        return {'enabled': False, 'can_use_v2': False, 'mode': 'disabled_by_env'}

    enabled = bool(getattr(settings, 'PATHUP_ARTICLE_EDITOR_V2_ENABLED', True))
    allowed_roles = list(getattr(settings, 'PATHUP_ARTICLE_EDITOR_V2_ROLES', []) or [])
    allowed_usernames = list(getattr(settings, 'PATHUP_ARTICLE_EDITOR_V2_USERNAMES', []) or [])
    mode = 'global' if enabled else 'disabled'

    policy_setting = CMSSetting.objects.filter(key='article_editor_v2_policy').first()
    if policy_setting and isinstance(policy_setting.value, dict):
        cfg = policy_setting.value
        if 'enabled' in cfg:
            enabled = bool(cfg['enabled'])
        if isinstance(cfg.get('allowed_roles'), list):
            allowed_roles = [str(r).strip() for r in cfg['allowed_roles'] if str(r).strip()]
        if isinstance(cfg.get('allowed_usernames'), list):
            allowed_usernames = [str(u).strip() for u in cfg['allowed_usernames'] if str(u).strip()]

    if not enabled:
        return {'enabled': False, 'can_use_v2': False, 'mode': 'disabled'}

    if not user or not getattr(user, 'is_authenticated', False):
        return {'enabled': True, 'can_use_v2': False, 'mode': 'anonymous'}

    can_use = True
    if allowed_roles or allowed_usernames:
        mode = 'allowlist'
        user_roles = get_user_cms_roles(user)
        can_use = (
            user.username in allowed_usernames
            or any(role in allowed_roles for role in user_roles)
        )
    return {
        'enabled': True,
        'can_use_v2': bool(can_use),
        'mode': mode,
    }


def _collect_block_words(blocks: list | None, faqs: list | None = None) -> int:
    parts = []

    def _walk_nodes(nodes):
        for n in nodes or []:
            if not isinstance(n, dict):
                continue
            if n.get('text'):
                parts.append(str(n['text']))
            _walk_nodes(n.get('children'))

    for b in blocks or []:
        if not isinstance(b, dict):
            continue
        for key in (
            'text', 'lead', 'title', 'description', 'caption', 'attribution',
            'verdict', 'summary', 'eligibility', 'exam_name', 'conducting_body',
            'program_name', 'provider', 'source_title', 'publisher', 'note',
            'disclaimer', 'total_note',
        ):
            val = b.get(key)
            if val:
                parts.append(str(val))
        for list_key in ('rules', 'highlights', 'top_recruiters', 'key_dates', 'entrance_exams'):
            if isinstance(b.get(list_key), list):
                parts.extend(str(x) for x in b[list_key] if x)
        if isinstance(b.get('criteria'), list):
            for cr in b['criteria']:
                if isinstance(cr, dict):
                    if cr.get('label'):
                        parts.append(str(cr['label']))
                    parts.extend(str(v) for v in (cr.get('values') or []) if v)
        if isinstance(b.get('events'), list):
            for ev in b['events']:
                if isinstance(ev, dict):
                    parts.extend(str(ev.get(k)) for k in ('phase', 'date_label', 'description') if ev.get(k))
        if isinstance(b.get('headers'), list):
            parts.extend(str(h) for h in b['headers'] if h)
        if isinstance(b.get('rows'), list):
            for r in b['rows']:
                if isinstance(r, list):
                    parts.extend(str(c) for c in r if c)
                elif isinstance(r, dict):
                    parts.extend(str(v) for v in r.values() if v)
        if b.get('nodes'):
            _walk_nodes(b.get('nodes'))
        elif isinstance(b.get('items'), list):
            for it in b['items']:
                if isinstance(it, str):
                    parts.append(it)
                elif isinstance(it, dict):
                    for k in ('question', 'answer', 'caption', 'component', 'amount', 'period', 'notes'):
                        if it.get(k):
                            parts.append(str(it[k]))

    for faq in faqs or []:
        if isinstance(faq, dict):
            if faq.get('question'):
                parts.append(str(faq['question']))
            if faq.get('answer'):
                parts.append(str(faq['answer']))

    return sum(len(chunk.split()) for chunk in parts if chunk)


def compute_body_word_count(blocks: list | None, faqs: list | None = None) -> int:
    return _collect_block_words(blocks, faqs=faqs)


def compute_reading_time(blocks: list | None, faqs: list | None = None) -> str:
    words = compute_body_word_count(blocks, faqs=faqs)
    minutes = max(1, (words + 199) // 200)
    return f"{minutes} min read"


def bump_public_cms_cache_version() -> int:
    try:
        if cache.get(PUBLIC_CACHE_VERSION_KEY) is None:
            cache.set(PUBLIC_CACHE_VERSION_KEY, 2, timeout=None)
            return 2
        return int(cache.incr(PUBLIC_CACHE_VERSION_KEY))
    except Exception:
        try:
            new_val = get_public_cms_cache_version() + 1
            cache.set(PUBLIC_CACHE_VERSION_KEY, new_val, timeout=None)
            return new_val
        except Exception:
            return 1


def _schedule_post_commit_delivery(slugs: list[str], action: str, *, webhook_outbox_ids: list[int] | None = None):
    unique_slugs = [s for s in dict.fromkeys(slugs) if s]
    now = timezone.now()
    paths = ['/guides', '/sitemap.xml'] + [f"/guides/{s}" for s in unique_slugs]
    from .models import DeliveryOutboxEvent
    from .outbox import schedule_outbox_delivery

    reval_ob = DeliveryOutboxEvent.objects.create(
        event_type=DeliveryOutboxEvent.EVENT_NEXT_REVALIDATE,
        dedupe_key=f"cms_art:{action}:{now.timestamp()}"[:160],
        payload={'paths': paths, 'slugs': unique_slugs, 'action': action},
        status=DeliveryOutboxEvent.STATUS_PENDING,
        next_retry_at=now,
    )
    all_outbox_ids = [reval_ob.id] + list(webhook_outbox_ids or [])

    def _dispatch():
        bump_public_cms_cache_version()
        delivery_mode = schedule_outbox_delivery(all_outbox_ids)
        if getattr(settings, 'PATHUP_PRIVATE_PILOT', False):
            revalidate_url = (getattr(settings, 'CMS_NEXT_REVALIDATE_URL', '') or '').strip()
            secret = (getattr(settings, 'CMS_REVALIDATE_SECRET', '') or '').strip()
            if revalidate_url and secret and (paths or unique_slugs):
                import requests
                try:
                    requests.post(
                        revalidate_url,
                        json={'paths': paths, 'slugs': unique_slugs},
                        headers={'X-CMS-Revalidate-Secret': secret},
                        timeout=2.0,
                    )
                except Exception as exc:
                    logger.warning("Private pilot Next.js revalidation failed (%s): %s", delivery_mode, exc)

    transaction.on_commit(_dispatch)


ROLE_LABEL_PRIORITY = (
    'super_admin',
    'publisher',
    'content_manager',
    'data_reviewer',
    'seo_manager',
    'data_editor',
    'content_writer',
    'analyst',
)


def format_actor_role_label(roles, *, is_superuser: bool = False, max_len: int = 64) -> str:
    """Format a bounded <=64 char role label for EditorialAuditLog.actor_role under strict SQL."""
    if is_superuser:
        return 'superuser'
    ordered = sorted(str(r).strip() for r in (roles or ()) if str(r).strip())
    if not ordered:
        return 'staff'
    joined = ','.join(ordered)
    if len(joined) <= max_len:
        return joined
    priority_rank = {name: idx for idx, name in enumerate(ROLE_LABEL_PRIORITY)}
    primary = min(ordered, key=lambda r: (priority_rank.get(r, len(ROLE_LABEL_PRIORITY)), r))
    suffix = f" (+{len(ordered) - 1})"
    return f"{primary[:max(1, max_len - len(suffix))]}{suffix}"


def _primary_role_label(user) -> str:
    if not user:
        return 'system'
    roles = sorted(get_user_cms_roles(user))
    return format_actor_role_label(roles, is_superuser=bool(getattr(user, 'is_superuser', False)))


def record_audit_log(
    *,
    action: str,
    actor=None,
    article=None,
    revision=None,
    reason: str = '',
    metadata: dict | None = None,
    actor_role: str = '',
):
    roles = sorted(get_user_cms_roles(actor)) if actor else []
    resolved_role = (actor_role or _primary_role_label(actor)).strip()
    meta_payload = dict(metadata or {})
    if len(resolved_role) > 64 or (roles and ',' in ','.join(roles) and len(','.join(roles)) > 64):
        meta_payload.setdefault('actor_roles', roles)
        resolved_role = format_actor_role_label(roles, is_superuser=bool(getattr(actor, 'is_superuser', False))) if roles else resolved_role[:64]
    return EditorialAuditLog.objects.create(
        article=article,
        revision=revision,
        actor=actor if (actor and getattr(actor, 'pk', None)) else None,
        actor_username=getattr(actor, 'username', 'system') if actor else 'system',
        actor_role=resolved_role[:64],
        action=action[:64],
        reason=(reason or '').strip(),
        metadata=meta_payload,
    )


def _validate_slug_available(candidate_slug: str, article: EditorialArticle | None = None) -> str:
    clean_slug = slugify(candidate_slug or '')[:220].strip('-')
    if not clean_slug:
        raise CMSValidationError("A valid URL slug is required.")
    if clean_slug in ('preview', 'new', 'api', 'studio'):
        raise CMSValidationError(f"Slug '{clean_slug}' is reserved.")

    qs = EditorialArticle.objects.filter(slug=clean_slug)
    if article and article.pk:
        qs = qs.exclude(pk=article.pk)
    if qs.exists():
        raise CMSConflictError(f"Slug '{clean_slug}' is already used by another article.")

    redir_qs = SlugRedirect.objects.filter(old_slug=clean_slug)
    if article and article.pk:
        redir_qs = redir_qs.exclude(article=article)
    if redir_qs.exists():
        raise CMSConflictError(f"Slug '{clean_slug}' is reserved by an existing article redirect.")

    return clean_slug


def notify_other_super_admins(
    *,
    acting_user,
    title: str,
    body: str,
    category: str = 'security',
    severity: str = 'critical',
    link_path: str = '/studio/audit-logs',
    metadata: dict | None = None,
):
    User = get_user_model()
    from django.db.models import Q
    admins = (
        User.objects.filter(is_active=True)
        .filter(Q(is_superuser=True) | Q(groups__name__in=['CMS_SuperAdmin', 'CMS_Admin']))
        .distinct()
    )
    if acting_user and getattr(acting_user, 'pk', None):
        admins = admins.exclude(pk=acting_user.pk)

    for admin_user in admins:
        CMSNotification.objects.create(
            recipient=admin_user,
            category=category,
            severity=severity,
            title=title[:200],
            body=body,
            link_path=link_path[:255],
            metadata=metadata or {},
        )


def _revision_contributor_ids(revision: ArticleRevision) -> set[int]:
    ids = {cid for cid in (revision.created_by_id, revision.submitted_by_id) if cid}
    for uid in revision.edited_by_user_ids or []:
        if isinstance(uid, int) and uid > 0:
            ids.add(uid)
    return ids


def _ensure_reviewer_separation(revision: ArticleRevision, reviewer, override_reason: str = '', *, action_label: str = 'review'):
    creator_ids = _revision_contributor_ids(revision)
    if reviewer and reviewer.id in creator_ids:
        roles = get_user_cms_roles(reviewer)
        is_admin = reviewer.is_superuser or (ROLE_SUPER_ADMIN in roles) or (ROLE_CMS_ADMIN in roles)
        clean_override = (override_reason or '').strip()
        if not is_admin or not clean_override:
            raise CMSPermissionError(
                f"Separation of duties: authors, editors, and submitters cannot {action_label} their own work "
                "(Super Admin emergency override requires a mandatory audit reason)."
            )
        return True
    return False


def _parse_optional_pos_int(raw_val, field_label: str) -> int | None:
    if raw_val is None or raw_val == '':
        return None
    if isinstance(raw_val, bool):
        raise CMSValidationError(f"Invalid {field_label}.")
    try:
        parsed = int(raw_val)
    except (TypeError, ValueError) as exc:
        raise CMSValidationError(f"Invalid {field_label}.") from exc
    if parsed <= 0:
        raise CMSValidationError(f"Invalid {field_label}.")
    return parsed


def _parse_optional_date(raw_val, field_label: str = 'due_date'):
    if raw_val is None or raw_val == '':
        return None
    if hasattr(raw_val, 'year') and hasattr(raw_val, 'month') and hasattr(raw_val, 'day'):
        return raw_val
    parsed = parse_date(str(raw_val).strip())
    if parsed is None:
        raise CMSValidationError(f"Invalid {field_label}; expected YYYY-MM-DD.")
    return parsed


def _apply_revision_fields(revision: ArticleRevision, data: dict, *, strict: bool = False):
    if 'proposed_slug' in data and data['proposed_slug'] is not None:
        revision.proposed_slug = _validate_slug_available(data['proposed_slug'], article=revision.article)
    if 'title' in data and data['title'] is not None:
        title = str(data['title']).strip()
        if not title:
            raise CMSValidationError("Title cannot be empty.")
        revision.title = title[:260]
    if 'description' in data and data['description'] is not None:
        revision.description = str(data['description']).strip()
    if 'reading_time' in data and data['reading_time'] is not None:
        revision.reading_time = (str(data['reading_time']).strip() or '5 min read')[:40]
    if 'category_id' in data:
        cat_id = _parse_optional_pos_int(data['category_id'], 'category_id')
        if cat_id is None:
            revision.category = None
        else:
            cat = ContentCategory.objects.filter(pk=cat_id).first()
            if not cat:
                raise CMSValidationError("Selected category does not exist.")
            revision.category = cat
    if 'author_profile_id' in data:
        ap_id = _parse_optional_pos_int(data['author_profile_id'], 'author_profile_id')
        if ap_id is None:
            revision.author_profile = None
        else:
            ap = EditorialAuthorProfile.objects.filter(pk=ap_id).first()
            if not ap:
                raise CMSValidationError("Selected author profile does not exist.")
            revision.author_profile = ap
    if 'featured_asset_id' in data:
        asset_id = _parse_optional_pos_int(data['featured_asset_id'], 'featured_asset_id')
        if asset_id is None:
            revision.featured_asset = None
            revision.featured_asset_version = None
        else:
            asset = EditorialAsset.objects.select_related('current_version').filter(pk=asset_id).first()
            if not asset:
                raise CMSValidationError("Selected featured asset does not exist.")
            revision.featured_asset = asset
            if data.get('pin_current_asset_version') or revision.featured_asset_version_id is None:
                revision.featured_asset_version = asset.current_version
    if 'featured_image_url' in data and data['featured_image_url'] is not None:
        url = str(data['featured_image_url']).strip()
        if url and not is_safe_url(url, allow_relative=True):
            raise CMSValidationError("featured_image_url must be a valid http(s) or relative URL.")
        revision.featured_image_url = url[:500]

    valid_claim_ids = (
        set(revision.claims.values_list('id', flat=True)) if revision.pk else set()
    )

    if 'body_blocks' in data and data['body_blocks'] is not None:
        try:
            cleaned_blocks = validate_and_normalize_blocks(
                data['body_blocks'],
                strict=strict,
                valid_claim_ids=valid_claim_ids,
                existing_blocks=revision.body_blocks,
            )
            revision.body_blocks = cleaned_blocks
            if has_schema_v4_features(cleaned_blocks) or data.get('block_schema_version') == 4:
                revision.block_schema_version = 4
            elif has_schema_v3_features(cleaned_blocks) or data.get('block_schema_version') == 3:
                revision.block_schema_version = 3
            elif any(b.get('type') in V2_BLOCK_TYPES for b in cleaned_blocks):
                if revision.block_schema_version < 2 or data.get('block_schema_version') == 2:
                    revision.block_schema_version = 2
        except ValidationError as exc:
            raise CMSValidationError(str(exc)) from exc
    if 'block_schema_version' in data and data['block_schema_version'] in (1, 2, 3, 4):
        requested_ver = int(data['block_schema_version'])
        if (requested_ver >= 4 or not has_schema_v4_features(revision.body_blocks)) and (
            requested_ver >= 3 or not has_schema_v3_features(revision.body_blocks)
        ):
            revision.block_schema_version = requested_ver
    if 'language' in data and data['language'] is not None:
        revision.language = (str(data['language']).strip() or 'en')[:16]
    if 'target_states' in data and isinstance(data['target_states'], list):
        revision.target_states = [str(s).strip() for s in data['target_states'][:40] if str(s).strip()]
    if 'target_cities' in data and isinstance(data['target_cities'], list):
        revision.target_cities = [str(s).strip() for s in data['target_cities'][:60] if str(s).strip()]
    if 'focus_keyword' in data and data['focus_keyword'] is not None:
        revision.focus_keyword = str(data['focus_keyword']).strip()[:160]
    if 'related_keywords' in data and isinstance(data['related_keywords'], list):
        revision.related_keywords = [str(k).strip()[:100] for k in data['related_keywords'][:20] if str(k).strip()]
    if 'schema_types' in data and isinstance(data['schema_types'], list):
        revision.schema_types = [str(s).strip()[:40] for s in data['schema_types'][:8] if str(s).strip()]
    if 'faqs' in data and data['faqs'] is not None:
        try:
            revision.faqs = validate_and_normalize_faqs(
                data['faqs'],
                strict=strict,
                valid_claim_ids=valid_claim_ids,
            )
        except ValidationError as exc:
            raise CMSValidationError(str(exc)) from exc
    if data.get('auto_reading_time') or (
        ('body_blocks' in data or 'faqs' in data) and 'reading_time' not in data
    ):
        revision.reading_time = compute_reading_time(revision.body_blocks, revision.faqs)[:40]
    if 'related_guide_slugs' in data and data['related_guide_slugs'] is not None:
        if not isinstance(data['related_guide_slugs'], list):
            raise CMSValidationError("related_guide_slugs must be a list of slugs.")
        revision.related_guide_slugs = [
            slugify(str(s)) for s in data['related_guide_slugs'][:12] if slugify(str(s))
        ]
    if 'seo_title' in data and data['seo_title'] is not None:
        revision.seo_title = str(data['seo_title']).strip()[:160]
    if 'seo_description' in data and data['seo_description'] is not None:
        revision.seo_description = str(data['seo_description']).strip()[:320]
    if 'canonical_path' in data and data['canonical_path'] is not None:
        c_path = str(data['canonical_path']).strip()
        if c_path and not (c_path.startswith('/') or is_safe_url(c_path, allow_relative=True)):
            raise CMSValidationError("canonical_path must start with '/' or be a valid URL.")
        revision.canonical_path = c_path[:255]
    if 'noindex' in data and data['noindex'] is not None:
        revision.noindex = bool(data['noindex'])
    if 'og_title' in data and data['og_title'] is not None:
        revision.og_title = str(data['og_title']).strip()[:160]
    if 'og_description' in data and data['og_description'] is not None:
        revision.og_description = str(data['og_description']).strip()[:320]
    if 'og_image_asset_id' in data:
        og_asset_id = _parse_optional_pos_int(data['og_image_asset_id'], 'og_image_asset_id')
        if og_asset_id is None:
            revision.og_image_asset = None
        else:
            og_asset = EditorialAsset.objects.filter(pk=og_asset_id).first()
            if not og_asset:
                raise CMSValidationError("Selected OG image asset does not exist.")
            revision.og_image_asset = og_asset
    if 'ai_provenance' in data and data['ai_provenance'] is not None:
        if not isinstance(data['ai_provenance'], dict):
            raise CMSValidationError("ai_provenance must be an object.")
        revision.ai_provenance = data['ai_provenance']


def _sync_revision_m2m(revision: ArticleRevision, data: dict):
    if 'tag_ids' in data and data['tag_ids'] is not None:
        if not isinstance(data['tag_ids'], list):
            raise CMSValidationError("tag_ids must be an array.")
        tag_ids = [v for v in (_parse_optional_pos_int(x, 'tag_ids') for x in data['tag_ids']) if v]
        tags = list(ContentTag.objects.filter(id__in=tag_ids))
        canonical_tags = [t.resolve_canonical() for t in tags]
        revision.tags.set(canonical_tags)
    if 'related_college_ids' in data and data['related_college_ids'] is not None:
        if not isinstance(data['related_college_ids'], list):
            raise CMSValidationError("related_college_ids must be an array.")
        cids = [v for v in (_parse_optional_pos_int(x, 'related_college_ids') for x in data['related_college_ids']) if v]
        colleges = list(College.objects.filter(id__in=cids))
        revision.related_colleges.set(colleges)
    if 'related_course_ids' in data and data['related_course_ids'] is not None:
        if not isinstance(data['related_course_ids'], list):
            raise CMSValidationError("related_course_ids must be an array.")
        course_ids = [v for v in (_parse_optional_pos_int(x, 'related_course_ids') for x in data['related_course_ids']) if v]
        courses = list(Course.objects.filter(id__in=course_ids))
        revision.related_courses.set(courses)


@transaction.atomic
def create_article(*, actor, data: dict) -> EditorialArticle:
    if not isinstance(data, dict):
        raise CMSValidationError("Request payload must be a JSON object.")
    title = (data.get('title') or '').strip()
    if not title:
        raise CMSValidationError("Article title is required.")

    raw_slug = data.get('slug') or data.get('proposed_slug') or title
    clean_slug = _validate_slug_available(raw_slug)

    content_type = data.get('content_type', 'guide')
    valid_types = {choice[0] for choice in EditorialArticle.CONTENT_TYPE_CHOICES}
    if content_type not in valid_types:
        raise CMSValidationError(f"Invalid content_type '{content_type}'.")

    cat = None
    cat_id = _parse_optional_pos_int(data.get('category_id'), 'category_id')
    if cat_id is not None:
        cat = ContentCategory.objects.filter(pk=cat_id).first()
        if not cat:
            raise CMSValidationError("Selected category does not exist.")

    due_date = _parse_optional_date(data.get('due_date'), 'due_date')

    article = EditorialArticle.objects.create(
        slug=clean_slug,
        content_type=content_type,
        status='DRAFT',
        owner=actor,
        category=cat,
        target_states=data.get('target_states') if isinstance(data.get('target_states'), list) else [],
        is_featured=bool(data.get('is_featured', False)),
        is_popular=bool(data.get('is_popular', False)),
        noindex=bool(data.get('noindex', False)),
        brief_notes=(data.get('brief_notes') or '').strip(),
        due_date=due_date,
    )

    revision = ArticleRevision(
        article=article,
        revision_number=1,
        draft_version=1,
        is_frozen=False,
        workflow_status='DRAFT',
        proposed_slug=clean_slug,
        title=title[:260],
        description=(data.get('description') or '').strip(),
        reading_time=(data.get('reading_time') or '5 min read')[:40],
        category=cat,
        edited_by_user_ids=[actor.id] if (actor and getattr(actor, 'id', None)) else [],
        created_by=actor,
    )
    _apply_revision_fields(revision, data, strict=False)
    revision.save()
    _sync_revision_m2m(revision, data)

    if 'tag_ids' in data and data['tag_ids'] is not None:
        article.tags.set(revision.tags.all())

    article.working_revision = revision
    article.save(update_fields=['working_revision', 'updated_at'])

    record_audit_log(
        action='create_article',
        actor=actor,
        article=article,
        revision=revision,
        metadata={'slug': clean_slug, 'revision_number': 1},
    )
    return article


def _remap_cite_claim_ids(blocks: list, faqs: list, claim_id_map: dict[int, int]) -> tuple[list, list]:
    """Preserve block inline citation links safely when cloning claims to a new revision."""
    if not claim_id_map:
        return blocks, faqs

    def _remap_runs(runs):
        out = []
        for r in runs or []:
            if not isinstance(r, dict):
                out.append(r)
                continue
            marks = r.get('marks')
            if not marks:
                out.append(r)
                continue
            new_marks = []
            for m in marks:
                if isinstance(m, dict) and m.get('type') == 'cite':
                    attrs = dict(m.get('attrs') or {})
                    old_cid = attrs.get('claim_id')
                    if old_cid in claim_id_map:
                        attrs['claim_id'] = claim_id_map[old_cid]
                        new_marks.append({'type': 'cite', 'attrs': attrs})
                    else:
                        new_marks.append(m)
                else:
                    new_marks.append(m)
            nr = dict(r)
            nr['marks'] = new_marks
            out.append(nr)
        return out

    def _remap_nodes(nodes):
        out = []
        for n in nodes or []:
            if not isinstance(n, dict):
                out.append(n)
                continue
            nn = dict(n)
            if nn.get('runs'):
                nn['runs'] = _remap_runs(nn['runs'])
            if nn.get('children'):
                nn['children'] = _remap_nodes(nn['children'])
            out.append(nn)
        return out

    new_blocks = []
    for blk in copy.deepcopy(blocks or []):
        if isinstance(blk, dict):
            if blk.get('runs'):
                blk['runs'] = _remap_runs(blk['runs'])
            if blk.get('nodes'):
                blk['nodes'] = _remap_nodes(blk['nodes'])
            if blk.get('type') == 'source_reference' and blk.get('claim_id') in claim_id_map:
                blk['claim_id'] = claim_id_map[blk['claim_id']]
            if blk.get('item_runs'):
                blk['item_runs'] = [_remap_runs(ir) for ir in blk['item_runs']]
            if blk.get('header_runs'):
                blk['header_runs'] = [_remap_runs(hr) for hr in blk['header_runs']]
            if blk.get('row_runs'):
                blk['row_runs'] = [[_remap_runs(cr) for cr in row] for row in blk['row_runs']]
            if blk.get('type') == 'faq' and blk.get('items'):
                for item in blk['items']:
                    if isinstance(item, dict) and item.get('answer_runs'):
                        item['answer_runs'] = _remap_runs(item['answer_runs'])
        new_blocks.append(blk)

    new_faqs = []
    for faq in copy.deepcopy(faqs or []):
        if isinstance(faq, dict) and faq.get('answer_runs'):
            faq['answer_runs'] = _remap_runs(faq['answer_runs'])
        new_faqs.append(faq)
    return new_blocks, new_faqs


def _clone_revision_content(
    *,
    article: EditorialArticle,
    source_rev: ArticleRevision,
    actor,
    next_rev_num: int,
    carry_review_note: str = '',
) -> ArticleRevision:
    new_rev = ArticleRevision.objects.create(
        article=article,
        revision_number=next_rev_num,
        base_revision=source_rev,
        draft_version=1,
        is_frozen=False,
        workflow_status='DRAFT',
        proposed_slug=source_rev.proposed_slug,
        title=source_rev.title,
        description=source_rev.description,
        reading_time=source_rev.reading_time,
        category=source_rev.category,
        author_profile=source_rev.author_profile,
        featured_asset=source_rev.featured_asset,
        featured_asset_version=source_rev.featured_asset_version,
        featured_image_url=source_rev.featured_image_url,
        block_schema_version=source_rev.block_schema_version,
        body_blocks=copy.deepcopy(list(source_rev.body_blocks or [])),
        faqs=copy.deepcopy(list(source_rev.faqs or [])),
        language=source_rev.language,
        target_states=list(source_rev.target_states or []),
        target_cities=list(source_rev.target_cities or []),
        focus_keyword=source_rev.focus_keyword,
        related_keywords=list(source_rev.related_keywords or []),
        schema_types=list(source_rev.schema_types or []),
        related_guide_slugs=list(source_rev.related_guide_slugs or []),
        seo_title=source_rev.seo_title,
        seo_description=source_rev.seo_description,
        canonical_path=source_rev.canonical_path,
        noindex=source_rev.noindex,
        og_title=source_rev.og_title,
        og_description=source_rev.og_description,
        og_image_asset=source_rev.og_image_asset,
        ai_provenance=dict(source_rev.ai_provenance or {}),
        created_by=actor,
        review_decision_note=carry_review_note,
    )
    new_rev.tags.set(source_rev.tags.all())
    new_rev.related_colleges.set(source_rev.related_colleges.all())
    new_rev.related_courses.set(source_rev.related_courses.all())

    claim_id_map = {}
    for claim in source_rev.claims.all():
        cloned_claim = ClaimEvidence.objects.create(
            revision=new_rev,
            claim_key=claim.claim_key,
            claim_category=claim.claim_category,
            claim_statement=claim.claim_statement,
            source_url=claim.source_url,
            source_type=claim.source_type,
            source_publisher=claim.source_publisher,
            accessed_at=claim.accessed_at,
            supporting_asset=claim.supporting_asset,
            applicable_year=claim.applicable_year,
            scope_note=claim.scope_note,
            status='pending' if claim.status == 'rejected' else claim.status,
            verified_by=None if claim.status == 'rejected' else claim.verified_by,
            verified_at=None if claim.status == 'rejected' else claim.verified_at,
            verification_note='' if claim.status == 'rejected' else claim.verification_note,
        )
        claim_id_map[claim.id] = cloned_claim.id

    for snap in source_rev.educational_snapshots.all():
        EducationalDataSnapshot.objects.create(
            article=article,
            revision=new_rev,
            block_id=snap.block_id,
            entity_type=snap.entity_type,
            entity_id=snap.entity_id,
            snapshot_payload=copy.deepcopy(snap.snapshot_payload or {}),
            source_updated_at=snap.source_updated_at,
            captured_by=actor,
            is_stale=snap.is_stale,
            stale_detected_at=snap.stale_detected_at,
            stale_reason=snap.stale_reason,
        )

    if claim_id_map:
        remapped_blocks, remapped_faqs = _remap_cite_claim_ids(
            new_rev.body_blocks, new_rev.faqs, claim_id_map
        )
        new_rev.body_blocks = remapped_blocks
        new_rev.faqs = remapped_faqs
        new_rev.save(update_fields=['body_blocks', 'faqs'])

    return new_rev


@transaction.atomic
def create_working_revision(article_id: int, actor, base_revision_id: int | None = None) -> ArticleRevision:
    article = EditorialArticle.objects.select_for_update().filter(pk=article_id).first()
    if not article:
        raise CMSValidationError("Article not found.")

    if article.working_revision and not article.working_revision.is_frozen:
        return article.working_revision

    source_rev = None
    if base_revision_id:
        source_rev = article.revisions.filter(pk=base_revision_id).first()
    if not source_rev:
        source_rev = article.working_revision or article.published_revision or article.revisions.first()
    if not source_rev:
        raise CMSStateError("Article has no source revision to branch from.")

    max_num = article.revisions.aggregate(m=Max('revision_number'))['m'] or 0
    new_rev = _clone_revision_content(
        article=article,
        source_rev=source_rev,
        actor=actor,
        next_rev_num=max_num + 1,
    )

    article.working_revision = new_rev
    if article.status not in ('PUBLISHED', 'SCHEDULED', 'ARCHIVED'):
        article.status = 'DRAFT'
    article.save(update_fields=['working_revision', 'status', 'updated_at'])

    record_audit_log(
        action='create_working_revision',
        actor=actor,
        article=article,
        revision=new_rev,
        metadata={'from_revision': source_rev.revision_number, 'to_revision': new_rev.revision_number},
    )
    return new_rev


@transaction.atomic
def save_draft_revision(
    *,
    article_id: int,
    revision_id: int,
    actor,
    data: dict,
    expected_draft_version: int | None = None,
) -> ArticleRevision:
    revision = (
        ArticleRevision.objects.select_for_update()
        .select_related('article')
        .filter(pk=revision_id, article_id=article_id)
        .first()
    )
    if not revision:
        raise CMSValidationError("Revision not found.")

    if revision.is_frozen or revision.workflow_status in ('IN_REVIEW', 'APPROVED', 'REJECTED', 'SUPERSEDED'):
        raise CMSStateError(
            "This revision is frozen and cannot be modified directly. Start a new working draft instead.",
            details={'revision_number': revision.revision_number, 'workflow_status': revision.workflow_status},
        )

    if expected_draft_version is not None and int(expected_draft_version) != revision.draft_version:
        raise CMSConflictError(
            f"Draft conflict: server is at draft version {revision.draft_version}, "
            f"but your editor sent {expected_draft_version}.",
            details={
                'server_draft_version': revision.draft_version,
                'client_draft_version': int(expected_draft_version),
                'revision_id': revision.id,
                'revision_number': revision.revision_number,
                'updated_at': revision.updated_at.isoformat(),
                'title': revision.title,
                'proposed_slug': revision.proposed_slug,
                'description': revision.description,
                'body_blocks': revision.body_blocks,
                'faqs': revision.faqs,
            },
        )

    _apply_revision_fields(revision, data, strict=False)
    if actor and getattr(actor, 'id', None):
        editors = list(revision.edited_by_user_ids or [])
        if actor.id not in editors:
            editors.append(actor.id)
            revision.edited_by_user_ids = editors
    revision.draft_version += 1
    revision.save()
    _sync_revision_m2m(revision, data)
    if 'body_blocks' in data:
        capture_educational_snapshots_for_revision(revision, actor=actor)

    article = revision.article
    if article.working_revision_id != revision.id:
        article.working_revision = revision
        article.save(update_fields=['working_revision', 'updated_at'])

    return revision


def evaluate_revision_checklist(revision: ArticleRevision) -> dict:
    """Authoritative backend editorial readiness evaluation (single source of truth for UI + workflow)."""
    items = []
    word_count = compute_body_word_count(revision.body_blocks, revision.faqs)
    blocks = list(revision.body_blocks or [])
    claims = list(revision.claims.all()) if revision.pk else []
    valid_claim_ids = {c.id for c in claims}

    has_title = bool((revision.title or '').strip())
    items.append({
        'key': 'title',
        'label': 'Article title present',
        'severity': 'blocker',
        'passed': has_title,
        'message': '' if has_title else 'Add an article title before submitting for review.',
        'target_tab': 'canvas',
    })

    has_desc = bool((revision.description or '').strip())
    items.append({
        'key': 'description',
        'label': 'Summary description present',
        'severity': 'blocker',
        'passed': has_desc,
        'message': '' if has_desc else 'Add a brief summary / subtitle before submitting for review.',
        'target_tab': 'canvas',
    })

    slug_ok = True
    slug_msg = ''
    try:
        _validate_slug_available(revision.proposed_slug, article=revision.article)
    except CMSError as exc:
        slug_ok = False
        slug_msg = exc.message
    items.append({
        'key': 'slug',
        'label': 'Valid unique URL slug',
        'severity': 'blocker',
        'passed': slug_ok,
        'message': slug_msg,
        'target_tab': 'canvas',
    })

    blocks_ok = bool(blocks)
    blocks_msg = '' if blocks_ok else 'Add at least one content block before review.'
    if blocks_ok:
        try:
            validate_and_normalize_blocks(
                blocks,
                strict=True,
                valid_claim_ids=valid_claim_ids,
                existing_blocks=blocks,
            )
            validate_and_normalize_faqs(
                revision.faqs or [],
                strict=True,
                valid_claim_ids=valid_claim_ids,
            )
        except ValidationError as exc:
            blocks_ok = False
            blocks_msg = '; '.join(exc.messages) if hasattr(exc, 'messages') else str(exc)
    items.append({
        'key': 'blocks_complete',
        'label': 'All blocks & image alt texts valid',
        'severity': 'blocker',
        'passed': blocks_ok,
        'message': blocks_msg,
        'target_tab': 'canvas',
    })

    asset_ok = True
    asset_msg = ''
    asset_pub_ok = True
    asset_pub_msg = ''
    if revision.featured_asset:
        if not (revision.featured_asset.alt_text or '').strip():
            asset_ok = False
            asset_msg = 'Featured asset must include alt text before submission.'
        elif not revision.featured_asset.is_rights_valid():
            asset_ok = False
            asset_msg = 'Featured asset usage rights have expired or been archived.'
        ready_pub, pub_msg = revision.featured_asset.is_ready_for_publish()
        if not ready_pub:
            asset_pub_ok = False
            asset_pub_msg = pub_msg
    items.append({
        'key': 'featured_asset',
        'label': 'Featured media alt text & rights',
        'severity': 'blocker',
        'passed': asset_ok,
        'message': asset_msg,
        'target_tab': 'details',
    })

    unverified_count = sum(1 for c in claims if c.status != 'verified')
    items.append({
        'key': 'claims_verified',
        'label': 'All fact claims verified (required to approve/publish)',
        'severity': 'publish_blocker' if claims else 'info',
        'passed': unverified_count == 0,
        'message': (
            f"{unverified_count} claim citation(s) awaiting fact verification."
            if unverified_count else ('No pending claims.' if not claims else f"All {len(claims)} claim(s) verified.")
        ),
        'target_tab': 'sources',
    })

    if not asset_pub_ok:
        items.append({
            'key': 'featured_asset_cleared',
            'label': 'Featured asset cleared for publication',
            'severity': 'publish_blocker',
            'passed': False,
            'message': asset_pub_msg,
            'target_tab': 'details',
        })

    items.append({
        'key': 'category',
        'label': 'Primary category assigned',
        'severity': 'warning',
        'passed': bool(revision.category_id),
        'message': '' if revision.category_id else 'Assign a category in Article Details for clean taxonomy.',
        'target_tab': 'details',
    })

    has_headings = any(b.get('type') in ('section_heading', 'heading') for b in blocks if isinstance(b, dict))
    items.append({
        'key': 'structure_headings',
        'label': 'Section headings (H2/H3) for navigation',
        'severity': 'info',
        'passed': has_headings,
        'message': '' if has_headings else 'Add H2/H3 headings to enable Table of Contents navigation.',
        'target_tab': 'canvas',
    })

    seo_ok = bool((revision.seo_title or revision.title or '').strip()) and bool((revision.seo_description or revision.description or '').strip())
    items.append({
        'key': 'seo_meta',
        'label': 'SEO title & meta description (informational)',
        'severity': 'info',
        'passed': seo_ok,
        'message': '' if seo_ok else 'Customize SEO title & description in SEO tab if desired.',
        'target_tab': 'seo',
    })

    review_ready = all(it['passed'] for it in items if it['severity'] == 'blocker')
    publish_ready = review_ready and all(it['passed'] for it in items if it['severity'] == 'publish_blocker')

    return {
        'review_ready': review_ready,
        'publish_ready': publish_ready,
        'word_count': word_count,
        'block_count': len(blocks),
        'reading_time': compute_reading_time(blocks, revision.faqs),
        'items': items,
    }


def _validate_revision_ready_for_review(revision: ArticleRevision):
    if not (revision.title or '').strip():
        raise CMSValidationError("Title is required before submitting for review.")
    if not (revision.description or '').strip():
        raise CMSValidationError("Summary description is required before submitting for review.")
    if not revision.body_blocks:
        raise CMSValidationError("Article must contain at least one body block before review.")

    valid_claim_ids = set(revision.claims.values_list('id', flat=True)) if revision.pk else set()
    try:
        validate_and_normalize_blocks(
            revision.body_blocks,
            strict=True,
            valid_claim_ids=valid_claim_ids,
            existing_blocks=revision.body_blocks,
        )
        validate_and_normalize_faqs(
            revision.faqs,
            strict=True,
            valid_claim_ids=valid_claim_ids,
        )
    except ValidationError as exc:
        raise CMSValidationError(str(exc)) from exc

    _validate_slug_available(revision.proposed_slug, article=revision.article)

    if revision.featured_asset:
        if not (revision.featured_asset.alt_text or '').strip():
            raise CMSValidationError("Featured asset must include alt text before submission.")
        if not revision.featured_asset.is_rights_valid():
            raise CMSValidationError("Featured asset usage rights are expired or archived.")


def _validate_revision_ready_for_approval_or_publish(revision: ArticleRevision):
    _validate_revision_ready_for_review(revision)

    claims = list(revision.claims.all())
    unverified = [c for c in claims if c.status != 'verified']
    if unverified:
        raise CMSValidationError(
            f"{len(unverified)} claim citation(s) are not verified. Every consequential claim must be verified first.",
            details={'unverified_claim_ids': [c.id for c in unverified]},
        )

    if revision.featured_asset:
        ok, err_msg = revision.featured_asset.is_ready_for_publish()
        if not ok:
            raise CMSValidationError(err_msg)


@transaction.atomic
def submit_revision_for_review(*, article_id: int, revision_id: int, actor, note: str = '') -> ArticleRevision:
    article = EditorialArticle.objects.select_for_update().filter(pk=article_id).first()
    revision = ArticleRevision.objects.select_for_update().filter(pk=revision_id, article=article).first()
    if not article or not revision:
        raise CMSValidationError("Article or revision not found.")

    if revision.is_frozen or revision.workflow_status != 'DRAFT':
        raise CMSStateError("Only an active DRAFT revision can be submitted for review.")

    _validate_revision_ready_for_review(revision)

    # Pin immutable AssetFileVersion IDs on freeze so future non-destructive media replacements
    # never alter submitted/published snapshots silently.
    if revision.featured_asset and revision.featured_asset.current_version_id and not revision.featured_asset_version_id:
        revision.featured_asset_version_id = revision.featured_asset.current_version_id

    blocks = list(revision.body_blocks or [])
    referenced_asset_ids = set()
    for blk in blocks:
        if blk.get('type') == 'image' and blk.get('asset_id'):
            referenced_asset_ids.add(blk['asset_id'])
        elif blk.get('type') == 'image_gallery':
            for it in blk.get('items') or []:
                if it.get('asset_id'):
                    referenced_asset_ids.add(it['asset_id'])
    if referenced_asset_ids:
        cur_ver_map = dict(
            EditorialAsset.objects.filter(id__in=referenced_asset_ids).values_list('id', 'current_version_id')
        )
        for blk in blocks:
            if blk.get('type') == 'image' and blk.get('asset_id') and not blk.get('asset_version_id'):
                ver_id = cur_ver_map.get(blk['asset_id'])
                if ver_id:
                    blk['asset_version_id'] = ver_id
            elif blk.get('type') == 'image_gallery':
                for it in blk.get('items') or []:
                    if it.get('asset_id') and not it.get('asset_version_id'):
                        ver_id = cur_ver_map.get(it['asset_id'])
                        if ver_id:
                            it['asset_version_id'] = ver_id
        revision.body_blocks = blocks

    now = timezone.now()
    revision.is_frozen = True
    revision.workflow_status = 'IN_REVIEW'
    revision.submitted_by = actor
    revision.submitted_at = now
    revision.save(
        update_fields=[
            'featured_asset_version',
            'body_blocks',
            'is_frozen',
            'workflow_status',
            'submitted_by',
            'submitted_at',
            'updated_at',
        ]
    )

    if article.status in ('DRAFT', 'CHANGES_REQUESTED'):
        article.status = 'IN_REVIEW'
        article.save(update_fields=['status', 'updated_at'])

    record_audit_log(
        action='submit_review',
        actor=actor,
        article=article,
        revision=revision,
        reason=note,
        metadata={'revision_number': revision.revision_number, 'proposed_slug': revision.proposed_slug},
    )
    return revision


@transaction.atomic
def request_revision_changes(
    *,
    article_id: int,
    revision_id: int,
    reviewer,
    note: str,
    override_reason: str = '',
) -> tuple[ArticleRevision, ArticleRevision]:
    clean_note = (note or '').strip()
    if not clean_note:
        raise CMSValidationError("A reviewer feedback note is required when requesting changes.")

    article = EditorialArticle.objects.select_for_update().filter(pk=article_id).first()
    revision = ArticleRevision.objects.select_for_update().filter(pk=revision_id, article=article).first()
    if not article or not revision:
        raise CMSValidationError("Article or revision not found.")

    if revision.workflow_status != 'IN_REVIEW':
        raise CMSStateError("Only revisions in IN_REVIEW can be returned for changes.")

    is_override = _ensure_reviewer_separation(
        revision, reviewer, override_reason=override_reason, action_label='request changes on'
    )

    now = timezone.now()
    revision.workflow_status = 'CHANGES_REQUESTED'
    revision.reviewed_by = reviewer
    revision.reviewed_at = now
    revision.review_decision_note = clean_note
    revision.save(update_fields=['workflow_status', 'reviewed_by', 'reviewed_at', 'review_decision_note', 'updated_at'])

    # Preserve rejected snapshot in history and create a fresh editable working draft
    max_num = article.revisions.aggregate(m=Max('revision_number'))['m'] or revision.revision_number
    next_draft = _clone_revision_content(
        article=article,
        source_rev=revision,
        actor=revision.created_by or reviewer,
        next_rev_num=max_num + 1,
        carry_review_note=clean_note,
    )
    article.working_revision = next_draft
    if article.status not in ('PUBLISHED', 'SCHEDULED', 'ARCHIVED'):
        article.status = 'CHANGES_REQUESTED'
    article.save(update_fields=['working_revision', 'status', 'updated_at'])

    record_audit_log(
        action='request_changes',
        actor=reviewer,
        article=article,
        revision=revision,
        reason=clean_note,
        metadata={
            'revision_number': revision.revision_number,
            'next_draft_revision': next_draft.revision_number,
            'override_reason': override_reason.strip() if override_reason else '',
            'super_admin_override': bool(is_override),
            'severity': 'CRITICAL' if is_override else 'INFO',
        },
    )
    if is_override:
        notify_other_super_admins(
            acting_user=reviewer,
            title=f"Emergency Super Admin Review Override on {article.slug}",
            body=(
                f"{reviewer.username} returned self-authored revision v{revision.revision_number} "
                f"of '{article.slug}'. Reason: {(override_reason or clean_note).strip()}"
            ),
            link_path=f"/studio/articles/{article.id}/edit",
            metadata={'article_id': article.id, 'revision_id': revision.id, 'action': 'request_changes_override'},
        )
    return revision, next_draft


@transaction.atomic
def approve_revision(
    *,
    article_id: int,
    revision_id: int,
    reviewer,
    note: str = '',
    override_reason: str = '',
) -> ArticleRevision:
    article = EditorialArticle.objects.select_for_update().filter(pk=article_id).first()
    revision = ArticleRevision.objects.select_for_update().filter(pk=revision_id, article=article).first()
    if not article or not revision:
        raise CMSValidationError("Article or revision not found.")

    if revision.workflow_status != 'IN_REVIEW':
        raise CMSStateError("Only revisions in IN_REVIEW can be approved.")

    is_override = _ensure_reviewer_separation(
        revision, reviewer, override_reason=override_reason, action_label='approve'
    )
    _validate_revision_ready_for_approval_or_publish(revision)

    now = timezone.now()
    revision.workflow_status = 'APPROVED'
    revision.reviewed_by = reviewer
    revision.reviewed_at = now
    if note:
        revision.review_decision_note = note.strip()
    revision.save(
        update_fields=['workflow_status', 'reviewed_by', 'reviewed_at', 'review_decision_note', 'updated_at']
    )

    if article.status not in ('PUBLISHED', 'SCHEDULED', 'ARCHIVED'):
        article.status = 'APPROVED'
        article.save(update_fields=['status', 'updated_at'])

    record_audit_log(
        action='approve_revision',
        actor=reviewer,
        article=article,
        revision=revision,
        reason=override_reason.strip() if is_override else note,
        metadata={
            'revision_number': revision.revision_number,
            'override_reason': override_reason.strip() if override_reason else '',
            'super_admin_override': bool(is_override),
            'severity': 'CRITICAL' if is_override else 'INFO',
        },
    )
    if is_override:
        notify_other_super_admins(
            acting_user=reviewer,
            title=f"Emergency Super Admin Approval Override on {article.slug}",
            body=(
                f"{reviewer.username} self-approved revision v{revision.revision_number} "
                f"of '{article.slug}'. Reason: {override_reason.strip()}"
            ),
            link_path=f"/studio/articles/{article.id}/edit",
            metadata={'article_id': article.id, 'revision_id': revision.id, 'action': 'approve_override'},
        )
    capture_educational_snapshots_for_revision(revision, actor=reviewer)
    return revision


@transaction.atomic
def publish_article_revision(
    *,
    article_id: int,
    revision_id: int,
    publisher,
    expected_published_revision_id: int | None = None,
    action_id: str | None = None,
    reason: str = '',
    override_reason: str = '',
) -> EditorialArticle:
    if action_id:
        existing_log = (
            EditorialAuditLog.objects.filter(
                article_id=article_id,
                action='publish_revision',
                metadata__action_id=action_id,
            )
            .select_related('article')
            .first()
        )
        if existing_log and existing_log.article:
            return existing_log.article

    article = EditorialArticle.objects.select_for_update().filter(pk=article_id).first()
    revision = ArticleRevision.objects.select_for_update().filter(pk=revision_id, article=article).first()
    if not article or not revision:
        raise CMSValidationError("Article or revision not found.")

    if (
        expected_published_revision_id is not None
        and article.published_revision_id != int(expected_published_revision_id)
    ):
        raise CMSConflictError(
            "Published pointer changed concurrently before your publish request executed.",
            details={'current_published_revision_id': article.published_revision_id},
        )

    is_override = False
    if publisher is not None:
        is_override = _ensure_reviewer_separation(
            revision,
            publisher,
            override_reason=override_reason or reason,
            action_label='publish',
        )

    if revision.workflow_status != 'APPROVED':
        raise CMSStateError("Only an APPROVED revision can be published.")

    _validate_revision_ready_for_approval_or_publish(revision)

    old_slug = article.slug
    new_slug = _validate_slug_available(revision.proposed_slug, article=article)
    affected_slugs = [old_slug, new_slug]

    if new_slug != old_slug:
        SlugRedirect.objects.update_or_create(old_slug=old_slug, defaults={'article': article})
        SlugRedirect.objects.filter(article=article, old_slug=new_slug).delete()
        article.slug = new_slug

    now = timezone.now()
    prev_rev_id = article.published_revision_id
    article.published_revision = revision
    article.status = 'PUBLISHED'
    article.published_at = now
    if not article.first_published_at:
        article.first_published_at = now
    article.scheduled_publish_at = None
    article.noindex = revision.noindex
    article.unpublish_reason = ''
    if revision.category_id is not None:
        article.category = revision.category
    article.save()
    article.tags.set(revision.tags.all())

    record_audit_log(
        action='publish_revision',
        actor=publisher,
        article=article,
        revision=revision,
        reason=override_reason.strip() if is_override else reason,
        metadata={
            'action_id': action_id or '',
            'from_revision_id': prev_rev_id,
            'to_revision_id': revision.id,
            'to_revision_number': revision.revision_number,
            'old_slug': old_slug,
            'new_slug': new_slug,
            'super_admin_override': bool(is_override),
            'severity': 'CRITICAL' if is_override else 'INFO',
        },
    )
    if is_override and publisher is not None:
        notify_other_super_admins(
            acting_user=publisher,
            title=f"Emergency Super Admin Publish Override on {article.slug}",
            body=(
                f"{publisher.username} published self-authored/edited revision v{revision.revision_number} "
                f"of '{article.slug}'. Reason: {(override_reason or reason).strip()}"
            ),
            link_path=f"/studio/articles/{article.id}/edit",
            metadata={'article_id': article.id, 'revision_id': revision.id, 'action': 'publish_override'},
        )

    from .webhooks import queue_webhooks_for_event
    wh_ids = queue_webhooks_for_event(
        'article.published',
        f"article.published:art:{article.id}:rev:{revision.id}",
        {
            'article_id': article.id,
            'slug': article.slug,
            'revision_id': revision.id,
            'revision_number': revision.revision_number,
        },
    )
    _schedule_post_commit_delivery(affected_slugs, 'publish', webhook_outbox_ids=wh_ids)
    return article


@transaction.atomic
def schedule_article_publish(
    *,
    article_id: int,
    revision_id: int,
    publisher,
    publish_at,
    timezone_name: str = 'Asia/Kolkata',
) -> EditorialArticle:
    try:
        ZoneInfo(timezone_name or 'Asia/Kolkata')
    except ZoneInfoNotFoundError as exc:
        raise CMSValidationError(f"Unknown timezone '{timezone_name}'.") from exc

    if timezone.is_naive(publish_at):
        publish_at = timezone.make_aware(publish_at, ZoneInfo(timezone_name or 'Asia/Kolkata'))
    publish_at_utc = publish_at.astimezone(ZoneInfo('UTC'))

    if publish_at_utc <= timezone.now():
        raise CMSValidationError("Scheduled publication time must be in the future.")

    article = EditorialArticle.objects.select_for_update().filter(pk=article_id).first()
    revision = ArticleRevision.objects.select_for_update().filter(pk=revision_id, article=article).first()
    if not article or not revision:
        raise CMSValidationError("Article or revision not found.")

    if revision.workflow_status != 'APPROVED':
        raise CMSStateError("Only an APPROVED revision can be scheduled.")

    _validate_revision_ready_for_approval_or_publish(revision)

    article.working_revision = revision
    article.scheduled_publish_at = publish_at_utc
    article.scheduled_timezone = timezone_name or 'Asia/Kolkata'
    if article.status != 'PUBLISHED':
        article.status = 'SCHEDULED'
    article.save(update_fields=['working_revision', 'scheduled_publish_at', 'scheduled_timezone', 'status', 'updated_at'])

    record_audit_log(
        action='schedule_publish',
        actor=publisher,
        article=article,
        revision=revision,
        metadata={
            'revision_number': revision.revision_number,
            'scheduled_publish_at': publish_at_utc.isoformat(),
            'timezone': article.scheduled_timezone,
        },
    )
    return article


@transaction.atomic
def cancel_scheduled_publish(*, article_id: int, publisher, reason: str = '') -> EditorialArticle:
    article = EditorialArticle.objects.select_for_update().filter(pk=article_id).first()
    if not article:
        raise CMSValidationError("Article not found.")
    if not article.scheduled_publish_at and article.status != 'SCHEDULED':
        raise CMSStateError("Article does not have a pending scheduled publication.")

    article.scheduled_publish_at = None
    if article.published_revision_id:
        article.status = 'PUBLISHED'
    elif article.working_revision and article.working_revision.workflow_status == 'APPROVED':
        article.status = 'APPROVED'
    else:
        article.status = 'DRAFT'
    article.save(update_fields=['scheduled_publish_at', 'status', 'updated_at'])

    record_audit_log(
        action='cancel_schedule',
        actor=publisher,
        article=article,
        revision=article.working_revision,
        reason=reason,
    )
    return article


@transaction.atomic
def rollback_article_revision(
    *,
    article_id: int,
    target_revision_id: int,
    publisher,
    reason: str,
) -> EditorialArticle:
    clean_reason = (reason or '').strip()
    if not clean_reason:
        raise CMSValidationError("A rollback reason is required for auditability.")

    article = EditorialArticle.objects.select_for_update().filter(pk=article_id).first()
    target_rev = ArticleRevision.objects.select_for_update().filter(pk=target_revision_id, article=article).first()
    if not article or not target_rev:
        raise CMSValidationError("Article or target revision not found.")

    if target_rev.workflow_status != 'APPROVED':
        raise CMSStateError("Rollback target must be a previously APPROVED revision.")

    if article.published_revision_id == target_rev.id and article.status == 'PUBLISHED':
        raise CMSStateError("Target revision is already live.")

    if target_rev.featured_asset:
        ok, err_msg = target_rev.featured_asset.is_ready_for_publish()
        if not ok:
            raise CMSValidationError(err_msg)

    prev_rev_id = article.published_revision_id
    # Per Section 7.8 / 8.1: content rollback restores content while preserving current public slug & redirects
    article.published_revision = target_rev
    article.status = 'PUBLISHED'
    article.noindex = target_rev.noindex
    article.unpublish_reason = ''
    if target_rev.category_id is not None:
        article.category = target_rev.category
    article.save(update_fields=['published_revision', 'status', 'noindex', 'unpublish_reason', 'category', 'updated_at'])
    article.tags.set(target_rev.tags.all())

    record_audit_log(
        action='rollback_revision',
        actor=publisher,
        article=article,
        revision=target_rev,
        reason=clean_reason,
        metadata={
            'from_revision_id': prev_rev_id,
            'to_revision_id': target_rev.id,
            'to_revision_number': target_rev.revision_number,
            'preserved_slug': article.slug,
        },
    )
    _schedule_post_commit_delivery([article.slug], 'rollback')
    return article


@transaction.atomic
def archive_article(*, article_id: int, publisher, reason: str) -> EditorialArticle:
    clean_reason = (reason or '').strip()
    if not clean_reason:
        raise CMSValidationError("A withdrawal/archive reason is required.")

    article = EditorialArticle.objects.select_for_update().filter(pk=article_id).first()
    if not article:
        raise CMSValidationError("Article not found.")

    article.status = 'ARCHIVED'
    article.scheduled_publish_at = None
    article.unpublish_reason = clean_reason
    article.save(update_fields=['status', 'scheduled_publish_at', 'unpublish_reason', 'updated_at'])

    record_audit_log(
        action='archive_article',
        actor=publisher,
        article=article,
        revision=article.published_revision,
        reason=clean_reason,
    )
    _schedule_post_commit_delivery([article.slug], 'archive')
    return article


@transaction.atomic
def reopen_archived_article(*, article_id: int, actor, reason: str = '') -> EditorialArticle:
    article = EditorialArticle.objects.select_for_update().filter(pk=article_id).first()
    if not article:
        raise CMSValidationError("Article not found.")
    if article.status != 'ARCHIVED':
        raise CMSStateError("Only archived articles can be reopened.")

    article.status = 'DRAFT'
    article.unpublish_reason = ''
    article.save(update_fields=['status', 'unpublish_reason', 'updated_at'])

    if not article.working_revision or article.working_revision.is_frozen:
        source_rev = article.working_revision or article.published_revision or article.revisions.first()
        if source_rev:
            max_num = article.revisions.aggregate(m=Max('revision_number'))['m'] or 0
            new_rev = _clone_revision_content(
                article=article,
                source_rev=source_rev,
                actor=actor,
                next_rev_num=max_num + 1,
            )
            article.working_revision = new_rev
            article.save(update_fields=['working_revision', 'updated_at'])

    record_audit_log(
        action='reopen_article',
        actor=actor,
        article=article,
        revision=article.working_revision,
        reason=reason,
    )
    return article


@transaction.atomic
def verify_claim_evidence(
    *,
    claim_id: int,
    reviewer,
    decision: str,
    note: str = '',
) -> ClaimEvidence:
    if decision not in ('verified', 'rejected', 'needs_update'):
        raise CMSValidationError("Decision must be 'verified', 'rejected', or 'needs_update'.")

    claim = ClaimEvidence.objects.select_for_update().select_related('revision__article').filter(pk=claim_id).first()
    if not claim:
        raise CMSValidationError("Claim citation not found.")

    if claim.revision.workflow_status not in ('DRAFT', 'IN_REVIEW', 'CHANGES_REQUESTED'):
        raise CMSStateError("Cannot modify claim status on an already approved or superseded revision.")

    if decision == 'rejected' and not (note or '').strip():
        raise CMSValidationError("A verification note is required when rejecting a claim.")

    claim.status = decision
    claim.verified_by = reviewer
    claim.verified_at = timezone.now()
    claim.verification_note = (note or '').strip()
    claim.save(update_fields=['status', 'verified_by', 'verified_at', 'verification_note', 'updated_at'])

    record_audit_log(
        action='verify_claim',
        actor=reviewer,
        article=claim.revision.article,
        revision=claim.revision,
        reason=claim.verification_note,
        metadata={'claim_id': claim.id, 'decision': decision},
    )
    return claim


def hash_preview_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode('utf-8')).hexdigest()


@transaction.atomic
def create_preview_grant(*, article_id: int, revision_id: int, actor, ttl_minutes: int = 120) -> tuple[PreviewGrant, str]:
    article = EditorialArticle.objects.filter(pk=article_id).first()
    revision = ArticleRevision.objects.filter(pk=revision_id, article=article).first()
    if not article or not revision:
        raise CMSValidationError("Article or revision not found.")

    clamped_ttl = max(5, min(int(ttl_minutes), 1440))
    raw_token = secrets.token_urlsafe(32)
    grant = PreviewGrant.objects.create(
        token_hash=hash_preview_token(raw_token),
        article=article,
        revision=revision,
        created_by=actor,
        expires_at=timezone.now() + timedelta(minutes=clamped_ttl),
    )
    record_audit_log(
        action='create_preview',
        actor=actor,
        article=article,
        revision=revision,
        metadata={'grant_id': grant.id, 'expires_at': grant.expires_at.isoformat()},
    )
    return grant, raw_token


@transaction.atomic
def merge_content_tags(*, source_tag_id: int, target_tag_id: int, actor) -> ContentTag:
    if source_tag_id == target_tag_id:
        raise CMSValidationError("Source and target tags must be different.")

    source = ContentTag.objects.select_for_update().filter(pk=source_tag_id).first()
    target = ContentTag.objects.select_for_update().filter(pk=target_tag_id).first()
    if not source or not target:
        raise CMSValidationError("Source or target tag not found.")
    target = target.resolve_canonical()
    if target.id == source.id:
        raise CMSValidationError("Cannot create circular tag merge.")

    for article in source.articles.all():
        article.tags.add(target)
        article.tags.remove(source)
    for rev in source.revisions.all():
        rev.tags.add(target)
        rev.tags.remove(source)

    source.merged_into = target
    source.save(update_fields=['merged_into'])

    record_audit_log(
        action='merge_tag',
        actor=actor,
        metadata={'source_tag': source.slug, 'target_tag': target.slug},
    )
    _schedule_post_commit_delivery([], 'tag_merge')
    return target


@transaction.atomic
def duplicate_article(*, article_id: int, actor) -> EditorialArticle:
    """Clone an existing article's latest revision into a fresh DRAFT EditorialArticle."""
    source = EditorialArticle.objects.select_related('working_revision', 'published_revision', 'category').filter(pk=article_id).first()
    if not source:
        raise CMSValidationError("Article not found.")
    src_rev = source.working_revision or source.published_revision or source.revisions.first()
    base_title = f"{src_rev.title if src_rev else source.slug} (Copy)"
    clean_slug = _validate_slug_available(f"{source.slug}-copy")
    # Ensure unique slug if -copy already exists
    counter = 2
    while EditorialArticle.objects.filter(slug=clean_slug).exists():
        clean_slug = f"{source.slug[:180]}-copy-{counter}"
        counter += 1

    new_article = EditorialArticle.objects.create(
        slug=clean_slug,
        content_type=source.content_type,
        status='DRAFT',
        owner=actor,
        category=source.category,
        target_states=list(source.target_states or []),
        brief_notes=source.brief_notes,
    )
    new_article.tags.set(source.tags.all())
    if src_rev:
        new_rev = _clone_revision_content(
            article=new_article,
            source_rev=src_rev,
            actor=actor,
            next_rev_num=1,
        )
        new_rev.title = base_title[:260]
        new_rev.proposed_slug = clean_slug
        new_rev.save(update_fields=['title', 'proposed_slug'])
        new_article.working_revision = new_rev
        new_article.save(update_fields=['working_revision'])

    record_audit_log(
        action='duplicate_article',
        actor=actor,
        article=new_article,
        revision=new_article.working_revision,
        metadata={'source_article_id': source.id},
    )
    return new_article


@transaction.atomic
def trash_article(*, article_id: int, actor, reason: str = '') -> EditorialArticle:
    article = EditorialArticle.objects.select_for_update().filter(pk=article_id).first()
    if not article:
        raise CMSValidationError("Article not found.")
    if article.status == 'PUBLISHED':
        raise CMSStateError("Withdraw or archive a published article before moving it to Trash.")
    article.deleted_at = timezone.now()
    article.deleted_by = actor
    article.save(update_fields=['deleted_at', 'deleted_by', 'updated_at'])
    record_audit_log(action='trash_article', actor=actor, article=article, reason=reason or 'Moved to Trash')
    return article


@transaction.atomic
def restore_article(*, article_id: int, actor) -> EditorialArticle:
    article = EditorialArticle.objects.select_for_update().filter(pk=article_id).first()
    if not article:
        raise CMSValidationError("Article not found.")
    article.deleted_at = None
    article.deleted_by = None
    article.save(update_fields=['deleted_at', 'deleted_by', 'updated_at'])
    record_audit_log(action='restore_article', actor=actor, article=article, reason='Restored from Trash')
    return article


def _process_uploaded_media_file(uploaded_file, *, crop_box=None, aspect_preset: str = ''):
    lower_name = (getattr(uploaded_file, 'name', '') or '').lower()
    content_type = (getattr(uploaded_file, 'content_type', '') or '').lower()
    if lower_name.endswith('.pdf') or content_type == 'application/pdf':
        res = validate_cms_pdf(uploaded_file)
        return {
            'asset_kind': 'pdf',
            'filename': res['filename'],
            'content_file': res['content_file'],
            'mime_type': res['mime_type'],
            'width': None,
            'height': None,
            'file_size_bytes': res['file_size_bytes'],
            'sha256_hash': res['sha256_hash'],
            'variants_json': {},
        }
    res = validate_and_optimize_cms_image_v2(uploaded_file, crop_box=crop_box, aspect_preset=aspect_preset)
    return {
        'asset_kind': 'image',
        'filename': res['filename'],
        'content_file': res['content_file'],
        'mime_type': res['mime_type'],
        'width': res['width'],
        'height': res['height'],
        'file_size_bytes': res['file_size_bytes'],
        'sha256_hash': res['sha256_hash'],
        'variants_json': res['variants_meta'],
    }


@transaction.atomic
def create_asset_with_version(
    *,
    actor,
    title: str,
    uploaded_file=None,
    external_url: str = '',
    alt_text: str = '',
    caption: str = '',
    attribution: str = '',
    license_type: str = 'PathUp Original',
    folder: str = 'General',
    status_value: str = 'candidate',
    rights_expires_at=None,
    crop_box=None,
    aspect_preset: str = '',
) -> tuple[EditorialAsset, EditorialAsset | None]:
    """
    Create an EditorialAsset plus its initial immutable AssetFileVersion v1.
    Returns (created_asset, duplicate_match_or_None).
    """
    asset = EditorialAsset(
        title=title[:200],
        folder=(folder or 'General').strip()[:120] or 'General',
        alt_text=alt_text[:255],
        caption=caption[:300],
        attribution=attribution[:255],
        license_type=license_type[:80],
        status=status_value,
        uploaded_by=actor,
        external_url=external_url[:500] if not uploaded_file else '',
        rights_expires_at=rights_expires_at,
    )

    dup_match = None
    processed = None
    if uploaded_file:
        try:
            processed = _process_uploaded_media_file(uploaded_file, crop_box=crop_box, aspect_preset=aspect_preset)
        except ValidationError as exc:
            raise CMSValidationError(str(exc)) from exc
        asset.asset_kind = processed['asset_kind']
        asset.sha256_hash = processed['sha256_hash']
        asset.width = processed['width']
        asset.height = processed['height']
        asset.mime_type = processed['mime_type']
        asset.file_size_bytes = processed['file_size_bytes']
        asset.file.save(processed['filename'], processed['content_file'], save=False)
        dup_match = EditorialAsset.objects.filter(sha256_hash=processed['sha256_hash']).first()

    asset.save()
    if processed:
        ver = AssetFileVersion.objects.create(
            asset=asset,
            version_number=1,
            file=asset.file,
            variants_json=processed['variants_json'],
            sha256_hash=processed['sha256_hash'],
            mime_type=processed['mime_type'],
            width=processed['width'],
            height=processed['height'],
            file_size_bytes=processed['file_size_bytes'],
            is_active=True,
            uploaded_by=actor,
        )
        asset.current_version = ver
        asset.save(update_fields=['current_version'])
    return asset, dup_match


@transaction.atomic
def replace_asset_file(*, asset_id: int, actor, uploaded_file, crop_box=None, aspect_preset: str = '') -> AssetFileVersion:
    """
    Non-destructively replace an EditorialAsset binary with version N+1.
    Preserves prior AssetFileVersion rows & disk files so pinned published revisions keep serving intact.
    """
    asset = EditorialAsset.objects.select_for_update().filter(pk=asset_id).first()
    if not asset:
        raise CMSValidationError("Asset not found.")

    try:
        processed = _process_uploaded_media_file(uploaded_file, crop_box=crop_box, aspect_preset=aspect_preset)
    except ValidationError as exc:
        raise CMSValidationError(str(exc)) from exc

    now = timezone.now()
    # Mark existing active versions inactive with replaced_at (do NOT delete files; 30-day GC handles unreferenced old versions)
    asset.versions.filter(is_active=True).update(is_active=False, replaced_at=now)
    next_num = (asset.versions.aggregate(m=Max('version_number'))['m'] or 0) + 1

    new_ver = AssetFileVersion(
        asset=asset,
        version_number=next_num,
        variants_json=processed['variants_json'],
        sha256_hash=processed['sha256_hash'],
        mime_type=processed['mime_type'],
        width=processed['width'],
        height=processed['height'],
        file_size_bytes=processed['file_size_bytes'],
        is_active=True,
        uploaded_by=actor,
    )
    new_ver.file.save(processed['filename'], processed['content_file'], save=False)
    new_ver.save()

    asset.asset_kind = processed['asset_kind']
    asset.file = new_ver.file
    asset.sha256_hash = processed['sha256_hash']
    asset.width = processed['width']
    asset.height = processed['height']
    asset.mime_type = processed['mime_type']
    asset.file_size_bytes = processed['file_size_bytes']
    asset.current_version = new_ver
    asset.save()

    record_audit_log(
        action='replace_asset_file',
        actor=actor,
        reason=f"Uploaded version v{next_num} for asset '{asset.title}'",
        metadata={'asset_id': asset.id, 'version_number': next_num, 'sha256_hash': processed['sha256_hash']},
    )
    return new_ver


def _extract_snapshot_targets(blocks: list | None) -> list[tuple[str, str, int]]:
    """Return unique (block_id, entity_type, entity_id) tuples from Core-linked blocks."""
    targets = []
    seen = set()
    for blk in blocks or []:
        if not isinstance(blk, dict):
            continue
        bid = str(blk.get('id') or '').strip()
        if not bid:
            continue
        b_type = blk.get('type')
        if b_type in ('college_embed', 'college_card', 'fee_structure', 'placement_stats', 'cutoff_table'):
            cid = blk.get('college_id')
            if isinstance(cid, int) and cid > 0 and (bid, 'college', cid) not in seen:
                seen.add((bid, 'college', cid))
                targets.append((bid, 'college', cid))
        if b_type == 'college_comparison':
            for cid in blk.get('college_ids') or []:
                if isinstance(cid, int) and cid > 0 and (bid, 'college', cid) not in seen:
                    seen.add((bid, 'college', cid))
                    targets.append((bid, 'college', cid))
        if b_type in ('course_card', 'fee_structure'):
            crs_id = blk.get('course_id')
            if isinstance(crs_id, int) and crs_id > 0 and (bid, 'course', crs_id) not in seen:
                seen.add((bid, 'course', crs_id))
                targets.append((bid, 'course', crs_id))
    return targets


def _parse_iso_dt(val: str | None):
    if not val:
        return None
    try:
        from django.utils.dateparse import parse_datetime
        dt = parse_datetime(val)
        if dt and timezone.is_naive(dt):
            dt = timezone.make_aware(dt, timezone.get_current_timezone())
        return dt
    except Exception:
        return None


@transaction.atomic
def capture_educational_snapshots_for_revision(
    revision: ArticleRevision,
    actor=None,
    *,
    force_refresh: bool = False,
) -> list[EducationalDataSnapshot]:
    """
    Capture or update read-only Core EducationalDataSnapshot rows for all Core-linked
    blocks in `revision.body_blocks`. Does NOT overwrite existing snapshots unless `force_refresh=True`.
    """
    targets = _extract_snapshot_targets(revision.body_blocks)
    if not targets:
        if not revision.is_frozen:
            revision.educational_snapshots.all().delete()
        return []

    college_ids = sorted({eid for _, etype, eid in targets if etype == 'college'})
    course_ids = sorted({eid for _, etype, eid in targets if etype == 'course'})
    colleges_by_id = {c['id']: c for c in resolve_college_references(college_ids)}
    courses_by_id = {c['id']: c for c in resolve_course_references(course_ids)}

    keep_keys = set(targets)
    if not revision.is_frozen:
        for existing in list(revision.educational_snapshots.all()):
            if (existing.block_id, existing.entity_type, existing.entity_id) not in keep_keys:
                existing.delete()

    existing_map = {
        (s.block_id, s.entity_type, s.entity_id): s
        for s in revision.educational_snapshots.all()
    }

    saved = []
    for bid, etype, eid in targets:
        resolved = colleges_by_id.get(eid) if etype == 'college' else courses_by_id.get(eid)
        if not resolved:
            continue
        source_dt = _parse_iso_dt((resolved.get('snapshot_meta') or {}).get('verified_at'))
        snap = existing_map.get((bid, etype, eid))
        if snap is None:
            snap = EducationalDataSnapshot.objects.create(
                article=revision.article,
                revision=revision,
                block_id=bid,
                entity_type=etype,
                entity_id=eid,
                snapshot_payload=resolved,
                source_updated_at=source_dt,
                captured_by=actor,
                is_stale=False,
                stale_detected_at=None,
                stale_reason='',
            )
        elif force_refresh:
            snap.snapshot_payload = resolved
            snap.source_updated_at = source_dt
            snap.captured_by = actor
            snap.is_stale = False
            snap.stale_detected_at = None
            snap.stale_reason = ''
            snap.save(
                update_fields=[
                    'snapshot_payload', 'source_updated_at', 'captured_by',
                    'is_stale', 'stale_detected_at', 'stale_reason',
                ]
            )
        saved.append(snap)
    return saved


def check_revision_snapshot_freshness(revision: ArticleRevision, *, notify: bool = False) -> list[dict]:
    """
    Compare persisted EducationalDataSnapshot records against live Core state.
    Flags drifted or withdrawn entities as `is_stale=True` and optionally emits
    deduplicated CMSNotification freshness alerts to the article owner/creator.
    """
    snapshots = list(revision.educational_snapshots.all())
    if not snapshots:
        return []

    college_ids = sorted({s.entity_id for s in snapshots if s.entity_type == 'college'})
    course_ids = sorted({s.entity_id for s in snapshots if s.entity_type == 'course'})
    colleges_by_id = {c['id']: c for c in resolve_college_references(college_ids)}
    courses_by_id = {c['id']: c for c in resolve_course_references(course_ids)}

    now = timezone.now()
    stale_items = []
    for snap in snapshots:
        live = colleges_by_id.get(snap.entity_id) if snap.entity_type == 'college' else courses_by_id.get(snap.entity_id)
        reason = ''
        if not live or not live.get('available'):
            reason = f"{snap.entity_type.title()} #{snap.entity_id} is unavailable or withdrawn in Core."
        else:
            live_dt = _parse_iso_dt((live.get('snapshot_meta') or {}).get('verified_at'))
            if live_dt and (snap.source_updated_at is None or live_dt > snap.source_updated_at):
                reason = f"Core {snap.entity_type} '{live.get('name')}' updated at {live_dt.strftime('%Y-%m-%d %H:%M')}."

        if reason:
            if not snap.is_stale or snap.stale_reason != reason:
                snap.is_stale = True
                snap.stale_detected_at = now
                snap.stale_reason = reason[:255]
                snap.save(update_fields=['is_stale', 'stale_detected_at', 'stale_reason'])
            stale_items.append({'snapshot': snap, 'reason': reason})
        elif snap.is_stale:
            snap.is_stale = False
            snap.stale_detected_at = None
            snap.stale_reason = ''
            snap.save(update_fields=['is_stale', 'stale_detected_at', 'stale_reason'])

    if notify and stale_items:
        recipients = []
        for candidate in (revision.article.owner, revision.created_by):
            if candidate and candidate.id not in {u.id for u in recipients}:
                recipients.append(candidate)
        summary_lines = "; ".join(item['reason'] for item in stale_items[:3])
        for recipient in recipients:
            exists_unread = CMSNotification.objects.filter(
                recipient=recipient,
                category='freshness',
                is_read=False,
                metadata__article_id=revision.article_id,
                metadata__revision_id=revision.id,
            ).exists()
            if not exists_unread:
                CMSNotification.objects.create(
                    recipient=recipient,
                    category='freshness',
                    severity='warning',
                    title=f"Core data updated for '{revision.article.slug}'",
                    body=f"{len(stale_items)} embedded educational snapshot(s) may need review: {summary_lines}",
                    link_path=f"/studio/articles/{revision.article_id}/edit",
                    metadata={
                        'article_id': revision.article_id,
                        'revision_id': revision.id,
                        'stale_count': len(stale_items),
                    },
                )
    return stale_items


@transaction.atomic
def refresh_revision_snapshots(*, article_id: int, revision_id: int, actor) -> list[EducationalDataSnapshot]:
    revision = (
        ArticleRevision.objects.select_for_update()
        .select_related('article')
        .filter(pk=revision_id, article_id=article_id)
        .first()
    )
    if not revision:
        raise CMSValidationError("Revision not found.")
    refreshed = capture_educational_snapshots_for_revision(revision, actor=actor, force_refresh=True)
    record_audit_log(
        action='refresh_educational_snapshots',
        actor=actor,
        article=revision.article,
        revision=revision,
        reason=f"Refreshed {len(refreshed)} Core educational snapshot(s) on revision v{revision.revision_number}.",
        metadata={'count': len(refreshed)},
    )
    return refreshed


@transaction.atomic
def create_article_comment(
    *,
    article_id: int,
    revision_id: int,
    actor,
    body: str,
    block_id: str = '',
    parent_id: int | None = None,
) -> ArticleComment:
    revision = (
        ArticleRevision.objects.select_related('article')
        .filter(pk=revision_id, article_id=article_id)
        .first()
    )
    if not revision:
        raise CMSValidationError("Revision not found.")
    clean_body = (body or '').strip()
    if not clean_body:
        raise CMSValidationError("Comment body cannot be empty.")
    parent = None
    if parent_id:
        parent = ArticleComment.objects.filter(pk=parent_id, revision=revision).first()
        if not parent:
            raise CMSValidationError("Parent comment does not exist on this revision.")
        if not block_id and parent.block_id:
            block_id = parent.block_id
    comment = ArticleComment.objects.create(
        article=revision.article,
        revision=revision,
        block_id=(block_id or '').strip()[:80],
        parent=parent,
        author=actor,
        body=clean_body[:2000],
    )
    return comment


@transaction.atomic
def resolve_article_comment(*, comment_id: int, actor, resolved: bool = True) -> ArticleComment:
    comment = ArticleComment.objects.select_for_update().filter(pk=comment_id).first()
    if not comment:
        raise CMSValidationError("Comment not found.")
    comment.is_resolved = bool(resolved)
    comment.resolved_by = actor if resolved else None
    comment.resolved_at = timezone.now() if resolved else None
    comment.save(update_fields=['is_resolved', 'resolved_by', 'resolved_at', 'updated_at'])
    return comment
