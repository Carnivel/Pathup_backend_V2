from django.db.models import Q

DEFAULT_KEY_REGIONS = ['Kerala', 'Karnataka', 'Tamil Nadu']


def normalize_state_list(states) -> list[str]:
    if not isinstance(states, (list, tuple, set)):
        return []
    seen = {}
    for entry in states:
        clean = str(entry or '').strip()
        if clean and clean.lower() not in seen:
            seen[clean.lower()] = clean
    return list(seen.values())


def get_user_region_scope(user) -> tuple[bool, list[str]]:
    """
    Resolve effective regional authorization for a CMS staff user.
    Superusers always hold global access (`all_states=True`).
    """
    if not user or not getattr(user, 'is_authenticated', False):
        return False, []
    if getattr(user, 'is_superuser', False):
        return True, []

    from .permissions import ROLE_SUPER_ADMIN, get_user_cms_roles
    if ROLE_SUPER_ADMIN in get_user_cms_roles(user):
        return True, []

    scope = getattr(user, 'cms_scope', None)
    if scope is None:
        from .models import UserEditorialScope
        scope = UserEditorialScope.objects.filter(user=user).first()

    if scope is None:
        # Legacy accounts seeded prior to scoping default to global until scoped by Super Admin
        return True, []

    if scope.all_states:
        return True, []

    return False, normalize_state_list(scope.allowed_states)


def is_state_authorized(user, state_value: str) -> bool:
    all_states, allowed = get_user_region_scope(user)
    if all_states:
        return True
    target = (state_value or '').strip().lower()
    if not target:
        return False
    return target in {s.lower() for s in allowed}


def assert_states_authorized(user, *states) -> None:
    from .services import CMSPermissionError
    all_states, allowed = get_user_region_scope(user)
    if all_states:
        return
    flat_states = []
    for item in states:
        if isinstance(item, (list, tuple, set)):
            flat_states.extend(item)
        else:
            flat_states.append(item)
    allowed_set = {s.lower() for s in allowed}
    unauthorized = [str(s).strip() for s in flat_states if str(s or '').strip() and str(s).strip().lower() not in allowed_set]
    if unauthorized:
        raise CMSPermissionError(
            f"Regional permission denied for state(s): {', '.join(unauthorized)}.",
            details={'allowed_states': allowed, 'requested_states': unauthorized},
        )


def scope_college_queryset(qs, user, *, state_field: str = 'state'):
    all_states, allowed = get_user_region_scope(user)
    if all_states:
        return qs
    if not allowed:
        return qs.none()
    q_filter = Q()
    for st in allowed:
        q_filter |= Q(**{f'{state_field}__iexact': st})
    return qs.filter(q_filter)


def scope_task_queryset(qs, user):
    all_states, allowed = get_user_region_scope(user)
    if all_states:
        return qs
    if not allowed:
        return qs.filter(Q(assigned_to=user) | Q(created_by=user), target_state='')
    q_state = Q(target_state='')
    for st in allowed:
        q_state |= Q(target_state__iexact=st)
    return qs.filter(q_state)


def sanitize_csv_cell(value) -> str:
    """
    Neutralize spreadsheet formula injection (`=`, `+`, `-`, `@`, `\\t`, `\\r`)
    before writing user- or editor-supplied strings into CSV exports.
    """
    if value is None:
        return ''
    text = str(value)
    if text and text[0] in ('=', '+', '-', '@', '\t', '\r'):
        return f"'{text}"
    return text
