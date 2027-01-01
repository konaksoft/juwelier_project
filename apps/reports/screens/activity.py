"""Mağaza Aktivitesi: kim ne yaptı, kasaya ve stoğa ne girdi, ne çıktı.

Satış tutarı KDV hariçtir ve Kâr Raporu ile aynıdır. Kasa rakamları Kasa ve Banka Raporu'ndaki
kuralla hesaplanır; kasalar arası aktarma ve elle bakiye düzeltmesi sayılmaz.
"""
from collections import Counter, defaultdict
from datetime import time

from django.db.models import Q
from django.http import Http404, JsonResponse
from django.shortcuts import render
from django.urls import path
from django.utils import timezone
from django.utils.functional import cached_property
from django.utils.translation import gettext as _
from django.views.decorators.http import require_GET

from apps.process.models import Payment, Process
from apps.stock_management.models import StockLedger

from ..access import has_package_permission
from ..cash import book_moves, native_amount, payments
from ..engine import ZERO, Card, Column, Report, Table, dec, format_number
from ..pages import page_required, pick_store, stores_of
from ..profit import PROFIT, customer_name, net_amount, person, product_name, sale_figures, supplier_name, total
from ..stock import moved, movements
from .staff import (
    CHANNELS, COLLECTED, UNKNOWN, download, employee_key, employee_name, employee_options, payment_code, period_text,
    receipt_key, with_context,
)

PAGE = 50
GOODS = ('SALE', 'PURCHASE', 'RETURN')
OPENING, CLOSING = time(9), time(20)
BUCKETS = {'CASH': 'cash', 'CREDIT_CARD': 'card', 'TRANSFER': 'transfer'}
ACCOUNT_BUCKETS = {'BANK': 'transfer', 'POS': 'card'}


def is_transfer(payment):
    """Aynı mağazanın kasaları arasındaki aktarma."""
    return (payment.process_no or '').startswith(('V-', 'VIR-'))


class Activity:
    """Seçili mağaza, dönem, personel ve türün hareketleri. Her parça bir kez okunur."""

    def __init__(self, ctx, params, employee=None):
        self.ctx = ctx
        self.employee = employee if employee is not None else params.get('employee') or ''
        self.channel = params.get('type') if params.get('type') in CHANNELS else ''

    @property
    def filter_text(self):
        names = {item['id']: item['name'] for item in employee_options(self.ctx.store)}
        names[UNKNOWN] = _('Bilinmeyen Personel')
        return ' · '.join(filter(None, (names.get(self.employee), str(CHANNELS.get(self.channel, '')))))

    @cached_property
    def processes(self):
        queryset = self.ctx.in_period(Process.objects.filter(store=self.ctx.store, bank_account__isnull=True)).filter(
            Q(is_status='COMPLETED', is_deleted=False) | Q(is_status='CANCELED')).select_related(
            'product', 'product__category', 'customer', 'supplier', 'employee').order_by('-date')
        if self.channel:
            queryset = queryset.filter(process_type=self.channel)
        return [p for p in queryset if not self.employee or employee_key(p) == self.employee]

    @cached_property
    def goods(self):
        """Ürün satırları; döviz işlemi ürün satışı değildir."""
        return [p for p in self.processes if p.transaction_type in GOODS and not (p.product and p.product.is_currency)]

    @cached_property
    def active(self):
        return [p for p in self.goods if p.is_status == 'COMPLETED']

    @cached_property
    def cancelled(self):
        return [p for p in self.goods if p.is_status == 'CANCELED']

    def attribute(self, queryset):
        """Ödemeyi yapan kişi: kaydı giren, o yoksa fişin personeli. [(ödeme, fişin satırları, kişi)]"""
        rows = list(queryset.select_related('bank_account', 'performed_by'))
        numbers = {p.process_no for p in rows if p.process_no}
        groups = {p.process_group_id for p in rows if p.process_group_id}
        by_number, by_group = defaultdict(list), defaultdict(list)
        if numbers or groups:
            for process in Process.objects.filter(store=self.ctx.store, bank_account__isnull=True).filter(
                    Q(process_no__in=numbers) | Q(process_group__in=groups)).select_related('employee', 'product'):
                by_number[process.process_no].append(process)
                by_group[process.process_group_id].append(process)
        found = []
        for payment in rows:
            lines = (by_group[payment.process_group_id] if payment.process_group_id else []) or (
                by_number[payment.process_no] if payment.process_no else [])
            user = payment.performed_by or next((line.employee for line in lines if line.employee), None)
            if self.employee and (str(user.pk) if user else UNKNOWN) != self.employee:
                continue
            if self.channel and not any(line.process_type == self.channel for line in lines):
                continue
            found.append((payment, lines, user))
        return found

    @cached_property
    def moves(self):
        rows, found = [], self.attribute(self.ctx.in_period(payments(self.ctx)).order_by('-date'))
        if not self.channel:
            found += [(move, [], move.performed_by) for move in book_moves(self.ctx) if not self.employee or self.employee == (
                str(move.performed_by.pk) if move.performed_by else UNKNOWN)]
        for payment, lines, user in found:
            account = payment.bank_account
            code = payment_code(payment, self.ctx.currency)
            bucket = BUCKETS.get(payment.payment_type) or ACCOUNT_BUCKETS.get(account.account_type if account else '', 'cash')
            rows.append({
                'payment': payment, 'lines': lines, 'user': user, 'code': code, 'bucket': bucket,
                'amount': native_amount(payment, account.currency if account else self.ctx.currency, self.ctx.currency),
                # Bir ürün satışının, alışının ya da iadesinin ödemesi mi?
                'receipt': any(line.transaction_type in GOODS and not (line.product and line.product.is_currency)
                               for line in lines),
                'counted': not is_transfer(payment) and payment.payment_type != 'ADJUSTMENT'})
        return rows

    @cached_property
    def counted(self):
        return [move for move in self.moves if move['counted']]

    def flow(self, rows):
        money_in = sum((r['amount'] for r in rows if not r['payment'].is_output), ZERO)
        money_out = sum((r['amount'] for r in rows if r['payment'].is_output), ZERO)
        return {'in': money_in, 'out': money_out, 'net': money_in - money_out}

    @cached_property
    def cashbox(self):
        own = [r for r in self.counted if r['code'] == self.ctx.currency]
        codes = sorted({r['code'] for r in self.counted} - {self.ctx.currency})
        return {**{name: self.flow([r for r in own if r['bucket'] == name]) for name in ('cash', 'card', 'transfer')},
                'total': self.flow(own),
                'foreign': [{'code': code, **self.flow([r for r in self.counted if r['code'] == code])} for code in codes]}

    def loose_cash(self, output):
        """Mal alım satımı dışındaki nakit: ana para birimi toplamı ve döviz metni."""
        rows = [r for r in self.counted if not r['receipt'] and r['bucket'] == 'cash' and r['payment'].is_output == output]
        foreign = Counter()
        for row in rows:
            if row['code'] != self.ctx.currency:
                foreign[row['code']] += row['amount']
        return (sum((r['amount'] for r in rows if r['code'] == self.ctx.currency), ZERO),
                ' · '.join(f'{format_number(amount, 2)} {code}' for code, amount in sorted(foreign.items())))

    @cached_property
    def stock(self):
        queryset = self.ctx.in_period(movements(self.ctx.store), 'created_on').exclude(
            reason__in=(StockLedger.Reason.TRANSFER_IN, StockLedger.Reason.TRANSFER_OUT))
        if self.employee:
            queryset = queryset.filter(created_by=None if self.employee == UNKNOWN else self.employee_pk)
        if self.channel:
            numbers = {p.process_no for p in self.processes if p.process_no}
            queryset = queryset.filter(ref_id__in=numbers | {str(p.pk) for p in self.processes})
        figures = queryset.order_by().aggregate(
            in_gram=moved('quantity_gram', 'IN'), out_gram=moved('quantity_gram', 'OUT'),
            in_piece=moved('quantity_pieces', 'IN'), out_piece=moved('quantity_pieces', 'OUT'))
        return {key: value or 0 for key, value in figures.items()}

    @property
    def employee_pk(self):
        """Adresten gelen kimlik; mağazanın listesinde yoksa hiçbir kayda uymaz."""
        known = {item['id'] for item in employee_options(self.ctx.store)}
        return self.employee if self.employee in known else -1

    def line(self, rows, cancelled, moves):
        sales = [p for p in rows if p.transaction_type == 'SALE']
        bought = [p for p in rows if p.transaction_type == 'PURCHASE']
        returned = [p for p in rows if p.transaction_type == 'RETURN']
        income = dict.fromkeys(COLLECTED, ZERO)
        for move in moves:
            payment = move['payment']
            if move['code'] == self.ctx.currency and not payment.is_output and payment.payment_type in income:
                income[payment.payment_type] += dec(payment.amount)
        return {
            'sale': sum((net_amount(p) for p in sales), ZERO), 'sale_count': len(sales),
            'sold_hs': sum((dec(p.price_hs) for p in sales), ZERO),
            'purchase': sum((dec(p.amount) for p in bought), ZERO), 'purchase_count': len(bought),
            'returns': sum((dec(p.amount) for p in returned), ZERO), 'return_count': len(returned),
            'line_count': len(rows), 'receipt_count': len({receipt_key(p) for p in rows}),
            'cancel_count': len(cancelled), 'cancel_receipts': len({receipt_key(p) for p in cancelled}),
            'collected': sum(income.values(), ZERO), 'income': income}

    @cached_property
    def summary(self):
        received, received_fx = self.loose_cash(False)
        paid, paid_fx = self.loose_cash(True)
        return {**self.line(self.active, self.cancelled, self.counted), 'received': received, 'received_fx': received_fx,
                'paid': paid, 'paid_fx': paid_fx}

    @cached_property
    def staff(self):
        people = {}

        def bag(user):
            key = str(user.pk) if user else UNKNOWN
            return people.setdefault(key, {'id': key, 'name': employee_name(user), 'rows': [], 'cancelled': [], 'moves': [],
                                           'last': None})

        for process in self.goods:
            entry = bag(process.employee)
            entry['cancelled' if process.is_status == 'CANCELED' else 'rows'].append(process)
            entry['last'] = max(entry['last'] or process.date, process.date)
        for move in self.counted:
            entry = bag(move['user'])
            entry['moves'].append(move)
            entry['last'] = max(entry['last'] or move['payment'].date, move['payment'].date)
        rows = [{'id': e['id'], 'name': e['name'], 'last': e['last'], **self.line(e['rows'], e['cancelled'], e['moves'])}
                for e in people.values()]
        return sorted(rows, key=lambda row: (-row['sale'], row['name']))

    @cached_property
    def timeline(self):
        """İşlem satırları ile bir işleme bağlı olmayan para hareketleri, en yeni üstte."""
        symbol, rows = self.ctx.symbol, []
        for p in self.processes:
            currency = bool(p.product and p.product.is_currency)
            amount = net_amount(p) if p.transaction_type == 'SALE' else dec(p.amount)
            # Has hesabıyla yapılan toptan işlemin para tutarı yoktur.
            text = (f'{format_number(p.price_hs, 3)} g HAS' if not amount and p.price_hs
                    else f'{format_number(amount, 2)} {symbol}')
            rows.append({
                'at': p.date, 'flow': p.transaction_type, 'kind': str(p.get_transaction_type_display()),
                'title': product_name(p) or str(p.get_transaction_type_display()),
                'barcode': (p.product.barcode or '') if p.product else '',
                'tags': [str(p.get_process_type_display())] + ([_('Döviz')] if currency else []),
                'employee': employee_name(p.employee), 'party': customer_name(p.customer) or supplier_name(p.supplier),
                'no': p.process_no or '', 'cancelled': p.is_status == 'CANCELED', 'event': False,
                'amount': text})
        for move in self.moves:
            payment = move['payment']
            if move['lines']:
                continue
            if is_transfer(payment):
                kind = _('Kasalar arası aktarma')
            elif payment.payment_type in ('EXPENSE', 'INCOME', 'ADJUSTMENT', 'COMMISSION'):
                kind = str(payment.get_payment_type_display())
            else:
                kind = getattr(payment, 'label', '') or (_('Verilen ödeme') if payment.is_output else _('Alınan ödeme'))
            unit = symbol if move['code'] == self.ctx.currency else move['code']
            rows.append({
                'at': payment.date, 'flow': 'EVENT', 'kind': kind, 'barcode': '', 'tags': [],
                'title': payment.notes or payment.reference or kind, 'employee': employee_name(move['user']),
                'party': payment.bank_account.name if payment.bank_account else '', 'no': payment.process_no or '',
                'cancelled': False, 'event': True,
                'amount': f'{"−" if payment.is_output else "+"}{format_number(move["amount"], 2)} {unit}'})
        return sorted(rows, key=lambda row: row['at'], reverse=True)

    def timeline_page(self, page):
        first = (page - 1) * PAGE
        items = []
        for row in self.timeline[first:first + PAGE]:
            at = timezone.localtime(row['at'])
            items.append({**row, 'at': None, 'date': f'{at:%d.%m.%Y}', 'time': f'{at:%H:%M}'})
        return {'items': items, 'total': len(self.timeline), 'has_next': len(self.timeline) > first + PAGE}

    @cached_property
    def risks(self):
        """Bakılması gereken hareketler: çok iptal, mesai dışı işlem, fişsiz nakit, elle bakiye düzeltme."""
        events = []

        def add(severity, title, text, user=None, no='', at=None):
            events.append({'severity': severity, 'title': title, 'text': text, 'no': no, 'at': at,
                           'employee': employee_name(user) if user is not False else ''})

        people = defaultdict(lambda: [None, 0, 0])
        for process in self.goods:
            entry = people[employee_key(process)]
            entry[0] = process.employee
            entry[1] += 1
            entry[2] += process.is_status == 'CANCELED'
        for user, count, cancelled in people.values():
            if cancelled >= 3:
                add('high' if cancelled >= 6 else 'medium', _('Çok sayıda iptal'),
                    _('%(count)s ürün satırı iptal edildi.') % {'count': cancelled}, user)
            share = cancelled * 100 / count
            if count >= 5 and share >= 40:
                add('high' if share >= 60 else 'medium', _('İptal oranı yüksek'),
                    _('%(count)s satırın %(cancelled)s tanesi iptal edildi (%%%(share)s).') % {
                        'count': count, 'cancelled': cancelled, 'share': round(share)}, user)
        late = {}
        for process in self.goods:
            at = timezone.localtime(process.date)
            if not OPENING <= at.time() < CLOSING:
                late.setdefault(receipt_key(process), (process, at))
        for process, at in list(late.values())[:PAGE]:
            add('low', _('Mesai dışı işlem'), _('%(when)s · %(product)s') % {
                'when': f'{at:%d.%m.%Y %H:%M}', 'product': product_name(process)}, process.employee, process.process_no or '',
                process.date)
        loose = [m for m in self.moves if not m['lines'] and not m['payment'].process_no and (
            m['payment'].payment_type == 'ADJUSTMENT' or (m['bucket'] == 'cash' and m['payment'].payment_type not in ('EXPENSE', 'INCOME')))]
        for move in loose[:PAGE]:
            payment = move['payment']
            unit = self.ctx.symbol if move['code'] == self.ctx.currency else move['code']
            add('medium', _('Elle bakiye düzeltme') if payment.payment_type == 'ADJUSTMENT' else _('Fişsiz kasa hareketi'),
                f'{timezone.localtime(payment.date):%d.%m.%Y %H:%M} · {"−" if payment.is_output else "+"}'
                f'{format_number(move["amount"], 2)} {unit}'
                + (f' · {payment.bank_account.name}' if payment.bank_account else ''), move['user'], '', payment.date)
        undone = defaultdict(lambda: [None, 0])
        for _payment, _lines, user in self.attribute(self.cancelled_payments):
            entry = undone[user.pk if user else None]
            entry[0] = user
            entry[1] += 1
        for user, count in undone.values():
            if count >= 3:
                add('medium', _('Çok sayıda ödeme iptali'), _('%(count)s ödeme iptal edildi.') % {'count': count}, user)
        order = {'high': 0, 'medium': 1, 'low': 2}
        return sorted(events, key=lambda event: order[event['severity']])

    @property
    def cancelled_payments(self):
        store = self.ctx.store
        return self.ctx.in_period(Payment.objects.filter(
            Q(bank_account__store=store) | Q(bank_account__isnull=True, process_group__store=store), is_cancelled=True),
            'cancelled_at')

    @cached_property
    def trail(self):
        """Her ürün satırının işlem anında kaydedilen tutar, kur, maliyet ve kârı."""
        rows = []
        for p in self.goods:
            sale, cancelled = p.transaction_type == 'SALE', p.is_status == 'CANCELED'
            _revenue, cost, profit, cost_hs, profit_hs = sale_figures(p) if sale else (None,) * 5
            reasons = []
            if sale and not cancelled:
                if cost is None:
                    reasons.append(_('Maliyet kayıtlı değil'))
                elif profit is not None and profit < 0:
                    reasons.append(_('Maliyetinin altında satılmış'))
            rate = p.hs_rate_buy_eur if p.transaction_type == 'PURCHASE' else p.hs_rate_sale_eur
            status = ('canceled', _('İptal edildi')) if cancelled else (
                ('missing', _('Maliyeti eksik')) if sale and cost is None else ('completed', _('Tamamlandı')))
            rows.append({
                'date': p.date, 'employee': employee_name(p.employee), 'no': p.process_no or '',
                'channel': str(p.get_process_type_display()), 'flow': p.transaction_type,
                'kind': str(p.get_transaction_type_display()), 'product': product_name(p),
                'piece': p.piece, 'gram': dec(p.gram), 'amount': net_amount(p) if sale else dec(p.amount),
                'hs': dec(p.price_hs), 'rate': dec(rate) or None, 'cost': cost, 'cost_hs': cost_hs, 'profit': profit,
                'profit_hs': profit_hs, 'status': status[0], 'status_text': status[1], 'reasons': reasons})
        return rows

    def trail_rows(self, params):
        """Finansal izlerin kendi süzgeçleri: arama, ürün, durum, yalnız kontrol edilecekler."""
        words = (params.get('q') or '').casefold().split()
        product, status = params.get('product') or '', params.get('status') or ''
        return [row for row in self.trail
                if all(word in f'{row["no"]} {row["product"]}'.casefold() for word in words)
                and (not product or row['product'] == product) and (not status or row['status'] == status)
                and (params.get('check') != '1' or row['reasons'])]


def with_activity(view):
    """Yetki, mağaza ve dönem kapısı; görünüme Activity verir."""
    @with_context
    def wrapped(request, ctx, *args, **kwargs):
        return view(request, Activity(ctx, request.GET), *args, **kwargs)
    return page_required('activity')(require_GET(wrapped))


def forbidden():
    return JsonResponse({'result': False, 'msg': _('Bu rapor için yetkiniz yok.')}, status=403)


@page_required('activity')
@require_GET
def index(request):
    return render(request, 'management/reports/activity.html', {
        'stores': stores_of(request.user), 'store': pick_store(request), 'channels': Process.PROCESS_TYPE_CHOICES,
        'can_trail': has_package_permission(request.user, PROFIT)})


def local_text(value):
    return f'{timezone.localtime(value):%d.%m.%Y %H:%M}' if value else ''


@with_activity
def data(request, activity):
    ctx = activity.ctx
    return JsonResponse({
        'result': True, 'period': period_text(ctx.start, ctx.end), 'symbol': ctx.symbol, 'currency': ctx.currency,
        'summary': activity.summary, 'cashbox': activity.cashbox, 'stock': activity.stock,
        'staff': [{**row, 'last': local_text(row['last'])} for row in activity.staff],
        'people': employee_options(ctx.store)})


def page_number(request):
    try:
        return max(1, int(request.GET.get('page') or 1))
    except ValueError:
        return 1


@with_activity
def timeline(request, activity):
    return JsonResponse({'result': True, **activity.timeline_page(page_number(request))})


@with_activity
def risks(request, activity):
    counts = Counter(event['severity'] for event in activity.risks)
    return JsonResponse({'result': True, 'events': [{**event, 'at': None} for event in activity.risks],
                         'counts': {key: counts[key] for key in ('high', 'medium', 'low')}})


@page_required('activity')
@require_GET
@with_context
def staff_detail(request, ctx, employee):
    if employee != UNKNOWN and employee not in {item['id'] for item in employee_options(ctx.store)}:
        return JsonResponse({'result': False, 'msg': _('Personel bulunamadı.')}, status=404)
    activity = Activity(ctx, request.GET, employee=employee)
    parties = Counter(name for name in (customer_name(p.customer) or supplier_name(p.supplier) for p in activity.active) if name)
    products = Counter(product_name(p) for p in activity.active if product_name(p))
    return JsonResponse({
        'result': True, 'symbol': ctx.symbol, 'summary': activity.summary, 'timeline': activity.timeline_page(1),
        'cancelled_payments': len(activity.attribute(activity.cancelled_payments)), 'risks': len(activity.risks),
        'customers': [{'name': name, 'count': count} for name, count in parties.most_common(5)],
        'products': [{'name': name, 'count': count} for name, count in products.most_common(5)]})


@with_activity
def trail(request, activity):
    if not has_package_permission(request.user, PROFIT):
        return forbidden()
    rows, first = activity.trail_rows(request.GET), (page_number(request) - 1) * PAGE
    return JsonResponse({
        'result': True, 'total': len(rows), 'has_next': len(rows) > first + PAGE,
        'to_check': sum(1 for row in rows if row['reasons']),
        'products': sorted({row['product'] for row in activity.trail if row['product']}),
        'rows': [{**row, 'date': local_text(row['date'])} for row in rows[first:first + PAGE]]})


def staff_report(activity):
    summary, rows = activity.summary, [
        {**row, 'cash': row['income']['CASH'], 'card': row['income']['CREDIT_CARD'], 'transfer': row['income']['TRANSFER']}
        for row in activity.staff]
    flow = activity.cashbox['total']
    return Report(
        cards=[Card(_('Satış'), summary['sale'], sub=_('KDV hariç')), Card(_('Alış'), summary['purchase']),
               Card(_('Net Kasa'), flow['net']), Card(_('Fiş Sayısı'), summary['receipt_count'], 'int')],
        tables=[Table(_('Personel'), [
            Column('name', _('Personel')), Column('receipt_count', _('Fiş'), 'int'),
            Column('line_count', _('Ürün Satırı'), 'int', True), Column('sale', _('Satış (KDV hariç)'), 'money', True),
            Column('sold_hs', _('Satış HAS'), 'has', True), Column('purchase', _('Alış'), 'money', True),
            Column('returns', _('Müşteri İadesi'), 'money', True), Column('cash', _('Nakit'), 'money', True),
            Column('card', _('Kart'), 'money', True), Column('transfer', _('Havale'), 'money', True),
            Column('collected', _('Tahsilat'), 'money', True), Column('cancel_receipts', _('İptal Fiş'), 'int'),
            Column('last', _('Son İşlem'), 'datetime')], rows)])


def timeline_report(activity):
    rows = [{**row, 'info': ' · '.join(row['tags']), 'state': _('İptal') if row['cancelled'] else ''}
            for row in activity.timeline]
    return Report(cards=[Card(_('Kayıt Sayısı'), len(rows), 'int')], tables=[Table(_('İşlem Akışı'), [
        Column('at', _('Tarih'), 'datetime'), Column('kind', _('Tür')), Column('no', _('Fiş No')),
        Column('title', _('Ürün / Açıklama')), Column('barcode', _('Barkod')), Column('employee', _('Personel')),
        Column('party', _('Müşteri / Hesap')), Column('info', _('Bilgi')), Column('amount', _('Tutar')),
        Column('state', _('Durum'))], rows)], notes=[_('Satış tutarları KDV hariçtir.')])


def risk_report(activity):
    names = {'high': _('Yüksek'), 'medium': _('Orta'), 'low': _('Düşük')}
    rows = [{**event, 'level': names[event['severity']]} for event in activity.risks]
    return Report(cards=[Card(_('Uyarı Sayısı'), len(rows), 'int')], tables=[Table(_('Dikkat Edilecek Hareketler'), [
        Column('level', _('Önem')), Column('title', _('Uyarı')), Column('employee', _('Personel')),
        Column('text', _('Açıklama')), Column('no', _('Fiş No'))], rows)])


def trail_report(activity, params):
    rows = [{**row, 'note': ', '.join(row['reasons'])} for row in activity.trail_rows(params)]
    live = [row for row in rows if row['status'] != 'canceled']
    totals = {key: total(live, key) for key in ('cost', 'cost_hs', 'profit', 'profit_hs')}
    return Report(cards=[Card(_('Kayıt Sayısı'), len(rows), 'int'),
                         Card(_('Kontrol Edilecek'), sum(1 for row in rows if row['reasons']), 'int')],
                  tables=[Table(_('Finansal İşlem İzleri'), [
                      Column('date', _('Tarih'), 'datetime'), Column('employee', _('Personel')), Column('no', _('Fiş No')),
                      Column('kind', _('Tür')), Column('product', _('Ürün')), Column('piece', _('Adet'), 'int'),
                      Column('gram', _('Gram'), 'gram'), Column('amount', _('Tutar'), 'money'), Column('hs', _('HAS'), 'has'),
                      Column('rate', _('Has Kuru'), 'money'), Column('cost', _('Maliyet'), 'money'),
                      Column('cost_hs', _('Maliyet (HAS)'), 'has'), Column('profit', _('Kâr'), 'money'),
                      Column('profit_hs', _('Kâr (HAS)'), 'has'), Column('status_text', _('Durum')),
                      Column('note', _('Not'))], rows, totals if rows else None)],
                  notes=[_('Satış tutarları KDV hariçtir. Toplamlara iptal edilen satırlar girmez.')])


@with_activity
def export(request, activity, kind, output):
    if kind == 'trail':
        if not has_package_permission(request.user, PROFIT):
            return forbidden()
        title, result = _('Finansal İşlem İzleri'), trail_report(activity, request.GET)
    elif kind in ('staff', 'timeline', 'risks'):
        title, build = {'staff': (_('Personel Aktivitesi'), staff_report), 'timeline': (_('İşlem Akışı'), timeline_report),
                        'risks': (_('Dikkat Edilecek Hareketler'), risk_report)}[kind]
        result = build(activity)
    else:
        raise Http404
    return download(activity.ctx, title, result, output, filters=activity.filter_text)


urlpatterns = [
    path('activity/', index, name='activity'),
    path('activity/data/', data, name='activity_data'),
    path('activity/timeline/', timeline, name='activity_timeline'),
    path('activity/risks/', risks, name='activity_risks'),
    path('activity/trail/', trail, name='activity_trail'),
    path('activity/staff/<str:employee>/', staff_detail, name='activity_staff'),
    path('activity/export/<str:kind>/<str:output>/', export, name='activity_export'),
]
