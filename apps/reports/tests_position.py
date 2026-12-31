import io
from datetime import timedelta
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import patch

from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook

from apps.banking.models import IncomeExpenseLedger
from apps.customer_orders.tests import OrderTestCase
from apps.customers.models import CustomerLedger
from apps.process.models import Payment
from apps.products.models import Products
from apps.stock_management.models import StockLedger
from apps.stock_management.services.stock_service import StockService
from apps.store_transfers.services import StoreTransferService
from apps.suppliers.models import SupplierLedger, Suppliers

from .engine import Context
from .parties import assets as proven_assets
from .position import ASSET, DEBT, StorePosition, build_balance
from .screens.assets import DETAILS
from .stock import stock_rows

RATE = SimpleNamespace(buy=D('0.80'), sale=D('0.90'))


class PositionCase(OrderTestCase):
    permission_codes = OrderTestCase.permission_codes + ('DASHBOARD_GENERATE_PROFIT_REPORT',)

    def setUp(self):
        super().setUp()
        # Alış: 1 gr has = 100 EUR, 1 USD = 0,80 EUR
        for target, value in (('apps.banking.exchange_rate_service.get_current_has_rate', D('100')),
                              ('apps.reports.position.compute_store_has_tl', (D('100'), D('102'))),
                              ('apps.banking.exchange_rate_service.get_current_fx_rate', D('0.80')),
                              ('apps.reports.position.get_fx_rates_for_store', {'USD': RATE})):
            patcher = patch(target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def position(self, store=None):
        return StorePosition(store or self.store_a, self.user)

    def lines(self, store=None):
        return {(line.side, line.key): line for line in self.position(store).lines}

    def payment(self, account, amount, **fields):
        return Payment.objects.create(bank_account=account, amount=D(amount), date=timezone.now(),
                                      payment_type='CASH', **fields)

    def gold(self, name, gram, unit_cost_hs, store=None, **fields):
        product = Products.objects.create(name=name, store=store or self.store_a, material_type='GOLD', **fields)
        StockService.record_entry(
            product=product, store=store or self.store_a, quantity_gram=D(gram), quantity_pieces=1,
            reason=StockLedger.Reason.PURCHASE, ref_type='test', ref_id=str(product.pk),
            **({'unit_cost_hs': D(unit_cost_hs)} if unit_cost_hs else {}))
        return product

    def customer_debt(self, amount, store=None):
        CustomerLedger.objects.create(customer=self.customer, store=store or self.store_a, transaction_type='DEBT',
                                      amount_eur=D(amount), amount_hs=D(amount) / 100, is_approved=True,
                                      created_by=self.user)


class StorePositionTests(PositionCase):
    def test_net_is_assets_minus_debts_in_both_units(self):
        self.payment(self.eur, '1000')
        self.payment(self.usd, '80', currency_amount=D('100'))
        self.gold('Ring', '10', '0.600', barcode='B1', product_mileage=D('585'))
        self.customer_debt('300')
        supplier = Suppliers.objects.create(company_name='Gold GmbH', store=self.store_a)
        SupplierLedger.objects.create(supplier=supplier, transaction_type='ENTRY', amount_value=D('2'), currency='HS',
                                      process_no='P')
        lines = self.lines()
        self.assertEqual((lines[ASSET, 'cash_USD'].amount, lines[ASSET, 'cash_USD'].value), (D('100'), D('80')))
        self.assertEqual((lines[ASSET, 'barcode'].has, lines[ASSET, 'barcode'].value), (D('6'), D('600')))
        self.assertEqual((lines[DEBT, 'suppliers_HS'].has, lines[DEBT, 'suppliers_HS'].value), (D('2'), D('200')))
        net = build_balance([self.position()]).net
        self.assertEqual((net.value, net.has, net.missing), (D('1780'), D('17.8'), 0))

    def test_same_net_as_the_assets_report(self):
        self.payment(self.eur, '1000')
        self.gold('Ring', '10', '0.600', barcode='B1')
        self.customer_debt('300')
        today = timezone.localdate()
        cards = [card.value for card in proven_assets(Context(self.store_a, self.user, today, today)).cards]
        self.assertIn(build_balance([self.position()]).net.value, cards)

    def test_unknown_cost_is_not_zero(self):
        self.gold('Ohne', '5', None, barcode='B2')
        line = self.lines()[ASSET, 'barcode']
        self.assertEqual((line.value, line.has, line.missing), (None, None, 1))
        self.assertEqual(build_balance([self.position()]).net.missing, 1)

    def test_classes_and_labour(self):
        self.gold('Ring', '10', '0.600', barcode='B1', product_mileage=D('585'))
        self.gold('Alt', '4', '0.500', is_scrap=True, product_mileage=D('585'))
        rows = {row['key']: row for row in self.position().classes}
        self.assertEqual(set(rows), {'barcode', 'scrap'})
        self.assertEqual((rows['barcode']['metal'], rows['barcode']['labor']), (D('5.85'), D('0.15')))
        # Milyeminin altında alınmış hurdada işçilik yoktur
        self.assertEqual((rows['scrap']['metal'], rows['scrap']['labor']), (D('2'), 0))

    def test_deposit_is_cash_and_debt_until_delivery(self):
        product = self.make_product(pieces=3)
        order = self.order(self.line(product=str(product.pk), quantity='2'), deposit=(self.eur, '150'))
        lines = self.lines()
        self.assertEqual((lines[ASSET, 'cash_EUR'].value, lines[DEBT, 'orders_EUR'].value), (D('150'), D('150')))
        self.deliver(order, {'item': order.items.get(), 'quantity': '1'})
        self.assertEqual(self.lines()[DEBT, 'orders_EUR'].value, D('50'))

    def test_money_on_the_way_stays_with_the_sender(self):
        self.store_b.company = self.store_a.company
        self.store_b.save()
        self.order(deposit=(self.eur, '100'))
        target = self.make_cashbox('EUR', self.store_b)
        transfer = StoreTransferService.create_draft(
            source_store=self.store_a, destination_store=self.store_b, items_payload=[{
                'currency': 'EUR', 'amount': '40', 'amount_eur': '40', 'source_bank_account_id': self.eur.pk}])
        StoreTransferService.dispatch_transfer(transfer)
        self.assertEqual(self.lines()[ASSET, 'cash_EUR'].value, D('100'))
        self.assertEqual(self.lines(self.store_b), {})
        self.assertEqual(target.get_balance(), 0)


class PastBalanceTests(PositionCase):
    """Geçmiş bir günün bilançosu o günün sonuna kadarki kayıtlardan kurulur."""

    def setUp(self):
        super().setUp()
        self.payment(self.eur, '1000')
        self.ring = self.gold('Ring', '10', '0.600', barcode='B1')
        self.customer_debt('300')
        old = timezone.now() - timedelta(days=5)
        Payment.objects.update(date=old)
        StockLedger.objects.update(created_on=old, hs_rate_eur=D('90'))
        CustomerLedger.objects.update(created_on=old)
        self.day = timezone.localdate() - timedelta(days=3)

    def past(self, day=None):
        return StorePosition(self.store_a, self.user, day or self.day)

    def test_later_records_do_not_count(self):
        StockService.record_entry(
            product=self.ring, store=self.store_a, quantity_gram=D('10'), quantity_pieces=1, unit_cost_hs=D('0.800'),
            reason=StockLedger.Reason.PURCHASE, ref_type='test', ref_id='x')
        self.payment(self.eur, '500')
        self.customer_debt('50')
        lines = {(line.side, line.key): line for line in self.past().lines}
        self.assertEqual((lines[ASSET, 'barcode'].has, lines[ASSET, 'barcode'].value), (D('6'), D('540')))  # o günün kuru
        self.assertEqual((lines[ASSET, 'cash_EUR'].value, lines[ASSET, 'customers'].value), (D('1000'), D('300')))
        self.assertEqual(self.lines()[ASSET, 'barcode'].has, D('14'))
        self.assertEqual(self.past(timezone.localdate() - timedelta(days=9)).lines, [])

    def test_replayed_stock_equals_the_live_stock(self):
        """Defter bugüne kadar yürütülünce canlı stokla aynı miktar ve maliyet çıkar."""
        StockService.record_exit(product=self.ring, store=self.store_a, quantity_gram=D('4'), quantity_pieces=0,
                                 reason=StockLedger.Reason.SALE, ref_type='test', ref_id='s')
        StockService.record_entry(
            product=self.ring, store=self.store_a, quantity_gram=D('3'), quantity_pieces=1, unit_cost_hs=D('0.7'),
            unit_cost_eur=D('70'), reason=StockLedger.Reason.PURCHASE, ref_type='test', ref_id='y')
        keys = ('product', 'piece', 'gram', 'has', 'cost')
        replayed = stock_rows(self.store_a, timezone.now() + timedelta(minutes=1))
        self.assertEqual([[row[key] for key in keys] for row in replayed],
                         [[row[key] for key in keys] for row in stock_rows(self.store_a)])

    def test_screen(self):
        url = reverse('reports:balance_data')
        body = self.client.get(url, {'day': self.day.isoformat()}).json()
        self.assertIn('1.', body['net']['value']['text'])
        self.assertTrue(body['past'] and body['past_note'])
        self.assertEqual(self.client.get(url).json()['past'], '')
        for day in ('x', '2026-99-99', (timezone.localdate() + timedelta(days=1)).isoformat()):
            self.assertEqual(self.client.get(url, {'day': day}).status_code, 400)


class ScreenTests(PositionCase):
    def get(self, name, *args, expected=200, **query):
        response = self.client.get(reverse(f'reports:{name}', args=args), query)
        self.assertEqual(response.status_code, expected, response.content[:300])
        return response

    def test_every_detail_opens_and_downloads(self):
        self.payment(self.eur, '1000')
        self.gold('<b>Ring</b>', '10', '0.600', barcode='B1', product_mileage=D('585'))
        self.customer_debt('300')
        self.order(deposit=(self.eur, '100'))
        self.assertContains(self.get('assets'), 'data-detail="stock"')
        for slug in DETAILS:
            with self.subTest(slug):
                self.assertEqual(set(self.get('assets_detail', slug).json()),
                                 {'title', 'store', 'made', 'cards', 'tables', 'notes'})
        self.assertTrue(self.get('assets_file', 'general', 'pdf').content.startswith(b'%PDF'))
        book = load_workbook(io.BytesIO(self.get('assets_file', 'stock', 'xlsx').content))
        self.assertIn('<b>Ring</b>', [cell.value for sheet in book for row in sheet for cell in row])
        self.get('assets_detail', 'unknown', expected=404)
        self.get('assets_file', 'stock', 'csv', expected=404)

    def test_foreign_store_is_never_shown(self):
        self.payment(self.make_cashbox('EUR', self.store_b), '777')
        store = str(self.store_b.pk)
        self.assertEqual(self.get('assets', store=store).context['shown'], self.store_a)
        self.assertEqual(self.get('assets_detail', 'cash', store=store).json()['store'], self.store_a.title)
        for scope in ('store', 'all'):
            data = self.get('balance_data', scope=scope, store=store).json()
            self.assertEqual((data['count'], data['asset_groups']), (1, []))

    def test_pages_need_the_report_permission(self):
        with patch('apps.reports.pages.can_open_page', return_value=False):
            for name, args in (('assets', ()), ('assets_detail', ('stock',)), ('assets_file', ('stock', 'pdf')),
                               ('balance', ()), ('balance_data', ())):
                with self.subTest(name):
                    self.assertIn(self.client.get(reverse(f'reports:{name}', args=args)).status_code, (302, 403))

    def test_all_stores_add_up(self):
        self.payment(self.eur, '1000')
        self.payment(self.make_cashbox('EUR', self.store_b), '500')
        with patch('apps.reports.screens.balance.stores_of', return_value=[self.store_a, self.store_b]):
            data = self.get('balance_data', scope='all').json()
        self.assertEqual((data['count'], len(data['stores'])), (2, 2))
        self.assertEqual((data['net']['value']['text'], data['net']['has']['text']), ('1.500,00 €', '15,000'))

    def test_expenses_of_the_period(self):
        def spend(amount, **fields):
            IncomeExpenseLedger.objects.create(store=self.store_a, entry_type='OTHER_EXPENSE', amount_eur=D(amount),
                                               **{'amount_hs': D('0'), **fields})
        spend('200', amount_hs=D('2'))
        spend('50')
        spend('999', is_reversed=True)
        today = timezone.localdate().isoformat()
        spent = self.get('balance_data', exp_from=today, exp_to=today).json()['expenses']
        self.assertEqual((spent['count'], spent['amount']['text'], spent['has']['text']), (2, '250,00 €', '2,000'))
        self.assertEqual(len(spent['notes']), 1)
        self.get('balance_data', exp_from='2026-05-31', exp_to='2026-05-01', expected=400)
