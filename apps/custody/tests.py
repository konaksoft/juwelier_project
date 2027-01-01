"""Emanet yalnız kendi mağazasının müşterisi ve ürünüyle açılır."""
from datetime import datetime, timezone as dt_timezone
from decimal import Decimal
from unittest.mock import patch

from django.urls import reverse

from apps.custody.models import CustomerCustodyLedger
from apps.banking.models import BankAccount
from apps.customers.models import CustomerLedger, Customers
from apps.customers.services.custody_to_stock import CustodyToStockService
from apps.process.models import Payment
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
    permission_codes = ('CUSTODY_CUSTODY_GET_ALL', 'CUSTODY_CHANGE_STATUS', 'CUSTODY_DELETE')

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

    def _settle(self, currency='EUR', method='cash', amount='200', hs='2', **extra):
        register = BankAccount.objects.filter(store=self.store_a, currency=currency).first()
        register = register or BankAccount.objects.create(
            store=self.store_a, name=currency, account_type='CASH', currency=currency)
        with patch('apps.customers.services.collection.get_current_fx_rate', return_value=Decimal('0.5')):
            response = self.client.post(reverse('custody:settlement'), {
                'customer_id': self.customer.id, 'method': method, 'amount_hs': hs,
                'cash_amount_eur': amount, 'fx_amount': amount, 'currency': currency,
                'bank_account_id': register.id, **extra})
        return register, response

    def _reverse(self, row, **extra):
        return self.client.post(reverse('custody:reverse'), {'id': row.id, 'reason': 'test', **extra})

    def test_cash_settlement_pays_the_customer(self):
        _, row = self._custody(Decimal('585'))
        register, response = self._settle()
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(register.get_balance(), Decimal('-200'))
        payment = Payment.objects.get(bank_account=register)
        self.assertEqual((payment.is_output, payment.amount), (True, Decimal('200')))
        self.assertEqual(row.remaining_amount_hs, Decimal('3.850'))
        self.assertFalse(CustomerLedger.objects.filter(customer=self.customer).exists())

        out = CustomerCustodyLedger.objects.get(custody_type=CustomerCustodyLedger.CUSTODY_OUT)
        self.assertEqual(self._reverse(out).status_code, 200)
        self.assertEqual(register.get_balance(), Decimal('0'))
        payment.refresh_from_db()
        self.assertTrue(payment.is_cancelled)
        self.assertEqual(self._reverse(out).status_code, 400)
        self.assertEqual(register.get_balance(), Decimal('0'))

    def test_fx_settlement_pays_from_the_fx_register(self):
        self._custody(Decimal('585'))
        register, response = self._settle(currency='USD', method='fx')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(register.get_balance(), Decimal('-200'))
        payment = Payment.objects.get(bank_account=register)
        self.assertEqual((payment.amount, payment.currency_amount), (Decimal('100'), Decimal('200')))

    def test_payment_is_split_over_the_custody_rows(self):
        _, first = self._custody(Decimal('585'))
        self._custody(Decimal('585'))
        register, response = self._settle(hs='8', amount='100.01')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(register.get_balance(), Decimal('-100.01'))
        self.assertEqual(Payment.objects.filter(bank_account=register).count(), 2)
        # İlk emanet bağlı çıkışıyla iptal edilince yalnız onun payı döner (5.850 / 8 * 100.01).
        self.assertEqual(self._reverse(first, cascade='1').status_code, 200)
        self.assertEqual(register.get_balance(), Decimal('-26.88'))

    def test_deleting_the_settlement_row_returns_the_money(self):
        self._custody(Decimal('585'))
        register, _ = self._settle()
        out = CustomerCustodyLedger.objects.get(custody_type=CustomerCustodyLedger.CUSTODY_OUT)
        self.client.post(reverse('custody:delete'), {'ids[]': out.id})
        self.assertEqual(register.get_balance(), Decimal('0'))

    def test_refused_settlement_leaves_the_custody_untouched(self):
        _, row = self._custody(Decimal('585'))
        register, response = self._settle(currency='USD', method='cash')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(row.remaining_amount_hs, Decimal('5.850'))
        self.assertEqual(register.get_balance(), Decimal('0'))

    def test_receipt_shows_local_time(self):
        _, row = self._custody(Decimal('585'))
        CustomerCustodyLedger.objects.filter(pk=row.pk).update(
            created_on=datetime(2026, 12, 14, 11, 0, tzinfo=dt_timezone.utc))
        data = self.client.get(reverse('custody:get_all'), {'draw': 1}).json()['data']
        self.assertEqual(data[0]['created_on'], '14/12/2026 12:00')


class CustodyListTests(TwoStoreTestCase):
    permission_codes = ('CUSTODY_CUSTODY_GET_ALL',)

    def setUp(self):
        super().setUp()
        self.customer = Customers.objects.create(first_name='Ada', last_name='Kunde')
        self.customer.store.add(self.store_a)
        coin = Products.objects.create(name='Çeyrek', store=self.store_a)
        scrap = Products.objects.create(name='14 Ayar', store=self.store_a, is_scrap=True)
        self.open, self.partial, self.closed = (self.row('IN', product, no, '10') for product, no in (
            (coin, 'E-1'), (scrap, 'E-2'), (scrap, 'E-3')))
        self.row('OUT', scrap, 'E-2', '4', parent=self.partial, is_returned=True)
        self.row('OUT', scrap, 'E-3', '10', parent=self.closed, is_returned=True)
        self.row('IN', coin, 'E-9', '99', store=self.store_b)

    def row(self, kind, product, number, has, store=None, **fields):
        return CustomerCustodyLedger.objects.create(
            customer=self.customer, store=store or self.store_a, product=product, custody_type=kind, process_no=number,
            quantity_gram=Decimal(has), amount_hs=Decimal(has), created_by=self.user, **fields)

    def numbers(self, **params):
        return [row['process_no'] for row in self.client.get(reverse('custody:get_all'), {
            'length': -1, 'custody_type': 'IN', **params}).json()['data']]

    def test_filters(self):
        for params, expected in (
                ({}, ['E-1', 'E-2', 'E-3']), ({'state': 'open'}, ['E-1', 'E-2']), ({'state': 'partial'}, ['E-2']),
                ({'state': 'closed'}, ['E-3']), ({'kind': 'coin'}, ['E-1']), ({'kind': 'scrap'}, ['E-2', 'E-3']),
                ({'kind': 'bracelet'}, []), ({'date_to': '2020-01-01'}, []), ({'date_to': '2026-99-99'}, ['E-1', 'E-2', 'E-3']),
                ({'search[value]': 'ada e-2'}, ['E-2'])):
            with self.subTest(params=params):
                self.assertEqual(sorted(self.numbers(**params)), expected)
        self.assertEqual(self.numbers(view='receipt', custody_type=''), ['E-3', 'E-3', 'E-2', 'E-2', 'E-1'])

    def test_report_totals_and_excel(self):
        page = self.client.get(reverse('custody:report'))
        totals = page.context['totals']
        self.assertEqual((totals['count'], totals['left'], totals['IN'], totals['OUT']),
                         (5, Decimal('16'), Decimal('30'), Decimal('14')))
        self.assertEqual([(line['count'], line['left']) for line in totals['customers']], [(2, Decimal('16'))])
        for params in ({}, {'customer_id': 'x', 'date_from': 'x', 'state': 'partial'}):
            self.assertEqual(self.client.get(reverse('custody:report'), params).status_code, 200)
            self.assertEqual(self.client.get(reverse('custody:report_excel'), params).status_code, 200)
