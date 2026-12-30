"""Almanya için ortak sarrafiye ve döviz ürünleri.

Fiyatlar has gram cinsindendir; euro karşılığı canlı has fiyatından hesaplanır.
Döviz ürünlerinin fiyatı 0 kalır: kur apps/products/fx_rates.py üzerinden okunur.
"""
from decimal import Decimal, ROUND_HALF_UP

from django.db import migrations
from django.utils import timezone

# ad, 1 adedin gramı, milyem, alış çarpanı, satış çarpanı (çarpanlar has içeriğine uygulanır)
COINS = [
    ("Yeni Çeyrek", "1.75", "916.6", "1.00", "1.03"),
    ("Yeni Yarım", "3.50", "916.6", "1.00", "1.03"),
    ("Yeni Tam", "7.00", "916.6", "1.00", "1.03"),
    ("Yeni Gremse", "17.50", "916.6", "1.00", "1.03"),
    ("Yeni Ata", "7.20", "916.6", "1.00", "1.03"),
    ("Yeni 5li Ata", "36.00", "916.6", "1.00", "1.03"),
    ("Eski Çeyrek", "1.75", "916.6", "0.96", "0.99"),
    ("Eski Yarım", "3.50", "916.6", "0.96", "0.99"),
    ("Eski Tam", "7.00", "916.6", "0.96", "0.99"),
    ("Eski Gremse", "17.50", "916.6", "0.96", "0.99"),
    ("Eski Ata", "7.20", "916.6", "0.96", "0.99"),
    ("Eski 5li Ata", "36.00", "916.6", "0.96", "0.99"),
    ("Krügerrand 1 oz", "33.930", "916.7", "0.98", "1.04"),
    ("Maple Leaf 1 oz", "31.103", "999.9", "0.98", "1.04"),
    ("Wiener Philharmoniker 1 oz", "31.103", "999.9", "0.98", "1.04"),
    ("Britannia 1 oz", "31.103", "999.9", "0.98", "1.04"),
    ("American Eagle 1 oz", "33.931", "916.7", "0.98", "1.04"),
    ("Sovereign", "7.988", "916.7", "0.98", "1.04"),
    ("Vreneli 20 Franken", "6.452", "900", "0.98", "1.04"),
    ("20 Mark Kaiserreich", "7.965", "900", "0.98", "1.04"),
    ("1 Dukat", "3.491", "986", "0.98", "1.04"),
    ("4 Dukaten", "13.964", "986", "0.98", "1.04"),
]
BARS = [(f"Külçe {g} g", str(g), "999.9", "0.98", "1.04") for g in (1, 5, 10, 20, 50, 100)]
CURRENCIES = ["USD", "TRY", "GBP", "CHF", "CAD", "AUD", "JPY", "SAR", "AED", "QAR"]


def _hs(gram, mileage, factor):
    return (Decimal(gram) * Decimal(mileage) / 1000 * Decimal(factor)).quantize(
        Decimal("0.001"), rounding=ROUND_HALF_UP)


def seed(apps, schema_editor):
    Products = apps.get_model("products", "Products")
    Categories = apps.get_model("categories", "Categories")
    Currencies = apps.get_model("currencies", "Currencies")
    now = timezone.now()

    def add(category_name, name, order, **fields):
        category = Categories.objects.filter(name=category_name, is_deleted=False).first()
        if category is None or Products.objects.filter(name=name, store__isnull=True).exists():
            return
        Products.objects.create(
            name=name, category=category, store=None, display_order=order,
            is_protected=True, created_on=now, **fields)

    for order, (name, gram, mileage, buy, sale) in enumerate(COINS + BARS, start=1):
        add("Ziynet", name, order, gram=Decimal(gram), product_mileage=Decimal(mileage),
            buy_price_hs=_hs(gram, mileage, buy), sale_price_hs=_hs(gram, mileage, sale),
            is_gram_bullion=False, is_vat_exempt=True)

    # Gram bazlı ürünler; "Altın" kategorisi satış ekranlarında gizli olduğu için Ziynet'tedir.
    after = len(COINS + BARS)
    add("Ziynet", "Gram Altın", after + 1, gram=Decimal("1"), product_mileage=Decimal("995"),
        buy_price_hs=Decimal("0.985"), sale_price_hs=Decimal("1.005"),
        is_gram_bullion=True, is_vat_exempt=True)
    add("Ziynet", "22 Ayar Gram", after + 2, gram=Decimal("1"), product_mileage=Decimal("916"),
        buy_price_hs=Decimal("0.907"), sale_price_hs=Decimal("0.925"), is_gram_bullion=True)

    for order, code in enumerate(CURRENCIES, start=1):
        add("Döviz", f"{code}EUR", order, currency=code, price_currency="EUR",
            is_currency=True, is_gram_bullion=False, is_vat_exempt=True)

    # ECB görevi lira kurunu yalnız Currencies'te TRY kaydı varsa yazabiliyor.
    usd = Currencies.objects.filter(code__iexact="USD", is_deleted=False).first()
    if usd and not Currencies.objects.filter(code__iexact="TRY").exists():
        Currencies.objects.create(
            code="TRY", name="Turkish Lira", symbol="₺", created_by_id=usd.created_by_id, created_on=now)


class Migration(migrations.Migration):

    dependencies = [
        ("products", "0003_storeproductsetting"),
        ("categories", "0004_enable_ziynet"),
        ("currencies", "0001_initial"),
    ]

    operations = [
        # Ürünler satış kayıtlarına bağlanabildiği için geri alırken silinmez.
        migrations.RunPython(seed, reverse_code=migrations.RunPython.noop),
    ]
