"""Kâr motoru: maliyet, alış ve satış kârı, iade, iptal, transfer, dönem özeti ve dağılım."""
import json
from decimal import Decimal as D
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone, translation
from django.utils.translation import gettext

from apps.banking.models import BankAccount, IncomeExpenseLedger
from apps.customers.models import Customers
from apps.definitions.categories.models import Categories
from apps.gold_purchases.models import GoldPurchases
from apps.process import profit_engine as engine
from apps.process import wholesale_engine as wholesale
from apps.process.models import Process, WholesaleReceipt
from apps.products.models import Products
from apps.stock_management.models import StockLedger, StockSnapshot
from apps.stock_management.services.stock_service import StockService
from apps.store_transfers.models import StoreTransfer, StoreTransferItem
from apps.store_transfers.services import StoreTransferService, TransferError
from apps.stores.testing import TwoStoreTestCase
from apps.suppliers.models import Suppliers


@override_settings(VAT_RATE=D('0.19'))
class ProfitTestCase(TwoStoreTestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.ziynet = Categories.objects.create(name='Ziynet')
        cls.gold = Categories.objects.create(name='Altın')
        Products.objects.create(name='Has Altın 24 Ayar', buy_price_eur=100, sale_price_eur=100)
        cls.coin = Products.objects.create(
            name='Coin', store=cls.store_a, category=cls.ziynet, gram=2, product_mileage=900, buy_price_hs=D('1.6'),
            sale_price_hs=D('1.7'), is_gram_bullion=False, is_vat_exempt=True)
        cls.ring = Products.objects.create(
            name='Ring', store=cls.store_a, category=cls.gold, gram=10, product_mileage=585, barcode='R1',
            buy_price_hs=6, buy_price_eur=600, is_gram_bullion=False)
        GoldPurchases.objects.create(product=cls.ring, store=cls.store_a, is_status=True, created_by=cls.user)
        StockService.record_entry(
            product=cls.ring, store=cls.store_a, quantity_gram=D(10), quantity_pieces=1, reason='PURCHASE',
            ref_type='gold_purchase', ref_id='R1', unit_cost_hs=D('0.6'), unit_cost_eur=D(60))
        cls.customer = Customers.objects.create(first_name='A', last_name='B')
        cls.customer.store.add(cls.store_a)
        cls.cash = BankAccount.objects.create(store=cls.store_a, name='Kasa', account_type='CASH', currency='EUR')

    def deal(self, product, operation, price, piece=1, has='0', **line):
        added = self.client.post(reverse('process:add-process'), {
            'product_id': product.pk, 'operationType': operation, 'unit_price': price, 'piece': piece,
            'sale_price_hs': has, 'customer_id': self.customer.pk, **line}).json()
        self.assertTrue(added.get('result'), added)
        done = self.client.post(reverse('process:complete-process'), {
            'process_no': added['process_no'], 'customer_id': self.customer.pk, 'paymentType': 'CASH',
            'cash_status': '1' if operation == 'SALE' else '0', 'bank_account_cash': self.cash.pk}).json()
        self.assertTrue(done.get('result'), done)
        return Process.objects.get(process_no=added['process_no'], product=product)

    def stock(self, product):
        return StockSnapshot.objects.get(product=product, store=self.store_a)

    def cancel(self, process):
        done = self.client.post(reverse('process:cancel_group'), {'process_no': process.process_no}).json()
        self.assertTrue(done.get('result'), done)


class RetailProfitTests(ProfitTestCase):
    def test_barcoded_piece_costs_its_whole_weight(self):
        sale = self.deal(self.ring, 'SALE', '700', has='7')
        self.assertEqual((sale.amount, sale.vat_amount), (D(833), D(133)))
        self.assertEqual((sale.cost_amount_eur, sale.cost_amount_hs), (D(600), D(6)))
        # KDV zaten cironun dışında; net kârdan ikinci kez düşülmez.
        self.assertEqual((sale.gross_profit, sale.net_profit, sale.gross_profit_hs), (D(100), D(100), D(1)))
        self.assertEqual((self.stock(self.ring).stock_pieces, self.stock(self.ring).stock_gram), (0, 0))
        self.cancel(sale)
        self.assertEqual((self.stock(self.ring).stock_pieces, self.stock(self.ring).stock_gram), (1, 10))

    def test_bought_back_piece_costs_what_was_paid(self):
        self.deal(self.ring, 'SALE', '700', has='7')
        bought = self.deal(self.ring, 'PURCHASE', '500', has='5')
        self.assertIsNone(bought.purchase_profit_eur)
        self.ring.refresh_from_db()
        self.assertEqual((self.ring.buy_price_hs, self.ring.buy_price_eur), (D(5), D(500)))
        sale = self.deal(self.ring, 'SALE', '700', has='7')
        self.assertEqual((sale.cost_amount_eur, sale.gross_profit), (D(500), D(200)))

    def test_purchase_and_sale_profit_add_up(self):
        bought = self.deal(self.coin, 'PURCHASE', '150', piece=2, has='1.5')
        self.assertEqual((bought.reference_buy_eur, bought.purchase_profit_eur), (D(320), D(20)))
        self.coin.refresh_from_db()
        self.assertEqual(self.coin.buy_price_hs, D('1.6'))  # alış kart fiyatını değiştirmez
        first = self.deal(self.coin, 'SALE', '170', has='1.7')
        self.assertEqual((first.gross_profit, first.recognized_profit_eur), (D(20), D(10)))
        second = self.deal(self.coin, 'SALE', '165', has='1.65')
        self.assertEqual((second.gross_profit, second.recognized_profit_eur), (D(15), D(10)))
        self.assertEqual(engine.pending_purchase_profit(self.store_a, self.coin), 0)
        line = engine.summary(self.store_a)
        self.assertEqual((line['purchase_profit'], line['sale_profit'], line['total_profit'], line['gross']),
                         (D(20), D(15), D(35), D(35)))
        self.assertEqual(line['total_profit'], D(170 + 165 - 300))

    def test_paying_above_the_card_price_is_a_purchase_loss(self):
        bought = self.deal(self.coin, 'PURCHASE', '165', has='1.65')
        self.assertEqual(bought.purchase_profit_eur, D(-5))
        sale = self.deal(self.coin, 'SALE', '170', has='1.7')
        self.assertEqual((sale.gross_profit, sale.recognized_profit_eur), (D(5), D(-5)))

    def test_store_price_is_the_reference(self):
        StockSnapshot.objects.create(product=self.coin, store=self.store_a, use_custom_pricing=True,
                                     custom_buy_price_hs=D('1.55'))
        self.assertEqual(self.deal(self.coin, 'PURCHASE', '150', has='1.5').purchase_profit_eur, D(5))

    def test_cancel_puts_the_share_back(self):
        bought = self.deal(self.coin, 'PURCHASE', '150', piece=2, has='1.5')
        self.cancel(self.deal(self.coin, 'SALE', '170', has='1.7'))
        self.assertEqual(engine.pending_purchase_profit(self.store_a, self.coin), D(20))
        self.cancel(bought)
        self.assertEqual(engine.pending_purchase_profit(self.store_a, self.coin), 0)

    def test_return_reverses_the_sale(self):
        for product, price, has, refund in ((self.coin, '170', '1.7', '170'), (self.ring, '700', '7', '833')):
            with self.subTest(product=product.name):
                if product == self.coin:
                    self.deal(product, 'PURCHASE', '150', piece=2, has='1.5')
                before = engine.pending_purchase_profit(self.store_a, product)
                sale = self.deal(product, 'SALE', price, has=has)
                back = self.deal(product, 'RETURN', refund, has=has)
                self.assertEqual((back.gross_profit, back.cost_amount_eur), (-sale.gross_profit, sale.cost_amount_eur))
                self.assertEqual(engine.pending_purchase_profit(self.store_a, product), before)
                again = self.deal(product, 'SALE', price, has=has)
                self.assertEqual((again.cost_amount_eur, again.gross_profit), (sale.cost_amount_eur, sale.gross_profit))

    def test_return_without_a_sale_changes_nothing(self):
        back = self.deal(self.coin, 'RETURN', '170', has='1.7')
        self.assertEqual((back.gross_profit, back.profit_source), (0, engine.Source.UNKNOWN))

    def test_unknown_cost_is_not_guessed(self):
        product = Products.objects.create(name='X', store=self.store_a, category=self.gold, gram=1,
                                          is_gram_bullion=False)
        StockService.record_entry(product=product, store=self.store_a, quantity_pieces=1, reason='INITIAL',
                                  ref_type='initial_stock', ref_id='X')
        sale = self.deal(product, 'SALE', '100', has='1')
        self.assertEqual((sale.gross_profit, sale.cost_amount_eur, sale.profit_source), (0, 0, engine.Source.UNKNOWN))
        line = engine.summary(self.store_a)
        self.assertEqual((line['revenue'], line['gross'], line['unknown'], line['unknown_revenue']),
                         (D(100), 0, 1, D(100)))

    def test_summary_expenses_and_breakdowns(self):
        self.deal(self.coin, 'PURCHASE', '150', piece=2, has='1.5')
        self.deal(self.coin, 'SALE', '170', has='1.7')
        self.deal(self.ring, 'SALE', '700', has='7')
        for kind, amount in (('OTHER_EXPENSE', 30), ('OTHER_INCOME', 5)):
            IncomeExpenseLedger.objects.create(store=self.store_a, entry_type=kind, amount_eur=amount)
        line = engine.summary(self.store_a)
        self.assertEqual((line['revenue'], line['cost'], line['gross'], line['net_profit']),
                         (D(870), D(750), D(120), D(95)))
        for by in engine.GROUPS:
            with self.subTest(by=by):
                groups = engine.breakdown(self.store_a, by)
                self.assertEqual(sum(g['total_profit'] for g in groups), line['total_profit'])
                self.assertEqual(sum(g['gross'] for g in groups), line['gross'])
        self.assertEqual({g['name']: g['gross'] for g in engine.breakdown(self.store_a, 'category')},
                         {'Altın': D(100), 'Ziynet': D(20)})
        self.assertEqual(engine.summary(self.store_b)['sales'], 0)
        self.assertEqual(engine.summary(self.store_a, end=timezone.now() - timezone.timedelta(days=1))['sales'], 0)

    def test_detail_shows_the_split(self):
        bought = self.deal(self.coin, 'PURCHASE', '150', piece=2, has='1.5')
        sale = self.deal(self.coin, 'SALE', '170', has='1.7')
        for process, label, expected in (
                (bought, 'Alış Kârı', {'purchase': 20, 'reference': 320, 'total': None}),
                (sale, 'Satışta Kazanılan Kısmı', {'total': 20, 'purchase': 10, 'sale': 10, 'cost': 150})):
            data = self.client.get(reverse('process:detail-modal-json', args=[process.process_no]))
            profit = json.loads(data.content)['items'][0]['financials']['profit']
            self.assertEqual({key: profit[key] for key in expected}, expected)
            page = self.client.get(reverse('process:detail', args=[process.process_no]))
            with translation.override('de'):
                self.assertContains(page, gettext(label))


class OtherChannelTests(ProfitTestCase):
    def trade(self, direction, **data):
        supplier = Suppliers.objects.get_or_create(store=self.store_a, company_name='S')[0]
        receipt = wholesale.new_receipt(store=self.store_a, user=self.user, supplier=supplier,
                                        kind=WholesaleReceipt.Kind.GOODS)
        wholesale.add_goods(receipt.pk, user=self.user, data={'direction': direction, **data})
        wholesale.complete(receipt.pk, user=self.user)
        return Process.objects.get(process_no=receipt.process_no)

    @mock.patch('apps.process.wholesale_engine.rates', return_value={'HS': {'buy': D(100), 'sell': D(100)}})
    def test_wholesale_in_has(self, _rates):
        bought = self.trade('IN', product_id=self.coin.pk, piece='2', unit_hs='1.5')
        self.assertEqual(bought.purchase_profit_eur, D(20))
        sold = self.trade('OUT', product_id=self.coin.pk, piece='1', unit_hs='1.7')
        self.assertEqual((sold.cost_amount_hs, sold.gross_profit_hs, sold.gross_profit, sold.recognized_profit_eur),
                         (D('1.5'), D('0.2'), D(20), D(10)))
        self.assertEqual(engine.summary(self.store_a)['revenue'], D(170))
        receipt = wholesale.new_receipt(store=self.store_a, user=self.user, supplier=bought.supplier,
                                        kind=WholesaleReceipt.Kind.GOODS)
        wholesale.add_return(receipt.pk, user=self.user, data={'origin_id': bought.pk, 'quantity': '1'})
        wholesale.complete(receipt.pk, user=self.user)
        self.assertEqual(engine.pending_purchase_profit(self.store_a, self.coin), 0)

    def test_fast_sale_separates_vat(self):
        product = Products.objects.create(name='Y', store=self.store_a, category=self.gold, gram=1,
                                          is_gram_bullion=False)
        StockService.record_entry(product=product, store=self.store_a, quantity_pieces=1, reason='INITIAL',
                                  ref_type='initial_stock', ref_id='Y', unit_cost_hs=D('0.8'), unit_cost_eur=D(80))
        done = self.client.post(reverse('process:add-fast-process'), {
            'fast_product_id': product.pk, 'operationType': 'SALE', 'paymentType': 'CASH', 'piece': '1',
            'sale_amount': '119', 'sale_hs': '1', 'buy_amount': '10', 'customer_id': self.customer.pk,
            'bank_account_cash': self.cash.pk, 'bank_account': self.cash.pk})
        self.assertEqual(done.status_code, 200, done.content[:300])
        sale = Process.objects.get(product=product)
        self.assertEqual((sale.amount, sale.vat_amount, sale.cost_amount_eur, sale.gross_profit),
                         (D(119), D(19), D(80), D(20)))

    def test_transfer_carries_the_share(self):
        self.store_b.company = self.store_a.company
        self.store_b.save()
        Products.objects.create(name='Coin', store=self.store_b, category=self.ziynet, gram=2, product_mileage=900,
                                is_gram_bullion=False)
        self.deal(self.coin, 'PURCHASE', '150', piece=2, has='1.5')
        for decision, left in (('reject', D(20)), ('accept', D(10))):
            with self.subTest(decision=decision):
                transfer = StoreTransfer.objects.create(
                    transfer_no=f'T-{decision}', source_store=self.store_a, destination_store=self.store_b)
                item = StoreTransferItem.objects.create(
                    transfer=transfer, item_type='STOCK', product=self.coin, quantity_pieces=1,
                    unit_cost_hs=D('1.5'), unit_cost_eur=D(150))
                StoreTransferService._dispatch_stock_item(item, transfer, self.user)
                self.assertEqual(engine.pending_purchase_profit(self.store_a, self.coin), D(10))
                if decision == 'reject':
                    StoreTransferService._reject_stock_item(item, transfer, self.user, reason='x')
                else:
                    StoreTransferService._accept_stock_item(item, transfer, self.user)
                    moved = item.destination_stock_ledger.product
                    self.assertEqual(engine.pending_purchase_profit(self.store_b, moved), D(10))
                self.assertEqual(engine.pending_purchase_profit(self.store_a, self.coin), left)

    def test_transfer_creates_the_missing_product(self):
        bar = Products.objects.create(name='Bar', store=self.store_a, category=self.gold, gram=5, product_mileage=995,
                                      is_gram_bullion=True)
        for product, pieces, gram, weight in ((self.coin, 2, D(0), D(2)), (bar, 0, D(5), D(0))):
            with self.subTest(product=product.name):
                StockService.record_entry(
                    product=product, store=self.store_a, quantity_pieces=pieces, quantity_gram=gram, reason='PURCHASE',
                    ref_type='test', ref_id='T', unit_cost_hs=D('0.9'), unit_cost_eur=D(90))
                transfer = StoreTransfer.objects.create(
                    transfer_no=f'N-{product.name}', source_store=self.store_a, destination_store=self.store_b)
                item = StoreTransferItem.objects.create(
                    transfer=transfer, item_type='STOCK', product=product, quantity_pieces=pieces, quantity_gram=gram,
                    unit_cost_hs=D('0.9'), unit_cost_eur=D(90))
                StoreTransferService._dispatch_stock_item(item, transfer, self.user)
                StoreTransferService._accept_stock_item(item, transfer, self.user)
                copy = Products.objects.get(name=product.name, store=self.store_b)
                self.assertEqual((copy.gram, copy.is_gram_bullion, copy.is_vat_exempt),
                                 (weight, product.is_gram_bullion, product.is_vat_exempt))
                stock = StockSnapshot.objects.get(product=copy, store=self.store_b)
                self.assertEqual((stock.stock_pieces, stock.stock_gram), (pieces, gram or D(4)))

    def _send(self, product, no, pieces=1):
        transfer = StoreTransfer.objects.create(
            transfer_no=no, source_store=self.store_a, destination_store=self.store_b)
        snap = self.stock(product)
        item = StoreTransferItem.objects.create(
            transfer=transfer, item_type='STOCK', product=product, quantity_pieces=pieces,
            unit_cost_hs=snap.weighted_avg_cost_hs, unit_cost_eur=snap.weighted_avg_cost_eur)
        StoreTransferService._dispatch_stock_item(item, transfer, self.user)
        return item, transfer

    def test_barcoded_piece_moves_and_can_be_sold_there(self):
        item, transfer = self._send(self.ring, 'B1')
        StoreTransferService._reject_stock_item(item, transfer, self.user, reason='x')
        self.assertEqual((self.stock(self.ring).stock_pieces, self.stock(self.ring).stock_gram), (1, 10))
        item, transfer = self._send(self.ring, 'B2')
        StoreTransferService._accept_stock_item(item, transfer, self.user)
        piece = Products.objects.get(barcode='R1', is_deleted=False)
        self.assertEqual((piece.pk, piece.store), (self.ring.pk, self.store_b))
        self.assertEqual(GoldPurchases.objects.get(product=piece).store, self.store_b)
        there = StockSnapshot.objects.get(product=piece, store=self.store_b)
        self.assertEqual((there.stock_pieces, there.stock_gram), (1, 10))
        self.assertEqual((self.stock(piece).stock_pieces, self.stock(piece).stock_gram), (0, 0))
        type(self.user).objects.filter(pk=self.user.pk).update(store=self.store_b)
        self.customer.store.add(self.store_b)
        self.cash = BankAccount.objects.create(store=self.store_b, name='B', account_type='CASH', currency='EUR')
        sale = self.deal(piece, 'SALE', '700', has='7')
        self.assertEqual((sale.store, sale.cost_amount_eur, sale.gross_profit), (self.store_b, D(600), D(100)))

    def test_barcoded_piece_is_refused_when_the_barcode_exists_there(self):
        Products.objects.create(name='Other', store=self.store_b, category=self.gold, barcode='R1', gram=3)
        item, transfer = self._send(self.ring, 'B3')
        with self.assertRaises(TransferError):
            StoreTransferService._accept_stock_item(item, transfer, self.user)
        self.ring.refresh_from_db()
        self.assertEqual(self.ring.store, self.store_a)

    def test_partly_sent_watch_card_stays(self):
        watch = Products.objects.create(name='Uhr', store=self.store_a, category=self.gold, barcode='W1',
                                        material_type='WATCH', is_gram_bullion=False)
        StockService.record_entry(product=watch, store=self.store_a, quantity_pieces=2, reason='PURCHASE',
                                  ref_type='test', ref_id='W', unit_cost_eur=D(100))
        item, transfer = self._send(watch, 'W1')
        with self.assertRaises(TransferError):
            StoreTransferService._accept_stock_item(item, transfer, self.user)
        watch.refresh_from_db()
        self.assertEqual(watch.store, self.store_a)

    def test_repair_command_only_writes_with_fix(self):
        sale = self.deal(self.ring, 'SALE', '700', has='7')
        old = {'cost_amount_eur': 60, 'cost_amount_hs': D('0.6'), 'gross_profit': 640, 'net_profit': D('518.4')}
        Process.objects.filter(pk=sale.pk).update(profit_source='', **old)
        self.assertTrue(StockLedger.objects.filter(ref_id=str(sale.pk), direction='OUT').exists())
        for args, expected in (((), D(640)), (('--fix', '--store', str(self.store_b.pk)), D(640)), (('--fix',), D(100))):
            call_command('recalculate_profit', *args, stdout=StringIO())
            sale.refresh_from_db()
            self.assertEqual(sale.gross_profit, expected)
        self.assertEqual((sale.cost_amount_eur, sale.net_profit), (D(600), D(100)))
