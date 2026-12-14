"""Emanet yalnız kendi mağazasının müşterisi ve ürünüyle açılır."""
from datetime import datetime, timezone as dt_timezone
from decimal import Decimal
from unittest.mock import patch

from django.urls import reverse

from apps.custody.models import CustomerCustodyLedger
from apps.banking.models import BankAccount
from apps.customers.models import Customers
from apps.customers.services.custody_to_stock import CustodyToStockService
from apps.products.models import Products
from apps.stock_management.models import StockLedger
from apps.stock_management.services.stock_service import StockService
from apps.stores.testing import TwoStoreTestCase


class CustodyIsolationTests(TwoStoreTestCase):
    permission_codes = ('CUSTODY_ADD_CUSTODY',)

    def test_add(self):
        customers = []
        for store in (self.store_a, self.store_b):
            customer = Customers.objects.create(first_name='A', last_name='B')
            customer.store.add(store)
            customers.append(customer)
        own, foreign, shared = (Products.objects.create(name=f'U{n}', store=s)
                                for n, s in enumerate((self.store_a, self.store_b, None)))
        cases = ((customers[1], own, False), (customers[0], foreign, False),
                 (customers[0], own, True), (customers[0], shared, True))
        for customer, product, ok in cases:
            with self.subTest(product=product.name, ok=ok):
                before = CustomerCustodyLedger.objects.count()
                data = self.client.post(reverse('custody:add'), {
                    'customer_id': customer.pk, 'product_id': product.pk, 'emanet_turu': 'ziynet',
                    'quantity_piece': '1', 'unit_hs': '1.6', 'amount_hs': '1.6'}).json()
                self.assertEqual(data['result'], ok, data)
                self.assertEqual(CustomerCustodyLedger.objects.count() > before, ok)


class CustodyToStockTests(TwoStoreTestCase):
    permission_codes = ('CUSTODY_CUSTODY_GET_ALL', 'CUSTODY_CHANGE_STATUS')

    def setUp(self):
        super().setUp()
        self.customer = Customers.objects.create(first_name='A', last_name='B')
        self.customer.store.add(self.store_a)

    def _custody(self, mileage):
        pool = Products.objects.create(
            name='14 Ayar', store=self.store_a, is_scrap=True, is_gram_bullion=True, material_type='GOLD',
            product_mileage=mileage, buy_price_hs=mileage / Decimal('1000'))
        row = CustomerCustodyLedger.objects.create(
            customer=self.customer, store=self.store_a, product=pool,
            quantity_gram=Decimal('10'), amount_hs=Decimal('5.850'), process_no='E-1')
        StockService.record_entry(
            product=pool, store=self.store_a, quantity_gram=Decimal('10'), quantity_pieces=0,
            reason=StockLedger.Reason.CUSTODY_IN, ref_type='custody_manual', ref_id=str(row.id),
            unit_cost_hs=Decimal('0.585'), unit_cost_eur=Decimal('0'), hs_rate_eur=Decimal('0'),
            user=self.user, notes='')
        return pool, row

    def test_empty_scrap_pool_takes_the_custody_mileage(self):
        for before, after in ((Decimal('0'), Decimal('585')), (Decimal('595'), Decimal('595'))):
            with self.subTest(before=before):
                pool, row = self._custody(before)
                CustodyToStockService.transfer(custody_in=row, audit={'actor': self.user})
                pool.refresh_from_db()
                self.assertEqual(pool.product_mileage, after)
                self.assertEqual(pool.buy_price_hs, after / 1000)

    def test_cash_settlement_with_a_euro_register(self):
        self._custody(Decimal('585'))
        register = BankAccount.objects.create(
            store=self.store_a, name='Kasa', account_type='CASH', currency='EUR')
        with patch('apps.customers.services.collection.get_current_has_rate', return_value=Decimal('100')):
            response = self.client.post(reverse('custody:settlement'), {
                'customer_id': self.customer.id, 'method': 'cash', 'amount_hs': '2',
                'cash_amount_eur': '200', 'bank_account_id': register.id})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(register.get_balance(), Decimal('200'))

    def test_receipt_shows_local_time(self):
        _, row = self._custody(Decimal('585'))
        CustomerCustodyLedger.objects.filter(pk=row.pk).update(
            created_on=datetime(2026, 12, 14, 11, 0, tzinfo=dt_timezone.utc))
        data = self.client.get(reverse('custody:get_all'), {'draw': 1}).json()['data']
        self.assertEqual(data[0]['created_on'], '14/12/2026 12:00')
