"""Sarrafiye ve döviz: hazır ürünler, mağazaya özel kur/fiyat/sıra/gizleme, perakende alış satış."""
import json
from decimal import Decimal
from inspect import unwrap
from unittest import mock

from django.http import HttpResponse
from django.test import RequestFactory, override_settings
from django.urls import reverse

from apps.banking.models import BankAccount
from apps.banking.services import FXBalanceReader
from apps.customers.models import Customers
from apps.dashboard.views import generate_profit_report
from apps.process.models import Process
from apps.products.fx_rates import ECB, MANUAL, FxRate, get_fx_average_costs, get_fx_rate
from apps.products.models import Categories, Products, StoreProductSetting
from apps.stock_management.models import CostAdjustment, StockSnapshot
from apps.stock_management.services.stock_service import StockService
from apps.stores.testing import TwoStoreTestCase

HAS = Decimal('100')


@override_settings(VAT_RATE=Decimal('0.19'))
class StoreProductTests(TwoStoreTestCase):
    permission_codes = ('PRODUCTS_PRODUCT_ADD', 'PRODUCTS_GET_ALL')

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        # Hazır ürünler taşıma dosyasındaki aynı işlevle eklenir.
        from importlib import import_module
        from django.apps import apps as registry
        for name in ('Ziynet', 'Döviz'):
            Categories.objects.get_or_create(name=name)
        import_module('apps.products.migrations.0004_seed_ziynet_and_currencies').seed(registry, None)
        Products.objects.create(name='Has Altın 24 Ayar', buy_price_eur=HAS, sale_price_eur=HAS)
        cls.coin = Products.objects.get(name='Yeni Çeyrek')
        cls.bar = Products.objects.get(name='Gram Altın')
        cls.lira = Products.objects.get(name='TRYEUR')
        cls.dollar = Products.objects.get(name='USDEUR')
        cls.customer = Customers.objects.create(first_name='A', last_name='B')
        cls.customer.store.add(cls.store_a)
        cls.cash = BankAccount.objects.create(
            store=cls.store_a, name='Kasa', account_type='CASH', currency='EUR')
        cls.fx = BankAccount.objects.create(
            store=cls.store_a, name='Döviz', account_type='CASH', currency='FX')

    def _rates(self, **rates):
        return self.client.post(reverse('products:save_fx_rates'), {'rates': json.dumps(
            {str(getattr(self, name).pk): pair for name, pair in rates.items()})})

    def _deal(self, product, operation, unit_price, **line):
        data = {'product_id': product.pk, 'operationType': operation, 'unit_price': unit_price,
                'sale_price_hs': '0', 'customer_id': self.customer.pk, **line}
        added = self.client.post(reverse('process:add-process'), data).json()
        self.assertTrue(added.get('result'), added)
        done = self.client.post(reverse('process:complete-process'), {
            'process_no': added['process_no'], 'customer_id': self.customer.pk, 'paymentType': 'CASH',
            'cash_status': '1' if operation == 'SALE' else '0', 'bank_account_cash': self.cash.pk}).json()
        self.assertTrue(done.get('result'), done)
        return Process.objects.get(process_no=added['process_no'], product=product)

    def _table(self, category, **params):
        response = self.client.get(reverse('products:get_all'), {'category': category, 'length': 500, **params},
                                   headers={'x-requested-with': 'XMLHttpRequest'})
        return {row['name']: row for row in response.json()['data']}

    # ── kurlar ──
    def test_manual_rate_is_per_store_and_can_be_cleared(self):
        with mock.patch('apps.products.fx_rates.get_ecb_fx_rate',
                        return_value=FxRate(Decimal('0.9'), Decimal('0.9'), ECB)):
            self.assertEqual(self._rates(lira={'buy': '0,0195', 'sale': '0.020125'}).status_code, 200)
            rate = get_fx_rate(self.store_a, 'TRY')
            self.assertEqual((rate.buy, rate.sale, rate.source), (Decimal('0.0195'), Decimal('0.020125'), MANUAL))
            self.assertEqual(get_fx_rate(self.store_b, 'TRY').source, ECB)
            self.assertEqual(self._table('Döviz')['TRYEUR']['sale_price_eur'], 0.020125)
            self.assertEqual(self._rates(lira=None).status_code, 200)
            self.assertEqual(get_fx_rate(self.store_a, 'TRY').source, ECB)

    def test_invalid_rates_change_nothing(self):
        for pair in ({'buy': '0', 'sale': '1'}, {'buy': '1', 'sale': '0.9'}, {'buy': 'NaN', 'sale': '1'}, {}, 'x'):
            with self.subTest(pair=pair):
                self.assertEqual(self._rates(dollar={'buy': '1', 'sale': '1'}, lira=pair).status_code, 400)
        self.assertEqual(self._rates(coin={'buy': '1', 'sale': '1'}).status_code, 404)
        self.assertFalse(StoreProductSetting.objects.exists())

    def test_other_stores_own_currency_product_is_not_used(self):
        Products.objects.create(name='USDEUR', store=self.store_b, category=self.dollar.category,
                                is_currency=True, buy_price_eur=5, sale_price_eur=5)
        with mock.patch('apps.products.fx_rates.get_ecb_fx_rate', return_value=None):
            self.assertIsNone(get_fx_rate(self.store_a, 'USD'))
            self.assertEqual(get_fx_rate(self.store_b, 'USD').sale, 5)

    # ── liste ──
    def test_visibility_and_order_are_per_store(self):
        url = reverse('products:toggle_visibility', args=[self.coin.pk])
        self.assertEqual(self.client.post(url, {'hidden': '1'}).status_code, 200)
        self.assertNotIn('Yeni Çeyrek', self._table('Ziynet'))
        self.assertTrue(self._table('Ziynet', hidden='1')['Yeni Çeyrek']['is_hidden'])
        foreign = Products.objects.create(name='B', store=self.store_b, category=self.coin.category)
        self.assertEqual(self.client.post(
            reverse('products:toggle_visibility', args=[foreign.pk]), {'hidden': '1'}).status_code, 404)
        self.client.post(url, {'hidden': '0'})
        order = self.coin.display_order
        self.client.post(reverse('products:reorder'), data=json.dumps(
            [{'product_id': str(self.coin.pk), 'display_order': 99},
                       {'product_id': str(foreign.pk), 'display_order': 1}]), content_type='application/json')
        self.coin.refresh_from_db()
        self.assertEqual(self.coin.display_order, order)
        self.assertEqual(self._table('Ziynet')['Yeni Çeyrek']['display_order'], 99)
        self.assertEqual(StoreProductSetting.objects.get().store, self.store_a)

    def test_retail_list_has_prices(self):
        self._rates(dollar={'buy': '0.85', 'sale': '0.87'})
        response = self.client.get(reverse('categories:get-categories'))
        rows = {p['name']: p for c in response.json()['data'] for p in c['products']}
        self.assertAlmostEqual(
            float(rows['Yeni Çeyrek']['sale_price_eur']), float(self.coin.sale_price_hs * HAS), places=2)
        self.assertAlmostEqual(float(rows['USDEUR']['buy_price_eur']), 0.85)

    def test_only_own_product_is_editable(self):
        own = Products.objects.create(
            name='Eigen', store=self.store_a, category=self.coin.category, gram=2,
            product_mileage=900, is_gram_bullion=False)
        data = {'name': 'Neu', 'gram': '2', 'product_mileage': '900', 'buy_price_hs': '1,7', 'sale_price_hs': '1.8'}
        self.assertEqual(self.client.post(
            reverse('products:update_custom', args=[self.coin.pk]), data).status_code, 404)
        url = reverse('products:update_custom', args=[own.pk])
        self.assertEqual(self.client.post(url, data).status_code, 200)
        own.refresh_from_db()
        self.assertEqual((own.name, own.buy_price_hs), ('Neu', Decimal('1.700')))
        StockService.record_entry(product=own, store=self.store_a, quantity_pieces=1, user=self.user,
                                  reason='ADJUSTMENT', ref_type='MANUAL', ref_id='T1')
        self.assertEqual(self.client.post(url, {**data, 'gram': '3'}).status_code, 400)

    # ── perakende ──
    def test_coin_purchase_and_sale(self):
        self._deal(self.coin, 'PURCHASE', '160', piece=2, sale_price_hs='1.6')
        snap = StockSnapshot.objects.get(product=self.coin, store=self.store_a)
        self.assertEqual((snap.stock_pieces, snap.stock_gram), (2, Decimal('3.5')))
        # Stok değeri = gram × gram başına maliyet = ödenen has
        self.assertAlmostEqual(snap.stock_gram * snap.weighted_avg_cost_hs, Decimal('3.2'), places=2)
        self.assertAlmostEqual(self._table('Ziynet')['Yeni Çeyrek']['avg_cost'], 1.6, places=2)
        self.coin.refresh_from_db()
        self.assertEqual(self.coin.buy_price_eur or 0, 0)  # ortak ürünün fiyatı değişmez

        sale = self._deal(self.coin, 'SALE', '170', piece=1, sale_price_hs='1.7')
        self.assertEqual((sale.amount, sale.vat_amount), (Decimal('170'), 0))
        self.assertAlmostEqual(sale.gross_profit, Decimal('10'), delta=Decimal('0.05'))
        self.assertEqual(sale.net_profit, sale.gross_profit)
        snap.refresh_from_db()
        self.assertEqual((snap.stock_pieces, snap.stock_gram), (1, Decimal('1.75')))
        # Kâr raporu maliyeti adet başına okur: 1,700 - 1,600 = 0,100 has
        request = RequestFactory().get('/', {'report_type': 'ziynet', 'type': 'ziynet', 'period': 'daily'})
        request.user = self.user
        with mock.patch('apps.dashboard.views.render', return_value=HttpResponse()) as render:
            unwrap(generate_profit_report)(request)
        row = render.call_args.args[2]['rows'][0]
        self.assertIn('0,100', [str(value) for value in row.values()], row)
        response = self.client.post(reverse('process:cancel_group'), {'process_no': sale.process_no})
        self.assertTrue(response.json().get('result'), response.content[:300])
        snap.refresh_from_db()
        self.assertEqual((snap.stock_pieces, snap.stock_gram), (2, Decimal('3.5')))

    def test_fast_sale_uses_cost_per_piece(self):
        self._deal(self.coin, 'PURCHASE', '160', piece=2, sale_price_hs='1.6')
        # Alış maliyeti gönderilmez: stoktaki ortalama maliyet adet başına okunmalı.
        done = self.client.post(reverse('process:add-fast-process'), {
            'fast_product_id': self.coin.pk, 'operationType': 'SALE', 'paymentType': 'CASH', 'piece': '1',
            'sale_amount': '170', 'sale_hs': '1.7', 'buy_amount': '0', 'customer_id': self.customer.pk,
            'bank_account_cash': self.cash.pk, 'bank_account': self.cash.pk})
        self.assertEqual(done.status_code, 200, done.content[:300])
        sale = Process.objects.get(product=self.coin, transaction_type='SALE')
        self.assertAlmostEqual(sale.cost_amount_eur, Decimal('160'), delta=Decimal('0.1'))
        self.assertAlmostEqual(sale.gross_profit, Decimal('10'), delta=Decimal('0.1'))
        self.assertEqual(sale.net_profit, sale.gross_profit)

    def test_waiting_coin_purchase_gets_cost_when_completed(self):
        waiting = Process.objects.create(
            process_no='W1', product=self.coin, store=self.store_a, employee=self.user, is_status='COMPLETED',
            transaction_type='PURCHASE', piece=2, gram=0, amount=320,
            price_hs=Decimal('3.2'), waiting_stock=True)
        done = self.client.post(reverse('process:fulfill-waiting-stock'), {'process_ids': [str(waiting.pk)]},
                                content_type='application/json').json()
        self.assertTrue(done['result'], done)
        snap = StockSnapshot.objects.get(product=self.coin, store=self.store_a)
        self.assertEqual((snap.stock_pieces, snap.stock_gram), (2, Decimal('3.5')))
        self.assertAlmostEqual(snap.stock_gram * snap.weighted_avg_cost_hs, Decimal('3.2'), places=2)

    # ── maliyet düzeltme ──
    def _fix(self, product, cost, **data):
        return self.client.post(reverse('products:cost', args=[product.pk]),
                                {'unit_cost': cost, 'reason': 'WRONG_PURCHASE', **data})

    def _undo(self, product, row_id):
        return self.client.post(reverse('products:reverse_cost', args=[product.pk, row_id]))

    def test_coin_cost_is_corrected_and_undone(self):
        self._deal(self.coin, 'PURCHASE', '160', piece=2, sale_price_hs='1.6')
        before = StockSnapshot.objects.get(product=self.coin, store=self.store_a)
        done = self._fix(self.coin, '1,5', note='Fatura')
        self.assertEqual(done.status_code, 200, done.content)
        data = done.json()
        self.assertEqual((data['unit_cost'], data['quantity']), (1.5, 2))
        snap = StockSnapshot.objects.get(pk=before.pk)
        self.assertEqual((snap.stock_pieces, snap.stock_gram), (before.stock_pieces, before.stock_gram))
        sale = self._deal(self.coin, 'SALE', '170', piece=1, sale_price_hs='1.7')
        self.assertAlmostEqual(sale.gross_profit, Decimal('20'), delta=Decimal('0.1'))  # maliyet 150 €

        row = data['items'][0]
        self.assertTrue(row['can_reverse'])
        undone = self._undo(self.coin, row['id'])
        self.assertEqual(undone.status_code, 200, undone.content)
        self.assertEqual(undone.json()['unit_cost'], 1.6)
        snap.refresh_from_db()
        self.assertEqual(snap.weighted_avg_cost_eur, before.weighted_avg_cost_eur)
        sale.refresh_from_db()
        self.assertAlmostEqual(sale.gross_profit, Decimal('20'), delta=Decimal('0.1'))  # geçmiş satış değişmez
        self.assertEqual(self._undo(self.coin, row['id']).status_code, 400)

    def test_undo_is_refused_after_new_purchase(self):
        self._deal(self.coin, 'PURCHASE', '160', piece=2, sale_price_hs='1.6')
        row = self._fix(self.coin, '1.5').json()['items'][0]
        self._deal(self.coin, 'PURCHASE', '170', piece=2, sale_price_hs='1.7')
        self.assertEqual(self._undo(self.coin, row['id']).status_code, 400)
        self.assertAlmostEqual(self._table('Ziynet')['Yeni Çeyrek']['avg_cost'], 1.6, places=2)

    def test_currency_cost_correction_counts_from_its_date(self):
        self._rates(lira={'buy': '0.02', 'sale': '0.021'})
        self._deal(self.lira, 'PURCHASE', '0.02', piece=10000)
        done = self._fix(self.lira, '0.018')
        self.assertEqual(done.status_code, 200, done.content)
        self.assertEqual(get_fx_average_costs(self.store_a)['TRY'], Decimal('0.018'))
        sale = self._deal(self.lira, 'SALE', '0.021', piece=5000)
        self.assertEqual(sale.gross_profit, Decimal('15'))
        self._deal(self.lira, 'PURCHASE', '0.02', piece=5000)
        self.assertEqual(get_fx_average_costs(self.store_a)['TRY'], Decimal('0.019'))
        self.assertEqual(FXBalanceReader.get_balance(self.store_a, 'TRY'), 10000)
        self.assertEqual(self._undo(self.lira, done.json()['items'][0]['id']).status_code, 400)

    def test_invalid_cost_corrections_change_nothing(self):
        self.assertEqual(self._fix(self.coin, '1.5').status_code, 400)  # stok yok
        self._deal(self.coin, 'PURCHASE', '160', piece=2, sale_price_hs='1.6')
        self._rates(lira={'buy': '0.02', 'sale': '0.021'})
        self._deal(self.lira, 'PURCHASE', '0.02', piece=100)
        for product, cost, extra in ((self.coin, '0', {}), (self.coin, '-1', {}), (self.coin, 'NaN', {}),
                                     (self.coin, '150', {}), (self.coin, '1.6', {}), (self.lira, '51.2', {}),
                                     (self.coin, '1.5', {'reason': 'OTHER'}), (self.coin, '1.5', {'reason': 'X'})):
            with self.subTest(cost=cost, extra=extra):
                self.assertEqual(self._fix(product, cost, **extra).status_code, 400)
        foreign = Products.objects.create(name='B', store=self.store_b, category=self.coin.category)
        self.assertEqual(self._fix(foreign, '1').status_code, 404)
        row = CostAdjustment.objects.create(store=self.store_b, product=self.coin, quantity=1,
                                            old_unit_cost=1, new_unit_cost=2, reason='OPENING')
        self.assertEqual(self._undo(self.coin, row.pk).status_code, 404)
        self.assertEqual(self.client.get(reverse('products:cost', args=[self.coin.pk])).json()['items'], [])

    def test_vat_is_added_when_product_is_not_exempt(self):
        own = Products.objects.create(
            name='22K', store=self.store_a, category=self.coin.category, is_gram_bullion=True)
        self._deal(own, 'PURCHASE', '90', gram='10', sale_price_hs='0.9')
        sale = self._deal(own, 'SALE', '100', gram='10', sale_price_hs='1')
        self.assertEqual((sale.amount, sale.vat_amount), (Decimal('1190'), Decimal('190')))

    def test_gram_bar_purchase(self):
        self._deal(self.bar, 'PURCHASE', '99', gram='10', sale_price_hs='0.99')
        snap = StockSnapshot.objects.get(product=self.bar, store=self.store_a)
        self.assertEqual((snap.stock_gram, snap.weighted_avg_cost_eur), (10, 99))

    def test_lira_purchase_and_sale(self):
        bought = self._deal(self.lira, 'PURCHASE', '0.0195', piece=10000, total_price='195')
        self.assertEqual(bought.amount, 195)
        self.assertEqual(FXBalanceReader.get_balance(self.store_a, 'TRY'), 10000)
        self.assertAlmostEqual(get_fx_average_costs(self.store_a)['TRY'], Decimal('0.0195'), places=5)
        sold = self._deal(self.lira, 'SALE', '0.0205', piece=4000, total_price='82')
        self.assertEqual((sold.amount, sold.vat_amount), (82, 0))
        self.assertAlmostEqual(sold.gross_profit, Decimal('4'), delta=Decimal('0.05'))
        self.assertEqual(FXBalanceReader.get_balance(self.store_a, 'TRY'), 6000)
        self.assertFalse(StockSnapshot.objects.filter(product=self.lira).exists())
        self.assertEqual(float(self._table('Döviz')['TRYEUR']['total_stock_pieces']), 6000)
        # Satış iptal edilince döviz kasaya geri döner
        response = self.client.post(reverse('process:cancel_group'), {'process_no': sold.process_no})
        self.assertTrue(response.json().get('result'), response.content[:300])
        self.assertEqual(FXBalanceReader.get_balance(self.store_a, 'TRY'), 10000)

    def test_manual_stock_starts_with_buy_price(self):
        response = self.client.post(reverse('products:update-inventory'), {
            'product_id': self.coin.pk, 'updated_data': json.dumps({'total_stock_pieces': '4'})})
        self.assertEqual(response.status_code, 200, response.content[:300])
        snap = StockSnapshot.objects.get(product=self.coin, store=self.store_a)
        self.assertEqual((snap.stock_pieces, snap.stock_gram), (4, 7))
        self.assertAlmostEqual(snap.weighted_avg_cost_hs * self.coin.gram, self.coin.buy_price_hs, places=2)

    def test_page_opens(self):
        for name in ('products:index', 'transactions-board:retail-index'):
            self.assertEqual(self.client.get(reverse(name)).status_code, 200)
