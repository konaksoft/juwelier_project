"""Personel Performansı: personel bazında satış, kâr ve tahsilat.

Satış, maliyet ve kâr kuralları Kâr Raporu ile aynıdır (profit.py). Dönem, mağaza ve indirme
yardımcılarını Mağaza Aktivitesi ve Şube Özeti de kullanır.
"""
import io
from collections import defaultdict
from datetime import timedelta

from django.db.models import Q
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import render
from django.urls import path
from django.utils import timezone
from django.utils.text import slugify
from django.utils.translation import gettext as _
from django.views.decorators.http import require_GET, require_POST

from apps.accounts.models import Users
from apps.banking.bank_views import _extract_fx_code_from_reference
from apps.process.models import Process

from .. import bonus
from ..cash import payments
from ..engine import (
    ZERO, Card, Column, Context, PeriodError, Report, Table, dec, parse_period, present, ratio,
    write_excel, write_pdf,
)
from ..pages import page_required, pick_store, stores_of
from ..profit import category_name, goods, missing_cost_note, person, product_name, sale_row
from ..views import PDF_ROWS, XLSX, error

UNKNOWN = 'unknown'
COLLECTED = ('CASH', 'CREDIT_CARD', 'TRANSFER')
CHANNELS = dict(Process.PROCESS_TYPE_CHOICES)


# ── Üç ekranın ortak yardımcıları ──

def period_of(params):
    """Hazır dönem adı (?period=) ya da start / end. İkisi de yoksa bugün."""
    if params.get('start') or params.get('end'):
        return parse_period(params)
    today, name = timezone.localdate(), params.get('period') or 'today'
    month = today.replace(day=1)
    periods = {
        'today': (today, today),
        'yesterday': (today - timedelta(days=1),) * 2,
        'week': (today - timedelta(days=today.weekday()), today),
        'month': (month, today),
        'prevmonth': ((month - timedelta(days=1)).replace(day=1), month - timedelta(days=1)),
        '7': (today - timedelta(days=6), today),
        '30': (today - timedelta(days=29), today),
        '90': (today - timedelta(days=89), today),
    }
    if name not in periods:
        raise PeriodError(_('Tarih aralığı geçersiz.'))
    return periods[name]


def period_text(start, end):
    return f'{start:%d.%m.%Y}' if start == end else f'{start:%d.%m.%Y} – {end:%d.%m.%Y}'


def with_context(view):
    """İstekteki mağaza ve dönemle Context açar; sorun varsa JSON hata döner."""
    def wrapped(request, *args, **kwargs):
        store = pick_store(request)
        if store is None:
            return error(_('Kullanıcıya bağlı mağaza bulunamadı.'))
        try:
            start, end = period_of(request.GET)
        except PeriodError as problem:
            return error(problem)
        return view(request, Context(store, request.user, start, end), *args, **kwargs)
    return wrapped


def download(ctx, title, result, output, store_name=None, filters=''):
    """Raporu Excel ya da PDF dosyası olarak verir."""
    if output not in ('xlsx', 'pdf'):
        raise Http404
    subtitle = f'{store_name or ctx.store.title or ""} · {period_text(ctx.start, ctx.end)}'
    filename = f'{slugify(title.replace("ı", "i")) or "rapor"}-{ctx.end:%Y%m%d}.{output}'
    stream = io.BytesIO()
    if output == 'xlsx':
        if filters:
            result.notes = [f'{_("Uygulanan filtreler")}: {filters}', *result.notes]
        write_excel(title, subtitle, result, ctx.symbol, stream)
        kind, place = XLSX, 'attachment'
    else:
        for table in result.tables:
            table.totals, count = table.total_row(), len(table.rows)
            if count > PDF_ROWS:
                table.rows = table.rows[:PDF_ROWS]
                table.note = _('İlk %(shown)s satır gösteriliyor, toplam %(count)s satır. Tamamı Excel dosyasındadır.') % {
                    'shown': PDF_ROWS, 'count': count}
        write_pdf(title, subtitle, present(result, ctx.symbol, PDF_ROWS), stream, author=person(ctx.user), filters=filters)
        kind, place = 'application/pdf', 'inline'
    response = HttpResponse(stream.getvalue(), content_type=kind)
    response['Content-Disposition'] = f'{place}; filename="{filename}"'
    return response


def employee_key(process):
    return str(process.employee_id) if process.employee_id else UNKNOWN


def employee_name(user):
    return person(user) or _('Bilinmeyen Personel')


def employee_options(store):
    """Mağazanın personeli ve bu mağazada işlem yapmış kişiler."""
    worked = Process.objects.filter(store=store, employee__isnull=False).order_by().values('employee_id').distinct()
    users = Users.objects.filter(Q(store=store, is_active=True) | Q(pk__in=worked)).distinct()
    return sorted(({'id': str(user.pk), 'name': person(user)} for user in users), key=lambda item: item['name'].lower())


def cancelled_goods(ctx):
    """Dönemde yapılıp sonradan iptal edilen ürün satırları (iptalde kayıt silinmiş işaretlenir)."""
    return ctx.in_period(
        Process.objects.filter(store=ctx.store, is_status='CANCELED', bank_account__isnull=True)
    ).exclude(product__is_currency=True).select_related('product', 'product__category', 'customer', 'supplier', 'employee')


def receipt_key(row):
    """Aynı fişin satırlarını birleştiren anahtar."""
    return row.process_no or f'#{row.pk}'


def receipt_payments(ctx, processes):
    """Verilen işlemlerin fişlerine ait para hareketleri: [(ödeme, fişin işlemleri)]. Her ödeme bir kez gelir."""
    by_number, by_group = defaultdict(list), defaultdict(list)
    for process in processes:
        if process.process_no:
            by_number[process.process_no].append(process)
        if process.process_group_id:
            by_group[process.process_group_id].append(process)
    if not by_number and not by_group:
        return []
    rows = payments(ctx).filter(Q(process_no__in=list(by_number)) | Q(process_group__in=list(by_group))).select_related(
        'bank_account').distinct()
    return [(p, by_group.get(p.process_group_id) or by_number.get(p.process_no) or []) for p in rows]


def payment_code(payment, primary):
    """Ödemenin girdiği hesabın para birimi."""
    code = payment.bank_account.currency if payment.bank_account else primary
    return (_extract_fx_code_from_reference(payment.reference) or 'FX') if code == 'FX' else code


def receipt_value(ctx, payment):
    """Fiş ödemesinin ana para birimindeki tutarı. Döviz hesabına giren satış ödemesinde amount zaten karşılıktır."""
    code = payment_code(payment, ctx.currency)
    if code == ctx.currency or payment.currency_amount not in (None, payment.amount):
        return dec(payment.amount)
    return dec(ctx.in_primary(payment.amount, code))


# ── Personel Performansı ──

SUMS = ('sale', 'cost', 'profit', 'known', 'sold_hs', 'profit_hs', 'gram', 'purchase', 'returns')
COUNTS = ('lines', 'sale_count', 'pieces', 'purchase_count', 'return_count', 'cancel_count', 'unknown_cost')


def empty_line(**fields):
    return {**dict.fromkeys(SUMS, ZERO), **dict.fromkeys(COUNTS, 0),
            'payment': dict.fromkeys(COLLECTED, ZERO), 'receipts': set(), **fields}


def add_process(line, process, row):
    line['lines'] += 1
    if process.transaction_type == 'RETURN':
        line['return_count'] += 1
        line['returns'] += dec(process.amount)
    elif process.transaction_type == 'PURCHASE':
        line['purchase_count'] += 1
        line['purchase'] += dec(process.amount)
    else:
        line['sale_count'] += 1
        line['receipts'].add(receipt_key(process))
        line['pieces'] += row['piece'] or 0
        line['gram'] += dec(row['gram'])
        line['sale'] += row['revenue']
        line['sold_hs'] += row['sold_hs']
        line['profit_hs'] += dec(row['profit_hs'])
        if row['profit'] is None:
            line['unknown_cost'] += 1 if row['revenue'] else 0
        else:
            line['known'] += row['revenue']
            line['cost'] += row['cost']
            line['profit'] += row['profit']


def close_line(line, with_payments):
    line['margin'] = ratio(line['profit'], line['known'])
    line['receipt_count'] = len(line.pop('receipts'))
    line['average'] = line['sale'] / line['receipt_count'] if line['receipt_count'] else None
    line['collected'] = sum(line['payment'].values(), ZERO) if with_payments else None
    if not with_payments:
        line['payment'] = dict.fromkeys(COLLECTED)
    return line


class Filters:
    """Ekrandaki süzgeçler. Kişi, tür, kategori ve ürün yalnız seçili mağazanın satırlarında aranır."""

    def __init__(self, params):
        self.employee = params.get('employee') or ''
        self.channel = params.get('type') if params.get('type') in CHANNELS else ''
        self.category = params.get('category') or ''
        self.product = params.get('product') or ''

    @property
    def by_product(self):
        return bool(self.category or self.product)

    def person_and_channel(self, processes):
        return [p for p in processes if (not self.employee or employee_key(p) == self.employee)
                and (not self.channel or p.process_type == self.channel)]

    def product_match(self, process):
        return ((not self.category or category_name(process) == self.category)
                and (not self.product or product_name(process) == self.product))

    def text(self, names):
        parts = [names.get(self.employee, ''), str(CHANNELS.get(self.channel, '')), self.category, self.product]
        return ' · '.join(part for part in parts if part)


def performance(ctx, filters):
    active = filters.person_and_channel(goods(ctx).filter(transaction_type__in=('SALE', 'PURCHASE', 'RETURN')))
    options = {'category': sorted({category_name(p) for p in active}),
               'product': sorted({product_name(p) for p in active
                                  if product_name(p) and (not filters.category or category_name(p) == filters.category)})}
    active = [p for p in active if filters.product_match(p)]
    summary, people = empty_line(), {}

    def line_of(process):
        key = employee_key(process)
        return people.setdefault(key, empty_line(id=key, name=employee_name(process.employee)))

    for process in active:
        row = sale_row(process)
        add_process(line_of(process), process, row)
        add_process(summary, process, row)
    for process in filters.person_and_channel(cancelled_goods(ctx)):
        if filters.product_match(process):
            line_of(process)['cancel_count'] += 1
            summary['cancel_count'] += 1
    if not filters.by_product:
        # Fişte birden çok personel varsa tahsilat her birine yazılır; mağaza toplamında bir kez sayılır.
        for payment, lines in receipt_payments(ctx, [p for p in active if p.transaction_type == 'SALE']):
            if payment.is_output or payment.payment_type not in COLLECTED:
                continue
            value = receipt_value(ctx, payment)
            summary['payment'][payment.payment_type] += value
            for key in {employee_key(process) for process in lines}:
                people[key]['payment'][payment.payment_type] += value
    close_line(summary, not filters.by_product)
    rows = [close_line(line, not filters.by_product) for line in people.values()]
    return {'summary': summary, 'employees': sorted(rows, key=lambda line: (-line['sale'], line['name'])),
            'options': options}


def sale_details(ctx, filters, with_cancelled):
    """Tek tek satış satırları, en yeni üstte."""
    processes = list(goods(ctx).filter(transaction_type='SALE'))
    if with_cancelled:
        processes += cancelled_goods(ctx).filter(transaction_type='SALE')
    processes = [p for p in filters.person_and_channel(processes) if filters.product_match(p)]
    kinds = defaultdict(set)
    for payment, lines in receipt_payments(ctx, processes):
        for process in lines:
            kinds[process.pk].add(str(payment.get_payment_type_display()))
    rows = []
    for process in sorted(processes, key=lambda p: p.date, reverse=True):
        row = sale_row(process)
        cancelled = process.is_status == 'CANCELED'
        row.update(employee=employee_name(process.employee), channel=str(process.get_process_type_display()),
                   payments=sorted(kinds[process.pk]), cancelled=cancelled,
                   status=_('İptal') if cancelled else _('Tamamlandı'))
        rows.append(row)
    return rows


def performance_report(ctx, filters):
    data = bonus.add_bonus(ctx, performance(ctx, filters))
    total = data['summary']
    rows = [{**line, 'cash': line['payment']['CASH'], 'card': line['payment']['CREDIT_CARD'],
             'transfer': line['payment']['TRANSFER']} for line in data['employees']]
    sales = sale_details(ctx, filters, False)
    totals = {key: total[key] for key in (
        'lines', 'sale_count', 'sale', 'sold_hs', 'pieces', 'gram', 'cost', 'profit', 'profit_hs', 'margin', 'purchase',
        'returns', 'cancel_count', 'bonus')}
    columns = [
        Column('name', _('Personel')), Column('lines', _('Ürün Satırı'), 'int'), Column('sale_count', _('Satış Satırı'), 'int'),
        Column('sale', _('Satış (KDV hariç)'), 'money'), Column('sold_hs', _('Satış HAS'), 'has'),
        Column('pieces', _('Adet'), 'int'), Column('gram', _('Gram'), 'gram'), Column('cost', _('Maliyet'), 'money'),
        Column('profit', _('Kâr'), 'money'), Column('profit_hs', _('Kâr (HAS)'), 'has'),
        Column('margin', _('Kâr Oranı'), 'pct'), Column('rate', _('Prim Oranı'), 'pct'), Column('bonus', _('Prim'), 'money')]
    if not filters.by_product:
        columns += [Column('cash', _('Nakit'), 'money'), Column('card', _('Kart'), 'money'),
                    Column('transfer', _('Havale'), 'money')]
        totals.update(cash=total['payment']['CASH'], card=total['payment']['CREDIT_CARD'],
                      transfer=total['payment']['TRANSFER'])
    columns += [Column('purchase', _('Alış'), 'money'), Column('returns', _('Müşteri İadesi'), 'money'),
                Column('cancel_count', _('İptal'), 'int')]
    return Report(
        cards=[Card(_('Toplam Satış'), total['sale'], sub=_('KDV hariç')), Card(_('Toplam Kâr'), total['profit']),
               Card(_('Kâr Oranı'), total['margin'], 'pct'),
               *([] if filters.by_product else [Card(_('Tahsilat'), total['collected'])])],
        tables=[Table(_('Personel Listesi'), columns, rows, totals if rows else None),
                Table(_('Satışlar'), [
                    Column('date', _('Tarih'), 'datetime'), Column('no', _('Fiş No')), Column('employee', _('Personel')),
                    Column('customer', _('Müşteri')), Column('product', _('Ürün')), Column('piece', _('Adet'), 'int', True),
                    Column('gram', _('Gram'), 'gram', True), Column('revenue', _('Tutar (KDV hariç)'), 'money', True),
                    Column('profit', _('Kâr'), 'money', True), Column('sold_hs', _('HAS'), 'has', True)], sales)],
        notes=missing_cost_note(sales) + [_('Müşteri iadeleri satıştan ve kârdan düşülmez, ayrıca gösterilir.')])


@page_required('staff')
@require_GET
def index(request):
    return render(request, 'management/reports/staff.html', {
        'stores': stores_of(request.user), 'store': pick_store(request), 'channels': Process.PROCESS_TYPE_CHOICES})


@page_required('staff')
@require_GET
@with_context
def data(request, ctx):
    result = bonus.add_bonus(ctx, performance(ctx, Filters(request.GET)))
    return JsonResponse({'result': True, 'period': period_text(ctx.start, ctx.end), 'symbol': ctx.symbol,
                         'people': employee_options(ctx.store), 'can_edit': bonus.can_edit(request.user, ctx.store),
                         'can_pay': bonus.can_pay(request.user, ctx.store), **result})


@page_required('staff')
@require_GET
@with_context
def detail(request, ctx):
    filters = Filters(request.GET)
    if not filters.employee:
        return error(_('Personel seçilmedi.'))
    rows = sale_details(ctx, filters, request.GET.get('cancelled') == '1')
    for row in rows:
        row['date'] = f'{timezone.localtime(row["date"]):%d.%m.%Y %H:%M}'
    return JsonResponse({'result': True, 'rows': rows, 'symbol': ctx.symbol})


@page_required('staff')
@require_GET
@with_context
def export(request, ctx, output):
    filters = Filters(request.GET)
    names = {item['id']: item['name'] for item in employee_options(ctx.store)}
    names[UNKNOWN] = _('Bilinmeyen Personel')
    return download(ctx, _('Personel Performansı'), performance_report(ctx, filters), output, filters=filters.text(names))


# ── Personel primi ──

def bonus_action(allowed):
    """Prim yazma uçlarının ortak kapısı: yetki, mağaza, dönem ve kullanıcıya gösterilen ret."""
    def decorate(view):
        @page_required('staff')
        @require_POST
        @with_context
        def wrapped(request, ctx):
            if not allowed(request.user, ctx.store):
                return JsonResponse({'result': False, 'msg': _('Bu işlem için yetkiniz yok.')}, status=403)
            try:
                message = view(request, ctx)
            except bonus.BonusError as problem:
                return JsonResponse({'result': False, 'msg': str(problem), 'confirm': problem.confirm}, status=400)
            return JsonResponse({'result': True, 'msg': message})
        return wrapped
    return decorate


@bonus_action(bonus.can_edit)
def bonus_rate(request, ctx):
    bonus.set_rate(ctx.store, request.POST.get('employee'), request.POST.get('rate'), request.user)
    return _('Prim oranı kaydedildi.')


@bonus_action(bonus.can_pay)
def bonus_pay(request, ctx):
    post = request.POST
    bonus.pay(request, ctx, post.get('employee'), post.get('account'), post.get('amount'), post.get('note'),
              confirmed=post.get('confirmed') == '1')
    return _('Prim ödemesi kaydedildi ve kasadan düşüldü.')


@bonus_action(bonus.can_pay)
def bonus_cancel(request, ctx):
    bonus.cancel(request, ctx.store, request.POST.get('payment'))
    return _('Prim ödemesi iptal edildi; tutar kasaya geri yazıldı.')


@page_required('staff')
@require_GET
@with_context
def bonus_payments(request, ctx):
    """Ödeme geçmişi; ?employee= verilirse o kişinin dönem hesabı ve ödeme yapılabilecek hesaplar da gelir."""
    reply = {'result': True, 'symbol': ctx.symbol, 'can_pay': bonus.can_pay(request.user, ctx.store)}
    employee = None
    if request.GET.get('employee'):
        try:
            employee = bonus.employee_of(ctx.store, request.GET['employee'])
        except bonus.BonusError as problem:
            return error(problem)
        reply['state'] = bonus.period_account(ctx, employee)
        if reply['can_pay']:
            reply['accounts'] = [{'id': str(account.pk), 'name': account.name, 'balance': bonus.balance_of(ctx, account)}
                                 for account in bonus.accounts_of(ctx)]
    reply['rows'] = [{**row, 'at': f'{timezone.localtime(row["at"]):%d.%m.%Y %H:%M}'}
                     for row in bonus.history(ctx.store, employee)]
    return JsonResponse(reply)


urlpatterns = [
    path('staff/', index, name='staff'),
    path('staff/data/', data, name='staff_data'),
    path('staff/detail/', detail, name='staff_detail'),
    path('staff/export/<str:output>/', export, name='staff_export'),
    path('staff/bonus/', bonus_payments, name='staff_bonus'),
    path('staff/bonus/rate/', bonus_rate, name='staff_bonus_rate'),
    path('staff/bonus/pay/', bonus_pay, name='staff_bonus_pay'),
    path('staff/bonus/cancel/', bonus_cancel, name='staff_bonus_cancel'),
]
