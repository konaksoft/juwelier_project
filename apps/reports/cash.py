"""Kasa raporları. Bakiye onaylı ve iptal edilmemiş Payment kayıtları ile Payment oluşturmayan iki işlemden
(sipariş ödemesi ve şubeler arası transfer, `book_moves`) hesaplanır.

Her hesap kendi para biriminde gösterilir; ana para birimi toplamına döviz hesapları karışmaz.
"""
from django.db.models import Count, Exists, OuterRef, Q, Sum
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy as _lazy

from apps.banking.bank_views import _extract_fx_code_from_reference
from apps.banking.models import BankAccount, CashboxLedger, DailyCashClose, IncomeExpenseLedger
from apps.banking.services import get_currency_code_from_product
from apps.process.models import Payment, Process
from apps.roles.decorators import MENU_BANK, MENU_CASH
from apps.store_transfers.models import StoreTransfer

from .engine import MAX_ROWS, ZERO, Card, Column, Report, Table, dec, format_number, ratio, report
from .profit import goods, net_amount, person, total

CASH_MENUS = (MENU_CASH, MENU_BANK)


def payments(ctx):
    """Mağazanın geçerli para hareketleri. Payment'ta mağaza alanı yoktur."""
    return Payment.objects.filter(
        Q(bank_account__store=ctx.store) | Q(bank_account__isnull=True, process_group__store=ctx.store),
        is_cancelled=False, is_approved=True)


def native_amount(payment, account_currency, primary):
    """Hareketin, hesabın kendi para birimindeki tutarı (kasa ekranıyla aynı kural)."""
    if account_currency == primary:
        return dec(payment.amount if payment.net_amount is None else payment.net_amount)
    return dec(payment.amount if payment.currency_amount is None else payment.currency_amount)


class BookMove:
    """Yalnız kasa defterinde duran hareket; raporlar Payment gibi okur."""
    process_group_id = net_amount = None

    def __init__(self, ctx, entry):
        order = next(iter(entry.customer_order_payments.all()), None)
        account = self.bank_account = entry.cashbox
        own = account.currency == ctx.currency
        base = order.amount_base if order else entry.amount_eur_equivalent or ctx.in_primary(entry.amount, entry.currency)
        self.is_order, self.date, self.is_output = order is not None, entry.created_on, not entry.is_inflow
        self.amount, self.currency_amount = dec(entry.amount if own else base), entry.amount
        self.process_no, self.notes, self.performed_by = entry.process_no, entry.description, entry.created_by
        self.reference = f'[{entry.currency}]' if account.currency == 'FX' else ''
        self.payment_type = (order.payment_type if order else '') or ('CASH' if account.account_type == 'CASH' else 'TRANSFER')
        # İptal edilen tahsilat ile onu geri alan satır
        self.is_undone = bool(order and (order.parent_id or hasattr(order, 'counter')))
        self.label = _('Şube Transferi') if not order else _('Sipariş iadesi') if self.is_output else _('Sipariş tahsilatı')

    def get_payment_type_display(self):
        return dict(Payment.PAYMENT_TYPE_CHOICES).get(self.payment_type, self.payment_type)


def book_entries(ctx):
    """Payment oluşturmayan para hareketleri: sipariş ödemeleri ve şubeler arası transferler."""
    return CashboxLedger.objects.filter(cashbox__store=ctx.store, cashbox__is_deleted=False).filter(
        Q(pk__in=CashboxLedger.objects.filter(customer_order_payments__isnull=False).values('pk'))
        | Exists(StoreTransfer.objects.filter(transfer_no=OuterRef('process_no')))).select_related('cashbox', 'created_by')


def book_moves(ctx):
    """Dönemdeki defter hareketleri, en yeni üstte. Yoldaki paranın ara hesabı hareket sayılmaz."""
    entries = ctx.in_period(book_entries(ctx), 'created_on').filter(cashbox__is_inter_branch_transit_account=False)
    return [BookMove(ctx, entry) for entry in entries.prefetch_related(
        'customer_order_payments__counter').order_by('-created_on')]


def flows(moves, key):
    """Hareketleri gruplar: anahtar → [giren, çıkan]."""
    groups = {}
    for move in moves:
        groups.setdefault(key(move), [ZERO, ZERO])[move.is_output] += move.amount
    return groups


def account_lines(ctx):
    """Hesap ve para birimi başına dönem başı, giren, çıkan, dönem sonu."""
    since, until = ctx.bounds
    accounts = {a.pk: a for a in BankAccount.objects.filter(store=ctx.store, is_deleted=False)}
    lines = {}
    for payment in payments(ctx).filter(bank_account__in=accounts, date__lt=until).only(
            'bank_account_id', 'amount', 'net_amount', 'currency_amount', 'reference', 'is_output', 'date').iterator():
        account = accounts[payment.bank_account_id]
        code = account.currency
        if code == 'FX':
            code = _extract_fx_code_from_reference(payment.reference) or _('Belirtilmemiş')
        line = lines.setdefault((account.pk, code), {
            'account': account.name, 'type': account.account_type, 'type_name': account.get_account_type_display(),
            'code': code, 'open': ZERO, 'in': ZERO, 'out': ZERO})
        amount = native_amount(payment, account.currency, ctx.currency)
        if payment.date < since:
            line['open'] += -amount if payment.is_output else amount
        else:
            line['out' if payment.is_output else 'in'] += amount
    for entry in book_entries(ctx).filter(created_on__lt=until):
        account = entry.cashbox
        transit = account.is_inter_branch_transit_account
        code = entry.currency if entry.currency != 'FX' else _('Belirtilmemiş')
        line = lines.setdefault((account.pk, code), {
            'account': _('Şubeler arası yolda') if transit else account.name, 'type': account.account_type,
            'type_name': account.get_account_type_display(), 'code': code, 'open': ZERO, 'in': ZERO, 'out': ZERO,
            'transit': transit})
        if entry.created_on < since:
            line['open'] += entry.signed_amount
        else:
            line['in' if entry.is_inflow else 'out'] += entry.amount
    rows = []
    for line in lines.values():
        if line.setdefault('transit', False):
            # Dönem içinde yola çıkıp varan para bu şubede giriş çıkış yapmış sayılmaz.
            net = line['in'] - line['out']
            line['in'], line['out'] = max(net, ZERO), max(-net, ZERO)
        line['close'] = line['open'] + line['in'] - line['out']
        if any(line[key] for key in ('open', 'in', 'out')):
            rows.append(line)
    return sorted(rows, key=lambda line: (line['type_name'], line['account'], line['code']))


def currency_totals(rows):
    groups = {}
    for row in rows:
        line = groups.setdefault(row['code'], {'code': row['code'], 'open': ZERO, 'in': ZERO, 'out': ZERO, 'close': ZERO})
        for key in ('open', 'in', 'out', 'close'):
            line[key] += row[key]
    return sorted(groups.values(), key=lambda line: line['code'])


def balance_columns(*first):
    return [*first, Column('code', _('Para Birimi')), Column('open', _('Dönem Başı'), 'fx'), Column('in', _('Giren'), 'fx'),
            Column('out', _('Çıkan'), 'fx'), Column('close', _('Dönem Sonu'), 'fx')]


def loose_note(ctx):
    """Hesabı seçilmemiş ya da silinmiş hareketler hiçbir bakiyede görünmez; kullanıcı bunu bilmeli."""
    loose = ctx.in_period(payments(ctx)).filter(Q(bank_account__isnull=True) | Q(bank_account__is_deleted=True))
    figures = loose.aggregate(count=Count('id'), money_in=Sum('amount', filter=Q(is_output=False)),
                              money_out=Sum('amount', filter=Q(is_output=True)))
    if not figures['count']:
        return []
    return [_('%(count)s para hareketi bir hesaba bağlı değil; bakiyelere girmez (giren %(in)s, çıkan %(out)s %(code)s).') % {
        'count': figures['count'], 'in': format_number(figures['money_in'], 2),
        'out': format_number(figures['money_out'], 2), 'code': ctx.currency}]


def balance_result(ctx, rows):
    own = next((g for g in currency_totals(rows) if g['code'] == ctx.currency),
               {'open': ZERO, 'in': ZERO, 'out': ZERO, 'close': ZERO})
    return Report(
        cards=[Card(_('Dönem Başı'), own['open']), Card(_('Giren'), own['in']), Card(_('Çıkan'), own['out']),
               Card(_('Dönem Sonu'), own['close'])],
        tables=[Table(_('Para Birimlerine Göre'), balance_columns(), currency_totals(rows)),
                Table(_('Hesaplar'), balance_columns(Column('account', _('Hesap')), Column('type_name', _('Tür'))), rows)],
        notes=[_('Üstteki kartlar yalnız %(code)s hesaplarını gösterir. Diğer para birimleri tabloda kendi tutarıyla yer alır.')
               % {'code': ctx.currency}, *loose_note(ctx)])


@report('cash_bank', _lazy('Kasa ve Banka Raporu'), 'cash', menus=CASH_MENUS,
        description=_lazy('Kasa, banka ve POS hesaplarının dönem hareketi'))
def cash_bank(ctx):
    result = balance_result(ctx, account_lines(ctx))
    kinds = dict(Payment.PAYMENT_TYPE_CHOICES)
    groups = ctx.in_period(payments(ctx)).filter(bank_account__currency=ctx.currency).values('payment_type').annotate(
        money_in=Sum('amount', filter=Q(is_output=False)), money_out=Sum('amount', filter=Q(is_output=True)))
    kind_rows = {str(kinds.get(g['payment_type'], g['payment_type'])): [dec(g['money_in']), dec(g['money_out'])]
                 for g in groups.order_by('payment_type')}
    own = [move for move in book_moves(ctx) if move.bank_account.currency == ctx.currency]
    for kind, amounts in flows(own, lambda m: str(m.get_payment_type_display() if m.is_order else m.label)).items():
        line = kind_rows.setdefault(kind, [ZERO, ZERO])
        line[0], line[1] = line[0] + amounts[0], line[1] + amounts[1]
    result.tables.append(Table(_('Ödeme Türüne Göre'), [
        Column('kind', _('Ödeme Türü')), Column('in', _('Giren'), 'money', True), Column('out', _('Çıkan'), 'money', True)],
        [{'kind': kind, 'in': money_in, 'out': money_out} for kind, (money_in, money_out) in kind_rows.items()],
        note=_('%(code)s hesapları, komisyon düşülmeden önceki tutarlar') % {'code': ctx.currency}))
    return result


@report('bank_balance', _lazy('Banka Bakiye Raporu'), 'cash', menus=CASH_MENUS,
        description=_lazy('Banka ve POS hesaplarının bakiyesi'))
def bank_balance(ctx):
    return balance_result(ctx, [row for row in account_lines(ctx) if row['type'] in ('BANK', 'POS')])


@report('cash_moves', _lazy('Kasa Hareket Dökümü'), 'cash', menus=CASH_MENUS,
        description=_lazy('Her para girişi ve çıkışı tek tek'))
def cash_moves(ctx):
    queryset = ctx.in_period(payments(ctx)).select_related('bank_account', 'performed_by').order_by('-date')
    booked, rows = book_moves(ctx), []
    for p in sorted([*queryset[:MAX_ROWS], *booked], key=lambda move: move.date, reverse=True)[:MAX_ROWS]:
        account = p.bank_account
        code = account.currency if account else ctx.currency
        amount = native_amount(p, code, ctx.currency)
        if code == 'FX':
            code = _extract_fx_code_from_reference(p.reference) or _('Belirtilmemiş')
        rows.append({'date': p.date, 'no': p.process_no, 'account': account.name if account else '',
                     'kind': getattr(p, 'label', '') or p.get_payment_type_display(), 'in': None if p.is_output else amount,
                     'out': amount if p.is_output else None, 'code': code, 'user': person(p.performed_by),
                     'text': p.notes or p.reference or ''})
    return Report(
        cards=[Card(_('Hareket Sayısı'), queryset.count() + len(booked), 'int')],
        tables=[Table(_('Hareketler'), [
            Column('date', _('Tarih'), 'datetime'), Column('no', _('İşlem No')), Column('account', _('Hesap')),
            Column('kind', _('Ödeme Türü')), Column('in', _('Giren'), 'fx'), Column('out', _('Çıkan'), 'fx'),
            Column('code', _('Para Birimi')), Column('user', _('Personel')), Column('text', _('Açıklama'))], rows)],
        notes=[_('En yeni 5000 hareket gösterilir.')] if len(rows) == MAX_ROWS else [])


@report('commission', _lazy('POS Komisyon Raporu'), 'cash', menus=CASH_MENUS,
        description=_lazy('Kartlı ödemelerden kesilen komisyonlar'))
def commission(ctx):
    rows = []
    for p in ctx.in_period(payments(ctx)).filter(payment_type='CREDIT_CARD', is_output=False).select_related(
            'bank_account').order_by('-date'):
        cut = dec(p.commission_amount)
        rows.append({'date': p.date, 'no': p.process_no, 'account': p.bank_account.name if p.bank_account else '',
                     'installment': p.installment or 1, 'amount': dec(p.amount), 'rate': p.commission_rate_applied,
                     'cut': cut, 'net': dec(p.amount) - cut if p.net_amount is None else dec(p.net_amount)})
    groups = {}
    for row in rows:
        line = groups.setdefault(row['account'], {'account': row['account'], 'count': 0, 'amount': ZERO, 'cut': ZERO,
                                                  'net': ZERO})
        line['count'] += 1
        for key in ('amount', 'cut', 'net'):
            line[key] += row[key]
    return Report(
        cards=[Card(_('Kartlı Ödeme'), total(rows, 'amount')), Card(_('Komisyon'), total(rows, 'cut')),
               Card(_('Hesaba Geçen'), total(rows, 'net')),
               Card(_('Ortalama Oran'), ratio(total(rows, 'cut'), total(rows, 'amount')), 'pct')],
        tables=[Table(_('Hesaplara Göre'), [
            Column('account', _('Hesap')), Column('count', _('Adet'), 'int', True),
            Column('amount', _('Tutar'), 'money', True), Column('cut', _('Komisyon'), 'money', True),
            Column('net', _('Hesaba Geçen'), 'money', True)], list(groups.values())),
            Table(_('Kartlı Ödemeler'), [
                Column('date', _('Tarih'), 'datetime'), Column('no', _('İşlem No')), Column('account', _('Hesap')),
                Column('installment', _('Taksit'), 'int'), Column('amount', _('Tutar'), 'money', True),
                Column('rate', _('Oran %'), 'fx'), Column('cut', _('Komisyon'), 'money', True),
                Column('net', _('Hesaba Geçen'), 'money', True)], rows)])


@report('currency', _lazy('Döviz Alış Satış Raporu'), 'cash', menus=CASH_MENUS,
        description=_lazy('Alınan ve satılan döviz, ortalama kurlar'))
def currency(ctx):
    queryset = ctx.in_period(Process.objects.filter(
        store=ctx.store, is_deleted=False, is_status='COMPLETED', product__is_currency=True,
        bank_account__isnull=True, transaction_type__in=('SALE', 'PURCHASE')))
    rows, groups = [], {}
    for p in queryset.select_related('product', 'employee').order_by('-date'):
        quantity = dec(p.gram) if p.product.is_gram_bullion else dec(p.piece)
        code = get_currency_code_from_product(p.product) or p.product.name
        sold = p.transaction_type == 'SALE'
        rows.append({'date': p.date, 'no': p.process_no, 'code': code, 'kind': p.get_transaction_type_display(),
                     'quantity': quantity, 'rate': dec(p.unit_price), 'amount': dec(p.amount), 'user': person(p.employee)})
        line = groups.setdefault(code, {'code': code, 'bought': ZERO, 'paid': ZERO, 'sold': ZERO, 'received': ZERO})
        line['sold' if sold else 'bought'] += quantity
        line['received' if sold else 'paid'] += dec(p.amount)
    for line in groups.values():
        line['buy_rate'] = line['paid'] / line['bought'] if line['bought'] else None
        line['sell_rate'] = line['received'] / line['sold'] if line['sold'] else None
        line['net'] = line['bought'] - line['sold']
    return Report(
        cards=[Card(_('Alınan Döviz Karşılığı'), total(groups.values(), 'paid')),
               Card(_('Satılan Döviz Karşılığı'), total(groups.values(), 'received'))],
        tables=[Table(_('Para Birimlerine Göre'), [
            Column('code', _('Para Birimi')), Column('bought', _('Alınan'), 'fx'),
            Column('buy_rate', _('Ortalama Alış Kuru'), 'rate'), Column('paid', _('Ödenen'), 'money', True),
            Column('sold', _('Satılan'), 'fx'), Column('sell_rate', _('Ortalama Satış Kuru'), 'rate'),
            Column('received', _('Alınan Tutar'), 'money', True), Column('net', _('Net Değişim'), 'fx')],
            sorted(groups.values(), key=lambda g: g['code'])),
            Table(_('İşlemler'), [
                Column('date', _('Tarih'), 'datetime'), Column('no', _('İşlem No')), Column('kind', _('İşlem Türü')),
                Column('code', _('Para Birimi')), Column('quantity', _('Miktar'), 'fx'), Column('rate', _('Kur'), 'rate'),
                Column('amount', _('Tutar'), 'money'), Column('user', _('Personel'))], rows)])


@report('expenses', _lazy('Gelir Gider Raporu'), 'cash', menus=CASH_MENUS,
        description=_lazy('Giderler, iskontolar, kur farkları ve diğer gelirler'))
def expenses(ctx):
    income_types = ('FX_GAIN_INCOME', 'OTHER_INCOME')
    rows = [{'date': e.created_on, 'kind': e.get_entry_type_display(),
             'category': e.expense_category.name if e.expense_category else '', 'text': e.description or '',
             'user': person(e.created_by), 'income': dec(e.amount_eur) if e.entry_type in income_types else ZERO,
             'expense': ZERO if e.entry_type in income_types else dec(e.amount_eur)}
            for e in ctx.in_period(IncomeExpenseLedger.objects.filter(
                store=ctx.store, is_reversed=False, parent__isnull=True), 'created_on').select_related(
                'expense_category', 'created_by').order_by('-created_on')]
    groups = {}
    for row in rows:
        name = row['category'] or row['kind']
        line = groups.setdefault(name, {'name': name, 'count': 0, 'income': ZERO, 'expense': ZERO})
        line['count'] += 1
        line['income'] += row['income']
        line['expense'] += row['expense']
    income, expense = total(rows, 'income'), total(rows, 'expense')
    return Report(
        cards=[Card(_('Gelir'), income), Card(_('Gider'), expense), Card(_('Fark'), income - expense)],
        tables=[Table(_('Türlere Göre'), [
            Column('name', _('Tür')), Column('count', _('Adet'), 'int', True), Column('income', _('Gelir'), 'money', True),
            Column('expense', _('Gider'), 'money', True)], sorted(groups.values(), key=lambda g: -g['expense'])),
            Table(_('Kayıtlar'), [
                Column('date', _('Tarih'), 'datetime'), Column('kind', _('Tür')), Column('category', _('Kategori')),
                Column('text', _('Açıklama')), Column('user', _('Personel')), Column('income', _('Gelir'), 'money', True),
                Column('expense', _('Gider'), 'money', True)], rows)],
        notes=[_('Ürün satış ve alışları bu rapora dahil değildir.')])


@report('day_end', _lazy('Gün Sonu Raporu'), 'cash', menus=CASH_MENUS,
        description=_lazy('Günün satışı, alışı, kasaları ve sayım farkları'))
def day_end(ctx):
    groups = {}
    for p in goods(ctx):
        line = groups.setdefault(p.transaction_type, {
            'kind': p.get_transaction_type_display(), 'count': 0, 'gram': ZERO, 'hs': ZERO, 'net': ZERO, 'vat': ZERO,
            'amount': ZERO})
        line['count'] += 1
        line['gram'] += dec(p.gram)
        line['hs'] += dec(p.price_hs)
        line['net'] += net_amount(p)
        line['vat'] += dec(p.vat_amount)
        line['amount'] += dec(p.amount)

    def amount(kind):
        return groups[kind]['amount'] if kind in groups else ZERO

    accounts = account_lines(ctx)
    cash_result = balance_result(ctx, accounts)
    counts = [{'date': c.date, 'account': c.bank_account.name, 'code': c.bank_account.currency,
               'system': c.system_balance, 'count': c.physical_count, 'difference': c.difference,
               'user': person(c.closed_by), 'note': c.note or ''}
              for c in DailyCashClose.objects.filter(store=ctx.store, date__range=(ctx.start, ctx.end)).select_related(
                  'bank_account', 'closed_by').order_by('date', 'bank_account__name')]
    notes = list(cash_result.notes)
    if not counts:
        notes.append(_('Bu dönemde kasa sayımı yapılmamış.'))
    off = [c for c in counts if c['difference']]
    if off:
        notes.append(_('%(count)s kasa sayımında fark var: %(list)s') % {'count': len(off), 'list': ', '.join(
            f'{c["account"]} {format_number(c["difference"], 2)} {c["code"]}' for c in off)})
    return Report(
        cards=[Card(_('Satış (KDV dahil)'), amount('SALE')), Card(_('İadeler'), amount('RETURN')),
               Card(_('Alış'), amount('PURCHASE')), cash_result.cards[1], cash_result.cards[2], cash_result.cards[3]],
        tables=[Table(_('İşlemler'), [
            Column('kind', _('İşlem Türü')), Column('count', _('Adet'), 'int'), Column('gram', _('Gram'), 'gram'),
            Column('hs', _('Has'), 'has'), Column('net', _('Net Tutar'), 'money'), Column('vat', _('KDV'), 'money'),
            Column('amount', _('Tutar'), 'money')], list(groups.values())),
            *cash_result.tables,
            Table(_('Kasa Sayımları'), [
                Column('date', _('Tarih'), 'date'), Column('account', _('Hesap')), Column('code', _('Para Birimi')),
                Column('system', _('Sistem Bakiyesi'), 'fx'), Column('count', _('Sayılan'), 'fx'),
                Column('difference', _('Fark'), 'fx'), Column('user', _('Kapatan')), Column('note', _('Not'))], counts)],
        notes=notes)
