"""Genel Bilanço: bir şubenin ya da bütün şubelerin varlıkları ve borçları, has karşılığıyla.

Geçmiş bir gün seçilirse stok, kasa ve cariler o günün sonuna kadarki kayıtlardan yeniden hesaplanır (position.py).
"""
from django.http import JsonResponse
from django.shortcuts import render
from django.urls import path
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.utils.translation import gettext as _
from django.views.decorators.http import require_GET

from ..engine import ZERO, Context, PeriodError, dec, format_value, parse_period
from ..pages import page_required, pick_store, stores_of
from ..position import ASSET, DEBT, StorePosition, add, build_balance, operating_expenses
from ..views import error


def in_home(home, ctx, amount):
    """Şubenin ana para birimindeki tutarın ilk şubenin para birimindeki karşılığı."""
    return amount if ctx.currency == home.currency else home.in_primary(amount, ctx.currency)


def quantity(line):
    if line.amount is not None:
        return f'{format_value(line.amount, "gram3" if line.unit in ("HS", "HG") else "fx")} {line.unit}'
    if line.group == 'stock':
        return _('%(count)s ürün') % {'count': line.items}
    return _('%(count)s kayıt') % {'count': line.items}


def missing_text(line):
    if not line.missing:
        return ''
    if line.group == 'stock':
        return _('%(count)s ürünün maliyeti yok') % {'count': line.missing}
    return _('kuru olmadığı için hesaplanamadı')


def expenses(positions, start, end):
    home, stores, categories = positions[0].ctx, [], {}
    result = {'count': 0, 'amount': ZERO, 'has': None, 'unknown': 0, 'unknown_amount': ZERO, 'unrated': 0}
    for position in positions:
        ctx = Context(position.store, position.ctx.user, start, end)
        spent = operating_expenses(ctx)
        amount = in_home(home, ctx, spent['amount'])
        if amount is None:
            result['unrated'] += 1
            continue
        stores.append({'name': position.store.title, 'has': spent['has'] if spent['count'] > spent['unknown'] else None,
                       'amount': amount})
        for line in spent['rows']:
            into = categories.setdefault(line['name'], {'name': line['name'], 'has': None, 'amount': ZERO})
            into['has'], into['amount'] = add(into['has'], line['has']), into['amount'] + in_home(home, ctx, line['amount'])
        if spent['count'] > spent['unknown']:
            result['has'] = add(result['has'], spent['has'])
        result['count'] += spent['count']
        result['unknown'] += spent['unknown']
        result['amount'] += amount
        result['unknown_amount'] += in_home(home, ctx, spent['unknown_amount'])
    return result, sorted(categories.values(), key=lambda line: -line['amount']), stores if len(positions) > 1 else []


@page_required('balance')
@require_GET
def index(request):
    return render(request, 'management/reports/balance.html', {
        'stores': stores_of(request.user), 'shown': pick_store(request), 'today': timezone.localdate()})


def past_note(positions):
    """Geçmiş bilançonun neye dayandığı: kullanılan kurların günü ve sınırı."""
    names = {}
    for position in positions:
        for code, found in position.ctx.rate_days.items():
            if code == 'HS' or any(line.unit == code for line in position.lines):
                names.setdefault(_('Has altın') if code == 'HS' else code, found)
    dated = ', '.join(f'{name} {found:%d.%m.%Y}' for name, found in sorted(names.items()) if found)
    live = ', '.join(name for name, found in sorted(names.items()) if not found)
    notes = [_('O günün sonuna kadarki kayıtlardan yeniden hesaplandı. Sonradan iptal edilen işlemler hiç yapılmamış sayılabilir.')]
    if dated:
        notes.append(_('Kullanılan son işlem kurları: %(rates)s.') % {'rates': dated})
    if live:
        notes.append(_('O tarihte kayıtlı kur olmadığı için bugünkü kur kullanıldı: %(rates)s.') % {'rates': live})
    return ' '.join(notes)


@page_required('balance')
@require_GET
def data(request):
    every, picked = request.GET.get('scope') == 'all', pick_store(request)
    if picked is None:
        return error(_('Kullanıcıya bağlı mağaza bulunamadı.'))
    try:
        start, end = parse_period({'start': request.GET.get('exp_from'), 'end': request.GET.get('exp_to')})
    except PeriodError as problem:
        return error(problem)
    today, text = timezone.localdate(), request.GET.get('day')
    try:
        day = parse_date(text) if text else today
    except ValueError:
        day = None
    if day is None or day > today:
        return error(_('Geçerli bir gün seçin.'))
    positions = [StorePosition(store, request.user, day) for store in (stores_of(request.user) if every else [picked])]
    home, balance = positions[0].ctx, build_balance(positions)

    def show(value, kind='money', symbol=home.symbol):
        return {'text': format_value(value, kind, symbol), 'neg': dec(value) < 0}

    def pair(total):
        return {'has': show(total.has, 'gram3'), 'value': show(total.value), 'missing': total.missing}

    def side(name):
        return [{'title': group['title'], **pair(group['total']), 'rows': [{
            'label': line.label, 'quantity': quantity(line), 'has': show(line.has, 'gram3'), 'value': show(line.value),
            'missing': missing_text(line)} for line in group['lines']]} for group in balance.groups(name)]

    stores = []
    for position in positions:
        own = build_balance([position])
        stores.append({'title': position.store.title, 'assets': show(own.total(ASSET).has, 'gram3'),
                       'debts': show(own.total(DEBT).has, 'gram3'), 'net': show(own.net.has, 'gram3'),
                       'value': show(own.net.value, 'money', position.ctx.symbol),
                       'rate': show(position.ctx.has_rate, 'money', position.ctx.symbol), 'missing': own.net.missing})
    spent, categories, by_store = expenses(positions, start, end)
    notes = []
    if spent['unknown']:
        notes.append(_('%(count)s giderin (%(amount)s) kayıt anındaki has kuru yok; has toplamına girmedi.') % {
            'count': spent['unknown'], 'amount': show(spent['unknown_amount'])['text']})
    if spent['unrated']:
        notes.append(_('%(count)s şubenin giderleri kur olmadığı için eklenemedi.') % {'count': spent['unrated']})
    return JsonResponse({
        'title': _('Tüm şubeler') if every else picked.title, 'count': len(positions),
        'past': f'{day:%d.%m.%Y}' if day < today else '', 'past_note': past_note(positions) if day < today else '',
        'net': pair(balance.net), 'assets': pair(balance.total(ASSET)), 'debts': pair(balance.total(DEBT)),
        'asset_groups': side(ASSET), 'debt_groups': side(DEBT), 'stores': stores if len(stores) > 1 else [],
        'rates': [{'title': position.store.title, 'rates': [{
            'label': _('Has altın (1 g)') if code == 'HS' else f'1 {code}',
            'buy': format_value(buy, 'money' if code == 'HS' else 'rate', position.ctx.symbol),
            'sale': format_value(sale, 'money' if code == 'HS' else 'rate', position.ctx.symbol)}
            for code, buy, sale in position.rates]} for position in positions],
        'expenses': {
            'from': start.isoformat(), 'to': end.isoformat(), 'count': spent['count'], 'has': show(spent['has'], 'gram3'),
            'amount': show(spent['amount']), 'notes': notes,
            'rows': [{'name': line['name'], 'has': show(line['has'], 'gram3'), 'amount': show(line['amount'])}
                     for line in categories],
            'stores': [{'name': line['name'], 'has': show(line['has'], 'gram3'), 'amount': show(line['amount'])}
                       for line in by_store]},
    })


urlpatterns = [
    path('balance/', index, name='balance'),
    path('balance/data/', data, name='balance_data'),
]
