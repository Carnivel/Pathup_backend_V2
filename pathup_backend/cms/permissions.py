from django.contrib.auth.models import Group
from rest_framework.permissions import BasePermission

# Canonical 8 PathUp CMS Roles
ROLE_SUPER_ADMIN = 'super_admin'
ROLE_CONTENT_MANAGER = 'content_manager'
ROLE_CONTENT_WRITER = 'content_writer'
ROLE_DATA_EDITOR = 'data_editor'
ROLE_DATA_REVIEWER = 'data_reviewer'
ROLE_SEO_MANAGER = 'seo_manager'
ROLE_PUBLISHER = 'publisher'
ROLE_ANALYST = 'analyst'

# Legacy Phase-0 Aliases (Preserved for existing tests & smooth migration)
ROLE_AUTHOR = ROLE_CONTENT_WRITER
ROLE_FACT_REVIEWER = ROLE_DATA_REVIEWER
ROLE_CMS_ADMIN = ROLE_SUPER_ADMIN

GROUP_TO_ROLE = {
    'CMS_SuperAdmin': ROLE_SUPER_ADMIN,
    'CMS_ContentManager': ROLE_CONTENT_MANAGER,
    'CMS_ContentWriter': ROLE_CONTENT_WRITER,
    'CMS_DataEditor': ROLE_DATA_EDITOR,
    'CMS_DataReviewer': ROLE_DATA_REVIEWER,
    'CMS_SEOManager': ROLE_SEO_MANAGER,
    'CMS_Publisher': ROLE_PUBLISHER,
    'CMS_Analyst': ROLE_ANALYST,
    # Legacy Group Name Mappings
    'CMS_Admin': ROLE_SUPER_ADMIN,
    'CMS_Author': ROLE_CONTENT_WRITER,
    'CMS_FactReviewer': ROLE_DATA_REVIEWER,
}

ROLE_TO_GROUP = {
    ROLE_SUPER_ADMIN: 'CMS_SuperAdmin',
    ROLE_CONTENT_MANAGER: 'CMS_ContentManager',
    ROLE_CONTENT_WRITER: 'CMS_ContentWriter',
    ROLE_DATA_EDITOR: 'CMS_DataEditor',
    ROLE_DATA_REVIEWER: 'CMS_DataReviewer',
    ROLE_SEO_MANAGER: 'CMS_SEOManager',
    ROLE_PUBLISHER: 'CMS_Publisher',
    ROLE_ANALYST: 'CMS_Analyst',
}

LEGACY_ROLE_ALIASES = {
    'author': ROLE_CONTENT_WRITER,
    'fact_reviewer': ROLE_DATA_REVIEWER,
    'cms_admin': ROLE_SUPER_ADMIN,
}

ALL_CMS_ROLES = set(ROLE_TO_GROUP.keys())
PRIVILEGED_MFA_ROLES = {
    ROLE_SUPER_ADMIN,
    ROLE_PUBLISHER,
    ROLE_DATA_REVIEWER,
    ROLE_SEO_MANAGER,
}

ROLE_DEFINITIONS = [
    {
        'key': ROLE_SUPER_ADMIN,
        'label': 'Super Admin',
        'description': 'Full system access, user & role management, MFA security, and settings.',
        'mfa_required': True,
        'badge_color': 'olive',
    },
    {
        'key': ROLE_CONTENT_MANAGER,
        'label': 'Content Manager',
        'description': 'Manage editorial assignments, review guides, and coordinate taxonomy.',
        'mfa_required': False,
        'badge_color': 'emerald',
    },
    {
        'key': ROLE_CONTENT_WRITER,
        'label': 'Content Writer',
        'description': 'Create and edit educational articles, guides, media, and citations.',
        'mfa_required': False,
        'badge_color': 'slate',
    },
    {
        'key': ROLE_DATA_EDITOR,
        'label': 'Data Editor',
        'description': 'Propose updates to colleges, courses, fees, cutoffs, and placements.',
        'mfa_required': False,
        'badge_color': 'sage',
    },
    {
        'key': ROLE_DATA_REVIEWER,
        'label': 'Data Reviewer',
        'description': 'Verify evidence citations and approve/reject content or data proposals.',
        'mfa_required': True,
        'badge_color': 'violet',
    },
    {
        'key': ROLE_SEO_MANAGER,
        'label': 'SEO Manager',
        'description': 'Draft SEO metadata, landing pages, redirects, and search audits for review.',
        'mfa_required': True,
        'badge_color': 'sky',
    },
    {
        'key': ROLE_PUBLISHER,
        'label': 'Publisher',
        'description': 'Authorized final publication, scheduling, rollback, and archival gate.',
        'mfa_required': True,
        'badge_color': 'amber',
    },
    {
        'key': ROLE_ANALYST,
        'label': 'Data Analyst',
        'description': 'Read dashboard coverage, reports, and anonymized traffic analytics.',
        'mfa_required': False,
        'badge_color': 'gold',
    },
]

# Default Role Permission Matrix displayed on /studio/users (backend enforces hard invariants)
DEFAULT_ROLE_MATRIX = {
    ROLE_SUPER_ADMIN: {'colleges': True, 'courses': True, 'articles': True, 'seo_pages': True, 'verification': True, 'settings': True},
    ROLE_CONTENT_MANAGER: {'colleges': False, 'courses': False, 'articles': True, 'seo_pages': False, 'verification': True, 'settings': False},
    ROLE_CONTENT_WRITER: {'colleges': False, 'courses': False, 'articles': True, 'seo_pages': False, 'verification': False, 'settings': False},
    ROLE_DATA_EDITOR: {'colleges': True, 'courses': True, 'articles': False, 'seo_pages': False, 'verification': False, 'settings': False},
    ROLE_DATA_REVIEWER: {'colleges': True, 'courses': True, 'articles': False, 'seo_pages': False, 'verification': True, 'settings': False},
    ROLE_SEO_MANAGER: {'colleges': False, 'courses': False, 'articles': True, 'seo_pages': True, 'verification': False, 'settings': False},
    ROLE_PUBLISHER: {'colleges': True, 'courses': True, 'articles': True, 'seo_pages': True, 'verification': True, 'settings': False},
    ROLE_ANALYST: {'colleges': False, 'courses': False, 'articles': False, 'seo_pages': True, 'verification': False, 'settings': False},
}


def normalize_role_list(raw_roles) -> list[str]:
    resolved = []
    seen = set()
    for role in raw_roles or []:
        canonical = LEGACY_ROLE_ALIASES.get(role, role)
        if canonical in ALL_CMS_ROLES and canonical not in seen:
            seen.add(canonical)
            resolved.append(canonical)
    return resolved


def ensure_cms_groups() -> dict:
    """Idempotently ensure all 8 canonical CMS Django Groups exist."""
    groups = {}
    for role_key, group_name in ROLE_TO_GROUP.items():
        group, _ = Group.objects.get_or_create(name=group_name)
        groups[role_key] = group
    return groups


def get_user_cms_roles(user) -> set:
    """Return canonical CMS role keys for an active authenticated user."""
    if not user or not getattr(user, 'is_authenticated', False) or not getattr(user, 'is_active', False):
        return set()

    cached = getattr(user, '_cms_roles_cache', None)
    if cached is not None:
        return set(cached)

    group_names = set(user.groups.values_list('name', flat=True))
    roles = {GROUP_TO_ROLE[name] for name in group_names if name in GROUP_TO_ROLE}
    if getattr(user, 'is_superuser', False):
        roles = set(ALL_CMS_ROLES)

    user._cms_roles_cache = frozenset(roles)
    return set(roles)


def user_requires_mfa(user) -> bool:
    from django.conf import settings
    if not getattr(settings, 'CMS_ENFORCE_PRIVILEGED_MFA', True):
        return False
    roles = get_user_cms_roles(user)
    if getattr(user, 'is_superuser', False):
        return True
    return bool(roles & PRIVILEGED_MFA_ROLES)


def clear_user_roles_cache(user) -> None:
    if hasattr(user, '_cms_roles_cache'):
        delattr(user, '_cms_roles_cache')


class IsCMSStaff(BasePermission):
    """Requires an authenticated active user holding at least one CMS role or superuser."""

    message = 'CMS editorial credentials required.'

    def has_permission(self, request, view):
        return bool(get_user_cms_roles(request.user))


class CanEditDraft(BasePermission):
    message = 'Content Writer, Content Manager, SEO Manager, or Super Admin role required.'

    def has_permission(self, request, view):
        roles = get_user_cms_roles(request.user)
        return bool(roles & {ROLE_CONTENT_WRITER, ROLE_CONTENT_MANAGER, ROLE_SEO_MANAGER, ROLE_SUPER_ADMIN})


class CanEditData(BasePermission):
    message = 'Data Editor, SEO Manager, or Super Admin role required.'

    def has_permission(self, request, view):
        roles = get_user_cms_roles(request.user)
        return bool(roles & {ROLE_DATA_EDITOR, ROLE_SEO_MANAGER, ROLE_SUPER_ADMIN})


class CanFactReview(BasePermission):
    message = 'Data Reviewer, Content Manager, Publisher, or Super Admin role required for verification.'

    def has_permission(self, request, view):
        roles = get_user_cms_roles(request.user)
        return bool(roles & {ROLE_DATA_REVIEWER, ROLE_CONTENT_MANAGER, ROLE_PUBLISHER, ROLE_SUPER_ADMIN})


class CanPublishCMS(BasePermission):
    """
    Enforces strict Publisher separation: Data Reviewer and SEO Manager cannot publish directly.
    Only Publisher (non-self-submitted) or Super Admin (emergency override w/ reason) can publish.
    """

    message = 'Publisher or Super Admin role required for live publication, scheduling, rollback, or archiving.'

    def has_permission(self, request, view):
        roles = get_user_cms_roles(request.user)
        return bool(roles & {ROLE_PUBLISHER, ROLE_SUPER_ADMIN})


class CanManageTaxonomy(BasePermission):
    message = 'SEO Manager, Content Manager, Publisher, or Super Admin role required to manage taxonomy.'

    def has_permission(self, request, view):
        roles = get_user_cms_roles(request.user)
        return bool(roles & {ROLE_SEO_MANAGER, ROLE_CONTENT_MANAGER, ROLE_PUBLISHER, ROLE_SUPER_ADMIN})


class CanManageSEO(BasePermission):
    message = 'SEO Manager, Content Manager, Publisher, or Super Admin role required for SEO management.'

    def has_permission(self, request, view):
        roles = get_user_cms_roles(request.user)
        return bool(roles & {ROLE_SEO_MANAGER, ROLE_CONTENT_MANAGER, ROLE_PUBLISHER, ROLE_SUPER_ADMIN})


class CanManageTasks(BasePermission):
    message = 'Editorial task management requires writer, editor, manager, reviewer, SEO, publisher, or admin role.'

    def has_permission(self, request, view):
        roles = get_user_cms_roles(request.user)
        return bool(roles - {ROLE_ANALYST})


class CanExportAuditLogs(BasePermission):
    message = 'Super Admin, Publisher, or Data Reviewer role required to inspect or export audit logs.'

    def has_permission(self, request, view):
        roles = get_user_cms_roles(request.user)
        return bool(roles & {ROLE_SUPER_ADMIN, ROLE_PUBLISHER, ROLE_DATA_REVIEWER, ROLE_CONTENT_MANAGER})


class CanManageCMSUsers(BasePermission):
    message = 'Super Admin role required to manage users, roles, permissions, or system settings.'

    def has_permission(self, request, view):
        if not request.user or not request.user.is_authenticated or not request.user.is_active:
            return False
        if request.user.is_superuser:
            return True
        return ROLE_SUPER_ADMIN in get_user_cms_roles(request.user)
