"""Toptan işlem kuralları: fiş, satır, tamamlama, ödeme, tahsilat, çevirme, bağlama, virman.

Yön: ENTRY = tedarikçiye borcumuz artar, EXIT = azalır (alacağımız artar). Net bakiye = EXIT - ENTRY;
eksi net borcumuz, artı net alacağımızdır. Tutarlar para birimi başına ayrı tutulur, toplanmaz.
"""
from collections import defaultdict
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from uuid import UUID

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.utils.formats import number_format
from django.utils.translation import gettext as _

from apps.banking.models import BankAccount
from apps.banking.services import FX_SENTINEL_MAP, SUPPORTED_FX_CURRENCIES, FXBalanceReader
from apps.process import profit_engine as profit
from apps.process.models import Payment, Process
from apps.process.wholesale_receipt import WholesaleReceipt, kind_from_process_no
from apps.settings.currency import get_store_primary_currency
from apps.suppliers.models import SupplierLedger, Suppliers

ZERO = Decimal('0')
Q2, Q3 = Decimal('0.01'), Decimal('0.001')
CASH_CURRENCIES = ('EUR', 'USD', 'GBP', 'CHF')
ENTRY_TYPES = ('PURCHASE', 'STOCK_IN', 'RETURN', 'ORDER_IN')
TOLERANCE = Decimal('0.02')
GOLD_995 = Decimal('0.995')

Kind, Status = WholesaleReceipt.Kind, WholesaleReceipt.Status


# ── Yardımcılar ────────────────────────────────────────────────────────────

def dec(value, label=None, *, positive=False):
    """JSON'dan gelen noktalı ondalık metni. Boş = 0; bozuk, sonsuz ya da eksi değer reddedilir."""
    try:
        number = Decimal(str(value if value not in (None, '') else '0').strip())
    except InvalidOperation:
        number = None
    if number is None or not number.is_finite() or number < 0 or number >= Decimal('1e11'):
        raise ValidationError(_('%(label)s geçersiz.') % {'label': label or _('Değer')})
    if positive and number == 0:
        raise ValidationError(_('%(label)s sıfırdan büyük olmalı.') % {'label': label or _('Değer')})
    return number


def quant(value, currency):
    return Decimal(value).quantize(Q3 if currency in ('HS', 'HG') else Q2, rounding=ROUND_HALF_UP)


def as_uuid(value, message=None):
    try:
        return UUID(str(value))
    except ValueError:
        raise ValidationError(message or _('Kayıt bulunamadı.'))


def usable_products(store):
    """Mağazanın kendi ürünleri ve ortak ürünler; kullanıcı süper yönetici olsa da mağazasıyla sınırlı."""
    from apps.products.models import Products
    return Products.objects.filter(Q(store=store) | Q(store__isnull=True) | Q(is_protected=True), is_deleted=False)


def axes(store):
    return tuple(dict.fromkeys(('HS', get_store_primary_currency(store)) + CASH_CURRENCIES))


def show(value, currency):
    """Hata metinlerinde tutar, kullanıcının dilindeki biçimiyle."""
    return number_format(quant(value, currency), force_grouping=True)


def check_axis(store, currency):
    currency = str(currency or '').strip().upper()
    if currency not in axes(store):
        raise ValidationError(_('Para birimi desteklenmiyor: %(cur)s') % {'cur': currency or '-'})
    return currency


def rates(store):
    """{birim: {'buy', 'sell'}} — 1 birimin mağaza ana parası karşılığı. Kur yoksa 0; kullanıcı elle girer."""
    base = get_store_primary_currency(store)
    out = {base: {'buy': Decimal('1'), 'sell': Decimal('1')}}
    from apps.stock_management.services.price_service import PriceService
    gold = PriceService.get_price('GOLD_24K', store=store)
    out['HS'] = {'buy': Decimal(str(gold.get('buy_tl') or 0)), 'sell': Decimal(str(gold.get('sell_tl') or 0))}
    for code in axes(store):
        if code not in out:
            out[code] = _fx_rate(store, base, code)
    return out


def _fx_rate(store, base, code):
    """1 birim dövizin ana para karşılığı: önce ortak kur modülü, sonra kur ürünü, sonra altın çapraz kuru."""
    from apps.live_board.services.kitco_price import kitco_gold_per_gram
    try:
        from apps.products.fx_rates import get_fx_rate
    except ImportError:
        from apps.stores.access import price_products
        product = (price_products(store).filter(name=f'{code}{base}', is_active=True)
                   .values_list('buy_price_eur', 'sale_price_eur').first())
        buy, sell = (Decimal(str(v or 0)) for v in product or (0, 0))
    else:
        found = get_fx_rate(store, code)
        buy, sell = (found.buy, found.sale) if found else (ZERO, ZERO)
    if buy or sell:
        return {'buy': buy or sell, 'sell': sell or buy}
    ours, theirs = kitco_gold_per_gram(base)[0], kitco_gold_per_gram(code)[0]
    cross = (ours / theirs).quantize(Decimal('0.000001')) if ours and theirs else ZERO
    return {'buy': cross, 'sell': cross}


def convert(from_cur, to_cur, *, rate, amount, fixed='from', unit='g', factor=1):
    """(kaynak, hedef) tutarları. `rate`: 1 kaynak biriminin hedef parası karşılığı.

    Taraflardan biri HAS ise kur, HAS'ın para karşılığıdır; `unit='kg'` kilo fiyatıdır ve `factor`
    (995 altın için 0,995) yalnız HAS tarafına uygulanır.
    """
    rate = dec(rate, _('Kur'), positive=True)
    amount = dec(amount, _('Tutar'), positive=True)
    if from_cur == to_cur:
        return quant(amount, from_cur), quant(amount, to_cur)
    if 'HS' in (from_cur, to_cur):
        factor = Decimal(str(factor or 1))
        if factor not in (Decimal('1'), GOLD_995):
            raise ValidationError(_('Saflık çarpanı geçersiz.'))
        per_hs = rate / (1000 if unit == 'kg' else 1) / factor
        multiplier = per_hs if from_cur == 'HS' else 1 / per_hs
    else:
        multiplier = rate
    source, target = (amount, amount * multiplier) if fixed == 'from' else (amount / multiplier, amount)
    source, target = quant(source, from_cur), quant(target, to_cur)
    if source <= 0 or target <= 0:
        raise ValidationError(_('Hesaplanan tutar sıfır; kur ya da miktarı kontrol edin.'))
    return source, target


def nets(supplier):
    """{birim: net}; artı alacağımız, eksi borcumuz. Sıfır bakiyeler de yer alabilir."""
    totals = defaultdict(lambda: ZERO)
    for row in (SupplierLedger.objects.filter(supplier=supplier, is_active=True)
                .values('currency', 'transaction_type').annotate(total=Sum('amount_value'))):
        sign = 1 if row['transaction_type'] == 'EXIT' else -1
        totals[(row['currency'] or 'HS').upper()] += sign * row['total']
    return dict(totals)


def lock_suppliers(*suppliers):
    """Aynı carinin eşzamanlı iki işlemi sıraya girer; kilit sırası sabittir."""
    ids = [s.pk for s in suppliers]
    locked = {s.pk: s for s in Suppliers.objects.select_for_update().filter(pk__in=ids).order_by('pk')}
    for supplier in suppliers:
        row = locked.get(supplier.pk)
        if row is None or row.is_deleted:
            raise ValidationError(_('Tedarikçi bulunamadı.'))
    return [locked[i] for i in ids]


def _text(value):
    return str(value.normalize()) if value else '0'


def _snapshot(before, after):
    return {cur: [_text(before.get(cur, ZERO)), _text(after.get(cur, ZERO))]
            for cur in sorted(set(before) | set(after)) if before.get(cur, ZERO) != after.get(cur, ZERO)}


# ── Fiş ────────────────────────────────────────────────────────────────────

def ensure_receipt(ledger_row):
    """Başka ekrandan yazılan cari hareketi de fiş listesinde görünür."""
    supplier = ledger_row.supplier
    if supplier is None or not supplier.store_id or not ledger_row.process_no:
        return
    WholesaleReceipt.objects.get_or_create(
        store_id=supplier.store_id, process_no=ledger_row.process_no,
        defaults={'supplier': supplier, 'kind': kind_from_process_no(ledger_row.process_no),
                  'status': Status.COMPLETED, 'note': (ledger_row.description or '')[:255]
                  if '|{' not in (ledger_row.description or '') else ''})


def new_receipt(*, store, user, supplier, kind, status=Status.DRAFT, note='', request_key=None, **extra):
    from apps.process.views import generate_process_no
    number = generate_process_no(store)
    while (WholesaleReceipt.objects.filter(process_no=number).exists()
           or Process.objects.filter(process_no=number).exists()):
        number = generate_process_no(store)
    return WholesaleReceipt.objects.create(
        process_no=number, store=store, supplier=supplier, employee=user, kind=kind, status=status,
        note=(note or '')[:255], request_key=(request_key or None) and str(request_key)[:64], **extra)


def draft_for(process_no, *, user):
    """Eski uçlardan eklenen satırların numarasına taslak fiş açar."""
    receipt, _created = WholesaleReceipt.objects.get_or_create(
        store=user.store, process_no=process_no,
        defaults={'kind': Kind.GOODS, 'status': Status.DRAFT, 'employee': user})
    return receipt


def receipt_rows(receipt):
    return (Process.objects.filter(store_id=receipt.store_id, process_no=receipt.process_no,
                                   process_type='WHOLESALE')
            .select_related('product__category', 'bank_account').order_by('date', 'id'))


def draft_rows(receipt):
    return receipt_rows(receipt).filter(is_status='IN_PROGRESS', is_deleted=False)


def lock_draft(receipt_id, store):
    receipt = WholesaleReceipt.objects.select_for_update().filter(pk=receipt_id, store=store).first()
    if receipt is None:
        raise ValidationError(_('Fiş bulunamadı.'))
    if receipt.status != Status.DRAFT:
        raise ValidationError(_('Bu fiş artık taslak değil; sayfayı yenileyin.'))
    return receipt


def is_out(p):
    """Satır cariyi EXIT yönünde mi etkiler?"""
    if p.is_cash_out is not None:
        return p.is_cash_out
    return p.transaction_type not in ENTRY_TYPES


def line_effect(p):
    """(birim, tutar): satırın cariye işleyeceği eksen."""
    if p.ledger_currency:
        return p.ledger_currency, p.ledger_amount or ZERO
    if p.bank_account_id:
        return (p.payment_currency or p.bank_account.currency), p.amount or ZERO
    code = (p.product.currency or '').upper() if p.product else ''
    if p.price_hs and code in ('', 'HS'):
        return 'HS', p.price_hs
    if code in ('', 'HS'):
        return 'HS', ZERO
    if code in CASH_CURRENCIES or code == 'TRY':
        if not p.product.is_currency:
            return code, p.amount or ZERO
        return code, Decimal(p.gram if p.product.is_gram_bullion else p.piece)
    return code, p.price_hs or ZERO


def labor_of(p):
    """Gramlı satırın has toplamı içindeki işçilik payı (metal hası dışında kalan)."""
    if p.bank_account_id or not p.gram or not p.product or not p.product.is_gram_bullion:
        return ZERO
    mileage = dec(p.process_mileage or 0)
    labor = (p.price_hs or ZERO) - p.gram * mileage / 1000
    return quant(labor, 'HS') if mileage and labor >= Q3 else ZERO


def effects(rows):
    """{birim: net etki}"""
    out = defaultdict(lambda: ZERO)
    for p in rows:
        currency, amount = line_effect(p)
        out[currency] += amount if is_out(p) else -amount
    return dict(out)


def projected(receipt, supplier):
    before = nets(supplier)
    delta = effects(draft_rows(receipt))
    return before, {c: before.get(c, ZERO) + delta.get(c, ZERO) for c in set(before) | set(delta)}


# ── Kasa ───────────────────────────────────────────────────────────────────

def account_currencies(account):
    if account.currency == 'FX':
        # Ana paranın kendi kasası vardır; döviz kasası yalnız yabancı parayı tutar.
        base = get_store_primary_currency(account.store)
        return tuple(c for c in CASH_CURRENCIES if c != base)
    return (account.currency,)


def account_balance(account, currency):
    if account.currency == 'FX':
        return FXBalanceReader.get_account_balance(account, currency)
    from apps.banking.bank_views import get_bank_balance_qs
    row = get_bank_balance_qs(account.store).get(pk=account.pk)
    return row.total_in - row.total_out


def get_account(store, account_id, currency):
    account_id = as_uuid(account_id, _('Kasa seçilmedi.'))
    account = BankAccount.objects.filter(pk=account_id, store=store, is_active=True, is_deleted=False).first()
    if account is None:
        raise ValidationError(_('Kasa bulunamadı.'))
    if currency not in account_currencies(account):
        raise ValidationError(_('%(name)s kasasında %(cur)s kullanılamaz.') % {'name': account.name, 'cur': currency})
    return account


def _check_cash(rows):
    """Fişin kasadan net çıkaracağı tutar kasada olmalı; kasalar kilitlenir."""
    need, accounts = defaultdict(lambda: ZERO), {}
    ids = {p.bank_account_id for p in rows if p.bank_account_id}
    for account in BankAccount.objects.select_for_update().filter(pk__in=ids).order_by('pk'):
        accounts[account.pk] = account
    for p in rows:
        if p.bank_account_id:
            account = accounts[p.bank_account_id]
            need[(account.pk, p.payment_currency or account.currency)] += p.amount if is_out(p) else -p.amount
    for (pk, currency), amount in need.items():
        if amount > 0 and amount > account_balance(accounts[pk], currency):
            raise ValidationError(_('Yetersiz kasa bakiyesi: %(name)s, mevcut %(have)s %(cur)s, gereken %(need)s %(cur)s.') % {
                'name': accounts[pk].name, 'have': show(account_balance(accounts[pk], currency), currency),
                'need': show(amount, currency), 'cur': currency})


def _write_payment(p, supplier, user, table):
    from apps.process.process_utils import _get_approval_status
    account = p.bank_account
    currency = (p.payment_currency or account.currency).upper()
    base = get_store_primary_currency(p.store)
    amount, extra = p.amount, {}
    if account.currency != base:
        # Yabancı kasada `currency_amount` kasa parası, `amount` ana para karşılığıdır.
        rate = (table.get(currency) or {}).get('buy') or ZERO
        extra['currency_amount'] = p.amount
        extra['exchange_rate'] = rate or FX_SENTINEL_MAP.get(currency, Decimal('0.09'))
        if rate:
            amount = quant(p.amount * rate, base)
    tag = currency if currency in SUPPORTED_FX_CURRENCIES else base
    Payment.objects.create(
        process_no=p.process_no, payment_type='CASH' if account.account_type == 'CASH' else 'TRANSFER',
        amount=amount, is_output=is_out(p), bank_account=account,
        is_approved=not (is_out(p) and _get_approval_status(user)),
        reconciliation_status=Payment.ReconciliationStatus.NOT_REQUIRED, performed_by=user,
        reference=f'[{tag}] {_("Tedarikçi")}: {supplier.company_name}'[:100], notes=p.item_note or None, **extra)


# ── Satır ekleme ───────────────────────────────────────────────────────────

def _supplier_or_error(receipt):
    if receipt.supplier is None:
        raise ValidationError(_('Önce tedarikçi seçin.'))
    return receipt.supplier


@transaction.atomic
def add_goods(receipt_id, *, user, data):
    """Mal aldık / mal verdik satırı."""
    from apps.process.wholesale_views import validate_mileage
    store = user.store
    receipt = lock_draft(receipt_id, store)
    product = usable_products(store).filter(pk=as_uuid(data.get('product_id'))).first()
    if product is None or product.is_currency:
        raise ValidationError(_('Ürün bulunamadı.'))
    incoming = data.get('direction') == 'IN'
    if product.barcode and not incoming:
        if product.is_completed:
            raise ValidationError(_('Bu barkodlu ürün stokta değil.'))
        if Process.objects.filter(store=store, product=product, is_status='IN_PROGRESS', is_deleted=False,
                                  transaction_type__in=('SALE', 'SUPPLIER_RETURN')).exists():
            raise ValidationError(_('Bu barkodlu ürün zaten açık bir işlemde.'))

    fiat = (data.get('price_currency') or 'HS').upper()
    piece, gram, total_hs, mileage = 0, ZERO, ZERO, product.product_mileage or ZERO
    by_piece_only = product.material_type in ('WATCH', 'DIAMOND')
    if product.is_gram_bullion and not by_piece_only:
        gram = dec(data.get('gram'), _('Gram'), positive=True)
    else:
        count = dec(data.get('piece'), _('Adet'), positive=True)
        if count != count.to_integral_value():
            raise ValidationError(_('Adet tam sayı olmalı.'))
        piece = 1 if product.barcode else int(count)
        gram = ZERO if by_piece_only else (product.gram or ZERO) * piece
    labor_mileage = dec(data.get('labor_mileage'), _('İşçilik milyemi'))
    if by_piece_only and fiat == 'HS':
        raise ValidationError(_('Bu ürün için para birimi ve fiyat girin.'))
    if not by_piece_only:
        if product.is_gram_bullion:
            mileage = dec(data.get('mileage') or mileage, _('Milyem'))
            ok, error, mileage = validate_mileage(mileage, field_label=_('Milyem'))
            if not ok:
                raise ValidationError(error)
            total_hs = gram * (mileage + labor_mileage) / 1000 + dec(data.get('labor_hs'), _('İşçilik hası'))
        else:
            total_hs = dec(data.get('unit_hs'), _('Birim has')) * piece
    total_hs = quant(total_hs, 'HS')

    line = Process(
        store=store, process_no=receipt.process_no, process_type='WHOLESALE', employee=user,
        transaction_type='PURCHASE' if incoming else 'SALE', product=product, piece=piece, gram=quant(gram, 'HS'),
        process_mileage=str(mileage.normalize()), price_hs=total_hs, iscilik_milyem=labor_mileage,
        unit_price=ZERO, amount=ZERO, item_note=(data.get('note') or '')[:255], is_status='IN_PROGRESS')
    _set_price(line, fiat, data)
    if line_effect(line)[1] <= 0:
        raise ValidationError(_('Satırın has değeri ya da fiyatı sıfır olamaz.'))
    line.save()
    return line


def _set_price(line, currency, data):
    """Satır has yerine para birimiyle fiyatlandıysa cari o para birimine işler."""
    if currency == 'HS':
        return
    currency, base = check_axis(line.store, currency), get_store_primary_currency(line.store)
    price = quant(dec(data.get('price'), _('Fiyat'), positive=True), currency)
    rate = rates(line.store)[currency]['buy'] if currency != base else Decimal('1')
    line.ledger_currency, line.ledger_amount = currency, price
    line.amount = quant(price * rate, base)
    line.unit_price = quant(line.amount / (line.piece or 1), base)


def price_line(line_id, *, user, data):
    """Hurda/bilezik alış satırına işçilik hası, para birimli fiyat ve not ekler."""
    line = Process.objects.get(pk=line_id, store=user.store, is_status='IN_PROGRESS')
    line.price_hs = quant((line.price_hs or ZERO) + dec(data.get('labor_hs'), _('İşçilik hası')), 'HS')
    line.item_note = (data.get('note') or '')[:255]
    _set_price(line, (data.get('price_currency') or 'HS').upper(), data)
    if line_effect(line)[1] <= 0:
        raise ValidationError(_('Satırın has değeri ya da fiyatı sıfır olamaz.'))
    line.save()
    return line


@transaction.atomic
def add_return(receipt_id, *, user, data):
    """Tedarikçiye iade: alıştaki has/fiyat oranı aynen kullanılır, bugünkü kur karışmaz."""
    store = user.store
    receipt = lock_draft(receipt_id, store)
    supplier = _supplier_or_error(receipt)
    origin = (Process.objects.select_for_update(of=('self',)).select_related('product', 'bank_account')
              .filter(pk=as_uuid(data.get('origin_id')), store=store, supplier=supplier, process_type='WHOLESALE',
                      transaction_type='PURCHASE', is_status='COMPLETED', is_deleted=False,
                      product__isnull=False).first())
    if origin is None:
        raise ValidationError(_('İade edilecek alış bulunamadı.'))
    left = returnable(origin)
    by_gram = not origin.piece or origin.product.is_gram_bullion
    asked = dec(data.get('quantity'), _('İade miktarı'), positive=True)
    limit = left['gram'] if by_gram else Decimal(left['piece'])
    if asked > limit:
        raise ValidationError(_('İade miktarı kalan miktarı (%(left)s) aşamaz.') % {'left': number_format(limit, force_grouping=True)})
    if not by_gram and asked != asked.to_integral_value():
        raise ValidationError(_('Adet tam sayı olmalı.'))
    ratio = asked / (origin.gram if by_gram else Decimal(origin.piece))
    return Process.objects.create(
        store=store, process_no=receipt.process_no, process_type='WHOLESALE', employee=user,
        transaction_type='SUPPLIER_RETURN', product=origin.product, returned_from=origin,
        piece=(origin.piece if by_gram else int(asked)), gram=quant(asked if by_gram else origin.gram * ratio, 'HS'),
        process_mileage=origin.process_mileage, iscilik_milyem=origin.iscilik_milyem,
        price_hs=quant((origin.price_hs or ZERO) * ratio, 'HS'), amount=ZERO, unit_price=ZERO,
        ledger_currency=origin.ledger_currency,
        ledger_amount=quant(origin.ledger_amount * ratio, origin.ledger_currency) if origin.ledger_currency else None,
        item_note=(data.get('note') or '')[:255], is_status='IN_PROGRESS')


def returnable(origin):
    used = (Process.objects.filter(returned_from=origin, is_deleted=False,
                                   is_status__in=('IN_PROGRESS', 'COMPLETED'))
            .aggregate(g=Sum('gram'), p=Sum('piece')))
    return {'gram': (origin.gram or ZERO) - (used['g'] or ZERO), 'piece': (origin.piece or 0) - (used['p'] or 0)}


def _cash_line(receipt, *, user, account, currency, amount, out, note, axis=None, axis_amount=None, rate=None):
    return Process(
        store=receipt.store, process_no=receipt.process_no, process_type='WHOLESALE', employee=user,
        transaction_type='PAYMENT', is_cash_out=out, bank_account=account, payment_currency=currency,
        amount=quant(amount, currency), process_mileage='0', price_hs=ZERO, unit_price=ZERO,
        ledger_currency=axis if axis and axis != currency else None,
        ledger_amount=quant(axis_amount, axis) if axis and axis != currency else None,
        settlement_rate=rate, item_note=(note or '')[:255], is_status='IN_PROGRESS')


def _settlement(store, data):
    """Kapatılacak bakiye ile kasa parasını kura göre eşleştirir → (eksen, tutar, para, tutar, kur)."""
    axis, currency = check_axis(store, data.get('axis')), check_axis(store, data.get('currency'))
    if currency == 'HS':
        raise ValidationError(_('Ödeme para birimi seçin.'))
    rate = Decimal('1') if axis == currency else dec(data.get('rate'), _('Kur'), positive=True)
    axis_amount, amount = convert(axis, currency, rate=rate, amount=data.get('amount'),
                                  fixed='to' if data.get('fixed') == 'to' else 'from',
                                  unit=data.get('unit') or 'g', factor=data.get('factor') or 1)
    return axis, axis_amount, currency, amount, rate


def _within_balance(net, axis_amount, axis, out):
    """Ödeme borcu, tahsilat alacağı aşamaz."""
    available = -net if out else net
    if available <= 0:
        raise ValidationError((_('%(cur)s borcu bulunmuyor.') if out else _('%(cur)s alacağı bulunmuyor.')) % {'cur': axis})
    if axis_amount > available + TOLERANCE:
        raise ValidationError(_('Tutar mevcut bakiyeyi aşıyor: en çok %(max)s %(cur)s.') % {
            'max': show(available, axis), 'cur': axis})


@transaction.atomic
def add_cash(receipt_id, *, user, data):
    """Fişe kasa satırı: avans/tahsilat ya da (settle) fişin bakiyesine sayılan ödeme."""
    receipt = lock_draft(receipt_id, user.store)
    supplier = _supplier_or_error(receipt)
    out = data.get('direction') != 'IN'
    if data.get('settle'):
        axis, axis_amount, currency, amount, rate = _settlement(user.store, data)
        _within_balance(projected(receipt, supplier)[1].get(axis, ZERO), axis_amount, axis, out)
    else:
        currency = check_axis(user.store, data.get('currency'))
        axis, axis_amount, rate = None, None, None
        amount = dec(data.get('amount'), _('Tutar'), positive=True)
    account = get_account(user.store, data.get('account_id'), currency)
    line = _cash_line(receipt, user=user, account=account, currency=currency, amount=amount, out=out,
                      note=data.get('note'), axis=axis, axis_amount=axis_amount, rate=rate)
    if line.amount <= 0:
        raise ValidationError(_('Tutar sıfırdan büyük olmalı.'))
    line.save()
    lines = [line]
    if data.get('collect'):
        # Karşılığını hemen al/ver: ters yönde ikinci kasa satırı aynı ekseni kapatır.
        back = data['collect']
        lines.append(_counter_cash(receipt, user, line, back))
    return lines


def _counter_cash(receipt, user, line, data):
    currency = check_axis(user.store, data.get('currency'))
    rate = Decimal('1') if currency == line.payment_currency else dec(data.get('rate'), _('Kur'), positive=True)
    amount = convert(line.payment_currency, currency, rate=rate, amount=line.amount)[1]
    account = get_account(user.store, data.get('account_id'), currency)
    counter = _cash_line(receipt, user=user, account=account, currency=currency, amount=amount,
                         out=not line.is_cash_out, note=line.item_note, axis=line.payment_currency,
                         axis_amount=line.amount, rate=rate)
    counter.save()
    return counter


@transaction.atomic
def remove_line(line_id, *, user):
    line = Process.objects.filter(pk=line_id, store=user.store, process_type='WHOLESALE').first()
    receipt = line and WholesaleReceipt.objects.filter(store=user.store, process_no=line.process_no).first()
    if receipt is None:
        raise ValidationError(_('Satır bulunamadı.'))
    receipt = lock_draft(receipt.pk, user.store)
    # Taslak satır stok, kasa ya da cari yazmamıştır; yalnız sepetten çıkar.
    Process.objects.filter(pk=line_id, is_status='IN_PROGRESS').update(is_status='CANCELED', is_deleted=True)
    return receipt


@transaction.atomic
def cancel_draft(receipt_id, *, user):
    receipt = lock_draft(receipt_id, user.store)
    draft_rows(receipt).update(is_status='CANCELED', is_deleted=True)
    receipt.status, receipt.canceled_at, receipt.canceled_by = Status.CANCELED, timezone.now(), user
    receipt.save(update_fields=['status', 'canceled_at', 'canceled_by'])
    return receipt


# ── Tamamlama ──────────────────────────────────────────────────────────────

@transaction.atomic
def complete(receipt_id, *, user, supplier=None):
    receipt = lock_draft(receipt_id, user.store)
    supplier = supplier or _supplier_or_error(receipt)
    supplier, = lock_suppliers(supplier)
    if supplier.store_id != receipt.store_id:
        raise ValidationError(_('Tedarikçi bulunamadı.'))
    return _post(receipt, supplier, user)


def _post(receipt, supplier, user):
    locked = list(Process.objects.select_for_update().filter(
        store_id=receipt.store_id, process_no=receipt.process_no, process_type='WHOLESALE',
        is_status='IN_PROGRESS', is_deleted=False).values_list('pk', flat=True))
    rows = list(receipt_rows(receipt).filter(pk__in=locked))
    if not rows:
        raise ValidationError(_('Fişte satır yok.'))
    for number, p in enumerate(rows, 1):
        if p.bank_account_id is None and p.piece <= 0 and p.gram <= 0:
            raise ValidationError(_('%(no)s. satırın adedi ya da gramı sıfır.') % {'no': number})
        if line_effect(p)[1] <= 0:
            raise ValidationError(_('%(no)s. satırın has değeri ya da tutarı sıfır: %(name)s') % {
                'no': number, 'name': p.product.name if p.product else '-'})
    _check_cash(rows)

    table, before = rates(receipt.store), nets(supplier)
    for p in rows:
        if p.bank_account_id:
            _write_payment(p, supplier, user, table)
        else:
            _post_stock(p, user, table)
        currency, amount = line_effect(p)
        _ledger(supplier, receipt, currency, amount, out=is_out(p), product=p.product, piece=p.piece,
                gram=p.gram, source=p.pk, note=p.item_note)
        p.supplier, p.is_status, p.date = supplier, 'COMPLETED', timezone.now()
        p.save()

    if any(labor_of(p) for p in rows):
        receipt.meta['labor'] = True
    purchases = [p for p in rows if p.product and p.transaction_type == 'PURCHASE']
    if purchases:
        from apps.process.invoice_process import create_expense_voucher_from_processes
        invoice = create_expense_voucher_from_processes(
            processes=purchases, user=user, note=f'Toptan İşlem No: {receipt.process_no}')
        if invoice:
            Process.objects.filter(pk__in=[p.pk for p in purchases]).update(invoice_no=invoice.invoice_no)
    return _finish(receipt, supplier, before, table)


def _finish(receipt, supplier, before, table):
    receipt.supplier, receipt.status, receipt.created_at = supplier, Status.COMPLETED, timezone.now()
    after = nets(supplier)
    receipt.meta = {**receipt.meta, 'balances': _snapshot(before, after),
                    # Fişin değiştirmediği açık bakiyeler: ayrıntıda "değişmedi" diye gösterilir.
                    'others': {c: _text(v) for c, v in after.items() if v and before.get(c, ZERO) == v},
                    'rates': {c: _text(r['buy']) for c, r in table.items()}}
    receipt.save()
    return receipt


def set_slip_date(receipt, value):
    """Fişin belge tarihi. Kasa, stok ve cari kaydı tamamlandığı anın tarihiyle kalır."""
    day = parse_date(str(value or '')) if value else None
    if value and day is None:
        raise ValidationError(_('Tarih geçersiz.'))
    if day and day > timezone.localdate():
        raise ValidationError(_('Fiş tarihi ileri bir gün olamaz.'))
    if day and day != timezone.localdate():
        receipt.meta['slip_date'] = day.isoformat()
    else:
        receipt.meta.pop('slip_date', None)


def _ledger(supplier, receipt, currency, amount, *, out, product=None, piece=0, gram=ZERO, source=None, note=''):
    from apps.process.wholesale_views import book_supplier_tx
    return book_supplier_tx(
        supplier=supplier, transaction_type='EXIT' if out else 'ENTRY', amount_value=amount, currency=currency,
        process_no=receipt.process_no, description=note or receipt.note or str(receipt.get_kind_display()),
        product=product, quantity_piece=piece, quantity_gram=gram or ZERO, source_process_id=source)


def _post_stock(p, user, table):
    from apps.bracelets.models import Bracelets
    from apps.process.views import update_product_stock
    incoming = not is_out(p)
    quantity = p.gram if p.gram > 0 else Decimal(p.piece)
    if incoming and p.gram > 0:
        mileage = Decimal(str(p.process_mileage or p.product.product_mileage or 0))
        # Havuz milyemi, yeni gram stoğa eklenmeden önce ortalanır.
        if p.product.is_scrap:
            from apps.scraps.views import update_scrap_pool_weighted_mileage as reweigh
        elif Bracelets.objects.filter(product=p.product, store=p.store).exists():
            from apps.bracelets.views import update_bracelet_pool_weighted_mileage as reweigh
        else:
            reweigh = None
        if reweigh:
            reweigh(product=p.product, store=p.store, new_gram=p.gram, new_mileage=mileage)
    _seal_profit(p, table)
    paid = p.amount / quantity if incoming and p.ledger_currency and quantity else None
    before = _stock_of(p) if paid and not p.gram else None
    update_product_stock(
        p.product, 'ENTRY' if incoming else 'EXIT', p.piece, _stock_gram(p), False, user, 'Toptan işlem', p.process_no,
        unit_cost_hs=(p.price_hs or ZERO) / quantity if quantity else ZERO, process_id=p.pk,
        unit_cost_eur=paid)
    if before and before.stock_pieces > 0:
        # Stok servisi ortalamayı gramla kurar; gramsız üründe (saat, pırlanta) adetle kurulur.
        after = _stock_of(p)
        total = before.stock_pieces * before.weighted_avg_cost_eur + p.piece * paid
        after.weighted_avg_cost_eur = quant(total / (before.stock_pieces + p.piece), 'EUR')
        after.save(update_fields=['weighted_avg_cost_eur'])
    if p.product.barcode and not p.product.is_scrap:
        p.product.is_completed = not incoming
        p.product.save(update_fields=['is_completed'])


def _stock_gram(p):
    """Perakende satış/iade barkodlu parçayı gramsız işler; böyle parçada stoktaki gram kadar düşülür."""
    if is_out(p) and p.product.barcode and p.piece and not p.product.is_gram_bullion and not p.product.is_scrap:
        snap = _stock_of(p)
        if snap and snap.stock_pieces >= p.piece:
            return min(p.gram, snap.stock_gram)
    return p.gram


def _stock_of(p):
    from apps.stock_management.models import StockSnapshot
    return StockSnapshot.objects.filter(product=p.product, store=p.store).first()


def _seal_profit(p, table):
    """Alış ve satış kârı stok hareketinden önce satıra yazılır; sonraki kur değişimi geçmişi değiştirmez."""
    if p.product.is_currency:
        return
    buy, sell = table['HS']['buy'] or table['HS']['sell'], table['HS']['sell'] or table['HS']['buy']
    p.hs_rate_buy_eur, p.hs_rate_sale_eur = quant(buy, 'EUR') or None, quant(sell, 'EUR') or None
    p.save(update_fields=['hs_rate_buy_eur', 'hs_rate_sale_eur'])
    in_has = not p.ledger_currency  # bedel has: tutar has değerinden okunur
    if p.transaction_type == 'SALE':
        profit.safely(profit.seal_sale, p, stock_before=profit.stock_of(p.store, p.product),
                      settled_has_rate=sell if in_has else None)
    elif p.transaction_type == 'PURCHASE':
        profit.safely(profit.seal_purchase, p, paid=(p.price_hs or ZERO) * buy if in_has else None)
    elif p.transaction_type == 'SUPPLIER_RETURN':
        profit.safely(profit.seal_supplier_return, p)


# ── Sepetsiz işlemler ──────────────────────────────────────────────────────

def _once(store, key):
    return key and WholesaleReceipt.objects.filter(store=store, request_key=str(key)[:64]).first()


@transaction.atomic
def settle(*, user, supplier, data):
    """Borcu kasadan öde / alacağı kasaya tahsil et (gerekirse kurla çevirerek, tek işlemde)."""
    supplier, = lock_suppliers(supplier)
    done = _once(user.store, data.get('key'))
    if done:
        return done
    out = data.get('direction') != 'IN'
    axis, axis_amount, currency, amount, rate = _settlement(user.store, data)
    _within_balance(nets(supplier).get(axis, ZERO), axis_amount, axis, out)
    account = get_account(user.store, data.get('account_id'), currency)
    receipt = new_receipt(store=user.store, user=user, supplier=supplier, note=data.get('note'),
                          kind=Kind.PAYMENT if out else Kind.COLLECTION, request_key=data.get('key'))
    _cash_line(receipt, user=user, account=account, currency=currency, amount=amount, out=out,
               note=data.get('note'), axis=axis, axis_amount=axis_amount, rate=rate).save()
    return _post(receipt, supplier, user)


@transaction.atomic
def exchange(*, user, supplier, data):
    """Borç/alacak çevir (`limited`) ya da açıkta bağla: bakiye bir birimden diğerine geçer, kasa oynamaz."""
    supplier, = lock_suppliers(supplier)
    done = _once(user.store, data.get('key'))
    if done:
        return done
    source, target = check_axis(user.store, data.get('from')), check_axis(user.store, data.get('to'))
    if source == target:
        raise ValidationError(_('İki farklı birim seçin.'))
    debt = data.get('side') != 'RECEIVABLE'
    from_amount, to_amount = convert(source, target, rate=data.get('rate'), amount=data.get('amount'),
                                     fixed='to' if data.get('fixed') == 'to' else 'from',
                                     unit=data.get('unit') or 'g', factor=data.get('factor') or 1)
    before = nets(supplier)
    limited = bool(data.get('limited'))
    if limited:
        _within_balance(before.get(source, ZERO), from_amount, source, debt)
    receipt = new_receipt(store=user.store, user=user, supplier=supplier, note=data.get('note'),
                          kind=Kind.CONVERT if limited else Kind.BINDING, request_key=data.get('key'),
                          meta={'exchange': {'from': source, 'to': target, 'from_amount': _text(from_amount),
                                             'to_amount': _text(to_amount), 'rate': str(data.get('rate')),
                                             'unit': data.get('unit') or 'g', 'factor': str(data.get('factor') or 1)}})
    _ledger(supplier, receipt, source, from_amount, out=debt)
    _ledger(supplier, receipt, target, to_amount, out=not debt)
    return _finish(receipt, supplier, before, rates(user.store))


@transaction.atomic
def virman(*, user, source, target, data):
    """Bir tedarikçinin borç/alacağını çevirmeden başka tedarikçiye devreder."""
    if source.pk == target.pk:
        raise ValidationError(_('Kaynak ve hedef aynı olamaz.'))
    source, target = lock_suppliers(source, target)
    done = _once(user.store, data.get('key'))
    if done:
        return done
    before, target_before, items = nets(source), nets(target), data.get('items') or []
    if not items:
        raise ValidationError(_('Aktarılacak bakiye seçin.'))
    if len({i.get('currency') for i in items}) != len(items):
        raise ValidationError(_('Aynı para birimi iki kez seçilemez.'))
    receipt = new_receipt(store=user.store, user=user, supplier=source, target_supplier=target,
                          kind=Kind.VIRMAN, note=data.get('note'), request_key=data.get('key'))
    for item in items:
        currency = str(item.get('currency') or '').upper()
        net = before.get(currency, ZERO)
        amount = dec(item.get('amount'), _('Tutar'), positive=True).quantize(Q3)
        if not net or amount > abs(net):
            raise ValidationError(_('Tutar mevcut bakiyeyi aşıyor: en çok %(max)s %(cur)s.') % {
                'max': show(abs(net), currency), 'cur': currency})
        _ledger(source, receipt, currency, amount, out=net < 0)
        _ledger(target, receipt, currency, amount, out=net > 0)
    receipt.meta = {'target_balances': _snapshot(target_before, nets(target))}
    return _finish(receipt, source, before, rates(user.store))


@transaction.atomic
def adjust(*, user, supplier, data):
    """Cari düzeltme: bakiyeyi hedefe getirir (`mode='target'`), sıfırlar (`'zero'`) ya da tutar kadar
    borç/alacak ekler (`'effect'`). Tek cari satırı yazılır; kasa ve stok değişmez."""
    supplier, = lock_suppliers(supplier)
    done = _once(user.store, data.get('key'))
    if done:
        return done
    note = (data.get('note') or '').strip()
    if len(note) < 3:
        raise ValidationError(_('Düzeltme nedenini yazın.'))
    currency, before = check_axis(user.store, data.get('currency')), nets(supplier)
    mode, sign = data.get('mode') or 'target', -1 if data.get('side') == 'PAYABLE' else 1
    if mode == 'effect':
        difference = sign * quant(dec(data.get('amount'), _('Tutar'), positive=True), currency)
    else:
        goal = ZERO if mode == 'zero' else sign * quant(dec(data.get('target'), _('Hedef bakiye')), currency)
        difference = goal - before.get(currency, ZERO)
    if not difference:
        raise ValidationError(_('Bakiye zaten bu değerde.'))
    receipt = new_receipt(store=user.store, user=user, supplier=supplier, kind=Kind.ADJUST, note=note,
                          request_key=data.get('key'))
    _ledger(supplier, receipt, currency, abs(difference), out=difference > 0)
    return _finish(receipt, supplier, before, rates(user.store))


@transaction.atomic
def opening(*, user, supplier, data):
    """Açılış carisi: para birimi başına bir kez girilir; iptal edilirse yeniden girilebilir."""
    supplier, = lock_suppliers(supplier)
    done = _once(user.store, data.get('key'))
    if done:
        return done
    currency, before = check_axis(user.store, data.get('currency')), nets(supplier)
    amount = quant(dec(data.get('amount'), _('Tutar'), positive=True), currency)
    if amount <= 0:
        raise ValidationError(_('Tutar sıfırdan büyük olmalı.'))
    openings = WholesaleReceipt.objects.filter(store=user.store, kind=Kind.OPENING).values('process_no')
    if SupplierLedger.objects.filter(supplier=supplier, currency=currency, is_active=True).filter(
            Q(process_no__startswith='OB-') | Q(process_no__in=openings)).exists():
        raise ValidationError(_('%(cur)s için açılış carisi zaten girilmiş; bakiyeyi değiştirmek için cari '
                                'düzeltme kullanın.') % {'cur': currency})
    receipt = new_receipt(store=user.store, user=user, supplier=supplier, kind=Kind.OPENING,
                          note=data.get('note'), request_key=data.get('key'))
    _ledger(supplier, receipt, currency, amount, out=data.get('side') != 'PAYABLE')
    return _finish(receipt, supplier, before, rates(user.store))


@transaction.atomic
def bind_line(line_id, *, user, data):
    """Ürün karşılığı bağlama: has satırının para karşılığı ve kuru, bilgi olarak saklanır."""
    line = Process.objects.filter(pk=line_id, store=user.store, process_type='WHOLESALE',
                                  product__isnull=False, price_hs__gt=0, is_deleted=False).first()
    if line is None:
        raise ValidationError(_('Has değeri olan satır bulunamadı.'))
    before = (line.bound_currency, line.bound_rate, line.bound_amount)
    if data.get('clear'):
        line.bound_currency = line.bound_rate = line.bound_amount = None
    else:
        line.bound_currency = check_axis(user.store, data.get('currency'))
        if line.bound_currency == 'HS':
            raise ValidationError(_('Ödeme para birimi seçin.'))
        line.bound_rate = dec(data.get('rate'), _('Kur'), positive=True)
        # Hasın yalnız bir bölümü de bağlanabilir.
        part = dec(data.get('hs'), _('Bağlanan HAS')) or line.price_hs
        if part > line.price_hs:
            raise ValidationError(_('Bağlanan HAS, satırın hasını aşamaz.'))
        line.bound_amount = quant(part * line.bound_rate, line.bound_currency)
    line.save(update_fields=['bound_currency', 'bound_rate', 'bound_amount'])
    if before != (line.bound_currency, line.bound_rate, line.bound_amount):
        _log_binding(line, user)
    return line


def _log_binding(line, user):
    """Her bağlama, düzeltme ve çözme fişte sırayla kalır; eski kur ve tutar kaybolmaz."""
    receipt = WholesaleReceipt.objects.select_for_update().filter(
        store_id=line.store_id, process_no=line.process_no).first()
    if receipt is None:
        return
    entry = {'line': str(line.pk), 'name': line.product.name, 'at': timezone.now().isoformat(),
             'by': user.get_full_name() or user.username}
    if line.bound_currency:
        entry.update(currency=line.bound_currency, rate=str(line.bound_rate), amount=str(line.bound_amount),
                     hs=str(quant(line.bound_amount / line.bound_rate, 'HS')))
    receipt.meta = {**receipt.meta, 'bindings': [*receipt.meta.get('bindings', []), entry]}
    receipt.save(update_fields=['meta'])


@transaction.atomic
def bind_receipt(receipt_id, *, user, data):
    """Fişteki has değeri olan bütün satırlar aynı kurla bağlanır ya da çözülür."""
    receipt = WholesaleReceipt.objects.filter(pk=receipt_id, store=user.store).first()
    if receipt is None:
        raise ValidationError(_('Fiş bulunamadı.'))
    lines = [p for p in receipt_rows(receipt).filter(product__isnull=False, price_hs__gt=0, is_deleted=False)
             .exclude(is_status='CANCELED') if line_effect(p)[0] == 'HS']
    if not lines:
        raise ValidationError(_('Has değeri olan satır bulunamadı.'))
    for p in lines:
        bind_line(p.pk, user=user, data={**data, 'hs': None})
    return receipt


# ── İptal ──────────────────────────────────────────────────────────────────

def sync_status(process_no, store_id):
    """Fiş durumu satırlardan türetilir; iptal hangi ekrandan yapılırsa yapılsın doğru kalır."""
    receipt = WholesaleReceipt.objects.filter(store_id=store_id, process_no=process_no).exclude(
        status=Status.DRAFT).first()
    if receipt is None:
        return
    rows = receipt_rows(receipt).filter(supplier__isnull=False)
    active = rows.filter(is_deleted=False).exclude(is_status='CANCELED')
    if active.exists():
        receipt.status = Status.PARTIAL if active.count() < rows.count() else Status.COMPLETED
    elif SupplierLedger.objects.filter(process_no=process_no, supplier__store_id=store_id, is_active=True).exists():
        receipt.status = Status.PARTIAL if rows.exists() else Status.COMPLETED
    else:
        receipt.status, receipt.canceled_at = Status.CANCELED, receipt.canceled_at or timezone.now()
    receipt.save(update_fields=['status', 'canceled_at'])


def cancel_block_reason(receipt):
    if receipt.status not in (Status.COMPLETED, Status.PARTIAL):
        return _('Bu fiş iptal edilemez.')
    if receipt.is_legacy:
        # Eski kayıtlarda satırlar birbirini kapatmış olabilir; otomatik geri alma cariyi bozar.
        return _('Eski sürümden kalan fiş buradan iptal edilemez; İşlemler ekranını kullanın.')
    if Process.objects.filter(returned_from__process_no=receipt.process_no, returned_from__store=receipt.store,
                              is_deleted=False, is_status__in=('IN_PROGRESS', 'COMPLETED')).exists():
        return _('Bu alıştan iade yapılmış; önce iade fişini iptal edin.')
    return ''


def cancel(receipt, *, request, reason=''):
    """Stok, kasa ve cariyi birlikte geri alır → hata metni ya da ''."""
    from apps.process.operations import cancel_process_group
    with transaction.atomic():
        receipt = WholesaleReceipt.objects.select_for_update().get(pk=receipt.pk)
        blocked = cancel_block_reason(receipt)
        if blocked:
            raise ValidationError(blocked)
        lock_suppliers(*[s for s in (receipt.supplier, receipt.target_supplier) if s])
        response = cancel_process_group(request, receipt.process_no)
        if response.status_code != 200:
            import json
            raise ValidationError(json.loads(response.content).get('error_msg') or _('Fiş iptal edilemedi.'))
        receipt.refresh_from_db()
        receipt.canceled_by, receipt.cancel_reason = request.user, (reason or '')[:255]
        receipt.save(update_fields=['canceled_by', 'cancel_reason'])
    return receipt
