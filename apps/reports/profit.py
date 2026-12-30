"""Kâr ve maliyet raporları.

Ciro KDV hariçtir (amount − vat_amount). Maliyeti kayıtlı olmayan satış kâra katılmaz; sayısı ve
cirosu ayrıca gösterilir. Kasa bacağı ve döviz satırları ürün satışı değildir.
"""
from django.db.models import Q
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy as _lazy

from apps.process.models import Process

from .engine import ZERO, Card, Column, Report, Table, dec, ratio, report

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
    revenue = net_amount(process)
    cost = dec(process.cost_amount_eur) or None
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


def profit_result(ctx, sales, returns):
    rows = [sale_row(process) for process in sales.order_by('date')]
    known = [row for row in rows if row['profit'] is not None]
    revenue, profit = total(rows, 'revenue'), total(known, 'profit')
    returned = sum((dec(process.amount) for process in returns), ZERO)
    return Report(
        cards=[
            Card(_('Ciro (KDV hariç)'), revenue, sub=_('%(count)s satış') % {'count': len(rows)}),
            Card(_('İadeler'), returned),
            Card(_('Maliyet'), total(known, 'cost')),
            Card(_('Brüt Kâr'), profit),
            Card(_('Kâr Oranı'), ratio(profit, total(known, 'revenue')), 'pct'),
        ],
        tables=[
            Table(_('Kategorilere Göre'), group_columns(_('Kategori')), group_sales(rows, 'category')),
            Table(_('Satışlar'), [
                Column('date', _('Tarih'), 'datetime'), Column('no', _('İşlem No')), Column('product', _('Ürün')),
                Column('piece', _('Adet'), 'int', True), Column('gram', _('Gram'), 'gram', True),
                Column('revenue', _('Ciro (KDV hariç)'), 'money', True), Column('cost', _('Maliyet'), 'money', True),
                Column('profit', _('Brüt Kâr'), 'money', True), Column('margin', _('Kâr Oranı'), 'pct'),
                Column('sold_hs', _('Satılan Has'), 'has', True), Column('cost_hs', _('Has Maliyeti'), 'has', True),
                Column('profit_hs', _('Has Farkı'), 'has', True)], rows),
        ],
        notes=missing_cost_note(rows) + ([_('İadeler kârdan düşülmez; iade tutarı ayrı gösterilir.')] if returned else []),
    )


def profit_report(ctx, rule=Q(), without=None):
    base = goods(ctx).filter(rule)
    if without is not None:
        base = base.exclude(without)
    return profit_result(ctx, base.filter(transaction_type='SALE'), base.filter(transaction_type='RETURN'))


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
        description=_lazy('Hurda satışlarının kârı'))
def profit_scrap(ctx):
    return profit_report(ctx, SCRAP)


@report('profit_barcode', _lazy('Barkodlu Ürün Kâr Raporu'), 'profit', permission=PROFIT,
        description=_lazy('Barkodlu altın ve gümüş ürünler'))
def profit_barcode(ctx):
    return profit_report(ctx, Q(product__barcode__gt='', product__material_type__in=('GOLD', 'SILVER'),
                                product__is_scrap=False), without=ZIYNET | BRACELET)


@report('profit_diamond', _lazy('Pırlanta Kâr Raporu'), 'profit', permission=PROFIT,
        description=_lazy('Pırlanta ve elmas satışları'))
def profit_diamond(ctx):
    return profit_report(ctx, Q(product__material_type='DIAMOND'))


@report('profit_watch', _lazy('Saat Kâr Raporu'), 'profit', permission=PROFIT, description=_lazy('Saat satışları'))
def profit_watch(ctx):
    return profit_report(ctx, Q(product__material_type='WATCH'))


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
    rows = [sale_row(p) for p in goods(ctx).filter(transaction_type='SALE')]
    groups = group_sales(rows, 'product')
    return Report(
        cards=[Card(_('Ciro (KDV hariç)'), total(rows, 'revenue')), Card(_('Satış Sayısı'), len(rows), 'int'),
               Card(_('Ürün Çeşidi'), len(groups), 'int')],
        tables=[Table(_('Ürünlere Göre'), group_columns(_('Ürün')), groups),
                Table(_('Kategorilere Göre'), group_columns(_('Kategori')), group_sales(rows, 'category'))],
        notes=missing_cost_note(rows))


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
