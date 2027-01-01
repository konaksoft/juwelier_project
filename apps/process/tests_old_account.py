from decimal import Decimal as D

from django.test import override_settings
from django.urls import reverse

from apps.customers.models import CustomerLedger
from apps.process.models import Payment

from .tests_profit_engine import ProfitTestCase


@override_settings(VAT_RATE=D('0'))
class OldAccountTests(ProfitTestCase):
    """Sepet 100 €; eski bakiye 120 € başına 1 has oranıyla yazılmıştır, günün kuru 100 €."""

    def owe(self, eur, has):
        CustomerLedger.objects.create(
            customer=self.customer, store=self.store_a, amount_eur=abs(D(eur)), amount_hs=abs(D(has)),
            transaction_type='DEBT' if D(eur) > 0 else 'CREDIT', exchange_rate_eur=120, is_approved=True)

    def sell(self, paid, expected=None, operation='SALE'):
        number = self.client.post(reverse('process:add-process'), {
            'product_id': self.ring.pk, 'operationType': operation, 'unit_price': '100', 'piece': 1,
            'sale_price_hs': '0', 'customer_id': self.customer.pk}).json()['process_no']
        answer = self.client.post(reverse('process:complete-process'), {
            'process_no': number, 'customer_id': self.customer.pk, 'paymentType': 'CASH', 'cash_status': '1',
            'is_manual_payment': 'true', 'manual_cash': paid, 'bank_account_cash': self.cash.pk, 'close_old': '1',
            'old_expected': expected or str(self.customer.balance_eur)}).json()
        return number, answer

    def balance(self):
        return self.customer.balance_eur, self.customer.balance_hs

    def test_debt_and_basket_are_paid_together(self):
        self.owe(60, '0.5')
        number, answer = self.sell('160')
        self.assertTrue(answer.get('result'), answer)
        self.assertEqual(self.balance(), (0, 0))
        payment = Payment.objects.get(process_no=number)
        self.assertEqual((payment.amount, payment.is_output), (D(160), False))
        done = self.client.post(reverse('process:cancel_group'), {'process_no': number}).json()
        self.assertTrue(done.get('result'), done)
        # Cari iptali yetkiye göre onay bekler; onaylanınca eski bakiye aynen geri gelir.
        CustomerLedger.objects.filter(transaction_type='REVERSAL').update(is_approved=True)
        self.assertEqual(self.balance(), (D(60), D('0.5')))

    def test_credit_covers_basket_and_the_rest_is_paid_out(self):
        self.owe(-240, '-2')
        number, answer = self.sell('140')
        self.assertTrue(answer.get('result'), answer)
        self.assertEqual(self.balance(), (0, 0))
        self.assertTrue(Payment.objects.get(process_no=number).is_output)

    def test_credit_stays_when_nothing_is_paid(self):
        self.owe(-240, '-2')
        number, answer = self.sell('0')
        self.assertTrue(answer.get('result'), answer)
        self.assertEqual(self.balance(), (D(-140), D('-1.167')))
        self.assertFalse(Payment.objects.filter(process_no=number).exists())

    def test_basket_larger_than_credit_leaves_new_debt_at_todays_rate(self):
        self.owe(-60, '-0.5')
        self.assertTrue(self.sell('0')[1].get('result'))
        self.assertEqual(self.balance(), (D(40), D('0.4')))

    def test_refusals_write_nothing(self):
        self.owe(60, '0.5')
        for paid, expected in (('161', None), ('100', '59.00')):
            number, answer = self.sell(paid, expected)
            self.assertFalse(answer.get('result'), answer)
            self.assertFalse(Payment.objects.filter(process_no=number).exists())
            self.assertEqual(self.balance(), (D(60), D('0.5')))
