"""İşlem Merkezi ve İşlem Özetleri: süzgeçler, sayaçlar, toplamlar, dışa aktarma, hareketler."""
from decimal import Decimal
from io import BytesIO

import openpyxl
from django.urls import reverse
from django.utils import timezone

from apps.customers.models import CustomerLedger, Customers
from apps.process.models import Payment, Process
from apps.products.models import Products
from apps.roles.decorators import MENU_OPERATIONS
from apps.stores.testing import TwoStoreTestCase


class Base(TwoStoreTestCase):
    def setUp(self):
        super().setUp()
        self.product = Products.objects.create(name='Alyans')
        self.customer = Customers.objects.create(first_name='Anna', last_name='Weber', phone='030123')
        self.sale = self._line('P1', 'SALE', 100, cost_amount_eur=60, gross_profit=40, customer=self.customer)
        self.buy = self._line('P2', 'PURCHASE', 30, process_type='WHOLESALE')
        self.canceled = self._line('P3', 'SALE', 500, is_status='CANCELED', is_deleted=True)
        self._line('P4', 'SALE', 7, is_status='PENDING')
        self._line('P5', 'SALE', 9, is_deleted=True)
        self._line('P6', 'SALE', 999, store=self.store_b)
        self.payment = Payment.objects.create(process_no='P1', payment_type='CASH', amount=100)

    def _line(self, no, kind, amount, **kw):
        return Process.objects.create(**{
            'store': self.store_a, 'product': self.product, 'process_no': no, 'transaction_type': kind, 'piece': 1,
            'amount': Decimal(amount), 'is_status': 'COMPLETED', 'date': timezone.now(), **kw})


class OperationsTests(Base):
    def _get(self, **params):
        return self.client.get(reverse('process:ops_detail'), params).json()

    def _numbers(self, **params):
        return {r['process_no'] for r in self._get(**params)['proc']}

    def test_tabs_counts_and_totals(self):
        data = self._get()
        self.assertEqual({r['process_no'] for r in data['proc']}, {'P1', 'P2', 'P3', 'P4'})
        self.assertEqual([data['counts'][k] for k in ('ALL', 'RETAIL', 'WHOLESALE', 'CANCELED', 'OB')], [4, 3, 1, 1, 0])
        self.assertEqual((data['totals']['sale'], data['totals']['buy'], data['totals']['profit']), (100, 30, 40))
        self.assertEqual(self._numbers(kind='CANCELED'), {'P3'})
        self.assertEqual(self._get(kind='TRANSFER')['proc'], [])

    def test_filters_combine(self):
        self.assertEqual(self._numbers(pay='CASH'), {'P1'})
        self.assertEqual(self._numbers(pay='CARD'), set())
        self.assertEqual(self._numbers(direction='PURCHASE'), {'P2'})
        self.assertEqual(self._numbers(pay='CASH', direction='PURCHASE'), set())
        self.assertEqual(self._numbers(invoice='NO'), {'P1', 'P4'})
        self.assertEqual(self._numbers(invoice='YES'), set())
        self.assertEqual(self._numbers(q='anna web'), {'P1'})
        self.assertEqual(self._numbers(q='030123'), {'P1'})
        self.assertEqual(self._numbers(q='P6'), set())
        self.assertEqual(self._numbers(scope='RANGE', date_from='2000-01-01', date_to='2000-01-02'), set())
        self.assertEqual(len(self._numbers(date_from='bozuk')), 4)
        Payment.objects.filter(pk=self.payment.pk).update(is_approved=False)
        self.assertEqual(self._numbers(approval='1'), {'P1'})

    def test_export_and_print(self):
        url = reverse('process:ops_export')
        sheet = openpyxl.load_workbook(BytesIO(self.client.get(url, {'direction': 'SALE'}).content)).active
        self.assertEqual({row[1] for row in sheet.iter_rows(min_row=2, values_only=True)}, {'P1', 'P3', 'P4'})
        page = self.client.get(url, {'format': 'print'})
        self.assertContains(page, 'Alyans')
        self.assertNotContains(page, 'P6')


class ProfitHiddenTests(Base):
    permission_codes = ('PROCESS_PROCESS_INDEX',)
    menu_codes = (MENU_OPERATIONS,)

    def test_profit_needs_store_menu(self):
        data = self.client.get(reverse('process:ops_detail')).json()
        self.assertIsNone(data['totals']['profit'])
        self.assertTrue(all(r['profit'] is None and r['cost'] is None for r in data['proc']))
        summary = self.client.get(reverse('process:get-all')).json()
        self.assertIsNone(summary['totals']['profit'])
        self.assertTrue(all(r['profit'] is None for r in summary['data']))
        sheet = openpyxl.load_workbook(BytesIO(self.client.get(reverse('process:ops_export')).content)).active
        self.assertEqual(sheet.max_column, 14)


class SummaryTests(Base):
    permission_codes = ('PROCESS_PROCESS_INDEX',)

    def _get(self, **params):
        return self.client.get(reverse('process:get-all'), params).json()

    def test_tabs(self):
        data = self._get()
        self.assertEqual(data['counts'], {'all': 4, 'COMPLETED': 2, 'PENDING': 1, 'CANCELED': 1})
        self.assertEqual({r['process_no'] for r in data['data']}, {'P1', 'P2'})
        self.assertEqual(data['totals']['profit'], 40)
        self.assertEqual([r['process_no'] for r in self._get(status='CANCELED')['data']], ['P3'])
        self.assertEqual({r['process_no'] for r in self._get(**{'search[value]': 'alyans'})['data']}, {'P1', 'P2'})

    def test_export(self):
        sheet = openpyxl.load_workbook(BytesIO(
            self.client.get(reverse('process:summary-export'), {'status': 'PENDING'}).content)).active
        self.assertEqual([row[1] for row in sheet.iter_rows(min_row=2, values_only=True)], ['P4'])

    def test_detail_lists_movements_and_opens_canceled(self):
        CustomerLedger.objects.create(customer=self.customer, store=self.store_a, transaction_type='DEBT',
                                      amount_hs=Decimal('1.5'), process_no='P1', is_approved=True)
        data = self.client.get(reverse('process:detail-modal-json', args=['P1'])).json()
        self.assertEqual({m['area'] for m in data['movements']}, {'cash', 'customer'})
        canceled = self.client.get(reverse('process:detail-modal-json', args=['P3'])).json()
        self.assertTrue(canceled['is_canceled'])
