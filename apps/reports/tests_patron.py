from datetime import date, timedelta
from decimal import Decimal as D

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone, translation

from apps.banking.models import BankAccount
from apps.customers.models import CustomerLedger, Customers
from apps.process.models import Payment, Process
from apps.products.models import Products
from apps.stock_management.models import StockLedger, StockSnapshot

from . import patron_data
from .registry import REGISTRY
from .tests import ReportCase, berlin

SECTIONS = ('performance', 'branches', 'stock', 'parties')
MAY = {'period': 'custom', 'start': '2026-05-01', 'end': '2026-05-31'}


class PatronCase(ReportCase):
    def fetch(self, section, expected=200, **params):
        response = self.client.get(reverse('reports:patron_data', args=(section,)), params or MAY)
        self.assertEqual(response.status_code, expected, response.content[:300])
        return response.json() if expected in (200, 400) else None

    def performance(self, **params):
        return self.fetch('performance', **params)['data']


class PatronAccessTests(PatronCase):
    def test_every_section_opens_when_the_store_is_empty(self):
        self.assertContains(self.client.get(reverse('reports:patron')), 'id="patronPage"')
        for section in SECTIONS:
            with self.subTest(section):
                self.assertTrue(self.fetch(section)['result'])
        self.fetch('unknown', expected=404)

    def test_bad_periods_are_refused(self):
        for params in ({'period': 'custom'}, {'period': 'custom', 'start': '2026-05-01'}, {'period': 'century'},
                       {'period': 'custom', 'start': 'x', 'end': '2026-05-31'},
                       {'period': 'custom', 'start': '2026-05-31', 'end': '2026-05-01'}):
            with self.subTest(params):
                self.assertFalse(self.fetch('performance', expected=400, **params)['result'])

    def test_other_store_stays_hidden(self):
        self.process(amount=D('10'))
        self.process(amount=D('999'), store=self.store_b)
        for store in (str(self.store_b.pk), 'all', 'x'):
            with self.subTest(store):
                self.assertEqual(self.performance(**MAY, store=store)['totals']['sales'], 10)


class PatronPermissionTests(PatronCase):
    permission_codes = ('DASHBOARD_INDEX_VIEW',)

    def test_permission_is_required(self):
        self.assertRedirects(self.client.get(reverse('reports:patron')), reverse('accounts:profile'),
                             fetch_redirect_response=False)
        for section in SECTIONS:
            response = self.client.get(reverse('reports:patron_data', args=(section,)), MAY,
                                       HTTP_X_REQUESTED_WITH='XMLHttpRequest')
            self.assertEqual(response.status_code, 403)


class PatronFigureTests(PatronCase):
    def test_totals_equal_the_profit_report(self):
        self.process(amount=D('119'), vat_amount=D('19'), cost_amount_eur=D('60'), gross_profit=D('40'))
        self.process(amount=D('50'), process_no='P2')
        self.process(amount=D('30'), cost_amount_eur=D('45'), gross_profit=D('-15'), process_no='P2')
        self.process(amount=D('999'), is_status='CANCELED', process_no='P3')
        self.process('RETURN', amount=D('20'), process_no='P4')
        self.process('PURCHASE', amount=D('70'), process_no='P5')
        data, cards = self.performance(), self.cards(self.build('profit_all'))
        totals = data['totals']
        self.assertEqual(totals['sales'], float(cards['Ciro (KDV hariç)']))
        self.assertEqual(totals['profit'], float(cards['Brüt Kâr']))
        self.assertEqual((totals['count'], totals['lines'], totals['basket'], totals['unknown_cost']), (2, 3, 90.0, 1))
        self.assertEqual(data['documents'], 4)
        self.assertEqual(data['control'], {'loss_count': 1, 'loss': -15.0, 'return_count': 1, 'return': 20.0, 'cancel': 1})
        self.assertEqual(sum(line['money'] for line in data['sold']['products']), totals['sales'])
        self.assertEqual(sum(line['sales'] for line in data['staff']), totals['sales'])
        self.assertEqual(sum(day['sales'] for day in data['trend']), 0)  # satışlar 10 Mayıs'ta, eğri son 7 gün

    def test_previous_period_and_last_year(self):
        self.process(amount=D('150'))
        self.process(amount=D('100'), date=berlin(1) - timedelta(days=5))
        change = self.performance()['compare']['sales']
        self.assertEqual(change, {'previous': 50.0, 'year': None})

    def test_leap_day(self):
        self.assertEqual(patron_data.year_back(date(2028, 2, 29)), date(2027, 2, 28))

    def test_transfer_between_own_accounts_is_no_collection(self):
        account = BankAccount.objects.create(store=self.store_a, name='Kasa', currency='EUR', account_type='CASH')
        for number, amount in (('P1', '80'), ('V-100526', '500')):
            Payment.objects.create(bank_account=account, amount=D(amount), date=berlin(10), payment_type='CASH',
                                   process_no=number)
        self.assertEqual(self.performance()['payments']['total'], 80)

    def test_karat_comes_from_the_sale_or_the_fineness(self):
        chain = Products.objects.create(name='Kolye', barcode='K1', store=self.store_a, material_type='GOLD',
                                        product_mileage=D('585'))
        self.process(amount=D('10'), product=chain)
        self.process(amount=D('20'), karat=18)
        karats = {line['karat']: line['money'] for line in self.performance()['sold']['karats']}
        self.assertEqual(karats, {18: 20.0, 14: 10.0})

    def test_net_worth_equals_the_asset_report(self):
        account = BankAccount.objects.create(store=self.store_a, name='Kasa', currency='EUR', account_type='CASH')
        Payment.objects.create(bank_account=account, amount=D('300'), date=berlin(10), payment_type='CASH')
        customer = Customers.objects.create(first_name='Ada', last_name='A')
        customer.store.add(self.store_a)
        CustomerLedger.objects.create(customer=customer, store=self.store_a, transaction_type='DEBT',
                                      amount_eur=D('40'), is_approved=True, created_by=self.user)
        finance = self.fetch('parties')['by_store'][0]['data']['finance']
        with translation.override('tr'):
            cards = self.cards(REGISTRY['assets'].build(self.context()))
        self.assertGreater(finance['net'], 0)
        self.assertAlmostEqual(finance['net'], float(cards['Net Varlık']), places=2)
        self.assertAlmostEqual(finance['assets'] - finance['liabilities'], finance['net'], places=2)

    def test_dormant_customer_is_an_opportunity(self):
        customer = Customers.objects.create(first_name='<b>Ada</b>', last_name='A')
        customer.store.add(self.store_a)
        self.process(amount=D('500'), customer=customer, date=timezone.now() - timedelta(days=120))
        data = self.fetch('parties')['by_store'][0]['data']['customers']
        self.assertEqual((data['total'], data['dormant_count'], data['chance_count'], data['high']), (1, 1, 1, 1))
        self.assertIn('120', data['chances'][0]['reason'])

    def test_waiting_time_and_speed(self):
        StockSnapshot.objects.update_or_create(store=self.store_a, product=self.ring, defaults={'stock_pieces': 3})
        now = timezone.now()
        for direction, reason, pieces, age in (('IN', 'PURCHASE', 9, 400), ('OUT', 'SALE', 6, 10)):
            entry = StockLedger.objects.create(store=self.store_a, product=self.ring, direction=direction, reason=reason,
                                               quantity_pieces=pieces)
            StockLedger.objects.filter(pk=entry.pk).update(created_on=now - timedelta(days=age))
        data = self.fetch('stock')['by_store'][0]['data']
        self.assertEqual([bucket['count'] for bucket in data['aging']['buckets']], [1, 0, 0, 0, 0])
        self.assertEqual(data['turnover'][0]['days'], 15)
        self.assertEqual(data['buy']['fast']['count'], 1)

    def test_query_count_does_not_grow_with_sales(self):
        def count():
            with CaptureQueriesContext(connection) as queries:
                self.performance()
            return len(queries)

        self.process(amount=D('10'))
        count()
        before = count()
        for number in range(12):
            product = Products.objects.create(name=f'Ürün {number}', barcode=f'X{number}', store=self.store_a,
                                              material_type='GOLD')
            self.process(amount=D('10'), product=product, process_no=f'N{number}')
        self.assertEqual(Process.objects.filter(store=self.store_a).count(), 13)
        self.assertLessEqual(count(), before)
