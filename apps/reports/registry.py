"""Bütün raporları kaydeder ve Rapor Merkezi'ndeki yerlerini verir."""
from dataclasses import dataclass, field
from typing import Any

from django.utils.translation import gettext_lazy as _lazy

from apps.roles.decorators import MENU_BARCODE, MENU_COUNTS, MENU_CUSTOMERS, MENU_DASHBOARD, MENU_RETAIL

from . import cash, depots, documented, documents, operations, parties, profit, stock  # noqa: F401  (raporları kaydeder)
from .engine import REGISTRY  # noqa: F401


@dataclass(frozen=True)
class Link:
    """Başka bir ekrana giden satır."""
    title: Any
    url_name: str
    icon: str
    menus: tuple


@dataclass(frozen=True)
class Group:
    title: Any
    items: tuple


@dataclass(frozen=True)
class Category:
    key: str
    title: Any
    subtitle: Any
    icon: str
    tone: str
    more: Any
    # 'key' : pencerede açılan rapor, 'page:key' : kendi sayfası olan rapor, Group ya da Link
    rows: tuple = field(default=())


CATEGORIES = (
    Category('profit', _lazy('Kâr ve Maliyet'), _lazy('Satış maliyetleri ve kârlılık raporları'), 'fa-chart-line', 'green',
             _lazy('Tüm Kâr Raporları'), (
                 'profit_all',
                 Group(_lazy('Ziynet / Bilezik / Hurda Kâr'), ('profit_ziynet', 'profit_bracelet', 'profit_gold', 'profit_scrap')),
                 'profit_barcode', 'profit_diamond', 'profit_watch')),
    Category('assets', _lazy('Varlık ve Stok'), _lazy('Stok, varlık ve bilanço raporları'), 'fa-cubes', 'blue',
             _lazy('Tüm Stok ve Varlık Raporları'), (
                 'page:assets', 'stock_diamond', 'stock_watch',
                 Group(_lazy('Genel Bilanço'), ('daily_profit', 'page:balance', 'assets')),
                 Group(_lazy('Stok Raporları'), (
                     'stock_now', 'stock_period', 'page:daily_stock', 'stock_moves',
                     Link(_lazy('Sayım Ekranı'), 'counts:index', 'fa-clipboard-list', (MENU_COUNTS,)),
                     'custody', 'warehouses',
                     Link(_lazy('Barkodlu Ürünler Ekranı'), 'gold-purchases:index', 'fa-barcode', (MENU_BARCODE,)))))),
    Category('cash', _lazy('Kasa ve Finans'), _lazy('Kasa, banka ve finansal raporlar'), 'fa-wallet', 'blue',
             _lazy('Tüm Finans Raporları'), (
                 Group(_lazy('Kasa / Banka Raporu'), ('cash_bank', 'bank_balance', 'cash_moves')),
                 'commission', 'currency',
                 Group(_lazy('İşletme Giderleri'), ('page:expenses', 'expenses')),
                 Group(_lazy('Gün Sonu Mutabakat'), ('page:day_end', 'day_end')),
                 'order_payments')),
    Category('customers', _lazy('Müşteri'), _lazy('Müşteri cari ve bakiye raporları'), 'fa-user-group', 'orange',
             _lazy('Tüm Müşteri Raporları'), ('customer_statement', 'customer_balances', 'top_customers')),
    Category('suppliers', _lazy('Tedarikçi'), _lazy('Tedarikçi ve alış raporları'), 'fa-truck', 'green',
             _lazy('Tüm Tedarikçi Raporları'), (
                 'supplier_balances', 'page:supplier_cost_all', 'page:supplier_cost', 'supplier_statement', 'supplier_cost')),
    Category('operations', _lazy('İşlemler'), _lazy('İşlem dökümü, sipariş ve atölye raporları'), 'fa-file-lines', 'red',
             _lazy('Tüm İşlem Raporları'), (
                 'processes', 'sales_by_product', 'purchases',
                 Group(_lazy('Siparişler'), (
                     'orders', 'order_items',
                     Link(_lazy('Siparişler Ekranı'), 'customer_orders:index', 'fa-clipboard-list',
                          (MENU_RETAIL, MENU_CUSTOMERS)))),
                 Group(_lazy('Tamir ve Atölye'), ('repairs', 'workshops')))),
    Category('staff', _lazy('Personel ve Mağaza'), _lazy('Personel ve mağaza aktivitesi'), 'fa-user', 'blue',
             _lazy('Tüm Personel ve Mağaza Raporları'), (
                 'page:staff', 'page:activity', 'page:patron', 'page:branches', 'staff', 'activity',
                 Link(_lazy('Raporlar ve Grafikler'), 'dashboard:index', 'fa-chart-simple', (MENU_DASHBOARD,)))),
    Category('control', _lazy('Muhasebe ve Kontrol'), _lazy('Fatura, KDV ve kontrol raporları'), 'fa-shield-halved', 'gold',
             _lazy('Tüm Kontrol Raporları'), (
                 Group(_lazy('Fatura Raporları'), ('invoices', 'invoice_vat', 'uninvoiced', 'stock_documented')),
                 'below_cost', 'cancelled', 'data_quality')),
)
