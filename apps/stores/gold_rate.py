"""Mağazanın has altın kuru: canlı fiyatın üstüne mağaza ayarları.

Elle kur açıksa yalnız o geçerlidir ve üstüne marj eklenmez.
Kapalıysa fiyat marjı satış kuruna eklenir; alış kuru değişmez.
"""
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP

from django.core.exceptions import ObjectDoesNotExist

CENT = Decimal('0.01')
_ROUNDING = {'up': ROUND_CEILING, 'down': ROUND_FLOOR, 'nearest': ROUND_HALF_UP}


def store_config(store):
    try:
        return store.config if store is not None else None
    except ObjectDoesNotExist:
        return None


def manual_gold_rate(store):
    """(alış, satış) ya da elle kur kullanılmıyorsa None."""
    config = store_config(store)
    if not config or not config.use_manual_has_rate:
        return None
    buy, sale = config.manual_has_buy or 0, config.manual_has_sale or 0
    return (Decimal(buy), Decimal(sale)) if buy > 0 and sale > 0 else None


def store_gold_rate(store, buy, sale):
    """Canlı (alış, satış) kurundan mağazanın kullandığı kur."""
    manual = manual_gold_rate(store)
    if manual:
        return manual
    config = store_config(store)
    buy, sale = Decimal(buy or 0), Decimal(sale or 0)
    if config and config.price_margin_percent and sale > 0:
        sale = (sale * (1 + Decimal(config.price_margin_percent) / 100)).quantize(CENT, rounding=ROUND_HALF_UP)
    return buy, sale


def round_store_price(store, value):
    """Kendiliğinden hesaplanan fiyatı mağazanın basamağına yuvarlar; elle yazılan fiyata uygulanmaz."""
    config, value = store_config(store), Decimal(str(value or 0))
    if not config or not config.price_rounding_enabled or value <= 0:
        return value
    step = Decimal(config.price_rounding_step)
    rounded = (value / step).to_integral_value(rounding=_ROUNDING[config.price_rounding_mode]) * step
    return rounded.quantize(CENT) if rounded > 0 else value
