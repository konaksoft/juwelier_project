"""Satış ve tahsilatta ekrandan gelen numara, tutar ve kur sunucuda denetlenir."""
from decimal import Decimal
from unittest import mock

from django.urls import reverse

from apps.banking.models import BankAccount
from apps.customers.models import CustomerLedger, Customers
from apps.definitions.categories.models import Categories
from apps.process.models import Payment, Process
from apps.products.models import Products
from apps.stock_management.models import StockLedger, StockSnapshot
from apps.stock_management.services.cancel_service import cancel_stock_entry
from apps.stock_management.services.stock_service import StockService
from apps.stores.testing import TwoStoreTestCase
from apps.suppliers.models import SupplierLedger, Suppliers


class TamperingTests(TwoStoreTestCase):
    permission_codes = ('CUSTOMERS_COLLECT',)

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        category = Categories.objects.create(name='Ziynet')
        Products.objects.create(name='Has Altın 24 Ayar', is_protected=True,
                                buy_price_eur=100, sale_price_eur=102)
        cls.product = Products.objects.create(
            name='Çeyrek', store=cls.store_a, category=category, gram=Decimal('1.75'),
            product_mileage=916, buy_price_hs=Decimal('1.6'), sale_price_hs=Decimal('1.65'))
        cls.foreign = Products.objects.create(name='B', store=cls.store_b, category=category)
        cls.customer = Customers.objects.create(first_name='A', last_name='B')
        cls.customer.store.add(cls.store_a)
        cls.cashbox = BankAccount.objects.create(
            store=cls.store_a, name='Kasa', account_type='CASH', currency='EUR')

    def setUp(self):
        super().setUp()
        patcher = mock.patch('apps.banking.exchange_rate_service.get_current_has_rate',
                             return_value=Decimal('100'))
        patcher.start()
        self.addCleanup(patcher.stop)

    def line(self, **data):
        return self.client.post(reverse('process:add-process'), {
            'product_id': self.product.pk, 'operationType': 'PURCHASE', 'piece': 1, 'gram': 0,
            'unit_price': '100', 'sale_price_hs': '1', **data})

    def draft(self, **data):
        response = self.line(**data)
        self.assertTrue(response.json().get('result'), response.content[:300])
        return Process.objects.get(process_no=response.json()['process_no'])

    def test_number_of_a_ledger_row_is_not_reused(self):
        supplier = Suppliers.objects.create(store=self.store_b, company_name='T')
        row = SupplierLedger.objects.create(
            supplier=supplier, process_no='OB1765000000', amount_value=1, transaction_type='ENTRY', currency='HS')
        process = self.draft(process_no='OB1765000000')
        self.assertNotEqual(process.process_no, 'OB1765000000')
        Process.objects.filter(pk=process.pk).update(process_no='OB1765000000')
        self.client.post(reverse('process:delete'), {'ids[]': [str(process.pk)]})
        row.refresh_from_db()
        self.assertTrue(row.is_active)

    def test_completed_sale_is_final(self):
        process = self.draft()
        Process.objects.filter(pk=process.pk).update(is_status='COMPLETED')
        response = self.line(record_id=process.pk, unit_price='1')
        self.assertEqual(response.status_code, 400)
        process.refresh_from_db()
        self.assertEqual(process.amount, Decimal('100.00'))
        response = self.client.post(reverse('process:complete-process'), {
            'process_no': process.process_no, 'customer_id': self.customer.pk, 'cash_status': '0'})
        self.assertEqual(response.status_code, 404)
        self.assertNotEqual(self.draft(process_no=process.process_no).process_no, process.process_no)

    def test_invalid_line_values(self):
        for data in ({'operationType': 'BEDAVA'}, {'piece': -1}, {'piece': 0, 'gram': '-5'}, {'unit_price': '-1'}):
            with self.subTest(data=data):
                self.assertEqual(self.line(**data).status_code, 400)

    def test_commission_cannot_hide_the_debt(self):
        process = self.draft()
        for value in ('-100', '50'):
            response = self.client.post(reverse('process:complete-process'), {
                'process_no': process.process_no, 'customer_id': self.customer.pk,
                'is_manual_payment': '1', 'manual_cash': '0', 'commission_amount': value})
            self.assertEqual(response.status_code, 400, response.content[:300])
        process.refresh_from_db()
        self.assertEqual(process.is_status, 'IN_PROGRESS')

    def test_cart_decides_the_cash_direction(self):
        process = self.draft()
        response = self.client.post(reverse('process:complete-process'), {
            'process_no': process.process_no, 'customer_id': self.customer.pk, 'cash_status': '1',
            'channel': 'cash', 'bank_account_cash': self.cashbox.pk})
        self.assertTrue(response.json().get('result'), response.content[:300])
        self.assertTrue(Payment.objects.get(process_no=process.process_no).is_output)

    def test_collection_rate(self):
        CustomerLedger.objects.create(
            customer=self.customer, store=self.store_a, transaction_type='DEBT', amount_hs=10,
            amount_eur=1000, exchange_rate_eur=100, is_approved=True)
        data = {'customer_id': self.customer.pk, 'currency_type': 'TL', 'amount': '100',
                'direction': 'collection', 'bank_account_id': self.cashbox.pk}
        url = reverse('customers:save_debt_collection')
        for rate in ('0.1', '50', '500', 'NaN'):
            with self.subTest(rate=rate):
                self.assertFalse(self.client.post(url, {**data, 'exchange_rate': rate}).json()['result'])
        self.assertEqual(self.customer.balance_hs, Decimal('10.000'))
        response = self.client.post(url, {**data, 'exchange_rate': '100'}).json()
        self.assertTrue(response['result'], response)
        self.assertEqual(Customers.objects.get(pk=self.customer.pk).balance_hs, Decimal('9.000'))

    def test_collection_with_products_checks_the_gold_value(self):
        url = reverse('customers:cari-collect-with-products', args=[self.customer.pk])
        item = {'kind': 'scrap', 'name': '14 Ayar', 'mileage': 585, 'gram': '10', 'pieces': 0, 'tl_value': '585'}
        for value, ok in (('100', False), ('5.850', True)):
            with self.subTest(value=value), mock.patch(
                    'apps.customers.services.product_payment.get_current_has_rate', return_value=Decimal('100')):
                response = self.client.post(
                    url, {'direction': 'collect', 'items': [{**item, 'hs_value': value}]},
                    content_type='application/json').json()
                self.assertEqual(response['result'], ok, response)


class StockReversalTests(TwoStoreTestCase):
    def test_reversal_is_scoped_and_happens_once(self):
        product = Products.objects.create(name='U', store=self.store_b, is_gram_bullion=False)
        StockService.record_entry(
            product=product, store=self.store_b, quantity_pieces=5, quantity_gram=Decimal('0'),
            reason=StockLedger.Reason.PURCHASE, ref_type='x', ref_id='1', user=self.user)
        StockService.record_exit(
            product=product, store=self.store_b, quantity_pieces=1, quantity_gram=Decimal('0'),
            reason=StockLedger.Reason.PAYMENT_OUT, ref_type='customer_payment', ref_id='PAY-1', user=self.user)

        def cancel(store):
            return cancel_stock_entry(
                ref_type='customer_payment', ref_id='PAY-1', store=store)['cancelled_stock_count']

        self.assertEqual(cancel(self.store_a), 0)
        self.assertEqual([cancel(self.store_b) for _ in range(3)], [1, 0, 0])
        self.assertEqual(StockSnapshot.objects.get(product=product).stock_pieces, 5)
