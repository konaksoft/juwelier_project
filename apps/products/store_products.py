"""Mağazanın ürün listesi: ortak ürünler + kendi ürünleri, mağazaya özel fiyat, sıra ve gizleme."""
from decimal import Decimal

from django.db.models import BooleanField, IntegerField, OuterRef, Subquery, Value
from django.db.models.functions import Coalesce

from apps.products.models import StoreProductSetting


def with_store_settings(queryset, store):
    """store_order ve store_hidden alanlarını ekler; ayarı olmayan ürün kendi sırasıyla ve görünür gelir."""
    setting = StoreProductSetting.objects.filter(product=OuterRef('pk'), store=store)
    return queryset.annotate(
        store_order=Coalesce(
            Subquery(setting.values('display_order')[:1]), 'display_order', output_field=IntegerField()),
        store_hidden=Coalesce(
            Subquery(setting.values('is_hidden')[:1]), Value(False), output_field=BooleanField()),
    )


def effective_has_prices(buy, sale, use_custom, custom_buy, custom_sale):
    """Mağazanın girdiği has fiyatı; girilmemiş ya da 0 ise ürünün kendi fiyatı."""
    buy, sale = buy or Decimal('0'), sale or Decimal('0')
    if use_custom:
        buy = custom_buy if custom_buy and custom_buy > 0 else buy
        sale = custom_sale if custom_sale and custom_sale > 0 else sale
    return buy, sale
