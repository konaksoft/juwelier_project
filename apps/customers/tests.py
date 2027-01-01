"""Müşteri tahsilatı mağazanın ana para birimindeki kasayla çalışır."""
import json
from decimal import Decimal
from unittest.mock import patch

from django.urls import reverse

from apps.banking.models import BankAccount, CashboxLedger
from apps.customers.models import CustomerLedger, Customers
from apps.customers.views import _get_process_ledger_balance
from apps.process.models import Payment, Process
from apps.settings.models import StoreConfiguration
from apps.stores.testing import TwoStoreTestCase


class CollectionCurrencyTests(TwoStoreTestCase):
    permission_codes = ('CUSTOMERS_CUSTOMER_DETAIL_VIEW',)

    def setUp(self):
        super().setUp()
        self.customer = Customers.objects.create(first_name='A', last_name='B')
        self.customer.store.add(self.store_a)
        CustomerLedger.objects.create(
            customer=self.customer, store=self.store_a, transaction_type=CustomerLedger.DEBT,
            amount_hs=Decimal('10'), amount_eur=Decimal('1000'), exchange_rate_eur=Decimal('100'),
            is_approved=True)
        for target in ('apps.customers.views.get_current_has_rate',
                       'apps.customers.services.collection.get_current_has_rate',
                       'apps.customers.cari_views.get_current_has_rate'):
            patcher = patch(target, return_value=Decimal('100'))
            patcher.start()
            self.addCleanup(patcher.stop)

    def _register(self, currency):
        return BankAccount.objects.create(
            store=self.store_a, name=f'Kasa {currency}', account_type='CASH', currency=currency)

    def _primary(self, currency):
        StoreConfiguration.objects.update_or_create(
            store=self.store_a, defaults={'primary_currency': currency})

    def _collect(self, register, currency, amount='200'):
        return self.client.post(reverse('customers:cari-collect', args=[self.customer.id]), {
            'bank_account_id': register.id, 'amount': amount, 'currency': currency})

    def _assert_collected(self, register, currency, amount='200'):
        response = self._collect(register, currency, amount)
        self.assertEqual(response.status_code, 200, response.content)
        entry = CashboxLedger.objects.get(cashbox=register)
        self.assertEqual((entry.currency, entry.amount), (register.currency, Decimal('200')))
        self.assertEqual(register.get_balance(), Decimal('200'))
        self.assertEqual(Payment.objects.get(bank_account=register).amount, Decimal('200'))
        self.assertEqual(Decimal(response.json()['data']['new_balance_hs']), Decimal('8'))

    def test_euro_register(self):
        self._assert_collected(self._register('EUR'), 'TRY')

    def test_euro_code_needs_no_rate(self):
        self._assert_collected(self._register('EUR'), 'EUR')

    def test_gold_is_written_to_the_euro_register_in_euro(self):
        register = self._register('EUR')
        self._assert_collected(register, 'HS', amount='2')
        self.assertIsNone(Payment.objects.get(bank_account=register).currency_amount)

    def test_old_try_register_still_works(self):
        self._assert_collected(self._register('TRY'), 'TRY')

    def test_try_store(self):
        self._primary('TRY')
        self._assert_collected(self._register('TRY'), 'TRY')
        self.assertEqual(self._collect(self._register('EUR'), 'TRY').status_code, 400)

    def test_foreign_currency(self):
        usd = self._register('USD')
        self.assertEqual(self._collect(usd, 'TRY').status_code, 400)
        with patch('apps.customers.services.collection.get_current_fx_rate', return_value=Decimal('2')):
            self.assertEqual(self._collect(self._register('EUR'), 'USD', '100').status_code, 400)
            response = self._collect(usd, 'USD', '100')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(usd.get_balance(), Decimal('100'))
        self.assertEqual(Payment.objects.get(bank_account=usd).amount, Decimal('200'))

    def test_reversal_empties_the_euro_register(self):
        register = self._register('EUR')
        self._collect(register, 'TRY')
        entry = CustomerLedger.objects.get(transaction_type=CustomerLedger.COLLECTION_TL)
        self.client.force_login(self.admin)
        self.admin.store = self.store_a
        self.admin.save()
        response = self.client.post(reverse('customers:cari-reverse', args=[self.customer.id]), {
            'entry_id': entry.id, 'reason': 'test'})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(register.get_balance(), Decimal('0'))
        self.assertTrue(Payment.objects.get(bank_account=register).is_cancelled)

    def test_preview_matches(self):
        for currency in ('TRY', 'EUR'):
            data = self.client.get(reverse('customers:cari-preview-close', args=[self.customer.id]),
                                   {'amount': '200', 'currency': currency}).json()['data']
            self.assertEqual((Decimal(data['collection_hs']), Decimal(data['collection_tl'])), (2, 200))

    def test_forms_offer_the_store_currency(self):
        detail = reverse('customers:detail', args=[self.customer.id])
        ledger = reverse('customers:cari-detail-page', args=[self.customer.id])
        self.assertContains(self.client.get(detail), '<option value="TL">€ EUR (Nakit/Banka)</option>')
        self.assertContains(self.client.get(ledger), '<option value="TRY">EUR (Nakit/Banka)</option>')
        for url in (detail, ledger):
            self.assertNotContains(self.client.get(url), '<option value="EUR"')

    def _pay(self, register, currency, amount, **extra):
        CustomerLedger.objects.create(
            customer=self.customer, store=self.store_a, transaction_type=CustomerLedger.CREDIT,
            amount_hs=Decimal('15'), amount_eur=Decimal('1500'), exchange_rate_eur=Decimal('100'),
            is_approved=True)
        with patch('apps.customers.services.collection.get_current_fx_rate', return_value=Decimal('2')):
            response = self.client.post(reverse('customers:save_debt_collection'), {
                'customer_id': self.customer.id, 'currency_type': currency, 'amount': amount,
                'exchange_rate': '2', 'direction': 'payment_to_customer',
                'bank_account_id': register.id, **extra}).json()
        return response, Customers.objects.get(pk=self.customer.pk).balance_hs

    def test_dollar_payment_is_not_taken_as_gold(self):
        register = self._register('USD')
        response, balance = self._pay(register, 'USD', '100')
        self.assertTrue(response['result'], response)
        self.assertEqual(balance, Decimal('-3'))  # 100 USD x 2 = 200, / 100 = 2 gr Has
        self.assertEqual(register.get_balance(), Decimal('-100'))
        payment = Payment.objects.get(bank_account=register)
        self.assertEqual((payment.amount, payment.currency_amount), (Decimal('200'), Decimal('100')))

    def test_dollar_payment_needs_a_dollar_register(self):
        response, balance = self._pay(self._register('EUR'), 'USD', '100')
        self.assertFalse(response['result'])
        self.assertEqual(balance, Decimal('-5'))

    def test_euro_and_gold_payments_stay_the_same(self):
        for currency, amount in (('TL', '200'), ('HS', '2')):
            with self.subTest(currency=currency):
                CustomerLedger.objects.filter(customer=self.customer).exclude(
                    transaction_type=CustomerLedger.DEBT, amount_hs=Decimal('10')).delete()
                register = self._register('EUR')
                response, balance = self._pay(register, currency, amount, exchange_rate='100')
                self.assertTrue(response['result'], response)
                self.assertEqual((balance, register.get_balance()), (Decimal('-3'), Decimal('-200')))

    def test_cancelled_payment_returns_to_the_register(self):
        for register, currency, amount in ((self._register('EUR'), 'TL', '200'),
                                           (self._register('USD'), 'USD', '100')):
            with self.subTest(currency=currency):
                self._pay(register, currency, amount, exchange_rate='100')
                self.assertEqual(register.get_balance(), -Decimal(amount))
                entry = CustomerLedger.objects.get(related_payment__bank_account=register)
                for _ in range(2):
                    self._cancel(entry)
                    self.assertEqual(register.get_balance(), Decimal('0'))
                self.assertEqual(
                    CashboxLedger.objects.filter(cashbox=register).latest('created_on').balance_snapshot,
                    Decimal('0'))
                self.assertTrue(Payment.objects.get(bank_account=register).is_cancelled)

    def _cancel(self, entry):
        self.admin.store = self.store_a
        self.admin.save()
        self.client.force_login(self.admin)
        self.client.post(reverse('customers:cari-reverse', args=[self.customer.id]), {
            'entry_id': entry.id, 'reason': 'test'})
        self.client.force_login(self.user)

    def _sale_debt(self, process_no, hs, eur, tx=CustomerLedger.DEBT):
        Process.objects.create(store=self.store_a, customer=self.customer, process_no=process_no,
                               transaction_type='SALE', amount=Decimal(eur), price_hs=Decimal(hs))
        CustomerLedger.objects.create(
            customer=self.customer, store=self.store_a, transaction_type=tx,
            amount_hs=Decimal(hs), amount_eur=Decimal(eur), exchange_rate_eur=Decimal('100'),
            process_no=process_no, is_approved=True)

    def _collect_selected(self, register, amount, process_nos, direction='collection'):
        return self.client.post(reverse('customers:save_debt_collection'), {
            'customer_id': self.customer.id, 'currency_type': 'TL', 'amount': amount,
            'exchange_rate': '100', 'direction': direction,
            'selected_processes': json.dumps(process_nos),
            'bank_account_id': register.id}).json()

    def test_collection_closes_the_selected_process(self):
        self._sale_debt('S1', '3', '300')
        self._sale_debt('S2', '4', '400')
        register = self._register('EUR')
        response = self._collect_selected(register, '200', ['S1'])
        self.assertTrue(response['result'], response)
        self.assertEqual(register.get_balance(), Decimal('200'))
        self.assertEqual(_get_process_ledger_balance(self.customer, 'S1'), (Decimal('1'), Decimal('100')))
        self.assertEqual(_get_process_ledger_balance(self.customer, 'S2'), (Decimal('4'), Decimal('400')))
        self.assertEqual(Customers.objects.get(pk=self.customer.pk).balance_hs, Decimal('15'))

    def test_collection_is_shared_between_selected_processes(self):
        self._sale_debt('S1', '3', '300')
        self._sale_debt('S2', '4', '400')
        register = self._register('EUR')
        response = self._collect_selected(register, '700', ['S1', 'S2'])
        self.assertTrue(response['result'], response)
        self.assertEqual(register.get_balance(), Decimal('700'))
        for process_no in ('S1', 'S2'):
            self.assertEqual(_get_process_ledger_balance(self.customer, process_no), (0, 0))
        response = self._collect_selected(register, '100', ['S1'])
        self.assertFalse(response['result'])
        self.assertEqual(register.get_balance(), Decimal('700'))

    def test_payment_closes_a_selected_credit(self):
        self._sale_debt('S1', '3', '300', tx=CustomerLedger.CREDIT)
        register = self._register('EUR')
        response = self._collect_selected(register, '300', ['S1'], direction='payment_to_customer')
        self.assertTrue(response['result'], response)
        self.assertEqual(register.get_balance(), Decimal('-300'))
        self.assertEqual(_get_process_ledger_balance(self.customer, 'S1'), (0, 0))


class IdentificationNumberTests(TwoStoreTestCase):
    permission_codes = ('CUSTOMERS_ADD_CUSTOMER', 'CUSTOMERS_CUSTOMERS_VIEW')

    def _add(self, number, phone):
        return self.client.post(reverse('customers:add'), {
            'first_name': 'Anna', 'last_name': 'Schmidt', 'phone': phone,
            'identification_number': number}).json()

    def test_german_id_number_is_accepted_and_kept_unique(self):
        # Alman kimlik numarası harf içerir; mağazanın ülkesi varsayılan (Türkiye) olsa da kaydedilir.
        self.assertFalse(self._add('L01X00T471', '+4915112345678').get('error'))
        self.assertTrue(Customers.objects.filter(identification_number='L01X00T471').exists())
        self.assertTrue(self._add('L01X00T471', '+4915112345679').get('error'))
