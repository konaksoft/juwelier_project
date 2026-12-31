"""Müşteri ve tedarikçi hesapları ile bunları birleştiren genel varlık raporu.

Bakiye kuralı Customers.balance_hs / balance_eur ile aynıdır, ama yalnız bu mağazanın kayıtlarını toplar.
"""
from django.db.models import Sum
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy as _lazy

from apps.customer_orders.models import CustomerOrder, CustomerOrderDelivery, CustomerOrderPayment
from apps.customers.models import CustomerLedger, Customers
from apps.roles.decorators import MENU_CUSTOMERS, MENU_SUPPLIERS
from apps.suppliers.models import SupplierLedger

from .cash import CASH_MENUS, account_lines, currency_totals
from .engine import ZERO, Card, Column, Report, Table, dec, format_number, report
from .operations import custody_lines
from .profit import PROFIT, customer_name, goods, net_amount, supplier_name, total
from .stock import material_groups, stock_rows

CUSTOMER = 'DASHBOARD_GENERATE_CUSTOMER_REPORT'
CUSTOMER_DETAIL = 'DASHBOARD_GENERATE_CUSTOMER_DETAIL_REPORT'


def signed(entry):
    """Satırın bakiyeye etkisi (has, para). Artı: müşteri borçlanır."""
    hs, money = dec(entry.amount_hs), dec(entry.amount_eur)
    kind = entry.transaction_type
    up, down = Customers.DEBT_INCREASING_TYPES, Customers.DEBT_DECREASING_TYPES
    if kind == 'CORRECTION':
        change = dec(entry.amount_hs_signed)
        return change, -money if change < 0 else money
    if kind == 'REVERSAL':
        up, down, kind = down, up, entry.reversal_target_type
    if kind in up:
        return hs, money
    if kind in down:
        return -hs, -money
    return ZERO, ZERO


def before(rows, until, name='created_on'):
    """Geçmiş bir anın hesabı için yalnız o ana kadarki kayıtlar."""
    return rows.filter(**{f'{name}__lt': until}) if until else rows


def customer_entries(store):
    return CustomerLedger.objects.filter(
        store=store, is_active=True, is_approved=True, customer__is_deleted=False).select_related('customer')


def customer_balances(store, until=None):
    lines = {}
    for entry in before(customer_entries(store), until).iterator(chunk_size=2000):
        line = lines.setdefault(entry.customer_id, {
            'customer': customer_name(entry.customer), 'phone': entry.customer.phone, 'hs': ZERO, 'money': ZERO,
            'last': entry.created_on})
        hs, money = signed(entry)
        line['hs'] += hs
        line['money'] += money
        line['last'] = max(line['last'], entry.created_on)
    return sorted((line for line in lines.values() if line['hs'] or line['money']), key=lambda line: -line['money'])


@report('customer_balances', _lazy('Müşteri Bakiye Raporu'), 'customers', dated=False, menus=(MENU_CUSTOMERS,),
        permission=CUSTOMER, description=_lazy('Borçlu ve alacaklı müşteriler'))
def customer_balance_report(ctx):
    rows = customer_balances(ctx.store)
    owed = [row for row in rows if row['money'] > 0]
    owing = [row for row in rows if row['money'] < 0]
    return Report(
        cards=[Card(_('Müşterilerden Alacak'), total(owed, 'money')), Card(_('Müşterilere Borç'), -total(owing, 'money')),
               Card(_('Net Has Bakiyesi'), total(rows, 'hs'), 'has'), Card(_('Müşteri Sayısı'), len(rows), 'int')],
        tables=[Table(_('Müşteriler'), [
            Column('customer', _('Müşteri')), Column('phone', _('Telefon')), Column('hs', _('Has Bakiyesi'), 'has', True),
            Column('money', _('Bakiye'), 'money', True), Column('last', _('Son Hareket'), 'date')], rows)],
        notes=[_('Artı bakiye müşterinin borcudur, eksi bakiye mağazanın borcudur.')])


@report('customer_statement', _lazy('Müşteri Hesap Ekstresi'), 'customers', menus=(MENU_CUSTOMERS,),
        permission=CUSTOMER_DETAIL, picker='customer', description=_lazy('Seçilen müşterinin bütün hesap hareketleri'))
def customer_statement(ctx):
    since, until = ctx.bounds
    hs = money = open_hs = open_money = ZERO
    rows = []
    for entry in customer_entries(ctx.store).filter(
            customer=ctx.party, created_on__lt=until).order_by('created_on', 'pk'):
        change_hs, change = signed(entry)
        hs, money = hs + change_hs, money + change
        if entry.created_on < since:
            open_hs, open_money = hs, money
        else:
            rows.append({'date': entry.created_on, 'no': entry.process_no, 'kind': entry.get_transaction_type_display(),
                         'text': entry.description or '', 'hs': change_hs, 'money': change, 'balance_hs': hs,
                         'balance': money})
    return Report(
        cards=[Card(_('Dönem Başı Bakiye'), open_money), Card(_('Dönem Sonu Bakiye'), money),
               Card(_('Dönem Sonu Has'), hs, 'has')],
        tables=[Table(_('Hareketler'), [
            Column('date', _('Tarih'), 'datetime'), Column('no', _('İşlem No')), Column('kind', _('İşlem Türü')),
            Column('text', _('Açıklama')), Column('hs', _('Has'), 'has'), Column('money', _('Tutar'), 'money'),
            Column('balance_hs', _('Has Bakiyesi'), 'has'), Column('balance', _('Bakiye'), 'money')], rows)],
        notes=[_('Artı bakiye müşterinin borcudur, eksi bakiye mağazanın borcudur.')])


@report('top_customers', _lazy('En İyi Müşteriler'), 'customers', menus=(MENU_CUSTOMERS,), permission=CUSTOMER,
        description=_lazy('Dönemde en çok alışveriş yapan müşteriler'))
def top_customers(ctx):
    lines = {}
    for p in goods(ctx).filter(transaction_type='SALE', customer__isnull=False):
        line = lines.setdefault(p.customer_id, {'customer': customer_name(p.customer), 'phone': p.customer.phone,
                                                'count': 0, 'revenue': ZERO, 'hs': ZERO, 'last': p.date})
        line['count'] += 1
        line['revenue'] += net_amount(p)
        line['hs'] += dec(p.price_hs)
        line['last'] = max(line['last'], p.date)
    rows = sorted(lines.values(), key=lambda line: -line['revenue'])
    return Report(
        cards=[Card(_('Müşteri Sayısı'), len(rows), 'int'), Card(_('Ciro (KDV hariç)'), total(rows, 'revenue'))],
        tables=[Table(_('Müşteriler'), [
            Column('customer', _('Müşteri')), Column('phone', _('Telefon')), Column('count', _('Satış Sayısı'), 'int', True),
            Column('revenue', _('Ciro (KDV hariç)'), 'money', True), Column('hs', _('Satılan Has'), 'has', True),
            Column('last', _('Son Alışveriş'), 'date')], rows)],
        notes=[_('Müşteri seçilmeden yapılan satışlar bu rapora girmez.')])


def supplier_entries(store):
    return SupplierLedger.objects.filter(
        supplier__store=store, supplier__is_deleted=False, is_active=True, transaction_type__in=('ENTRY', 'EXIT'),
    ).select_related('supplier', 'product')


def supplier_balances(store, until=None):
    """Tedarikçi ve birim başına bakiye. Artı: mağaza borçlu."""
    lines = {}
    for entry in before(supplier_entries(store), until).iterator(chunk_size=2000):
        line = lines.setdefault((entry.supplier_id, entry.currency), {
            'supplier': supplier_name(entry.supplier), 'kind': entry.supplier.get_account_type_display(),
            'code': entry.currency, 'debt': ZERO, 'paid': ZERO, 'last': entry.created_on})
        line['debt' if entry.transaction_type == 'ENTRY' else 'paid'] += dec(entry.amount_value)
        line['last'] = max(line['last'], entry.created_on)
    for line in lines.values():
        line['balance'] = line['debt'] - line['paid']
    return sorted(lines.values(), key=lambda line: (line['supplier'], line['code']))


def unit_totals(rows):
    groups = {}
    for row in rows:
        line = groups.setdefault(row['code'], {'code': row['code'], 'debt': ZERO, 'paid': ZERO, 'balance': ZERO})
        for key in ('debt', 'paid', 'balance'):
            line[key] += row[key]
    return sorted(groups.values(), key=lambda line: line['code'])


UNIT_NOTE = _lazy('HS has altın, HG has gümüş gramıdır. Artı bakiye mağazanın borcudur.')


@report('supplier_balances', _lazy('Tedarikçi Bakiye Raporu'), 'suppliers', dated=False, menus=(MENU_SUPPLIERS,),
        description=_lazy('Tedarikçilere borç ve alacak, birim birim'))
def supplier_balance_report(ctx):
    rows = supplier_balances(ctx.store)
    groups = unit_totals(rows)
    columns = [Column('code', _('Birim')), Column('debt', _('Alınan'), 'gram3'), Column('paid', _('Verilen'), 'gram3'),
               Column('balance', _('Bakiye'), 'gram3')]
    gold = next((g['balance'] for g in groups if g['code'] == 'HS'), ZERO)
    return Report(
        cards=[Card(_('Net Has Borcu'), gold, 'has'),
               Card(_('Tedarikçi Sayısı'), len({row['supplier'] for row in rows}), 'int')],
        tables=[Table(_('Birimlere Göre'), columns, groups),
                Table(_('Tedarikçiler'), [Column('supplier', _('Tedarikçi')), Column('kind', _('Tür')), *columns,
                                          Column('last', _('Son Hareket'), 'date')], rows)],
        notes=[UNIT_NOTE])


@report('supplier_statement', _lazy('Tedarikçi Hesap Ekstresi'), 'suppliers', menus=(MENU_SUPPLIERS,), picker='supplier',
        description=_lazy('Seçilen tedarikçinin bütün hesap hareketleri'))
def supplier_statement(ctx):
    since, until = ctx.bounds
    balances, opening, rows = {}, {}, []
    for entry in supplier_entries(ctx.store).filter(
            supplier=ctx.party, created_on__lt=until).order_by('created_on', 'pk'):
        change = dec(entry.amount_value) * (1 if entry.transaction_type == 'ENTRY' else -1)
        balance = balances[entry.currency] = balances.get(entry.currency, ZERO) + change
        if entry.created_on < since:
            opening[entry.currency] = balance
        else:
            rows.append({'date': entry.created_on, 'no': entry.process_no, 'text': entry.description or '',
                         'product': entry.product.name if entry.product else '', 'gram': entry.quantity_gram,
                         'code': entry.currency, 'debt': change if change > 0 else None,
                         'paid': -change if change < 0 else None, 'balance': balance})
    return Report(
        cards=[Card(_('Has Bakiyesi'), balances.get('HS', ZERO), 'has')],
        tables=[Table(_('Birimlere Göre'), [
            Column('code', _('Birim')), Column('open', _('Dönem Başı'), 'gram3'), Column('close', _('Dönem Sonu'), 'gram3')],
            [{'code': code, 'open': opening.get(code, ZERO), 'close': value} for code, value in sorted(balances.items())]),
            Table(_('Hareketler'), [
                Column('date', _('Tarih'), 'datetime'), Column('no', _('İşlem No')), Column('product', _('Ürün')),
                Column('text', _('Açıklama')), Column('gram', _('Gram'), 'gram'), Column('code', _('Birim')),
                Column('debt', _('Alınan'), 'gram3'), Column('paid', _('Verilen'), 'gram3'),
                Column('balance', _('Bakiye'), 'gram3')], rows)],
        notes=[UNIT_NOTE])


@report('supplier_cost', _lazy('Tedarikçi Maliyet Raporu'), 'suppliers', menus=(MENU_SUPPLIERS,), permission=PROFIT,
        description=_lazy('Tedarikçiden alınan mal ve has maliyeti'))
def supplier_cost(ctx):
    lines, details = {}, []
    for p in goods(ctx).filter(transaction_type='PURCHASE', supplier__isnull=False).order_by('-date'):
        name, gram, hs = supplier_name(p.supplier), dec(p.gram), dec(p.price_hs)
        line = lines.setdefault(p.supplier_id, {'supplier': name, 'count': 0, 'piece': 0, 'gram': ZERO, 'hs': ZERO,
                                                'amount': ZERO, 'weighed': ZERO, 'weighed_hs': ZERO})
        line['count'] += 1
        line['piece'] += p.piece or 0
        line['gram'] += gram
        line['hs'] += hs
        line['amount'] += dec(p.amount)
        if gram:
            line['weighed'] += gram
            line['weighed_hs'] += hs
        details.append({'date': p.date, 'no': p.process_no, 'supplier': name,
                        'product': p.product.name if p.product else '', 'piece': p.piece, 'gram': gram, 'hs': hs,
                        'mill': hs / gram * 1000 if gram else None, 'amount': dec(p.amount)})
    rows = sorted(lines.values(), key=lambda line: -line['hs'])
    for line in rows:
        line['mill'] = line['weighed_hs'] / line['weighed'] * 1000 if line['weighed'] else None
    return Report(
        cards=[Card(_('Alınan Gram'), total(rows, 'gram'), 'gram'), Card(_('Alınan Has'), total(rows, 'hs'), 'has'),
               Card(_('Alış Tutarı'), total(rows, 'amount'))],
        tables=[Table(_('Tedarikçiler'), [
            Column('supplier', _('Tedarikçi')), Column('count', _('Alış Adedi'), 'int', True),
            Column('piece', _('Adet'), 'int', True), Column('gram', _('Gram'), 'gram', True),
            Column('hs', _('Has'), 'has', True), Column('mill', _('Ortalama Milyem'), 'fx'),
            Column('amount', _('Tutar'), 'money', True)], rows),
            Table(_('Alışlar'), [
                Column('date', _('Tarih'), 'datetime'), Column('no', _('İşlem No')), Column('supplier', _('Tedarikçi')),
                Column('product', _('Ürün')), Column('piece', _('Adet'), 'int', True),
                Column('gram', _('Gram'), 'gram', True), Column('hs', _('Has'), 'has', True),
                Column('mill', _('Milyem'), 'fx'), Column('amount', _('Tutar'), 'money', True)], details)],
        notes=[_('Milyem, işçilik dahil has maliyetinin grama oranıdır.')])


def order_balances(store, until=None):
    """Alınan para ile teslim edilen ürünün farkı. Artı: müşteriye ürün (ya da iade) borcu."""
    handed = dict(before(CustomerOrderDelivery.objects.filter(
        item__order__store=store, is_reversed=False), until, 'created_at').values_list('item__order').annotate(
        total=Sum('amount')))
    past = {}
    if until:
        for order, kind, amount in before(CustomerOrderPayment.objects.filter(
                order__store=store), until, 'created_at').values_list('order', 'kind', 'amount'):
            past[order] = past.get(order, ZERO) + (amount if kind in ('COLLECTION', 'LEDGER') else -amount)
    rows = []
    for order in CustomerOrder.objects.filter(store=store).select_related('customer'):
        paid = past.get(order.pk, ZERO) if until else order.collected + order.transferred
        delivered = handed.get(order.pk, ZERO)
        if paid != delivered:
            rows.append({'order': order, 'paid': paid, 'delivered': delivered, 'balance': paid - delivered,
                         'code': order.currency})
    return rows


@report('assets', _lazy('Genel Varlık Raporu'), 'assets', dated=False, permission=PROFIT, menus=CASH_MENUS,
        description=_lazy('Kasa, stok, alacak ve borçların toplamı'))
def assets(ctx):
    """Bugünkü durum. Değeri hesaplanamayan kalem toplama katılmaz ve açıkça yazılır."""
    rows, unvalued = [], []

    def add(group, name, amount, unit, value):
        if not amount and not value:
            return
        rows.append({'group': group, 'name': name, 'amount': amount, 'unit': unit, 'value': value})
        if value is None:
            unvalued.append(f'{group}: {name}')

    for line in currency_totals(account_lines(ctx)):
        add(_('Kasa ve Banka'), line['code'], line['close'], line['code'], ctx.in_primary(line['close'], line['code']))
    stock = stock_rows(ctx.store)
    for line in material_groups(stock):
        if line['material'] == 'GOLD':
            add(_('Stok'), line['name'], line['has'], 'HS', ctx.in_primary(line['has'], 'HS'))
        elif line['material'] == 'SILVER':
            add(_('Stok'), line['name'], line['gram'], 'g', line['cost'] or None)
        else:
            add(_('Stok'), line['name'], line['piece'], _('Adet'), line['cost'] or None)
    balances = customer_balances(ctx.store)
    for name, rows_of in ((_('Müşteri alacakları'), [b for b in balances if b['money'] > 0]),
                          (_('Müşterilere borç'), [b for b in balances if b['money'] < 0])):
        value = total(rows_of, 'money')
        add(_('Müşteriler'), name, value, ctx.currency, value)
    for line in unit_totals(supplier_balances(ctx.store)):
        name = _('Tedarikçilere borç') if line['balance'] > 0 else _('Tedarikçilerden alacak')
        add(_('Tedarikçiler'), f'{name} ({line["code"]})', -line['balance'], line['code'],
            ctx.in_primary(-line['balance'], line['code']))
    for sign, name in ((-1, _('Teslim edilen siparişlerden alacak')), (1, _('Ödenmiş, teslim edilmemiş sipariş'))):
        open_orders = [row for row in order_balances(ctx.store) if row['balance'] * sign > 0]
        for code in sorted({row['code'] for row in open_orders}):
            amount = -sum(row['balance'] for row in open_orders if row['code'] == code)
            add(_('Siparişler'), name, amount, code, ctx.in_primary(amount, code))
    groups = {}
    for row in rows:
        groups[row['group']] = groups.get(row['group'], ZERO) + dec(row['value'])
    held = sum((entry.remaining_amount_hs for entry in custody_lines(ctx.store)), ZERO)
    has = (sum((row['amount'] for row in rows if row['unit'] == 'HS'), ZERO))
    notes = [_('Altın stok ve has bakiyeleri güncel has alış fiyatıyla (%(rate)s), diğer stoklar maliyetiyle değerlenir.')
             % {'rate': f'{format_number(ctx.has_rate, 2)} {ctx.symbol}' if ctx.has_rate else _('fiyat yok')}]
    if unvalued:
        notes.append(_('Fiyatı bilinmediği için toplama katılmayanlar: %(list)s') % {'list': ', '.join(unvalued)})
    if held:
        notes.append(_('Müşteri emanetleri varlığa dahil değildir.'))
    return Report(
        cards=[Card(_('Net Varlık'), sum(groups.values(), ZERO), sub=_('Eksik kalem var') if unvalued else ''),
               *[Card(name, value) for name, value in groups.items()],
               Card(_('Net Has'), has, 'has'), *([Card(_('Müşteri Emaneti'), held, 'has')] if held else [])],
        tables=[Table(_('Varlık ve Borçlar'), [
            Column('group', _('Grup')), Column('name', _('Kalem')), Column('amount', _('Miktar'), 'gram3'),
            Column('unit', _('Birim')), Column('value', _('Değer'), 'money', True)], rows)],
        notes=notes)
