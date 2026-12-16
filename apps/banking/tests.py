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
