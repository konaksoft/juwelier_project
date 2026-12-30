"""Kâr ve maliyet raporları.

Ciro KDV hariçtir (amount − vat_amount). Maliyeti kayıtlı olmayan satış kâra katılmaz; sayısı ve
cirosu ayrıca gösterilir. Kasa bacağı ve döviz satırları ürün satışı değildir.
"""
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy as _lazy

from apps.process.models import Process

from .engine import ZERO, Card, Column, Report, Table, dec, format_number, ratio, report

PROFIT = 'DASHBOARD_GENERATE_PROFIT_REPORT'


def goods(ctx):
    """Dönemdeki tamamlanmış ürün satırları."""
    return ctx.in_period(
        Process.objects.filter(store=ctx.store, is_deleted=False, is_status='COMPLETED', bank_account__isnull=True)
    ).exclude(product__is_currency=True).select_related('product', 'product__category', 'customer', 'supplier',
                                                        'employee')


def person(user):
    if user is None:
        return ''
    return f'{user.first_name} {user.last_name}'.strip() or user.username


def customer_name(customer):
    return f'{customer.first_name or ""} {customer.last_name or ""}'.strip() if customer else ''


def supplier_name(supplier):
    if supplier is None:
        return ''
    return supplier.company_name or f'{supplier.person_name or ""} {supplier.person_surname or ""}'.strip()


def product_name(process):
    return process.product.name if process.product else ''


def category_name(process):
    category = process.product.category if process.product else None
    return category.name if category else _('Kategorisiz')


def net_amount(process):
    return dec(process.amount) - dec(process.vat_amount)


def sale_figures(process):
    """(ciro, maliyet, kâr, has maliyeti, has kârı). Bilinmeyen değer None."""
    cost = dec(process.cost_amount_eur) or None
    # Bedeli has olan toptan satışta para tutarı yazılmaz; ciro maliyet + kârdır.
    revenue = net_amount(process) or (cost + dec(process.gross_profit) if cost is not None else ZERO)
    cost_hs = dec(process.cost_amount_hs) or None
    sold_hs = dec(process.price_hs)
    profit = dec(process.gross_profit) if cost is not None and revenue else None
    profit_hs = sold_hs - cost_hs if cost_hs is not None and sold_hs else None
    return revenue, cost, profit, cost_hs, profit_hs


def sale_row(process):
    revenue, cost, profit, cost_hs, profit_hs = sale_figures(process)
    return {
        'date': process.date, 'no': process.process_no, 'product': product_name(process),
        'category': category_name(process), 'customer': customer_name(process.customer) or supplier_name(process.supplier),
        'employee': person(process.employee), 'piece': process.piece, 'gram': process.gram,
        'revenue': revenue, 'vat': dec(process.vat_amount), 'cost': cost, 'profit': profit,
        'margin': ratio(profit, revenue) if profit is not None else None,
        'sold_hs': dec(process.price_hs), 'cost_hs': cost_hs, 'profit_hs': profit_hs,
    }


def total(rows, key):
    return sum((dec(row[key]) for row in rows), ZERO)


def group_sales(rows, key):
    groups = {}
    for row in rows:
        line = groups.setdefault(row[key], {'name': row[key], 'count': 0, 'piece': 0, 'gram': ZERO, 'revenue': ZERO,
                                            'known': ZERO, 'cost': ZERO, 'profit': ZERO, 'sold_hs': ZERO})
        line['count'] += 1
        line['piece'] += row['piece'] or 0
        line['gram'] += dec(row['gram'])
        line['revenue'] += row['revenue']
        line['sold_hs'] += row['sold_hs']
        if row['profit'] is not None:
            line['known'] += row['revenue']
            line['cost'] += row['cost']
            line['profit'] += row['profit']
    for line in groups.values():
        line['margin'] = ratio(line['profit'], line['known'])
    return sorted(groups.values(), key=lambda line: -line['revenue'])


def group_columns(label):
    return [Column('name', label), Column('count', _('Satış Sayısı'), 'int', True), Column('piece', _('Adet'), 'int', True),
            Column('gram', _('Gram'), 'gram', True), Column('revenue', _('Ciro (KDV hariç)'), 'money', True),
            Column('cost', _('Maliyet'), 'money', True), Column('profit', _('Brüt Kâr'), 'money', True),
            Column('margin', _('Kâr Oranı'), 'pct'), Column('sold_hs', _('Satılan Has'), 'has', True)]


def missing_cost_note(rows):
    missing = [row for row in rows if row['profit'] is None and row['revenue']]
    if not missing:
        return []
    return [_('%(count)s satışın maliyeti kayıtlı değil. Bu satışlar ciroya dahildir, kâra dahil değildir.')
            % {'count': len(missing)}]


def amount_text(piece, gram):
    """Miktar sütunu: gramı olan üründe gram, olmayanda adet."""
    if dec(gram):
        text = f'{format_number(gram, 3)} g'
        return f'{piece} × · {text}' if (piece or 0) > 1 else text
    return f'{piece or 0} {_("ad.")}'


def stage_row(process):
    """Kâr penceresindeki satır: satış, alış ya da iade. Kâr satışta doğar, iadede geri alınır."""
    row = sale_row(process)
    if process.transaction_type != 'SALE':
        # Maliyeti yazılmış iade, satışın kârını geri alır (kâr eksi yazılıdır).
        undone = process.transaction_type == 'RETURN' and row['cost'] is not None
        row.update(revenue=net_amount(process), cost=None, margin=None, cost_hs=None, profit_hs=None,
                   profit=dec(process.gross_profit) if undone else None)
    row['kind'] = process.transaction_type
    row['stage'] = str(process.get_transaction_type_display())
    row['quantity'] = amount_text(process.piece, process.gram)
    row['source'] = '' if process.transaction_type != 'SALE' else (
        _('Satıştaki maliyet') if row['profit'] is not None else _('Maliyet kayıtlı değil'))
    return row


def stage_rows(ctx, queryset):
    return ctx.narrow([stage_row(p) for p in queryset.order_by('date')],
                      stage=_('Aşama'), category=_('Kategori'), product=_('Ürün'))


def profit_cards(rows, ctx):
    sales = [row for row in rows if row['kind'] == 'SALE']
    known = [row for row in sales if row['profit'] is not None]
    known_hs = [row for row in sales if row['profit_hs'] is not None]
    returns = [row for row in rows if row['kind'] == 'RETURN']
    revenue, profit = total(sales, 'revenue'), total(known, 'profit')
    return [
        Card(_('Ürün Satırı'), len(rows), 'int', sub=_('%(count)s satış') % {'count': len(sales)}),
        Card(_('Ciro (KDV hariç)'), revenue),
        *([Card(_('İadeler'), total(returns, 'revenue') + total(returns, 'vat'))] if returns else []),
        Card(_('Maliyet'), total(known, 'cost')),
        Card(_('Brüt Kâr'), profit),
        *([Card(_('İade Sonrası Kâr'), profit + total(returns, 'profit'))]
          if any(row['profit'] is not None for row in returns) else []),
        Card(_('Has Kâr'), total(known_hs, 'profit_hs'), 'has'),
        Card(_('Kâr Oranı'), ratio(profit, total(known, 'revenue')), 'pct'),
    ]


RATE_NOTE = _lazy('Kâr, satış anında kaydedilen maliyetle hesaplanır; bugünkü altın fiyatı geçmiş satışın kârını değiştirmez.')


def profit_result(ctx, queryset):
    rows = stage_rows(ctx, queryset.filter(transaction_type__in=('SALE', 'PURCHASE', 'RETURN')))
    sales = [row for row in rows if row['kind'] == 'SALE']
    return Report(
        cards=profit_cards(rows, ctx),
        tables=[
            Table(_('İşlemler'), [
                Column('date', _('Tarih'), 'datetime'), Column('no', _('İşlem No')), Column('stage', _('Aşama')),
                Column('product', _('Ürün')), Column('category', _('Kategori')), Column('quantity', _('Miktar')),
                Column('revenue', _('Tutar (KDV hariç)'), 'money'), Column('cost', _('Maliyet'), 'money', True),
                Column('profit', _('Brüt Kâr'), 'money', True), Column('profit_hs', _('Has Kâr'), 'has', True),
                Column('source', _('Maliyet Kaynağı'))], rows),
            Table(_('Kategorilere Göre Satış'), group_columns(_('Kategori')), group_sales(sales, 'category')),
        ],
        notes=[RATE_NOTE] + missing_cost_note(sales)
        + ([_('Brüt kâr iadelerden önceki kârdır. Maliyeti kayıtlı olmayan iadenin kâra etkisi hesaplanamaz.')]
           if any(row['kind'] == 'RETURN' for row in rows) else []),
    )


def profit_report(ctx, rule=Q(), without=None):
    base = goods(ctx).filter(rule)
    return profit_result(ctx, base if without is None else base.exclude(without))


def stone_text(product):
    """Pırlantanın taşı ya da saatin marka ve referansı."""
    diamond = getattr(product, 'diamond_detail', None) if product else None
    if diamond:
        carat = f'{format_number(diamond.carat_weight, 2)} ct' if diamond.carat_weight else ''
        return ' '.join(filter(None, (carat, diamond.color_grade, diamond.clarity_grade)))
    watch = getattr(product, 'watch_detail', None) if product else None
    if watch:
        return ' '.join(filter(None, (str(watch.brand or ''), watch.model_name, watch.reference_no)))
    return ''


def piece_profit(ctx, material, detail_label):
    """Pırlanta ve saat: her satış tek satır, altında ürün özeti."""
    sales = goods(ctx).filter(product__material_type=material, transaction_type='SALE').select_related(
        'product__diamond_detail', 'product__watch_detail').order_by('date')
    rows = []
    for process in sales:
        row = stage_row(process)
        row.update(detail=stone_text(process.product), barcode=process.product.barcode or '')
        rows.append(row)
    rows = ctx.narrow(rows, product=_('Ürün'), employee=_('Personel'))
    returned = [stage_row(p) for p in goods(ctx).filter(product__material_type=material, transaction_type='RETURN')]
    cards = profit_cards(rows, ctx)
    return Report(
        cards=[card for card in cards if card.kind != 'has']
        + ([Card(_('İade (adet)'), total(returned, 'piece'), 'int')] if returned else []),
        tables=[Table(_('Satışlar'), [
            Column('date', _('Tarih'), 'datetime'), Column('no', _('İşlem No')), Column('barcode', _('Barkod')),
            Column('product', _('Ürün')), Column('detail', detail_label), Column('customer', _('Müşteri')),
            Column('piece', _('Adet'), 'int', True), Column('revenue', _('Satış (KDV hariç)'), 'money', True),
            Column('cost', _('Maliyet'), 'money', True), Column('profit', _('Brüt Kâr'), 'money', True),
            Column('margin', _('Kâr Oranı'), 'pct')], rows),
            Table(_('Ürün Özeti'), [c for c in group_columns(_('Ürün')) if c.kind not in ('gram', 'has')],
                  group_sales(rows, 'product'))],
        notes=[RATE_NOTE] + missing_cost_note(rows))


ZIYNET = Q(product__category__name__icontains='Ziynet')
BRACELET = Q(product__category__name__icontains='Bilezik')
SCRAP = Q(product__is_scrap=True) | Q(product__category__name__icontains='Hurda')


@report('profit_all', _lazy('Genel Kâr Raporu'), 'profit', permission=PROFIT,
        description=_lazy('Tüm satışların cirosu, maliyeti ve kârı'))
def profit_all(ctx):
    return profit_report(ctx)


@report('profit_ziynet', _lazy('Ziynet Kâr Raporu'), 'profit', permission=PROFIT,
        description=_lazy('Çeyrek, yarım, tam ve diğer ziynetler'))
def profit_ziynet(ctx):
    return profit_report(ctx, ZIYNET)


@report('profit_bracelet', _lazy('Bilezik Kâr Raporu'), 'profit', permission=PROFIT,
        description=_lazy('Bilezik satışlarının kârı'))
def profit_bracelet(ctx):
    return profit_report(ctx, BRACELET)


@report('profit_gold', _lazy('Has ve Gram Altın Kâr Raporu'), 'profit', permission=PROFIT,
        description=_lazy('Has altın ve gram külçe satışları'))
def profit_gold(ctx):
    return profit_report(ctx, Q(product__is_gram_bullion=True) | Q(product__name__icontains='Has Altın')
                         | Q(product__name__icontains='Gram Altın'), without=ZIYNET | BRACELET)


@report('profit_scrap', _lazy('Hurda Kâr Raporu'), 'profit', permission=PROFIT,
        description=_lazy('Hurda alış ve satışları'))
def profit_scrap(ctx):
    return profit_report(ctx, SCRAP)


@report('profit_barcode', _lazy('Barkodlu Ürün Kâr Raporu'), 'profit', permission=PROFIT,
        description=_lazy('Barkodlu altın ve gümüş ürünler'))
def profit_barcode(ctx):
    return profit_report(ctx, Q(product__barcode__gt='', product__material_type__in=('GOLD', 'SILVER'),
                                product__is_scrap=False), without=ZIYNET | BRACELET)


@report('profit_diamond', _lazy('Pırlanta Satış ve Kâr Raporu'), 'profit', permission=PROFIT,
        description=_lazy('Pırlanta ve elmas satışları'))
def profit_diamond(ctx):
    return piece_profit(ctx, 'DIAMOND', _('Taş'))


@report('profit_watch', _lazy('Saat Satış ve Kâr Raporu'), 'profit', permission=PROFIT, description=_lazy('Saat satışları'))
def profit_watch(ctx):
    return piece_profit(ctx, 'WATCH', _('Marka / Model'))


@report('below_cost', _lazy('Maliyet Altı Satışlar'), 'control', permission=PROFIT,
        description=_lazy('Maliyetinden ucuza satılan ürünler'))
def below_cost(ctx):
    rows = [sale_row(p) for p in goods(ctx).filter(transaction_type='SALE').order_by('-date')]
    losses = [row for row in rows if row['profit'] is not None and row['profit'] < 0]
    return Report(
        cards=[Card(_('Zararına Satış'), len(losses), 'int'), Card(_('Toplam Zarar'), total(losses, 'profit'))],
        tables=[Table(_('Maliyet Altı Satışlar'), [
            Column('date', _('Tarih'), 'datetime'), Column('no', _('İşlem No')), Column('product', _('Ürün')),
            Column('employee', _('Personel')), Column('customer', _('Müşteri')),
            Column('revenue', _('Ciro (KDV hariç)'), 'money', True), Column('cost', _('Maliyet'), 'money', True),
            Column('profit', _('Brüt Kâr'), 'money', True), Column('margin', _('Kâr Oranı'), 'pct')], losses)],
        notes=missing_cost_note(rows))


@report('sales_by_product', _lazy('Ürün Satış Raporu'), 'operations', permission=PROFIT,
        description=_lazy('Hangi üründen ne kadar satıldı'))
def sales_by_product(ctx):
    rows = []
    for process in goods(ctx).filter(transaction_type='SALE'):
        row = sale_row(process)
        row['karat'] = process.karat or ''
        rows.append(row)
    rows = ctx.narrow(rows, category=_('Kategori'), karat=_('Ayar'), employee=_('Personel'))
    for row in rows:
        row['line'] = (row['product'], row['karat'])
    groups = group_sales(rows, 'line')
    for line in groups:
        line['name'], line['karat'] = line['name']
    columns = group_columns(_('Ürün'))
    columns.insert(1, Column('karat', _('Ayar')))
    return Report(
        cards=[Card(_('Ürün Çeşidi'), len({row['product'] for row in rows}), 'int'),
               Card(_('Toplam Adet'), total(rows, 'piece'), 'int'), Card(_('Toplam Gram'), total(rows, 'gram'), 'gram'),
               Card(_('Toplam Has'), total(rows, 'sold_hs'), 'has'), Card(_('Ciro (KDV hariç)'), total(rows, 'revenue'))],
        tables=[Table(_('Ürünlere Göre'), columns, groups),
                Table(_('Ayarlara Göre'), group_columns(_('Ayar')), group_sales(rows, 'karat')),
                Table(_('Kategorilere Göre'), group_columns(_('Kategori')), group_sales(rows, 'category'))],
        notes=missing_cost_note(rows))


@report('daily_profit', _lazy('Günlük Kâr Özeti'), 'assets', permission=PROFIT,
        description=_lazy('Gün gün ciro, maliyet, kâr ve has kârı'))
def daily_profit(ctx):
    rows = [sale_row(p) for p in goods(ctx).filter(transaction_type='SALE')]
    days = {}
    for row in rows:
        day = timezone.localtime(row['date']).date()
        line = days.setdefault(day, {'day': day, 'count': 0, 'revenue': ZERO, 'cost': ZERO, 'profit': ZERO, 'known': ZERO,
                                     'profit_hs': ZERO})
        line['count'] += 1
        line['revenue'] += row['revenue']
        line['profit_hs'] += dec(row['profit_hs'])
        if row['profit'] is not None:
            line['known'] += row['revenue']
            line['cost'] += row['cost']
            line['profit'] += row['profit']
    for line in days.values():
        line['margin'] = ratio(line['profit'], line['known'])
    lines = [days[day] for day in sorted(days, reverse=True)]
    categories = group_sales(rows, 'category')
    for line in categories:
        line['profit_hs'] = sum((dec(row['profit_hs']) for row in rows if row['category'] == line['name']), ZERO)
    return Report(
        cards=[Card(_('Has Kâr'), total(lines, 'profit_hs'), 'has'), Card(_('Ciro (KDV hariç)'), total(rows, 'revenue')),
               Card(_('Brüt Kâr'), total(lines, 'profit')), Card(_('Satılan Malın Maliyeti'), total(lines, 'cost')),
               Card(_('Kâr Oranı'), ratio(total(lines, 'profit'), total(lines, 'known')), 'pct')],
        tables=[Table(_('Kategoriler'), [
            Column('name', _('Kategori')), Column('count', _('Satış Sayısı'), 'int', True),
            Column('revenue', _('Ciro (KDV hariç)'), 'money', True), Column('profit', _('Brüt Kâr'), 'money', True),
            Column('profit_hs', _('Has Kâr'), 'has', True)], categories),
            Table(_('Günler'), [
                Column('day', _('Tarih'), 'date'), Column('count', _('Satış Sayısı'), 'int', True),
                Column('revenue', _('Ciro (KDV hariç)'), 'money', True), Column('cost', _('Maliyet'), 'money', True),
                Column('profit', _('Brüt Kâr'), 'money', True), Column('margin', _('Kâr Oranı'), 'pct'),
                Column('profit_hs', _('Has Kâr'), 'has', True)], lines)],
        notes=[_('Bu pencere seçili dönemin kâr özetidir. Varlık ve borç dökümü için Raporlar menüsündeki Genel Bilanço’yu açın.')]
        + missing_cost_note(rows))


@report('staff', _lazy('Personel Performans Raporu'), 'staff', permission=PROFIT,
        description=_lazy('Personel bazında satış, kâr ve iade'))
def staff(ctx):
    rows = [sale_row(p) for p in goods(ctx).filter(transaction_type='SALE')]
    groups = group_sales(rows, 'employee')
    for line in groups:
        line['name'] = line['name'] or _('Belirtilmemiş')
        line['average'] = line['revenue'] / line['count']
    others = {}
    for process in goods(ctx).filter(transaction_type__in=('PURCHASE', 'RETURN')):
        line = others.setdefault(person(process.employee) or _('Belirtilmemiş'),
                                 {'purchase_count': 0, 'purchase': ZERO, 'purchase_hs': ZERO,
                                  'return_count': 0, 'return': ZERO})
        if process.transaction_type == 'RETURN':
            line['return_count'] += 1
            line['return'] += dec(process.amount)
        else:
            line['purchase_count'] += 1
            line['purchase'] += dec(process.amount)
            line['purchase_hs'] += dec(process.price_hs)
    columns = group_columns(_('Personel'))
    columns.insert(5, Column('average', _('Ortalama Satış'), 'money'))
    return Report(
        cards=[Card(_('Ciro (KDV hariç)'), total(rows, 'revenue')), Card(_('Satış Sayısı'), len(rows), 'int')],
        tables=[Table(_('Satışlar'), columns, groups),
                Table(_('Alış ve İadeler'), [
                    Column('name', _('Personel')), Column('purchase_count', _('Alış Adedi'), 'int', True),
                    Column('purchase', _('Alış Tutarı'), 'money', True),
                    Column('purchase_hs', _('Alınan Has'), 'has', True),
                    Column('return_count', _('İade Adedi'), 'int', True),
                    Column('return', _('İade Tutarı'), 'money', True)],
                    [{'name': name, **line} for name, line in sorted(others.items())])],
        notes=missing_cost_note(rows))
