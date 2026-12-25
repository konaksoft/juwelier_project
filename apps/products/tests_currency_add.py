"""Döviz ekleme formunda gram alanı yoktur; ürün para birimi ürünü olarak kaydedilir."""
from django.urls import reverse

from apps.products.models import Categories, Products
from apps.stores.testing import TwoStoreTestCase


class CurrencyAddTests(TwoStoreTestCase):
    permission_codes = ('PRODUCTS_PRODUCT_ADD',)

    def _post(self, category, name):
        return self.client.post(reverse('products:add'), {
            'name': name, 'category_id': str(category.pk), 'buy_price': '1,05', 'sale_price': '1,10',
            'order': '0'}).json()

    def test_currency_added_without_gram(self):
        doviz = Categories.objects.create(name='Döviz')
        data = self._post(doviz, 'CHF')
        self.assertFalse(data.get('error'), data)
        product = Products.objects.get(name='CHF')
        self.assertTrue(product.is_currency)
        self.assertEqual(product.store, self.store_a)

    def test_piece_product_still_needs_gram(self):
        ziynet = Categories.objects.create(name='Ziynet')
        data = self._post(ziynet, 'Ceyrek')
        self.assertTrue(data.get('error'))
        self.assertFalse(Products.objects.filter(name='Ceyrek').exists())
