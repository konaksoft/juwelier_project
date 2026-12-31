"""Sol menünün tek listesi: gruplar, sıra, ikon, başlık, adres, yetki ve seçili sayfa.

Ana sayfaların sol menüsü (management/base.html) ve işlem ekranlarındaki ikon şeridi
(transactions_board/_pos_icon_rail.html) bu listeden çizilir. Yeni bir sayfa menüye yalnız buradan eklenir.
Gruplar ve sıra Türkiye sürümünün menüsüyle aynıdır. Raporlar ve İşlem Özetleri, orada olduğu gibi üst çubuktadır.

Adresi projede tanımlı olmayan satır çizilmez, hiçbir satırı görünmeyen grup da çizilmez.
"""
from dataclasses import dataclass, replace
from typing import Callable, Optional, Tuple

from django.urls import NoReverseMatch, reverse
from django.utils.translation import gettext_lazy as _, pgettext_lazy

from apps.roles.decorators import (
    MENU_BANK, MENU_BARCODE, MENU_BRACELETS, MENU_CASH, MENU_COUNTS, MENU_CUSTODY, MENU_CUSTOMERS, MENU_DASHBOARD,
    MENU_FAST, MENU_OPERATIONS, MENU_PRODUCTS, MENU_REPAIRS, MENU_RETAIL, MENU_SCRAPS, MENU_STORE, MENU_SUPPLIERS, MENU_SUPPORTS,
    MENU_WHOLESALE, MENU_WORKSHOPS, has_menu,
)


# ── Kim görür ────────────────────────────────────────────────────────────────

def everyone(user):
    return True


def superuser(user):
    return user.is_superuser


def platform(user):
    from apps.stores.access import can_view_all_stores
    return can_view_all_stores(user)


def menus(*codes):
    """Kodlardan en az biri kullanıcıya açık (süper yönetici hepsini görür)."""
    def allowed(user):
        from apps.roles.templatetags.role_tags import menu_allowed
        return any(menu_allowed(user, code) for code in codes)
    return allowed


def every(*rules):
    return lambda user: all(rule(user) for rule in rules)


def has_store(user):
    return bool(user.store_id)


# ── Sabit olmayan adresler ───────────────────────────────────────────────────

def _unbarcoded_url(user):
    """Hurda ve bilezik sayfaları birbirine sekmeyle bağlıdır; kullanıcının açabildiği ilk sayfaya gider."""
    return reverse('scraps:index' if menus(MENU_SCRAPS)(user) else 'bracelets:index')


def _in_branch_network(user):
    return has_store(user) and (user.store.parent_store_id is not None or user.store.child_branches.exists())


def _warehouses(user):
    from apps.warehouses.scope import can_open
    return can_open(user)


def _store_settings_url(user):
    return reverse('stores:store-detail', args=[user.store_id]) if user.store_id else reverse('stores:index')


def _income_expense_url(user):
    return reverse('reports:expenses') + '?kind=all'


@dataclass(frozen=True)
class Leaf:
    key: str
    title: str
    icon: str
    url_name: str
    allowed: Callable = everyone
    # Seçili görünmesini sağlayan sayfalar: 'uygulama' ya da 'uygulama:adres-adı' (adres adı önceliklidir)
    active: Tuple[str, ...] = ()
    url: Optional[Callable] = None


@dataclass(frozen=True)
class Group:
    key: str
    title: str = ''
    icon: str = ''
    leaves: Tuple[Leaf, ...] = ()

    @property
    def standalone(self):
        """Başlıksız grup: satırları menünün en üst seviyesinde durur (Anasayfa, Çıkış)."""
        return not self.title


SIDEBAR = (
    Group('home', leaves=(
        Leaf('home', _('Anasayfa'), 'fa-solid fa-house', 'accounts:profile', active=('accounts:profile',)),
    )),
    Group('islemler', _('İşlemler'), 'fa-solid fa-bolt', (
        Leaf('fast', _('Hızlı İşlem'), 'fa-solid fa-bolt', 'transactions-board:fast-index',
             menus(MENU_FAST), ('transactions-board:fast-index',)),
        Leaf('retail', _('Perakende İşlem'), 'fa-solid fa-store', 'transactions-board:retail-index',
             menus(MENU_RETAIL), ('transactions-board:retail-index',)),
        Leaf('wholesale', _('Toptan İşlem'), 'fa-solid fa-warehouse', 'transactions-board:wholesale-index',
             menus(MENU_WHOLESALE), ('transactions-board:wholesale-index',)),
        Leaf('operations', _('İşlemler'), 'fa-solid fa-clipboard-check', 'transactions-board:operations-index',
             menus(MENU_OPERATIONS), ('transactions-board:operations-index', 'process')),
    )),
    Group('urun', _('Ürün Yönetimi'), 'fa-solid fa-cubes', (
        Leaf('products', _('Sarrafiye ve Döviz'), 'fa-solid fa-boxes-stacked', 'products:index',
             menus(MENU_PRODUCTS), ('products',)),
        Leaf('barcoded', _('Barkodlu Ürünler'), 'fa-solid fa-barcode', 'gold-purchases:index',
             menus(MENU_BARCODE), ('gold-purchases',)),
        Leaf('unbarcoded', _('Barkodsuz Ürünler'), 'fa-solid fa-gem', 'scraps:index',
             menus(MENU_SCRAPS, MENU_BRACELETS), ('scraps', 'bracelets'), _unbarcoded_url),
        Leaf('repairs', _('Ürün Tamir'), 'fa-solid fa-screwdriver-wrench', 'repairs:index',
             menus(MENU_REPAIRS), ('repairs',)),
        Leaf('counts', _('Sayım'), 'fa-solid fa-hourglass', 'counts:index', menus(MENU_COUNTS), ('counts',)),
    )),
    Group('cari', _('Cari Yönetimi'), 'fa-solid fa-users', (
        Leaf('customers', _('Müşteriler'), 'fa-solid fa-user-group', 'customers:index',
             menus(MENU_CUSTOMERS), ('customers',)),
        Leaf('suppliers', _('Tedarikçiler'), 'fa-solid fa-truck', 'suppliers:index',
             menus(MENU_SUPPLIERS), ('suppliers',)),
        Leaf('customer_orders', _('Siparişler'), 'fa-solid fa-clipboard-list', 'customer_orders:index',
             menus(MENU_RETAIL, MENU_CUSTOMERS), ('customer_orders',)),
        Leaf('custody', _('Emanet Yönetimi'), 'fa-solid fa-handshake', 'custody:index',
             menus(MENU_CUSTODY), ('custody',)),
    )),
    Group('magaza', _('Mağaza Yönetimi'), 'fa-solid fa-shop', (
        Leaf('store_settings', _('Mağaza Yönetimi'), 'fa-solid fa-store', 'stores:store-detail', menus(MENU_STORE),
             ('stores:store-detail', 'stores:store-roles-list', 'stores:store-role-create',
              'stores:store-role-update', 'accounts:detail'), _store_settings_url),
        Leaf('branches', _('Şube Yönetimi'), 'fa-solid fa-diagram-project', 'stores:branches',
             lambda user: _in_branch_network(user) and has_menu(user, MENU_STORE), ('stores:branches', 'stores:branch')),
        # Sayfa da rolde bu kodu arar; menu_allowed mağaza paketine baktığı için burada kullanılmaz
        Leaf('store_transfers', _('Şubeler Arası Transfer'), 'fa-solid fa-arrows-left-right', 'store_transfers:index',
             lambda user: has_menu(user, 'STORE_TRANSFERS_TRANSFER_INDEX'), ('store_transfers',)),
        Leaf('warehouses', _('Depo / Gişe Yönetimi'), 'fa-solid fa-warehouse', 'warehouses:index',
             _warehouses, ('warehouses',)),
        Leaf('workshops', _('Atölyeler'), 'fa-solid fa-industry', 'workshops:index',
             menus(MENU_WORKSHOPS), ('workshops',)),
    )),
    Group('finans', _('Finans'), 'fa-solid fa-wallet', (
        Leaf('cashbox', _('Kasa Yönetimi'), 'fa-solid fa-vault', 'bank-management:index',
             menus(MENU_CASH), ('bank-management',)),
        Leaf('income_expense', _('Gelir-Gider'), 'fa-solid fa-scale-unbalanced', 'reports:expenses',
             every(has_store, menus(MENU_DASHBOARD), menus(MENU_CASH)),
             ('reports:expenses', *(f'bank-management:{kind}_{page}' for kind in ('income', 'expense')
                                    for page in ('quick', 'categories', 'report'))), _income_expense_url),
        Leaf('invoices', _('Faturalar'), 'fa-solid fa-file-invoice-dollar', 'invoices:index',
             every(has_store, menus(MENU_BANK)), ('invoices',)),
    )),
    Group('ayarlar', _('Ayarlar'), 'fa-solid fa-gear', (
        Leaf('supports', _('Destek Talepleri'), 'fa-solid fa-life-ring', 'supports:index',
             menus(MENU_SUPPORTS, 'ABC9007D'), ('supports',)),
        Leaf('supports_admin', _('Destek Talepleri (Admin)'), 'fa-solid fa-headset', 'supports:index',
             superuser, ('supports',)),
    )),
    Group('admin', _('Admin Yönetimi'), 'fa-solid fa-user-shield', (
        Leaf('whatsapp', 'Whatsapp', 'fa-solid fa-comment-dots', 'whatsapp:dashboard',
             menus('ABC9001D'), ('whatsapp',)),
        Leaf('roles', _('Rol Yönetimi'), 'fa-solid fa-user-shield', 'roles:index', menus('ABC9002D'), ('roles',)),
        Leaf('categories', _('Ürün Grupları'), 'fa-solid fa-layer-group', 'categories:index',
             platform, ('categories',)),
        Leaf('packages', _('Paketler'), 'fa-solid fa-boxes-packing', 'packages:index',
             menus('ABC9003D'), ('packages',)),
        Leaf('saas_modules', _('SaaS Modüller'), 'fa-solid fa-cubes', 'packages:module-index',
             menus('ABC9003D'), ('packages:module-index',)),
        Leaf('devices', _('Cihazlar'), 'fa-solid fa-microchip', 'devices:index', menus('ABC9004D'), ('devices',)),
        Leaf('staffs', _('Kullanıcılar'), 'fa-solid fa-users-gear', 'accounts:staffs-index',
             menus('ABC9005D'), ('accounts:staffs-index', 'accounts:staffs-detail')),
        Leaf('testimonials', _('Referanslar'), 'fa-solid fa-star', 'testimonials:index',
             menus('ABC9006D'), ('testimonials',)),
        Leaf('contracts', _('Sözleşmeler'), 'fa-solid fa-file-signature', 'contracts:index',
             menus('ABC9007D'), ('contracts',)),
        # ABC9008D mağaza yöneticisi rollerinde de var; paket siparişleri onlara görünmesin diye ABC9007D
        Leaf('orders', _('Siparişler'), 'fa-solid fa-cart-shopping', 'orders:index', menus('ABC9007D'), ('orders',)),
    )),
    Group('crm', 'CRM', 'fa-solid fa-briefcase', (
        Leaf('chambers', _('Dernekler'), 'fa-solid fa-building-ngo', 'chambers:index',
             every(platform, menus('CHAMBERS_INDEX_VIEW')), ('chambers',)),
        Leaf('stores', _('Firmalar'), 'fa-solid fa-building', 'stores:index',
             menus('ABC9010D'), ('stores:index', 'stores:detail')),
        Leaf('demo_stores', _('Demo Mağazalar'), 'fa-solid fa-flask-vial', 'stores:demo-list',
             platform, ('stores:demo-list',)),
        Leaf('proposals', _('Teklifler'), 'fa-solid fa-file-contract', 'proposals:index',
             menus('ABC9011D'), ('proposals',)),
        Leaf('leads', _('Potansiyel Müşteriler'), 'fa-solid fa-user-tag', 'leads:index',
             menus('ABC9012D'), ('leads',)),
        Leaf('lead_applications', _('Paket Başvuruları'), 'fa-solid fa-inbox', 'leads:applications',
             menus('ABC9012D'), ('leads:applications', 'leads:application-detail')),
        Leaf('contact_forms', _('İletişim'), 'fa-solid fa-address-book', 'contact-forms:index',
             menus('ABC9013D'), ('contact-forms',)),
    )),
    Group('oturum', leaves=(
        Leaf('logout', pgettext_lazy('oturum', 'Çıkış'), 'fa-solid fa-right-from-bracket', 'accounts:logout'),
    )),
)


# ── Çizim ────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class RenderedLeaf:
    key: str
    title: str
    icon: str
    url: str
    active: bool = False


@dataclass(frozen=True)
class RenderedGroup:
    key: str
    title: str
    icon: str
    standalone: bool
    leaves: Tuple[RenderedLeaf, ...]

    @property
    def open(self):
        return any(leaf.active for leaf in self.leaves)


def _match_score(leaf, app_name, view_name):
    if view_name in leaf.active:
        return 2
    return 1 if app_name in leaf.active else 0


def build_sidebar(request):
    """Kullanıcının göreceği menü. En fazla bir satır seçilidir: en dar eşleşen, eşitlikte listede ilk gelen."""
    cached = getattr(request, '_kp_sidebar', None)
    if cached is not None:
        return cached
    user = getattr(request, 'user', None)
    if user is None or not user.is_authenticated:
        return ()

    match = getattr(request, 'resolver_match', None)
    app_name, view_name = (match.app_name, match.view_name) if match else ('', '')
    groups, best, best_score = [], None, 0
    for group in SIDEBAR:
        leaves = []
        for leaf in group.leaves:
            if not leaf.allowed(user):
                continue
            try:
                url = leaf.url(user) if leaf.url else reverse(leaf.url_name)
            except NoReverseMatch:
                continue
            leaves.append(RenderedLeaf(leaf.key, leaf.title, leaf.icon, url))
            score = _match_score(leaf, app_name, view_name)
            if score > best_score:
                best, best_score = leaf.key, score
        if leaves:
            groups.append(RenderedGroup(group.key, group.title, group.icon, group.standalone, tuple(leaves)))

    built = tuple(
        replace(group, leaves=tuple(replace(leaf, active=leaf.key == best) for leaf in group.leaves))
        for group in groups)
    request._kp_sidebar = built
    return built
