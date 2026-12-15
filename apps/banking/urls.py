from django.urls import path
from apps.banking.views import *
from apps.roles.decorators import MENU_BANK, MENU_CASH, MENU_WHOLESALE, menu_required

# Banka ekranları ve işlemleri, rolünde "Banka İşlemleri" menüsü açık olanlara.
# Satış ekranlarının kullandığı hesap listesi ve komisyon hesabı herkese açık kalır.
bank = menu_required(MENU_BANK)
cash_or_bank = menu_required(MENU_CASH, MENU_BANK)
balances = menu_required(MENU_CASH, MENU_BANK, MENU_WHOLESALE)

app_name = 'banking'

urlpatterns = [
    # Ana Sayfa
    path('index', bank(banking_index), name='index'),

    # DataTables — tüm hareketleri JSON
    path('get-all', bank(get_all_transactions), name='get_all'),

    # Mysoft'tan hareketleri çek ve otomatik eşleştir
    path('sync', bank(sync_transactions), name='sync'),

    # Tüm bekleyen hareketleri toplu otomatik eşleştir
    path('auto-match', bank(auto_match_transactions), name='auto_match'),

    # Tek hareketi cari / faturaya eşleştir
    path('match', bank(match_transaction), name='match'),

    # Eşleşmeyi kaldır
    path('unmatch', bank(unmatch_transaction), name='unmatch'),

    # Mysoft tarafında okundu işaretle
    path('mark-read', bank(mark_as_read), name='mark_read'),

    # Tek tıkla e-fatura oluştur
    path('create-invoice', bank(create_invoice_from_transaction), name='create_invoice'),

    # Cari öneri (AJAX autocomplete için)
    path('suggest-customer', bank(suggest_customer_for_transaction), name='suggest_customer'),

    # Banka Hesapları CRUD
    path('bank-accounts', get_bank_accounts, name='bank_accounts'),
    path('fx-breakdown', balances(get_fx_breakdown), name='fx_breakdown'),
    path('bank-accounts/save', bank(save_bank_account), name='bank_accounts_save'),
    path('bank-accounts/delete', bank(delete_bank_account), name='bank_accounts_delete'),

    # e-Süreç Entegrasyon Ayarları (FAZ 2)
    path('settings', bank(integration_settings), name='settings'),

    # POS Komisyon Yönetimi (FAZ 4)
    path('commission-rates/get', cash_or_bank(get_commission_rates), name='commission_rates_get'),
    path('commission-rates/save', cash_or_bank(save_commission_rate), name='commission_rates_save'),
    path('commission-rates/delete', cash_or_bank(delete_commission_rate), name='commission_rates_delete'),
    path('commission/calculate', calculate_commission_preview, name='commission_calculate'),
    path('commission/report', bank(commission_report), name='commission_report'),

    # Mutabakat / Reconciliation (FAZ 3)
    path('reconcile/run-all', bank(reconcile_run_all), name='reconcile_run_all'),
    path('reconcile/manual-match', bank(reconcile_manual_match), name='reconcile_manual_match'),
    path('reconcile/summary', bank(reconcile_summary), name='reconcile_summary'),
    path('reconcile/payments', bank(reconcile_payments_list), name='reconcile_payments_list'),
]
