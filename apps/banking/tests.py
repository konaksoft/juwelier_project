"""Açık Bankacılık hareket tablosu ve eşleşme kaldırma."""
import json
from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone

from apps.banking.bank_views import get_account_summary, get_bank_balance_qs
from apps.banking.models import BankAccount, BankTransaction, CashboxLedger, IncomeExpenseLedger
from apps.customers.models import Customers
from apps.process.models import Payment
from apps.store_transfers.services import StoreTransferService
from apps.stores.models import Stores
from apps.stores.testing import TwoStoreTestCase


class BankTransactionTests(TwoStoreTestCase):
    def setUp(self):
        super().setUp()
        self.customer = Customers.objects.create(first_name='A', last_name='B')
        self.txn, _ = (
            BankTransaction.objects.create(
                store=store, customer=self.customer, api_transaction_id=str(n), amount=Decimal('10'),
                match_status=BankTransaction.MatchStatus.MANUAL_MATCHED)
            for n, store in enumerate((self.store_a, self.store_b)))

    def test_table(self):
        for invoice_filter, count in (('ALL', 1), ('NOT_INVOICED', 1), ('INVOICED', 0)):
            with self.subTest(invoice_filter=invoice_filter):
                data = self.client.get(reverse('banking:get_all'), {
                    'draw': 1, 'invoice_filter': invoice_filter}).json()
                self.assertEqual(len(data['data']), count)

    def test_unmatch(self):
        response = self.client.post(
            reverse('banking:unmatch'), json.dumps({'transaction_id': str(self.txn.pk)}),
            content_type='application/json')
        self.assertTrue(response.json()['result'], response.json())
        self.txn.refresh_from_db()
        self.assertIsNone(self.txn.customer)


class ExpenseReverseTests(TwoStoreTestCase):
    def test_cancelled_expense_returns_to_the_register(self):
        for currency in ('EUR', 'TRY'):
            with self.subTest(currency=currency):
                register = BankAccount.objects.create(
                    store=self.store_a, name=currency, account_type='CASH', currency=currency)
                payment = Payment.objects.create(
                    payment_type='EXPENSE', amount=Decimal('50'), is_output=True, bank_account=register)
                CashboxLedger.objects.create(
                    cashbox=register, store=self.store_a, movement_type='EXPENSE', amount=Decimal('50'),
                    currency=currency, amount_eur_equivalent=Decimal('50'), related_payment=payment)
                entry = IncomeExpenseLedger.objects.create(
                    store=self.store_a, entry_type='OTHER_EXPENSE', amount_eur=Decimal('50'),
                    related_payment=payment)
                self.assertEqual(register.get_balance(), Decimal('-50'))
                url = reverse('bank-management:expense_reverse')
                self.assertTrue(self.client.post(url, {'entry_id': entry.id}).json()['result'])
                self.assertEqual(register.get_balance(), Decimal('0'))
                self.assertFalse(self.client.post(url, {'entry_id': entry.id}).json()['result'])
                self.assertEqual(register.get_balance(), Decimal('0'))


class AccountSummaryTests(TwoStoreTestCase):
    """Hesap detayı ve banka raporu kasa listesiyle aynı bakiyeyi gösterir."""

    def setUp(self):
        super().setUp()
        self.pos = BankAccount.objects.create(store=self.store_a, name='POS', account_type='POS', currency='EUR')
        self.usd = BankAccount.objects.create(store=self.store_a, name='Dolar', account_type='CASH', currency='USD')
        old = timezone.now() - timedelta(days=3)
        for data in (
                # Euro kuru bulunduğunda currency_amount brüt tutarla dolar; bankaya giren yine net tutardır.
                dict(amount=100, currency_amount=100, commission_amount=5, net_amount=95),
                dict(amount=40, commission_amount=2, net_amount=38, date=old),
                dict(amount=10, is_output=True),
                dict(amount=999, is_cancelled=True), dict(amount=888, is_approved=False)):
            Payment.objects.create(payment_type='CREDIT_CARD', bank_account=self.pos, **data)
        Payment.objects.create(payment_type='CASH', bank_account=self.usd, amount=90, currency_amount=100)

    def test_summary_matches_the_list(self):
        for account, gross, net, commission in ((self.pos, 130, 123, 7), (self.usd, 100, 100, 0)):
            with self.subTest(account=account.name):
                summary = get_account_summary(account)
                listed = get_bank_balance_qs(self.store_a).get(pk=account.pk)
                self.assertEqual((summary['balance'], summary['balance_net'], summary['total_commission']),
                                 (gross, net, commission))
                self.assertEqual(listed.total_in - listed.total_out, net)

    def test_report_rows(self):
        url = reverse('dashboard:generate_bank_balance_report')
        for period, opening, money_in, total in (('daily', '38,00', '95,00', '85,00'),
                                                 ('weekly', '0,00', '133,00', '123,00')):
            with self.subTest(period=period), mock.patch(
                    'apps.dashboard.views.render_to_string', wraps=render_to_string) as render:
                self.assertEqual(self.client.get(url, {'period': period}).status_code, 200)
                context = render.call_args.args[1]
                rows = {row['stok_kodu']: row for row in context['rows'] if not row.get('is_group')}
                self.assertEqual(set(rows), {'POS (EUR)', 'Dolar (USD)'})
                row = rows['POS (EUR)']
                self.assertEqual([row[k] for k in ('ilk_stok', 'giren', 'cikan', 'olmali', 'stok_durum')],
                                 [opening, money_in, '10,00', '123,00', '123,00'])
                # Dolar hesabı euro özetine karışmaz.
                self.assertEqual(context['sum_net_total_tl'], total)


class CashBoardTests(TwoStoreTestCase):
    """Kasa ekranı: sekmeler, yan bilgiler ve yürüyen bakiye."""

    def setUp(self):
        super().setUp()
        self.cash, self.usd, self.passive = (
            BankAccount.objects.create(store=self.store_a, name=name, account_type='CASH', currency=currency, is_active=active)
            for name, currency, active in (('Kasse', 'EUR', True), ('Dollar', 'USD', True), ('Alt', 'EUR', False)))
        foreign = BankAccount.objects.create(store=self.store_b, name='Fremd', account_type='CASH', currency='EUR')
        now = timezone.now()
        for days, data in ((3, dict(amount=100)), (2, dict(amount=30, is_output=True)), (1, dict(amount=7, is_approved=False)),
                           (1, dict(amount=9, is_cancelled=True)), (0, dict(amount=50, process_no='P9'))):
            Payment.objects.create(payment_type='CASH', bank_account=self.cash, date=now - timedelta(days=days), **data)
        Payment.objects.create(payment_type='CASH', bank_account=self.usd, amount=90, currency_amount=100)
        Payment.objects.create(payment_type='CASH', bank_account=foreign, amount=5)

    def _names(self, **params):
        rows = self.client.get(reverse('bank-management:get_all'), {'active_only': 'false', **params}).json()['data']
        return [r['name'] for r in rows]

    def test_chips_and_status(self):
        self.assertEqual(self._names(chip='FX'), ['Dollar'])
        self.assertEqual(self._names(chip='CASH'), ['Alt', 'Kasse'])
        self.assertEqual(self._names(status='passive'), ['Alt'])

    def test_board(self):
        board = self.client.get(reverse('bank-management:board')).json()
        self.assertEqual(board['counts'], {'ALL': 3, 'BANK': 0, 'POS': 0, 'CASH': 2, 'FX': 1})
        self.assertEqual(Decimal(board['today']['CASH']['net']), 50)
        self.assertEqual(len(board['recent']), 4)
        self.assertEqual({r['account'] for r in board['recent']}, {'Kasse', 'Dollar'})
        usd = next(r for r in board['recent'] if r['account'] == 'Dollar')
        self.assertEqual((Decimal(usd['change']), usd['currency']), (100, 'USD'))

    def test_branch_transfer_is_part_of_the_register(self):
        """Transfer Payment oluşturmaz; liste, detay, genel durum ve döküm onu yine de görür."""
        target = Stores.objects.create(store_id='10000000053', company=self.store_a.company, title='3')
        transfer = StoreTransferService.create_draft(
            source_store=self.store_a, destination_store=target, items_payload=[{
                'currency': 'EUR', 'amount': '20', 'amount_eur': '20', 'source_bank_account_id': str(self.cash.id)}])
        StoreTransferService.dispatch_transfer(transfer)
        listed = get_bank_balance_qs(self.store_a).get(pk=self.cash.pk)
        self.assertEqual(listed.total_in - listed.total_out, 100)
        self.assertEqual(get_account_summary(self.cash)['balance_net'], 100)
        rows = self.client.get(reverse('bank-management:detail_payments', args=[self.cash.id])).json()
        self.assertEqual((rows['recordsTotal'], rows['recordsFiltered'], len(rows['data'])), (5, 5, 5))
        self.assertEqual([Decimal(rows['data'][0][k]) for k in ('amount', 'before', 'after')], [20, 120, 100])
        total = self.client.get(reverse('bank-management:consolidated')).json()['data']['by_type']['CASH']
        self.assertEqual(Decimal(total['balance_net']), 100)
        board = self.client.get(reverse('bank-management:board')).json()
        self.assertEqual((board['recent'][0]['process_no'], board['counts']['ALL']), (transfer.transfer_no, 3))
        self.assertNotIn('TRANSIT', ''.join(self._names()))
        export = self.client.get(reverse('bank-management:export', args=[self.cash.id]), {'format': 'excel'})
        self.assertEqual(export.status_code, 200)

    def test_running_balance_survives_filters(self):
        url = reverse('bank-management:detail_payments', args=[self.cash.id])
        rows = self.client.get(url).json()['data']
        self.assertEqual([r['after'] and Decimal(r['after']) for r in rows], [120, None, 70, 100])
        row, = self.client.get(url, {'direction': 'OUT'}).json()['data']
        self.assertEqual((Decimal(row['before']), Decimal(row['after'])), (100, 70))
        row, = self.client.get(url, {'search[value]': 'P9'}).json()['data']
        self.assertEqual(Decimal(row['before']), 70)
        self.assertEqual(Decimal(rows[0]['after']), get_account_summary(self.cash)['balance_net'])


class IncomeExpenseEntryTests(TwoStoreTestCase):
    """Gelir ve gider aynı zinciri yazar; düzeltme ve iptal kasayı doğru yöne çevirir."""

    def setUp(self):
        super().setUp()
        self.cash = BankAccount.objects.create(store=self.store_a, name='Barkasse', account_type='CASH', currency='EUR')
        self.dollar = BankAccount.objects.create(store=self.store_a, name='Dollar', account_type='CASH', currency='USD')

    def save(self, kind, *rows):
        return self.client.post(reverse(f'bank-management:{kind}_bulk_save'), json.dumps({'entries': [
            {'account_id': str(account.pk), 'amount': amount, 'description': text} for account, amount, text in rows]}),
            content_type='application/json')

    def act(self, name, entry, **values):
        return self.client.post(reverse(f'bank-management:{name}'), {'entry_id': str(entry.pk), **values})

    def balance(self, account=None):
        return get_account_summary(account or self.cash)['balance_net']

    def test_income_adds_and_expense_takes(self):
        self.assertEqual(self.save('income', (self.cash, '120', 'Miete')).status_code, 200)
        self.assertEqual(self.save('expense', (self.cash, '20,50', 'Porto')).status_code, 200)
        self.assertEqual(self.balance(), Decimal('99.50'))
        self.assertEqual(self.cash.get_balance('EUR'), Decimal('99.50'))

    def test_edit_keeps_the_day_and_moves_the_money_once(self):
        self.save('income', (self.cash, '100', 'Miete'))
        old = IncomeExpenseLedger.objects.get()
        day = timezone.now() - timedelta(days=3)
        IncomeExpenseLedger.objects.update(created_on=day)
        self.assertEqual(self.act('expense_edit', old, amount='5', description='x').status_code, 400)
        self.assertEqual(self.act('income_edit', old, amount='0', description='x').status_code, 400)
        self.assertEqual(self.act('income_edit', old, amount='80', description='Miete Mai').status_code, 200)
        fresh = IncomeExpenseLedger.objects.get(is_reversed=False)
        self.assertEqual((fresh.amount_eur, fresh.created_on), (Decimal('80'), day))
        self.assertEqual((self.balance(), self.cash.get_balance('EUR')), (Decimal('80'), Decimal('80')))
        self.assertEqual(self.act('income_reverse', fresh).status_code, 200)
        self.assertEqual((self.balance(), self.cash.get_balance('EUR')), (Decimal('0'), Decimal('0')))
        self.assertEqual(self.act('income_reverse', fresh).status_code, 400)

    def test_foreign_account_is_converted_or_refused(self):
        with mock.patch('apps.banking.expense_views.get_current_fx_rate', return_value=None):
            self.assertEqual(self.save('income', (self.cash, '1', 'a'), (self.dollar, '10', 'b')).status_code, 400)
        self.assertFalse(Payment.objects.exists())
        with mock.patch('apps.banking.expense_views.get_current_fx_rate', return_value=Decimal('0.9')):
            self.save('expense', (self.dollar, '10', 'b'))
        self.assertEqual(IncomeExpenseLedger.objects.get().amount_eur, Decimal('9'))
        self.assertEqual(self.balance(self.dollar), Decimal('-10'))

    def test_categories_are_separate_and_other_store_is_closed(self):
        for kind in ('income', 'expense'):
            self.assertEqual(self.client.post(reverse(f'bank-management:{kind}_categories_save'), {'name': 'Miete'}).status_code, 200)
            self.assertEqual(len(self.client.get(reverse(f'bank-management:{kind}_categories_list')).json()['data']), 1)
            self.assertEqual(self.client.get(reverse(f'bank-management:{kind}_quick')).status_code, 200)
            self.assertEqual(self.client.get(reverse(f'bank-management:{kind}_categories')).status_code, 200)
        foreign = IncomeExpenseLedger.objects.create(store=self.store_b, entry_type='OTHER_INCOME', amount_eur=5)
        self.assertEqual(self.act('income_reverse', foreign).status_code, 404)
