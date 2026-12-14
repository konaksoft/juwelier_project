"""Açık Bankacılık hareket tablosu ve eşleşme kaldırma."""
import json
from decimal import Decimal

from django.urls import reverse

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
