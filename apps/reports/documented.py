"""Belgeli stok ile fiili stok karşılaştırması.

Fiili stok güncel stoktur. Belgeli stok, belgesi olmayan hareketler hiç olmamış gibi hesaplanır: faturası kesilmemiş
satışlar geri eklenir, elle yapılan düzeltmeler çıkarılır. Alışların belgesi alış fişidir.
"""
from decimal import Decimal

from django.db.models import Q
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy as _lazy

from apps.invoices.models import Invoice
from apps.process.models import Process
from apps.products.models import Products
from apps.stock_management.models import StockLedger

from .engine import ZERO, Card, Column, Report, Table, report
from .profit import PROFIT, total
from .stock import movements, snapshots

Reason = StockLedger.Reason
MANUAL = (Reason.ADJUSTMENT_PLUS, Reason.ADJUSTMENT_MINUS)


def uninvoiced_sales(store):
    """Faturası olmayan satış satırları: {işlem kimliği: işlem no}."""
    done = Invoice.objects.filter(store=store, kind='INVOICE', status='ISSUED').exclude(process_no='')
    sales = Process.objects.filter(store=store, transaction_type='SALE').exclude(process_no__in=done.values('process_no'))
    return {str(key): no for key, no in sales.values_list('pk', 'process_no')}


def undocumented(store):
    """{ürün: {'sale'|'manual': [adet, gram]}}: belgesiz hareketlerin stoğa net etkisi (çıkış eksi)."""
    open_sales, found = uninvoiced_sales(store), {}
    rows = movements(store).filter(Q(reason__in=MANUAL) | Q(ref_type__in=('process', 'process_cancel')))
    for product, reason, direction, ref, pieces, gram in rows.values_list(
            'product_id', 'reason', 'direction', 'ref_id', 'quantity_pieces', 'quantity_gram').iterator(chunk_size=2000):
        cause = 'manual' if reason in MANUAL else 'sale' if ref in open_sales else None
        if cause:
            effect = found.setdefault(product, {'sale': [0, ZERO], 'manual': [0, ZERO]})[cause]
            sign = 1 if direction == 'IN' else -1
            effect[0] += sign * pieces
            effect[1] += sign * gram
    return found


@report('stock_documented', _lazy('Belgeli ve Fiili Stok Karşılaştırması'), 'control', dated=False, permission=PROFIT,
        description=_lazy('Faturasız satışlar ve elle düzeltmeler yüzünden oluşan stok farkı'))
def stock_documented(ctx):
    effects, held = undocumented(ctx.store), {s.product_id: s for s in snapshots(ctx.store)}
    products = Products.objects.select_related('category').in_bulk({*held, *effects})
    rows = []
    for key, product in products.items():
        now, effect = held.get(key), effects.get(key, {'sale': [0, ZERO], 'manual': [0, ZERO]})
        if product.is_deleted or now is None and not any(map(any, effect.values())):
            continue
        row = {'product': product.name, 'barcode': product.barcode,
               'category': product.category.name if product.category else _('Kategorisiz'),
               'fineness': format(Decimal(product.product_mileage or 0).normalize(), 'f'),
               'real_piece': now.stock_pieces if now else 0, 'real_gram': now.stock_gram if now else ZERO}
        for at, unit in enumerate(('piece', 'gram')):
            row[f'sale_{unit}'], row[f'manual_{unit}'] = effect['sale'][at], effect['manual'][at]
            row[f'diff_{unit}'] = effect['sale'][at] + effect['manual'][at]
            row[f'paper_{unit}'] = row[f'real_{unit}'] - row[f'diff_{unit}']
        rows.append(row)
    rows.sort(key=lambda row: (row['category'], row['product'] or ''))
    rows = ctx.narrow(rows, category=_('Kategori'), fineness=_('Milyem'))
    figures = [f'{name}_{unit}' for name in ('paper', 'real', 'diff', 'sale', 'manual') for unit in ('piece', 'gram')]
    groups = {}
    for row in rows:
        line = groups.setdefault((row['category'], row['fineness']), {
            'category': row['category'], 'fineness': row['fineness'], **dict.fromkeys(figures, 0)})
        for name in figures:
            line[name] += row[name]
    names = {'paper': _('Belgeli'), 'real': _('Fiili'), 'diff': _('Fark'), 'sale': _('Faturasız Satış'),
             'manual': _('Elle Düzeltme')}
    numbers = [Column(f'{name}_{unit}', f'{label} ({_("Adet") if unit == "piece" else _("Gram")})',
                      'int' if unit == 'piece' else 'gram', True)
               for name, label in names.items() for unit in ('piece', 'gram')]
    return Report(
        cards=[Card(_('Belgeli Gram'), total(rows, 'paper_gram'), 'gram'), Card(_('Fiili Gram'), total(rows, 'real_gram'), 'gram'),
               Card(_('Fark'), total(rows, 'diff_gram'), 'gram')],
        tables=[
            Table(_('Kategori ve Milyeme Göre'), [Column('category', _('Kategori')), Column('fineness', _('Milyem')), *numbers],
                  [groups[key] for key in sorted(groups)]),
            Table(_('Farkı Olan Ürünler'), [Column('product', _('Ürün')), Column('barcode', _('Barkod')), *numbers],
                  [row for row in rows if any(row[f'{n}_{u}'] for n in ('sale', 'manual') for u in ('piece', 'gram'))])],
        notes=[_('Belgeli stok, faturasız satışlar ve elle düzeltmeler olmasaydı kalacak stoktur. Fatura kesince fark kapanır.'),
               _('Müşteri emanetleri bu rapora dahil değildir.')])
