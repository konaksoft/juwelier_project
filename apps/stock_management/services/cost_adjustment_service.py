"""Ortalama maliyeti elle düzeltme ve geri alma. Maliyete elle yazan tek yol burasıdır."""
from decimal import Decimal, ROUND_HALF_UP

from django.db import transaction
from django.utils.translation import gettext as _

from apps.products.fx_rates import RATE_Q, get_fx_average_costs, get_fx_rate
from apps.stock_management.models import CostAdjustment, StockSnapshot
from apps.stock_management.services.stock_service import (
    _invalidate_dashboard_assets_cache, piece_weight, wac_per_unit,
)
from apps.stores.models import Stores

ZERO = Decimal('0')
MAX_HS_PER_GRAM = Decimal('1.5')  # 1 gram üründe has 1'i geçmez; pay işçilik içindir
MAX_FX_FACTOR = 5                 # 51,2 ile 0,0195 gibi ters yazılmış kuru yakalar


class CostAdjustmentError(Exception):
    """Kullanıcıya gösterilebilir hata."""


def _fx_code(product):
    from apps.banking.services import get_currency_code_from_product
    return get_currency_code_from_product(product)


def _fx_quantity(store, code):
    from apps.banking.services import FXBalanceReader
    return Decimal(FXBalanceReader.get_balance(store, code) or 0)


def _snapshot(store, product, lock=False):
    rows = StockSnapshot.objects.select_for_update() if lock else StockSnapshot.objects
    return rows.filter(store=store, product=product).first()


def current_cost(store, product, *, lock=False):
    """{'quantity', 'unit_cost', 'snapshot'}; birim CostAdjustment ile aynıdır."""
    if product.is_currency:
        code = _fx_code(product)
        return {'quantity': _fx_quantity(store, code), 'snapshot': None,
                'unit_cost': get_fx_average_costs(store).get(code, ZERO)}
    snap = _snapshot(store, product, lock)
    if snap is None:
        return {'quantity': ZERO, 'unit_cost': ZERO, 'snapshot': None}
    quantity = snap.stock_gram if product.is_gram_bullion else Decimal(snap.stock_pieces)
    return {'quantity': quantity, 'snapshot': snap,
            'unit_cost': wac_per_unit(product, snap.weighted_avg_cost_hs)}


def _per_gram(product, unit_cost):
    return (unit_cost / (piece_weight(product) or Decimal('1'))).quantize(
        Decimal('0.0001'), rounding=ROUND_HALF_UP)


def _check_plausible(store, product, unit_cost):
    if product.is_currency:
        rate = get_fx_rate(store, _fx_code(product))
        if rate and not rate.buy / MAX_FX_FACTOR <= unit_cost <= rate.buy * MAX_FX_FACTOR:
            raise CostAdjustmentError(_('Girilen maliyet güncel kurdan çok uzak. 1 birim dövizin karşılığını yazın.'))
    elif not ZERO < _per_gram(product, unit_cost) <= MAX_HS_PER_GRAM:
        raise CostAdjustmentError(_('Girilen maliyet ürünün ağırlığına göre olası değil. Has gram olarak yazın.'))


def _write(store, product, now, unit_cost, cost_eur, **fields):
    snap = now['snapshot']
    old_eur = snap.weighted_avg_cost_eur if snap else ZERO
    if snap:
        snap.weighted_avg_cost_hs = _per_gram(product, unit_cost)
        snap.weighted_avg_cost_eur = cost_eur
        snap.save(update_fields=['weighted_avg_cost_hs', 'weighted_avg_cost_eur', 'updated_on'])
    row = CostAdjustment.objects.create(
        store=store, product=product, quantity=now['quantity'],
        old_unit_cost=now['unit_cost'], new_unit_cost=unit_cost,
        old_cost_eur=old_eur, new_cost_eur=cost_eur, **fields)
    transaction.on_commit(lambda: _invalidate_dashboard_assets_cache(store))
    return row


def _scaled_eur(product, now, unit_cost, hs_rate):
    """Alış anındaki has kuru korunur: euro maliyeti has maliyetiyle aynı oranda değişir."""
    snap = now['snapshot']
    if snap is None:
        return ZERO
    if snap.weighted_avg_cost_eur > 0 and now['unit_cost'] > 0:
        value = snap.weighted_avg_cost_eur * unit_cost / now['unit_cost']
    else:
        value = unit_cost / (piece_weight(product) or Decimal('1')) * hs_rate
    return value.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)


@transaction.atomic
def adjust_cost(*, store, product, unit_cost, reason, note='', user=None, hs_rate=ZERO):
    """`hs_rate`: 1 gram has kaç euro; yalnız stokta hiç euro maliyeti yoksa kullanılır."""
    Stores.objects.select_for_update().get(pk=store.pk)  # aynı mağazada iki düzeltme çakışmasın
    note = (note or '').strip()[:250]
    if reason not in CostAdjustment.Reason.values:
        raise CostAdjustmentError(_('Düzeltme nedeni seçilmelidir.'))
    if reason == CostAdjustment.Reason.OTHER and not note:
        raise CostAdjustmentError(_('"Diğer" seçildiğinde açıklama yazılmalıdır.'))
    now = current_cost(store, product, lock=True)
    if now['quantity'] <= 0:
        raise CostAdjustmentError(_('Stokta olmayan ürünün maliyeti düzeltilemez.'))
    unit_cost = Decimal(unit_cost).quantize(RATE_Q, rounding=ROUND_HALF_UP)
    _check_plausible(store, product, unit_cost)
    same = (unit_cost == now['unit_cost'] if product.is_currency
            else _per_gram(product, unit_cost) == now['snapshot'].weighted_avg_cost_hs)
    if same:
        raise CostAdjustmentError(_('Yeni maliyet mevcut maliyetle aynı.'))
    return _write(store, product, now, unit_cost, _scaled_eur(product, now, unit_cost, hs_rate),
                  reason=reason, note=note, created_by=user)


@transaction.atomic
def reverse_cost(*, adjustment, user=None):
    """Son düzeltmeyi ters kayıtla geri alır. Arada alış olduysa eski değer artık doğru olmaz."""
    store, product = adjustment.store, adjustment.product
    Stores.objects.select_for_update().get(pk=store.pk)
    latest = CostAdjustment.objects.filter(store=store, product=product).first()
    if adjustment.reversal_of_id or latest.pk != adjustment.pk:
        raise CostAdjustmentError(_('Yalnız son düzeltme geri alınabilir.'))
    now = current_cost(store, product, lock=True)
    unchanged = (now['unit_cost'] == adjustment.new_unit_cost if product.is_currency
                 else now['snapshot'] is not None and
                 now['snapshot'].weighted_avg_cost_hs == _per_gram(product, adjustment.new_unit_cost))
    if now['quantity'] <= 0 or not unchanged:
        raise CostAdjustmentError(_('Maliyet bu düzeltmeden sonra değişti. Yeni bir düzeltme girin.'))
    return _write(store, product, now, adjustment.old_unit_cost, adjustment.old_cost_eur,
                  reason=adjustment.reason, created_by=user, reversal_of=adjustment)
