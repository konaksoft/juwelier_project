"""Bir mağazanın ürünü başka mağazanın has fiyatını ve döviz kurunu değiştiremez."""
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse

from apps.accounts.models import Users
from apps.definitions.categories.models import Categories
from apps.products.models import Products
from apps.products.views import _manual_fx_rate
from apps.stores.models import Company, Stores
from apps.stores.services import compute_store_has_tl


class PriceIsolationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        company = Company.objects.create()
        cls.a = Stores.objects.create(store_id='10000000051', title='A', company=company)
        cls.b = Stores.objects.create(store_id='10000000052', title='B', company=company)
        cls.category = Categories.objects.create(name='Ziynet')
        cls.user = Users.objects.create(username='admin_a', email='a@test.local', store=cls.a, is_superuser=True)

    def product(self, name, store, price, **extra):
        return Products.objects.create(
            name=name, store=store, category=self.category,
            buy_price_eur=price, sale_price_eur=price, **extra)

    def test_other_stores_gold_product_is_ignored(self):
        before = compute_store_has_tl(self.a)
        self.product('Has Altın 24 Ayar', self.b, Decimal('1'))
        self.product('has altın 24 ayar', self.b, Decimal('2'))
        self.assertEqual(compute_store_has_tl(self.a), before)

    def test_own_gold_products_do_not_crash(self):
        self.product('Has Altın 24 Ayar', self.a, Decimal('90'))
        self.product('Has Altın 24 Ayar', self.a, Decimal('90'))
        self.assertEqual(compute_store_has_tl(self.a), (Decimal('90.00'), Decimal('90.00')))

    def test_shared_product_comes_first(self):
        self.product('Has Altın 24 Ayar', self.a, Decimal('1'))
        self.product('Has Altın 24 Ayar', None, Decimal('95'), is_protected=True)
        self.assertEqual(compute_store_has_tl(self.a)[0], Decimal('95.00'))

    def test_other_stores_fx_product_is_ignored(self):
        self.product('USDEUR', self.b, Decimal('5'))
        self.assertIsNone(_manual_fx_rate('USD', 'EUR', self.a))
        self.assertEqual(_manual_fx_rate('USD', 'EUR', self.b), 5.0)

    def test_shared_product_cannot_be_deleted_by_a_store(self):
        shared = self.product('22 Ayar Gram', None, Decimal('80'))
        self.client.force_login(self.user)
        response = self.client.post(reverse('products:delete_single', args=[shared.pk]))
        self.assertEqual(response.status_code, 403)
        shared.refresh_from_db()
        self.assertFalse(shared.is_deleted)
