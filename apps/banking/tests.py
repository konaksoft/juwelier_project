"""Açık Bankacılık hareket tablosu ve eşleşme kaldırma."""
import json
from decimal import Decimal

from django.urls import reverse

from apps.banking.models import BankTransaction
from apps.customers.models import Customers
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
