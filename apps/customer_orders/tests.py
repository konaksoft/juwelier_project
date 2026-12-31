import io
import json
import tempfile
import uuid
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from apps.accounts.models import Users
from apps.banking.models import BankAccount, CashboxLedger
from apps.customer_orders.models import (
    CustomerOrder, CustomerOrderDelivery, CustomerOrderEvent, CustomerOrderItem, CustomerOrderPayment,
    CustomerOrderProcurement,
)
from apps.customers.models import CustomerLedger, Customers
from apps.gold_purchases.models import GoldPurchases
from apps.process.models import Process
from apps.products.models import Products, StoreProductSetting
from apps.roles.models import Permission, RoleDetail, Roles
from apps.stock_management.models import StockLedger, StockSnapshot
from apps.stock_management.services.stock_service import StockService
from apps.stores.testing import TwoStoreTestCase
from apps.suppliers.models import Suppliers

D = Decimal


class OrderTestCase(TwoStoreTestCase):
    def setUp(self):
        super().setUp()
        # 1 USD = 0,80 EUR; 1 gr has = 100 EUR
        for target, value in (
                ('apps.customer_orders.services.get_current_fx_rate', D('0.80')),
                ('apps.customer_orders.views.get_current_fx_rate', D('0.80')),
                ('apps.customers.services.collection.get_current_fx_rate', D('0.80')),
                ('apps.customer_orders.procurement.compute_store_has_tl', (D('98.00'), D('100.00'))),
                ('apps.customer_orders.views.compute_store_has_tl', (D('98.00'), D('100.00'))),
                ('apps.customer_orders.services.compute_store_has_tl', (D('98.00'), D('100.00')))):
            patcher = patch(target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.customer = self.make_customer(self.store_a)
        self.eur = self.make_cashbox('EUR')
        self.usd = self.make_cashbox('USD')

    def make_customer(self, store, **fields):
        customer = Customers.objects.create(**{'first_name': 'Ada', 'last_name': 'Kunde', 'phone': '+4915112345678',
                                               **fields})
        customer.store.add(store)
        return customer

    def make_cashbox(self, currency, store=None):
        return BankAccount.objects.create(store=store or self.store_a, name=f'Kasa {currency}', currency=currency,
                                          account_type='CASH')

    def make_product(self, name='Cumhuriyet', pieces=0, gram=D('0'), cost=D('50'), store=None, gram_weight=None, **fields):
        store = store or self.store_a
        if gram_weight:  # adetle satılan sikke
            fields.update(gram=gram_weight, is_vat_exempt=True)
        product = Products.objects.create(**{'name': name, 'store': store, 'is_gram_bullion': gram > 0, **fields})
        if pieces or gram:
            StockService.record_entry(product=product, store=store, quantity_gram=gram, quantity_pieces=pieces,
                                      reason=StockLedger.Reason.PURCHASE, ref_type='test', ref_id=str(product.pk),
                                      unit_cost_eur=cost)
        return product

    def post(self, name, order=None, expected=200, **data):
        args = [order.pk] if order else []
        response = self.client.post(reverse(f'customer_orders:{name}', args=args), json.dumps(data),
                                    content_type='application/json', headers={'x-requested-with': 'XMLHttpRequest'})
        self.assertEqual(response.status_code, expected, response.content[:500])
        if order:
            order.refresh_from_db()
        return response.json()

    def line(self, **fields):
        return {'name': 'Yüzük', 'quantity': '1', 'unit_price': '100', 'unit': 'PIECE', 'order_type': 'JEWELRY', **fields}

    def order(self, *lines, currency='EUR', deposit=None, **fields):
        body = {'customer': str(self.customer.pk), 'currency': currency, 'items': list(lines) or [self.line()], **fields}
        if deposit:
            body['deposit'] = {'cashbox': str(deposit[0].pk), 'amount': deposit[1]}
        return CustomerOrder.objects.get(pk=self.post('save', **body)['id'])

    def deliver(self, order, *lines, expected=200, **fields):
        items = [{'item': str(line['item'].pk), 'quantity': str(line.get('quantity', '1')),
                  **{k: v for k, v in line.items() if k not in ('item', 'quantity')}} for line in lines]
        return self.post('deliver', order, expected, items=items, **fields)

    def pay(self, cashbox, amount):
        return {'cashbox': str(cashbox.pk), 'amount': str(amount)}

    def amounts(self, order, total, collected, remaining, status):
        self.assertEqual((order.total, order.collected, order.remaining, order.status),
                         (D(total), D(collected), D(remaining), status))


class CoinTests(OrderTestCase):
    def test_coin_cost_is_per_piece_and_vat_free(self):
        coin = self.make_product('Çeyrek', pieces=2, cost=D('175'), gram_weight=D('1.75'))
        order = self.order(self.line(product=str(coin.pk), quantity='1', unit_price='200'), deposit=(self.eur, '200'))
        self.deliver(order, {'item': order.items.get()})
        process = Process.objects.get(transaction_type='SALE')
        self.assertEqual((process.cost_amount_eur, process.gross_profit, process.net_profit),
                         (D('175.00'), D('25.00'), D('25.00')))
        row = self.client.get(reverse('customer_orders:products'), {'q': 'Çeyrek'}).json()['results'][0]
        self.assertFalse(row['vat'])


class CreateTests(OrderTestCase):
    def test_deposit_only_touches_the_cashbox(self):
        product = self.make_product(pieces=3)
        order = self.order(self.line(product=str(product.pk), quantity='2', vat=True), deposit=(self.eur, '50,00'))
        self.amounts(order, '238.00', '50.00', '188.00', 'CREATED')
        self.assertEqual(order.order_no, 'SP0001')
        entry = CashboxLedger.objects.get()
        self.assertEqual((entry.movement_type, entry.amount, entry.currency, entry.amount_eur_equivalent),
                         ('INCOME', D('50.00'), 'EUR', D('50.00')))
        self.assertEqual(self.eur.get_balance(), D('50.00'))
        self.assertFalse(CustomerLedger.objects.exists())
        self.assertFalse(Process.objects.exists())
        self.assertEqual(StockSnapshot.objects.get(product=product).stock_pieces, 3)

    def test_same_request_creates_one_order(self):
        key = str(uuid.uuid4())
        first = self.order(request_key=key, deposit=(self.eur, '10'))
        second = self.order(request_key=key, deposit=(self.eur, '10'))
        self.assertEqual(first.pk, second.pk)
        self.assertEqual(CashboxLedger.objects.count(), 1)

    def test_numbers_are_per_store(self):
        self.order()
        self.assertEqual(self.order().order_no, 'SP0002')
        other = CustomerOrder.objects.create(order_no='SP0001', store=self.store_b,
                                             customer=self.make_customer(self.store_b))
        self.assertNotEqual(other.ledger_ref, CustomerOrder.objects.get(store=self.store_a, order_no='SP0001').ledger_ref)

    def test_dollar_order_with_euro_deposit(self):
        order = self.order(self.line(unit_price='200'), currency='USD', deposit=(self.eur, '80'))
        self.assertEqual(order.fx_rate, D('0.80'))
        self.amounts(order, '200.00', '100.00', '100.00', 'CREATED')
        self.assertEqual(self.eur.get_balance(), D('80.00'))

    def test_euro_order_with_dollar_payment(self):
        order = self.order()
        self.post('collect', order, **self.pay(self.usd, '125'))
        self.amounts(order, '100.00', '100.00', '0.00', 'CREATED')
        entry = CashboxLedger.objects.get()
        self.assertEqual((entry.amount, entry.currency, entry.amount_eur_equivalent, entry.exchange_rate),
                         (D('125.00'), 'USD', D('100.00'), D('0.8000')))

    def test_invalid_input(self):
        def refused(**fields):
            body = {'customer': str(self.customer.pk), 'currency': 'EUR', 'items': [self.line()], **fields}
            self.post('save', expected=400, **body)
        refused(items=[])
        refused(customer='')
        refused(currency='TRY')
        refused(items=[self.line(name=' ')])
        refused(items=[self.line(quantity='0')])
        refused(items=[self.line(quantity='1,5')])
        refused(items=[self.line(quantity='abc')])
        refused(items=[self.line(unit_price='-1')])
        refused(items=[self.line(karat='13')])
        refused(items='x')
        refused(estimated_delivery='31.12.2026')
        refused(deposit=self.pay(self.eur, '100.01'))
        self.assertFalse(CustomerOrder.objects.exists())
        self.assertFalse(CashboxLedger.objects.exists())

    def test_edit_keeps_total_above_collected(self):
        order = self.order(deposit=(self.eur, '60'))
        body = {'id': str(order.pk), 'customer': str(self.customer.pk)}
        self.post('save', expected=400, **body, items=[self.line(unit_price='50')])
        order.refresh_from_db()
        self.assertEqual(order.total, D('100.00'))
        self.post('save', **body, items=[self.line(unit_price='80'), self.line(name='Kolye', unit_price='20')])
        order.refresh_from_db()
        self.amounts(order, '100.00', '60.00', '40.00', 'CREATED')
        self.assertEqual(order.items.count(), 2)
        other = self.make_customer(self.store_a, phone=None)
        self.post('save', expected=400, id=str(order.pk), customer=str(other.pk), items=[self.line()])


class DeliverTests(OrderTestCase):
    def test_full_delivery_sells_and_leaves_stock(self):
        product = self.make_product(pieces=5)
        order = self.order(self.line(product=str(product.pk), quantity='2', vat=True), deposit=(self.eur, '38'))
        item = order.items.get()
        answer = self.deliver(order, {'item': item, 'quantity': 2}, expected=400)
        self.assertEqual(answer['code'], 'SETTLEMENT_REQUIRED')
        self.assertFalse(Process.objects.exists())
        self.assertEqual(StockSnapshot.objects.get(product=product).stock_pieces, 5)
        self.deliver(order, {'item': item, 'quantity': 2}, payment=self.pay(self.eur, 200))
        self.amounts(order, '238.00', '238.00', '0.00', 'DELIVERED')
        process = Process.objects.get()
        self.assertEqual((process.amount, process.vat_amount, process.unit_price, process.piece, process.is_status),
                         (D('238.00'), D('38.00'), D('100.00'), 2, 'COMPLETED'))
        self.assertEqual(process.gross_profit, D('100.00'))
        self.assertEqual(StockSnapshot.objects.get(product=product).stock_pieces, 3)

    def test_partial_deliveries_add_up_to_the_cent(self):
        product = self.make_product(pieces=3)
        order = self.order(self.line(product=str(product.pk), quantity='3', unit_price='33.33', vat=True))
        item = order.items.get()
        for _step in range(2):
            self.deliver(order, {'item': item})
            self.assertEqual(order.status, 'PARTIALLY_DELIVERED')
        self.deliver(order, {'item': item, 'quantity': 2}, expected=400)
        self.deliver(order, {'item': item}, payment=self.pay(self.eur, order.total))
        self.assertEqual(order.status, 'DELIVERED')
        self.assertEqual(sum(Process.objects.values_list('amount', flat=True)), order.total)
        self.assertEqual(sum(Process.objects.values_list('vat_amount', flat=True)), order.items.get().vat_amount)

    def test_remaining_goes_to_customer_ledger(self):
        order = self.order(self.line(unit_price='1000'), currency='USD', deposit=(self.usd, '250'))
        self.deliver(order, {'item': order.items.get()}, to_ledger=True)
        self.assertEqual((order.transferred, order.remaining, order.status), (D('750.00'), D('0'), 'DELIVERED'))
        debt = CustomerLedger.objects.get()
        self.assertEqual((debt.transaction_type, debt.amount_eur, debt.amount_hs), ('DEBT', D('600.00'), D('6.000')))
        self.assertEqual(Process.objects.get().amount, D('800.00'))

    def test_gram_item_with_real_weight(self):
        for adjust, total in ((True, '1050.00'), (False, '1000.00')):
            with self.subTest(adjust=adjust):
                product = self.make_product(name='Bilezik', gram=D('50'))
                order = self.order(self.line(product=str(product.pk), unit='GRAM', quantity='10', unit_price='100',
                                             order_type='BRACELET'))
                item = order.items.get()
                self.deliver(order, {'item': item, 'quantity': '4'})
                self.deliver(order, {'item': item, 'quantity': '6.5', 'final': True, 'adjust_price': adjust}, to_ledger=True)
                self.amounts(order, total, '0', '0', 'DELIVERED')
                self.assertEqual(sum(d.amount for d in item.deliveries.all()), D(total))
                self.assertEqual(StockSnapshot.objects.get(product=product).stock_gram, D('39.5'))

    def test_barcoded_product_is_marked_sold(self):
        product = self.make_product(name='Kolye', pieces=1, barcode='1234567890')
        GoldPurchases.objects.create(product=product, store=self.store_a, is_status=True, created_by=self.user)
        order = self.order(self.line(product=str(product.pk)))
        self.post('save', expected=400, customer=str(self.customer.pk), currency='EUR',
                  items=[self.line(product=str(product.pk), quantity='2')])
        self.deliver(order, {'item': order.items.get()}, to_ledger=True)
        product.refresh_from_db()
        self.assertTrue(product.is_completed)

    def test_no_stock_writes_nothing(self):
        product = self.make_product(pieces=1)
        order = self.order(self.line(product=str(product.pk), quantity='2'))
        answer = self.deliver(order, {'item': order.items.get(), 'quantity': 2}, expected=400, to_ledger=True)
        self.assertEqual(answer['code'], 'INSUFFICIENT_STOCK')
        self.assertFalse(Process.objects.exists() or CustomerLedger.objects.exists()
                         or CustomerOrderDelivery.objects.exists())

    def test_product_can_be_chosen_at_delivery(self):
        order = self.order(self.line(name='Özel yüzük'))
        item = order.items.get()
        gram = self.make_product(name='Hurda', gram=D('5'))
        self.deliver(order, {'item': item, 'product': str(gram.pk)}, expected=400, to_ledger=True)
        product = self.make_product(name='Yüzük 585', pieces=1)
        self.deliver(order, {'item': item, 'product': str(product.pk)}, to_ledger=True)
        self.assertEqual(StockSnapshot.objects.get(product=product).stock_pieces, 0)

    def test_repeated_request_delivers_once(self):
        product = self.make_product(pieces=5)
        order = self.order(self.line(product=str(product.pk), quantity='3'))
        for _step in range(2):
            self.deliver(order, {'item': order.items.get()}, request_key='same')
        self.assertEqual(Process.objects.count(), 1)
        self.assertEqual(order.items.get().delivered_quantity, 1)

    def test_canceling_the_sale_reopens_the_order(self):
        product = self.make_product(pieces=5)
        order = self.order(self.line(product=str(product.pk), quantity='2'), deposit=(self.eur, '200'))
        item = order.items.get()
        self.deliver(order, {'item': item})
        self.deliver(order, {'item': item})
        self.assertEqual(order.status, 'DELIVERED')
        first, second = Process.objects.order_by('date')
        self.assertEqual(self.client.post(reverse('process:delete'), {'ids[]': [str(first.pk)]}).status_code, 400)
        response = self.client.post(reverse('process:cancel_row'), {'row_id': str(second.pk), 'row_type': 'PROC'})
        self.assertTrue(response.json().get('result'), response.content)
        order.refresh_from_db()
        self.amounts(order, '200.00', '200.00', '0.00', 'PARTIALLY_DELIVERED')
        self.assertEqual(StockSnapshot.objects.get(product=product).stock_pieces, 4)
        self.assertEqual(self.eur.get_balance(), D('200.00'))
        self.deliver(order, {'item': item})
        self.assertEqual(order.status, 'DELIVERED')

    def test_canceling_an_early_partial_sale_leaves_it_open(self):
        product = self.make_product(pieces=5)
        order = self.order(self.line(product=str(product.pk), quantity='3'), deposit=(self.eur, '300'))
        item = order.items.get()
        self.deliver(order, {'item': item})
        first = Process.objects.get()
        self.deliver(order, {'item': item, 'quantity': 2})
        self.client.post(reverse('process:cancel_row'), {'row_id': str(first.pk), 'row_type': 'PROC'})
        order.refresh_from_db()
        self.assertEqual((order.status, order.items.get().open_quantity), ('PARTIALLY_DELIVERED', D('1')))


class CancelTests(OrderTestCase):
    def test_refund_goes_back_in_the_received_currency(self):
        order = self.order(deposit=(self.eur, '30'))
        self.post('collect', order, **self.pay(self.usd, '50'))
        self.post('cancel', order, refund=True)
        self.amounts(order, '100.00', '0.00', '0', 'CANCELED')
        self.assertEqual((self.eur.get_balance(), self.usd.get_balance()), (D('0'), D('0')))
        self.assertEqual(CashboxLedger.objects.filter(movement_type='REVERSAL', parent__isnull=False).count(), 2)
        self.post('cancel', order, 400, refund=True)

    def test_deposit_can_stay_and_be_refunded_later(self):
        order = self.order(deposit=(self.eur, '30'))
        self.post('cancel', order, refund=False)
        self.assertEqual((order.collected, order.refundable, self.eur.get_balance()), (D('30'), D('30'), D('30')))
        self.post('refund', order, 400, **self.pay(self.eur, '31'))
        self.post('refund', order, **self.pay(self.eur, '30'))
        self.assertEqual((order.refundable, self.eur.get_balance()), (D('0'), D('0')))
        self.post('collect', order, 400, **self.pay(self.eur, '1'))

    def test_delivered_order_cannot_be_canceled(self):
        order = self.order()
        self.deliver(order, {'item': order.items.get()}, to_ledger=True)
        self.post('cancel', order, 400, refund=False)
        self.assertEqual(order.status, 'DELIVERED')

    def test_ledger_is_reversed_after_the_sale_is_canceled(self):
        order = self.order()
        self.deliver(order, {'item': order.items.get()}, to_ledger=True)
        self.client.post(reverse('process:cancel_row'), {'row_id': str(Process.objects.get().pk), 'row_type': 'PROC'})
        order.refresh_from_db()
        self.assertEqual((order.status, order.transferred), ('READY', D('100.00')))
        self.post('cancel', order, refund=False)
        self.assertEqual(order.transferred, D('0'))
        self.assertEqual(CustomerLedger.objects.filter(transaction_type='REVERSAL').count(), 1)

    def test_canceling_an_item(self):
        order = self.order(self.line(), self.line(name='Kolye', unit_price='50'), deposit=(self.eur, '120'))
        ring, chain = order.items.all()
        self.post('cancel-item', order, item=str(chain.pk))
        self.amounts(order, '100.00', '120.00', '0', 'CREATED')
        self.assertEqual(order.refundable, D('20.00'))
        self.post('refund', order, **self.pay(self.eur, '20'))
        self.amounts(order, '100.00', '100.00', '0', 'CREATED')
        self.post('cancel-item', order, 400, item=str(ring.pk))

    def test_canceling_the_rest_of_a_partial_delivery(self):
        order = self.order(self.line(quantity='4', unit_price='25'), deposit=(self.eur, '100'))
        item = order.items.get()
        self.deliver(order, {'item': item, 'quantity': 1})
        self.post('cancel-item', order, item=str(item.pk))
        self.assertEqual((order.status, order.total, order.refundable), ('DELIVERED', D('25.00'), D('75.00')))

    def test_item_cancel_reduces_the_transferred_debt(self):
        order = self.order(self.line(), self.line(name='Kolye', unit_price='50'))
        ring, chain = order.items.all()
        self.deliver(order, {'item': ring}, to_ledger=True)
        self.assertEqual(order.transferred, D('150.00'))
        self.post('cancel-item', order, item=str(chain.pk))
        self.assertEqual((order.total, order.transferred, order.remaining), (D('100.00'), D('100.00'), D('0')))

    def test_deposit_needs_a_decision(self):
        order = self.order(deposit=(self.eur, '30'))
        self.assertEqual(self.post('cancel', order, 400)['code'], 'DEPOSIT_CHOICE_REQUIRED')
        self.assertEqual((order.status, self.eur.get_balance()), ('CREATED', D('30.00')))
        plain = self.order()
        self.post('cancel', plain)
        self.assertEqual(plain.status, 'CANCELED')

    def test_canceling_everything_undelivered(self):
        order = self.order(self.line(quantity='4', unit_price='25'), self.line(name='Kolye', unit_price='50'),
                           deposit=(self.eur, '120'))
        ring, chain = order.items.all()
        self.post('cancel-remainder', order, 400)
        self.deliver(order, {'item': ring, 'quantity': 1})
        rest = self.client.get(reverse('customer_orders:detail', args=[order.pk])).json()['order']['remainder']
        self.assertEqual((rest['amount'], rest['credit']), ('125.00', '95.00'))
        self.post('cancel-remainder', order)
        ring.refresh_from_db()
        chain.refresh_from_db()
        self.assertEqual((order.status, order.total, order.refundable), ('DELIVERED', D('25.00'), D('95.00')))
        self.assertEqual((ring.status, ring.remainder_canceled, chain.status), ('DELIVERED', True, 'CANCELED'))
        self.assertEqual(self.eur.get_balance(), D('120.00'))
        self.post('cancel-remainder', order, 400)

    def test_canceling_the_remainder_reduces_the_transferred_debt(self):
        order = self.order(self.line(), self.line(name='Kolye', unit_price='50'))
        self.deliver(order, {'item': order.items.first()}, to_ledger=True)
        self.post('cancel-remainder', order)
        self.assertEqual((order.total, order.transferred, order.remaining), (D('100.00'), D('100.00'), D('0')))

    def test_wrong_collection_is_reversed_once(self):
        order = self.order(deposit=(self.eur, '30'))
        payment = order.payments.get()
        self.post('reverse-payment', order, payment=str(payment.pk))
        self.assertEqual((order.collected, self.eur.get_balance()), (D('0'), D('0')))
        self.post('reverse-payment', order, 400, payment=str(payment.pk))


class StatusTests(OrderTestCase):
    def test_supply_and_status(self):
        order = self.order(self.line(), self.line(name='Kolye', ready=True))
        ring = order.items.first()
        self.assertEqual([i.status for i in order.items.all()], ['WAITING_SUPPLY', 'READY'])
        self.post('item-ready', order, item=str(ring.pk), ready=True)
        self.assertEqual(order.status, 'READY')
        self.post('item-ready', order, item=str(ring.pk), ready=False)
        self.assertEqual(order.status, 'PREPARING')
        self.post('status', order, status='READY')
        self.assertFalse(order.items.filter(status='WAITING_SUPPLY').exists())
        self.post('status', order, 400, status='DELIVERED')
        self.assertTrue(CustomerOrderEvent.objects.filter(order=order, action='STATUS').exists())


    def test_status_note_is_kept(self):
        order = self.order()
        self.post('status', order, status='PREPARING', note='Taş bekleniyor')
        self.assertIn('Taş bekleniyor', order.events.get(action='STATUS').detail)


class PageTests(OrderTestCase):
    def get_list(self, **params):
        response = self.client.get(reverse('customer_orders:list'), params)
        self.assertEqual(response.status_code, 200, response.content[:300])
        return response.json()

    def test_pages_open(self):
        order = self.order(self.line(name='<b>Yüzük</b>', karat='14', vat=True), deposit=(self.eur, '10'),
                           notes='gizli not', estimated_delivery='2027-01-15')
        self.assertContains(self.client.get(reverse('customer_orders:index')), 'coTable')
        detail = self.client.get(reverse('customer_orders:detail', args=[order.pk])).json()['order']
        self.assertEqual((detail['remaining'], detail['items'][0]['karat']), ('109.00', 14))
        self.assertTrue(detail['whatsapp'].startswith('https://wa.me/4915112345678?text='))
        receipt = self.client.get(reverse('customer_orders:receipt', args=[order.pk]), {'paper': '58'})
        self.assertContains(receipt, 'SP0001')
        self.assertNotContains(receipt, 'gizli not')
        self.client.logout()
        page = self.client.get(reverse('customer_orders:track', args=[order.public_token]))
        self.assertContains(page, '&lt;b&gt;Yüzük')
        for secret in ('gizli not', '119', '109', 'Kunde', '15112345678'):
            self.assertNotContains(page, secret)
        self.assertEqual(self.client.get(reverse('customer_orders:track', args=['yok'])).status_code, 404)

    def test_quantity_has_no_trailing_zeros(self):
        order = self.order(self.line(unit='GRAM', quantity='12.5'))
        receipt = self.client.get(reverse('customer_orders:receipt', args=[order.pk]))
        self.assertContains(receipt, '12,5 ')
        self.assertNotContains(receipt, '12,500')

    def test_filters_and_totals(self):
        waiting = self.order(deposit=(self.eur, '40'))
        CustomerOrder.objects.filter(pk=waiting.pk).update(estimated_delivery=timezone.localdate() - timedelta(days=1))
        ready = self.order(self.line(name='Kolye', ready=True), currency='USD')
        self.post('status', ready, status='READY')
        canceled = self.order()
        self.post('cancel', canceled, refund=False)
        data = self.get_list(tab='all')
        self.assertEqual(data['counts'], {'all': 3, 'open': 2, 'waiting': 1, 'ready': 1, 'delivered': 0, 'canceled': 1,
                                          'overdue': 1})
        self.assertEqual(data['receivable'], {'EUR': '60.00', 'USD': '100.00'})

        def ids(**params):
            return {row['id'] for row in self.get_list(**params)['data']}
        self.assertEqual(ids(tab='open'), {str(waiting.pk), str(ready.pk)})
        self.assertEqual(ids(tab='canceled'), {str(canceled.pk)})
        self.assertEqual(ids(tab='open', supply='waiting'), {str(waiting.pk)})
        self.assertEqual(ids(tab='open', supply='in_stock'), {str(ready.pk)})
        self.assertEqual(ids(**{'tab': 'all', 'search[value]': 'kolye'}), {str(ready.pk)})
        self.assertEqual(ids(**{'tab': 'all', 'search[value]': 'SP0001 ada'}), {str(waiting.pk)})

    def test_supply_filter_follows_the_stock(self):
        stocked = self.order(self.line(product=str(self.make_product(pieces=3).pk), quantity='2'))
        short = self.order(self.line(product=str(self.make_product(name='Kolye', pieces=1).pk), quantity='2'))
        rows = {row['id']: row['supply']['code'] for row in self.get_list(tab='open')['data']}
        self.assertEqual(rows, {str(stocked.pk): 'stock', str(short.pk): 'waiting'})
        self.assertEqual([row['id'] for row in self.get_list(tab='open', supply='waiting')['data']], [str(short.pk)])
        self.assertEqual([row['id'] for row in self.get_list(tab='open', supply='in_stock')['data']], [str(stocked.pk)])

    def test_detail_page(self):
        order = self.order()
        url = reverse('customer_orders:detail-page', args=[order.pk])
        self.assertContains(self.client.get(url), 'coPage')
        CustomerOrder.objects.filter(pk=order.pk).update(store=self.store_b)
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_product_search(self):
        self.make_product(name='Ata Lira', pieces=2, sale_price_eur=D('500'))
        self.make_product(name='Ata Başkası', store=self.store_b)
        self.make_product(name='Ata Dolar', is_currency=True)
        rows = self.client.get(reverse('customer_orders:products'), {'q': 'ata'}).json()['results']
        found = {r['text']: (r['unit'], r['stock'], r['price']) for r in rows}
        self.assertEqual(found['Ata Lira'], ('PIECE', '2', '500.00'))
        self.assertFalse({'Ata Başkası', 'Ata Dolar'} & set(found))
        # Hazır sikkenin euro fiyatı has fiyatından gelir; mağazada gizlenen sikke listelenmez
        shared = Products.objects.get(name='Yeni Ata', store__isnull=True)
        self.assertEqual(D(found['Yeni Ata'][2]), (shared.sale_price_hs * 100).quantize(D('0.01')))
        StoreProductSetting.objects.create(store=self.store_a, product=shared, is_hidden=True)
        rows = self.client.get(reverse('customer_orders:products'), {'q': 'yeni ata'}).json()['results']
        self.assertNotIn('Yeni Ata', [r['text'] for r in rows])


class AccessTests(OrderTestCase):
    def test_other_store_is_invisible(self):
        order = self.order(deposit=(self.eur, '10'))
        item, payment = order.items.get(), order.payments.get()
        CustomerOrder.objects.filter(pk=order.pk).update(store=self.store_b)
        for name in ('detail', 'detail-page', 'receipt'):
            self.assertEqual(self.client.get(reverse(f'customer_orders:{name}', args=[order.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse('customer_orders:list')).json()['data'], [])
        for name, data in (('status', {'status': 'READY'}), ('item-ready', {'item': str(item.pk), 'ready': True}),
                           ('collect', self.pay(self.eur, 1)), ('transfer', {}), ('cancel-remainder', {}), ('refund', self.pay(self.eur, 1)),
                           ('deliver', {'items': [{'item': str(item.pk), 'quantity': '1'}]}), ('cancel', {}),
                           ('reverse-payment', {'payment': str(payment.pk)}), ('cancel-item', {'item': str(item.pk)}),
                           ('procure-cancel', {'item': str(item.pk)}), ('procure', {
                               'item': str(item.pk), 'quantity': '1', 'amount': '1', 'currency': 'EUR', 'supplier': str(
                                   Suppliers.objects.create(company_name='S', store=self.store_a).pk)})):
            with self.subTest(name=name):
                self.post(name, order, 400, **data)
        self.assertEqual((order.status, order.collected), ('CREATED', D('10.00')))

    def test_foreign_records_are_refused(self):
        body = {'customer': str(self.customer.pk), 'currency': 'EUR'}
        self.post('save', expected=400, **{**body, 'customer': str(self.make_customer(self.store_b).pk)},
                  items=[self.line()])
        foreign = self.make_product(store=self.store_b)
        self.post('save', expected=400, **body, items=[self.line(product=str(foreign.pk))])
        self.post('save', expected=400, **body, items=[self.line()],
                  deposit=self.pay(self.make_cashbox('EUR', self.store_b), 10))
        self.assertFalse(CustomerOrder.objects.exists())

    def staff(self, *menus):
        role = Roles.objects.create(name='R', category='STORE')
        for code in menus:
            RoleDetail.objects.create(role=role, permission=Permission.objects.get(code=code), status=True)
        self.client.force_login(Users.objects.create_user(username=uuid.uuid4().hex[:8], store=self.store_a, role=role))

    def test_roles(self):
        order = self.order(deposit=(self.eur, '10'))
        self.staff('ABC1310D')
        self.post('collect', order, **self.pay(self.eur, 5))
        for name in ('cancel', 'cancel-item', 'cancel-remainder', 'refund', 'reverse-payment', 'procure', 'procure-cancel'):
            self.post(name, order, 403)
        supplier = Suppliers.objects.create(company_name='S', store=self.store_a)
        bind = {'item': str(order.items.get().pk), 'supplier': str(supplier.pk), 'quantity': '1', 'amount': '40',
                'currency': 'EUR'}
        self.staff('ABC1310D', 'ABC1030D')
        self.post('procure', order, **bind)
        self.staff('ABC1310D')
        detail = self.client.get(reverse('customer_orders:detail', args=[order.pk])).json()['order']['items'][0]
        self.assertNotIn('amount', detail['supply'])
        self.staff('ABC1003D')
        self.post('collect', order, 403, **self.pay(self.eur, 5))
        self.assertEqual(self.client.get(reverse('customer_orders:list')).status_code, 403)
        self.client.logout()
        self.assertEqual(self.client.get(reverse('customer_orders:list')).status_code, 302)


class SupplyTests(OrderTestCase):
    def setUp(self):
        super().setUp()
        self.supplier = Suppliers.objects.create(company_name='Grosshandel', store=self.store_a)

    def balance(self, currency):
        """Tedarikçiye borç."""
        return -self.supplier.balance_summary().get(currency, {'net': D('0')})['net']

    def procure(self, order, expected=200, **fields):
        return self.post('procure', order, expected, **{
            'item': str(order.items.get().pk), 'supplier': str(self.supplier.pk), 'quantity': '1', 'amount': '400',
            'currency': 'EUR', **fields})

    def stock(self, product):
        return StockSnapshot.objects.filter(product=product).values_list('stock_pieces', 'stock_gram').first() or (0, 0)

    def test_binding_moves_nothing(self):
        product = self.make_product()
        order = self.order()
        self.procure(order, product=str(product.pk))
        self.procure(order, product=str(product.pk), amount='450', currency='USD')
        supply = CustomerOrderProcurement.objects.get()
        self.assertEqual((supply.status, supply.amount, supply.currency), ('BOUND', D('450'), 'USD'))
        self.assertFalse(Process.objects.exists())
        self.assertEqual(self.supplier.balance_summary(), {})
        self.assertEqual(self.stock(product)[0], 0)
        self.post('item-ready', order, 400, item=str(order.items.get().pk), ready=True)
        self.post('status', order, 400, status='READY')

    def test_profit_is_estimated_until_delivery(self):
        product = self.make_product()
        order = self.order(self.line(product=str(product.pk), quantity='2', unit_price='250', vat=True), self.line())
        item = order.items.first()

        def profit():
            return self.client.get(reverse('customer_orders:detail', args=[order.pk])).json()['order']['profit']

        bind = {'item': str(item.pk), 'supplier': str(self.supplier.pk), 'product': str(product.pk), 'quantity': '2',
                'amount': '400', 'currency': 'EUR'}
        self.post('procure', order, **bind)
        self.assertIsNone(profit())  # mal gelmeden maliyet yazılmaz
        self.post('procure', order, **bind, receive=True)
        result = profit()
        self.assertEqual((result['expected']['revenue'], result['expected']['cost'], result['expected']['gross']),
                         ('500.00', '400.00', '100.00'))
        self.assertEqual((result['missing'], 'done' in result), (1, False))
        self.deliver(order, {'item': item, 'quantity': '2'}, to_ledger=True)
        result = profit()
        self.assertEqual((D(result['done']['gross']), 'expected' in result), (D('100'), False))

    def test_receiving_fills_stock_and_supplier_account(self):
        product = self.make_product()
        order = self.order(self.line(quantity='2'))
        key = str(uuid.uuid4())
        for _attempt in range(2):
            self.procure(order, product=str(product.pk), quantity='2', amount='500', currency='USD', receive=True,
                         request_key=key)
        self.assertEqual(order.status, 'READY')
        self.assertEqual(self.balance('USD'), D('500'))
        process = Process.objects.get()
        self.assertEqual((process.process_type, process.transaction_type, process.amount, process.unit_price),
                         ('WHOLESALE', 'PURCHASE', D('400.00'), D('200.00')))
        snapshot = StockSnapshot.objects.get(product=product)
        self.assertEqual((snapshot.stock_pieces, snapshot.weighted_avg_cost_eur), (2, D('200.00')))
        self.procure(order, 400)
        self.deliver(order, {'item': order.items.get(), 'quantity': 2}, payment=self.pay(self.eur, '200'))
        self.assertEqual(self.stock(product)[0], 0)
        self.post('procure-cancel', order, 400, item=str(order.items.get().pk))

    def test_gold_debt_for_a_gram_item(self):
        product = self.make_product(gram=D('5'))
        order = self.order(self.line(unit='GRAM', quantity='10', karat='22'))
        self.procure(order, product=str(product.pk), quantity='10.5', amount='9,618', currency='HS', receive=True)
        self.assertEqual(self.balance('HS'), D('9.618'))
        self.assertEqual(self.stock(product)[1], D('15.5'))
        self.assertEqual(Process.objects.get().amount, D('942.56'))  # 9,618 × 98

    def test_cancel_after_receiving(self):
        product = self.make_product(pieces=1)
        order = self.order()
        self.procure(order, product=str(product.pk), receive=True)
        self.post('procure-cancel', order, item=str(order.items.get().pk))
        self.assertEqual((order.status, order.items.get().status), ('PREPARING', 'WAITING_SUPPLY'))
        self.assertEqual((self.balance('EUR'), self.stock(product)[0]), (0, 1))
        self.assertEqual(Process.objects.get().is_status, 'CANCELED')
        self.procure(order, product=str(product.pk), receive=True)
        self.assertEqual((self.balance('EUR'), self.stock(product)[0]), (D('400'), 2))

    def test_cancel_keeps_a_payment_made_in_between(self):
        from apps.process.wholesale_views import book_supplier_tx
        order = self.order()
        self.procure(order, receive=True)
        book_supplier_tx(supplier=self.supplier, transaction_type='EXIT', amount_value=D('150'), currency='EUR',
                         process_no='P1')
        self.assertEqual(self.balance('EUR'), D('250'))
        self.post('procure-cancel', order, item=str(order.items.get().pk))
        self.assertEqual(self.balance('EUR'), D('-150'))

    def test_purchase_canceled_from_operations(self):
        product = self.make_product()
        order = self.order()
        self.procure(order, product=str(product.pk), receive=True)
        process = Process.objects.get()
        response = self.client.post(reverse('process:delete'), {'ids[]': [str(process.pk)]})
        self.assertEqual(response.status_code, 400)
        response = self.client.post(reverse('process:cancel_row'), {'row_id': str(process.pk), 'row_type': 'PROC'})
        self.assertTrue(response.json()['result'], response.content)
        order.refresh_from_db()
        self.assertEqual(CustomerOrderProcurement.objects.get().status, 'CANCELED')
        self.assertEqual((order.items.get().status, self.balance('EUR'), self.stock(product)[0]), ('WAITING_SUPPLY', 0, 0))

    def test_sold_goods_block_the_cancel(self):
        product = self.make_product()
        order = self.order()
        self.procure(order, product=str(product.pk), receive=True)
        StockService.record_exit(product=product, store=self.store_a, quantity_pieces=1, quantity_gram=D('0'),
                                 reason=StockLedger.Reason.SALE, ref_type='test', ref_id='x')
        self.post('procure-cancel', order, 400, item=str(order.items.get().pk))
        self.assertEqual(CustomerOrderProcurement.objects.get().status, 'RECEIVED')
        self.assertEqual(self.balance('EUR'), D('400'))

    def test_editing_keeps_the_link(self):
        order = self.order(self.line(), self.line(name='Kolye'))
        first, second = order.items.all()
        self.post('procure', order, item=str(first.pk), supplier=str(self.supplier.pk), quantity='1', amount='10',
                  currency='EUR')
        body = {'id': str(order.pk), 'customer': str(self.customer.pk)}
        self.post('save', None, 400, **body, items=[self.line(name='Kolye', id=str(second.pk))])
        self.post('save', None, 400, **body, items=[self.line(id=str(first.pk), unit='GRAM')])
        self.post('save', **body, items=[self.line(id=str(first.pk), unit_price='120')])
        item = order.items.get()
        self.assertEqual((item.pk, item.unit_price, item.procurements.count()), (first.pk, D('120'), 1))
        self.post('cancel', order)
        self.assertEqual(CustomerOrderProcurement.objects.get().status, 'CANCELED')

    def test_refused_input(self):
        order = self.order()
        foreign = Suppliers.objects.create(company_name='Fremd', store=self.store_b)
        barcoded = self.make_product(barcode='B1', is_gram_bullion=False)
        for fields in ({'supplier': str(foreign.pk)}, {'supplier': ''}, {'amount': '0'}, {'quantity': '1,5'},
                       {'currency': 'GBP'}, {'product': str(barcoded.pk)},
                       {'product': str(self.make_product(gram=D('1')).pk)}):
            self.procure(order, 400, receive=True, **fields)
        self.assertFalse(CustomerOrderProcurement.objects.exists())
        self.assertFalse(Process.objects.exists())


class BasketTests(OrderTestCase):
    def row(self, product, **fields):
        return Process.objects.create(**{
            'process_no': 'P9', 'process_type': 'RETAIL', 'transaction_type': 'SALE', 'is_status': 'IN_PROGRESS',
            'product': product, 'store': self.store_a, 'employee': self.user, 'piece': 2, 'unit_price': D('50'),
            'amount': D('119'), 'vat_amount': D('19'), 'process_mileage': '0', **fields})

    def test_basket_becomes_an_order(self):
        product = self.make_product(pieces=2)
        row = self.row(product)
        data = self.client.get(reverse('customer_orders:basket')).json()
        self.assertEqual(data['rows'], [str(row.pk)])
        item = data['items'][0]
        self.assertEqual((item['quantity'], item['unit_price'], item['vat'], item['status']), ('2', '50.00', True, 'READY'))
        order = self.order({**item, 'ready': True}, basket=data['rows'])
        self.assertEqual(order.total, D('119.00'))
        self.order()
        for kind, retail in (('retail', True), ('orders', False)):
            rows = self.client.get(reverse('customer_orders:list'), {'tab': 'all', 'kind': kind}).json()['data']
            self.assertEqual([(entry['id'] == str(order.pk), entry['retail']) for entry in rows], [(retail, retail)])
        row.refresh_from_db()
        self.assertEqual((row.is_status, row.is_deleted), ('CANCELED', True))
        self.assertEqual(StockSnapshot.objects.get(product=product).stock_pieces, 2)

    def test_changed_basket_creates_nothing(self):
        row = self.row(self.make_product(pieces=2), is_status='COMPLETED')
        body = {'customer': str(self.customer.pk), 'currency': 'EUR', 'items': [self.line()]}
        self.post('save', None, 400, **body, basket=[str(row.pk)])
        foreign = self.row(self.make_product(pieces=2), store=self.store_b)
        self.post('save', None, 400, **body, basket=[str(foreign.pk)])
        self.assertFalse(CustomerOrder.objects.exists())

    def test_unsuitable_baskets(self):
        url = reverse('customer_orders:basket')
        self.assertEqual(self.client.get(url).status_code, 400)
        product = self.make_product(pieces=2)
        self.row(product)
        bad = self.row(product, transaction_type='PURCHASE')
        self.assertEqual(self.client.get(url).status_code, 400)
        Process.objects.filter(pk=bad.pk).update(transaction_type='SALE', process_mileage='CUSTODY')
        self.assertEqual(self.client.get(url).status_code, 400)


class HasDifferenceTests(OrderTestCase):
    """10 gr, 916 milyem → 9,160 gr has; has satış 100, alış 98."""
    def gram_order(self, **fields):
        fields = {'unit': 'GRAM', 'quantity': '10', 'karat': '22', 'unit_price': '110', 'labor_per_gram': '15', **fields}
        currency = fields.pop('currency', 'EUR')
        return self.order(self.line(**fields), currency=currency)

    def finish(self, order, quantity, expected=200, **fields):
        self.deliver(order, {'item': order.items.get(), 'quantity': quantity, 'final': True, 'settle_has': True, **fields},
                     expected=expected, to_ledger=True)
        return CustomerOrderDelivery.objects.filter(is_reversed=False).last()

    def test_agreed_fineness(self):
        self.assertEqual(self.gram_order().items.get().right_has, D('9.160'))
        self.assertEqual(self.gram_order(fineness='995').items.get().right_has, D('9.950'))
        card = self.make_product(gram=D('1'), product_mileage=D('912'))
        self.assertEqual(self.gram_order(product=str(card.pk)).items.get().fineness, D('912'))
        self.assertIsNone(self.order().items.get().right_has)

    def test_customer_pays_the_extra_metal_and_labor(self):
        order = self.gram_order()
        delivery = self.finish(order, '10.5')
        # 10,5 × 0,916 = 9,618 → +0,458 gr × 100 = 45,80; işçilik 0,5 × 15 = 7,50
        self.assertEqual((delivery.has_diff, delivery.has_rate, delivery.metal_diff_amount, delivery.labor_diff_amount),
                         (D('0.458'), D('100'), D('45.80'), D('7.50')))
        self.assertEqual((order.total, order.transferred), (D('1153.30'), D('1153.30')))

    def test_missing_metal_is_deducted_at_the_buying_price(self):
        order = self.gram_order(vat=True)
        delivery = self.finish(order, '10', fineness='900')
        self.assertEqual((delivery.metal_has, delivery.has_diff, delivery.metal_diff_amount),
                         (D('9.000'), D('-0.160'), D('-15.68')))
        self.assertEqual(order.total, D('1290.34'))  # (1100 − 15,68) + %19

    def test_dollar_order_uses_the_dollar_price(self):
        order = self.gram_order(currency='USD', labor_per_gram='0')
        delivery = self.finish(order, '10.5')
        self.assertEqual((delivery.has_rate, delivery.metal_diff_amount), (D('125'), D('57.25')))
        self.assertEqual(delivery.amount_base, D('925.80'))

    def test_partial_deliveries_and_reversal(self):
        order = self.gram_order(labor_per_gram='0')
        self.deliver(order, {'item': order.items.get(), 'quantity': '4'})
        self.assertIsNone(CustomerOrderDelivery.objects.get().has_diff)
        delivery = self.finish(order, '6.2')
        self.assertEqual((delivery.has_diff, order.total), (D('0.183'), D('1118.30')))
        response = self.client.post(reverse('process:cancel_row'), {'row_id': str(delivery.process_id), 'row_type': 'PROC'})
        self.assertTrue(response.json()['result'])
        order.refresh_from_db()
        self.assertEqual((order.total, order.items.get().status), (D('1100.00'), 'PARTIALLY_DELIVERED'))

    def test_refused(self):
        order = self.gram_order(karat='')
        self.finish(order, '10', 400)
        self.post('save', None, 400, customer=str(self.customer.pk), currency='EUR',
                  items=[self.line(unit='GRAM', fineness='1200')])


class ImageTests(OrderTestCase):
    def setUp(self):
        super().setUp()
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        settings = override_settings(MEDIA_ROOT=folder.name)
        settings.enable()
        self.addCleanup(settings.disable)

    def upload(self, order, content=None, expected=200, **fields):
        if content is None:
            stream = io.BytesIO()
            Image.new('RGB', (40, 30), 'gold').save(stream, 'PNG')
            content = stream.getvalue()
        data = {'item': str(order.items.first().pk), **fields}
        if content:
            data['image'] = SimpleUploadedFile('ring.png', content, 'image/png')
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(reverse('customer_orders:item-image', args=[order.pk]), data)
        self.assertEqual(response.status_code, expected, response.content[:300])
        return order.items.first().image

    def test_picture_life(self):
        order = self.order()
        first = self.upload(order)
        self.assertTrue(first.storage.exists(first.name))
        shown = self.client.get(reverse('customer_orders:detail', args=[order.pk])).json()['order']['items'][0]['image']
        self.assertEqual(self.client.get(shown).status_code, 200)
        second = self.upload(order)
        self.assertFalse(first.storage.exists(first.name))
        self.post('save', id=str(order.pk), customer=str(self.customer.pk),
                  items=[self.line(id=str(order.items.get().pk), name='Neu')])
        self.assertEqual(order.items.get().image.name, second.name)
        self.client.force_login(self.stranger())
        self.assertEqual(self.client.get(shown).status_code, 404)
        self.client.force_login(self.user)
        self.assertFalse(self.upload(order, b'', remove='1'))
        self.assertFalse(second.storage.exists(second.name))

    def stranger(self):
        return Users.objects.create_user(username='fremd', email='fremd@test.local', password='x', store=self.store_b)

    def test_only_pictures(self):
        order = self.order()
        self.upload(order, b'<svg onload="x"></svg>', 400)
        self.upload(order, b'', 400)

    def test_backup_contains_the_picture(self):
        from apps.backups.media_packager import MediaPackager
        order = self.order()
        image = self.upload(order)
        packager = MediaPackager(self.store_a.company, type(self.store_a).objects.filter(pk=self.store_a.pk))
        self.assertIn(image.name, [name for name, _path in packager.collect_files()])


class BackupTests(OrderTestCase):
    def test_backup_and_restore(self):
        from apps.backups.services import BackupService
        product = self.make_product(pieces=5)
        order = self.order(self.line(product=str(product.pk), quantity='2'), deposit=(self.eur, '30'))
        item = order.items.get()
        self.deliver(order, {'item': item})
        self.client.post(reverse('process:cancel_row'), {'row_id': str(Process.objects.get().pk), 'row_type': 'PROC'})
        supplier = Suppliers.objects.create(company_name='S', store=self.store_a)
        other = self.order()
        self.post('procure', other, item=str(other.items.get().pk), supplier=str(supplier.pk), quantity='1', amount='40',
                  currency='EUR', receive=True)
        self.deliver(order, {'item': item})
        self.post('reverse-payment', order, payment=str(order.payments.get().pk))
        Customers.objects.filter(pk=self.customer.pk).update(is_deleted=True)
        service = BackupService(self.store_a.company_id)
        sections = service._collect_objects_by_section()
        from django.core import serializers
        text = serializers.serialize('json', [obj for rows in sections.values() for obj in rows])
        models = (CustomerOrder, CustomerOrderItem, CustomerOrderDelivery, CustomerOrderPayment, CustomerOrderEvent,
                  CustomerOrderProcurement)
        before = [model.objects.count() for model in models]
        guard = service._restore_guard()
        service._delete_company_data()
        self.assertFalse(CustomerOrder.objects.exists())
        service._load_backup_data(text, guard)
        self.assertEqual([model.objects.count() for model in models], before)
        self.assertEqual(CustomerOrder.objects.get(pk=order.pk).customer_id, self.customer.pk)
        supply = CustomerOrderProcurement.objects.get()
        self.assertEqual((supply.supplier_id, supply.process.amount), (supplier.pk, D('40.00')))

    def test_store_reset(self):
        from apps.stores import reset_service
        self.order(deposit=(self.eur, '30'))
        self.assertEqual(reset_service.count_bucket_b(self.store_a)['CustomerOrder'], 1)
        reset_service.delete_bucket_b(self.store_a)
        self.assertFalse(CustomerOrder.objects.exists())
