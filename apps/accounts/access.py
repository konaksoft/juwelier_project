"""Kullanıcı kayıtlarını kimin düzenleyebileceğine dair kurallar.

    - Herkes kendi hesabını düzenler (rolünü ve mağazasını değiştiremez).
    - Mağaza yöneticisi kendi mağazasının personelini düzenler.
    - Platform yönetimi herkesi düzenler; süper yönetici hesabına yalnız süper yönetici dokunur.
"""
from django.db.models import Q
from django.http import Http404

from apps.roles.decorators import _check_role_detail
from apps.stores.access import can_view_all_stores

STORE_MANAGEMENT_MENU = 'ABC1016D'  # Mağaza Yönetimi menüsü


def is_store_manager(user):
    """Personel ekranı Mağaza Yönetimi menüsünün içindedir; bu menüsü olan rol personeli yönetir."""
    return bool(user.store_id) and _check_role_detail(user, STORE_MANAGEMENT_MENU)


def manageable_users(queryset, user):
    """Kullanıcının düzenleyebileceği hesaplar."""
    if user.is_superuser:
        return queryset
    if can_view_all_stores(user):
        return queryset.exclude(is_superuser=True)
    allowed = Q(pk=user.pk)
    if is_store_manager(user):
        allowed |= Q(store_id=user.store_id, is_superuser=False, is_staff=False)
    return queryset.filter(allowed)


def manageable_selection_or_404(queryset, user):
    allowed = manageable_users(queryset, user)
    if allowed.count() != queryset.count():
        raise Http404
    return allowed


def assignable_roles(queryset, user):
    """Atanabilecek roller: mağaza yöneticisi için genel ve kendi mağazasına ait mağaza rolleri."""
    if can_view_all_stores(user):
        return queryset
    return queryset.filter(category='STORE').filter(Q(store__isnull=True) | Q(store_id=user.store_id))
