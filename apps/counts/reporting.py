"""Sayım raporu: tek kaynak. Sayım kapanırken rapor dondurulur; sonradan satılan ürün eski raporu değiştirmez."""
from decimal import Decimal

from django.utils.translation import gettext as _

from apps.gold_purchases.models import GoldPurchases
from apps.reports.engine import Card, Column, Report, Table

ZERO = Decimal('0')
# GoldPurchases.count_is_status → rapor bölümü
STATUS = {1: 'found', 2: 'error'}
GROUPS = ('missing', 'error', 'found')


def target(session):
    """Oturumun kapsamındaki, satılmamış barkodlu ürünler."""
    from apps.counts.views import _build_scope_q_for_gold_purchases, _sold_q_for_gold_purchases
    return (GoldPurchases.objects.filter(
        product__store=session.store, is_deleted=False, product__is_deleted=False, product__is_active=True)
        .exclude(_sold_q_for_gold_purchases())
        .filter(_build_scope_q_for_gold_purchases(session.scope_type, session.scope_filter)))


def _live(session):
    rows = {name: [] for name in GROUPS}
    for item in target(session).select_related('product', 'product__category').order_by(
            'product__category__name', 'product__barcode'):
        product = item.product
        rows[STATUS.get(item.count_is_status, 'missing')].append({
            'barcode': product.barcode or '-', 'name': product.jewelry_type or product.name or '-',
            'gram': str(product.gram or '0.000'), 'has': str(product.buy_price_hs or '0.000'),
            'category': product.category.name if product.category else ''})
    return rows


def rows_of(session):
    """{'missing': [...], 'error': [...], 'found': [...]}; kapanmış sayımda kapanış anındaki satırlar."""
    return {name: session.report[name] for name in GROUPS} if session.report else _live(session)


def summary_of(rows):
    figures = {'total_qty': 0, 'total_gram': ZERO, 'total_has': ZERO}
    for name in GROUPS:
        figures[f'{name}_qty'] = len(rows[name])
        for unit in ('gram', 'has'):
            figures[f'{name}_{unit}'] = sum((Decimal(row[unit]) for row in rows[name]), ZERO)
            figures[f'total_{unit}'] += figures[f'{name}_{unit}']
        figures['total_qty'] += len(rows[name])
    return figures


def freeze(session, *, was_reset=False):
    """Kapanış anındaki raporu oturuma yazar; çağıran kaydeder."""
    rows = _live(session)
    session.report, session.was_reset = rows, was_reset
    session.summary = {key: str(value) if isinstance(value, Decimal) else value
                       for key, value in summary_of(rows).items()}


def build(session):
    """Ekran ve Excel için rapor."""
    from apps.counts.quantities import counted_rows
    rows = rows_of(session)
    figures = summary_of(rows)
    columns = [Column('barcode', _('Barkod')), Column('name', _('Ürün')), Column('category', _('Kategori')),
               Column('gram', _('Gram'), 'gram3', True), Column('has', _('Has'), 'has', True)]
    tables = [Table(title, columns, [{**row, 'gram': Decimal(row['gram']), 'has': Decimal(row['has'])}
                                     for row in rows[name]])
              for name, title in (('missing', _('Eksik Ürünler')), ('error', _('Hatalı Ürünler')),
                                  ('found', _('Bulunan Ürünler'))) if rows[name] or name == 'missing']
    counted = counted_rows(session)
    if counted:
        tables.insert(0, Table(_('Adet ve Gramla Sayılanlar'), [
            Column('name', _('Ürün')), Column('unit', _('Birim')), Column('expected', _('Kayıtlı stok'), 'gram3'),
            Column('counted', _('Sayılan'), 'gram3'), Column('difference', _('Fark'), 'gram3'),
            Column('note', _('Açıklama'))], counted))
    return Report(cards=[
        Card(_('Sayılacak'), figures['total_qty'], 'int'), Card(_('Bulunan'), figures['found_qty'], 'int'),
        Card(_('Eksik'), figures['missing_qty'], 'int'), Card(_('Eksik gram'), figures['missing_gram'], 'gram'),
        Card(_('Eksik has'), figures['missing_has'], 'has')], tables=tables)
