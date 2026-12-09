"""
Milyem (binde saflık) giriş normalizasyonu.

Ürün milyemi 100–1000 aralığında olmalıdır (örn. 585, 750, 999). Kullanıcı
veya Excel bazen farklı biçimlerde girer:
    - Kesir biçimi : 0,585  → 585
    - Ayar biçimi  : 14     → 585   (8/9/10/14/18/21/22/24)
    - Hatalı değer : 1      → seçili ayar (gold_rate) varsa o kullanılır

Bu düzeltilmezse raporlarda "1 M" gibi ayar satırları ve 0 has oluşur.
"""
from decimal import Decimal, InvalidOperation

KARAT_TO_MILEAGE = {
    8: Decimal('333'), 9: Decimal('375'), 10: Decimal('416'), 14: Decimal('585'),
    18: Decimal('750'), 21: Decimal('875'), 22: Decimal('916'), 24: Decimal('999'),
}


def normalize_mileage(value, fallback=None):
    """
    Milyem değerini 100–1000 aralığına getirir.

    Args:
        value: Girilen milyem (Decimal/str/None).
        fallback: Değer düzeltilemezse kullanılacak milyem (örn. gold_rate).

    Returns:
        Decimal | None — düzeltilmiş milyem; boş girişte value aynen döner.
    """
    if value in (None, ''):
        return value
    try:
        v = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return value
    if v <= 0 or v >= 100:
        return v
    # 0 < v < 100: geçersiz milyem. Önce kullanıcının seçtiği ayar (gold_rate).
    try:
        fb = Decimal(str(fallback)) if fallback not in (None, '') else None
    except (InvalidOperation, ValueError, TypeError):
        fb = None
    if fb is not None and 100 <= fb <= 1000:
        return fb
    if v < 1:
        return (v * 1000).quantize(Decimal('1'))
    if v == v.to_integral_value() and int(v) in KARAT_TO_MILEAGE:
        return KARAT_TO_MILEAGE[int(v)]
    return v
