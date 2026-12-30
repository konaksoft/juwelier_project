import io
from datetime import date, datetime, timedelta
from decimal import Decimal as D

from django.urls import reverse
from django.utils import timezone, translation
from openpyxl import load_workbook

from apps.banking.models import BankAccount
from apps.customers.models import CustomerLedger, Customers
from apps.process.models import Payment, Process
from apps.products.models import Products
from apps.stock_management.models import StockLedger, StockSnapshot
from apps.stores.testing import TwoStoreTestCase
from apps.suppliers.models import SupplierLedger, Suppliers

from .engine import Context, format_number
from .registry import REGISTRY

PERMISSIONS = ('DASHBOARD_GENERATE_PROFIT_REPORT', 'DASHBOARD_GENERATE_CUSTOMER_REPORT',
               'DASHBOARD_GENERATE_CUSTOMER_DETAIL_REPORT')


def berlin(day, hour=12, minute=0):
    return timezone.make_aware(datetime(2026, 5, day, hour, minute))


class ReportCase(TwoStoreTestCase):
    permission_codes = PERMISSIONS

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.ring = Products.objects.create(name='Yüzük', barcode='R1', store=cls.store_a, material_type='GOLD')

    def context(self, first=1, last=31, party=None):
        return Context(self.store_a, self.user, date(2026, 5, first), date(2026, 5, last), party)

    def build(self, key, **options):
        with translation.override('tr'):
            return REGISTRY[key].build(self.context(**options))

    def process(self, kind='SALE', **fields):
        return Process.objects.create(**{
            'store': self.store_a, 'transaction_type': kind, 'product': self.ring, 'piece': 1, 'amount': D('0'),
            'is_status': 'COMPLETED', 'date': berlin(10), 'process_no': 'P1', 'employee': self.user, **fields})

    def cards(self, result):
        return {card.label: card.value for card in result.cards}


class ProfitTests(ReportCase):
    def test_vat_unknown_cost_and_foreign_rows(self):
        self.process(amount=D('119'), vat_amount=D('19'), cost_amount_eur=D('60'), gross_profit=D('40'))
        self.process(amount=D('50'))  # maliyeti kayıtlı değil
        self.process(amount=D('999'), is_status='CANCELED', is_deleted=True)
        self.process(amount=D('999'), store=self.store_b)
        self.process(amount=D('999'), date=berlin(1) - timedelta(days=1))
        account = BankAccount.objects.create(store=self.store_a, name='Kasa', currency='EUR', account_type='CASH')
        self.process(amount=D('999'), bank_account=account, product=None)
        self.process('RETURN', amount=D('10'))
        result = self.build('profit_all')
        cards = self.cards(result)
        self.assertEqual(cards['Ciro (KDV hariç)'], D('150'))
        self.assertEqual(cards['Brüt Kâr'], D('40'))
        self.assertEqual(cards['Kâr Oranı'], D('40'))
        self.assertEqual(cards['İadeler'], D('10'))
        self.assertEqual(len(result.tables[1].rows), 2)
        self.assertTrue(result.notes[0].startswith('1 satışın maliyeti kayıtlı değil'))

    def test_day_boundary_is_store_time(self):
        self.process(amount=D('10'), date=berlin(1, 0, 30))
        self.process(amount=D('20'), date=berlin(31, 23, 30))
        self.assertEqual(self.cards(self.build('profit_all'))['Ciro (KDV hariç)'], D('30'))
        self.assertEqual(self.cards(self.build('profit_all', last=1))['Ciro (KDV hariç)'], D('10'))

    def test_below_cost(self):
        self.process(amount=D('50'), cost_amount_eur=D('60'), gross_profit=D('-10'))
        self.process(amount=D('70'), cost_amount_eur=D('60'), gross_profit=D('10'))
        cards = self.cards(self.build('below_cost'))
        self.assertEqual((cards['Zararına Satış'], cards['Toplam Zarar']), (1, D('-10')))


class CashTests(ReportCase):
    def pay(self, account, amount, day=10, **fields):
        return Payment.objects.create(bank_account=account, amount=D(amount), date=berlin(day), **{
            'payment_type': 'CASH', **fields})

    def test_accounts_keep_their_own_currency(self):
        euro = BankAccount.objects.create(store=self.store_a, name='Kasa', currency='EUR', account_type='CASH')
        dollar = BankAccount.objects.create(store=self.store_a, name='Dolar', currency='USD', account_type='CASH')
        central = BankAccount.objects.create(store=self.store_a, name='Merkez', currency='FX', account_type='CASH')
        foreign = BankAccount.objects.create(store=self.store_b, name='Başka', currency='EUR', account_type='CASH')
        self.pay(euro, '100', day=2)
        self.pay(euro, '40')
        self.pay(euro, '15', is_output=True)
        self.pay(euro, '999', is_cancelled=True)
        self.pay(euro, '999', is_approved=False)
        self.pay(foreign, '999')
        self.pay(euro, '50', payment_type='CREDIT_CARD', net_amount=D('49'), commission_amount=D('1'))
        self.pay(dollar, '90', currency_amount=D('100'))
        self.pay(central, '45', currency_amount=D('50'), reference='[GBP] Alış')
        result = self.build('cash_bank', first=5)
        totals = {row['code']: (row['open'], row['in'], row['out'], row['close']) for row in result.tables[0].rows}
        self.assertEqual(totals, {'EUR': (100, 89, 15, 174), 'USD': (0, 100, 0, 100), 'GBP': (0, 50, 0, 50)})
        self.assertEqual(self.cards(result)['Dönem Sonu'], D('174'))
        cards = self.cards(self.build('commission'))
        self.assertEqual((cards['Kartlı Ödeme'], cards['Komisyon'], cards['Hesaba Geçen']), (50, 1, 49))


class PartyTests(ReportCase):
    def test_customer_balance_uses_only_own_store(self):
        customer = Customers.objects.create(first_name='Ada', last_name='Kaya', phone='1')
        customer.store.add(self.store_a, self.store_b)

        def entry(kind, amount, store=self.store_a, **fields):
            CustomerLedger.objects.create(customer=customer, store=store, transaction_type=kind, amount_eur=D(amount),
                                          amount_hs=D(amount) / 100, is_approved=True, created_by=self.user, **fields)
        entry('DEBT', '500')
        entry('COLLECTION_TL', '200')
        entry('REVERSAL', '50', reversal_target_type='COLLECTION_TL')
        entry('DEBT', '999', store=self.store_b)
        result = self.build('customer_balances')
        self.assertEqual([(r['customer'], r['money'], r['hs']) for r in result.tables[0].rows],
                         [('Ada Kaya', D('350'), D('3.5'))])

    def test_supplier_units_are_not_mixed(self):
        own = Suppliers.objects.create(company_name='Gold GmbH', store=self.store_a)
        other = Suppliers.objects.create(company_name='Başka', store=self.store_b)
        for supplier, kind, value, unit in ((own, 'ENTRY', '10', 'HS'), (own, 'EXIT', '4', 'HS'),
                                            (own, 'ENTRY', '300', 'EUR'), (other, 'ENTRY', '99', 'HS')):
            SupplierLedger.objects.create(supplier=supplier, transaction_type=kind, amount_value=D(value),
                                          currency=unit, process_no='P')
        rows = self.build('supplier_balances').tables[1].rows
        self.assertEqual([(r['code'], r['balance']) for r in rows], [('EUR', D('300')), ('HS', D('6'))])


class StockTests(ReportCase):
    def test_period_stock_leaves_custody_out(self):
        def move(direction, reason, gram, day):
            row = StockLedger.objects.create(product=self.ring, store=self.store_a, direction=direction, reason=reason,
                                             quantity_gram=D(gram))
            StockLedger.objects.filter(pk=row.pk).update(created_on=berlin(day))
        move('IN', 'PURCHASE', '100', 2)
        move('OUT', 'SALE', '30', 10)
        move('IN', 'PURCHASE', '5', 12)
        move('IN', 'CUSTODY_IN', '999', 12)
        row = self.build('stock_period', first=5).tables[0].rows[0]
        self.assertEqual([row[k] for k in ('open_gram', 'in_gram', 'out_gram', 'close_gram')], [100, 5, 30, 75])

    def test_stock_value(self):
        watch = Products.objects.create(name='Saat', store=self.store_a, material_type='WATCH')
        StockSnapshot.objects.create(product=self.ring, store=self.store_a, stock_gram=D('10'),
                                     weighted_avg_cost_hs=D('0.585'), weighted_avg_cost_eur=D('50'), custody_gram=D('99'))
        StockSnapshot.objects.create(product=watch, store=self.store_a, stock_pieces=2, weighted_avg_cost_eur=D('300'))
        cards = self.cards(self.build('stock_now'))
        self.assertEqual((cards['Altın Has Karşılığı'], cards['Maliyet Değeri']), (D('5.85'), D('1100')))


class ViewTests(ReportCase):
    def url(self, key, output='view'):
        return reverse('reports:run', args=(key, output))

    def test_every_report_opens_in_every_format(self):
        self.process(amount=D('119'), vat_amount=D('19'), cost_amount_eur=D('60'), gross_profit=D('40'),
                     process_no='=1+1')
        people = {
            'customer': Customers.objects.create(first_name='Ada', phone='1'),
            'supplier': Suppliers.objects.create(company_name='Gold GmbH', store=self.store_a)}
        people['customer'].store.add(self.store_a)
        page = self.client.get(reverse('reports:center'))
        for key, spec in REGISTRY.items():
            self.assertContains(page, f'data-key="{key}"')
            query = {'start': '2026-05-01', 'end': '2026-05-31'}
            if spec.picker:
                query['party'] = str(people[spec.picker].pk)
            for output, kind in (('view', 'text/html'), ('xlsx', 'spreadsheetml'), ('pdf', 'application/pdf')):
                with self.subTest(report=key, output=output):
                    response = self.client.get(self.url(key, output), query)
                    self.assertEqual(response.status_code, 200)
                    self.assertIn(kind, response['Content-Type'])
        book = load_workbook(io.BytesIO(self.client.get(self.url('profit_all', 'xlsx'), query).content))
        sheet = book.worksheets[2]
        self.assertEqual((sheet['B2'].value, sheet['B2'].data_type), ('=1+1', 's'))
        self.assertEqual(sheet['F2'].value, 100)

    def test_bad_input_is_refused(self):
        for query in ({'start': 'x', 'end': '2026-05-01'}, {'start': '2026-05-02', 'end': '2026-05-01'},
                      {'start': '2020-01-01', 'end': '2026-05-01'}):
            self.assertEqual(self.client.get(self.url('processes'), query).status_code, 400)
        self.assertEqual(self.client.get(self.url('processes', 'csv')).status_code, 404)
        self.assertEqual(self.client.get(self.url('nothing')).status_code, 404)

    def test_other_stores_people_are_hidden(self):
        foreign = Suppliers.objects.create(company_name='Başka', store=self.store_b)
        for party in ('', 'x', str(foreign.pk)):
            self.assertEqual(self.client.get(self.url('supplier_statement'), {'party': party}).status_code, 400)
        items = self.client.get(reverse('reports:parties', args=('supplier',))).json()['items']
        self.assertEqual(items, [])

    def test_user_without_store(self):
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(reverse('reports:center')).status_code, 200)
        self.assertEqual(self.client.get(self.url('processes')).status_code, 400)


class NarrowRoleTests(ReportCase):
    permission_codes = ('DASHBOARD_INDEX_VIEW',)
    menu_codes = ('ABC1002D',)

    def test_closed_reports_are_hidden_and_refused(self):
        page = self.client.get(reverse('reports:center'))
        self.assertContains(page, 'data-key="processes"')
        for key in ('profit_all', 'cash_bank', 'assets', 'customer_balances', 'supplier_statement', 'staff'):
            self.assertNotContains(page, f'data-key="{key}"')
            for output in ('view', 'xlsx', 'pdf'):
                self.assertEqual(self.client.get(reverse('reports:run', args=(key, output))).status_code, 403)
        self.assertEqual(self.client.get(reverse('reports:parties', args=('customer',))).status_code, 403)


class FormatTests(ReportCase):
    def test_numbers_follow_the_language(self):
        for language, text in (('de', '-1.234,50'), ('tr', '-1.234,50'), ('en', '-1,234.50')):
            with translation.override(language):
                self.assertEqual(format_number(D('-1234.5'), 2), text)
                self.assertNotIn('-', format_number(D('-0.001'), 2))
