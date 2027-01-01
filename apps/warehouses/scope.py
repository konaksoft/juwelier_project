"""Kim hangi depoyu kullanır ve şu an hangi depoda çalışılıyor.

Mağaza yöneticisi bütün depoları kullanır. Personel atandığı depoları kullanır; hiçbir depoya atanmamışsa ana
depodan çalışır. Çalışılan depo imzalı çerezde durur, yetki vermez: her istekte yeniden denetlenir.
"""
from contextvars import ContextVar

from django.conf import settings

from apps.roles.decorators import MENU_STORE, has_menu
from apps.warehouses.models import Warehouse

COOKIE = 'kp_depot'
_request = ContextVar('warehouse_request', default=None)
_forced = ContextVar('warehouse_forced', default=None)


class WarehouseMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        token = _request.set(request)
        try:
            return self.get_response(request)
        finally:
            _request.reset(token)


class working_in:
    """``with working_in(depo):`` içindeki stok hareketleri o depoya yazılır (depo sayımı gibi)."""

    def __init__(self, warehouse):
        self.warehouse = warehouse

    def __enter__(self):
        self.token = _forced.set(self.warehouse)

    def __exit__(self, *_exc):
        _forced.reset(self.token)


def is_forced():
    return _forced.get() is not None


def warehouses(store):
    """Açık depolar, ana depo önce. Yalnız ana depo varsa boş: depolu çalışma kapalıdır."""
    if store is None:
        return []
    rows = list(Warehouse.objects.filter(store=store, is_active=True))
    return rows if len(rows) > 1 else []


def is_manager(user):
    return has_menu(user, MENU_STORE)


def usable(user, store):
    """Kullanıcının çalışabildiği depolar, ana depo ya da ilk atandığı depo önce."""
    rows = warehouses(store)
    if not rows or is_manager(user):
        return rows
    mine = set(user.warehouse_assignments.filter(warehouse__store=store).values_list('warehouse_id', flat=True))
    return [w for w in rows if w.pk in mine] or [w for w in rows if w.is_main]


def is_assigned(user, store):
    return user.warehouse_assignments.filter(warehouse__store=store, warehouse__is_active=True).exists()


def can_open(user):
    """Depo sayfasını yönetici ve bir depoya atanmış personel açar."""
    return bool(user.store_id) and (is_manager(user) or is_assigned(user, user.store_id))


def current(request):
    """Şu an çalışılan depo; depolu çalışma kapalıysa None."""
    if not hasattr(request, '_kp_warehouse'):
        request._kp_warehouse = None
        user = getattr(request, 'user', None)
        if user is not None and user.is_authenticated and user.store_id:
            choices = usable(user, user.store)
            chosen = request.get_signed_cookie(COOKIE, '')
            request._kp_warehouse = next((w for w in choices if f'{user.pk}:{w.pk}' == chosen),
                                         choices[0] if choices else None)
    return request._kp_warehouse


def choose(response, user, warehouse):
    response.set_signed_cookie(COOKIE, f'{user.pk}:{warehouse.pk}', httponly=True, samesite='Lax',
                               secure=settings.SESSION_COOKIE_SECURE)
    return response


def working_warehouse(store_id):
    """(depo, kullanıcı mı seçti). Ekrandan gelmeyen işlemlerde depo None'dır."""
    forced = _forced.get()
    if forced is not None:
        return forced, True
    request = _request.get()
    warehouse = current(request) if request is not None else None
    if warehouse is not None and warehouse.store_id == store_id:
        return warehouse, True
    return None, False


def order_accounts(request, accounts):
    """Ödeme ekranındaki hesaplar: çalışılan deponun kasası başta, başka deponun kasası yok.

    ``accounts`` BankAccount nesneleridir. Depoya bağlı olmayan hesaplar (banka, POS, ortak kasa) ana depoya aittir
    ve her depoda sonda durur.
    """
    warehouse = current(request)
    accounts = list(accounts)
    if warehouse is None:
        return accounts
    own = None if warehouse.is_main else warehouse.pk
    return [a for a in accounts if own and a.warehouse_id == own] + [a for a in accounts if a.warehouse_id is None]


def own_cash_account(accounts, store_id):
    """Birden fazla kasa arasından çalışılan deponunki; ana depoda depoya bağlı olmayan tek kasa."""
    warehouse, _chosen = working_warehouse(store_id)
    wanted = warehouse.pk if warehouse and not warehouse.is_main else None
    found = [a for a in accounts if a.warehouse_id == wanted] or [a for a in accounts if a.warehouse_id is None]
    return found[0] if len(found) == 1 else None
