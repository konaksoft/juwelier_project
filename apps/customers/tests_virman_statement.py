"""Müşteriler arası virman ve cari ekstre."""
from datetime import timedelta
from decimal import Decimal

from django.urls import reverse
from django.utils import timezone

from apps.customers.models import CustomerLedger, Customers
from apps.customers.services import approve_entry
from apps.stores.testing import TwoStoreTestCase


class VirmanStatementTests(TwoStoreTestCase):
    permission_codes = ('CUSTOMERS_CUSTOMER_DETAIL_VIEW',)

    def setUp(self):
        super().setUp()
        self.source, self.target, self.foreign = (
            Customers.objects.create(first_name=n, last_name='X') for n in ('Anna', 'Bernd', 'Fremd'))
        self.source.store.add(self.store_a)
        self.target.store.add(self.store_a)
        self.foreign.store.add(self.store_b)

    def _ledger(self, customer, kind, hs, eur, **kw):
        return CustomerLedger.objects.create(
            customer=customer, store=self.store_a, transaction_type=kind, amount_hs=Decimal(hs),
            amount_eur=Decimal(eur), exchange_rate_eur=Decimal('100'), is_approved=True, **kw)

    def _balances(self):
        return [(c.balance_hs, c.balance_eur) for c in (self.source, self.target)]

    def _send(self, amount, expected, target=None, key='k1'):
        return self.client.post(reverse('customers:cari-virman', args=[self.source.pk]), {
            'target': (target or self.target).pk, 'amount': amount, 'expected': expected, 'request_key': key})

    def test_receivable_moves_and_totals_stay(self):
        self._ledger(self.source, CustomerLedger.CREDIT, '10', '1003.33')
        self._ledger(self.target, CustomerLedger.DEBT, '4', '400')
        self.assertEqual(self._send('3,000', '-10.000').status_code, 200)
        self.assertEqual(self._balances(), [(Decimal('-7'), Decimal('-702.33')), (Decimal('1'), Decimal('99.00'))])
        self.assertEqual(self._send('7', '-7.000', key='k2').status_code, 200)
        # Tam devirde Euro artığı kalmaz.
        self.assertEqual(self._balances()[0], (Decimal('0'), Decimal('0')))

    def test_debt_moves(self):
        self._ledger(self.source, CustomerLedger.DEBT, '5', '500')
        self.assertEqual(self._send('2', '5').status_code, 200)
        self.assertEqual(self._balances(), [(Decimal('3'), Decimal('300')), (Decimal('2'), Decimal('200'))])

    def test_rejections_and_repeat(self):
        self._ledger(self.source, CustomerLedger.DEBT, '5', '500')
        for kwargs in ({'amount': '6', 'expected': '5'}, {'amount': '0', 'expected': '5'},
                       {'amount': 'NaN', 'expected': '5'}, {'amount': '1', 'expected': '4'},
                       {'amount': '1', 'expected': '5', 'target': self.foreign},
                       {'amount': '1', 'expected': '5', 'target': self.source}):
            self.assertEqual(self._send(**kwargs).status_code, 400, kwargs)
        self.assertEqual(CustomerLedger.objects.count(), 1)
        self._send('1', '5')
        self.assertTrue(self._send('1', '4').json()['data']['duplicate'])
        self.assertEqual(CustomerLedger.objects.count(), 3)

    def test_reversal_and_its_approval_cover_both_customers(self):
        self._ledger(self.source, CustomerLedger.DEBT, '5', '500')
        self._send('2', '5')
        entry = CustomerLedger.objects.get(customer=self.source, transaction_type=CustomerLedger.CREDIT)
        response = self.client.post(reverse('customers:cari-reverse', args=[self.source.pk]),
                                    {'entry_id': entry.pk, 'reason': 'yanlış müşteri'})
        self.assertEqual(response.status_code, 200, response.content)
        reversals = CustomerLedger.objects.filter(transaction_type=CustomerLedger.REVERSAL)
        self.assertEqual(reversals.count(), 2)
        self.assertEqual(len(set(reversals.values_list('is_approved', flat=True))), 1)
        pending = reversals.filter(is_approved=False).first()
        if pending:
            approve_entry(pending, self.admin, {})
        self.assertEqual(self._balances(), [(Decimal('5'), Decimal('500')), (Decimal('0'), Decimal('0'))])

    def test_statement_period(self):
        old = self._ledger(self.source, CustomerLedger.DEBT, '5', '500')
        CustomerLedger.objects.filter(pk=old.pk).update(created_on=timezone.now() - timedelta(days=40))
        self._ledger(self.source, CustomerLedger.COLLECTION_TL, '2', '200', process_no='TAH-1')
        url = reverse('customers:cari-statement', args=[self.source.pk])
        start = (timezone.localdate() - timedelta(days=10)).isoformat()
        context = self.client.get(url, {'start': start}).context
        self.assertEqual(context['opening'], (Decimal('5'), Decimal('500')))
        self.assertEqual([r['no'] for r in context['rows']], ['TAH-1'])
        self.assertEqual(context['closing'], (self.source.balance_hs, self.source.balance_eur))
        self.assertEqual(self.client.get(url, {'start': '2026-99-99'}).status_code, 200)
        self.assertEqual(
            self.client.get(reverse('customers:cari-statement', args=[self.foreign.pk])).status_code, 404)
