from decimal import Decimal as D

from django.urls import reverse

from apps.banking.models import BankAccount
from apps.customers.models import CustomerLedger
from apps.definitions.categories.models import Categories
from apps.process.models import Payment, Process
from apps.products.models import Products
from apps.stock_management.models import StockSnapshot
from apps.stock_management.services.stock_service import StockService

from .tests_profit_engine import ProfitTestCase


class FastCheckoutTests(ProfitTestCase):
    def setUp(self):
        super().setUp()
        StockService.record_entry(
            product=self.coin, store=self.store_a, quantity_gram=D(0), quantity_pieces=5, reason='PURCHASE',
            ref_type='t', ref_id='C1', unit_cost_hs=D('1.6'), unit_cost_eur=D(160))

    def send(self, product=None, operation='SALE', **data):
        return self.client.post(reverse('process:fast-checkout'), {
            'product_id': (product or self.coin).pk, 'operationType': operation, 'piece': 2, 'unit_price': '170',
            'sale_price_hs': '1.7', 'paymentType': 'CASH', 'channel': 'cash', 'bank_account_cash': self.cash.pk,
            'cash_status': '1' if operation == 'SALE' else '0', **data}).json()

    def pieces(self):
        return StockSnapshot.objects.get(product=self.coin, store=self.store_a).stock_pieces

    def test_sale_and_purchase_are_finished_in_one_step(self):
        for operation, left in (('SALE', 3), ('PURCHASE', 5)):
            answer = self.send(operation=operation)
            self.assertTrue(answer.get('result'), answer)
            line = Process.objects.get(process_no=answer['process_no'])
            self.assertEqual((line.is_status, line.amount, line.transaction_type), ('COMPLETED', D(340), operation))
            payment = Payment.objects.get(process_no=answer['process_no'])
            self.assertEqual((payment.amount, payment.is_output), (D(340), operation == 'PURCHASE'))
            self.assertEqual(self.pieces(), left)

    def test_vat_is_added_like_retail(self):
        self.coin.is_vat_exempt = False
        self.coin.save()
        answer = self.send()
        self.assertEqual(Process.objects.get(process_no=answer['process_no']).amount, D('404.60'))

    def test_refused_payment_leaves_nothing_behind(self):
        # Müşterisiz eksik ödeme cariye yazılamaz.
        answer = self.send(is_manual_payment='true', manual_cash='100')
        self.assertFalse(answer.get('result'), answer)
        self.assertFalse(Process.objects.filter(product=self.coin).exists())
        self.assertFalse(Payment.objects.exists())
        self.assertEqual(self.pieces(), 5)
        self.assertFalse(self.send(piece=9).get('result'))
        self.assertFalse(self.send(operation='RETURN').get('result'))

    def test_rest_goes_to_the_customer_account(self):
        answer = self.send(is_manual_payment='true', manual_cash='100', customer_id=self.customer.pk)
        self.assertTrue(answer.get('result'), answer)
        self.assertEqual(CustomerLedger.objects.get(customer=self.customer).amount_eur, D(240))

    def test_foreign_currency_moves_both_cash_boxes_once(self):
        usd = Products.objects.create(name='USDEUR', category=Categories.objects.create(name='Döviz'),
                                      is_currency=True, is_gram_bullion=False, buy_price_eur=D('0.9'), sale_price_eur=D('0.95'))
        box = BankAccount.objects.create(store=self.store_a, name='USD', account_type='CASH', currency='FX')
        for operation, piece, rate, total in (('PURCHASE', 100, '0.9', D(90)), ('SALE', 40, '0.95', D(38))):
            answer = self.send(usd, operation, piece=piece, unit_price=rate, total_price=str(total), bank_account_fx=box.pk)
            self.assertTrue(answer.get('result'), answer)
            rows = {(p.bank_account_id, p.is_output, p.amount, p.currency_amount)
                    for p in Payment.objects.filter(process_no=answer['process_no'])}
            self.assertEqual(Payment.objects.filter(process_no=answer['process_no']).count(), 2, rows)
            out = operation == 'PURCHASE'
            self.assertEqual(rows, {(box.pk, not out, total, D(piece)), (self.cash.pk, out, total, None)})

    def test_currency_sold_on_card_or_account_is_not_booked_as_cash(self):
        usd = Products.objects.create(name='USDEUR', category=Categories.objects.create(name='Döviz'), is_currency=True,
                                      is_gram_bullion=False, buy_price_eur=D('0.9'), sale_price_eur=D('0.95'))
        BankAccount.objects.create(store=self.store_a, name='FX', account_type='CASH', currency='FX')
        pos = BankAccount.objects.create(store=self.store_a, name='POS', account_type='POS', currency='EUR')
        self.assertTrue(self.send(usd, 'PURCHASE', piece=100, unit_price='0.9', total_price='90').get('result'))
        answer = self.send(usd, piece=40, unit_price='0.95', total_price='38', is_manual_payment='true', manual_cash='0',
                           manual_card='30', bank_account_card=pos.pk, customer_id=self.customer.pk)
        self.assertTrue(answer.get('result'), answer)
        euro = Payment.objects.filter(process_no=answer['process_no'], currency_amount=None)
        self.assertEqual([(p.bank_account, p.amount) for p in euro], [(pos, D(30))])
        self.assertEqual(CustomerLedger.objects.get(customer=self.customer).amount_eur, D(8))

    def test_page_opens_and_is_in_the_menu(self):
        page = self.client.get(reverse('transactions-board:fast-index'))
        self.assertContains(page, reverse('process:fast-checkout'))
        self.assertContains(page, reverse('transactions-board:fast-index'))
