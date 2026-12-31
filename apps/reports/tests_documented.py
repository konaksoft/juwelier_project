"""Belgeli ve fiili stok karşılaştırması."""
from decimal import Decimal as D

from django.utils import timezone

from apps.invoices.models import Invoice
from apps.process.tests_profit_engine import ProfitTestCase
from apps.stock_management.services.stock_service import StockService

from .engine import Context
from .registry import REGISTRY


class DocumentedStockTests(ProfitTestCase):
    def setUp(self):
        super().setUp()
        StockService.record_entry(
            product=self.coin, store=self.store_a, quantity_gram=D(20), quantity_pieces=10, reason='PURCHASE',
            ref_type='t', ref_id='C1', unit_cost_hs=D('1.6'), unit_cost_eur=D(160))

    def row(self):
        today = timezone.localdate()
        result = REGISTRY['stock_documented'].build(Context(self.store_a, self.user, today, today))
        rows = [r for r in result.tables[0].rows if r['category'] == 'Ziynet']
        return tuple(rows[0][k] for k in ('paper_piece', 'real_piece', 'sale_piece', 'manual_piece'))

    def test_difference_closes_with_invoice_and_cancellation(self):
        self.assertEqual(self.row(), (10, 10, 0, 0))
        sale, other = (self.deal(self.coin, 'SALE', '170', piece=n, has='1.7') for n in (3, 1))
        self.assertEqual(self.row(), (10, 6, -4, 0))
        Invoice.objects.create(store=self.store_a, status='ISSUED', number='RE-1', process_no=sale.process_no)
        self.assertEqual(self.row(), (7, 6, -1, 0))
        self.cancel(other)
        self.assertEqual(self.row(), (7, 7, 0, 0))
        StockService.adjustment(product=self.coin, store=self.store_a, actual_gram=D(10), actual_pieces=5, ref_id='x',
                                user=self.user, notes='')
        self.assertEqual(self.row(), (7, 5, 0, -2))
