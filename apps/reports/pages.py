"""Kendi sayfası olan raporlar: üst çubuktaki Raporlar menüsü, adresler ve yetki aynı listeden çıkar."""
from dataclasses import dataclass
from functools import wraps
from typing import Any

from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.shortcuts import redirect
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy as _lazy

from apps.accounts.store_context import get_accessible_stores
from apps.roles.decorators import (
    MENU_BANK, MENU_CASH, MENU_DASHBOARD, MENU_STORE, MENU_SUPPLIERS, has_menu,
)

from .access import has_package_permission
from .profit import PROFIT


@dataclass(frozen=True)
class Page:
    key: str
    title: Any
    icon: str
    menus: tuple = ()
    permission: str = ''
    # Üst çubuktaki menüde görünür mü? Diğerleri Rapor Merkezi'nden açılır.
    in_menu: bool = True
    many_stores: bool = False

    @property
    def url_name(self):
        return f'reports:{self.key}'


PAGES = {page.key: page for page in (
    Page('center', _lazy('Rapor Merkezi'), 'fa-file-lines'),
    Page('assets', _lazy('Varlık Raporu'), 'fa-coins', (MENU_CASH, MENU_BANK), PROFIT),
    Page('daily_stock', _lazy('Günlük Stok Hareketleri'), 'fa-right-left', (), PROFIT),
    Page('staff', _lazy('Personel Performansı'), 'fa-user-clock', (), PROFIT),
    Page('patron', _lazy('Patron Ekranı'), 'fa-chart-pie', (MENU_CASH, MENU_BANK), PROFIT),
    Page('balance', _lazy('Genel Bilanço'), 'fa-scale-balanced', (MENU_CASH, MENU_BANK), PROFIT),
    Page('activity', _lazy('Mağaza Aktivitesi'), 'fa-chart-line', (MENU_STORE,)),
    Page('branches', _lazy('Şube Özeti'), 'fa-diagram-project', (), PROFIT, many_stores=True),
    Page('day_end', _lazy('Gün Sonu Mutabakat'), 'fa-calendar-check', (MENU_CASH, MENU_BANK), in_menu=False),
    Page('expenses', _lazy('İşletme Giderleri'), 'fa-receipt', (MENU_CASH, MENU_BANK), in_menu=False),
    Page('supplier_cost', _lazy('Tedarikçi Alım ve Maliyet'), 'fa-truck-field', (MENU_SUPPLIERS,), PROFIT, in_menu=False),
    Page('supplier_cost_all', _lazy('Tüm Tedarikçiler Karşılaştırma'), 'fa-truck', (MENU_SUPPLIERS,), PROFIT,
         in_menu=False),
)}


def stores_of(user):
    """Kullanıcının raporlarını görebileceği mağazalar; kendi mağazası ilk sırada."""
    if not user.is_authenticated:
        return []
    stores = [user.store] if user.store_id else []
    return stores + [store for store in get_accessible_stores(user) if store.pk != user.store_id]


def pick_store(request):
    """?store=… ile seçilen mağaza. Erişimi olmayan mağaza istenirse kendi mağazası gelir."""
    stores = stores_of(request.user)
    wanted = request.GET.get('store') or ''
    return next((store for store in stores if str(store.pk) == wanted), stores[0] if stores else None)


def can_open_page(user, page):
    return (has_menu(user, MENU_DASHBOARD)
            and (not page.menus or has_menu(user, *page.menus))
            and (not page.permission or has_package_permission(user, page.permission))
            and (not page.many_stores or len(stores_of(user)) > 1))


def open_pages(user, menu_only=False):
    return [page for page in PAGES.values() if (page.in_menu or not menu_only) and can_open_page(user, page)]


def page_required(key):
    """Sayfanın ve sayfaya ait bütün veri/indirme uçlarının ortak kapısı."""
    page = PAGES[key]

    def decorate(view):
        @login_required(login_url='login')
        @wraps(view)
        def wrapped(request, *args, **kwargs):
            if can_open_page(request.user, page):
                return view(request, *args, **kwargs)
            if request.headers.get('X-Requested-With') == 'XMLHttpRequest' or 'json' in request.headers.get('Accept', ''):
                return JsonResponse({'result': False, 'msg': _('Bu rapor için yetkiniz yok.')}, status=403)
            return redirect('accounts:profile')
        return wrapped
    return decorate
