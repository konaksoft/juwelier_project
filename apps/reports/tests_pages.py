"""Stok, gün sonu, gider ve tedarikçi sayfaları: toplamlar, mağaza sınırı ve yetki."""
from datetime import date
from decimal import Decimal as D
from unittest.mock import patch

from django.template.loader import get_template
from django.urls import reverse

from apps.banking.models import BankAccount, DailyCashClose, ExpenseCategory, IncomeExpenseLedger
from apps.invoices.models import Invoice
from apps.process.models import Payment
from apps.products.models import Products
from apps.roles.models import RoleDetail
from apps.stock_management.models import StockLedger, StockSnapshot
from apps.suppliers.models import SupplierLedger, Suppliers

from .engine import Context
from .models import DayEndClosing
from .screens import daily_stock, day_end
from .tests import ReportCase, berlin

PAGES = ('daily_stock', 'day_end', 'expenses', 'supplier_cost', 'supplier_cost_all')
ENDPOINTS = ('expenses_data', 'supplier_cost_data', 'supplier_cost_all_data')


class PageCase(ReportCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.supplier = Suppliers.objects.create(store=cls.store_a, company_name='Goldhaus <b>')
        cls.foreign = Suppliers.objects.create(store=cls.store_b, company_name='Fremd')
        cls.cash = BankAccount.objects.create(store=cls.store_a, name='Kasa', currency='EUR', account_type='CASH')

    def json(self, name, **params):
        response = self.client.get(reverse(f'reports:{name}'), params, headers={'X-Requested-With': 'XMLHttpRequest'})
        return response.status_code, response.json()

    def pay(self, amount, kind='CASH', number='P1', **fields):
        return Payment.objects.create(**{'process_no': number, 'payment_type': kind, 'amount': D(amount), 'is_output': False,
                                         'bank_account': self.cash, 'date': berlin(10), **fields})


class AccessTests(PageCase):
    def test_pages_open(self):
        for name in PAGES:
            response = self.client.get(reverse(f'reports:{name}'))
            self.assertEqual(response.status_code, 200, name)
            self.assertNotContains(response, 'Fremd')
            source = get_template(f'management/reports/{name}.html').template.source
            self.assertNotIn('₺', source, name)

    def test_role_without_menus_is_refused(self):
        RoleDetail.objects.filter(role=self.user.role, permission__code__in=(
            'ABC1011D', 'ABC1017D', 'ABC1706D')).update(status=False)
        for name in ENDPOINTS:
            self.assertEqual(self.json(name)[0], 403, name)
        for name in ('day_end', 'expenses', 'supplier_cost', 'supplier_cost_all'):
            self.assertEqual(self.client.get(reverse(f'reports:{name}')).status_code, 302, name)

    def test_cost_pages_need_the_cost_permission(self):
        with patch('apps.reports.pages.has_package_permission', return_value=False):
            for name in ('daily_stock', 'supplier_cost', 'supplier_cost_all'):
                self.assertEqual(self.client.get(reverse(f'reports:{name}')).status_code, 302, name)

    def test_other_store_is_never_shown(self):
        self.process('PURCHASE', store=self.store_b, supplier=self.foreign, gram=D('10'), price_hs=D('9'))
        self.assertEqual(self.json('supplier_cost_data', supplier_id=self.foreign.pk)[0], 404)
        self.assertEqual(self.json('supplier_cost_data', supplier_id='x')[0], 404)
        self.assertEqual(self.json('supplier_cost_all_data', store=self.store_b.pk)[1]['rows'], [])

    def test_bad_dates(self):
        for name in ENDPOINTS:
            self.assertEqual(self.json(name, start='x', end='2026-05-01')[0], 400, name)
        for name in ('daily_stock', 'day_end'):
            for text in ('x', '2999-01-01'):
                self.assertEqual(self.client.get(reverse(f'reports:{name}'), {'date': text}).status_code, 200)


class SupplierCostTests(PageCase):
    def purchase(self, **fields):
        return self.process('PURCHASE', **{'supplier': self.supplier, 'gram': D('10'), 'process_mileage': '585',
                                           'price_hs': D('6.15'), 'amount': D('800'), **fields})

    def test_labor_is_the_part_above_the_mileage(self):
        self.purchase(iscilik_milyem=D('30'))
        self.purchase(process_no='P2', price_hs=D('5.85'), amount=D('0'))
        status, data = self.json('supplier_cost_data', supplier_id=self.supplier.pk)
        summary = data['summary']
        self.assertEqual((status, D(summary['material']), D(summary['labor']), D(summary['total'])),
                         (200, D('11.7'), D('0.3'), D('12')))
        self.assertEqual((summary['receipts'], summary['unpriced']), (2, 1))
        self.assertEqual(D(summary['average']), D('0.6'))
        self.assertIsNone([row for row in data['rows'] if row['process_no'] == 'P2'][0]['amount'])

    def test_only_booked_cancellations_are_listed_and_never_counted(self):
        self.purchase()
        canceled = self.purchase(process_no='P2', is_status='CANCELED', is_deleted=True)
        self.purchase(process_no='P3', is_status='CANCELED', is_deleted=True)  # taslaktan çıkarılmış satır
        StockLedger.objects.create(store=self.store_a, product=self.ring, direction='IN', reason='PURCHASE',
                                   quantity_gram=D('10'), ref_type='process', ref_id=str(canceled.pk))
        data = self.json('supplier_cost_data', supplier_id=self.supplier.pk, canceled=1)[1]
        self.assertEqual([row['canceled'] for row in data['rows']].count(True), 1)
        self.assertEqual((len(data['rows']), D(data['summary']['total'])), (2, D('6.15')))

    def test_comparison_equals_single_pages_and_the_report(self):
        other = Suppliers.objects.create(store=self.store_a, company_name='Zweiter')
        self.purchase()
        self.purchase(process_no='P2', supplier=other, gram=D('4'), price_hs=D('3'))
        SupplierLedger.objects.create(supplier=self.supplier, transaction_type='ENTRY', amount_value=D('6.15'), currency='HS',
                                      created_on=berlin(10))
        data = self.json('supplier_cost_all_data')[1]
        single = sum(D(self.json('supplier_cost_data', supplier_id=s.pk)[1]['summary']['total']) for s in (self.supplier, other))
        self.assertEqual(D(data['totals']['total']), single)
        self.assertEqual(single, self.cards(self.build('supplier_cost'))['Alınan Has'])
        line = next(row for row in data['rows'] if row['name'] == 'Goldhaus <b>')
        self.assertEqual(D(line['balance_hs']), D('6.15'))

    def test_period(self):
        self.purchase(date=berlin(31, 23, 30))
        self.assertEqual(self.json('supplier_cost_all_data', start='2026-05-31', end='2026-05-31')[1]['totals']['lines'], 1)
        self.assertEqual(self.json('supplier_cost_all_data', start='2026-06-01')[1]['totals']['lines'], 0)


class ExpenseTests(PageCase):
    def expense(self, amount, account=None, **fields):
        payment = self.pay(amount, 'EXPENSE', number='', is_output=True, bank_account=account) if account else None
        entry = IncomeExpenseLedger.objects.create(**{'store': self.store_a, 'entry_type': 'OTHER_EXPENSE', 'amount_eur': D(amount),
                                                      'created_by': self.user, 'related_payment': payment, **fields})
        IncomeExpenseLedger.objects.filter(pk=entry.pk).update(created_on=berlin(10))
        return entry

    def test_totals_filters_and_reversed(self):
        bank = BankAccount.objects.create(store=self.store_a, name='Bank', currency='EUR', account_type='BANK')
        rent = ExpenseCategory.objects.create(store=self.store_a, name='Kira')
        self.expense('100', self.cash, expense_category=rent)
        self.expense('50', bank)
        self.expense('7')
        self.expense('999', self.cash, is_reversed=True)
        self.expense('999', store=self.store_b)
        self.expense('999', entry_type='DISCOUNT_EXPENSE')
        period = {'start': '2026-05-01', 'end': '2026-05-31'}
        data = self.json('expenses_data', **period)[1]
        self.assertEqual([D(data[key]) for key in ('total', 'cash', 'bank', 'loose')], [D('157'), D('100'), D('50'), D('7')])
        self.assertEqual(sum(D(line['total']) for line in data['categories']), D('157'))
        self.assertEqual(sum(D(line['total']) for line in data['days']), D('157'))
        with_reversed = self.json('expenses_data', reversed=1, **period)[1]
        self.assertEqual((len(with_reversed['rows']), D(with_reversed['total'])), (4, D('157')))
        self.assertEqual(D(self.json('expenses_data', category=rent.pk, **period)[1]['total']), D('100'))
        self.assertEqual(D(self.json('expenses_data', account=bank.pk, **period)[1]['total']), D('50'))
        self.assertEqual(self.json('expenses_data', category='x', **period)[0], 400)

    def test_income_and_the_common_view(self):
        self.expense('30', self.cash)
        self.expense('100', self.cash, entry_type='OTHER_INCOME')
        period = {'start': '2026-05-01', 'end': '2026-05-31'}
        totals = {kind: self.json('expenses_data', kind=kind, **period)[1] for kind in ('expense', 'income', 'all')}
        self.assertEqual([D(data['total']) for data in totals.values()], [D('30'), D('100'), D('70')])
        self.assertEqual((D(totals['all']['income']), D(totals['all']['expense'])), (D('100'), D('30')))
        for kind in totals:
            self.assertEqual(self.client.get(reverse('reports:expenses'), {'kind': kind}).status_code, 200)


class DailyStockTests(PageCase):
    def move(self, direction, reason, gram, day=10, product=None, **fields):
        row = StockLedger.objects.create(**{
            'store': self.store_a, 'product': product or self.ring, 'direction': direction, 'reason': reason,
            'quantity_pieces': 1, 'quantity_gram': D(gram), 'unit_cost_hs': D('0.6'), 'unit_cost_eur': D('50'),
            'ref_type': 'process', 'created_by': self.user, **fields})
        StockLedger.objects.filter(pk=row.pk).update(created_on=berlin(day))

    def day(self, day, reason='', **chosen):
        return daily_stock.build(self.store_a, self.user, date(2026, 5, day), {'category': '', 'karat': '', **chosen}, reason)

    def test_opening_moves_closing_match_the_period_report(self):
        self.move('IN', 'PURCHASE', '10', day=9)
        self.move('IN', 'PURCHASE', '5')
        self.move('OUT', 'SALE', '3')
        self.move('IN', 'CUSTODY_IN', '99')
        self.move('IN', 'PURCHASE', '7', day=11)
        report = self.day(10)
        self.assertEqual((report['opening']['total']['gram'], report['came']['gram'], report['went']['gram'],
                          report['closing']['total']['gram']), (D('10'), D('5'), D('3'), D('12')))
        self.assertEqual((report['closing']['total']['has'], report['closing']['total']['cost']), (D('7.2'), D('600')))
        cards = self.cards(self.build('stock_period', first=10, last=10))
        self.assertEqual((cards['Giren Gram'], cards['Çıkan Gram']), (D('5'), D('3')))
        self.assertNotIn('gaps', report)

    def test_reason_narrows_the_list_only(self):
        self.move('IN', 'PURCHASE', '5')
        self.move('OUT', 'SALE', '3')
        report = self.day(10, reason='SALE')
        self.assertEqual((report['move_count'], report['closing']['total']['gram']), (1, D('2')))

    def test_diamonds_are_valued_by_piece(self):
        stone = Products.objects.create(name='Stein', store=self.store_a, material_type='DIAMOND')
        self.move('IN', 'PURCHASE', '0', product=stone, quantity_pieces=2, unit_cost_eur=D('700'))
        total = self.day(10)['closing']['total']
        self.assertEqual((total['pieces'], total['has'], total['cost']), (2, D('0'), D('1400')))

    def test_reversal_marks_the_original(self):
        self.move('IN', 'PURCHASE', '5', ref_type='gold_purchase', ref_id='G1')
        self.move('IN', 'PURCHASE', '5', ref_type='gold_purchase', ref_id='G2')
        self.move('OUT', 'ADJ_MINUS', '5', ref_type='cancel_gold_purchase', ref_id='cancel_G1')
        report = self.day(10)
        self.assertEqual((report['reversals'], sum(move['undone'] for move in report['moves'])), (1, 1))

    def test_live_stock_is_compared_today(self):
        self.move('IN', 'PURCHASE', '5')
        snapshot, _created = StockSnapshot.objects.update_or_create(
            store=self.store_a, product=self.ring, defaults={'stock_pieces': 1, 'stock_gram': D('5')})
        report = daily_stock.build(self.store_a, self.user, daily_stock.timezone.localdate(), {})
        self.assertTrue(report['balanced'])
        StockSnapshot.objects.filter(pk=snapshot.pk).update(stock_gram=D('4'))
        report = daily_stock.build(self.store_a, self.user, daily_stock.timezone.localdate(), {})
        self.assertFalse(report['balanced'])
        self.assertEqual(report['gaps'][0]['gram'], D('-1'))


class DayEndTests(PageCase):
    def report(self, day=10):
        return day_end.build(Context(self.store_a, self.user, date(2026, 5, day), date(2026, 5, day)))

    def state(self, number='P1', day=10):
        return next(row for row in self.report(day)['rows'] if row['no'] == number)

    def test_paid_partial_and_overpaid(self):
        self.process(amount=D('100'))
        self.assertEqual(self.state()['state'], 'partial')
        self.pay('60')
        self.assertEqual(self.state()['difference'], D('-40'))
        self.pay('40', 'CREDIT_CARD')
        self.assertEqual(self.state()['state'], 'closed')
        self.pay('5')
        self.assertEqual(self.state()['state'], 'overpaid')

    def test_purchase_and_change_follow_the_direction(self):
        self.process('PURCHASE', amount=D('80'))
        self.pay('80', is_output=True)
        self.process(amount=D('30'), process_no='P2')
        self.pay('50', number='P2')
        self.pay('20', number='P2', is_output=True)
        self.assertEqual([self.state(number)['state'] for number in ('P1', 'P2')], ['closed', 'closed'])

    def test_customer_paid_commission_is_not_overpayment(self):
        self.process(amount=D('100'))
        self.pay('102', 'CREDIT_CARD', commission_amount=D('2'))
        row = self.state()
        self.assertEqual((row['state'], row['commission']), ('closed', D('2')))

    def test_currency_sale_ignores_the_currency_leg(self):
        dollar = Products.objects.create(name='USD', store=self.store_a, is_currency=True)
        drawer = BankAccount.objects.create(store=self.store_a, name='USD', currency='USD', account_type='CASH')
        self.process(product=dollar, amount=D('90'))
        self.pay('90')
        self.pay('90', bank_account=drawer, currency_amount=D('100'), is_output=True)
        self.assertEqual(self.state()['state'], 'closed')

    def test_cancelled_and_documents(self):
        self.process(amount=D('100'), is_status='CANCELED', is_deleted=True)
        self.assertEqual(self.state()['state'], 'canceled')
        self.pay('100')  # para geri verilmemiş
        self.assertEqual(self.state()['state'], 'review')
        Payment.objects.all().delete()
        self.process(amount=D('10'), process_no='P2')
        self.pay('10', number='P2')
        report = self.report()
        self.assertEqual((report['uninvoiced'], report['issued'], report['canceled']), (1, 0, 1))
        Invoice.objects.create(store=self.store_b, process_no='P2', status='ISSUED', number='B-1')
        self.assertFalse(self.state('P2')['issued'])
        Invoice.objects.create(store=self.store_a, process_no='P2', status='ISSUED', number='A-1')
        self.assertTrue(self.state('P2')['issued'])

    def test_totals_counts_and_carry_over(self):
        self.process(amount=D('100'), date=berlin(8))
        self.process(amount=D('50'), process_no='P2')
        self.pay('50', number='P2')
        self.process(amount=D('9'), process_no='P3', store=self.store_b)
        DailyCashClose.objects.create(store=self.store_a, bank_account=self.cash, date=date(2026, 5, 10), system_balance=D('50'),
                                      physical_count=D('45'), difference=D('-5'), closed_by=self.user)
        report, cards = self.report(), self.cards(self.build('day_end', first=10, last=10))
        self.assertEqual(report['totals']['sale'][0], cards['Satış (KDV dahil)'])
        self.assertEqual(report['channels']['CASH']['net'], D('50'))
        self.assertEqual(report['accounts'][0]['close'], cards['Dönem Sonu'])
        self.assertEqual([row['no'] for row in report['carried']], ['P1'])
        self.assertEqual((len(report['rows']), report['count_gap']), (1, 1))
        response = self.client.get(reverse('reports:day_end'), {'date': '2026-05-10'})
        self.assertContains(response, 'P1')
        self.assertNotContains(response, 'P3')


class DayEndClosingTests(PageCase):
    def act(self, action, day='2026-05-10', note=''):
        return self.client.post(reverse('reports:day_end_close'), {'date': day, 'action': action, 'note': note})

    def test_close_freezes_and_reopen_needs_a_reason(self):
        self.act('close', note='tamam')
        closing = DayEndClosing.objects.get()
        self.assertEqual((closing.store, closing.is_closed, closing.summary['sale']), (self.store_a, True, '0'))
        self.pay('10')
        self.act('close')
        self.act('reopen')
        closing.refresh_from_db()
        self.assertEqual((closing.is_closed, len(closing.history)), (True, 1))
        self.assertContains(self.client.get(reverse('reports:day_end'), {'date': '2026-05-10'}), 'tamam')
        self.act('reopen', note='eksik fatura')
        closing.refresh_from_db()
        self.assertEqual([event['closed'] for event in closing.history], [True, False])
        self.act('close')
        self.assertEqual(D(DayEndClosing.objects.get().summary['channels']['CASH']), D('10'))

    def test_future_day_and_missing_right(self):
        self.act('close', day='2999-01-01')
        self.act('close', day='x')
        RoleDetail.objects.filter(role=self.user.role, permission__code='ABC1016D').update(status=False)
        self.act('close')
        self.assertFalse(DayEndClosing.objects.exists())
