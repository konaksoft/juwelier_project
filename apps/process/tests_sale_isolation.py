"""Perakende ve hızlı satış yalnız kendi mağazasının işlemi, ürünü ve müşterisiyle çalışır."""
from decimal import Decimal

from django.urls import reverse

from apps.banking.models import BankAccount
from apps.customers.models import Customers
from apps.definitions.categories.models import Categories
from apps.process.models import Process
from apps.products.models import Products
from apps.stores.testing import TwoStoreTestCase


class SaleIsolationTests(TwoStoreTestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        category = Categories.objects.create(name='Ziynet')
        Products.objects.create(name='Has Altın', buy_price_eur=100, sale_price_eur=101)
        cls.own, cls.foreign, cls.shared = (
            Products.objects.create(name=f'U{n}', store=s, category=category)
            for n, s in enumerate((cls.store_a, cls.store_b, None)))
        # Korumalı ürün (döviz, ziynet) başka mağazada tanımlı olsa da ortaktır
        cls.protected = Products.objects.create(
            name='Çeyrek', store=cls.store_b, category=category, is_protected=True)
        cls.customers = []
        for store in (cls.store_a, cls.store_b):
            customer = Customers.objects.create(first_name='A', last_name='B')
            customer.store.add(store)
            cls.customers.append(customer)
        cls.foreign_process = Process.objects.create(
            store=cls.store_b, process_no='P1', transaction_type='SALE', process_type='RETAIL',
            amount=Decimal('10'), is_status='IN_PROGRESS', product=cls.foreign)

    def _line(self, **data):
        return {'product_id': self.own.pk, 'operationType': 'PURCHASE', 'piece': 1, 'gram': '1',
                'unit_price': '10', 'sale_price_hs': '1', **data}

    def _rows(self):
        return list(Process.objects.order_by('pk').values())

    def test_retail_line(self):
        url = reverse('process:add-process')
        before = self._rows()
        for data in ({'product_id': self.foreign.pk}, {'customer_id': self.customers[1].pk},
                     {'record_id': self.foreign_process.pk}, {'process_no': 'P1'}):
            with self.subTest(data=data):
                self.assertEqual(self.client.post(url, self._line(**data)).status_code, 404)
                self.assertEqual(self._rows(), before)
        for product in (self.own, self.shared, self.protected):
            with self.subTest(product=product.name):
                data = self._line(product_id=product.pk, customer_id=self.customers[0].pk)
                response = self.client.post(url, data)
                self.assertTrue(response.json().get('result'), response.content[:300])
                # Aynı işleme ikinci satır eklenebilmeli
                data['process_no'] = response.json()['process_no']
                self.assertTrue(self.client.post(url, data).json().get('result'))
        self.assertEqual(Process.objects.filter(store=self.store_a).count(), 6)

    def test_scrap_bracelet_and_fast_reject_foreign_process_no(self):
        before = self._rows()
        for name in ('process:add_scrap_to_process', 'process:add-bracelet-retail', 'process:add-fast-process'):
            with self.subTest(name=name):
                response = self.client.post(reverse(name), {'process_no': 'P1', 'gram': '1'})
                self.assertEqual(response.status_code, 404)
                self.assertEqual(self._rows(), before)

    def test_complete(self):
        url = reverse('process:complete-process')
        data = {'process_no': 'P1', 'customer_id': self.customers[0].pk, 'paymentType': 'CASH', 'cash_status': '1'}
        before = self._rows()
        self.assertEqual(self.client.post(url, data).status_code, 404)
        self.assertEqual(self._rows(), before)

        line = self.client.post(reverse('process:add-process'), self._line()).json()
        data['process_no'] = line['process_no']
        data['customer_id'] = self.customers[1].pk
        self.assertEqual(self.client.post(url, data).status_code, 404)
        self.assertFalse(Process.objects.filter(customer=self.customers[1]).exists())
        data['customer_id'] = self.customers[0].pk
        data['cash_status'] = '0'
        data['bank_account_cash'] = BankAccount.objects.create(
            store=self.store_a, name='Kasa', account_type='CASH', currency='EUR').pk
        response = self.client.post(url, data)
        self.assertTrue(response.json().get('result'), response.content[:300])

    def test_fast(self):
        sale = {'fast_product_id': self.own.pk, 'operationType': 'PURCHASE', 'paymentType': 'CASH',
                'piece': 1, 'gram': '1', 'buy_amount': '10', 'sale_amount': '10'}
        before = self._rows()
        for data in ({'fast_product_id': self.foreign.pk}, {'customer_id': self.customers[1].pk}):
            with self.subTest(data=data):
                self.assertFalse(
                    self.client.post(reverse('process:add-fast-process'), {**sale, **data}).json().get('result'))
                self.assertEqual(self._rows(), before)
        response = self.client.post(reverse('process:check-fast-stock'), {'product_id': self.foreign.pk})
        self.assertEqual(response.status_code, 404)
        response = self.client.post(reverse('process:add-fast-process'),
                                    {**sale, 'customer_id': self.customers[0].pk})
        self.assertTrue(response.json().get('result'), response.content[:300])
