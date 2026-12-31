"""Personel primi: oran, hesap, kasadan ödeme, iptal ve yetki."""
from decimal import Decimal as D

from django.urls import reverse
from django.utils import translation

from apps.backups.services import BackupService
from apps.banking.models import BankAccount, IncomeExpenseLedger
from apps.roles.models import RoleDetail
from apps.stores.reset_service import delete_bucket_a

from .bonus import BonusError, bonus_of, number
from .models import StaffBonusPayment, StaffBonusRate
from .tests_staff_activity import MAY, ScreenCase


class BonusTests(ScreenCase):
    def setUp(self):
        super().setUp()
        self.sale()  # kâr 40, self.user
        self.sale(process_no='P2', employee=self.anna, amount='219', vat='19', cost='100')  # kâr 100

    def send(self, name, **fields):
        with translation.override('tr'):
            url = reverse(f'reports:staff_bonus{name}')
        period = {key: fields.pop(key, value) for key, value in MAY.items()}
        response = self.client.post(url, fields, query_params=period, headers={'X-Requested-With': 'XMLHttpRequest'})
        return response.status_code, response.json()

    def pay_anna(self, amount='10', **fields):
        return self.send('_pay', **{'employee': self.anna.pk, 'account': self.cash.pk, 'amount': amount,
                                    'confirmed': '1', **fields})

    def balance(self):
        return D(str(BankAccount.objects.get(pk=self.cash.pk).get_balance(currency='EUR')))

    def people(self, **params):
        data = self.json('staff_data', **params)[1]
        return data, {line['name']: line for line in data['employees']}

    def test_numbers(self):
        wrong = 'yanlış'
        self.assertEqual([number(text, wrong) for text in ('5', '5,5', '1.250', '1.250,50', '1250.5')],
                         [D('5'), D('5.5'), D('1250'), D('1250.5'), D('1250.5')])
        for text in ('', 'abc', '1,234', 'NaN', '1e20'):
            with self.assertRaises(BonusError):
                number(text, wrong)
        self.assertEqual([bonus_of(D(profit), D('2.5')) for profit in ('100.2', '0', '-50')], [D('2.51'), 0, 0])

    def test_store_rate_and_own_rate(self):
        self.assertEqual(self.send('_rate', rate='5')[0], 200)
        self.assertEqual(self.send('_rate', rate='7,5', employee=self.anna.pk)[0], 200)
        data, people = self.people()
        self.assertEqual((D(people['Anna']['bonus']), D(people['magaza']['bonus'])), (D('7.5'), D('2')))
        self.assertEqual((D(data['summary']['bonus']), people['Anna']['custom_rate']), (D('9.5'), True))
        self.send('_rate', rate='', employee=self.anna.pk)
        self.assertEqual(D(self.people()[1]['Anna']['bonus']), D('5'))
        self.assertEqual(StaffBonusRate.objects.count(), 1)
        for rate in ('101', '-1', 'x', '5,555'):
            self.assertEqual(self.send('_rate', rate=rate)[0], 400, rate)
        self.assertEqual(self.send('_rate', rate='5', employee=self.stranger.pk)[0], 400)

    def test_payment_leaves_the_cash_and_cancel_returns_it(self):
        self.send('_rate', rate='10')
        before = self.balance()
        self.assertEqual(self.pay_anna('10', note='Mayıs')[0], 200)
        payment = StaffBonusPayment.objects.get()
        self.assertEqual((payment.profit, payment.rate, payment.bonus, payment.paid), (100, 10, 10, 10))
        self.assertEqual((before - self.balance(), payment.entry.amount_eur), (10, 10))
        self.assertEqual(payment.entry.expense_category.short_code, 'PRIM')
        self.assertEqual(D(self.people()[1]['Anna']['bonus_paid']), 10)
        self.assertEqual(self.send('_cancel', payment=payment.pk)[0], 200)
        self.assertEqual((self.balance(), D(self.people()[1]['Anna']['bonus_paid'])), (before, 0))
        self.assertEqual(self.send('_cancel', payment=payment.pk)[0], 400)
        rows = self.json('staff_bonus', employee=self.anna.pk)[1]['rows']
        self.assertEqual([row['cancelled'] for row in rows], [True])

    def test_warnings_need_a_yes(self):
        self.send('_rate', rate='10')
        code, reply = self.pay_anna('10,01', confirmed='')  # kalan 10, kasa boş
        self.assertEqual((code, reply['confirm']), (400, True))
        self.assertIn('eksiye', reply['msg'])
        self.assertIn('kalan 10,00', reply['msg'])
        self.pay_anna('4')
        state = self.json('staff_bonus', employee=self.anna.pk)[1]['state']
        self.assertEqual((D(state['paid']), D(state['rest']), state['overlaps']), (4, 6, 0))
        self.assertIn('çakışan', self.pay_anna('1', confirmed='', start='2026-05-10')[1]['msg'])
        self.assertEqual(StaffBonusPayment.objects.count(), 1)

    def test_refused_payments(self):
        foreign = BankAccount.objects.create(store=self.store_b, name='B', currency='EUR', account_type='CASH')
        dollar = BankAccount.objects.create(store=self.store_a, name='USD', currency='USD', account_type='CASH')
        for fields in ({'amount': '0'}, {'amount': '-5'}, {'account': foreign.pk}, {'account': dollar.pk}, {'account': 'x'},
                       {'employee': self.stranger.pk}, {'employee': ''}):
            self.assertEqual(self.pay_anna(**fields)[0], 400, fields)
        self.assertFalse(IncomeExpenseLedger.objects.exists())

    def test_expense_screen_cannot_edit_but_can_cancel(self):
        self.pay_anna()
        entry = IncomeExpenseLedger.objects.get()
        with translation.override('tr'):
            edit, undo = (reverse(f'bank-management:expense_{name}') for name in ('edit', 'reverse'))
        self.assertEqual(self.client.post(edit, {'entry_id': entry.pk, 'amount': '5', 'description': 'x'}).status_code, 400)
        self.assertEqual(self.client.post(undo, {'entry_id': entry.pk}).status_code, 200)
        self.assertTrue(self.json('staff_bonus')[1]['rows'][0]['cancelled'])

    def test_only_the_manager_of_the_store(self):
        self.pay_anna()
        payment = StaffBonusPayment.objects.get()
        self.open_second_store()
        self.assertFalse(self.json('staff_data', store=self.store_b.pk)[1]['can_edit'])
        RoleDetail.objects.filter(permission__code='ABC1016D').delete()  # Mağaza Yönetimi menüsü
        self.assertFalse(self.people()[0]['can_edit'])
        for name, fields in (('_rate', {'rate': '5'}), ('_pay', {'employee': self.anna.pk}), ('_cancel', {'payment': payment.pk})):
            self.assertEqual(self.send(name, **fields)[0], 403, name)

    def test_store_reset_and_backup(self):
        self.send('_rate', rate='10')
        self.pay_anna()
        sections = BackupService(self.store_a.company_id)._collect_objects_by_section()
        kinds = [type(row) for row in sections['08_ledgers']]
        self.assertLess(kinds.index(IncomeExpenseLedger), kinds.index(StaffBonusPayment))
        self.assertIn(StaffBonusRate, kinds)
        delete_bucket_a(self.store_a)
        self.assertFalse(StaffBonusPayment.objects.exists())
