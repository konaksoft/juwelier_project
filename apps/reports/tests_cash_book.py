"""Payment oluşturmayan para (sipariş ödemesi, şubeler arası transfer) bütün kasa raporlarında görünür."""
from decimal import Decimal as D

from django.utils import timezone

from apps.customer_orders.models import CustomerOrderPayment
from apps.store_transfers.services import StoreTransferService

from . import cash, overview, patron_data
from .engine import Context
from .registry import REGISTRY
from .screens import branches, day_end
from .screens.activity import Activity
from .tests_position import PositionCase


class CashBookTests(PositionCase):
    def ctx(self, store=None):
        today = timezone.localdate()
        return Context(store or self.store_a, self.user, today, today)

    def own(self, store=None):
        """Ana para hesaplarının (giren, çıkan, dönem sonu) toplamı."""
        rows = {row['code']: row for row in cash.currency_totals(cash.account_lines(self.ctx(store)))}
        return tuple(rows['EUR'][key] for key in ('in', 'out', 'close')) if 'EUR' in rows else (0, 0, 0)

    def send(self, amount):
        self.store_b.company = self.store_a.company
        self.store_b.save()
        self.target = self.make_cashbox('EUR', self.store_b)
        transfer = StoreTransferService.create_draft(
            source_store=self.store_a, destination_store=self.store_b, items_payload=[{
                'currency': 'EUR', 'amount': amount, 'amount_eur': amount, 'source_bank_account_id': self.eur.pk}])
        StoreTransferService.dispatch_transfer(transfer)
        return transfer

    def test_order_money_is_in_every_cash_report(self):
        self.payment(self.eur, '20')
        self.order(deposit=(self.eur, '60'))
        self.order(deposit=(self.usd, '50'))  # 40 EUR
        ctx = self.ctx()
        self.assertEqual(self.own(), (D('80'), 0, D('80')))
        moves = REGISTRY['cash_moves'].build(ctx)
        self.assertEqual(moves.cards[0].value, 3)
        self.assertEqual({(row['code'], row['in']) for row in moves.tables[0].rows},
                         {('EUR', D('20')), ('EUR', D('60')), ('USD', D('50'))})
        kinds = REGISTRY['cash_bank'].build(ctx).tables[-1].rows
        self.assertEqual([(row['in'], row['out']) for row in kinds], [(D('80'), 0)])
        self.assertEqual(day_end.channels(ctx)['CASH'], {'in': D('80'), 'out': 0, 'net': D('80')})
        self.assertEqual(branches.branch_row(ctx)['cash_in'], D('80'))
        flow = Activity(ctx, {}).cashbox
        self.assertEqual((flow['cash']['in'], flow['foreign'][0]['in']), (D('80'), D('50')))
        self.assertEqual(len(Activity(ctx, {}).timeline), 3)
        figures = overview.figures(ctx, {'profit': False, 'cash': True})
        self.assertEqual((figures['in'], figures['out']), (D('120'), 0))
        self.assertEqual(patron_data.collections([ctx])['total'], D('120'))

    def test_cancelled_order_payment_leaves_nothing(self):
        order = self.order(deposit=(self.eur, '60'))
        payment = CustomerOrderPayment.objects.get(order=order)
        self.post('reverse-payment', order, payment=str(payment.pk))
        ctx = self.ctx()
        self.assertEqual(self.own(), (D('60'), D('60'), 0))
        self.assertEqual(patron_data.collections([ctx])['total'], 0)

    def test_deposit_does_not_raise_net_worth(self):
        self.order(deposit=(self.eur, '60'))
        self.assertEqual(REGISTRY['assets'].build(self.ctx()).cards[0].value, 0)
        self.assertEqual(patron_data.finance(self.ctx())['net'], 0)

    def test_branch_transfer(self):
        self.order(deposit=(self.eur, '100'))
        transfer = self.send('40')
        self.assertEqual(self.own()[2], D('100'))  # yoldaki para gönderendedir
        self.assertEqual(self.own(self.store_b)[2], 0)
        lines = {row['transit']: row['close'] for row in cash.account_lines(self.ctx())}
        self.assertEqual(lines, {False: D('60'), True: D('40')})
        StoreTransferService.accept_transfer(transfer, accepted_by=self.user)
        self.assertEqual(self.own(), (D('100'), D('40'), D('60')))
        self.assertEqual(self.own(self.store_b), (D('40'), 0, D('40')))
        self.assertEqual(day_end.channels(self.ctx(self.store_b))['CASH']['in'], D('40'))
