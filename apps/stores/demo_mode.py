"""Demo hesabı kuralları: hangi mağaza demo sayılır, kalan gün, kim yönetebilir, süresi doldu mu.

Tek kaynak: demo listesi, kimlik ekranı, süre uzatma, giriş kapısı ve yetki motoru
bu modülü okur; kopya mantık yazılmaz.
"""
from django.db.models import Q
from django.utils import timezone

DEMO_STORE_STATUS = 'DEMO'
DEMO_ONBOARDING_SOURCE = 'fast_track'
DEMO_ACCOUNT_STATUSES = ('DEMO', 'EXPIRED', 'SUSPENDED')

#: Oluşturma ve uzatmada kabul edilen gün aralığı
DEMO_MIN_DAYS = 1
DEMO_MAX_DAYS = 365


def is_demo_status_store(store) -> bool:
    """Mağaza şu an DEMO statüsünde mi?"""
    return str(getattr(store, 'status', '') or '').strip().upper() == DEMO_STORE_STATUS


def demo_store_q(prefix: str = ''):
    """Demo hesabı mağazalarını seçen Q (ödemeli pakete geçmiş olanlar hariç)."""
    return Q(**{
        f'{prefix}onboarding_source': DEMO_ONBOARDING_SOURCE,
        f'{prefix}demo_converted_at__isnull': True,
        f'{prefix}status__in': DEMO_ACCOUNT_STATUSES,
    })


def is_demo_account_store(store) -> bool:
    """`demo_store_q` ile aynı kural, bellekteki nesne için."""
    if store is None:
        return False
    return (
        str(getattr(store, 'onboarding_source', '') or '') == DEMO_ONBOARDING_SOURCE
        and getattr(store, 'demo_converted_at', None) is None
        and str(getattr(store, 'status', '') or '').upper() in DEMO_ACCOUNT_STATUSES
    )


def is_demo_time_over(store, now=None) -> bool:
    """DEMO statüsünde ama bitiş tarihi geçmiş mi? (Gece görevi henüz EXPIRED yapmamış olabilir.)"""
    if not is_demo_status_store(store):
        return False
    expires = getattr(store, 'demo_expires_at', None)
    return bool(expires) and expires <= (now or timezone.now())


def demo_days_left(store, now=None) -> int:
    """Kalan tam gün (yukarı yuvarlanır); süresi dolmuşsa ya da bitiş yoksa 0."""
    expires = getattr(store, 'demo_expires_at', None)
    if not expires:
        return 0
    seconds = (expires - (now or timezone.now())).total_seconds()
    if seconds <= 0:
        return 0
    return int(-(-seconds // 86400))


def can_manage_demo_stores(user) -> bool:
    """Demo açma, listeleme, uzatma ve giriş bilgisini görme: yalnız platform yönetimi."""
    from apps.stores.access import can_view_all_stores
    return bool(getattr(user, 'is_authenticated', False)) and can_view_all_stores(user)
