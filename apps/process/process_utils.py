"""
Perakende ve toptan süreçleri için ortak utility fonksiyonları.
fast_views.py'den taşındı — Pavo/Invoice bağımlılığı olmayan saf yardımcılar.
"""
from django.utils.translation import gettext as _kpt
import logging
from decimal import Decimal, ROUND_HALF_UP

from django.core.exceptions import ValidationError

from apps.process.models import Payment
from apps.products.models import Products
from apps.settings.currency import get_store_primary_currency
from apps.settings.models import StoreConfiguration
from apps.banking.services import FXBalanceGuard

log = logging.getLogger(__name__)


def _dec(x, q='0.01'):
    try:
        return Decimal(str(x)).quantize(Decimal(q), rounding=ROUND_HALF_UP)
    except Exception:
        return Decimal('0.00')


def _get_store_config(user):
    store = getattr(user, 'store', None)
    if not store:
        return None
    config, _ = StoreConfiguration.objects.get_or_create(store=store)
    return config


def _get_exchange_rate_for_currency(currency_code, store):
    from apps.products.fx_rates import get_fx_rate
    if not currency_code:
        return Decimal('1')
    rate = get_fx_rate(store, currency_code)
    return rate.sale if rate else None


def _build_currency_extra(bank_account, amount_eur):
    if not bank_account:
        return {}
    acct_currency = getattr(bank_account, 'currency', 'TRY') or 'TRY'
    if acct_currency in ('TRY', get_store_primary_currency(bank_account.store)):
        return {}
    rate = _get_exchange_rate_for_currency(acct_currency, bank_account.store)
    if not rate or rate <= 0:
        return {}
    currency_amount = (amount_eur / rate).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    return {'currency_amount': currency_amount, 'exchange_rate': rate}


def _resolve_or_create_cash_account(store, currency='TRY'):
    from apps.banking.models import BankAccount

    if currency == 'TRY':
        qs = BankAccount.objects.filter(
            store=store, account_type='CASH', currency='TRY',
            is_active=True, is_deleted=False,
        )
        count = qs.count()
        if count == 0:
            new_account = BankAccount.objects.create(
                store=store, name='Merkez TRY Nakit Kasası',
                account_type='CASH', currency='TRY', is_active=True,
            )
            return new_account, 1
        if count == 1:
            return qs.first(), 1
        return None, count

    fx_qs = BankAccount.objects.filter(
        store=store, account_type='CASH', currency='FX',
        is_active=True, is_deleted=False,
    )
    fx_count = fx_qs.count()
    if fx_count == 0:
        new_account = BankAccount.objects.create(
            store=store, name='Merkez Döviz Kasası',
            account_type='CASH', currency='FX', is_active=True,
        )
        return new_account, 1
    if fx_count == 1:
        return fx_qs.first(), 1
    return None, fx_count


def _get_approval_status(user):
    store = getattr(user, 'store', None)
    if not store:
        return False
    try:
        return bool(store.config.is_safe_approval_required)
    except Exception:
        return False


def _process_currency_exchange(
    process_no, product, qty, unit_price, total_amount_eur,
    operation_type, user, needs_approval,
    try_bank_account_id=None, fx_bank_account_id=None,
):
    store = getattr(user, 'store', None)
    if not store:
        raise ValidationError(_kpt("Mağaza bilgisi bulunamadı."))

    product_name = (product.name or '').upper().strip()
    fx_currency = None
    for code in ['USD', 'EUR', 'GBP', 'CAD', 'QAR']:
        if product_name.startswith(code):
            fx_currency = code
            break

    if not fx_currency:
        raise ValidationError(
            _kpt("Döviz kodu tespit edilemedi: '%(product_name)s'. Ürün adı USDTRY, EURTRY vb. formatında olmalı.") % {'product_name': product.name}
        )

    from apps.banking.models import BankAccount

    fx_account = None
    if fx_bank_account_id:
        fx_account = BankAccount.objects.filter(
            id=fx_bank_account_id, store=store,
            account_type='CASH', is_active=True, is_deleted=False,
        ).first()
    if not fx_account:
        fx_account, fx_count = _resolve_or_create_cash_account(store, fx_currency)
        if not fx_account:
            raise ValidationError(
                _kpt('%(fx_currency)s para biriminde birden fazla nakit kasa bulundu (%(fx_count)s adet). Lütfen kasa seçimi yapınız.') % {'fx_currency': fx_currency, 'fx_count': fx_count}
            )

    try_account = None
    if try_bank_account_id:
        try_account = BankAccount.objects.filter(
            id=try_bank_account_id, store=store,
            account_type='CASH', currency='TRY',
            is_active=True, is_deleted=False,
        ).first()
    if not try_account:
        try_account, try_count = _resolve_or_create_cash_account(store, 'TRY')
        if not try_account:
            raise ValidationError(
                _kpt('TRY para biriminde birden fazla nakit kasa bulundu (%(try_count)s adet). Lütfen kasa seçimi yapınız.') % {'try_count': try_count}
            )

    _is_approved = not needs_approval
    exchange_rate = unit_price

    if operation_type == 'PURCHASE':
        Payment.objects.create(
            process_no=process_no, payment_type='CASH',
            amount=total_amount_eur, currency_amount=qty, exchange_rate=exchange_rate,
            is_output=False, bank_account=fx_account,
            reconciliation_status=Payment.ReconciliationStatus.NOT_REQUIRED,
            is_approved=_is_approved,
        )
        Payment.objects.create(
            process_no=process_no, payment_type='CASH',
            amount=total_amount_eur, is_output=True, bank_account=try_account,
            reconciliation_status=Payment.ReconciliationStatus.NOT_REQUIRED,
            is_approved=_is_approved,
        )
    else:
        FXBalanceGuard.assert_sufficient(
            fx_bank_account=fx_account, currency_code=fx_currency,
            requested_amount=qty, use_lock=True,
        )
        Payment.objects.create(
            process_no=process_no, payment_type='CASH',
            amount=total_amount_eur, currency_amount=qty, exchange_rate=exchange_rate,
            is_output=True, bank_account=fx_account,
            reconciliation_status=Payment.ReconciliationStatus.NOT_REQUIRED,
            is_approved=_is_approved,
        )
        Payment.objects.create(
            process_no=process_no, payment_type='CASH',
            amount=total_amount_eur, is_output=False, bank_account=try_account,
            reconciliation_status=Payment.ReconciliationStatus.NOT_REQUIRED,
            is_approved=_is_approved,
        )

    return total_amount_eur, fx_account, try_account


def _process_barter_currency_entry(process_no, product, qty, unit_price, total_amount_eur, user, needs_approval):
    store = getattr(user, 'store', None)
    if not store:
        log.warning("Mağaza bilgisi bulunamadı — barter currency entry atlanıyor.")
        return None, Decimal('0')

    product_name = (product.name or '').upper().strip()
    fx_currency = None
    for code in ['USD', 'EUR', 'GBP', 'CAD', 'QAR']:
        if product_name.startswith(code):
            fx_currency = code
            break

    if not fx_currency:
        log.warning("Döviz kodu tespit edilemedi: '%s'", product.name)
        return None, Decimal('0')

    fx_account, fx_count = _resolve_or_create_cash_account(store, fx_currency)
    if not fx_account:
        log.warning("%s kasası bulunamadı/çoklu (%d). Takas döviz girişi atlanıyor.", fx_currency, fx_count)
        return None, Decimal('0')

    _is_approved = not needs_approval
    Payment.objects.create(
        process_no=process_no, payment_type='CASH',
        amount=total_amount_eur, currency_amount=qty, exchange_rate=unit_price,
        is_output=False, bank_account=fx_account,
        reconciliation_status=Payment.ReconciliationStatus.NOT_REQUIRED,
        is_approved=_is_approved,
    )
    return fx_account, qty
