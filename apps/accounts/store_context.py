"""Şube değiştirme: kullanıcı erişimi olan bir şubeye geçince o istekte request.user.store o şube olur.

Seçim imzalı bir çerezde durur; oturuma yazılsaydı aynı anda çalışan başka bir istek eski seçimi geri yazabilirdi.
Çerez yetki vermez: erişim her istekte UserStoreAccess üzerinden yeniden denetlenir.
"""
from django.conf import settings
from django.db.models import Q

COOKIE = 'kp_store'


def get_active_store(request):
    user = getattr(request, 'user', None)
    return user.store if user is not None and user.is_authenticated else None


def get_accessible_stores(user):
    """Kullanıcının girebileceği aktif mağazalar: kendi mağazası ve erişimi olan şubeler."""
    from apps.stores.models import Stores
    if user is None or not user.is_authenticated:
        return Stores.objects.none()
    return (Stores.objects.filter(Q(pk=user.home_store_id) | Q(user_accesses__user=user, user_accesses__is_active=True),
                                  is_deleted=False)
            .distinct().order_by('-branch_type', 'title'))


def switchable_stores(user):
    """Üst çubuktan geçilebilecek mağazalar; yalnız aynı firmanın açık şubeleri."""
    stores = get_accessible_stores(user)
    home = user.home_store if user.is_authenticated else None
    if home is None or not home.company_id:
        return stores.none()
    return stores.filter(Q(pk=home.pk) | Q(company_id=home.company_id)).exclude(status__in=('SUSPENDED', 'EXPIRED'))


def enter_chosen_store(request):
    """Çerezdeki şubeye geçer; erişim kalktıysa kullanıcı kendi mağazasında kalır."""
    if COOKIE not in request.COOKIES or not request.user.is_authenticated:
        return
    owner, _colon, store_id = request.get_signed_cookie(COOKIE, '').partition(':')
    user = request.user
    if owner != str(user.pk) or not user.store_id or store_id == str(user.store_id):
        return
    store = switchable_stores(user).filter(pk=store_id).first()
    if store is not None:
        access = user.store_accesses.select_related('role').get(store=store)
        user.enter_store(store, access.role)


def choose_store(response, user, store):
    if store.pk == user.home_store_id:
        response.delete_cookie(COOKIE)
    else:
        response.set_signed_cookie(COOKIE, f'{user.pk}:{store.pk}', httponly=True, samesite='Lax',
                                   secure=settings.SESSION_COOKIE_SECURE)
    return response
