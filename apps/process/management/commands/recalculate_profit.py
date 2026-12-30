"""Kâr motorundan önceki perakende satışların maliyet ve kârını düzeltir.

    python manage.py recalculate_profit                    → yalnız gösterir, hiçbir şey yazmaz
    python manage.py recalculate_profit --store <uuid>     → tek mağaza
    python manage.py recalculate_profit --fix              → düzeltir

Düzeltilen iki hata: KDV'nin net kârdan ikinci kez düşülmesi ve barkodlu parçada gram maliyetinin
bütün parçanın maliyeti sayılması. Parçanın maliyeti satış anındaki stok çıkış kaydından okunur.
Maliyeti bilinmeyen satışa dokunulmaz; eski alışlara alış kârı yazılmaz.
"""
from decimal import Decimal

from django.core.management.base import BaseCommand
from django.db import transaction

from apps.process import profit_engine as engine
from apps.process.models import Process
from apps.stock_management.models import StockLedger

FIELDS = ('cost_amount_eur', 'cost_amount_hs', 'gross_profit', 'net_profit')


class Command(BaseCommand):
    help = 'Eski perakende satışların maliyet ve kârını düzeltir (varsayılan: yalnız gösterir).'

    def add_arguments(self, parser):
        parser.add_argument('--store', help='Yalnız bu mağaza (id).')
        parser.add_argument('--fix', action='store_true', help='Değişiklikleri yazar.')

    @transaction.atomic
    def handle(self, *args, **options):
        rows = Process.objects.filter(
            transaction_type='SALE', process_type='RETAIL', is_status='COMPLETED', is_deleted=False,
            profit_source='', cost_amount_eur__gt=0, product__isnull=False, product__is_currency=False,
        ).select_related('product', 'store').order_by('date')
        if options['store']:
            rows = rows.filter(store_id=options['store'])
        checked = changed = 0
        for process in rows.iterator():
            checked += 1
            old = [getattr(process, field) for field in FIELDS]
            cost, has = self._piece_cost(process) or (process.cost_amount_eur, process.cost_amount_hs)
            profit = process.amount - (process.vat_amount or 0) - cost
            new = [cost, has, profit, profit]
            if old == new:
                continue
            changed += 1
            self.stdout.write(f'{process.process_no}: maliyet {old[0]} > {new[0]}, brüt {old[2]} > {new[2]}, '
                              f'net {old[3]} > {new[3]}')
            if options['fix']:
                Process.objects.filter(pk=process.pk).update(**dict(zip(FIELDS, new)))
        state = 'düzeltildi' if options['fix'] else 'düzeltilecek (yazmak için --fix)'
        self.stdout.write(f'{checked} satış incelendi, {changed} satış {state}.')

    @staticmethod
    def _piece_cost(process):
        product = process.product
        weight = engine.unit_weight(product)
        if not engine.is_unique(product) or not weight:
            return None
        out = StockLedger.objects.filter(
            product=product, store=process.store, direction=StockLedger.Direction.OUT,
            ref_type='process', ref_id=str(process.pk)).order_by('created_on').first()
        if out is None or out.unit_cost_eur <= 0 or out.unit_cost_hs > engine.MAX_GRAM_HAS:
            return None
        return ((out.unit_cost_eur * weight).quantize(Decimal('0.01')),
                (out.unit_cost_hs * weight).quantize(Decimal('0.001')))
