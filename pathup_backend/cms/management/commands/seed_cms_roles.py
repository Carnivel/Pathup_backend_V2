from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.management.base import BaseCommand
from cms.models import CMSSetting, RolePermissionMatrix, UserEditorialScope, UserSecurityProfile
from cms.permissions import (
    ALL_CMS_ROLES,
    DEFAULT_ROLE_MATRIX,
    LEGACY_ROLE_ALIASES,
    ROLE_TO_GROUP,
    ensure_cms_groups,
    get_user_cms_roles,
)

LEGACY_GROUP_MAP = {
    'CMS_Author': ROLE_TO_GROUP['content_writer'],
    'CMS_FactReviewer': ROLE_TO_GROUP['data_reviewer'],
    'CMS_Admin': ROLE_TO_GROUP['super_admin'],
}

DEFAULT_SETTINGS = {
    'notifications': {
        'content_updates': True,
        'review_approval': True,
        'verification_alerts': True,
        'user_access_changes': True,
        'weekly_summary': False,
    },
    'workflow': {
        'allow_reviewer_publish': False,  # Locked to Publisher per governance decision
        'require_super_admin_override_reason': True,
        'alert_peer_super_admins_on_override': True,
        'seo_manager_requires_publisher': True,
        'enforce_privileged_mfa': True,
    },
    'site': {
        'trailing_slash_canonical': True,
        'course_canonical_mode': 'numeric_id_mapped',
        'guide_preview_token_enabled': True,
        'default_academic_year': '2026-27',
    },
}


class Command(BaseCommand):
    help = 'Ensure the 8 canonical CMS RBAC groups, permission matrix, settings, and optionally migrate/assign users.'

    def add_arguments(self, parser):
        parser.add_argument('--username', type=str, default='', help='Optional username to grant roles to')
        parser.add_argument(
            '--roles',
            type=str,
            default='',
            help=f"Comma-separated roles from: {', '.join(sorted(ALL_CMS_ROLES))}",
        )
        parser.add_argument('--states', type=str, default='', help='Optional comma-separated allowed states for --username')
        parser.add_argument('--migrate-legacy', action='store_true', help='Migrate legacy 5-role group members to 8 canonical groups')

    def handle(self, *args, **options):
        groups = ensure_cms_groups()
        self.stdout.write(self.style.SUCCESS(f"Ensured CMS groups: {', '.join(ROLE_TO_GROUP.values())}"))

        for role_key, perms in DEFAULT_ROLE_MATRIX.items():
            RolePermissionMatrix.objects.get_or_create(role_key=role_key, defaults={'permissions': perms})

        for key, value in DEFAULT_SETTINGS.items():
            CMSSetting.objects.get_or_create(key=key, defaults={'value': value})

        if options.get('migrate_legacy'):
            for old_name, new_name in LEGACY_GROUP_MAP.items():
                old_grp = Group.objects.filter(name=old_name).first()
                new_grp = Group.objects.get(name=new_name)
                if old_grp:
                    for usr in old_grp.user_set.all():
                        usr.groups.add(new_grp)
                        UserSecurityProfile.objects.get_or_create(user=usr)
                        UserEditorialScope.objects.get_or_create(user=usr, defaults={'all_states': True, 'allowed_states': []})

        User = get_user_model()
        for staff in User.objects.filter(is_active=True, is_staff=True):
            if staff.is_superuser or get_user_cms_roles(staff):
                UserSecurityProfile.objects.get_or_create(user=staff)
                UserEditorialScope.objects.get_or_create(user=staff, defaults={'all_states': True, 'allowed_states': []})

        username = (options.get('username') or '').strip()
        raw_roles = (options.get('roles') or '').strip()
        if username:
            user = User.objects.filter(username=username).first()
            if not user:
                self.stderr.write(self.style.ERROR(f"User '{username}' not found."))
                return
            requested_raw = [r.strip() for r in raw_roles.split(',') if r.strip()] or sorted(ALL_CMS_ROLES)
            requested = [LEGACY_ROLE_ALIASES.get(r, r) for r in requested_raw]
            for role in requested:
                if role in groups:
                    user.groups.add(groups[role])
            if not user.is_staff:
                user.is_staff = True
                user.save(update_fields=['is_staff'])
            UserSecurityProfile.objects.get_or_create(user=user)
            raw_states = (options.get('states') or '').strip()
            if raw_states:
                states_list = [s.strip() for s in raw_states.split(',') if s.strip()]
                UserEditorialScope.objects.update_or_create(
                    user=user,
                    defaults={'all_states': False, 'allowed_states': states_list},
                )
            else:
                UserEditorialScope.objects.get_or_create(user=user, defaults={'all_states': True, 'allowed_states': []})
            self.stdout.write(self.style.SUCCESS(f"Granted {requested} to '{username}'."))
