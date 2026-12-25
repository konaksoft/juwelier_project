"""Toptan işlemler yalnız kendi mağazasının işlemi, ürünü ve tedarikçisiyle çalışır."""
import json
from decimal import Decimal

from django.urls import reverse

from apps.banking.models import BankAccount
from apps.definitions.categories.models import Categories
from apps.process.models import Payment, Process
from apps.products.models import Products
from apps.stores.testing import TwoStoreTestCase
from apps.suppliers.models import SupplierLedger, Suppliers


class WholesaleIsolationTests(TwoStoreTestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        category = Categories.objects.create(name='Ziynet')
        cls.own, cls.foreign, cls.shared = (
            Products.objects.create(name=f'U{n}', store=s, category=category, gram=1, currency='HS')
            for n, s in enumerate((cls.store_a, cls.store_b, None)))
        # Korumalı ürün (döviz, ziynet) başka mağazada tanımlı olsa da ortaktır
        cls.protected = Products.objects.create(
            name='Çeyrek', store=cls.store_b, category=category, gram=1, is_protected=True)
        cls.usd = Products.objects.create(name='USDTRY', store=cls.store_b, category=category, currency='USD', is_currency=True)
        cls.own_supplier, cls.foreign_supplier = (
            Suppliers.objects.create(store=s, company_name='S') for s in (cls.store_a, cls.store_b))
        cls.cash = BankAccount.objects.create(store=cls.store_a, name='Kasa', account_type='CASH', currency='EUR')
        Process.objects.create(store=cls.store_b, process_no='P1', transaction_type='SALE',
                               process_type='WHOLESALE', amount=Decimal('10'), is_status='IN_PROGRESS')

    def _state(self):
        return [list(m.objects.order_by('pk').values()) for m in (Process, SupplierLedger, Payment)]

    def _post(self, name, data):
        return self.client.post(reverse(f'process:{name}'), data)

    def _line(self, **data):
        return {'product_id': self.own.pk, 'qty': '1', 'weight': '1', 'product_mileage': '916',
                'price_hs': '1', 'cash_select': '1', **data}

    def _rejected(self, name, data):
        before = self._state()
        with self.subTest(name=name, data=data):
            self.assertEqual(self._post(name, data).status_code, 404)
            self.assertEqual(self._state(), before)

    def test_foreign_process_no(self):
        for name in ('add-wholesale-process', 'add-scrap-wholesale', 'add-bracelet-wholesale',
                     'add-wholesale-cash-item'):
            self._rejected(name, self._line(wholesale_process_no='P1'))
        before = self._state()
        response = self.client.post(
            reverse('process:add-scrap-multi-wholesale'),
            json.dumps({'wholesale_process_no': 'P1', 'rows': [{'gram': '1', 'mileage': '585'}]}),
            content_type='application/json')
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self._state(), before)

    def test_line_and_complete(self):
        self._rejected('add-wholesale-process', self._line(product_id=self.foreign.pk))
        number = ''
        for product in (self.own, self.shared, self.protected):
            response = self._post('add-wholesale-process',
                                  self._line(product_id=product.pk, wholesale_process_no=number))
            self.assertTrue(response.json().get('result'), response.content[:300])
            number = response.json()['wholesale_process_no']
        self.assertEqual(Process.objects.filter(store=self.store_a, process_no=number).count(), 3)
        data = {'wholesale_process_no': number, 'supplier_id': self.foreign_supplier.pk}
        self._rejected('complete-process-wholesale', data)
        data['supplier_id'] = self.own_supplier.pk
        response = self._post('complete-process-wholesale', data)
        self.assertTrue(response.json().get('result'), response.content[:300])
        self.assertEqual(SupplierLedger.objects.filter(supplier=self.own_supplier).count(), 3)

    def test_supplier_payment(self):
        data = {'supplier_id': self.foreign_supplier.pk, 'amount': '5', 'currency': 'EUR',
                'bank_account_id': self.cash.pk}
        self._rejected('supplier-cash-payment', data)
        data['supplier_id'] = self.own_supplier.pk
        self.assertTrue(self._post('supplier-cash-payment', data).json().get('result'))

    def test_open_binding_and_convert(self):
        data = {'supplier_id': self.own_supplier.pk, 'from_product_id': self.own.pk,
                'to_product_id': self.usd.pk, 'ob_from_amount': '1', 'from_rate': '100',
                'ob_to_amount': '100', 'to_rate': '50'}
        self._rejected('open-binding', {**data, 'supplier_id': self.foreign_supplier.pk})
        self._rejected('open-binding', {**data, 'from_product_id': self.foreign.pk})
        self._rejected('open-binding', {**data, 'to_product_id': self.foreign.pk})
        # Döviz ürünü başka mağazada tanımlı olsa da ortaktır
        self.assertEqual(self._post('open-binding', data).json(), {'result': True})

        convert = {'from_currency': 'HS', 'to_currency': 'USD', 'transaction_type': 'ENTRY',
                   'amount': '1', 'rate': '100'}
        for supplier in (self.own_supplier, self.foreign_supplier):
            SupplierLedger.objects.create(supplier=supplier, transaction_type='ENTRY', currency='HS',
                                          amount_value=5, process_no='X')
        self._rejected('convert-debt', {**convert, 'supplier_id': self.foreign_supplier.pk})
        self.assertEqual(
            self._post('convert-debt', {**convert, 'supplier_id': self.own_supplier.pk}).json(), {'result': True})
