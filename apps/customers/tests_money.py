"""Para emaneti, emaneti kasaya aktarma ve döviz carisi."""
from decimal import Decimal as D
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from apps.banking.models import BankAccount, CashboxLedger
from apps.stores.models import Company, Stores
from apps.customers.models import CustomerLedger, CustomerMoney, Customers
from apps.customers.money import balances
from apps.reports.position import StorePosition
from apps.stores.models import Stores


class CustomerMoneyTests(TestCase):
    def setUp(self):
        self.store = Stores.objects.create(store_id='10000000001', company=Company.objects.create(), title='A')
        self.other = Stores.objects.create(store_id='10000000002', company=Company.objects.create(), title='B')
        self.user = get_user_model().objects.create_superuser(username='u', email='u@test.local', password='x', store=self.store)
        self.customer = Customers.objects.create(first_name='Eva', last_name='Koch', phone='1')
        self.customer.store.add(self.store)
        self.usd, self.eur = (BankAccount.objects.create(store=self.store, name=code, currency=code, account_type='CASH')
                              for code in ('USD', 'EUR'))
        self.client.force_login(self.user)
        self.keys = iter(range(100))
        for target, value in (('apps.customers.money.get_current_fx_rate', D('0.9')), ('apps.customers.money.get_current_has_rate', D('100'))):
            patcher = patch(target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def post(self, kind, amount, currency='USD', account=None, status=200, key=None):
        response = self.client.post(reverse('customers:money-add', args=[self.customer.pk]), {
            'kind': kind, 'amount': amount, 'currency': currency, 'account': account.pk if account else '',
            'key': key or next(self.keys)})
        self.assertEqual(response.status_code, status, response.content)
        return CustomerMoney.objects.order_by('-created_on').first()

    def undo(self, row, status=200):
        response = self.client.post(reverse('customers:money-undo', args=[self.customer.pk, row.pk]))
        self.assertEqual(response.status_code, status, response.content)

    def balance(self, currency='USD'):
        return next(((r['custody'], r['account']) for r in balances(self.store) if r['currency'] == currency), (0, 0))

    def test_custody_to_cash_and_back(self):
        taken = self.post('CUSTODY_IN', '1.250,50')
        self.assertEqual((self.balance(), CashboxLedger.objects.count()), ((D('1250.50'), 0), 0))
        self.post('CUSTODY_OUT', '1250,51', status=400)
        self.post('CUSTODY_CASH', '250', account=self.eur, status=400)
        moved = self.post('CUSTODY_CASH', '250', account=self.usd)
        self.assertEqual((self.balance(), self.usd.get_balance('USD')), ((D('1000.50'), D('-250')), D('250')))
        self.assertEqual(moved.cash_entry.amount_eur_equivalent, D('225.00'))
        debts = [line for line in StorePosition(self.store, self.user).party_lines() if line.key == 'customer_money_USD']
        self.assertEqual([(line.side, line.amount) for line in debts], [('debt', D('250'))])
        self.undo(taken, status=400)
        self.undo(moved)
        self.undo(moved, status=400)
        self.assertEqual((self.balance(), self.usd.get_balance('USD')), ((D('1250.50'), 0), 0))
        self.undo(taken)
        self.assertEqual(balances(self.store), [])

    def test_primary_currency_goes_to_the_main_account(self):
        self.post('CUSTODY_IN', '300', 'EUR')
        moved = self.post('CUSTODY_CASH', '300', 'EUR', self.eur)
        entry = CustomerLedger.objects.get()
        self.assertEqual((entry.transaction_type, entry.amount_eur, entry.amount_hs), ('CREDIT', D('300'), D('3')))
        self.assertEqual(balances(self.store), [])
        self.assertEqual(Customers.objects.get().balance_eur, D('-300'))
        self.undo(moved)
        self.assertEqual((Customers.objects.get().balance_eur, Customers.objects.get().balance_hs), (0, 0))
        self.post('DEBT', '5', 'EUR', status=400)

    def test_foreign_account(self):
        self.post('LEND', '100', account=self.usd, status=400)
        self.post('DEBT', '100')
        self.post('COLLECT', '40', account=self.usd, key='same')
        self.post('COLLECT', '40', account=self.usd, key='same')
        self.assertEqual((self.balance(), self.usd.get_balance('USD')), ((0, D('60')), D('40')))
        archive = self.client.post(reverse('customers:delete'), {'ids[]': [self.customer.pk]})
        self.assertEqual(archive.status_code, 409)
        self.assertContains(self.client.get(reverse('customers:money'), {'q': 'koch'}), 'Eva Koch')
        self.assertContains(self.client.get(reverse('customers:detail', args=[self.customer.pk])), 'moneyPanel')
        for bad in ('0', '-1', '1,234', 'x'):
            self.post('DEBT', bad, status=400)

    def test_other_store_is_404(self):
        self.customer.store.set([self.other])
        self.assertEqual(self.client.get(reverse('customers:money-state', args=[self.customer.pk])).status_code, 404)
        self.post('DEBT', '5', status=404)
