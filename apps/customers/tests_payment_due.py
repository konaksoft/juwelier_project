"""Ödeme tarihi, aranacaklar listesi ve perakendede tarih sorma."""
from datetime import timedelta
from decimal import Decimal as D

from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from apps.customers import payment_due
from apps.customers.models import CustomerFollowUp, CustomerLedger
from apps.process.tests_profit_engine import ProfitTestCase
from apps.settings.models import StoreConfiguration
from apps.stores.models import Stores


@override_settings(VAT_RATE=D('0'))
class PaymentDueTests(ProfitTestCase):
    permission_codes = (*ProfitTestCase.permission_codes, 'CUSTOMERS_CUSTOMER_DETAIL_VIEW')

    def setUp(self):
        super().setUp()
        self.configure(payment_due_tracking=True)
        self.day = timezone.localdate() + timedelta(days=10)

    def configure(self, **values):
        StoreConfiguration.objects.update_or_create(store=self.store_a, defaults=values)

    def owe(self, eur='100'):
        CustomerLedger.objects.create(customer=self.customer, store=self.store_a, amount_eur=D(eur), amount_hs=D(1),
                                      transaction_type='DEBT', exchange_rate_eur=100, is_approved=True)

    def save(self, **data):
        return self.client.post(reverse('customers:payment-due-save', args=[self.customer.pk]), data)

    def listed(self, tab):
        return [row.pk for row in self.client.get(reverse('customers:payment-due'), {'tab': tab}).context['rows']]

    def sell(self, paid, due=''):
        number = self.client.post(reverse('process:add-process'), {
            'product_id': self.ring.pk, 'operationType': 'SALE', 'unit_price': '100', 'piece': 1,
            'sale_price_hs': '0', 'customer_id': self.customer.pk}).json()['process_no']
        return self.client.post(reverse('process:complete-process'), {
            'process_no': number, 'customer_id': self.customer.pk, 'paymentType': 'CASH', 'cash_status': '1',
            'is_manual_payment': 'true', 'manual_cash': paid, 'bank_account_cash': self.cash.pk,
            'payment_due_date': due}).json()

    def test_customer_moves_through_the_lists(self):
        self.assertEqual(self.listed('undated'), [])
        self.owe()
        self.assertEqual(self.listed('undated'), [self.customer.pk])
        self.assertTrue(self.save(kind='DATE', due_date=self.day.isoformat()).json()['result'])
        self.assertEqual((self.listed('undated'), self.listed('dated'), self.listed('call')), ([], [self.customer.pk], []))
        CustomerFollowUp.objects.update(due_date=timezone.localdate() - timedelta(days=3))
        self.assertEqual(self.listed('call'), [self.customer.pk])
        self.assertEqual(payment_due.call_count(Stores.objects.get(pk=self.store_a.pk)), 1)
        self.assertTrue(self.save(kind='NO_ANSWER').json()['result'])
        self.assertEqual(self.listed('call'), [self.customer.pk])
        self.save(kind='CLEARED')
        self.assertEqual(self.listed('undated'), [self.customer.pk])
        self.assertContains(self.client.get(reverse('customers:detail', args=[self.customer.pk])), 'duePanel')

    def test_bad_entries_are_refused(self):
        for data in ({'kind': 'DATE'}, {'kind': 'DATE', 'due_date': '2020-01-01'}, {'kind': 'DATE', 'due_date': 'x'},
                     {'kind': 'DATE', 'due_date': '2090-01-01'}, {'kind': 'X'}):
            self.assertEqual(self.save(**data).status_code, 400, data)
        self.configure(payment_due_tracking=False)
        self.assertEqual(self.save(kind='REACHED').status_code, 400)
        self.assertFalse(CustomerFollowUp.objects.exists())
        self.assertNotContains(self.client.get(reverse('customers:detail', args=[self.customer.pk])), 'duePanel')

    def test_other_store_customer_is_hidden(self):
        self.customer.store.set([self.store_b])
        self.assertEqual(self.save(kind='REACHED').status_code, 404)

    def test_sale_on_credit_takes_the_date(self):
        self.configure(payment_due_required=True)
        self.assertIn('Ödeme tarihini', self.sell('60').get('error_msg') or '')
        answer = self.sell('60', self.day.isoformat())
        self.assertTrue(answer.get('result'), answer)
        self.assertEqual(CustomerFollowUp.objects.get().due_date, self.day)

    def test_paid_sale_writes_no_date(self):
        self.assertTrue(self.sell('100', self.day.isoformat()).get('result'))
        self.assertFalse(CustomerFollowUp.objects.exists())
