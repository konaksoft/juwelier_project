"""Gün Sonu Mutabakat: günün fişleri, tahsilatı, kasaları ve sayımları.

Ekran yalnız okur; "Günü Kapat" ve "Yeniden Aç" tek yazma işlemidir ve işlem girişini engellemez.

Satış ve alış toplamı Gün Sonu Raporu ile aynı satırlardan (`goods`), hesap bakiyeleri aynı hesaptan
(`account_lines`) gelir.
"""
from datetime import datetime, timedelta
from decimal import Decimal

from django.contrib import messages
from django.db import transaction
from django.db.models import Count, Q, Sum
from django.shortcuts import redirect, render
from django.urls import path, reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy as _lazy
from django.views.decorators.http import require_GET, require_POST

from apps.banking.models import BankTransaction, DailyCashClose
from apps.customer_orders.models import CustomerOrderDelivery
from apps.invoices.models import Invoice
from apps.customers.models import CustomerLedger
from apps.process.models import Process
from apps.process.old_account import MARK
from apps.roles.decorators import MENU_STORE, has_menu

from ..cash import account_lines, book_moves, flows, payments
from ..engine import ZERO, Context, dec
from ..models import DayEndClosing
from ..pages import page_required, pick_store, stores_of
from ..profit import customer_name, goods, person, supplier_name
from .staff import receipt_value
from .supplier_cost import booked_ids

CARRY_DAYS = 30
TOLERANCE = Decimal('0.05')
MONEY_IN = ('SALE', 'SUPPLIER_RETURN')          # karşı taraf mağazaya öder
MONEY_OUT = ('PURCHASE', 'RETURN', 'STOCK_IN', 'ORDER_IN')  # mağaza öder
OPEN = ('unfinished', 'partial', 'overpaid', 'bank', 'review')
STATES = {
    'closed': (_lazy('Kapandı'), 'success'), 'canceled': (_lazy('İptal / İade'), 'secondary'),
    'unfinished': (_lazy('İşlem tamamlanmadı'), 'warning'), 'partial': (_lazy('Kısmi tahsilat'), 'danger'),
    'overpaid': (_lazy('Fazla tahsilat'), 'warning'), 'bank': (_lazy('Banka hareketi bekleniyor'), 'warning'),
    'review': (_lazy('Manuel inceleme gerekli'), 'danger'),
}


def receipt_payments(ctx, numbers):
    """Fiş no → geçerli para hareketleri. Komisyon satırı müşteri ödemesi değildir."""
    result = {}
    numbers = list(numbers)
    for start in range(0, len(numbers), 500):
        for payment in payments(ctx).filter(process_no__in=numbers[start:start + 500]).exclude(
                payment_type__in=('COMMISSION', 'EXPENSE', 'INCOME')).select_related('bank_account').distinct():
            result.setdefault(payment.process_no, []).append(payment)
    return result


def receipt_state(ctx, rows, paid, invoices, delivered, booked, bank_feed, old_account=False):
    """Bir fişin tutarı, tahsilatı, belgesi ve durumu."""
    active = [row for row in rows if row.is_status != 'CANCELED']
    canceled = [row for row in rows if row.is_status == 'CANCELED' and row.pk in booked]
    owed = sum((dec(row.amount) if row.transaction_type in MONEY_IN else -dec(row.amount) for row in active
                if row.transaction_type in MONEY_IN + MONEY_OUT), ZERO)
    side = 1 if owed >= 0 else -1
    if any(row.product and row.product.is_currency for row in active):
        # Döviz alım satımında malın kendisi olan döviz de kasaya yazılır; o bacak ödeme değildir.
        paid = [p for p in paid if not (p.bank_account and p.bank_account.currency != ctx.currency
                                        and p.is_output == (side > 0))]
    received = side * sum((-receipt_value(ctx, p) if p.is_output else receipt_value(ctx, p) for p in paid), ZERO)
    total, difference = abs(owed), received - abs(owed)
    commission = sum((dec(p.commission_amount) for p in paid if p.payment_type == 'CREDIT_CARD' and not p.is_output), ZERO)
    if commission and abs(difference - commission) <= TOLERANCE:
        difference = ZERO  # Komisyonu müşteri ödemiş; fazla tahsilat değildir.
    else:
        commission = ZERO
    wholesale = any(row.process_type == 'WHOLESALE' for row in active)
    note = ''
    if active and not paid and all(row.pk in delivered for row in active):
        difference, note = ZERO, _('Sipariş teslimi: ödeme siparişte takip edilir')
    elif active and old_account and abs(difference) > TOLERANCE:
        difference, note = ZERO, _('Fark müşterinin eski hesabıyla kapandı')
    elif wholesale and abs(difference) > TOLERANCE:
        difference, note = ZERO, _('Kalan tutar tedarikçi carisinde')
    waiting = [p for p in paid if p.payment_type == 'TRANSFER' and not p.matched_bank_transaction_id
               and p.reconciliation_status not in ('NOT_REQUIRED', 'MATCHED', 'MANUAL')] if bank_feed else []

    documents = [invoice for invoice in invoices if invoice.kind == 'INVOICE']
    issued = [invoice for invoice in documents if invoice.status == 'ISSUED']
    if not active:
        # İptal edilen fişin faturası hâlâ geçerliyse ya da parası geri dönmemişse kullanıcı bakmalı.
        state = 'review' if issued or abs(difference) > TOLERANCE else 'canceled'
    elif canceled:
        state = 'review'
    elif any(row.is_status != 'COMPLETED' for row in active):
        state = 'unfinished'
    elif difference > TOLERANCE:
        state = 'overpaid'
    elif difference < -TOLERANCE:
        state = 'partial'
    else:
        state = 'bank' if waiting else 'closed'
    first = rows[0]
    party = customer_name(first.customer) or supplier_name(first.supplier)
    sale = bool(active) and any(row.transaction_type == 'SALE' for row in active)
    return {
        'no': first.process_no or '', 'date': timezone.localtime(first.date), 'party': party, 'total': total,
        'paid': received, 'commission': commission, 'difference': difference if abs(difference) > TOLERANCE else ZERO,
        'note': note, 'state': state, 'label': str(STATES[state][0]), 'tone': STATES[state][1], 'open': state in OPEN,
        'completed': bool(active) and all(row.is_status == 'COMPLETED' for row in active),
        'settled': abs(difference) <= TOLERANCE, 'transfer': any(p.payment_type == 'TRANSFER' for p in paid),
        'bank_ok': not waiting, 'sale': sale, 'issued': bool(issued),
        'draft': not issued and any(invoice.status == 'DRAFT' for invoice in documents),
        'documents': [invoice for invoice in issued if invoice.number]}


def receipts(ctx, start, end):
    """Dönemin fişleri; açık olanlar önce."""
    rows = list(Context(ctx.store, ctx.user, start, end).in_period(
        Process.objects.filter(store=ctx.store, bank_account__isnull=True).filter(
            Q(is_deleted=False) | Q(is_status='CANCELED'))).select_related('customer', 'supplier', 'product').order_by('date', 'id'))
    groups = {}
    for row in rows:
        groups.setdefault(row.process_no or f'#{row.pk}', []).append(row)
    numbers = [number for number in groups if not number.startswith('#')]
    paid, invoices = receipt_payments(ctx, numbers), {}
    for invoice in Invoice.objects.filter(store=ctx.store, process_no__in=numbers).defer('pdf', 'xml'):
        invoices.setdefault(invoice.process_no, []).append(invoice)
    delivered = set(CustomerOrderDelivery.objects.filter(
        process__in=[row.pk for row in rows], is_reversed=False).values_list('process_id', flat=True))
    booked = booked_ids(ctx.store, [row for row in rows if row.is_status == 'CANCELED'])
    bank_feed = BankTransaction.objects.filter(store=ctx.store).exists()
    on_account = set(CustomerLedger.objects.filter(
        store=ctx.store, process_no__in=numbers, description__startswith=MARK,
    ).values_list('process_no', flat=True))
    result = [receipt_state(ctx, lines, paid.get(number, []), invoices.get(number, []), delivered, booked, bank_feed,
                            number in on_account)
              for number, lines in groups.items()]
    return sorted(result, key=lambda receipt: (not receipt['open'], receipt['date']))


def channels(ctx):
    """Ödeme türüne göre giren ve çıkan; yalnız ana para birimi hesapları."""
    lines = {kind: {'in': ZERO, 'out': ZERO, 'net': ZERO} for kind in ('CASH', 'CREDIT_CARD', 'TRANSFER')}
    for group in ctx.in_period(payments(ctx)).filter(
            bank_account__currency=ctx.currency, payment_type__in=lines).order_by().values('payment_type').annotate(
            money_in=Sum('amount', filter=Q(is_output=False)), money_out=Sum('amount', filter=Q(is_output=True))):
        line = lines[group['payment_type']]
        line['in'], line['out'] = dec(group['money_in']), dec(group['money_out'])
    own = [move for move in book_moves(ctx) if move.bank_account.currency == ctx.currency]
    for kind, (money_in, money_out) in flows(own, lambda move: move.payment_type).items():
        if kind in lines:
            lines[kind]['in'] += money_in
            lines[kind]['out'] += money_out
    for line in lines.values():
        line['net'] = line['in'] - line['out']
    return lines


def goods_totals(ctx):
    rows = {group['transaction_type']: (dec(group['money']), group['receipts']) for group in goods(ctx).order_by().values(
        'transaction_type').annotate(money=Sum('amount'), receipts=Count('process_no', distinct=True))}
    empty = (ZERO, 0)
    return {'sale': rows.get('SALE', empty), 'purchase': rows.get('PURCHASE', empty), 'back': rows.get('RETURN', empty)}


def build(ctx):
    day = ctx.start
    rows = receipts(ctx, day, day)
    carried = [row for row in receipts(ctx, day - timedelta(days=CARRY_DAYS), day - timedelta(days=1)) if row['open']]
    counts = list(DailyCashClose.objects.filter(store=ctx.store, date=day).select_related(
        'bank_account', 'closed_by').order_by('bank_account__name'))
    active = [row for row in rows if row['state'] != 'canceled']
    sales = [row for row in active if row['sale'] and row['completed']]
    return {
        'rows': rows, 'carried': carried, 'totals': goods_totals(ctx), 'channels': channels(ctx),
        'accounts': account_lines(ctx),
        'counts': [{'account': c.bank_account.name, 'code': c.bank_account.currency, 'system': c.system_balance,
                    'counted': c.physical_count, 'difference': c.difference, 'user': person(c.closed_by), 'note': c.note or ''}
                   for c in counts],
        'count_gap': sum(1 for c in counts if c.difference),
        'closed': sum(1 for row in rows if row['state'] == 'closed'), 'open_count': sum(1 for row in rows if row['open']),
        'canceled': len(rows) - len(active), 'issued': sum(1 for row in sales if row['issued']),
        'drafts': sum(1 for row in sales if row['draft']), 'uninvoiced': sum(1 for row in sales if not row['issued'])}


def can_close(user, store):
    """Günü yalnız kendi mağazasının yöneticisi kapatır ve açar."""
    return store is not None and store.pk == user.store_id and has_menu(user, MENU_STORE)


def frozen(figures):
    """Kapatma anındaki rakamlar; sonradan gelen kayıtlar bunları değiştirmez."""
    return {
        'sale': str(figures['totals']['sale'][0]), 'purchase': str(figures['totals']['purchase'][0]),
        'back': str(figures['totals']['back'][0]), 'receipts': len(figures['rows']),
        'channels': {kind: str(line['net']) for kind, line in figures['channels'].items()},
        'accounts': [{'account': line['account'], 'code': line['code'], 'close': str(line['close'])}
                     for line in figures['accounts']],
        **{key: figures[key] for key in ('closed', 'open_count', 'canceled', 'issued', 'uninvoiced', 'count_gap')}}


@page_required('day_end')
@require_POST
def close(request):
    store, today = request.user.store, timezone.localdate()
    try:
        day = datetime.strptime(request.POST.get('date') or '', '%Y-%m-%d').date()
    except ValueError:
        day = None
    closing, note = request.POST.get('action') == 'close', (request.POST.get('note') or '').strip()[:500]
    if not can_close(request.user, store):
        messages.error(request, _('Bu işlem için yetkiniz yok.'))
    elif day is None or day > today:
        messages.error(request, _('Tarih geçersiz.'))
    elif not closing and not note:
        messages.error(request, _('Günü yeniden açmak için bir neden yazın.'))
    else:
        with transaction.atomic():
            # Mağaza satırı kilitlenir: aynı günü iki kişi aynı anda kapatırsa ikincisi birincinin kaydını görür.
            type(store).objects.select_for_update().get(pk=store.pk)
            record = DayEndClosing.objects.filter(store=store, date=day).first()
            if (record is not None and record.is_closed) == closing:
                messages.warning(request, _('Bu gün zaten kapalı.') if closing else _('Bu gün zaten açık.'))
            else:
                record = record or DayEndClosing(store=store, date=day)
                if closing:
                    record.summary = frozen(build(Context(store, request.user, day, day)))
                    record.open_count = record.summary['open_count']
                record.record(closing, request.user, note)
                record.save()
                messages.success(request, _('Gün kapatıldı.') if closing else _('Gün yeniden açıldı.'))
    return redirect(f"{reverse('reports:day_end')}?date={day or today:%Y-%m-%d}")


@page_required('day_end')
@require_GET
def index(request):
    store, today = pick_store(request), timezone.localdate()
    context = {'store': store, 'stores': stores_of(request.user), 'day': today, 'today': today, 'carry_days': CARRY_DAYS}
    try:
        day = datetime.strptime(request.GET.get('date') or f'{today:%Y-%m-%d}', '%Y-%m-%d').date()
        if day > today:
            context['error'] = _('İleri bir tarih seçilemez.')
    except ValueError:
        day, context['error'] = today, _('Tarih geçersiz.')
    if store is None:
        context['error'] = _('Kullanıcıya bağlı mağaza bulunamadı.')
    if 'error' not in context:
        ctx = Context(store, request.user, day, day)
        closing = DayEndClosing.objects.filter(store=store, date=day).first()
        context.update(build(ctx), day=day, symbol=ctx.symbol, code=ctx.currency, ready=True, closing=closing,
                       frozen={**closing.summary, **{key: dec(closing.summary.get(key)) for key in ('sale', 'purchase')},
                               'channels': {kind: dec(value) for kind, value in closing.summary.get('channels', {}).items()}
                               } if closing else {},
                       history=[{**event, 'at': datetime.fromisoformat(event['at'])}
                                for event in reversed(closing.history)] if closing else [],
                       can_close=can_close(request.user, store))
    return render(request, 'management/reports/day_end.html', context)


urlpatterns = [
    path('day-end/', index, name='day_end'),
    path('day-end/close/', close, name='day_end_close'),
]
