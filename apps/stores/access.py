"""Mağaza izolasyonu için ortak erişim kuralları."""
from functools import wraps

from django.core.exceptions import PermissionDenied
from django.db.models import Q
from django.http import Http404


def can_view_all_stores(user):
    """Platform yönetimi: süper yönetici ve mağazaya bağlı olmayan Konasoft personeli (dernek başkanı hariç)."""
    if user.is_superuser:
        return True
    return (user.is_staff and user.store_id is None
            and getattr(user.role, 'category', None) != 'CHAMBER')


def platform_admin_required(view_func):
    """Ekranı yalnız platform yönetimine açar; login_required altına yazılır."""
    @wraps(view_func)
    def _wrapped(request, *args, **kwargs):
        if not can_view_all_stores(request.user):
            raise PermissionDenied
        return view_func(request, *args, **kwargs)
    return _wrapped


def scope_to_store(queryset, user, field='store'):
    """Kullanıcının görebileceği kayıtlar: kendi mağazası; platform yönetimi için tümü."""
    if can_view_all_stores(user):
        return queryset
    if not user.store_id:
        return queryset.none()
    return queryset.filter(**{field: user.store_id})


def scope_selection_or_404(queryset, user, field='store'):
    """Toplu işlem için: seçimde başka mağazanın tek kaydı bile varsa hiçbirine izin vermez."""
    allowed = scope_to_store(queryset, user, field)
    if allowed.count() != queryset.count():
        raise Http404
    return allowed


def scope_products(queryset, user):
    """İşlemde kullanılabilecek ürünler: kendi mağazası ve ortak ürünler.

    Ortak: mağazasız ya da korumalı (döviz, ziynet) ürün. İşlem ekranlarındaki ürün listesiyle aynı kural.
    """
    if can_view_all_stores(user):
        return queryset
    return queryset.filter(Q(store_id=user.store_id) | Q(store__isnull=True) | Q(is_protected=True))
