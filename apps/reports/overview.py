"""Rapor Merkezi'nin üst bölümü: mağaza özeti kartları, dönem şeridi ve kritik kontroller."""
from datetime import timedelta

from django.db.models import Q, Sum
from django.utils.translation import gettext as _

from .access import can_open
from .cash import account_lines, book_moves, flows, payments
from .documents import findings
from .engine import ZERO, Context, dec, format_number, format_value, ratio
from .parties import assets
from .profit import goods, sale_figures
from .registry import REGISTRY


def allowed(user):
    """Üst bölüm, aynı rakamı veren raporun yetkisine bağlıdır."""
    return {'assets': can_open(user, REGISTRY['assets']), 'profit': can_open(user, REGISTRY['profit_all']),
            'cash': can_open(user, REGISTRY['cash_bank'])}


def standing(ctx):
    """Bugünkü varlık durumu (seçili dönemden bağımsız)."""
    result = assets(ctx)
    rows = result.tables[0].rows
    parties = [row for row in rows if row['group'] in (_('Müşteriler'), _('Tedarikçiler'))]
    owed = sum((dec(row['value']) for row in parties if dec(row['value']) > 0), ZERO)
    debt = sum((-dec(row['value']) for row in parties if dec(row['value']) < 0), ZERO)
    money = {'CASH': ZERO, 'BANK': ZERO, 'POS': ZERO}
    for line in account_lines(ctx):
        money[line['type']] = money.get(line['type'], ZERO) + dec(ctx.in_primary(line['close'], line['code']))
    gold = next((row for row in rows if row['group'] == _('Stok') and row['unit'] == 'HS'), None)

    def show(value, kind='money'):
        return format_value(value, kind, ctx.symbol)
    net_has = next((card.value for card in result.cards if card.label == _('Net Has')), ZERO)
    return {
        'asset': {'value': show(result.cards[0].value), 'sub': _('Stok + kasa + alacaklar − borçlar'),
                  'sub2': f'{_("Net Has")}: {show(net_has, "has")}'},
        'owed': {'value': show(owed), 'sub': _('Müşteri ve tedarikçilerden alacak')},
        'debt': {'value': show(debt), 'sub': _('Müşteri ve tedarikçilere borç')},
        'cash': {'value': show(sum(money.values(), ZERO)),
                 'rows': [[_('Kasa'), show(money['CASH'])], [_('Banka'), show(money['BANK'])], ['POS', show(money['POS'])]]},
        'gold': {'value': show(gold['amount'] if gold else ZERO, 'has'), 'sub': _('Stoktaki has altın'),
                 'sub2': show(gold['value']) if gold else ''},
    }


def figures(ctx, can):
    data = {'lines': 0, 'receipts': 0}
    lines = list(goods(ctx).filter(transaction_type__in=('SALE', 'PURCHASE', 'RETURN')))
    data['lines'], data['receipts'] = len(lines), len({p.process_no for p in lines if p.process_no})
    sales = [sale_figures(p) for p in lines if p.transaction_type == 'SALE']
    data['revenue'] = sum((sale[0] for sale in sales), ZERO)
    if can['profit']:
        data['profit'] = sum((dec(sale[2]) for sale in sales), ZERO)
        data['profit_hs'] = sum((dec(sale[4]) for sale in sales), ZERO)
    if can['cash']:
        moved = ctx.in_period(payments(ctx)).aggregate(
            money_in=Sum('amount', filter=Q(is_output=False)), money_out=Sum('amount', filter=Q(is_output=True)))
        booked = flows(book_moves(ctx), lambda move: '').get('', (ZERO, ZERO))
        data['in'], data['out'] = dec(moved['money_in']) + booked[0], dec(moved['money_out']) + booked[1]
    return data


def overview(store, user, start, end):
    ctx, can = Context(store, user, start, end), allowed(user)
    length = end - start + timedelta(days=1)
    now = figures(ctx, can)
    before = figures(Context(store, user, start - length, end - length), can)
    label = _('önceki güne göre') if start == end else _('önceki döneme göre')

    def change(key):
        part = ratio(now[key] - before[key], abs(before[key])) if before[key] else None
        return None if part is None else {'up': part >= 0, 'text': f'% {format_number(abs(part), 1)}', 'label': label}

    def show(value, kind='money'):
        return format_value(value, kind, ctx.symbol)
    strip = {'revenue': {'value': show(now['revenue']), 'change': change('revenue')},
             'lines': {'value': str(now['lines']), 'unit': _('ürün satırı · %(count)s fiş') % {'count': now['receipts']},
                       'change': change('lines')},
             'has_price': {'value': show(ctx.has_rate), 'sub': _('24 Ayar / g')}}
    if can['profit']:
        strip['profit'] = {'value': show(now['profit']), 'sub': f'{_("Has Kâr")}: {show(now["profit_hs"], "has")}',
                           'change': change('profit')}
        strip['alerts'] = [{'title': str(title), 'text': str(text), 'count': len(items),
                            'items': [' · '.join(filter(None, (str(no or ''), str(name)))) for no, name in items[:5]]}
                           for title, text, items in findings(ctx) if items]
    if can['cash']:
        strip['in'] = {'value': show(now['in']), 'change': change('in')}
        strip['out'] = {'value': show(now['out']), 'change': change('out')}
    return {'strip': strip, 'standing': standing(ctx) if can['assets'] else None}
