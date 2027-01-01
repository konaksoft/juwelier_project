"""Şube Özeti: kullanıcının erişebildiği mağazalar yan yana.

Satış ve kâr Kâr Raporu'nun, nakit akışı Kasa ve Banka Raporu'nun kuralıyla hesaplanır. Stok ve müşteri
hesabı bugünkü durumdur. Ana para birimi farklı mağazaların tutarları toplanmaz.
"""
from collections import defaultdict
from datetime import timedelta

from django.http import JsonResponse
from django.shortcuts import render
from django.urls import path
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.http import require_GET

from apps.store_transfers.models import StoreTransfer

from ..cash import book_moves, native_amount, payments
from ..engine import ZERO, Card, Column, Context, Report, Table, dec
from ..pages import page_required, stores_of
from ..parties import customer_balances
from ..profit import goods, net_amount, sale_figures
from ..stock import stock_rows
from .activity import is_transfer
from .staff import download, period_text, with_context

MONEY = ('sale', 'purchase', 'profit', 'cash_in', 'cash_out', 'cash_net', 'receivable', 'debt')
AMOUNTS = ('gram', 'has', 'receivable_hs', 'debt_hs')
COUNTS = ('sale_count', 'known', 'unknown_cost', 'inbound', 'outbound')


def branch_row(ctx):
    store = ctx.store
    row = {'id': str(store.pk), 'title': store.title or str(store.pk), 'code': store.branch_code or '',
           'active': store.is_branch_active, 'currency': ctx.currency, 'symbol': ctx.symbol,
           **dict.fromkeys(MONEY + AMOUNTS, ZERO), **dict.fromkeys(COUNTS, 0)}
    for process in goods(ctx):
        if process.transaction_type == 'PURCHASE':
            row['purchase'] += dec(process.amount)
        elif process.transaction_type == 'SALE':
            revenue, _cost, profit, _cost_hs, _profit_hs = sale_figures(process)
            row['sale'] += revenue
            row['sale_count'] += 1
            row['known' if profit is not None else 'unknown_cost'] += 1
            row['profit'] += profit or ZERO
    for payment in ctx.in_period(payments(ctx)).filter(
            bank_account__account_type='CASH', bank_account__currency=ctx.currency).select_related('bank_account'):
        if not is_transfer(payment):
            row['cash_out' if payment.is_output else 'cash_in'] += native_amount(payment, ctx.currency, ctx.currency)
    for move in book_moves(ctx):
        if move.is_order and move.bank_account.account_type == 'CASH' and move.bank_account.currency == ctx.currency:
            row['cash_out' if move.is_output else 'cash_in'] += move.amount
    row['cash_net'] = row['cash_in'] - row['cash_out']
    for item in stock_rows(store, product__material_type='GOLD'):
        row['gram'] += item['gram']
        row['has'] += item['has'] or ZERO
    # Alacak ile borç birbirinden düşülmez.
    for balance in customer_balances(store):
        for value, owed, owing in ((balance['money'], 'receivable', 'debt'), (balance['hs'], 'receivable_hs', 'debt_hs')):
            row[owed if value > 0 else owing] += abs(value)
    waiting = StoreTransfer.objects.filter(status=StoreTransfer.Status.IN_TRANSIT)
    row['inbound'] = waiting.filter(destination_store=store).count()
    row['outbound'] = waiting.filter(source_store=store).count()
    return row


def totals_of(rows):
    """Para birimleri farklıysa para toplamları None kalır."""
    same = len({row['currency'] for row in rows}) == 1
    result = {key: sum((row[key] for row in rows), ZERO) for key in AMOUNTS}
    result.update({key: sum(row[key] for row in rows) for key in COUNTS})
    result.update({key: sum((row[key] for row in rows), ZERO) if same else None for key in MONEY})
    active = sum(1 for row in rows if row['active'])
    return {**result, 'symbol': rows[0]['symbol'] if same else '', 'same_currency': same,
            'branches': len(rows), 'active_branches': active, 'passive_branches': len(rows) - active}


def contexts(ctx):
    return [Context(store, ctx.user, ctx.start, ctx.end) for store in stores_of(ctx.user)]


@page_required('branches')
@require_GET
def index(request):
    return render(request, 'management/reports/branches.html', {'home': request.user.store})


@page_required('branches')
@require_GET
@with_context
def data(request, ctx):
    rows = [branch_row(item) for item in contexts(ctx)]
    return JsonResponse({'result': True, 'period': period_text(ctx.start, ctx.end), 'branches': rows,
                         'totals': totals_of(rows), 'at': f'{timezone.localtime():%d.%m.%Y %H:%M}'})


@page_required('branches')
@require_GET
@with_context
def trend(request, ctx):
    """Günlük satış; satış olmayan gün 0 olarak yer alır."""
    days = [ctx.start + timedelta(days=index) for index in range((ctx.end - ctx.start).days + 1)]
    stores = {}
    for item in contexts(ctx):
        by_day = defaultdict(lambda: ZERO)
        for process in goods(item).filter(transaction_type='SALE'):
            by_day[timezone.localtime(process.date).date()] += net_amount(process)
        stores[str(item.store.pk)] = [by_day[day] for day in days] if by_day else []
    return JsonResponse({'result': True, 'labels': [f'{day:%d.%m}' for day in days], 'stores': stores})


def branches_report(rows):
    totals = totals_of(rows)
    same, notes = totals['same_currency'], [
        _('Satış ve kâr KDV hariçtir. Stok ve müşteri hesabı bugünkü durumdur, döneme bağlı değildir.')]
    if totals['unknown_cost']:
        notes.append(_('Maliyeti kayıtlı olmayan %(count)s satış kâra katılmadı.') % {'count': totals['unknown_cost']})
    if not same:
        notes.append(_('Mağazaların ana para birimi farklı olduğu için tutarlar toplanmadı.'))
        # Para sütunları her satırda kendi birimiyle okunur.
        rows = [{**row, 'title': f'{row["title"]} ({row["currency"]})'} for row in rows]
    kind = 'money' if same else 'fx'
    return Report(
        cards=[Card(_('Mağaza Sayısı'), len(rows), 'int')] + ([
            Card(_('Satış'), totals['sale'], sub=_('KDV hariç')), Card(_('Brüt Kâr'), totals['profit']),
            Card(_('Nakit Akışı'), totals['cash_net'])] if same else []),
        tables=[Table(_('Şube Karşılaştırma'), [
            Column('title', _('Mağaza')), Column('gram', _('Altın Stok (g)'), 'gram', True),
            Column('has', _('Altın Stok (Has)'), 'has', True), Column('sale', _('Satış'), kind, same),
            Column('purchase', _('Alış'), kind, same), Column('profit', _('Kâr'), kind, same),
            Column('cash_net', _('Nakit Akışı'), kind, same), Column('receivable', _('Müşteri Alacağı'), kind, same),
            Column('debt', _('Müşteri Borcu'), kind, same), Column('receivable_hs', _('Alacak (Has)'), 'has', True),
            Column('debt_hs', _('Borç (Has)'), 'has', True), Column('inbound', _('Gelen Transfer'), 'int', True),
            Column('outbound', _('Giden Transfer'), 'int', True)], rows)], notes=notes)


@page_required('branches')
@require_GET
@with_context
def export(request, ctx, output):
    return download(ctx, _('Şube Özeti'), branches_report([branch_row(item) for item in contexts(ctx)]), output,
                    store_name=_('Tüm Mağazalar'))


urlpatterns = [
    path('branches/', index, name='branches'),
    path('branches/data/', data, name='branches_data'),
    path('branches/trend/', trend, name='branches_trend'),
    path('branches/export/<str:output>/', export, name='branches_export'),
]
