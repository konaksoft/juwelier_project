"""Mağaza personelinin hangi bölümde işlem yapabileceği: rolündeki menülere göre.

Kural: personel yalnız menüsü rolünde açık olan bölümde kayıt ekler ve değiştirir. Silme, iptal, kar raporu,
personel listesi, mağaza ayarları ve WhatsApp gönderimi ayrıca Mağaza Yönetimi menüsünü ister.
Okuma istekleri (GET) burada yalnız GUARDED_READS içindeyse denetlenir; sayfaların kendi denetimi geçerlidir.
Konasoft personeli (is_staff; rolü role_required denetler) ve mağazası olmayan hesaplar bu dosyanın dışındadır.
"""
from apps.roles.decorators import (
    MENU_BARCODE, MENU_BRACELETS, MENU_CASH, MENU_COUNTS, MENU_CUSTODY, MENU_CUSTOMERS, MENU_DASHBOARD, MENU_FAST,
    MENU_OPERATIONS, MENU_PRODUCTS, MENU_REPAIRS, MENU_RETAIL, MENU_SCRAPS, MENU_STORE, MENU_SUPPLIERS,
    MENU_SUPPORTS, MENU_WHOLESALE, MENU_WORKSHOPS, has_menu,
)

SALES = (MENU_FAST, MENU_RETAIL, MENU_WHOLESALE)
RETAIL_SALES = (MENU_FAST, MENU_RETAIL)
CUSTOMER_FACING = (MENU_CUSTOMERS, MENU_REPAIRS, *SALES)

# Bölüm → kayıt ekleyip değiştirebilmek için rolde bulunması gereken menülerden biri
SECTION_MENUS = {
    'products': (MENU_PRODUCTS,),
    'gold-purchases': (MENU_BARCODE,),
    'scraps': (MENU_SCRAPS,),
    'bracelets': (MENU_BRACELETS,),
    'repairs': (MENU_REPAIRS,),
    'counts': (MENU_COUNTS,),
    'suppliers': (MENU_SUPPLIERS,),
    'workshops': (MENU_WORKSHOPS,),
    'customers': CUSTOMER_FACING,
    'custody': (MENU_CUSTODY, MENU_CUSTOMERS),
    'customer_orders': (MENU_RETAIL, MENU_CUSTOMERS),
    'process': SALES,
    'store_transfers': ('STORE_TRANSFERS_TRANSFER_INDEX',),
    'supports': (MENU_SUPPORTS,),
    'settings': (MENU_STORE,),
    'live_board': (MENU_STORE,),
    'whatsapp': (MENU_STORE,),
}

# Bölümünden farklı menü isteyen işlemler
VIEW_MENUS = {
    'process:add-process': RETAIL_SALES,
    'process:add-fast-process': RETAIL_SALES,
    'process:fast-checkout': RETAIL_SALES,
    'process:add_scrap_to_process': RETAIL_SALES,
    'process:add-bracelet-retail': RETAIL_SALES,
    'process:complete-process': RETAIL_SALES,
    'process:add-wholesale-process': (MENU_WHOLESALE,),
    'process:add-scrap-wholesale': (MENU_WHOLESALE,),
    'process:add-scrap-multi-wholesale': (MENU_WHOLESALE,),
    'process:add-bracelet-wholesale': (MENU_WHOLESALE,),
    'process:add-wholesale-cash-item': (MENU_WHOLESALE,),
    'process:complete-process-wholesale': (MENU_WHOLESALE,),
    'process:convert-debt': (MENU_WHOLESALE,),
    'process:open-binding': (MENU_WHOLESALE,),
    'process:supplier-cash-payment': (MENU_CASH,),
    'process:cancel_group': (MENU_OPERATIONS,),
    'process:cancel_row': (MENU_OPERATIONS,),
    # Kendi yarım satışını silmek satış ekranına açıktır; gerisini view denetler
    'process:delete': (MENU_STORE, *SALES),
    'customer_orders:procure': (MENU_WHOLESALE, MENU_STORE),
    'repairs:change-status-product': (MENU_REPAIRS, MENU_WORKSHOPS),
}

# Silme ve iptal: bölümün menüsüne ek olarak Mağaza Yönetimi gerekir
MANAGER_VIEWS = {
    'products:delete', 'products:delete_single',
    'gold-purchases:delete', 'gold-purchases:category_delete', 'gold-purchases:template_delete',
    'scraps:delete', 'scraps:pool_bulk_cancel', 'bracelets:delete', 'bracelets:pool_bulk_cancel',
    'repairs:delete', 'suppliers:delete', 'workshops:delete',
    'customers:delete', 'customers:cari-reverse', 'customers:cari-reverse-product-collection',
    'custody:delete', 'custody:reverse', 'custody:to_stock_reverse',
    'process:cancel_group', 'process:cancel_row',
    'customer_orders:cancel', 'customer_orders:cancel-item', 'customer_orders:cancel-remainder',
    'customer_orders:refund', 'customer_orders:reverse-payment', 'customer_orders:procure-cancel',
}

# Yazma isteği olmasa da denetlenen ekranlar
GUARDED_READS = {
    'process:ops_detail': (MENU_OPERATIONS,),
    'process:ops_export': (MENU_OPERATIONS,),
    'process:profit_report': (MENU_STORE,),
    'process:profit_report_pdf': (MENU_STORE,),
    'dashboard:generate_profit_report': (MENU_STORE,),
    'dashboard:generate-report': (MENU_DASHBOARD,),
    'accounts:get-all-accounts': (MENU_STORE,),
    'gold-purchases:get_all': (MENU_BARCODE,),
    'supports:get-customers': CUSTOMER_FACING,
    'customers:get-all': (MENU_CUSTOMERS,),
    'suppliers:get-all': (MENU_SUPPLIERS,),
}


def section_allows(user, view_name, method):
    """Mağaza kullanıcısının rolü bu isteğe izin veriyor mu?"""
    if user.is_superuser or user.is_staff or not user.store_id:
        return True
    if view_name in GUARDED_READS:
        return has_menu(user, *GUARDED_READS[view_name])
    if view_name in MANAGER_VIEWS and not has_menu(user, MENU_STORE):
        return False
    if method in ('GET', 'HEAD', 'OPTIONS') and view_name not in MANAGER_VIEWS:
        return True
    menus = VIEW_MENUS.get(view_name) or SECTION_MENUS.get(view_name.split(':')[0])
    return not menus or has_menu(user, *menus)
