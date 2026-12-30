"""Hangi raporu kim görebilir? Liste, ekran ve indirme aynı kuralı kullanır."""
from apps.roles.decorators import MENU_DASHBOARD, _check_role_detail, _get_effective_perm_codes, has_menu

from .registry import REGISTRY


def has_package_permission(user, code):
    """role_required ile aynı kural: mağaza personelinde paket, Konasoft personelinde rol."""
    if user.is_superuser:
        return True
    if user.is_staff:
        return _check_role_detail(user, code)
    return code in _get_effective_perm_codes(user)


def can_open(user, spec):
    return (has_menu(user, MENU_DASHBOARD)
            and (not spec.menus or has_menu(user, *spec.menus))
            and (not spec.permission or has_package_permission(user, spec.permission)))


def open_reports(user):
    return [spec for spec in REGISTRY.values() if can_open(user, spec)]
