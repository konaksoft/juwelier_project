"""Stok raporları. Güncel stok StockSnapshot'tan, dönem hareketleri StockLedger'dan okunur.

Müşteri emanetleri mağaza stoğu değildir; hiçbir stok raporuna girmez.
"""
from decimal import Decimal

from django.db.models import Case, DecimalField, F, IntegerField, Q, Sum, When
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy as _lazy

from apps.stock_management.models import StockLedger, StockSnapshot

from .engine import MAX_ROWS, ZERO, Card, Column, Report, Table, dec, report
from .profit import PROFIT, person, total

PIECE_MATERIALS = ('DIAMOND', 'WATCH')


def snapshots(store):
    return StockSnapshot.objects.filter(
        store=store, product__is_deleted=False, product__is_currency=False,
    ).exclude(stock_pieces=0, stock_gram=0).select_related('product', 'product__category')


def stock_value(snapshot):
    """(has değeri, maliyet değeri). Maliyeti bilinmeyen stokta None."""
    by_piece = snapshot.product.material_type in PIECE_MATERIALS
    quantity = Decimal(snapshot.stock_pieces) if by_piece else dec(snapshot.stock_gram)
    has = ZERO if by_piece else quantity * dec(snapshot.weighted_avg_cost_hs)
    cost = dec(snapshot.weighted_avg_cost_eur)
    return has, quantity * cost if cost else None


def stock_rows(store, **filters):
    rows = []
    for item in snapshots(store).filter(**filters).order_by('product__category__name', 'product__name'):
        has, cost = stock_value(item)
        product = item.product
        rows.append({'item': item, 'product': product.name, 'barcode': product.barcode,
                     'category': product.category.name if product.category else _('Kategorisiz'),
                     'material': product.material_type, 'material_name': product.get_material_type_display(),
                     'piece': item.stock_pieces, 'gram': dec(item.stock_gram), 'has': has, 'cost': cost})
    return rows


def material_groups(rows, key='material_name'):
    groups = {}
    for row in rows:
        line = groups.setdefault(row[key], {'name': row[key], 'material': row['material'], 'kinds': 0, 'piece': 0,
                                            'gram': ZERO, 'has': ZERO, 'cost': ZERO})
        line['kinds'] += 1
        for name in ('piece', 'gram', 'has', 'cost'):
            line[name] += row[name] or 0
    return list(groups.values())


def unknown_cost_note(rows):
    count = sum(1 for row in rows if row['cost'] is None)
    return [_('%(count)s ürünün para maliyeti kayıtlı değil; maliyet toplamına girmez.') % {'count': count}] if count else []


def group_table(title, label, groups):
    return Table(title, [
        Column('name', label), Column('kinds', _('Ürün Çeşidi'), 'int', True), Column('piece', _('Adet'), 'int', True),
        Column('gram', _('Gram'), 'gram'), Column('has', _('Has Karşılığı'), 'has'),
        Column('cost', _('Maliyet Değeri'), 'money', True)], groups)


@report('stock_now', _lazy('Güncel Stok Raporu'), 'assets', dated=False, permission=PROFIT,
        description=_lazy('Eldeki ürünler, gram, has ve maliyet değeri'))
def stock_now(ctx):
    rows = stock_rows(ctx.store)
    gold = [row for row in rows if row['material'] == 'GOLD']
    return Report(
        cards=[Card(_('Ürün Çeşidi'), len(rows), 'int'), Card(_('Altın'), total(gold, 'gram'), 'gram'),
               Card(_('Altın Has Karşılığı'), total(gold, 'has'), 'has'), Card(_('Maliyet Değeri'), total(rows, 'cost'))],
        tables=[
            group_table(_('Malzemeye Göre'), _('Malzeme'), material_groups(rows)),
            group_table(_('Kategorilere Göre'), _('Kategori'), material_groups(rows, 'category')),
            Table(_('Ürünler'), [
                Column('product', _('Ürün')), Column('barcode', _('Barkod')), Column('category', _('Kategori')),
                Column('material_name', _('Malzeme')), Column('piece', _('Adet'), 'int', True),
                Column('gram', _('Gram'), 'gram'), Column('has', _('Has Karşılığı'), 'has'),
                Column('cost', _('Maliyet Değeri'), 'money', True)], rows)],
        notes=[_('Müşteri emanetleri bu rapora dahil değildir.')] + unknown_cost_note(rows))


def movements(store):
    return StockLedger.objects.filter(store=store, product__is_currency=False).exclude(
        reason__in=('CUSTODY_IN', 'CUSTODY_OUT')).exclude(reason='CUSTODY_2_STK', direction='OUT')


def moved(field, direction, when=Q()):
    output = IntegerField() if field == 'quantity_pieces' else DecimalField(max_digits=20, decimal_places=4)
    return Sum(Case(When(when & Q(direction=direction), then=F(field)), default=0, output_field=output))


@report('stock_period', _lazy('Dönem Stok Raporu'), 'assets',
        description=_lazy('Dönem başı, giren, çıkan ve dönem sonu stok'))
def stock_period(ctx):
    since, until = ctx.bounds
    before, inside = Q(created_on__lt=since), Q(created_on__gte=since)
    rows = []
    for line in movements(ctx.store).filter(created_on__lt=until).values(
            'product__name', 'product__category__name').annotate(
            open_piece=moved('quantity_pieces', 'IN', before) - moved('quantity_pieces', 'OUT', before),
            in_piece=moved('quantity_pieces', 'IN', inside), out_piece=moved('quantity_pieces', 'OUT', inside),
            open_gram=moved('quantity_gram', 'IN', before) - moved('quantity_gram', 'OUT', before),
            in_gram=moved('quantity_gram', 'IN', inside), out_gram=moved('quantity_gram', 'OUT', inside),
            ).order_by('product__category__name', 'product__name', 'product_id'):
        row = {key: line[key] or 0 for key in
               ('open_piece', 'in_piece', 'out_piece', 'open_gram', 'in_gram', 'out_gram')}
        if not any(row.values()):
            continue
        rows.append({'product': line['product__name'], 'category': line['product__category__name'] or _('Kategorisiz'),
                     **row, 'close_piece': row['open_piece'] + row['in_piece'] - row['out_piece'],
                     'close_gram': row['open_gram'] + row['in_gram'] - row['out_gram']})
    return Report(
        cards=[Card(_('Giren Gram'), total(rows, 'in_gram'), 'gram'), Card(_('Çıkan Gram'), total(rows, 'out_gram'), 'gram'),
               Card(_('Giren Adet'), total(rows, 'in_piece'), 'int'), Card(_('Çıkan Adet'), total(rows, 'out_piece'), 'int')],
        tables=[Table(_('Ürünler'), [
            Column('product', _('Ürün')), Column('category', _('Kategori')),
            Column('open_piece', _('Dönem Başı Adet'), 'int', True), Column('in_piece', _('Giren Adet'), 'int', True),
            Column('out_piece', _('Çıkan Adet'), 'int', True), Column('close_piece', _('Dönem Sonu Adet'), 'int', True),
            Column('open_gram', _('Dönem Başı Gram'), 'gram', True), Column('in_gram', _('Giren Gram'), 'gram', True),
            Column('out_gram', _('Çıkan Gram'), 'gram', True), Column('close_gram', _('Dönem Sonu Gram'), 'gram', True),
        ], rows)],
        notes=[_('Miktarlar stok hareket kayıtlarından hesaplanır. Müşteri emanetleri dahil değildir.')])


@report('stock_moves', _lazy('Stok Hareket Raporu'), 'assets', description=_lazy('Gün gün stok giriş ve çıkışları'))
def stock_moves(ctx):
    queryset = ctx.in_period(movements(ctx.store), 'created_on')
    reasons = dict(StockLedger.Reason.choices)
    groups = [{'reason': str(reasons.get(g['reason'], g['reason'])), **{k: g[k] or 0 for k in ('ip', 'op', 'ig', 'og')}}
              for g in queryset.order_by().values('reason').annotate(
                  ip=moved('quantity_pieces', 'IN'), op=moved('quantity_pieces', 'OUT'),
                  ig=moved('quantity_gram', 'IN'), og=moved('quantity_gram', 'OUT')).order_by('reason')]
    rows = [{'date': m.created_on, 'product': m.product.name,
             'direction': _('Giriş') if m.direction == 'IN' else _('Çıkış'), 'reason': m.get_reason_display(),
             'piece': m.quantity_pieces, 'gram': m.quantity_gram, 'user': person(m.created_by), 'note': m.notes or ''}
            for m in queryset.select_related('product', 'created_by').order_by('-created_on')[:MAX_ROWS]]
    return Report(
        cards=[Card(_('Hareket Sayısı'), queryset.count(), 'int'), Card(_('Giren Gram'), total(groups, 'ig'), 'gram'),
               Card(_('Çıkan Gram'), total(groups, 'og'), 'gram')],
        tables=[Table(_('Nedenlere Göre'), [
            Column('reason', _('Neden')), Column('ip', _('Giren Adet'), 'int', True),
            Column('op', _('Çıkan Adet'), 'int', True), Column('ig', _('Giren Gram'), 'gram', True),
            Column('og', _('Çıkan Gram'), 'gram', True)], groups),
            Table(_('Hareketler'), [
                Column('date', _('Tarih'), 'datetime'), Column('product', _('Ürün')), Column('direction', _('Yön')),
                Column('reason', _('Neden')), Column('piece', _('Adet'), 'int'), Column('gram', _('Gram'), 'gram'),
                Column('user', _('Personel')), Column('note', _('Not'))], rows)],
        notes=[_('En yeni 5000 hareket gösterilir.')] if len(rows) == MAX_ROWS else [])


def detail_of(product, name):
    return getattr(product, name, None)


@report('stock_diamond', _lazy('Pırlanta Stok Raporu'), 'assets', dated=False, permission=PROFIT,
        description=_lazy('Karat, renk, berraklık ve sertifika ile pırlantalar'))
def stock_diamond(ctx):
    rows = stock_rows(ctx.store, product__material_type='DIAMOND')
    for row in rows:
        detail = detail_of(row['item'].product, 'diamond_detail')
        if detail:
            row.update(carat=detail.carat_weight, quality=' / '.join(filter(None, (
                detail.get_shape_display() if detail.shape else '', detail.color_grade, detail.clarity_grade))),
                certificate=' '.join(filter(None, (
                    detail.get_certificate_lab_display() if detail.certificate_lab not in (None, '', 'NONE') else '',
                    detail.certificate_no))), price=detail.sale_price, code=detail.sale_currency)
    return Report(
        cards=[Card(_('Adet'), total(rows, 'piece'), 'int'), Card(_('Maliyet Değeri'), total(rows, 'cost'))],
        tables=[Table(_('Pırlantalar'), [
            Column('product', _('Ürün')), Column('barcode', _('Barkod')), Column('carat', _('Karat (ct)'), 'fx'),
            Column('quality', _('Kesim / Renk / Berraklık')), Column('certificate', _('Sertifika')),
            Column('piece', _('Adet'), 'int', True), Column('cost', _('Maliyet Değeri'), 'money', True),
            Column('price', _('Satış Fiyatı'), 'fx'), Column('code', _('Para Birimi'))], rows)],
        notes=unknown_cost_note(rows))


@report('stock_watch', _lazy('Saat Stok Raporu'), 'assets', dated=False, permission=PROFIT,
        description=_lazy('Marka, model, referans ve seri no ile saatler'))
def stock_watch(ctx):
    rows = stock_rows(ctx.store, product__material_type='WATCH')
    for row in rows:
        detail = detail_of(row['item'].product, 'watch_detail')
        if detail:
            row.update(brand=str(detail.brand or ''), model=detail.model_name, reference=detail.reference_no,
                       serial=detail.serial_no, condition=detail.get_condition_display() if detail.condition else '',
                       price=detail.sale_price, code=detail.sale_currency)
    return Report(
        cards=[Card(_('Adet'), total(rows, 'piece'), 'int'), Card(_('Maliyet Değeri'), total(rows, 'cost'))],
        tables=[Table(_('Saatler'), [
            Column('product', _('Ürün')), Column('brand', _('Marka')), Column('model', _('Model')),
            Column('reference', _('Referans No')), Column('serial', _('Seri No')), Column('condition', _('Durum')),
            Column('piece', _('Adet'), 'int', True), Column('cost', _('Maliyet Değeri'), 'money', True),
            Column('price', _('Satış Fiyatı'), 'fx'), Column('code', _('Para Birimi'))], rows)],
        notes=unknown_cost_note(rows))
