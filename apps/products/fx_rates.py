"""Mağazanın döviz kurları: 1 birim döviz kaç birim ana para (Almanya'da euro).

Kaynak sırası:
  1) mağazanın elle girdiği kur (StoreProductSetting)
  2) "USDEUR" / "USDTRY" adlı ürünün fiyatı (0 ise atlanır)
  3) ECB referans kuru (Rates tablosu; alış ve satış aynı)
Kur okuyan her ekran bu modülü kullanır.
"""
from dataclasses import dataclass
from decimal import Decimal

from django.db.models import F, Q

from apps.settings.currency import get_store_primary_currency

RATE_Q = Decimal('0.000001')
MANUAL, PRODUCT, ECB, BASE = 'MANUAL', 'PRODUCT', 'ECB', 'BASE'


@dataclass(frozen=True)
class FxRate:
    buy: Decimal
    sale: Decimal
    source: str


def _manual_rates(store):
    from apps.banking.services import get_currency_code_from_product
    from apps.products.models import StoreProductSetting
    if store is None:
        return {}
    rates = {}
    rows = (StoreProductSetting.objects
            .filter(store=store, product__is_currency=True, product__is_deleted=False,
                    manual_buy_rate__gt=0, manual_sale_rate__gt=0)
            .select_related('product').order_by('updated_on'))
    for row in rows:
        code = get_currency_code_from_product(row.product)
        if code:
            rates[code] = FxRate(row.manual_buy_rate, row.manual_sale_rate, MANUAL)
    return rates


def _product_rate(code, base, store):
    from apps.products.models import Products
    # Mağazanın kendi ürünü ortak üründen önce gelir; başka mağazanın kuru hiç okunmaz.
    product = (Products.objects
               .filter(Q(store=store) | Q(store__isnull=True), name__istartswith=f'{code}{base}',
                       is_active=True, is_deleted=False)
               .filter(Q(sale_price_eur__gt=0) | Q(buy_price_eur__gt=0))
               .order_by(F('store').desc(nulls_last=True), 'id').first())
    if product is None:
        return None
    buy, sale = product.buy_price_eur or 0, product.sale_price_eur or 0
    return FxRate(Decimal(buy or sale), Decimal(sale or buy), PRODUCT)


def get_store_fx_rate(store, code, base):
    """Yalnız mağazanın belirlediği kur (elle girilen ya da ürün fiyatı); ECB'ye düşmez."""
    return _manual_rates(store).get(code) or _product_rate(code, base, store)


def get_ecb_fx_rate(code, base):
    from apps.live_board.tasks import _read_usd_to_currency_rate

    def usd_to(target):
        return Decimal('1') if target == 'USD' else _read_usd_to_currency_rate(target)

    to_base, to_code = usd_to(base), usd_to(code)
    if not to_base or not to_code:
        return None
    rate = (to_base / to_code).quantize(RATE_Q)
    return FxRate(rate, rate, ECB) if rate > 0 else None


def get_fx_rates_for_store(store, codes, base=None):
    """{kod: FxRate}; kuru bulunamayan kod sonuçta yer almaz."""
    base = (base or get_store_primary_currency(store)).upper()
    manual = _manual_rates(store)
    rates = {}
    for code in {str(c).upper() for c in codes if c}:
        if code == base:
            rate = FxRate(Decimal('1'), Decimal('1'), BASE)
        else:
            rate = manual.get(code) or _product_rate(code, base, store) or get_ecb_fx_rate(code, base)
        if rate:
            rates[code] = rate
    return rates


def get_fx_rate(store, code):
    return get_fx_rates_for_store(store, [code]).get(str(code or '').upper())


def get_fx_average_costs(store):
    """Elde duran dövizin ortalama alış maliyeti: {kod: ana para / birim}.

    Döviz kasası hareketleri sırayla işlenir; giriş ortalamayı değiştirir, çıkış değiştirmez.
    Bakiye düzeltme ve gider fişlerinin gerçek kuru yoktur: maliyeti değiştirmeden miktara eklenir.
    Elle girilen maliyet düzeltmesi (CostAdjustment) kendi tarihinden sonrası için geçerlidir.
    """
    from apps.banking.bank_views import _extract_fx_code_from_reference
    from apps.banking.services import get_currency_code_from_product
    from apps.process.models import Payment
    from apps.stock_management.models import CostAdjustment
    if store is None:
        return {}
    state = {}
    rows = (Payment.objects
            .filter(bank_account__store=store, bank_account__currency='FX', bank_account__is_deleted=False,
                    is_cancelled=False, is_approved=True, currency_amount__gt=0)
            .order_by('date', 'pk')
            .values_list('reference', 'is_output', 'currency_amount', 'amount', 'payment_type', 'date'))
    fixes = [(a.created_on, get_currency_code_from_product(a.product), a.new_unit_cost)
             for a in CostAdjustment.objects.filter(store=store, product__is_currency=True)
             .select_related('product').order_by('created_on')]

    def apply_fixes(until=None):
        while fixes and (until is None or fixes[0][0] < until):
            _on, code, cost = fixes.pop(0)
            if code in state:
                state[code] = (state[code][0], cost if state[code][0] > 0 else Decimal('0'))

    for reference, is_output, qty, amount, payment_type, paid_on in rows:
        apply_fixes(paid_on)
        code = _extract_fx_code_from_reference(reference)
        if not code:
            continue
        held, cost = state.get(code, (Decimal('0'), Decimal('0')))
        if is_output:
            held = max(held - qty, Decimal('0'))
        else:
            if payment_type != 'ADJUSTMENT':
                priced = held if cost > 0 else Decimal('0')
                cost = (priced * cost + amount) / (priced + qty)
            held += qty
        state[code] = (held, cost if held > 0 else Decimal('0'))
    apply_fixes()
    return {code: cost.quantize(RATE_Q) for code, (held, cost) in state.items() if held > 0 and cost > 0}
