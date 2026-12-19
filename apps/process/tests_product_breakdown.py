"""Personel detayındaki ürün kırılımı ucu."""
from decimal import Decimal

from django.urls import reverse
from django.utils import timezone

from apps.process.models import Process
from apps.products.models import Products
from apps.stores.testing import TwoStoreTestCase


class ProductBreakdownTests(TwoStoreTestCase):
    permission_codes = ('ACCOUNTS_EMPLOYEE_DETAIL_VIEW',)

    def setUp(self):
        super().setUp()
        product = Products.objects.create(name='Alyans')
        for store, kind, amount in ((self.store_a, 'SALE', 100), (self.store_a, 'SALE', 50),
                                    (self.store_a, 'PURCHASE', 30), (self.store_b, 'SALE', 999)):
            Process.objects.create(
                store=store, employee=self.user, product=product, transaction_type=kind,
                piece=1, amount=Decimal(amount), is_status='COMPLETED', date=timezone.now())

    def _rows(self, **params):
        return self.client.get(reverse('process:product-breakdown'), params).json()['data']

    def test_sums_by_product_in_own_store(self):
        today = timezone.localdate().strftime('%d/%m/%Y')
        self.assertEqual(self._rows(employee_id=self.user.pk, date_from=today, date_to=today), [
            {'product': 'Alyans', 'sale_qty': 2, 'sale_amount': 150.0, 'buy_qty': 1, 'buy_amount': 30.0}])

    def test_other_dates_and_bad_employee_are_empty(self):
        self.assertEqual(self._rows(employee_id=self.user.pk, date_from='01/01/2000', date_to='02/01/2000'), [])
        self.assertEqual(self._rows(employee_id='x'), [])
