# ============================================================================
# DOSYA: apps/banking/expense_views.py
# KONUM: Kuyum Plus (jewelery_project)
# VERSİYON: v1 — FAZ 61 (Hızlı Gider Modülü)
#
# Bu dosya /banks/expense/ prefix'i altında çalışan "Hızlı Gider Girişi"
# modülünü besler. Mevcut bank_views.manual_expense endpoint'i tek satır
# girişi için kalır; bu modül toplu giriş + kategori CRUD + raporlama için
# yeni endpoint'leri sunar.
#
# View'lar:
#   1. expense_quick_index              — Hızlı giriş sayfası (HTML)
#   2. expense_bulk_save                — Toplu (N satır) atomik POST
#   3. expense_categories_index         — Kategori CRUD sayfası (HTML)
#   4. expense_categories_list          — DataTable JSON
#   5. expense_categories_options       — Aktif kategoriler (dropdown JSON)
#   6. expense_categories_save          — Yeni/güncelle (POST)
#   7. expense_categories_toggle        — Aktif/pasif toggle
#   8. expense_categories_delete        — Sil (sistem preseti silinemez)
#   9. expense_report_index             — Gider raporu sayfası (HTML)
#  10. expense_report_data              — Rapor JSON (kategori bazlı agregasyon)
#  11. expense_reverse                  — Tek gider iptali (REVERSAL)
#  12. expense_today_kpi                — FAZ 65: Hızlı giriş üst KPI (read-only JSON)
#
# MİMARİ:
#   - Tüm yazımlar transaction.atomic ile sarılır.
#   - Bulk save: tek atomic blok içinde N satır → ya hepsi ya hiçbiri.
#   - Mevcut Payment / CashboxLedger / IncomeExpenseLedger zinciri
#     dokunulmadan kullanılır (FAZ 31 manuel_expense ile aynı pattern).
#   - Yeni IncomeExpenseLedger.expense_category FK opsiyonel doldurulur.
# ============================================================================

from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy as _lazy
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation

from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Count, Q, Sum
from django.http import HttpResponse, JsonResponse
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from apps.banking.models import (
    BankAccount,
    CashboxLedger,
    ExpenseCategory,
    IncomeExpenseLedger,
)
from apps.banking.exchange_rate_service import get_current_fx_rate
from apps.banking.services import FX_SENTINEL_MAP
from apps.settings.currency import get_store_primary_currency
from apps.process.models import Payment

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Side:
    """Gider ve gelir aynı zinciri yazar; yalnız yön ve adlar değişir. Adresler `income=True` ile geliri seçer."""
    kind: str           # ExpenseCategory.Kind ve Payment.payment_type
    entry_type: str
    sign: int           # kasaya etkisi
    prefix: str         # Payment.reference başı (DB'ye yazılır, dil bağımsız)
    note: str


EXPENSE = Side('EXPENSE', IncomeExpenseLedger.EntryType.OTHER_EXPENSE, -1, 'GIDER', 'Manuel gider')
INCOME = Side('INCOME', IncomeExpenseLedger.EntryType.OTHER_INCOME, 1, 'GELIR', 'Manuel gelir')


def side_of(income):
    return INCOME if income else EXPENSE


def _page(income, name):
    """Şablondaki adresler: giderle gelir aynı sayfayı kullanır."""
    return {'income': income, 'urls': {key: reverse(f"bank-management:{'income' if income else 'expense'}_{key}")
                                       for key in PAGE_URLS[name]}}


PAGE_URLS = {
    'quick': ('bulk_save', 'categories', 'categories_save', 'categories_options', 'today_kpi'),
    'categories': ('quick', 'categories_list', 'categories_save', 'categories_toggle', 'categories_delete'),
}

# Sistem preseti gider kategorisi adları (populate_expense_categories) seçili dilde gösterilir;
# mağazanın kendi eklediği adlar olduğu gibi kalır. DB'deki ad Türkçe kalır.
_PRESET_CAT_LABELS = {
    'Yemek': _lazy('Yemek'), 'Atölye': _lazy('Atölye'), 'Kargo': _lazy('Kargo'),
    'Kırtasiye': _lazy('Kırtasiye'), 'Personel': _lazy('Personel'), 'Kira': _lazy('Kira'),
    'Fatura': _lazy('Fatura'), 'Vergi': _lazy('Vergi'), 'Bakım': _lazy('Bakım'),
    'Temizlik': _lazy('Temizlik'), 'Yakıt': _lazy('Yakıt'), 'Diğer': _lazy('Diğer'),
}


def _cat_label(name):
    """Kategori adını gösterim için döndürür (preset ise çevrilir)."""
    return str(_PRESET_CAT_LABELS.get(name, name)) if name else name



# ──────────────────────────────────────────────────────
# YARDIMCILAR
# ──────────────────────────────────────────────────────

def _get_store(request):
    return getattr(request.user, 'store', None)


def _store_or_error(request):
    """Mağaza sağlamazsa JSON hata döner; aksi halde (store, None) döner."""
    store = _get_store(request)
    if not store:
        return None, JsonResponse(
            {'result': False, 'msg': _('Kullanıcıya bağlı mağaza bulunamadı.')},
            status=400,
        )
    return store, None


def _parse_decimal(raw, default=None):
    """Türkçe locale (virgül) desteği ile Decimal parse."""
    if raw is None or raw == '':
        return default
    try:
        return Decimal(str(raw).replace(',', '.').strip())
    except (InvalidOperation, ValueError):
        return None


def _fmt_amount(d):
    """Decimal'i 2 ondalıklı string'e döndürür (yuvarlama: HALF_UP)."""
    if d is None:
        return '0.00'
    return f"{Decimal(d).quantize(Decimal('0.01'))}"


# ════════════════════════════════════════════════════════════════════════════
# 1) HIZLI GİRİŞ SAYFASI (HTML)
# ════════════════════════════════════════════════════════════════════════════

@login_required(login_url='login')
def expense_quick_index(request, income=False):
    """Hızlı gider girişi sayfası. Kategoriler + aktif kasalar context'e gelir.

    UI: tek ekran defter benzeri arayüz; Tab/Enter/Ctrl+Enter klavye
    navigasyonu ile saniyeler içinde N satır girilebilir.
    """
    store = _get_store(request)
    if not store:
        return render(request, 'management/banks/expense_quick.html', {
            **_page(income, 'quick'),
            'categories': [],
            'accounts': [],
            'no_store': True,
        })

    categories = list(
        ExpenseCategory.objects.filter(store=store, is_active=True, kind=side_of(income).kind)
        .order_by('display_order', 'name')
        .values('id', 'name', 'short_code', 'icon', 'color_css')
    )
    accounts = list(
        BankAccount.objects.filter(
            store=store, is_active=True, is_deleted=False,
            is_inter_branch_transit_account=False,
        ).exclude(currency='FX')  # hızlı girişte döviz seçimi yok: döviz kasası listelenmez
        .order_by('account_type', 'name')
        .values('id', 'name', 'bank_name', 'account_type', 'currency')
    )

    # UUID'leri string'e çevir (template/JSON serializasyon için)
    for c in categories:
        c['id'] = str(c['id'])
        c['name'] = _cat_label(c['name'])
    for a in accounts:
        a['id'] = str(a['id'])

    ctx = {
        **_page(income, 'quick'),
        'categories_json': json.dumps(categories),
        'accounts_json': json.dumps(accounts),
        'categories': categories,
        'accounts': accounts,
        'no_store': False,
    }
    return render(request, 'management/banks/expense_quick.html', ctx)


class MissingRate(Exception):
    pass


def in_store_currency(store, amount, code):
    """Defter mağazanın ana parasıyla tutulur; döviz hesabının tutarı günün kuruyla çevrilir."""
    amount = amount.quantize(Decimal('0.01'))
    if code == get_store_primary_currency(store):
        return amount
    rate = get_current_fx_rate(code, store)
    if not rate:
        raise MissingRate(_('%(code)s kuru bulunamadı; tutar çevrilemedi.') % {'code': code})
    return (amount * rate).quantize(Decimal('0.01'))


def _book(request, store, payment, amount, code, description, *, sign, value, parent=None):
    """Kasa defteri satırı. REVERSAL bakiyede çıkış sayılır; bu yüzden iptal de karşı yönde INCOME/EXPENSE yazılır."""
    account = payment.bank_account
    balance = Decimal(str(account.get_balance(currency=code))) + sign * amount
    return CashboxLedger.objects.create(
        cashbox=account, store=store, amount=amount, currency=code, amount_eur_equivalent=value,
        movement_type=CashboxLedger.MovementType.INCOME if sign > 0 else CashboxLedger.MovementType.EXPENSE,
        exchange_rate=payment.exchange_rate, balance_snapshot=balance.quantize(Decimal('0.01')),
        related_payment=payment, parent=parent, description=description[:255], created_by=request.user,
        ip_address=request.META.get('REMOTE_ADDR') or None,
        user_agent=(request.META.get('HTTP_USER_AGENT') or '')[:512])


def write_entry(request, store, side, *, account, category, amount, description, currency=None):
    """Bir gelir/gider satırı: Payment, kasa defteri ve gelir/gider defteri. Çağıran atomic blok açar."""
    amount = amount.quantize(Decimal('0.01'))
    primary, own = get_store_primary_currency(store), account.currency or 'EUR'
    code = (currency or primary) if own == 'FX' else own
    value = in_store_currency(store, amount, code)
    label = category.name if category else 'Kategorisiz'  # DB'ye yazılır: dil bağımsız
    text = (f'{label}: {description}' if description else label)[:255]
    extra = {}
    if own == 'FX' and code != primary:
        extra = {'currency_amount': amount, 'exchange_rate': FX_SENTINEL_MAP.get(code, Decimal('0.09'))}
    elif own not in ('TRY', 'FX'):
        extra = {'currency_amount': amount, 'exchange_rate': Decimal('1')}
    payment = Payment.objects.create(
        payment_type=side.kind, amount=amount, is_output=side.sign < 0, bank_account=account, is_approved=True,
        reconciliation_status=Payment.ReconciliationStatus.NOT_REQUIRED, performed_by=request.user, notes=text,
        reference=((f'[{code}] ' if own == 'FX' else '') + f'{side.prefix}: {text}')[:100], **extra)
    _book(request, store, payment, amount, code, f'{side.note} — {text}', sign=side.sign, value=value)
    return IncomeExpenseLedger.objects.create(
        store=store, entry_type=side.entry_type, amount_eur=value, related_payment=payment, expense_category=category,
        description=text, created_by=request.user, ip_address=request.META.get('REMOTE_ADDR') or None,
        user_agent=(request.META.get('HTTP_USER_AGENT') or '')[:512])


# ════════════════════════════════════════════════════════════════════════════
# 2) TOPLU KAYIT (Atomik) — Bulk Save
# ════════════════════════════════════════════════════════════════════════════

@login_required(login_url='login')
@require_POST
@transaction.atomic
def expense_bulk_save(request, income=False):
    """N satırlık gider listesini tek atomic blokta yazar.

    POST body (JSON):
        {
          "entries": [
            {
              "account_id": "<uuid>",
              "category_id": "<uuid|null>",
              "amount": "220.00",
              "description": "Öğle yemeği",
              "currency": "TRY"        // opsiyonel; FX kasalarda zorunlu
            },
            ...
          ]
        }

    Kural: bir satır geçersizse HİÇBİR satır yazılmaz (atomic rollback).
    Yan etkiler her satır için (FAZ 31 patterni):
      • Payment(is_output=True, payment_type='EXPENSE')
      • CashboxLedger.EXPENSE
      • IncomeExpenseLedger.OTHER_EXPENSE (+ expense_category FK)
    """
    side = side_of(income)
    store, err = _store_or_error(request)
    if err:
        return err

    try:
        body = json.loads(request.body.decode('utf-8') or '{}')
    except (ValueError, UnicodeDecodeError):
        return JsonResponse(
            {'result': False, 'msg': _('Geçersiz JSON gövdesi.')}, status=400
        )

    entries = body.get('entries') or []
    if not isinstance(entries, list) or len(entries) == 0:
        return JsonResponse(
            {'result': False, 'msg': _('En az bir satır gereklidir.')},
            status=400,
        )

    # Aşırı büyük gönderim koruması (DoS engeli)
    if len(entries) > 200:
        return JsonResponse(
            {'result': False,
             'msg': _('Tek seferde en fazla 200 satır gönderilebilir.')},
            status=400,
        )

    # ──────────────────────────────────────────────────────
    # 1. Pre-Flight: tüm satırları doğrula (yazım yok henüz)
    # ──────────────────────────────────────────────────────
    cleaned_rows = []
    for idx, raw in enumerate(entries, start=1):
        if not isinstance(raw, dict):
            return JsonResponse({
                'result': False,
                'msg': _('Satır %(idx)s: geçersiz format.') % {'idx': idx},
                'row': idx,
            }, status=400)

        account_id = (raw.get('account_id') or '').strip()
        category_id = (raw.get('category_id') or '').strip() or None
        amount_raw = raw.get('amount')
        description = (raw.get('description') or '').strip()
        currency = (raw.get('currency') or '').strip().upper() or None

        if not account_id:
            return JsonResponse({
                'result': False,
                'msg': _('Satır %(idx)s: kasa seçilmedi.') % {'idx': idx},
                'row': idx,
            }, status=400)

        amount = _parse_decimal(amount_raw)
        if amount is None or not amount.is_finite() or amount < Decimal('0.01'):
            return JsonResponse({
                'result': False,
                'msg': _('Satır %(idx)s: tutar pozitif olmalıdır.') % {'idx': idx},
                'row': idx,
            }, status=400)

        if not description:
            # Kategori varsa ad yeter — açıklama opsiyonel
            description = ''

        account = BankAccount.objects.filter(
            id=account_id,
            store=store,
            is_deleted=False,
            is_active=True,
            is_inter_branch_transit_account=False,
        ).first()
        if not account:
            return JsonResponse({
                'result': False,
                'msg': _('Satır %(idx)s: kasa bulunamadı veya aktif değil.') % {'idx': idx},
                'row': idx,
            }, status=400)
        if account.currency == 'FX' and (not currency or currency == get_store_primary_currency(store)):
            return JsonResponse({
                'result': False,
                'msg': _('Satır %(idx)s: döviz kasası için para birimi belirtilmeli.') % {'idx': idx},
                'row': idx,
            }, status=400)

        category = None
        if category_id:
            category = ExpenseCategory.objects.filter(
                id=category_id, store=store, is_active=True, kind=side.kind,
            ).first()
            if not category:
                return JsonResponse({
                    'result': False,
                    'msg': _('Satır %(idx)s: kategori bulunamadı veya aktif değil.') % {'idx': idx},
                    'row': idx,
                }, status=400)

        # En az kategori veya açıklama dolu olmalı (boş satır engeli)
        if not category and not description:
            return JsonResponse({
                'result': False,
                'msg': _('Satır %(idx)s: kategori veya açıklama girilmelidir.') % {'idx': idx},
                'row': idx,
            }, status=400)

        cleaned_rows.append({
            'account': account,
            'category': category,
            'amount': amount,
            'description': description,
            'currency': currency,
        })

    # ──────────────────────────────────────────────────────
    # 2. Yazım: her satır için 3 katmanlı atomik yazım
    # ──────────────────────────────────────────────────────
    try:
        entries = [write_entry(request, store, side, **row) for row in cleaned_rows]
    except MissingRate as problem:
        transaction.set_rollback(True)
        return JsonResponse({'result': False, 'msg': str(problem)}, status=400)
    written_ids = [str(entry.id) for entry in entries]
    total_amount = sum((entry.amount_eur for entry in entries), Decimal('0'))

    log.info(
        side.kind + "_BULK_SAVE: store=%s rows=%s total=%s user=%s",
        store.id, len(cleaned_rows), total_amount, request.user.username,
    )

    return JsonResponse({
        'result': True,
        'msg': (
            _('%(len_cleaned_rows)s satır kaydedildi. Toplam: %(fmt_amount_total_amount)s €') % {'len_cleaned_rows': len(cleaned_rows), 'fmt_amount_total_amount': _fmt_amount(total_amount)}
        ),
        'count': len(cleaned_rows),
        'total_amount': _fmt_amount(total_amount),
        'ids': written_ids,
    })


# ════════════════════════════════════════════════════════════════════════════
# 3) KATEGORİ YÖNETİMİ — Sayfa + CRUD
# ════════════════════════════════════════════════════════════════════════════

@login_required(login_url='login')
def expense_categories_index(request, income=False):
    """Kategori yönetim sayfası (HTML)."""
    return render(request, 'management/banks/expense_categories.html', _page(income, 'categories'))


@login_required(login_url='login')
def expense_categories_list(request, income=False):
    """DataTable JSON: mağazanın tüm kategorileri (aktif + pasif)."""
    store, err = _store_or_error(request)
    if err:
        return err

    rows = []
    qs = ExpenseCategory.objects.filter(store=store, kind=side_of(income).kind).order_by(
        'display_order', 'name'
    )
    for c in qs:
        rows.append({
            'id': str(c.id),
            'name': c.name,
            'display_name': _cat_label(c.name),
            'short_code': c.short_code,
            'icon': c.icon,
            'color_css': c.color_css,
            'display_order': c.display_order,
            'is_active': c.is_active,
            'is_system_preset': c.is_system_preset,
            'created_on': timezone.localtime(c.created_on).strftime('%d.%m.%Y %H:%M') if c.created_on else '',
        })
    return JsonResponse({'result': True, 'data': rows})


@login_required(login_url='login')
def expense_categories_options(request, income=False):
    """Hızlı giriş dropdown'ı için aktif kategoriler (kısa JSON)."""
    store, err = _store_or_error(request)
    if err:
        return err

    rows = list(
        ExpenseCategory.objects.filter(store=store, is_active=True, kind=side_of(income).kind)
        .order_by('display_order', 'name')
        .values('id', 'name', 'short_code', 'icon', 'color_css')
    )
    for r in rows:
        r['id'] = str(r['id'])
        r['name'] = _cat_label(r['name'])
    return JsonResponse({'result': True, 'data': rows})


@login_required(login_url='login')
@require_POST
@transaction.atomic
def expense_categories_save(request, income=False):
    """Yeni kategori oluşturur veya mevcut kategoriyi günceller.

    POST:
        id            — UUID; boş ise yeni kategori
        name          — zorunlu
        short_code    — opsiyonel (max 10)
        icon          — opsiyonel (Bootstrap Icons)
        color_css     — opsiyonel
        display_order — opsiyonel (default 100)
    """
    store, err = _store_or_error(request)
    if err:
        return err

    cat_id = (request.POST.get('id') or '').strip() or None
    name = (request.POST.get('name') or '').strip()
    short_code = (request.POST.get('short_code') or '').strip()[:10]
    icon = (request.POST.get('icon') or '').strip()[:30]
    color_css = (request.POST.get('color_css') or '').strip()[:20]
    display_order_raw = (request.POST.get('display_order') or '').strip()

    if not name:
        return JsonResponse(
            {'result': False, 'msg': _('Kategori adı boş olamaz.')}, status=400
        )

    try:
        display_order = int(display_order_raw) if display_order_raw else 100
    except (ValueError, TypeError):
        display_order = 100
    if display_order < 0:
        display_order = 100

    # Yeni mi, güncelleme mi?
    if cat_id:
        cat = ExpenseCategory.objects.filter(id=cat_id, store=store, kind=side_of(income).kind).first()
        if not cat:
            return JsonResponse(
                {'result': False, 'msg': _('Kategori bulunamadı.')}, status=404
            )
        # Sistem preseti adı değiştirilemez (sadece görünüm + display_order)
        if cat.is_system_preset and cat.name != name:
            return JsonResponse({
                'result': False,
                'msg': _('Sistem preseti kategorinin adı değiştirilemez.'),
            }, status=400)

        # Aynı isimde başka kategori var mı? (kendisi hariç)
        dup = ExpenseCategory.objects.filter(
            store=store, name=name, kind=cat.kind,
        ).exclude(id=cat.id).exists()
        if dup:
            return JsonResponse({
                'result': False,
                'msg': _('Bu isimde başka bir kategori zaten var.'),
            }, status=400)

        cat.name = name
        cat.short_code = short_code
        cat.icon = icon
        cat.color_css = color_css
        cat.display_order = display_order
        cat.save(update_fields=[
            'name', 'short_code', 'icon', 'color_css',
            'display_order', 'updated_on',
        ])
        action = 'updated'
    else:
        # Yeni
        if ExpenseCategory.objects.filter(store=store, name=name, kind=side_of(income).kind).exists():
            return JsonResponse({
                'result': False,
                'msg': 'Bu isimde bir kategori zaten var.',
            }, status=400)

        cat = ExpenseCategory.objects.create(
            store=store,
            kind=side_of(income).kind,
            name=name,
            short_code=short_code,
            icon=icon,
            color_css=color_css,
            display_order=display_order,
            is_active=True,
            is_system_preset=False,
            created_by=request.user,
        )
        action = 'created'

    log.info(
        "FAZ61 EXPENSE_CATEGORY_%s: id=%s name=%s store=%s user=%s",
        action.upper(), cat.id, cat.name, store.id, request.user.username,
    )

    return JsonResponse({
        'result': True,
        'msg': 'Kategori kaydedildi.',
        'id': str(cat.id),
    })


@login_required(login_url='login')
@require_POST
@transaction.atomic
def expense_categories_toggle(request, income=False):
    """Kategoriyi aktif/pasif yapar."""
    store, err = _store_or_error(request)
    if err:
        return err

    cat_id = (request.POST.get('id') or '').strip()
    if not cat_id:
        return JsonResponse(
            {'result': False, 'msg': 'Kategori ID gerekli.'}, status=400
        )

    cat = ExpenseCategory.objects.filter(id=cat_id, store=store, kind=side_of(income).kind).first()
    if not cat:
        return JsonResponse(
            {'result': False, 'msg': _('Kategori bulunamadı.')}, status=404
        )

    cat.is_active = not cat.is_active
    cat.save(update_fields=['is_active', 'updated_on'])

    return JsonResponse({
        'result': True,
        'msg': _('Aktif yapıldı.') if cat.is_active else _('Pasif yapıldı.'),
        'is_active': cat.is_active,
    })


@login_required(login_url='login')
@require_POST
@transaction.atomic
def expense_categories_delete(request, income=False):
    """Kategoriyi siler. Sistem preseti veya bağlı ledger satırı varsa
    silmek yerine pasif yapılır.

    Kurallar:
        - is_system_preset=True → silme reddedilir, "Sadece pasif yapılabilir."
        - Bağlı IncomeExpenseLedger satırı varsa → silme reddedilir,
          kullanıcı pasif yapmaya yönlendirilir (mevcut raporlamayı korumak için).
        - Aksi halde hard delete.
    """
    store, err = _store_or_error(request)
    if err:
        return err

    cat_id = (request.POST.get('id') or '').strip()
    if not cat_id:
        return JsonResponse(
            {'result': False, 'msg': 'Kategori ID gerekli.'}, status=400
        )

    cat = ExpenseCategory.objects.filter(id=cat_id, store=store, kind=side_of(income).kind).first()
    if not cat:
        return JsonResponse(
            {'result': False, 'msg': _('Kategori bulunamadı.')}, status=404
        )

    if cat.is_system_preset:
        return JsonResponse({
            'result': False,
            'msg': 'Sistem preseti kategoriler silinemez. Pasif yapabilirsiniz.',
        }, status=400)

    has_entries = IncomeExpenseLedger.objects.filter(
        expense_category=cat
    ).exists()
    if has_entries:
        return JsonResponse({
            'result': False,
            'msg': (
                _('Bu kategoriye bağlı kayıt var. Geçmiş raporları korumak için silmek yerine pasif yapın.')
            ),
        }, status=400)

    cat.delete()
    return JsonResponse({'result': True, 'msg': 'Kategori silindi.'})


# ════════════════════════════════════════════════════════════════════════════
# 4) RAPOR — Sayfa + JSON
# ════════════════════════════════════════════════════════════════════════════

@login_required(login_url='login')
def expense_report_index(request):
    """Gider raporu sayfası (HTML)."""
    store = _get_store(request)
    accounts = []
    if store:
        accounts = list(
            BankAccount.objects.filter(
                store=store, is_active=True, is_deleted=False,
                is_inter_branch_transit_account=False,
            )
            .order_by('account_type', 'name')
            .values('id', 'name', 'account_type', 'currency')
        )
        for a in accounts:
            a['id'] = str(a['id'])

    ctx = {
        'accounts': accounts,
        'accounts_json': json.dumps(accounts),
    }
    return render(request, 'management/banks/expense_report.html', ctx)


@login_required(login_url='login')
def expense_report_data(request):
    """Tarih aralığı + filtre bazlı gider raporu (JSON).

    GET parametreleri:
        date_from   — YYYY-MM-DD (zorunlu)
        date_to     — YYYY-MM-DD (zorunlu)
        category_id — UUID (opsiyonel)
        account_id  — UUID (opsiyonel)

    Response:
        {
          "result": true,
          "summary": {"total_tl": "...", "count": N, "avg_tl": "..."},
          "by_category": [{"id":"<uuid|null>", "name":"...", "total_tl":"...","count":N}],
          "by_day": [{"date":"YYYY-MM-DD","total_tl":"...","count":N}],
          "rows": [{"id","date","category","description","amount_eur","payment_id"}]
        }
    """
    store, err = _store_or_error(request)
    if err:
        return err

    date_from_raw = (request.GET.get('date_from') or '').strip()
    date_to_raw = (request.GET.get('date_to') or '').strip()
    category_id = (request.GET.get('category_id') or '').strip() or None
    account_id = (request.GET.get('account_id') or '').strip() or None

    # Varsayılan: son 30 gün
    today = timezone.localdate()
    try:
        date_from = (
            datetime.strptime(date_from_raw, '%Y-%m-%d').date()
            if date_from_raw else today - timedelta(days=30)
        )
        date_to = (
            datetime.strptime(date_to_raw, '%Y-%m-%d').date()
            if date_to_raw else today
        )
    except ValueError:
        return JsonResponse(
            {'result': False, 'msg': _('Geçersiz tarih formatı (YYYY-MM-DD).')},
            status=400,
        )

    if date_from > date_to:
        date_from, date_to = date_to, date_from

    # Aralığı dahil edici hale getir
    range_end = datetime.combine(
        date_to, datetime.max.time()
    )
    range_start = datetime.combine(date_from, datetime.min.time())

    qs = IncomeExpenseLedger.objects.filter(
        store=store,
        entry_type=IncomeExpenseLedger.EntryType.OTHER_EXPENSE,
        is_reversed=False,
        created_on__gte=range_start,
        created_on__lte=range_end,
    )

    if category_id:
        qs = qs.filter(expense_category_id=category_id)
    if account_id:
        qs = qs.filter(related_payment__bank_account_id=account_id)

    qs = qs.select_related('expense_category', 'related_payment__bank_account')

    # ── Özet ──
    agg = qs.aggregate(total=Sum('amount_eur'), cnt=Count('id'))
    total_tl = agg['total'] or Decimal('0')
    cnt = agg['cnt'] or 0
    avg_tl = (total_tl / cnt) if cnt else Decimal('0')

    summary = {
        'total_tl': _fmt_amount(total_tl),
        'count': cnt,
        'avg_tl': _fmt_amount(avg_tl),
    }

    # ── Kategori bazlı agregasyon ──
    cat_rows = (
        qs.values(
            'expense_category_id',
            'expense_category__name',
            'expense_category__color_css',
            'expense_category__icon',
        )
        .annotate(total_tl=Sum('amount_eur'), cnt=Count('id'))
        .order_by('-total_tl')
    )
    by_category = []
    for r in cat_rows:
        by_category.append({
            'id': str(r['expense_category_id']) if r['expense_category_id'] else None,
            'name': _cat_label(r['expense_category__name']) or _('Kategorisiz'),
            'color_css': r['expense_category__color_css'] or '',
            'icon': r['expense_category__icon'] or '',
            'total_tl': _fmt_amount(r['total_tl'] or 0),
            'count': r['cnt'] or 0,
        })

    # ── Günlük dağılım ──
    from django.db.models.functions import TruncDate
    day_rows = (
        qs.annotate(d=TruncDate('created_on'))
        .values('d')
        .annotate(total_tl=Sum('amount_eur'), cnt=Count('id'))
        .order_by('d')
    )
    by_day = [
        {
            'date': r['d'].strftime('%Y-%m-%d') if r['d'] else '',
            'total_tl': _fmt_amount(r['total_tl'] or 0),
            'count': r['cnt'] or 0,
        }
        for r in day_rows
    ]

    # ── Detay satırları (limit 500) ──
    rows = []
    for entry in qs.order_by('-created_on')[:500]:
        cat_name = (
            _cat_label(entry.expense_category.name)
            if entry.expense_category_id else _('Kategorisiz')
        )
        cash_name = ''
        if entry.related_payment_id and entry.related_payment.bank_account_id:
            cash_name = entry.related_payment.bank_account.name
        rows.append({
            'id': str(entry.id),
            'date': timezone.localtime(entry.created_on).strftime('%d.%m.%Y %H:%M') if entry.created_on else '',
            'category': cat_name,
            'description': entry.description or '',
            'amount_eur': _fmt_amount(entry.amount_eur),
            'cashbox': cash_name,
            'payment_id': (
                str(entry.related_payment_id)
                if entry.related_payment_id else None
            ),
        })

    return JsonResponse({
        'result': True,
        'date_from': date_from.strftime('%Y-%m-%d'),
        'date_to': date_to.strftime('%Y-%m-%d'),
        'summary': summary,
        'by_category': by_category,
        'by_day': by_day,
        'rows': rows,
    })


# ════════════════════════════════════════════════════════════════════════════
# 5) DÜZELTME VE İPTAL
# ════════════════════════════════════════════════════════════════════════════

def _manual_entry(request, store, side):
    """(kayıt, hata). Yalnız elle girilmiş, iptal edilmemiş ve kasası belli kayıt değiştirilebilir."""
    try:
        entry = IncomeExpenseLedger.objects.select_for_update(of=('self',)).select_related(
            'related_payment__bank_account', 'expense_category').filter(
            id=request.POST.get('entry_id') or None, store=store).first()
    except ValidationError:
        entry = None
    status, problem = 400, None
    if entry is None:
        status, problem = 404, _('Kayıt bulunamadı.')
    elif entry.entry_type != side.entry_type:
        problem = _('Sadece elle girilen kayıtlar bu ekrandan değiştirilebilir.')
    elif entry.is_reversed:
        problem = _('Bu kayıt zaten iptal edilmiş.')
    elif entry.related_customer_ledger_id:
        problem = _('Müşteri carisine bağlı kayıtlar buradan iptal edilemez. Mevcut iptal akışını kullanın.')
    elif not entry.related_payment or not entry.related_payment.bank_account:
        problem = _('Bu kayıt bir kasaya bağlı değil; değiştirilemez.')
    return entry, problem and JsonResponse({'result': False, 'msg': problem}, status=status)


def _undo(request, store, side, entry):
    """Ödemeyi iptal eder, kasaya karşı satır yazar, defter satırını iptal işaretler."""
    payment = entry.related_payment
    if not payment.is_cancelled:
        original = CashboxLedger.objects.filter(related_payment=payment, parent__isnull=True).first()
        code = original.currency if original else payment.bank_account.currency
        _book(request, store, payment, payment.amount, code, f'İPTAL — {entry.description or side.note}',
              sign=-side.sign, value=entry.amount_eur, parent=original)
        payment.is_cancelled = True
        payment.cancelled_at = timezone.now()
        payment.save(update_fields=['is_cancelled', 'cancelled_at'])
    entry.is_reversed = True
    entry.save(update_fields=['is_reversed'])
    log.info('%s_REVERSE: entry=%s amount=%s user=%s', side.kind, entry.id, payment.amount, request.user.username)


@login_required(login_url='login')
@require_POST
@transaction.atomic
def expense_reverse(request, income=False):
    """Yanlış girilmiş kaydı iptal eder; kasa bakiyesi eski haline döner."""
    side = side_of(income)
    store, err = _store_or_error(request)
    if err:
        return err
    entry, err = _manual_entry(request, store, side)
    if err:
        return err
    _undo(request, store, side, entry)
    return JsonResponse({'result': True, 'msg': _('Kayıt iptal edildi; kasa bakiyesi düzeltildi.')})


@login_required(login_url='login')
@require_POST
@transaction.atomic
def expense_edit(request, income=False):
    """Kaydı düzeltir: eskisi iptal edilir, yenisi aynı tarihle yazılır. Defter satırı üzerine yazılmaz."""
    side = side_of(income)
    store, err = _store_or_error(request)
    if err:
        return err
    entry, err = _manual_entry(request, store, side)
    if err:
        return err

    def refuse(message):
        transaction.set_rollback(True)
        return JsonResponse({'result': False, 'msg': message}, status=400)

    if hasattr(entry, 'staff_bonus_payment'):
        return refuse(_('Bu kayıt bir prim ödemesi. Düzeltmek için iptal edip Personel Performansı ekranından yeniden ödeyin.'))

    amount = _parse_decimal(request.POST.get('amount'))
    if amount is None or not amount.is_finite() or amount < Decimal('0.01'):
        return refuse(_('Tutar pozitif olmalıdır.'))
    old = entry.related_payment
    try:
        account = BankAccount.objects.filter(
            id=request.POST.get('account_id') or old.bank_account_id, store=store, is_deleted=False, is_active=True,
            is_inter_branch_transit_account=False).first()
        category = ExpenseCategory.objects.filter(
            id=request.POST.get('category_id') or None, store=store, kind=side.kind).first()
    except ValidationError:
        account = category = None
    if account is None:
        return refuse(_('Hesap bulunamadı veya aktif değil.'))
    if request.POST.get('category_id') and category is None:
        return refuse(_('Kategori bulunamadı.'))
    description = (request.POST.get('description') or '').strip()
    if not category and not description:
        return refuse(_('Kategori veya açıklama girilmelidir.'))
    currency = None
    if account.currency == 'FX':
        booked = CashboxLedger.objects.filter(related_payment=old, parent__isnull=True).first()
        if account.pk != old.bank_account_id or booked is None:
            return refuse(_('Döviz kasasına taşınamaz; kaydı iptal edip kasadan yeniden girin.'))
        currency = booked.currency
    _undo(request, store, side, entry)
    try:
        fresh = write_entry(request, store, side, account=account, category=category, amount=amount,
                            description=description, currency=currency)
    except MissingRate as problem:
        return refuse(str(problem))
    # Düzeltme eski günün kaydıdır; gün toplamları bugüne kaymaz.
    IncomeExpenseLedger.objects.filter(pk=fresh.pk).update(created_on=entry.created_on)
    Payment.objects.filter(pk=fresh.related_payment_id).update(date=old.date)
    return JsonResponse({'result': True, 'msg': _('Kayıt düzeltildi.'), 'id': str(fresh.pk)})


# ════════════════════════════════════════════════════════════════════════════
# 6) BUGÜNKÜ ÖZET KPI (FAZ 65 — Hızlı Giriş Üst Başlık)
# ════════════════════════════════════════════════════════════════════════════

@login_required(login_url='login')
def expense_today_kpi(request, income=False):
    """Hızlı giriş sayfasının üst KPI satırı için anlık özet (read-only).

    Hesaplananlar (sadece is_reversed=False kayıtlar):
      - Bugün toplam tutar + satır sayısı
      - Bu ay toplam tutar + satır sayısı
      - Bu ay en yüksek kategori (ad + tutar)

    Response:
        {
          "result": true,
          "today": {"total_tl": "...", "count": N},
          "month": {"total_tl": "...", "count": N},
          "top_category": {"name": "...", "total_tl": "..."} | null
        }
    """
    store, err = _store_or_error(request)
    if err:
        return err

    today = timezone.localdate()
    month_start = today.replace(day=1)

    today_start = datetime.combine(today, datetime.min.time())
    today_end = datetime.combine(today, datetime.max.time())
    month_start_dt = datetime.combine(month_start, datetime.min.time())

    base_qs = IncomeExpenseLedger.objects.filter(
        store=store,
        entry_type=side_of(income).entry_type,
        related_customer_ledger__isnull=True,
        is_reversed=False,
    )

    today_qs = base_qs.filter(
        created_on__gte=today_start,
        created_on__lte=today_end,
    )
    today_agg = today_qs.aggregate(total=Sum('amount_eur'), cnt=Count('id'))

    month_qs = base_qs.filter(created_on__gte=month_start_dt)
    month_agg = month_qs.aggregate(total=Sum('amount_eur'), cnt=Count('id'))

    top_cat_row = (
        month_qs.values('expense_category__name')
        .annotate(total_tl=Sum('amount_eur'))
        .order_by('-total_tl')
        .first()
    )
    top_category = None
    if top_cat_row and top_cat_row.get('total_tl'):
        top_category = {
            'name': _cat_label(top_cat_row.get('expense_category__name')) or _('Kategorisiz'),
            'total_tl': _fmt_amount(top_cat_row['total_tl']),
        }

    return JsonResponse({
        'result': True,
        'today': {
            'total_tl': _fmt_amount(today_agg['total'] or 0),
            'count': today_agg['cnt'] or 0,
        },
        'month': {
            'total_tl': _fmt_amount(month_agg['total'] or 0),
            'count': month_agg['cnt'] or 0,
        },
        'top_category': top_category,
    })
