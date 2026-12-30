"""Patron Ekranı'nın verisi. Hesap kuralları profit, stock, cash ve parties modüllerinden gelir.

Uçlar ham sayı döner (Decimal → float yalnız en sonda, plain() içinde); sayı biçimini ekran verir.
Bilinmeyen değer 0 değil None'dır.
"""
from collections import OrderedDict
from datetime import date, timedelta
from decimal import Decimal

from django.db.models import Count, DecimalField, F, IntegerField, Max, Min, Q, Sum
from django.db.models.functions import Coalesce
from django.utils import timezone
from django.utils.translation import gettext as _

from apps.banking.models import DailyCashClose
from apps.customer_orders.models import KARATS
from apps.gold_purchases.models import GoldPurchases
from apps.process.models import Payment, Process
from apps.stock_management.models import StockLedger
from apps.store_transfers.models import StoreTransfer

from . import cash
from .engine import ZERO, Context, PeriodError, day_start, dec, format_number, parse_period, ratio
from .operations import custody_lines
from .parties import customer_balances, order_balances, supplier_balances, unit_totals
from .profit import SCRAP, category_name, goods, group_sales, net_amount, person, sale_figures
from .profit import sale_row, supplier_name, total
from .stock import PIECE_MATERIALS, movements, stock_rows

PERIODS = ('today', 'yesterday', 'week', 'month', 'year')
TREND_DAYS = 14
SPEED_DAYS = 30
FAST_DAYS, REORDER_DAYS, OVERSTOCK_DAYS = 15, 30, 180
STALE_DAYS, SCRAP_DAYS, SCRAP_WINDOW = 365, 60, 90
RATIO_LIMIT, TRANSFER_DAYS, UNMATCHED_DAYS = 5, 2, 7
YEAR_DAYS, DORMANT_DAYS, REGULAR_VISITS = 365, 90, 4
SUPPLIER_DAYS = 90
MEMBER_LIMIT = 200
COLORS = ('#16a34a', '#2563eb', '#7c3aed', '#b8860b', '#0d9488', '#ea580c', '#64748b', '#dc2626')


def plain(value):
    """JSON'a giden hâli."""
    if isinstance(value, Decimal):
        return round(float(value), 4)
    if isinstance(value, dict):
        return {key: plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [plain(item) for item in value]
    return value


def day_text(value):
    if value is None:
        return ''
    if not type(value) is date:
        value = timezone.localtime(value)
    return value.strftime('%d.%m.%Y')


def period_of(params):
    """(ilk gün, son gün, ad)."""
    today, name = timezone.localdate(), params.get('period') or 'today'
    if name == 'custom':
        if not params.get('start') or not params.get('end'):
            raise PeriodError(_('Özel aralık için iki tarih de seçilmelidir.'))
        start, end = parse_period(params)
        return start, end, f'{day_text(start)} – {day_text(end)}'
    if name not in PERIODS:
        raise PeriodError(_('Tarih aralığı geçersiz.'))
    yesterday = today - timedelta(days=1)
    return {
        'today': (today, today, _('Bugün')),
        'yesterday': (yesterday, yesterday, _('Dün')),
        'week': (today - timedelta(days=today.weekday()), today, _('Bu Hafta')),
        'month': (today.replace(day=1), today, _('Bu Ay')),
        'year': (today.replace(month=1, day=1), today, _('Bu Yıl')),
    }[name]


def year_back(day):
    try:
        return day.replace(year=day.year - 1)
    except ValueError:
        return day.replace(year=day.year - 1, day=28)


def shifted(ctx, start, end):
    return Context(ctx.store, ctx.user, start, end)


def change(now, before):
    """Yüzde değişim; önceki dönem boşsa oran yoktur."""
    now, before = dec(now), dec(before)
    return (now - before) / abs(before) * 100 if before else None


def add(values):
    """Bilinen değerlerin toplamı; hiçbiri bilinmiyorsa None."""
    known = [value for value in values if value is not None]
    return sum(known, ZERO) if known else None


def receipts(rows):
    """Fiş sayısı. Numarasız satır kendi başına bir fiştir."""
    return len({row['no'] or index for index, row in enumerate(rows)})


# ---------------------------------------------------------------- satışlar

def summary(rows):
    """sale_row / slim_rows satırlarından dönem toplamı."""
    known = [row for row in rows if row['profit'] is not None]
    known_hs = [row for row in rows if row['profit_hs'] is not None]
    count = receipts(rows)
    revenue, sold_hs = total(rows, 'revenue'), total(rows, 'sold_hs')
    profit = total(known, 'profit')
    return {
        'sales': revenue, 'sales_hs': sold_hs, 'profit': profit, 'profit_hs': total(known_hs, 'profit_hs'),
        'cost': total(known, 'cost'), 'cost_hs': total(known_hs, 'cost_hs'),
        'margin': ratio(profit, total(known, 'revenue')), 'lines': len(rows), 'count': count,
        'basket': revenue / count if count else None, 'basket_hs': sold_hs / count if count else None,
        'customers': len({row['customer_id'] for row in rows if row['customer_id']}),
        'unknown_cost': sum(1 for row in rows if row['profit'] is None and row['revenue']),
    }


def slim_rows(ctx):
    """Karşılaştırma dönemleri için ürün bilgisi olmadan satış satırları."""
    rows = []
    for process in goods(ctx).filter(transaction_type='SALE').select_related(None).only(
            'process_no', 'amount', 'vat_amount', 'cost_amount_eur', 'cost_amount_hs', 'price_hs', 'gross_profit',
            'customer_id', 'date').iterator(chunk_size=2000):
        revenue, cost, profit, cost_hs, profit_hs = sale_figures(process)
        rows.append({'no': process.process_no, 'date': process.date, 'customer_id': process.customer_id,
                     'revenue': revenue, 'cost': cost, 'profit': profit, 'cost_hs': cost_hs, 'profit_hs': profit_hs,
                     'sold_hs': dec(process.price_hs)})
    return rows


def process_rows(ctx):
    """(satışlar, alışlar, iadeler). Alış ve iade satırında kâr yoktur."""
    scrap = set(goods(ctx).filter(SCRAP).values_list('pk', flat=True))
    groups = {'SALE': [], 'PURCHASE': [], 'RETURN': []}
    for process in goods(ctx).filter(transaction_type__in=groups).order_by('date'):
        row = sale_row(process)
        row.update(process=process, customer_id=process.customer_id, employee_id=process.employee_id,
                   scrap=process.pk in scrap, gram=dec(process.gram), piece=process.piece or 0,
                   amount=dec(process.amount), store_id=str(ctx.store.pk))
        groups[process.transaction_type].append(row)
    return groups['SALE'], groups['PURCHASE'], groups['RETURN']


def cancelled(ctx):
    return ctx.in_period(Process.objects.filter(
        store=ctx.store, is_status='CANCELED', bank_account__isnull=True)).exclude(product__is_currency=True)


def picture(field):
    """Yüklenmiş resmin adresi; hazır gelen boş resimler gösterilmez."""
    return field.url if field and not field.name.startswith('default/') else ''


def by_day(rows, start, end):
    days = OrderedDict()
    day = start
    while day <= end:
        days[day] = {'date': day.strftime('%d.%m.'), 'sales': ZERO, 'sales_hs': ZERO, 'profit': ZERO, 'profit_hs': ZERO}
        day += timedelta(days=1)
    for row in rows:
        line = days[timezone.localtime(row['date']).date()]
        for key, name in (('sales', 'revenue'), ('sales_hs', 'sold_hs'), ('profit', 'profit'), ('profit_hs', 'profit_hs')):
            line[key] += row[name] or ZERO
    return list(days.values())


def collections(ctxs):
    """Dönemde kasaya giren ödemeler, ana para birimi karşılığıyla. Hesaplar arası virman tahsilat değildir."""
    sums = {}
    for ctx in ctxs:
        queryset = ctx.in_period(cash.payments(ctx)).filter(
            is_output=False, payment_type__in=('CASH', 'CREDIT_CARD', 'TRANSFER')).exclude(process_no__startswith='V-')
        for row in queryset.values('payment_type', 'bank_account__currency').annotate(money=Sum('amount')).order_by():
            foreign = row['bank_account__currency'] not in (None, '', ctx.currency)
            key = 'FOREIGN' if foreign else row['payment_type']
            sums[key] = sums.get(key, ZERO) + dec(row['money'])
        for move in cash.book_moves(ctx):
            if move.is_order and not move.is_output and not move.is_undone:
                key = move.payment_type if move.bank_account.currency == ctx.currency else 'FOREIGN'
                sums[key] = sums.get(key, ZERO) + move.amount
    names = dict(Payment.PAYMENT_TYPE_CHOICES, FOREIGN=_('Döviz'))
    colors = {'CASH': '#16a34a', 'CREDIT_CARD': '#2563eb', 'TRANSFER': '#7c3aed', 'FOREIGN': '#b8860b'}
    whole = sum(sums.values(), ZERO)
    return {'total': whole, 'items': [
        {'label': str(names[key]), 'value': value, 'color': colors[key], 'pct': ratio(value, whole)}
        for key, value in sorted(sums.items(), key=lambda item: -item[1]) if value]}


def category_items(rows, key):
    """Halka grafiği: en büyük altı kategori ve kalanı."""
    groups = [(line['name'], line[key]) for line in group_sales(rows, 'category') if line[key] > 0]
    groups.sort(key=lambda item: -item[1])
    if len(groups) > 7:
        groups = groups[:6] + [(_('Diğer'), sum((value for _name, value in groups[6:]), ZERO))]
    whole = sum((value for _name, value in groups), ZERO)
    return {'total': whole, 'items': [{'label': name, 'value': value, 'color': COLORS[index], 'pct': ratio(value, whole)}
                                      for index, (name, value) in enumerate(groups)]}


def product_lists(rows):
    groups = {}
    for row in rows:
        line = groups.setdefault(row['product'], {
            'name': row['product'] or _('Belirtilmemiş'), 'image': '', 'piece': 0, 'lines': 0, 'sales': ZERO,
            'sales_hs': ZERO, 'profit': None, 'profit_hs': None})
        line['lines'] += 1
        line['piece'] += row['piece']
        line['sales'] += row['revenue']
        line['sales_hs'] += row['sold_hs']
        line['profit'] = add((line['profit'], row['profit']))
        line['profit_hs'] = add((line['profit_hs'], row['profit_hs']))
        product = row['process'].product
        line['image'] = line['image'] or (picture(product.image) if product else '')
    lines = list(groups.values())
    earning = sorted((line for line in lines if line['profit'] is not None), key=lambda line: -line['profit'])
    best = [line for line in earning if line['profit'] > 0][:5]
    return {'top': sorted(lines, key=lambda line: -line['sales'])[:1], 'best': best,
            'least': [line for line in reversed(earning) if line not in best][:5]}


def staff_table(sales, purchases, returns, cancels):
    lines = {}

    def line_of(user):
        return lines.setdefault(user.pk if user else None, {
            'name': person(user) or _('Belirtilmemiş'), 'avatar': picture(user.avatar) if user else '', 'rows': [],
            'scrap': ZERO, 'purchase': ZERO, 'purchase_count': 0, 'return': ZERO, 'return_count': 0, 'cancel': 0})

    for row in sales:
        line_of(row['process'].employee)['rows'].append(row)
    for row in purchases:
        line = line_of(row['process'].employee)
        line['purchase'] += row['amount']
        line['purchase_count'] += 1
        if row['scrap']:
            line['scrap'] += row['gram']
    for row in returns:
        line = line_of(row['process'].employee)
        line['return'] += row['amount']
        line['return_count'] += 1
    for process in cancels:
        line_of(process.employee)['cancel'] += 1
    result = []
    for line in lines.values():
        figures = summary(line.pop('rows'))
        result.append({**line, **{key: figures[key] for key in (
            'sales', 'sales_hs', 'profit', 'profit_hs', 'count', 'basket', 'basket_hs')}})
    return sorted(result, key=lambda line: (-line['sales'], line['name']))


def fineness_karat(product):
    value = dec(product.product_mileage) or dec(product.gold_rate)
    value = value * 1000 if ZERO < value <= 1 else value
    return next((karat for karat, mill in KARATS.items() if mill == value), None)


def karat_of(process):
    product = process.product
    if product and product.material_type != 'GOLD':
        return None
    return process.karat or (fineness_karat(product) if product else None)


def is_single_piece(product):
    """Barkodlu tek parça ürün (külçe ve hurda değil)."""
    return bool(product and product.barcode and not product.is_scrap and not product.is_gram_bullion)


def breakdown(rows):
    """Ürün ve ayar bazında döküm; barkodlu parçalar ürün adının altında toplanır."""
    def empty(label, karat):
        return {'label': label, 'karat': karat, 'piece': 0, 'gram': ZERO, 'hs': ZERO, 'money': ZERO}

    def put(line, row):
        line['piece'] += row['piece']
        line['gram'] += row['gram']
        line['hs'] += row['sold_hs']
        line['money'] += row['revenue']

    products, karats, whole = {}, {}, empty('', None)
    for row in rows:
        karat, product = karat_of(row['process']), row['process'].product
        key = (row['product'], karat)
        if key not in products:
            products[key] = {**empty(row['product'] or _('Belirtilmemiş'), karat), 'members': [], 'member_count': 0}
        if karat not in karats:
            karats[karat] = empty('', karat)
        line = products[key]
        for target in (line, karats[karat], whole):
            put(target, row)
        if is_single_piece(product):
            line['member_count'] += 1
            if len(line['members']) < MEMBER_LIMIT:
                member = {**empty(category_name(row['process']), karat), 'code': product.barcode}
                put(member, row)
                line['members'].append(member)
    return {'products': sorted(products.values(), key=lambda line: -line['money']),
            'karats': sorted(karats.values(), key=lambda line: (line['karat'] is None, -(line['karat'] or 0))),
            'total': whole, 'lines': len(rows)}


def expense_groups(ctxs):
    groups = {}
    for ctx in ctxs:
        for line in cash.expenses(ctx).tables[0].rows:
            if line['expense']:
                groups[line['name']] = groups.get(line['name'], ZERO) + line['expense']
    return [{'name': name, 'value': value} for name, value in sorted(groups.items(), key=lambda item: -item[1])]


def day_close(ctxs):
    """Kasa sayımları, stok düzeltmeleri ve şubeler arası transferler."""
    counts, pieces, gram, sent, waiting = {}, 0, ZERO, 0, 0
    for ctx in ctxs:
        for row in DailyCashClose.objects.filter(store=ctx.store, date__range=(ctx.start, ctx.end)).select_related(
                'bank_account'):
            line = counts.setdefault(row.bank_account.currency, {
                'code': row.bank_account.currency, 'system': ZERO, 'counted': ZERO, 'difference': ZERO, 'closes': 0,
                'off': 0})
            line['closes'] += 1
            line['off'] += 1 if row.difference else 0
            line['system'] += dec(row.system_balance)
            line['counted'] += dec(row.physical_count)
            line['difference'] += dec(row.difference)
        for row in adjustments(ctx):
            sign = 1 if row['reason'] == StockLedger.Reason.ADJUSTMENT_PLUS else -1
            pieces += sign * (row['pieces'] or 0)
            gram += sign * dec(row['gram'])
        sent += ctx.in_period(StoreTransfer.objects.filter(source_store=ctx.store), 'dispatched_at').count()
        waiting += StoreTransfer.objects.filter(destination_store=ctx.store,
                                                status=StoreTransfer.Status.IN_TRANSIT).count()
    return {'counts': sorted(counts.values(), key=lambda line: line['code']), 'pieces': pieces, 'gram': gram,
            'sent': sent, 'waiting': waiting}


def adjustments(ctx):
    reasons = (StockLedger.Reason.ADJUSTMENT_PLUS, StockLedger.Reason.ADJUSTMENT_MINUS)
    return ctx.in_period(StockLedger.objects.filter(
        store=ctx.store, reason__in=reasons, product__is_currency=False), 'created_on').order_by().values('reason').annotate(
        lines=Count('id'), pieces=Sum('quantity_pieces'), gram=Sum('quantity_gram'))


def performance(ctxs):
    first = ctxs[0]
    start, end = first.start, first.end
    days = (end - start).days + 1
    sales, purchases, returns, cancels, before, last_year, trend_rows, shelves = [], [], [], [], [], [], [], []
    trend_start = end - timedelta(days=6)
    for ctx in ctxs:
        own_sales, own_purchases, own_returns = process_rows(ctx)
        sales += own_sales
        purchases += own_purchases
        returns += own_returns
        cancels += cancelled(ctx).select_related('employee')
        before += slim_rows(shifted(ctx, start - timedelta(days=days), start - timedelta(days=1)))
        last_year += slim_rows(shifted(ctx, year_back(start), year_back(end)))
        trend_rows += slim_rows(shifted(ctx, trend_start, end))
        shelves.append(shelf(ctx))
    now, previous, yearly = summary(sales), summary(before), summary(last_year)
    compare = {key: {'previous': change(now[key], previous[key]), 'year': change(now[key], yearly[key])}
               for key in ('sales', 'sales_hs', 'profit', 'profit_hs', 'count', 'customers')}
    for key in ('basket', 'basket_hs'):
        compare[key] = {'previous': change(now[key], previous[key]) if now[key] is not None else None}
    scrap = [row for row in purchases if row['scrap']]
    expenses = expense_groups(ctxs)
    expense = total(expenses, 'value')
    net = now['profit'] - expense
    losses = [row for row in sales if row['profit'] is not None and row['profit'] < 0]
    staff = staff_table(sales, purchases, returns, cancels)
    stale = [bucket for part in shelves for bucket in part['aging']['buckets'] if bucket['days'] == STALE_DAYS]
    rate = first.has_rate
    return {
        'totals': now, 'compare': compare, 'days': days,
        'daily': {'profit': now['profit'] / days, 'profit_hs': now['profit_hs'] / days},
        'documents': len({row['no'] or row['process'].pk for row in sales + purchases + returns}),
        'scrap': {'hs': total(scrap, 'sold_hs'), 'gram': total(scrap, 'gram'), 'money': total(scrap, 'amount'),
                  'count': receipts(scrap)},
        'stock': {'cost': add(part['cost'] for part in shelves), 'market': add(part['market'] for part in shelves),
                  'unknown': sum(part['unknown'] for part in shelves), 'has': sum((part['has'] for part in shelves), ZERO)},
        'stale': {'count': sum(bucket['count'] for bucket in stale), 'hs': total(stale, 'hs'), 'cost': total(stale, 'cost')},
        'payments': collections(ctxs),
        'categories': {'money': category_items(sales, 'revenue'), 'has': category_items(sales, 'sold_hs')},
        'products': product_lists(sales), 'staff': staff,
        'staff_total': {'people': sum(1 for line in staff if line['count'] or line['purchase_count']),
                        'purchase': total(purchases, 'amount'), 'purchase_hs': total(purchases, 'sold_hs'),
                        'purchase_count': len(purchases), 'cancel': len(cancels), 'return': total(returns, 'amount'),
                        'return_count': len(returns)},
        'control': {'loss_count': len(losses), 'loss': total(losses, 'profit'), 'return_count': len(returns),
                    'return': total(returns, 'amount'), 'cancel': len(cancels)},
        'expense': {'total': expense, 'hs': expense / rate if rate else None, 'groups': expenses,
                    'ratio': ratio(expense, now['sales']), 'net': net, 'net_hs': net / rate if rate else None,
                    'net_margin': ratio(net, now['sales'])},
        'trend': by_day(trend_rows, trend_start, end), 'close': day_close(ctxs),
        'sold': breakdown(sales), 'bought': breakdown(purchases),
    }


def branches(ctxs):
    """Şube karşılaştırması. Para birimi farklı şubeler tek toplamda buluşmaz."""
    lines, series = [], []
    trend_start = ctxs[0].end - timedelta(days=TREND_DAYS - 1)
    for ctx in ctxs:
        days = (ctx.end - ctx.start).days + 1
        sales, purchases, returns = process_rows(ctx)
        now = summary(sales)
        before = summary(slim_rows(shifted(ctx, ctx.start - timedelta(days=days), ctx.start - timedelta(days=1))))
        part = shelf(ctx)
        lines.append({
            'id': str(ctx.store.pk), 'title': str(ctx.store.title), 'symbol': ctx.symbol, **now, 'before': before,
            'change': change(now['sales'], before['sales']), 'change_hs': change(now['sales_hs'], before['sales_hs']),
            'stock': part['cost'], 'stock_days': stock_days(part), 'scrap': total([r for r in purchases if r['scrap']], 'gram'),
            'return_count': len(returns), 'cancel': cancelled(ctx).count()})
        series.append({'id': str(ctx.store.pk), 'title': str(ctx.store.title), 'symbol': ctx.symbol,
                       'days': by_day(slim_rows(shifted(ctx, trend_start, ctx.end)), trend_start, ctx.end)})
    lines.sort(key=lambda line: -line['sales_hs'])
    whole = None
    if len({ctx.currency for ctx in ctxs}) == 1:
        whole = {key: add(line[key] for line in lines) for key in (
            'sales', 'sales_hs', 'profit', 'profit_hs', 'count', 'stock', 'scrap', 'return_count', 'cancel')}
        whole['basket'] = whole['sales'] / whole['count'] if whole['count'] else None
        whole['basket_hs'] = whole['sales_hs'] / whole['count'] if whole['count'] else None
        for key, name in (('sales', 'change'), ('sales_hs', 'change_hs')):
            whole[name] = change(whole[key], sum((line['before'][key] for line in lines), ZERO))
    insights = branch_insights(lines, same_currency=whole is not None)
    for line in lines:
        del line['before']
    return {'branches': lines, 'total': whole, 'series': series, 'days': TREND_DAYS, 'insights': insights}


def branch_insights(lines, same_currency):
    result = []

    def compare(key, label, unit):
        known = sorted((line for line in lines if line[key] is not None), key=lambda line: -line[key])
        if len(known) < 2 or known[0][key] <= 0:
            return
        best, worst = known[0], known[-1]
        values = {'label': label, 'best': best['title'], 'value': f'{format_number(best[key], 2)} {unit}',
                  'worst': worst['title']}
        if worst[key] <= 0:
            text = _('%(label)s: %(best)s %(value)s; %(worst)s bu dönemde artıya geçmedi.') % values
        else:
            values['pct'] = format_number(change(best[key], worst[key]), 1)
            text = _('%(label)s: %(best)s %(value)s ile önde; %(worst)s şubesinden %(pct)s %% daha yüksek.') % values
        result.append({'level': 'info', 'text': text})

    compare('sales_hs', _('Satış hacmi (has)'), 'g')
    if same_currency:
        compare('profit', _('Kâr'), lines[0]['symbol'])
        compare('basket', _('Ortalama sepet'), lines[0]['symbol'])
    slow = sorted((line for line in lines if line['stock_days']), key=lambda line: -line['stock_days'])
    if len(slow) > 1:
        result.append({'level': 'warn', 'text': _('Stoğu en yavaş dönen şube: %(store)s (%(days)s gün).') % {
            'store': slow[0]['title'], 'days': slow[0]['stock_days']}})
    return result


# ---------------------------------------------------------------- stok

def stock_days(part):
    days = [line['days'] for line in part['turnover'] if line['days'] is not None]
    return round(sum(days) / len(days)) if days else None


def shelf(ctx, detailed=False):
    """Eldeki stok, bekleme süresi ve devir hızı."""
    today = timezone.localdate()
    since = day_start(today - timedelta(days=SPEED_DAYS - 1))
    sale = Q(reason=StockLedger.Reason.SALE)
    recent = sale & Q(created_on__gte=since)
    moves = {row['product_id']: row for row in movements(ctx.store).order_by().values('product_id').annotate(
        last_sale=Max('created_on', filter=sale), first_in=Min('created_on', filter=Q(direction='IN')),
        pieces=Coalesce(Sum('quantity_pieces', filter=recent), 0, output_field=IntegerField()),
        gram=Coalesce(Sum('quantity_gram', filter=recent), ZERO, output_field=DecimalField(max_digits=20, decimal_places=4)))}
    rows = stock_rows(ctx.store)
    rate = ctx.has_rate
    buckets = [{'days': low, 'until': high, 'count': 0, 'hs': ZERO, 'cost': ZERO}
               for low, high in ((0, 30), (30, 90), (90, 180), (180, 365), (365, None))]
    items, no_reference = [], 0
    for row in rows:
        product = row['item'].product
        move = moves.get(product.pk) or {}
        row['by_piece'] = (row['material'] in PIECE_MATERIALS or is_single_piece(product) or not row['gram'])
        row['sold'] = Decimal(move.get('pieces') or 0) if row['by_piece'] else dec(move.get('gram'))
        row['stock'] = Decimal(row['piece'] or 0) if row['by_piece'] else row['gram']
        row['market'] = row['has'] * rate if row['material'] == 'GOLD' and rate else (
            None if row['material'] == 'GOLD' else row['cost'])
        reference = move.get('last_sale') or move.get('first_in')
        row['idle'] = max((today - timezone.localtime(reference).date()).days, 0) if reference else None
        row['seen'] = 'sale' if move.get('last_sale') else 'in'
        if row['idle'] is None:
            no_reference += 1
            continue
        bucket = next(b for b in buckets if row['idle'] >= b['days'] and (b['until'] is None or row['idle'] < b['until']))
        bucket['count'] += 1
        bucket['hs'] += row['has']
        bucket['cost'] += row['cost'] or ZERO
        items.append(row)
    # Satılıp stoğu biten parçalar elde yoktur ama kategorinin satış hızına girer.
    here = {row['item'].product_id for row in rows}
    gone = {key: move for key, move in moves.items() if key not in here and (move['pieces'] or move['gram'])}
    result = {'rows': rows, 'cost': add(row['cost'] for row in rows), 'market': add(row['market'] for row in rows),
              'has': total(rows, 'has'), 'unknown': sum(1 for row in rows if row['cost'] is None),
              'aging': {'buckets': buckets, 'unknown': no_reference}, 'gone': gone}
    result['turnover'] = turnover(rows, sold_out_products(gone))
    if detailed:
        items.sort(key=lambda row: (-row['idle'], -(row['cost'] or ZERO)))
        result['aging']['items'] = [{
            'name': row['product'], 'code': row['barcode'] or '', 'category': row['category'], 'idle': row['idle'],
            'seen': row['seen'], 'stock': row['stock'], 'unit': 'piece' if row['by_piece'] else 'gram',
            'cost': row['cost'], 'hs': row['has']} for row in items[:15]]
    return result


def sold_out_products(gone):
    from apps.products.models import Products
    lines = []
    for product in Products.objects.filter(pk__in=gone).select_related('category'):
        move = gone[product.pk]
        by_piece = product.material_type in PIECE_MATERIALS or is_single_piece(product) or not move['gram']
        lines.append({'product': product.name, 'single': is_single_piece(product), 'pk': product.pk, 'by_piece': by_piece,
                      'category': product.category.name if product.category else _('Kategorisiz'),
                      'sold': Decimal(move['pieces']) if by_piece else dec(move['gram'])})
    return lines


def turnover(rows, sold_out):
    groups = {}
    for row in rows:
        line = groups.setdefault(row['category'], {'name': row['category'], 'kinds': 0, 'hs': ZERO, 'cost': ZERO,
                                                   'pieces': 0, 'stock': {True: ZERO, False: ZERO},
                                                   'sold': {True: ZERO, False: ZERO}})
        line['kinds'] += 1
        line['pieces'] += 1 if row['by_piece'] else 0
        line['hs'] += row['has']
        line['cost'] += row['cost'] or ZERO
        line['stock'][row['by_piece']] += row['stock']
        line['sold'][row['by_piece']] += row['sold']
    for row in sold_out:
        if row['category'] in groups:
            groups[row['category']]['sold'][row['by_piece']] += row['sold']
    result = []
    for line in groups.values():
        by_piece = line['pieces'] * 2 >= line['kinds']
        stock, speed = line['stock'][by_piece], line['sold'][by_piece] / SPEED_DAYS
        result.append({'name': line['name'], 'kinds': line['kinds'], 'stock': stock, 'speed': speed or None,
                       'unit': 'piece' if by_piece else 'gram', 'days': round(stock / speed) if speed else None,
                       'hs': line['hs'], 'cost': line['cost']})
    return sorted(result, key=lambda line: (line['days'] is None, -(line['days'] or 0), -line['cost']))


def suggestions(part):
    """Satış hızına göre ne alınmalı. Barkodlu tek parçalar ürün adıyla birlikte sayılır."""
    groups = {}
    for row in part['rows']:
        single = is_single_piece(row['item'].product)
        line = groups.setdefault((single, row['product'] if single else row['item'].product_id), {
            'name': row['product'], 'by_piece': row['by_piece'], 'stock': ZERO, 'sold': ZERO, 'idle': None})
        line['stock'] += row['stock']
        line['sold'] += row['sold']
        if row['idle'] is not None:
            line['idle'] = row['idle'] if line['idle'] is None else min(line['idle'], row['idle'])
    for row in sold_out_products(part['gone']):
        key = (row['single'], row['product'] if row['single'] else row['pk'])
        line = groups.setdefault(key, {'name': row['product'], 'by_piece': row['by_piece'], 'stock': ZERO, 'sold': ZERO,
                                       'idle': None})
        line['sold'] += row['sold']
    fast, reorder, over = [], [], []
    for line in groups.values():
        unit, places = (_('adet'), 0) if line['by_piece'] else ('g', 3)
        values = {'days': SPEED_DAYS, 'sold': f'{format_number(line["sold"], places)} {unit}',
                  'stock': f'{format_number(line["stock"], places)} {unit}', 'idle': line['idle']}
        item = {'name': line['name'], 'left': None, 'level': '', 'need': ''}
        if not line['sold']:
            item['reason'] = (_('Son %(days)s günde hiç satılmadı; en son hareketi %(idle)s gün önce.') if line['idle'] is not None
                              else _('Son %(days)s günde hiç satılmadı ve stok hareketi kaydı yok.')) % values
            over.append((line['idle'] or 0, item))
            continue
        speed = line['sold'] / SPEED_DAYS
        left = item['left'] = round(line['stock'] / speed)
        values['left'] = format_number(left, 0)
        if left >= OVERSTOCK_DAYS:
            item['reason'] = _('Stok %(stock)s; son %(days)s günün hızıyla yaklaşık %(left)s gün yeter.') % values
            over.append((left, item))
        elif left <= REORDER_DAYS:
            need = speed * REORDER_DAYS
            item['need'] = f'{format_number(need, places)} {unit}'
            item['level'] = 'high' if left <= FAST_DAYS else 'mid'
            item['reason'] = _('Son %(days)s günde %(sold)s satıldı, stok %(stock)s; bu hızla yaklaşık %(left)s gün yeter.') % values
            (fast if left <= FAST_DAYS else reorder).append((-left, item))
    return {name: {'count': len(rows), 'items': [item for _rank, item in sorted(rows, key=lambda r: -r[0])[:10]]}
            for name, rows in (('fast', fast), ('reorder', reorder), ('over', over))}


def supplier_results(ctx):
    """Son 90 günde tedarikçiden giren barkodlu ürünlerin satışa dönüşü."""
    today = timezone.localdate()
    latest = {}
    for row in GoldPurchases.objects.filter(
            store=ctx.store, is_deleted=False, supplier__isnull=False, product__isnull=False,
            created_on__gte=day_start(today - timedelta(days=SUPPLIER_DAYS - 1))).select_related('supplier').order_by('-created_on'):
        latest.setdefault(row.product_id, row)
    if not latest:
        return []
    moves = {row['product_id']: row for row in movements(ctx.store).filter(
        created_on__gte=day_start(today - timedelta(days=SUPPLIER_DAYS - 1)),
        reason__in=('SALE', 'RETURN_OUT')).order_by().values('product_id').annotate(
        sold=Max('created_on', filter=Q(reason='SALE')), back=Max('created_on', filter=Q(reason='RETURN_OUT')))}
    groups = {}
    for product_id, entry in latest.items():
        line = groups.setdefault(entry.supplier_id, {'name': supplier_name(entry.supplier), 'count': 0, 'sold': 0,
                                                     'days': 0, 'returned': 0})
        move = moves.get(product_id) or {}
        line['count'] += 1
        if move.get('sold') and move['sold'] >= entry.created_on:
            line['sold'] += 1
            line['days'] += (move['sold'] - entry.created_on).days
        elif move.get('back') and move['back'] >= entry.created_on:
            line['returned'] += 1
    for line in groups.values():
        line['pct'], line['return_pct'] = ratio(line['sold'], line['count']), ratio(line['returned'], line['count'])
        line['days'] = Decimal(line['days']) / line['sold'] if line['sold'] else None
    return sorted(groups.values(), key=lambda line: (-line['pct'], -line['count']))[:8]


def risks(ctx, part):
    today = timezone.localdate()
    alerts = []

    def alert(kind, level, title, detail, value='', who='', day=None):
        alerts.append({'kind': kind, 'level': level, 'title': title, 'detail': detail, 'value': value, 'who': who,
                       'date': day_text(day)})

    def money(value):
        return f'{format_number(value, 2)} {ctx.symbol}'

    for row in DailyCashClose.objects.filter(store=ctx.store, date__range=(ctx.start, ctx.end)).exclude(
            difference=0).select_related('bank_account', 'closed_by').order_by('-date')[:20]:
        alert('cash', 'high' if abs(row.difference) >= 100 else 'mid', _('Kasa farkı: %(name)s') % {'name': row.bank_account.name},
              _('Sayılan tutar sistem bakiyesinden fazla.') if row.difference > 0 else _('Sayılan tutar sistem bakiyesinden eksik.'),
              f'{format_number(row.difference, 2)} {row.bank_account.currency}', person(row.closed_by), row.date)
    for row in adjustments(ctx):
        plus = row['reason'] == StockLedger.Reason.ADJUSTMENT_PLUS
        size = _('%(piece)s adet') % {'piece': row['pieces'] or 0} if row['pieces'] else f'{format_number(row["gram"], 2)} g'
        alert('count', 'mid', _('Stok düzeltmesi (fazla)') if plus else _('Stok düzeltmesi (eksik)'),
              _('Dönemde %(count)s satır elle düzeltildi.') % {'count': row['lines']}, size)
    stale = part['aging']['buckets'][-1]
    if stale['count']:
        alert('stale', 'mid', _('%(count)s ürün %(days)s günden uzun süredir satılmıyor') % {
            'count': stale['count'], 'days': STALE_DAYS}, _('Bağlı sermaye: %(value)s') % {'value': money(stale['cost'])},
            f'{format_number(stale["hs"], 2)} g')
    scrap = scrap_pool(ctx, part)
    if scrap['alert']:
        alert('scrap', 'mid', _('Hurda birikti'), (
            _('Son %(days)s günde hiç hurda çıkışı yok.') % {'days': SCRAP_WINDOW} if scrap['days'] is None
            else _('Çıkış hızına göre yaklaşık %(days)s günlük hurda var.') % {'days': scrap['days']}),
            f'{format_number(scrap["gram"], 2)} g')
    for transfer in StoreTransfer.objects.filter(
            Q(source_store=ctx.store) | Q(destination_store=ctx.store), status=StoreTransfer.Status.IN_TRANSIT,
            ).select_related('source_store', 'destination_store').order_by('dispatched_at')[:15]:
        sent = transfer.dispatched_at
        age = (today - timezone.localtime(sent).date()).days if sent else 0
        alert('transfer', 'mid' if age >= TRANSFER_DAYS else 'low',
              _('Transfer kabul bekliyor: %(no)s') % {'no': transfer.transfer_no or ''},
              f'{transfer.source_store.title} → {transfer.destination_store.title}',
              _('%(days)s gün') % {'days': age}, day=sent)
    sales, _purchases, returns = process_rows(ctx)
    cancel, done = cancelled(ctx).count(), goods(ctx).count()
    cancel_pct, return_pct = ratio(cancel, cancel + done), ratio(len(returns), len(sales))
    if cancel_pct is not None and cancel_pct >= RATIO_LIMIT:
        alert('cancel', 'mid', _('İptal oranı yüksek'), _('Dönemde %(count)s iptal, %(total)s işlem satırı var.') % {
            'count': cancel, 'total': cancel + done}, f'{format_number(cancel_pct, 1)} %')
    if return_pct is not None and return_pct >= RATIO_LIMIT:
        alert('return', 'mid', _('İade oranı yüksek'), _('Dönemde %(count)s iade, %(total)s satış satırı var.') % {
            'count': len(returns), 'total': len(sales)}, f'{format_number(return_pct, 1)} %')
    losses = sorted((row for row in sales if row['profit'] is not None and row['profit'] < 0), key=lambda row: row['profit'])
    for row in losses[:10]:
        alert('loss', 'high', _('Maliyet altı satış: %(name)s') % {'name': row['product']},
              _('Satış %(sale)s, maliyet %(cost)s') % {'sale': money(row['revenue']), 'cost': money(row['cost'])},
              money(row['profit']), row['employee'], row['date'])
    pending = unmatched(ctx)
    if pending['aged']:
        alert('pending', 'mid', _('%(count)s tahsilat %(days)s günden uzun süredir banka teyidi bekliyor') % {
            'count': pending['aged'], 'days': UNMATCHED_DAYS}, _('Banka hareketiyle henüz eşleştirilmemiş ödemeler.'),
            money(pending['total']))
    order = {'high': 0, 'mid': 1, 'low': 2}
    alerts.sort(key=lambda row: order[row['level']])
    counts = {}
    for row in alerts:
        counts[row['kind']] = counts.get(row['kind'], 0) + 1
    return {'alerts': alerts, 'counts': counts, 'high': sum(1 for row in alerts if row['level'] == 'high'),
            'quick': {'cancel': cancel, 'returns': len(returns), 'cancel_pct': cancel_pct, 'return_pct': return_pct,
                      'losses': len(losses), 'loss': total(losses, 'profit'), 'scrap': scrap['gram'],
                      'scrap_days': scrap['days'], 'pending': pending['total']},
            'limits': {'stale': STALE_DAYS, 'scrap': SCRAP_DAYS, 'ratio': RATIO_LIMIT, 'transfer': TRANSFER_DAYS,
                       'pending': UNMATCHED_DAYS}}


def is_scrap(product):
    return bool(product.is_scrap or (product.category and 'hurda' in product.category.name.lower()))


def scrap_pool(ctx, part):
    gram = sum((row['gram'] for row in part['rows'] if is_scrap(row['item'].product)), ZERO)
    if gram <= 0:
        return {'gram': ZERO, 'days': None, 'alert': False}
    out = dec(movements(ctx.store).filter(
        SCRAP, direction='OUT', created_on__gte=day_start(timezone.localdate() - timedelta(days=SCRAP_WINDOW - 1)),
    ).aggregate(gram=Sum('quantity_gram'))['gram'])
    days = round(gram / (out / SCRAP_WINDOW)) if out else None
    return {'gram': gram, 'days': days, 'alert': days is None or days >= SCRAP_DAYS}


def unmatched(ctx):
    """Banka hareketiyle eşleşmemiş tahsilatlar, hesap türüne göre."""
    queryset = cash.payments(ctx).filter(is_output=False, reconciliation_status=Payment.ReconciliationStatus.PENDING)
    limit = day_start(timezone.localdate() - timedelta(days=UNMATCHED_DAYS))
    kinds = account_kinds()
    rows = [{'label': kinds.get(row['bank_account__account_type'], _('Hesap seçilmemiş')), 'value': dec(row['money']),
             'count': row['count'], 'aged': row['aged']}
            for row in queryset.order_by().values('bank_account__account_type').annotate(
                money=Sum('amount'), count=Count('id'), aged=Count('id', filter=Q(date__lt=limit)))]
    return {'items': sorted(rows, key=lambda row: -row['value']), 'total': total(rows, 'value'),
            'aged': sum(row['aged'] for row in rows)}


def account_kinds():
    return {'CASH': _('Kasa (Nakit)'), 'POS': _('POS Hesapları'), 'BANK': _('Banka Hesapları')}


def stock(ctx):
    part = shelf(ctx, detailed=True)
    aging = part['aging']
    return {
        'as_of': day_text(timezone.localdate()), 'cost': part['cost'], 'market': part['market'], 'has': part['has'],
        'unknown': part['unknown'], 'days': stock_days(part),
        'measured': sum(1 for line in part['turnover'] if line['days'] is not None), 'aging': aging,
        'turnover': part['turnover'], 'buy': suggestions(part), 'suppliers': supplier_results(ctx),
        'risk': risks(ctx, part), 'limits': {'fast': FAST_DAYS, 'reorder': REORDER_DAYS, 'over': OVERSTOCK_DAYS,
                                             'speed': SPEED_DAYS, 'supplier': SUPPLIER_DAYS},
    }


# ---------------------------------------------------------------- müşteri ve finans

def rank(values, share):
    return values[round(share * (len(values) - 1))] if values else None


def customers(ctx):
    """Segment sınırları mağazanın kendi son 12 aylık müşteri dağılımından çıkar."""
    today = timezone.localdate()
    recent = Q(date__gte=day_start(today - timedelta(days=YEAR_DAYS - 1)))
    number = DecimalField(max_digits=20, decimal_places=4)
    bought = goods(shifted(ctx, date(2000, 1, 1), today)).filter(
        transaction_type='SALE', customer__isnull=False, customer__is_deleted=False).select_related(None).order_by()
    rows = list(bought.values('customer_id', 'customer__first_name', 'customer__last_name', 'customer__phone').annotate(
        last=Max('date'), visits=Count('process_no', distinct=True, filter=recent),
        money=Sum(F('amount') - Coalesce(F('vat_amount'), ZERO), filter=recent, output_field=number),
        hs=Sum('price_hs', filter=recent, output_field=number)))
    favourite = {}
    for row in bought.filter(recent).values('customer_id', 'product__category__name').annotate(
            count=Count('process_no', distinct=True)):
        if row['count'] > favourite.get(row['customer_id'], ('', 0))[1]:
            favourite[row['customer_id']] = (row['product__category__name'] or _('Kategorisiz'), row['count'])
    amounts = sorted(dec(row['money']) for row in rows if dec(row['money']) > 0)
    high, middle = rank(amounts, 0.9), rank(amounts, 0.5)
    counts = dict.fromkeys(('high', 'middle', 'regular', 'rare', 'passive'), 0)
    dormant, chances, active = [], [], 0
    for row in rows:
        money, visits = dec(row['money']), row['visits']
        idle = (today - timezone.localtime(row['last']).date()).days
        active += 1 if visits else 0
        is_high, is_middle = high is not None and money >= high, middle is not None and money >= middle
        segment = ('passive' if not visits else 'high' if is_high else 'middle' if is_middle
                   else 'regular' if visits >= REGULAR_VISITS else 'rare')
        counts[segment] += 1
        name = f'{row["customer__first_name"] or ""} {row["customer__last_name"] or ""}'.strip()
        item = {'name': name or _('İsimsiz'), 'phone': row['customer__phone'] or '', 'last': day_text(row['last']),
                'idle': idle, 'money': money, 'hs': dec(row['hs']),
                'level': 'high' if is_high else 'mid' if is_middle else 'low'}
        if idle >= DORMANT_DAYS:
            dormant.append(item)
        category, times = favourite.get(row['customer_id'], ('', 0))
        values = {'visits': visits, 'idle': idle, 'category': category, 'times': times,
                  'money': f'{format_number(money, 2)} {ctx.symbol}'}
        reason = ''
        if DORMANT_DAYS <= idle < YEAR_DAYS and is_middle:
            reason = _('Son 12 ayda %(visits)s kez geldi, %(money)s alışveriş yaptı; %(idle)s gündür uğramadı.')
        elif times >= 3 and idle >= 30:
            reason = _('Son 12 ayda %(times)s kez %(category)s aldı; son alışverişi %(idle)s gün önce.')
        elif visits >= REGULAR_VISITS and idle >= 45:
            reason = _('Düzenli müşteri: son 12 ayda %(visits)s kez geldi ama %(idle)s gündür uğramadı.')
        if reason:
            chances.append({**item, 'reason': reason % values})
    names = (('high', _('Yüksek Değerli'), '#2563eb'), ('middle', _('Orta Değerli'), '#16a34a'),
             ('regular', _('Düzenli'), '#b8860b'), ('rare', _('Ara Sıra'), '#7c3aed'), ('passive', _('Pasif'), '#94a3b8'))
    return {
        'as_of': day_text(today), 'total': len(rows), 'active': active, 'high': counts['high'], 'dormant_count': len(dormant),
        'chance_count': len(chances), 'dormant': sorted(dormant, key=lambda row: (-row['money'], -row['idle']))[:10],
        'chances': sorted(chances, key=lambda row: -row['money'])[:10],
        'segments': [{'label': label, 'value': counts[key], 'color': color, 'pct': ratio(counts[key], len(rows))}
                     for key, label, color in names],
        'limits': {'window': YEAR_DAYS, 'dormant': DORMANT_DAYS, 'regular': REGULAR_VISITS, 'high': high, 'middle': middle},
    }


def stock_class(product):
    names = {'SILVER': _('Gümüş'), 'DIAMOND': _('Pırlanta'), 'WATCH': _('Saat')}
    if product.material_type != 'GOLD':
        return names.get(product.material_type) or str(product.get_material_type_display())
    category = product.category.name.lower() if product.category else ''
    if is_scrap(product):
        return _('Hurda')
    if 'ziynet' in category:
        return _('Ziynet')
    if product.barcode:
        return _('Barkodlu Ürün')
    return _('Barkodsuz Altın')


def finance(ctx):
    """Bugünkü varlık ve borçlar; Genel Varlık Raporu ile aynı kurallar."""
    today = timezone.localdate()
    now = shifted(ctx, today, today)
    rate = now.has_rate
    accounts = cash.account_lines(now)
    unvalued, classes = [], {}

    def put(name, value, label):
        if value is None:
            unvalued.append(label)
        else:
            classes[name] = classes.get(name, ZERO) + value

    money = []
    for line in cash.currency_totals(accounts):
        if not line['close']:
            continue
        own = line['code'] == now.currency
        value = now.in_primary(line['close'], line['code'])
        money.append({'code': line['code'], 'amount': line['close'], 'value': value,
                      'rate': None if own else now.fx_rate(line['code'])})
        put(now.currency if own else _('Döviz'), value, line['code'])

    shelves = {}
    for row in stock_rows(ctx.store):
        product = row['item'].product
        name, gold = stock_class(product), row['material'] == 'GOLD'
        line = shelves.setdefault(name, {
            'name': name, 'unit': 'gram' if row['material'] in ('GOLD', 'SILVER') else 'piece', 'gold': gold,
            'amount': ZERO, 'piece': 0, 'hs': ZERO, 'cost': ZERO, 'unknown': 0, 'market': ZERO if not gold or rate else None,
            'compared': ZERO})
        line['amount'] += row['gram'] if line['unit'] == 'gram' else row['piece'] or 0
        line['piece'] += row['piece'] or 0
        line['hs'] += row['has']
        line['cost'] += row['cost'] or ZERO
        line['unknown'] += 1 if row['cost'] is None else 0
        if gold and rate:
            line['market'] += row['has'] * rate
            line['compared'] += row['has'] * rate if row['cost'] is not None else ZERO
        elif not gold:
            line['market'] += row['cost'] or ZERO
    for line in shelves.values():
        if not line['gold'] and not line['market']:
            line['market'] = None
        line['difference'] = line['compared'] - line['cost'] if line['gold'] and rate and line['cost'] else None
        del line['compared']
        if line['market'] is not None or line['amount']:
            put(line['name'], line['market'], line['name'])
    shelf_lines = sorted(shelves.values(), key=lambda line: -(line['market'] or ZERO))

    receivable, payable = [], []

    def party(name, amount, code, value):
        """Artı tutar alacak, eksi tutar borçtur."""
        if not amount:
            return
        (receivable if amount > 0 else payable).append({
            'name': name, 'amount': abs(amount), 'code': code, 'value': None if value is None else abs(value)})
        if value is None:
            unvalued.append(f'{name} ({code})')

    balances = customer_balances(ctx.store)
    for amount in (total([b for b in balances if b['money'] > 0], 'money'), total([b for b in balances if b['money'] < 0], 'money')):
        party(_('Müşteriler'), amount, now.currency, amount)
    for line in unit_totals(supplier_balances(ctx.store)):
        party(_('Tedarikçiler'), -line['balance'], line['code'], now.in_primary(-line['balance'], line['code']))
    open_orders = order_balances(ctx.store)
    for sign in (-1, 1):
        for code in sorted({row['code'] for row in open_orders if row['balance'] * sign > 0}):
            amount = -sum(row['balance'] for row in open_orders if row['code'] == code and row['balance'] * sign > 0)
            party(_('Siparişler'), amount, code, now.in_primary(amount, code))
    claims, debts = (sum((line['value'] or ZERO for line in lines), ZERO) for lines in (receivable, payable))
    if claims:
        classes[_('Alacaklar')] = claims
    # Eksiye düşen kasa varlık değil borçtur.
    assets = sum((value for value in classes.values() if value > 0), ZERO)
    liabilities = debts - sum((value for value in classes.values() if value < 0), ZERO)

    kinds, channels = account_kinds(), {}
    for line in accounts:
        channel = channels.setdefault(line['type'], {'label': kinds.get(line['type'], line['type_name']), 'names': set(),
                                                     'own': ZERO, 'others': {}})
        channel['names'].add(line['account'])
        if line['code'] == now.currency:
            channel['own'] += line['close']
        elif line['close']:
            channel['others'][line['code']] = channel['others'].get(line['code'], ZERO) + line['close']
    held = sum((dec(entry.remaining_amount_hs) for entry in custody_lines(ctx.store)), ZERO)
    known_gold = [line for line in shelf_lines if line['difference'] is not None]
    positive = sorted(((name, value) for name, value in classes.items() if value > 0), key=lambda item: -item[1])
    if len(positive) > len(COLORS):
        cut = len(COLORS) - 1
        positive = positive[:cut] + [(_('Diğer'), sum((value for _name, value in positive[cut:]), ZERO))]

    def in_has(value):
        return value / rate if rate else None

    return {
        'rate': rate, 'net': assets - liabilities, 'net_hs': in_has(assets - liabilities), 'assets': assets,
        'assets_hs': in_has(assets), 'liabilities': liabilities, 'liabilities_hs': in_has(liabilities),
        'unvalued': unvalued, 'held': held,
        'channels': [{'label': line['label'], 'accounts': len(line['names']), 'own': line['own'],
                      'others': [{'code': code, 'amount': amount} for code, amount in sorted(line['others'].items())]}
                     for line in channels.values()],
        'classes': [{'label': name, 'value': value, 'hs': in_has(value), 'color': COLORS[index], 'pct': ratio(value, assets)}
                    for index, (name, value) in enumerate(positive)],
        'pending': unmatched(ctx), 'money': money, 'stock': shelf_lines, 'receivable': receivable, 'payable': payable,
        'position': {'cost': add(line['cost'] for line in shelf_lines) or ZERO,
                     'market': add(line['market'] for line in shelf_lines),
                     'difference': add(line['difference'] for line in known_gold),
                     'profit': summary(slim_rows(ctx))['profit']},
    }


def parties(ctx):
    return {'customers': customers(ctx), 'finance': finance(ctx)}
