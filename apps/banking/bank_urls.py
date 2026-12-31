from django.urls import path

from apps.banking.bank_views import *
# FAZ 61: Hızlı Gider Modülü endpoint'leri (yeni ayrı modül)
from apps.banking import expense_views
from apps.banking.cash_board import cash_board
from apps.roles.decorators import MENU_CASH, menu_required

# Kasa ekranları ve işlemleri, rolünde "Kasa Yönetimi" menüsü açık olanlara
cash = menu_required(MENU_CASH)

app_name = 'bank-management'

urlpatterns = [
    # Ana liste
    path('', cash(bank_management_index), name='index'),
    path('get-all', cash(bank_management_get_all), name='get_all'),
    path('board', cash(cash_board), name='board'),

    # Konsolide rapor (tum kasalarin genel durumu)
    path('consolidated', cash(bank_consolidated_report), name='consolidated'),

    # Banka hesap CRUD (banking/index.html'den tasindi)
    path('save', cash(save_bank_account), name='save'),
    path('delete', cash(delete_bank_account), name='delete'),

    # FAZ 18.2: Hızlı kasa oluşturma (ödeme akışı sırasında)
    path('quick-create', cash(quick_create_account), name='quick_create'),

    # Kasa arasi transfer (virman)
    path('transfer', cash(bank_transfer_view), name='transfer'),
    path('transfer-detail/<uuid:payment_id>/', cash(bank_transfer_detail), name='transfer_detail'),

    # Gunluk kapanıs (Z-raporu)
    path('daily-close', cash(daily_close_view), name='daily_close'),
    path('<uuid:account_id>/daily-closes', cash(daily_close_list), name='daily_close_list'),

    # FAZ 18: Bekleyen İşlemler (Onaylı Kasa)
    path('pending-payments', cash(pending_payments_list), name='pending_payments'),
    path('approve-payment', cash(approve_payment), name='approve_payment'),
    path('reject-payment', cash(reject_payment), name='reject_payment'),

    # FAZ 19: Bakiye Düzeltme / Açılış Fişi
    path('adjustment', cash(adjustment_payment), name='adjustment'),

    # FAZ 31 / BUG-3: Manuel Gider Girişi (tek satır, eski endpoint — korunur)
    path('manual-expense', cash(manual_expense), name='manual_expense'),

    # ────────────────────────────────────────────────────────────────
    # FAZ 61: Hızlı Gider Modülü
    # ────────────────────────────────────────────────────────────────

    # Hızlı giriş (toplu satır + klavye navigasyonu)
    path('expense/quick/', cash(expense_views.expense_quick_index), name='expense_quick'),
    path('expense/bulk-save', cash(expense_views.expense_bulk_save), name='expense_bulk_save'),

    # Kategori yönetimi
    path('expense/categories/', cash(expense_views.expense_categories_index), name='expense_categories'),
    path('expense/categories/list', cash(expense_views.expense_categories_list), name='expense_categories_list'),
    path('expense/categories/options', cash(expense_views.expense_categories_options), name='expense_categories_options'),
    path('expense/categories/save', cash(expense_views.expense_categories_save), name='expense_categories_save'),
    path('expense/categories/toggle', cash(expense_views.expense_categories_toggle), name='expense_categories_toggle'),
    path('expense/categories/delete', cash(expense_views.expense_categories_delete), name='expense_categories_delete'),

    # Raporlama
    path('expense/report/', cash(expense_views.expense_report_index), name='expense_report'),
    path('expense/report/data', cash(expense_views.expense_report_data), name='expense_report_data'),

    # İptal (REVERSAL)
    path('expense/reverse', cash(expense_views.expense_reverse), name='expense_reverse'),
    path('expense/edit', cash(expense_views.expense_edit), name='expense_edit'),

    # İşletme geliri: giderin aynası, aynı görünümler
    path('income/quick/', cash(expense_views.expense_quick_index), {'income': True}, name='income_quick'),
    path('income/categories/', cash(expense_views.expense_categories_index), {'income': True}, name='income_categories'),
    path('income/bulk-save', cash(expense_views.expense_bulk_save), {'income': True}, name='income_bulk_save'),
    path('income/categories/list', cash(expense_views.expense_categories_list), {'income': True}, name='income_categories_list'),
    path('income/categories/options', cash(expense_views.expense_categories_options), {'income': True}, name='income_categories_options'),
    path('income/categories/save', cash(expense_views.expense_categories_save), {'income': True}, name='income_categories_save'),
    path('income/categories/toggle', cash(expense_views.expense_categories_toggle), {'income': True}, name='income_categories_toggle'),
    path('income/categories/delete', cash(expense_views.expense_categories_delete), {'income': True}, name='income_categories_delete'),
    path('income/reverse', cash(expense_views.expense_reverse), {'income': True}, name='income_reverse'),
    path('income/edit', cash(expense_views.expense_edit), {'income': True}, name='income_edit'),
    path('income/today-kpi', cash(expense_views.expense_today_kpi), {'income': True}, name='income_today_kpi'),


    # FAZ 65: Hızlı giriş üst KPI (today + month + top_category)
    path('expense/today-kpi', cash(expense_views.expense_today_kpi), name='expense_today_kpi'),

    # Detay sayfasi
    path('<uuid:account_id>/', cash(bank_management_detail), name='detail'),
    path('<uuid:account_id>/payments', cash(bank_management_payments), name='detail_payments'),
    path('<uuid:account_id>/export', cash(bank_management_export), name='export'),
]
