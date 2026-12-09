"""
Kitco spot fiyatından Has Altın (24 ayar, 999) gram fiyatı.

Almanya kurulumunda Türkiye fiyat sağlayıcıları (PriceProvider/PriceQuote) ve
"Has Altın 24 Ayar" ürünü yoktur; has € karşılıkları bu yüzden 0 görünüyordu.
Bu modül KitcoPriceCache'teki GOLD/OZ fiyatını mağaza para birimine (varsayılan
EUR) göre gram fiyatına çevirir. fetch_kitco_live_rates Celery görevi cache'i
günceller.
"""
from decimal import Decimal, ROUND_HALF_UP

TROY_OZ_TO_GRAM = Decimal('31.1034768')
_ZERO = Decimal('0')


def kitco_gold_per_gram(currency: str = 'EUR'):
    """
    (alış, satış) gram fiyatı döndürür: Kitco bid → alış, ask → satış.
    Veri yoksa (0, 0).
    """
    try:
        from apps.live_board.models import KitcoPriceCache
        row = (KitcoPriceCache.objects
               .filter(currency=(currency or 'EUR').upper(),
                       metal_type=KitcoPriceCache.MetalType.GOLD,
                       unit=KitcoPriceCache.Unit.OZ)
               .order_by('-last_updated').first())
        if not row:
            return _ZERO, _ZERO
        bid = Decimal(str(row.bid_price or 0))
        ask = Decimal(str(row.ask_price or 0))
        if bid <= 0 and ask <= 0:
            return _ZERO, _ZERO
        if bid <= 0:
            bid = ask
        if ask <= 0:
            ask = bid
        q = Decimal('0.01')
        return ((bid / TROY_OZ_TO_GRAM).quantize(q, rounding=ROUND_HALF_UP),
                (ask / TROY_OZ_TO_GRAM).quantize(q, rounding=ROUND_HALF_UP))
    except Exception:
        return _ZERO, _ZERO


def kitco_quote_info(currency: str = 'EUR'):
    """Ekranda gösterim için son güncelleme zamanı."""
    try:
        from apps.live_board.models import KitcoPriceCache
        row = (KitcoPriceCache.objects
               .filter(currency=(currency or 'EUR').upper(),
                       metal_type=KitcoPriceCache.MetalType.GOLD,
                       unit=KitcoPriceCache.Unit.OZ)
               .order_by('-last_updated').first())
        return row.last_updated if row else None
    except Exception:
        return None
