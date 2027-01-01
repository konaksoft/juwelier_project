"""Döviz ekleme formunda gram alanı yoktur; ürün para birimi ürünü ve mağaza kuru olarak kaydedilir."""
from django.urls import reverse

from apps.products.models import Categories, Products, StoreProductSetting
from apps.stores.testing import TwoStoreTestCase


class CurrencyAddTests(TwoStoreTestCase):
    permission_codes = ('PRODUCTS_PRODUCT_ADD',)

    def _post(self, category, name):
        return self.client.post(reverse('products:add'), {
            'name': name, 'category_id': str(category.pk), 'buy_price': '1,05', 'sale_price': '1,10',
            'order': '0'}).json()

    def test_currency_added_without_gram(self):
        doviz = Categories.objects.create(name='Döviz')
        data = self._post(doviz, 'pln')
        self.assertFalse(data.get('error'), data)
        product = Products.objects.get(name='PLNEUR')
        self.assertTrue(product.is_currency)
        self.assertEqual(product.store, self.store_a)
        setting = StoreProductSetting.objects.get(product=product, store=self.store_a)
        self.assertEqual((str(setting.manual_buy_rate), str(setting.manual_sale_rate)), ('1.050000', '1.100000'))
        for name in ('PLN', 'EUR', 'Dolar'):  # listede var, ana para, tanınmayan
            with self.subTest(name=name):
                self.assertTrue(self._post(doviz, name).get('error'))

    def test_piece_product_still_needs_gram(self):
        ziynet = Categories.objects.create(name='Ziynet')
        data = self._post(ziynet, 'Ceyrek')
        self.assertTrue(data.get('error'))
        self.assertFalse(Products.objects.filter(name='Ceyrek').exists())
