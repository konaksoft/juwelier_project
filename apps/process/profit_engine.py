"""Kârlılık motoru: maliyet, alış kârı, satış kârı, iade etkisi ve dönem özeti.

Bütün tutarlar mağazanın ana parası (euro) cinsindendir; has yalnız ikinci göstergedir.

    toplam kâr (gross_profit) = KDV'siz satış − ödenen maliyet
    alış kârı                 = ürün kartındaki alış fiyatı − ödenen (alışta tanınır)
    satış kârı                = toplam kâr − o malın alışta zaten tanınmış payı

Alışta tanınan kâr stokta bekler ve mal satıldıkça payı düşülür; stok bitince iki tarafın toplamı
satış − ödenen tutarına eşit olur. Değerler işlem anında satıra yazılır, sonradan değişen kur ya da
kart fiyatı geçmişi değiştirmez. Bilinmeyen maliyet ya da kart fiyatı tahmin edilmez.
"""
import logging
from collections import namedtuple
from decimal import ROUND_HALF_UP, Decimal

from django.conf import settings
from django.db.models import Q, Sum

from apps.process.models import Process
from apps.products.store_products import effective_has_prices
from apps.stock_management.models import StockSnapshot
from apps.stock_management.services.stock_service import piece_weight

log = logging.getLogger(__name__)

ZERO, ONE = Decimal('0'), Decimal('1')
CENT, MILLI, FOUR = Decimal('0.01'), Decimal('0.001'), Decimal('0.0001')
# Gram başına has 1'i geçemez; üstündeki değer eski kayıtlarda parçanın toplam hasıdır.
MAX_GRAM_HAS = Decimal('1.05')
PROFIT_FIELDS = ('gross_profit', 'net_profit', 'cost_amount_eur', 'cost_amount_hs', 'gross_profit_hs',
                 'reference_buy_eur', 'purchase_profit_eur', 'recognized_profit_eur', 'profit_source')


class Source:
    STOCK = 'STOCK'            # stoktaki ortalama maliyet
    CARD = 'CARD'              # stok maliyeti yok, ürün kartındaki alış fiyatı
    FORM = 'FORM'              # hızlı satışta elle girilen maliyet
    CASHBOX = 'CASHBOX'        # döviz: kasadaki ortalama alış kuru
    SALE = 'SALE'              # iade: asıl satışın maliyeti
    UNKNOWN = 'UNKNOWN'        # maliyet ya da kart fiyatı yok
    NOT_APPLICABLE = 'NONE'    # döviz, saat, pırlanta, hurda ve bilezik havuzu: alışta kâr tanınmaz


Cost = namedtuple('Cost', 'eur hs source')


def _dec(value):
    return Decimal(str(value or 0))


def _q(value, step=CENT):
    return value.quantize(step, rounding=ROUND_HALF_UP)


# ── Miktar ve maliyet ──────────────────────────────────────────────────────

def is_unique(product):
    return bool(product.barcode) and not product.is_scrap


def is_metal(product):
    return (product.material_type or 'GOLD') in ('GOLD', 'SILVER')


def by_gram(product):
    return bool(not product.barcode and (product.is_scrap or product.is_gram_bullion)) and is_metal(product)


def quantity(process):
    """Satış birimiyle miktar: gram ürününde gram, diğerlerinde adet."""
    if by_gram(process.product) or not process.piece:
        return _dec(process.gram)
    return Decimal(process.piece)


def unit_weight(product):
    """Bir adedin gramı; adetle satılan ama maliyeti gram başına tutulan altında. Diğerlerinde 0."""
    if is_unique(product) and is_metal(product):
        return _dec(product.gram)
    return piece_weight(product)


def stock_of(store, product):
    snap = StockSnapshot.objects.filter(store=store, product=product).first()
    if snap is None:
        return ZERO
    return snap.stock_gram if by_gram(product) else Decimal(snap.stock_pieces)


def _rate(process):
    return _dec(process.hs_rate_buy_eur) or _dec(process.hs_rate_sale_eur)


def card_buy_price(store, product, rate):
    """Mağazada geçerli kart alış fiyatı (euro, has); barkodluda parçanın toplamı. Girilmemişse 0."""
    snap = StockSnapshot.objects.filter(store=store, product=product).first()
    has = _dec(product.buy_price_hs)
    if snap:
        has, _sale = effective_has_prices(has, ZERO, snap.use_custom_pricing, snap.custom_buy_price_hs, None)
    if has > 0 and is_metal(product):
        return has * rate, has
    return _dec(product.buy_price_eur), ZERO


def resolve_cost(process):
    """Satılan miktarın toplam maliyeti (euro, has, kaynak). Bilinmeyen parça None."""
    product, qty, rate = process.product, quantity(process), _rate(process)
    snap = StockSnapshot.objects.filter(store=process.store, product=product).first()
    if snap:
        wac_eur, wac_hs = _dec(snap.weighted_avg_cost_eur), _dec(snap.weighted_avg_cost_hs)
        legacy_total = is_unique(product) and wac_hs > MAX_GRAM_HAS
        basis = qty * (ONE if legacy_total else unit_weight(product) or ONE)
        has = wac_hs * basis if is_metal(product) else ZERO
        eur = wac_eur * basis or has * rate
        if eur > 0 or has > 0:
            return Cost(_q(eur) or None, _q(has, MILLI) or None, Source.STOCK)
    eur, has = card_buy_price(process.store, product, rate)
    if eur > 0 or has > 0:
        return Cost(_q(eur * qty) or None, _q(has * qty, MILLI) or None, Source.CARD)
    return Cost(None, None, Source.UNKNOWN)


# ── Alışta tanınan kârın stokta bekleyen kısmı ─────────────────────────────

def pending_purchase_profit(store, product):
    """Alışta tanınmış, malı henüz satılmamış kâr. Eksi olabilir (kart fiyatının üstünde alış)."""
    from apps.store_transfers.models import StoreTransferItem as Item
    rows = Process.objects.filter(store=store, product=product, is_deleted=False).exclude(is_status='CANCELED')
    bought = rows.exclude(waiting_stock=True).aggregate(s=Sum('purchase_profit_eur'))['s']
    released = rows.aggregate(s=Sum('recognized_profit_eur'))['s']
    items = Item.objects.filter(purchase_profit_eur__isnull=False)
    came = items.filter(destination_stock_ledger__product=product, destination_stock_ledger__store=store,
                        item_status=Item.ItemStatus.ACCEPTED).aggregate(s=Sum('purchase_profit_eur'))['s']
    left = items.filter(product=product, transfer__source_store=store).exclude(
        item_status=Item.ItemStatus.REJECTED).aggregate(s=Sum('purchase_profit_eur'))['s']
    return _dec(bought) - _dec(released) + _dec(came) - _dec(left)


def pending_share(store, product, qty, stock_before):
    """Çıkan miktarın payı; son mal çıkarken kalanın tamamı."""
    pending = pending_purchase_profit(store, product)
    if not pending or qty <= 0:
        return ZERO
    return _q(pending * min(ONE, qty / stock_before)) if stock_before > 0 else _q(pending)


# ── Mühürleme ──────────────────────────────────────────────────────────────

def _save(process):
    process.save(update_fields=PROFIT_FIELDS)


def _write(process, *, revenue, revenue_hs, cost, share):
    process.cost_amount_eur, process.cost_amount_hs = cost.eur, cost.hs or ZERO
    process.gross_profit = process.net_profit = _q(revenue - cost.eur)
    process.gross_profit_hs = _q(revenue_hs - cost.hs, FOUR) if cost.hs and revenue_hs else None
    process.recognized_profit_eur, process.profit_source = share, cost.source


def _write_unknown(process):
    process.cost_amount_eur = process.cost_amount_hs = process.gross_profit = process.net_profit = ZERO
    process.gross_profit_hs = process.recognized_profit_eur = None
    process.profit_source = Source.UNKNOWN


def include_vat(process):
    """KDV dahil girilmiş satışta verginin satıra ayrılması (hızlı satış)."""
    product = process.product
    if product and not product.is_vat_exempt and not product.is_currency and not process.vat_amount:
        process.vat_amount = _q(process.amount - process.amount / (1 + settings.VAT_RATE))
        process.save(update_fields=['vat_amount'])


def seal_sale(process, *, stock_before, fx_costs=None, settled_has_rate=None, form_cost=None):
    """Satışın maliyetini ve kârını satıra yazar.

    stock_before: bu satır çıkmadan önceki stok. settled_has_rate: bedeli has olan toptan satışta has kuru;
    böyle satışın kârı hasta doğar ve o kurla euroya çevrilir (kur yoksa 0 verilir, yalnız has yazılır). form_cost: yalnız başka maliyet yoksa kullanılır.
    """
    product = process.product
    if process.transaction_type != 'SALE' or product is None:
        return
    if product.is_currency:
        from apps.banking.services import get_currency_code_from_product
        if fx_costs is None:
            from apps.products.fx_rates import get_fx_average_costs
            fx_costs = get_fx_average_costs(process.store)
        unit = fx_costs.get(get_currency_code_from_product(product))
        if unit:
            _write(process, revenue=_dec(process.amount), revenue_hs=None,
                   cost=Cost(_q(_dec(unit) * process.piece), None, Source.CASHBOX), share=None)
        else:
            _write_unknown(process)
        return _save(process)

    cost = resolve_cost(process)
    if cost.eur is None and form_cost:
        cost = Cost(_q(form_cost), None, Source.FORM)
    if settled_has_rate is not None and cost.hs:
        cost = cost._replace(eur=_q(cost.hs * settled_has_rate) or None)
        revenue_hs = _dec(process.price_hs)
        revenue = revenue_hs * settled_has_rate
    else:
        revenue = _dec(process.amount) - _dec(process.vat_amount)
        sale_rate = _dec(process.hs_rate_sale_eur) or _dec(process.hs_rate_buy_eur)
        revenue_hs = revenue / sale_rate if sale_rate else None
    if cost.eur is None or revenue <= 0:
        _write_unknown(process)
        if settled_has_rate is not None and cost.hs and revenue_hs:
            process.cost_amount_hs, process.gross_profit_hs = cost.hs, _q(revenue_hs - cost.hs, FOUR)
    else:
        _write(process, revenue=revenue, revenue_hs=revenue_hs, cost=cost,
               share=pending_share(process.store, product, quantity(process), stock_before))
    _save(process)


def _has_card_reference(process):
    """Hurda ve bilezik havuzunun kartı ilk alıştan oluşur; saat ve pırlantanın has değeri yoktur."""
    from apps.bracelets.models import Bracelets
    product = process.product
    return not (product.is_currency or product.is_scrap or not is_metal(product) or is_unique(product)
                or Bracelets.objects.filter(product=product, store=process.store).exists())


def seal_purchase(process, *, paid=None):
    """Alış kârı = kart alış fiyatı − ödenen. Kart fiyatı yoksa kâr tanınmaz, tamamı satışta görünür."""
    if process.transaction_type != 'PURCHASE' or process.product is None:
        return
    paid = _dec(process.amount) if paid is None else paid
    process.reference_buy_eur = process.purchase_profit_eur = None
    if not _has_card_reference(process):
        process.profit_source = Source.NOT_APPLICABLE
        return _save(process)
    unit, _has = card_buy_price(process.store, process.product, _rate(process))
    if unit > 0 and paid > 0:
        process.reference_buy_eur = _q(unit * quantity(process))
        process.purchase_profit_eur = process.reference_buy_eur - _q(paid)
        process.profit_source = Source.CARD
    else:
        process.profit_source = Source.UNKNOWN
    _save(process)


def seal_supplier_return(process):
    """Tedarikçiye dönen malın alışta tanınmış kârı geri alınır."""
    origin = process.returned_from
    if origin is None or origin.purchase_profit_eur is None or not quantity(origin):
        return
    process.purchase_profit_eur = -_q(origin.purchase_profit_eur * quantity(process) / quantity(origin))
    process.profit_source = Source.CARD
    _save(process)


def original_sale(process):
    """İade edilen malın son satışı: önce aynı müşteriye, yoksa mağazanın son satışı."""
    sales = Process.objects.filter(
        store=process.store, product=process.product, transaction_type='SALE', is_status='COMPLETED',
        is_deleted=False, cost_amount_eur__gt=0).order_by('-date')
    own = sales.filter(customer_id=process.customer_id).first() if process.customer_id else None
    return own or sales.first()


def seal_return(process):
    """İade satışın tersidir: kâr geri alınır, mal satıldığı maliyetle stoğa döner.

    Stok girişinin birim maliyetini (has, euro) döndürür; asıl satış bulunamazsa None ve kâr değişmez.
    """
    if process.product is None or process.product.is_currency:
        return None
    sale = original_sale(process)
    qty = quantity(process)
    if sale is None or not quantity(sale) or not sale.amount or qty <= 0:
        process.profit_source = Source.UNKNOWN
        _save(process)
        return None
    ratio = qty / quantity(sale)
    refund = _dec(process.amount) * (ONE - _dec(sale.vat_amount) / sale.amount)
    cost = _q(sale.cost_amount_eur * ratio)
    process.cost_amount_eur, process.cost_amount_hs = cost, _q(_dec(sale.cost_amount_hs) * ratio, MILLI)
    process.gross_profit = process.net_profit = _q(cost - refund)
    process.gross_profit_hs = -_q(sale.gross_profit_hs * ratio, FOUR) if sale.gross_profit_hs is not None else None
    process.recognized_profit_eur = -_q(sale.recognized_profit_eur * ratio) if sale.recognized_profit_eur else None
    process.profit_source = Source.SALE
    _save(process)
    return process.cost_amount_hs / qty, cost / qty


def safely(seal, process, **kwargs):
    """Kâr hesabı işlemi durdurmaz; hata olursa satır işaretlenir ve kayda yazılır."""
    from django.db import transaction
    try:
        with transaction.atomic():
            return seal(process, **kwargs)
    except Exception:
        log.exception('Kâr hesaplanamadı (process_id=%s)', process.pk)
        _write_unknown(process)
        process.purchase_profit_eur = process.reference_buy_eur = None
        _save(process)
        return None


# ── Okuma: satır, dönem ve dağılım ─────────────────────────────────────────

def components(process):
    """Satırın kâr parçaları (euro). Bilinmeyen değer None."""
    kind = process.transaction_type
    if kind in ('PURCHASE', 'SUPPLIER_RETURN'):
        return {'total': None, 'purchase': process.purchase_profit_eur, 'sale': None,
                'reference': process.reference_buy_eur, 'total_hs': None, 'cost': None,
                'source': process.profit_source}
    known = kind in ('SALE', 'RETURN') and bool(process.cost_amount_eur)
    total = process.gross_profit if known else None
    share = _dec(process.recognized_profit_eur) if known else None
    return {'total': total, 'purchase': share, 'sale': total - share if known else None, 'reference': None,
            'total_hs': process.gross_profit_hs if known else None,
            'cost': process.cost_amount_eur if known else None, 'source': process.profit_source}


def profit_rows(store, start=None, end=None):
    """Tamamlanmış alış, satış ve iade satırları; start dahil, end hariç."""
    rows = Process.objects.filter(
        store=store, is_deleted=False, is_status='COMPLETED', bank_account__isnull=True, product__isnull=False,
        transaction_type__in=('PURCHASE', 'SALE', 'RETURN', 'SUPPLIER_RETURN'))
    if start is not None:
        rows = rows.filter(date__gte=start)
    if end is not None:
        rows = rows.filter(date__lt=end)
    return rows


def _empty():
    return {'revenue': ZERO, 'cost': ZERO, 'gross': ZERO, 'gross_hs': ZERO, 'purchase_profit': ZERO,
            'sale_profit': ZERO, 'total_profit': ZERO, 'returns': ZERO, 'sales': 0, 'unknown': 0,
            'unknown_revenue': ZERO}


def _add(line, process):
    part, kind = components(process), process.transaction_type
    if kind in ('PURCHASE', 'SUPPLIER_RETURN'):
        line['purchase_profit'] += _dec(part['purchase'])
        line['total_profit'] += _dec(part['purchase'])
        return
    net = _dec(process.amount) - _dec(process.vat_amount)
    if kind == 'SALE':
        # Bedeli has olan toptan satışta euro tutar yazılmaz; ciro maliyet + kârdır.
        net = net or _dec(process.cost_amount_eur) + _dec(process.gross_profit)
        line['sales'] += 1
        line['revenue'] += net
    else:
        if part['total'] is not None:
            net = part['cost'] - part['total']
        line['returns'] += net
    if part['total'] is None:
        line['unknown'] += 1
        line['unknown_revenue'] += net
        return
    line['cost'] += part['cost'] if kind == 'SALE' else -part['cost']
    line['gross'] += part['total']
    line['gross_hs'] += _dec(part['total_hs'])
    line['sale_profit'] += part['sale']
    line['total_profit'] += part['sale']


def expenses_between(store, start=None, end=None):
    """(gider, diğer gelir): gelir gider defterinden, geri alınanlar hariç."""
    from apps.banking.models import IncomeExpenseLedger as Ledger
    rows = Ledger.objects.filter(store=store, is_reversed=False, parent__isnull=True)
    if start is not None:
        rows = rows.filter(created_on__gte=start)
    if end is not None:
        rows = rows.filter(created_on__lt=end)
    income = Q(entry_type__in=(Ledger.EntryType.FX_GAIN_INCOME, Ledger.EntryType.OTHER_INCOME))
    sums = rows.aggregate(income=Sum('amount_eur', filter=income), expense=Sum('amount_eur', filter=~income))
    return _dec(sums['expense']), _dec(sums['income'])


def summary(store, start=None, end=None):
    """Dönem kârı.

    gross: satışların KDV'siz cirosu − maliyeti, iadeler düşülmüş. total_profit: dönemde doğan kâr
    (alış kârı + satış kârı). net_profit = gross + diğer gelir − giderler.
    unknown: maliyeti bilinmediği için kâra girmeyen satır sayısı.
    """
    line = _empty()
    for process in profit_rows(store, start, end).select_related('product'):
        _add(line, process)
    line['expenses'], line['other_income'] = expenses_between(store, start, end)
    line['net_profit'] = line['gross'] + line['other_income'] - line['expenses']
    return line


GROUPS = {
    'product': lambda p: (p.product_id, p.product.name),
    'category': lambda p: (p.product.category_id, p.product.category.name if p.product.category else ''),
    'employee': lambda p: (p.employee_id, _person(p.employee)),
    'customer': lambda p: ((p.customer_id, str(p.customer).strip()) if p.customer_id
                           else (p.supplier_id, p.supplier.company_name or '') if p.supplier_id else (None, '')),
    'receipt': lambda p: (p.process_no, p.process_no or ''),
}


def _person(user):
    return (f'{user.first_name or ""} {user.last_name or ""}'.strip() or user.username) if user else ''


def breakdown(store, by, start=None, end=None):
    """Kârın dağılımı (GROUPS). Adı olmayan grup '' ile döner; grupların toplamı dönem toplamına eşittir."""
    groups = {}
    for process in profit_rows(store, start, end).select_related(
            'product', 'product__category', 'employee', 'customer', 'supplier'):
        key, name = GROUPS[by](process)
        _add(groups.setdefault(key, {'key': key, 'name': name, **_empty()}), process)
    return sorted(groups.values(), key=lambda line: -line['total_profit'])
