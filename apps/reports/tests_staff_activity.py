"""Personel Performansı, Mağaza Aktivitesi ve Şube Özeti: rakamlar, mağaza sınırı, yetki ve indirmeler."""
import io
from decimal import Decimal as D

from django.contrib.auth import get_user_model
from django.template.loader import get_template
from django.urls import reverse
from django.utils import translation
from openpyxl import load_workbook

from apps.accounts.models import UserStoreAccess
from apps.banking.models import BankAccount
from apps.crm.packages.models import PackagePermissionMatrix
from apps.process.models import Payment
from apps.products.models import Products
from apps.roles.models import RoleDetail
from apps.stock_management.models import StockLedger

from .screens.activity import Activity
from .screens.staff import Filters, performance
from .tests import ReportCase, berlin

MAY = {'start': '2026-05-01', 'end': '2026-05-31'}
STAFF_DATA = ('staff_data', 'staff_detail')
ACTIVITY_DATA = ('activity_data', 'activity_timeline', 'activity_risks', 'activity_trail')


class ScreenCase(ReportCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        create = get_user_model().objects.create_user
        cls.anna = create(username='anna', password='pw12345', email='anna@test.local', store=cls.store_a, first_name='Anna')
        cls.stranger = create(username='fremd', password='pw12345', email='f@test.local', store=cls.store_b, first_name='Fremd')
        cls.chain = Products.objects.create(name='Kolye', barcode='K1', store=cls.store_a, material_type='GOLD')
        cls.cash = BankAccount.objects.create(store=cls.store_a, name='Kasa', currency='EUR', account_type='CASH')

    def get(self, name, *args, **params):
        with translation.override('tr'):
            url = reverse(f'reports:{name}', args=args)
        return self.client.get(url, {**MAY, **params}, headers={'X-Requested-With': 'XMLHttpRequest'})

    def json(self, name, *args, **params):
        response = self.get(name, *args, **params)
        return response.status_code, response.json()

    def pay(self, amount, kind='CASH', **fields):
        return Payment.objects.create(**{'process_no': 'P1', 'payment_type': kind, 'amount': D(amount),
                                         'bank_account': self.cash, 'date': berlin(10), **fields})

    def sale(self, amount='119', vat='19', cost='60', **fields):
        cost = D(cost) if cost else None
        return self.process(**{'amount': D(amount), 'vat_amount': D(vat), 'cost_amount_eur': cost, 'price_hs': D('1'),
                               'gross_profit': D(amount) - D(vat) - cost if cost else D('0'), **fields})

    def open_second_store(self):
        for store in (self.store_a, self.store_b):
            UserStoreAccess.objects.create(user=self.user, store=store, role=self.user.role, is_active=True,
                                           is_primary=store == self.store_a)


class StaffTests(ScreenCase):
    def test_numbers_match_profit_report(self):
        self.sale()
        self.sale(process_no='P2', employee=self.anna, amount='50', vat='0', cost=None)
        self.sale(process_no='P3', is_status='CANCELED', is_deleted=True)
        self.sale(process_no='P4', store=self.store_b)
        self.process('PURCHASE', process_no='P5', amount=D('30'))
        self.process('RETURN', process_no='P6', amount=D('10'))
        self.pay('119')
        self.pay('999', is_cancelled=True)
        self.pay('30', process_no='P5', is_output=True)
        summary = performance(self.context(), Filters({}))['summary']
        cards = self.cards(self.build('profit_all'))
        self.assertEqual((summary['sale'], summary['profit']), (cards['Ciro (KDV hariç)'], cards['Brüt Kâr']))
        self.assertEqual((summary['sale'], summary['profit'], summary['unknown_cost']), (D('150'), D('40'), 1))
        self.assertEqual((summary['purchase'], summary['returns'], summary['cancel_count']), (D('30'), D('10'), 1))
        self.assertEqual(summary['collected'], D('119'))
        people = {row['name']: row for row in performance(self.context(), Filters({}))['employees']}
        self.assertEqual((people['Anna']['sale'], people['magaza']['sale']), (D('50'), D('100')))

    def test_shared_receipt_is_counted_once_in_the_store_total(self):
        self.sale()
        self.sale(employee=self.anna)
        self.pay('238')
        data = performance(self.context(), Filters({}))
        self.assertEqual(data['summary']['collected'], D('238'))
        self.assertEqual([row['collected'] for row in data['employees']], [D('238')] * 2)

    def test_filters(self):
        self.sale()
        self.sale(process_no='P2', product=self.chain, employee=self.anna, process_type='WHOLESALE')
        self.pay('119')
        data = self.json('staff_data', product='Kolye')[1]
        self.assertEqual((D(data['summary']['sale']), data['summary']['collected']), (100, None))
        data = self.json('staff_data', employee=self.anna.pk)[1]
        self.assertEqual([row['name'] for row in data['employees']], ['Anna'])
        self.assertEqual(self.json('staff_data', type='WHOLESALE')[1]['summary']['sale_count'], 1)

    def test_detail_and_cancelled_rows(self):
        self.sale()
        self.sale(process_no='P2', is_status='CANCELED', is_deleted=True)
        self.assertEqual(len(self.json('staff_detail', employee=self.user.pk)[1]['rows']), 1)
        rows = self.json('staff_detail', employee=self.user.pk, cancelled='1')[1]['rows']
        self.assertEqual(sorted(row['cancelled'] for row in rows), [False, True])

    def test_other_store_does_not_leak(self):
        self.sale(store=self.store_b, employee=self.stranger)
        data = self.json('staff_data', store=self.store_b.pk)[1]
        self.assertEqual(data['employees'], [])
        self.assertNotIn('Fremd', str(data))
        response = self.get('staff_detail', employee=self.stranger.pk)
        self.assertNotIn('Fremd', response.content.decode())
        self.assertFalse(response.json().get('rows'))


class ActivityTests(ScreenCase):
    def activity(self, **params):
        return Activity(self.context(), params)

    def test_cashbox_matches_cash_report(self):
        self.sale()
        self.pay('119')
        self.pay('50', 'CREDIT_CARD', net_amount=D('49'))
        self.pay('20', 'EXPENSE', process_no=None, is_output=True, performed_by=self.anna)
        self.pay('40', process_no=None, performed_by=self.anna)
        self.pay('999', process_no='V-1', is_output=True)
        self.pay('999', process_no='V-1')
        self.pay('999', is_cancelled=True)
        activity = self.activity()
        self.assertEqual(activity.cashbox['total'], {'in': D('208'), 'out': D('20'), 'net': D('188')})
        line = self.build('cash_bank').tables[0].rows[0]
        self.assertEqual(line['in'] - line['out'], D('188'))
        self.assertEqual((activity.summary['received'], activity.summary['paid']), (D('40'), D('20')))
        self.assertEqual({row['name']: row['collected'] for row in activity.staff}, {'magaza': D('169'), 'Anna': D('40')})
        self.assertEqual(self.activity(employee=str(self.anna.pk)).cashbox['total']['net'], D('20'))

    def test_foreign_cash_is_separate(self):
        dollar = BankAccount.objects.create(store=self.store_a, name='Dolar', currency='USD', account_type='CASH')
        self.pay('90', bank_account=dollar, currency_amount=D('100'), process_no=None)
        cashbox = self.activity().cashbox
        self.assertEqual(cashbox['total']['net'], 0)
        self.assertEqual([(row['code'], row['net']) for row in cashbox['foreign']], [('USD', D('100'))])
        self.assertEqual(self.activity().summary['received_fx'], '100,00 USD')

    def test_stock_without_store_transfers(self):
        def move(direction, reason, gram, store=self.store_a):
            row = StockLedger.objects.create(product=self.ring, store=store, direction=direction, reason=reason,
                                             quantity_pieces=1, quantity_gram=D(gram), ref_id='P1', ref_type='process')
            StockLedger.objects.filter(pk=row.pk).update(created_on=berlin(10))
        move('IN', 'PURCHASE', '5')
        move('OUT', 'SALE', '2')
        move('IN', StockLedger.Reason.TRANSFER_IN, '99')
        move('IN', 'PURCHASE', '99', self.store_b)
        self.assertEqual(self.activity().stock, {'in_gram': D('5'), 'out_gram': D('2'), 'in_piece': 1, 'out_piece': 1})

    def test_timeline_and_risks(self):
        for number in range(3):
            self.sale(process_no=f'C{number}', is_status='CANCELED', is_deleted=True)
        self.sale(process_no='L1', date=berlin(11, 22))
        self.sale(process_no='L1', date=berlin(11, 22))
        self.pay('40', process_no=None)
        with translation.override('tr'):
            activity = self.activity()
            self.assertEqual(len(activity.timeline), 6)
            self.assertEqual(activity.timeline[0]['no'], 'L1')
            titles = [event['title'] for event in activity.risks]
        self.assertEqual(titles.count('Mesai dışı işlem'), 1)
        for title in ('Çok sayıda iptal', 'İptal oranı yüksek', 'Fişsiz kasa hareketi'):
            self.assertIn(title, titles)
        self.assertEqual(activity.risks[0]['severity'], 'high')

    def test_trail_marks_what_to_check(self):
        self.sale()
        self.sale(process_no='P2', cost=None)
        self.sale(process_no='P3', cost='160')
        data = self.json('activity_trail')[1]
        self.assertEqual((data['total'], data['to_check']), (3, 2))
        self.assertEqual({row['no'] for row in self.json('activity_trail', check='1')[1]['rows']}, {'P2', 'P3'})
        self.assertEqual(self.json('activity_trail', q='p3')[1]['total'], 1)

    def test_profit_needs_its_own_permission(self):
        PackagePermissionMatrix.objects.all().delete()
        self.sale()
        page = self.get('activity')
        self.assertEqual(page.status_code, 200)
        self.assertNotContains(page, 'id="ftPanel"')
        self.assertEqual(self.json('activity_trail')[0], 403)
        self.assertEqual(self.get('activity_export', 'trail', 'xlsx').status_code, 403)
        status, data = self.json('activity_data')
        self.assertEqual(status, 200)
        self.assertNotIn('profit', str(data))

    def test_other_store_staff_is_refused(self):
        self.assertEqual(self.json('activity_staff', self.stranger.pk)[0], 404)
        self.assertEqual(self.json('activity_staff', 'x')[0], 404)
        self.assertEqual(self.json('activity_staff', self.anna.pk)[0], 200)
        self.sale(store=self.store_b, employee=self.stranger)
        for name in ACTIVITY_DATA:
            for params in ({'store': self.store_b.pk}, {'employee': self.stranger.pk}, {'employee': 'x'}):
                status, data = self.json(name, **params)
                self.assertEqual(status, 200, name)
                self.assertNotIn('Fremd', str(data))


class BranchTests(ScreenCase):
    def test_one_store_has_no_branch_page(self):
        self.assertEqual(self.get('branches_data').status_code, 403)

    def test_compares_only_accessible_stores(self):
        self.sale()
        self.pay('119')
        self.pay('30', 'TRANSFER', bank_account=BankAccount.objects.create(
            store=self.store_a, name='Bank', currency='EUR', account_type='BANK'))
        self.sale(process_no='P2', store=self.store_b, amount='50', vat='0', cost='20')
        self.open_second_store()
        data = self.json('branches_data')[1]
        self.assertEqual({row['title']: (D(row['sale']), D(row['profit']), D(row['cash_net'])) for row in data['branches']},
                         {'1': (100, 40, 119), '2': (50, 30, 0)})
        self.assertEqual((D(data['totals']['sale']), data['totals']['branches']), (150, 2))
        trend = self.json('branches_trend')[1]
        self.assertEqual(len(trend['labels']), 31)
        self.assertEqual(sum(D(value) for value in trend['stores'][str(self.store_a.pk)]), 100)


class CommonTests(ScreenCase):
    def test_pages_and_downloads_open(self):
        self.sale()
        self.open_second_store()
        for name in ('staff', 'activity', 'branches'):
            page = self.get(name)
            self.assertEqual(page.status_code, 200, name)
            # Taban şablondaki işlem röntgeni penceresi ₺ içerir; burada yalnız sayfanın kendi şablonu denetlenir.
            self.assertNotIn('₺', get_template(f'management/reports/{name}.html').template.source)
        for name, kinds in (('staff_export', ('',)), ('branches_export', ('',)),
                            ('activity_export', ('staff', 'timeline', 'risks', 'trail'))):
            for kind in kinds:
                args = (kind,) if kind else ()
                book = self.get(name, *args, 'xlsx')
                self.assertEqual(book.status_code, 200, (name, kind))
                load_workbook(io.BytesIO(book.content))
                self.assertTrue(self.get(name, *args, 'pdf').content.startswith(b'%PDF'), (name, kind))
                self.assertEqual(self.get(name, *args, 'csv').status_code, 404)
        self.assertEqual(self.get('activity_export', 'x', 'pdf').status_code, 404)

    def test_bad_period(self):
        for name in STAFF_DATA + ACTIVITY_DATA:
            self.assertEqual(self.json(name, start='x')[0], 400, name)

    def test_role_without_menu_is_refused(self):
        RoleDetail.objects.filter(role=self.user.role).update(status=False)
        for name in STAFF_DATA + ACTIVITY_DATA + ('branches_data', 'branches_trend'):
            self.assertEqual(self.get(name).status_code, 403, name)
