"""Fiyat marjı, elle has kuru, yuvarlama, müşteri zorunluluğu ve işlem numarası öneki."""
from decimal import Decimal as D

from django.test import override_settings
from django.urls import reverse

from apps.banking.exchange_rate_service import get_current_has_rate
from apps.process.tests_profit_engine import ProfitTestCase
from apps.process.views import generate_process_no
from apps.settings.models import StoreConfiguration
from apps.stock_management.services.price_service import PriceService
from apps.stores.gold_rate import round_store_price, store_gold_rate
from apps.stores.models import Stores


@override_settings(VAT_RATE=D('0'))
class PriceSettingsTests(ProfitTestCase):
    def put(self, key, value, store=None):
        return self.client.post(reverse('settings:update_config'), {
            'store_id': (store or self.store_a).pk, 'key': key, 'value': value}).json()

    def store(self):
        return Stores.objects.get(pk=self.store_a.pk)

    def test_margin_raises_only_the_sale_rate(self):
        self.assertTrue(self.put('price_margin_percent', '5')['success'])
        self.assertEqual(store_gold_rate(self.store(), D('100'), D('102')), (D('100'), D('107.10')))
        self.assertEqual(store_gold_rate(self.store_b, D('100'), D('102')), (D('100'), D('102')))
        plain, priced = PriceService.get_price('GOLD_24K'), PriceService.get_price('GOLD_24K', store=self.store())
        self.assertEqual(priced['buy_tl'], plain['buy_tl'])
        self.assertEqual(priced['sell_tl'], (plain['sell_tl'] * D('1.05')).quantize(D('0.01')))

    def test_manual_rate_replaces_the_live_price_only_when_complete(self):
        self.put('price_margin_percent', '5')
        self.put('use_manual_has_rate', 'true')
        self.put('manual_has_buy', '110,5')
        self.assertEqual(store_gold_rate(self.store(), D('100'), D('100')), (D('100'), D('105.00')))
        self.put('manual_has_sale', '115')
        self.assertEqual(store_gold_rate(self.store(), D('100'), D('100')), (D('110.50'), D('115.00')))
        self.assertEqual(get_current_has_rate(self.store()), D('110.50'))
        self.assertNotEqual(get_current_has_rate(self.store_b), D('110.50'))
        # Canlı kur hiç gelmese de işlem ekranı elle girilen kuru gösterir
        gold = self.client.get('/live_board/api/kitco/?currency=EUR&unit=GRAM&metal=GOLD&store=1').json()['data']
        self.assertEqual([(g['bid_price'], g['ask_price']) for g in gold if g['metal_type'] == 'GOLD'], [('110.50', '115.00')])

    def test_rounding(self):
        self.assertEqual(round_store_price(self.store(), '103.27'), D('103.27'))
        self.put('price_rounding_enabled', 'true')
        self.put('price_rounding_step', '0.50')
        for mode, price in (('nearest', '103.50'), ('up', '103.50'), ('down', '103.00')):
            self.assertTrue(self.put('price_rounding_mode', mode)['success'])
            self.assertEqual(round_store_price(self.store(), '103.27'), D(price))

    def test_bad_values_and_foreign_stores_are_refused(self):
        for key, value in (('price_margin_percent', '80'), ('price_margin_percent', 'NaN'), ('manual_has_buy', '-1'),
                           ('price_rounding_step', '3'), ('price_rounding_mode', 'x'), ('process_no_prefix', 'K1'),
                           ('process_no_prefix', 'OBX'), ('process_no_next', '9')):
            self.assertFalse(self.put(key, value)['success'], (key, value))
        self.assertFalse(self.put('price_margin_percent', '5', self.store_b)['success'])

    def test_process_numbers_follow_the_prefix(self):
        self.assertRegex(generate_process_no(self.store()), r'^P\d{10}$')
        self.assertTrue(self.put('process_no_prefix', 'kp')['success'])
        self.assertEqual([generate_process_no(self.store()) for _ in range(2)], ['KP000001', 'KP000002'])
        StoreConfiguration.objects.get_or_create(store=self.store_b)
        self.user.is_superuser = True
        self.user.save()
        self.assertFalse(self.put('process_no_prefix', 'KP', self.store_b)['success'])
        self.assertTrue(self.put('process_no_prefix', '')['success'])
        self.assertTrue(generate_process_no(self.store()).startswith('P'))

    def test_card_and_transfer_need_a_customer_when_not_switched_off(self):
        def sell(kind, paid='10'):
            number = self.client.post(reverse('process:add-process'), {
                'product_id': self.ring.pk, 'operationType': 'SALE', 'unit_price': '10', 'piece': 1,
                'sale_price_hs': '0'}).json()['process_no']
            return self.client.post(reverse('process:complete-process'), {
                'process_no': number, 'paymentType': 'CASH', 'cash_status': '1', 'is_manual_payment': 'true',
                f'manual_{kind}': paid, 'bank_account_cash': self.cash.pk, 'bank_account_card': self.cash.pk, 'bank_account_transfer': self.cash.pk}).json()
        self.assertIn('Eksik kalan', sell('cash', '4').get('error_msg') or '')
        for kind, key in (('card', 'enforce_card_payment_customer'), ('transfer', 'enforce_transfer_payment_customer')):
            self.assertIn('müşteri seçin', sell(kind).get('error_msg') or '')
            self.put(key, 'false')
            self.assertNotIn('müşteri', sell(kind).get('error_msg') or '')
        self.assertTrue(sell('cash').get('result'))
