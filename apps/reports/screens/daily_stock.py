"""Günlük Stok Hareketleri: günün açılışı, giriş ve çıkışları, kapanışı ve güncel stokla mutabakatı.

Miktarlar Dönem Stok Hareketi raporuyla aynı satırlardan (`movements`) gelir. Maliyet, her hareketin kendi
kaydındaki birim maliyetle hesaplanır.
"""
from collections import defaultdict
from datetime import datetime
from decimal import Decimal

from django.db.models import Case, Count, DecimalField, F, Q, Sum, When
from django.shortcuts import render
from django.urls import path
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy as _lazy
from django.views.decorators.http import require_GET

from apps.stock_management.models import StockSnapshot

from ..engine import ZERO, Context, dec
from ..pages import page_required, pick_store, stores_of
from ..profit import person
from ..stock import PIECE_MATERIALS, movements, snapshots, stock_value

MAX_LISTED = 2000
UNITS = ('pieces', 'gram', 'has', 'cost')
# Dört basamaklı birim maliyetlerin toplamında oluşan yuvarlama payı
TOLERANCE = Decimal('0.005')

REASONS = {
    'PURCHASE': _lazy('Satın Alma'), 'SALE': _lazy('Satış'), 'RETURN_IN': _lazy('Satış İadesi (Giriş)'),
    'RETURN_OUT': _lazy('Alış İadesi (Çıkış)'), 'ADJ_PLUS': _lazy('Manuel Stok Artırımı'),
    'ADJ_MINUS': _lazy('Manuel Stok Azaltımı'), 'INITIAL': _lazy('Açılış Sayımı'),
    'CUSTODY_2_STK': _lazy('Emanetten Stoğa Alındı'), 'CONV_OUT': _lazy('Dönüşüm (Çıkış)'),
    'CONV_IN': _lazy('Dönüşüm (Giriş)'), 'SCRAP_MELT': _lazy('Eritme / Fire'), 'REPAIR_IN': _lazy('Tamir (Giriş)'),
    'REPAIR_OUT': _lazy('Tamir (Çıkış)'), 'XFER_IN': _lazy('Mağazalar Arası Transfer (Giriş)'),
    'XFER_OUT': _lazy('Mağazalar Arası Transfer (Çıkış)'), 'PAYMENT_IN': _lazy('Ürün ile Tahsilat'),
    'PAYMENT_OUT': _lazy('Ürün ile Ödeme'),
}
SOURCES = {
    'process': _lazy('İşlem'), 'gold_purchase': _lazy('Altın Alımı'), 'initial': _lazy('Açılış Stoğu'),
    'initial_stock': _lazy('Açılış Stoğu'), 'count': _lazy('Stok Sayımı'), 'bracelet_add': _lazy('Bilezik Alımı'),
    'scrap_add': _lazy('Hurda Alımı'), 'scrap_delete': _lazy('Hurda Silme'), 'conversion': _lazy('Dönüşüm'),
    'customer_payment': _lazy('Ürün ile Tahsilat / Ödeme'), 'custody_to_stock_in': _lazy('Emanetten Stoğa Alma'),
    'scrap_workshop': _lazy('Atölyeye Gönderilen Hurda'), 'scrap_workshop_return': _lazy('Atölyeden Dönen Hurda'),
    'store_transfer': _lazy('Mağazalar Arası Transfer'),
    'store_transfer_reject': _lazy('Mağazalar Arası Transfer (Ret)'),
}
# Altında milyemin karşılığı olan ayar
KARATS = {333: 8, 375: 9, 416: 10, 417: 10, 585: 14, 750: 18, 875: 21, 916: 22, 995: 24, 999: 24, 1000: 24}


def is_reversal(source):
    source = source or ''
    return source.endswith('_cancel') or source.startswith('cancel_')


def source_name(source):
    if is_reversal(source):
        return _('İptal Kaydı')
    return str(SOURCES.get(source) or _('Sistem Kaydı'))


def karat_name(material, mileage):
    value = dec(mileage)
    if material in PIECE_MATERIALS or not value:
        return _('Ayarsız')
    text = f'{value.normalize():f}'
    karat = KARATS.get(int(value)) if material == 'GOLD' else None
    return _('%(karat)s Ayar (%(mileage)s)') % {'karat': karat, 'mileage': text} if karat else text


def bucket():
    return {'pieces': 0, 'gram': ZERO, 'has': ZERO, 'cost': ZERO}


def add(target, line, sign=1):
    for unit in UNITS:
        target[unit] += sign * line[unit]


def combined(*parts):
    """(işaret, kova) çiftlerinin toplamı."""
    result = bucket()
    for sign, part in parts:
        add(result, part, sign)
    return result


class Lines:
    """Bir stok durumunun kategori ve ayar kırılımı."""

    def __init__(self):
        self.total, self.gold = bucket(), ZERO
        self.categories, self.karats = defaultdict(bucket), defaultdict(bucket)

    def add(self, line, sign=1):
        add(self.total, line, sign)
        add(self.categories[line['category']], line, sign)
        add(self.karats[line['karat']], line, sign)
        if line['material'] == 'GOLD':
            self.gold += sign * line['has']

    @staticmethod
    def rows(groups):
        return [{'label': name, **line} for name, line in sorted(groups.items()) if any(line[unit] for unit in UNITS)]

    def shown(self):
        return {'total': self.total, 'gold': self.gold, 'categories': self.rows(self.categories),
                'karats': self.rows(self.karats)}


def valued(queryset):
    """Hareketlere miktar × birim maliyet ekler. Pırlanta ve saatte birim adettir, has değeri yoktur."""
    piece = Q(product__material_type__in=PIECE_MATERIALS)
    money = DecimalField(max_digits=24, decimal_places=6)
    return queryset.annotate(
        line_has=Case(When(piece, then=ZERO), default=F('quantity_gram') * F('unit_cost_hs'), output_field=money),
        line_cost=Case(When(piece, then=F('quantity_pieces') * F('unit_cost_eur')),
                       default=F('quantity_gram') * F('unit_cost_eur'), output_field=money))


def as_line(row, pieces, gram, has, cost):
    return {'pieces': pieces or 0, 'gram': dec(gram), 'has': dec(has), 'cost': dec(cost),
            'material': row['product__material_type'], 'category': row['product__category__name'] or _('Kategorisiz'),
            'karat': karat_name(row['product__material_type'], row['product__product_mileage'])}


def opening_lines(store, since):
    keys = ('product__material_type', 'product__category__name', 'product__product_mileage', 'direction')
    groups = valued(movements(store).filter(created_on__lt=since)).order_by().values(*keys).annotate(
        sum_pieces=Sum('quantity_pieces'), sum_gram=Sum('quantity_gram'), sum_has=Sum('line_has'),
        sum_cost=Sum('line_cost'), unpriced=Count('id', filter=Q(unit_cost_eur=0) | Q(unit_cost_eur__isnull=True)))
    return [(as_line(row, row['sum_pieces'], row['sum_gram'], row['sum_has'], row['sum_cost']),
             1 if row['direction'] == 'IN' else -1, row['unpriced']) for row in groups]


def day_lines(store, since, until):
    queryset = valued(movements(store).filter(created_on__gte=since, created_on__lt=until)).select_related(
        'product', 'product__category', 'created_by').order_by('created_on', 'id')
    items = list(queryset)
    # İptal kaydı, asıl hareketin numarasını taşır (bazı ekranlar başına "cancel_" ekler).
    references = {item.ref_id for item in items if item.ref_id}
    undone = set()
    if references:
        wanted = references | {f'cancel_{reference}' for reference in references}
        for ref_id, source, product in movements(store).filter(
                Q(ref_type__endswith='_cancel') | Q(ref_type__startswith='cancel_'), ref_id__in=wanted).values_list(
                'ref_id', 'ref_type', 'product_id'):
            undone.add((ref_id.removeprefix('cancel_'), product))
    rows = []
    for item in items:
        product = item.product
        line = as_line({'product__material_type': product.material_type,
                        'product__category__name': product.category.name if product.category else '',
                        'product__product_mileage': product.product_mileage},
                       item.quantity_pieces, item.quantity_gram, item.line_has, item.line_cost)
        reversal = is_reversal(item.ref_type)
        rows.append({**line, 'time': item.created_on, 'code': item.reason, 'reason': str(REASONS.get(item.reason) or _('Diğer Hareket')),
                     'incoming': item.direction == 'IN', 'product': product.name or '', 'barcode': product.barcode or '',
                     'user': person(item.created_by), 'source': source_name(item.ref_type), 'reversal': reversal,
                     'undone': not reversal and (item.ref_id, item.product_id) in undone})
    return rows


def live_lines(store):
    lines = []
    for item in snapshots(store):
        product = item.product
        has, cost = stock_value(item)
        lines.append(as_line({'product__material_type': product.material_type,
                              'product__category__name': product.category.name if product.category else '',
                              'product__product_mileage': product.product_mileage},
                             item.stock_pieces, item.stock_gram, has, cost))
    return lines


def deleted_stock(store):
    """Silinmiş ürünlerin kapanmamış stoğu: defterde durur, güncel stokta görünmez."""
    figures = StockSnapshot.objects.filter(
        store=store, product__is_deleted=True, product__is_currency=False).exclude(stock_pieces=0, stock_gram=0).aggregate(
        count=Count('id'), pieces=Sum('stock_pieces'), gram=Sum('stock_gram'))
    return figures if figures['count'] else None


def matches(line, chosen):
    return all(not value or line[key] == value for key, value in chosen.items())


def summary_cards(opening, moves, closing):
    cards = [{'kind': 'opening', 'label': _('Açılış'), 'line': opening}]
    groups = {}
    for move in moves:
        card = groups.setdefault((move['incoming'], move['reason']), {
            'kind': 'in' if move['incoming'] else 'out', 'label': move['reason'], 'line': bucket(), 'count': 0})
        add(card['line'], move)
        card['count'] += 1
    cards += [groups[key] for key in sorted(groups, key=lambda key: (not key[0], key[1]))]
    undone = sum(1 for move in moves if move['reversal'])
    if undone:
        cards.append({'kind': 'info', 'label': _('İptal Kaydı'), 'count': undone,
                      'note': _('Asıl hareketin tersi olarak listede yer alır')})
    return cards + [{'kind': 'closing', 'label': _('Kapanış'), 'line': closing}]


def build(store, user, day, chosen, reason=''):
    """Günün stok tablosu. Kategori ve ayar her bölümü, hareket türü yalnız gün içi listeyi daraltır."""
    since, until = Context(store, user, day, day).bounds
    before = opening_lines(store, since)
    all_moves = day_lines(store, since, until)
    today = day == timezone.localdate()
    live_all = live_lines(store) if today else []
    known = [line for line, _sign, _count in before] + all_moves + live_all
    options = {key: sorted({line[key] for line in known}) for key in ('category', 'karat')}

    opening, closing, live, unpriced = Lines(), Lines(), Lines(), 0
    for line, sign, count in before:
        if matches(line, chosen):
            opening.add(line, sign)
            closing.add(line, sign)
            unpriced += count
    moves = [move for move in all_moves if matches(move, chosen)]
    came, went = bucket(), bucket()
    for move in moves:
        closing.add(move, 1 if move['incoming'] else -1)
        add(came if move['incoming'] else went, move)
    listed = [move for move in moves if not reason or move['code'] == reason]
    listed_in, listed_out = bucket(), bucket()
    for move in listed:
        add(listed_in if move['incoming'] else listed_out, move)

    result = {
        'day': day, 'is_today': today, 'opening': opening.shown(), 'closing': closing.shown(),
        'options': options, 'reasons': sorted({(move['code'], move['reason']) for move in all_moves}, key=lambda r: r[1]),
        'cards': summary_cards(opening.total, moves, closing.total), 'moves': listed[:MAX_LISTED], 'move_count': len(listed),
        'listed_in': listed_in, 'listed_out': listed_out, 'reversals': sum(1 for move in listed if move['reversal']),
        'came': came, 'went': went, 'unpriced': unpriced}
    if today:
        for line in live_all:
            if matches(line, chosen):
                live.add(line)
        difference = combined((1, live.total), (-1, closing.total))
        names = sorted(set(live.categories) | set(closing.categories))
        rows = []
        for name in names:
            book, now = closing.categories[name], live.categories[name]
            gap = combined((1, now), (-1, book))
            if gap['pieces'] or abs(gap['gram']) > TOLERANCE:
                rows.append({'label': name, 'book': book['gram'], 'live': now['gram'], 'gram': gap['gram'],
                             'pieces': gap['pieces']})
        result.update(live=live.total, difference=difference, gaps=rows, balanced=not rows,
                      deleted=deleted_stock(store) if rows else None)
    return result


@page_required('daily_stock')
@require_GET
def index(request):
    store, today = pick_store(request), timezone.localdate()
    context = {'store': store, 'stores': stores_of(request.user), 'today': today, 'day': today}
    try:
        day = datetime.strptime(request.GET.get('date') or f'{today:%Y-%m-%d}', '%Y-%m-%d').date()
        if day > today:
            context['error'] = _('İleri bir tarih seçilemez.')
    except ValueError:
        day, context['error'] = today, _('Tarih geçersiz.')
    if store is None:
        context['error'] = _('Kullanıcıya bağlı mağaza bulunamadı.')
    if 'error' not in context:
        chosen = {key: request.GET.get(key) or '' for key in ('category', 'karat')}
        reason = request.GET.get('reason') or ''
        report = build(store, request.user, day, chosen, reason)
        context.update(report, chosen=chosen, reason=reason, ready=True,
                       symbol=Context(store, request.user, day, day).symbol,
                       reason_name=REASONS.get(reason, ''))
    return render(request, 'management/reports/daily_stock.html', context)


urlpatterns = [
    path('daily-stock/', index, name='daily_stock'),
]
