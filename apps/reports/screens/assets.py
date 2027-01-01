"""Varlık Raporu: mağazanın bugünkü parası, stoğu, alacakları ve borçları.

Bütün rakamlar position.StorePosition'dan gelir; kartlar, detay pencereleri ve dosyalar aynı hesabı gösterir.
"""
from django.http import Http404, JsonResponse
from django.shortcuts import render
from django.urls import path
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy as _lazy
from django.views.decorators.http import require_GET

from ..engine import MAX_ROWS, ZERO, Card, Column, Report, Table, dec, format_value, present, ratio
from ..operations import custody_lines
from ..pages import page_required, pick_store, stores_of
from ..parties import customer_name, unit_totals
from ..position import ASSET, DEBT, GROUPS, STOCK_CLASSES, StorePosition, build_balance
from ..profit import total
from ..stock import stock_diamond, stock_watch
from ..views import error
from .staff import download

ACCOUNT_ICONS = {'CASH': 'fa-money-bill-wave', 'BANK': 'fa-building-columns', 'POS': 'fa-credit-card'}
TRANSIT = _lazy('Şubeler arası yolda')


def account_name(row):
    return str(TRANSIT) if row['transit'] else row['account']


# ── Detay raporları ──

def stock_columns(with_class=False):
    return [Column('product', _('Ürün')), Column('barcode', _('Barkod')),
            *([Column('class_name', _('Tür'))] if with_class else []),
            Column('piece', _('Adet'), 'int', True), Column('gram', _('Gram'), 'gram', True),
            Column('mill', _('Milyem'), 'fx'), Column('metal', _('Has (metal)'), 'has', True),
            Column('labor', _('İşçilik'), 'has', True), Column('has', _('Has (işçilik dahil)'), 'has', True),
            Column('value', _('Değer'), 'money', True)]


def stock_view(rows):
    """Bilinmeyen has 0 değil, boş görünür."""
    return [{**row, 'class_name': str(STOCK_CLASSES[row['class']][0]),
             'mill': row['metal'] / row['gram'] * 1000 if row['metal'] and row['gram'] else None,
             **({key: None for key in ('metal', 'labor', 'has')} if row['missing'] or not row['gold'] else {})}
            for row in rows]


def class_columns():
    return [Column('label', _('Tür')), Column('gram', _('Gram'), 'gram', True), Column('piece', _('Adet'), 'int', True),
            Column('metal', _('Has (metal)'), 'has', True), Column('labor', _('İşçilik'), 'has', True),
            Column('has', _('Has (işçilik dahil)'), 'has', True), Column('value', _('Değer'), 'money', True)]


def class_view(position):
    return [{**line, 'label': str(line['label']),
             **({} if line['gold'] else {key: None for key in ('gram', 'metal', 'labor', 'has')})}
            for line in position.classes]


def physical_stock(position):
    gold = [row for row in position.stock if row['gold']]
    return Report(
        cards=[Card(_('Toplam Gram'), total(gold, 'gram'), 'gram'), Card(_('Has (metal)'), total(gold, 'metal'), 'has'),
               Card(_('İşçilik'), total(gold, 'labor'), 'has'), Card(_('Adet'), total(position.stock, 'piece'), 'int'),
               Card(_('Değer'), total(position.stock, 'value'))],
        tables=[Table(_('Türe Göre'), class_columns(), class_view(position)),
                Table(_('Ürünler'), stock_columns(True), stock_view(position.stock))])


def one_class(key):
    def build(position):
        rows = [row for row in position.stock if row['class'] == key]
        return Report(
            cards=[Card(_('Gram'), total(rows, 'gram'), 'gram'), Card(_('Adet'), total(rows, 'piece'), 'int'),
                   Card(_('Has (metal)'), total(rows, 'metal'), 'has'), Card(_('İşçilik'), total(rows, 'labor'), 'has'),
                   Card(_('Değer'), total(rows, 'value'))],
            tables=[Table(str(STOCK_CLASSES[key][0]), stock_columns(), stock_view(rows))])
    return build


def supplier_rows(position):
    return [{**row, 'value': position.ctx.in_primary(row['balance'], row['code'])} for row in position.suppliers]


def supplier_table(position, title):
    return Table(title, [
        Column('supplier', _('Tedarikçi')), Column('kind', _('Tür')), Column('code', _('Birim')),
        Column('debt', _('Toplam Borç'), 'gram3'), Column('paid', _('Toplam Ödeme'), 'gram3'),
        Column('balance', _('Bakiye'), 'gram3'), Column('value', _('Bugünkü Karşılığı'), 'money', True),
        Column('last', _('Son Hareket'), 'date')], supplier_rows(position),
        note=_('HS has altın, HG has gümüş gramıdır. Artı bakiye mağazanın borcudur.'))


def suppliers(position):
    rows = supplier_rows(position)
    return Report(
        cards=[Card(_('Tedarikçi Sayısı'), len({row['supplier'] for row in rows}), 'int'),
               *[Card(f'{_("Bakiye")} · {line["code"]}', line['balance'], 'gram3') for line in unit_totals(rows)],
               Card(_('Bugünkü Karşılığı'), total(rows, 'value'))],
        tables=[supplier_table(position, _('Tedarikçiler'))])


def customer_rows(position):
    return [{**row, 'has_now': position.in_has(row['money'])} for row in position.customers]


def customer_table(position, title):
    return Table(title, [
        Column('customer', _('Müşteri')), Column('phone', _('Telefon')), Column('money', _('Bakiye'), 'money', True),
        Column('has_now', _('Bugünkü Has Karşılığı'), 'has', True),
        Column('hs', _('Kayıt Günündeki Has'), 'has', True), Column('last', _('Son Hareket'), 'date')],
        customer_rows(position),
        note=_('Artı bakiye müşterinin borcudur. Kayıt günündeki has ayrı bir borç değil, aynı bakiyenin has yazımıdır.'))


def customers(position):
    rows = position.customers
    return Report(
        cards=[Card(_('Müşterilerden Alacak'), sum((r['money'] for r in rows if r['money'] > 0), ZERO)),
               Card(_('Müşterilere Borç'), -sum((r['money'] for r in rows if r['money'] < 0), ZERO)),
               Card(_('Net'), total(rows, 'money')), Card(_('Müşteri Sayısı'), len(rows), 'int')],
        tables=[customer_table(position, _('Müşteriler'))])


def cash_table(position, title):
    rows = [{**row, 'name': account_name(row)} for row in position.accounts]
    return Table(title, [
        Column('name', _('Hesap')), Column('type_name', _('Tür')), Column('code', _('Para Birimi')),
        Column('close', _('Bakiye'), 'fx'), Column('rate', _('Alış Kuru'), 'rate'),
        Column('value', _('Karşılığı'), 'money', True), Column('has', _('Has Karşılığı'), 'has', True)], rows)


def cash(position):
    money = money_split(position)
    return Report(
        cards=[Card(_('Toplam'), money['total']), Card(_('Nakit'), money['cash']), Card(_('Banka / POS'), money['bank']),
               Card(_('Döviz'), money['fx']), Card(_('Has Karşılığı'), position.in_has(money['total']), 'has')],
        tables=[cash_table(position, _('Hesaplar'))])


def custody(position):
    today = timezone.now()
    rows = [{'date': entry.created_on, 'days': (today - entry.created_on).days, 'customer': customer_name(entry.customer),
             'product': entry.product.name if entry.product else (entry.description or ''),
             'piece': entry.remaining_quantity_piece, 'gram': entry.remaining_quantity_gram,
             'hs': entry.remaining_amount_hs} for entry in custody_lines(position.store)]
    return Report(
        cards=[Card(_('Açık Emanet'), len(rows), 'int'), Card(_('Toplam Gram'), total(rows, 'gram'), 'gram'),
               Card(_('Toplam Has'), total(rows, 'hs'), 'has')],
        tables=[Table(_('Emanetler'), [
            Column('date', _('Tarih'), 'date'), Column('days', _('Bekleme (gün)'), 'int'),
            Column('customer', _('Müşteri')), Column('product', _('Ürün')), Column('piece', _('Adet'), 'int', True),
            Column('gram', _('Gram'), 'gram', True), Column('hs', _('Has'), 'has', True)], rows)],
        notes=[_('Emanet mağazanın malı değildir; net varlığa girmez.')])


def orders(position):
    rows = [{'no': row['order'].order_no, 'customer': customer_name(row['order'].customer),
             'status': str(row['order'].get_status_display()), 'code': row['code'], 'paid': row['paid'],
             'delivered': row['delivered'], 'balance': row['balance'],
             'value': position.ctx.in_primary(row['balance'], row['code'])} for row in position.orders]
    return Report(
        cards=[Card(_('Sipariş Sayısı'), len(rows), 'int'),
               Card(_('Ödenmiş, teslim edilmemiş sipariş'), sum((dec(r['value']) for r in rows if r['balance'] > 0), ZERO)),
               Card(_('Teslim edilen siparişlerden alacak'), -sum((dec(r['value']) for r in rows if r['balance'] < 0), ZERO))],
        tables=[Table(_('Siparişler'), [
            Column('no', _('Sipariş No')), Column('customer', _('Müşteri')), Column('status', _('Durum')),
            Column('code', _('Para Birimi')), Column('paid', _('Alınan'), 'fx'), Column('delivered', _('Teslim Edilen'), 'fx'),
            Column('balance', _('Fark'), 'fx'), Column('value', _('Karşılığı'), 'money', True)], rows,
            note=_('Artı fark, parası alınmış ama teslim edilmemiş üründür ve mağazanın borcudur.'))])


def missing_rows(position):
    return [{**row, 'class_name': str(STOCK_CLASSES[row['class']][0]),
             'reason': _('Has maliyeti yok') if row['gold'] else _('Alış maliyeti yok')}
            for row in position.stock if row['missing']]


def data_quality(position):
    rows = missing_rows(position)
    return Report(
        cards=[Card(_('Değeri Bilinmeyen Ürün'), len(rows), 'int'), Card(_('Adet'), total(rows, 'piece'), 'int'),
               Card(_('Gram'), total(rows, 'gram'), 'gram')],
        tables=[Table(_('Değeri Bilinmeyen Ürünler'), [
            Column('product', _('Ürün')), Column('barcode', _('Barkod')), Column('class_name', _('Tür')),
            Column('piece', _('Adet'), 'int', True), Column('gram', _('Gram'), 'gram', True),
            Column('reason', _('Eksik Bilgi'))], rows)],
        notes=[_('Bu ürünler 0 sayılmadı, toplamlara hiç girmedi.')] if rows else [])


def general(position):
    """Genel Varlık Raporu: bütün bölümler tek raporda."""
    balance = build_balance([position])
    assets, debts, net = balance.total(ASSET), balance.total(DEBT), balance.net
    classes = {line['key']: line for line in position.classes if line['gold']}
    summary = []
    for line in [line for side in (ASSET, DEBT) for group in balance.groups(side) for line in group['lines']]:
        sign, stock = -1 if line.side == DEBT else 1, classes.get(line.key) if line.group == 'stock' else None
        summary.append({
            'side': _('Borç') if sign < 0 else _('Varlık'), 'group': str(GROUPS[line.group]), 'name': str(line.label),
            'amount': f'{format_value(line.amount, "gram3" if line.unit in ("HS", "HG") else "fx")} {line.unit}'
            if line.amount is not None else '',
            'metal': stock['metal'] if stock else None, 'labor': stock['labor'] if stock else None,
            'has': sign * line.has if line.has is not None else None,
            'value': sign * line.value if line.value is not None else None})
    sides = [{'name': str(group['title']), 'asset': group['total'].value if side == ASSET else None,
              'debt': group['total'].value if side == DEBT else None, 'has': group['total'].has}
             for side in (ASSET, DEBT) for group in balance.groups(side)]
    labor = [{**line, 'label': str(line['label']), 'share': ratio(line['labor'], line['has'])}
             for line in position.classes if line['gold']]
    held, outside = position.custody, []
    if held['count']:
        outside.append({'name': _('Müşteri emanetleri'), 'count': held['count'], 'gram': held['gram'], 'has': held['has'],
                        'why': _('Mağazanın malı değildir')})
    missing = missing_rows(position)
    if missing:
        outside.append({'name': _('Değeri bilinmeyen ürünler'), 'count': len(missing), 'gram': total(missing, 'gram'),
                        'has': None, 'why': _('Maliyeti kayıtlı değil')})
    rates = [{'name': _('Has altın (1 g)') if code == 'HS' else f'1 {code}', 'buy': buy, 'sale': sale}
             for code, buy, sale in position.rates]
    tables = [
        Table(_('Genel Varlık Özeti'), [
            Column('side', _('Taraf')), Column('group', _('Grup')), Column('name', _('Kalem')), Column('amount', _('Miktar')),
            Column('metal', _('Has (metal)'), 'has'), Column('labor', _('İşçilik'), 'has'),
            Column('has', _('Has Karşılığı'), 'has'), Column('value', _('Değer'), 'money')], summary,
            totals={'has': net.has, 'value': net.value} if summary else None,
            note=_('Borçlar eksi yazılır; toplam satırı net varlıktır.')),
        Table(_('Fiziksel Stok'), class_columns(), class_view(position)),
        Table(_('Tedarikçi Alım ve İşçilik'), [
            Column('supplier', _('Tedarikçi')), Column('count', _('Alış Adedi'), 'int', True),
            Column('gram', _('Gram'), 'gram', True), Column('total', _('Toplam İşçilik'), 'has', True),
            Column('gone', _('Satılan / Çıkan'), 'has', True), Column('held', _('Hâlâ Stokta'), 'has', True)],
            position.labor['rows'], note=_('İşçilik milyemi yazılmış barkodlu alışlar. Satılan ürünler de dahildir.')),
        supplier_table(position, _('Tedarikçi Cari')),
        customer_table(position, _('Müşteri Cari')),
        cash_table(position, _('Kasa, Banka ve Döviz')),
        Table(_('Stoktaki İşçilik'), [
            Column('label', _('Tür')), Column('gram', _('Gram'), 'gram', True), Column('metal', _('Has (metal)'), 'has', True),
            Column('labor', _('İşçilik'), 'has', True), Column('labor_mill', _('İşçilik Milyemi'), 'fx'),
            Column('share', _('Maliyetteki Payı'), 'pct')], labor),
        Table(_('Net Mağaza Bilançosu'), [
            Column('name', _('Grup')), Column('asset', _('Varlık'), 'money', True), Column('debt', _('Borç'), 'money', True),
            Column('has', _('Has Karşılığı'), 'has')], sides),
        Table(_('Net Varlığa Girmeyenler'), [
            Column('name', _('Kalem')), Column('count', _('Kayıt'), 'int'), Column('gram', _('Gram'), 'gram'),
            Column('has', _('Has'), 'has'), Column('why', _('Neden'))], outside),
        Table(_('Kullanılan Kurlar'), [
            Column('name', _('Birim')), Column('buy', _('Alış'), 'rate'), Column('sale', _('Satış'), 'rate')], rates,
            note=_('Bütün değerler alış kuruyla hesaplanır. Pırlanta, saat ve gümüş alış maliyetiyle yazılır.')),
    ]
    for number, table in enumerate(tables, 1):
        table.title = f'{number}. {table.title}'
    return Report(
        cards=[Card(_('Net Varlık'), net.value), Card(_('Net Varlık (has)'), net.has, 'has'),
               Card(_('Varlıklar'), assets.value), Card(_('Borçlar'), debts.value)],
        tables=tables,
        notes=[_('%(count)s kalemin değeri bilinmiyor; toplamlara girmedi.') % {'count': net.missing}] if net.missing else [])


# adres → (başlık, simge, hesap). Sıra, ekrandaki "Detaylı Raporlar" sırasıdır.
DETAILS = {
    'stock': (_lazy('Fiziksel Stok Detayı'), 'fa-boxes-stacked', physical_stock),
    'suppliers': (_lazy('Tedarikçi Pozisyonu'), 'fa-handshake', suppliers),
    'cash': (_lazy('Kasa / Banka'), 'fa-cash-register', cash),
    'customers': (_lazy('Müşteri Cari Pozisyonu'), 'fa-user-group', customers),
    'custody': (_lazy('Müşteri Emaneti'), 'fa-box-open', custody),
    'orders': (_lazy('Açık Sipariş Bakiyeleri'), 'fa-clipboard-list', orders),
    **{key: (name, icon, one_class(key)) for key, (name, icon) in STOCK_CLASSES.items()},
    'diamond': (_lazy('Pırlanta Stok ve Varlık'), 'fa-gem', lambda position: stock_diamond(position.ctx)),
    'watch': (_lazy('Saat Stok ve Varlık'), 'fa-clock', lambda position: stock_watch(position.ctx)),
    'missing': (_lazy('Veri Kalitesi / Eksik Maliyet'), 'fa-clipboard-question', data_quality),
    'general': (_lazy('Genel Varlık Raporu'), 'fa-scale-balanced', general),
}


# ── Ekran ──

def money_split(position):
    """Kasa toplamı: ana para nakit + ana para banka/POS + döviz. Kuru bilinmeyen döviz girmez."""
    primary, split = position.ctx.currency, {'cash': ZERO, 'bank': ZERO, 'fx': ZERO}
    for row in position.accounts:
        key = 'fx' if row['code'] != primary else 'cash' if row['type'] == 'CASH' else 'bank'
        split[key] += dec(row['value'])
    return {**split, 'total': sum(split.values(), ZERO)}


def ledger_gap(position):
    """Kasa defteri (CashboxLedger) ile bu ekranın kullandığı ödeme kayıtlarının ana para farkı."""
    from apps.banking.models import BankAccount
    code = position.ctx.currency
    book = sum((account.get_balance(code) for account in BankAccount.objects.filter(
        store=position.store, is_deleted=False)), ZERO)
    return sum((row['close'] for row in position.accounts if row['code'] == code), ZERO) - book


def checks(position):
    """Kontrol Gerekenler: (tür, başlık, açıklama, detay)."""
    show, ctx, items = lambda value, kind='money': format_value(value, kind, ctx.symbol), position.ctx, []
    if not ctx.has_rate:
        items.append(('danger', _('Has altın fiyatı yok'),
                      _('Altın stoğun ve has borçlarının para karşılığı hesaplanamadı.'), ''))
    missing = missing_rows(position)
    gold = sum(1 for row in missing if row['gold'])
    if gold:
        items.append(('warning', _('Has maliyeti yazılmamış ürün'),
                      _('%(count)s altın ürünün has maliyeti yok; net varlığa girmedi.') % {'count': gold}, 'missing'))
    if len(missing) > gold:
        items.append(('warning', _('Altın dışı üründe alış maliyeti yok'),
                      _('%(count)s üründe (gümüş, pırlanta, saat) alış maliyeti girilmemiş; net varlığa eklenmedi.')
                      % {'count': len(missing) - gold}, 'missing'))
    unrated = sorted({row['code'] for row in position.accounts if row['close'] and row['value'] is None})
    if unrated:
        items.append(('warning', _('Döviz kuru yok'),
                      _('%(codes)s kasalarının karşılığı hesaplanamadı; toplama girmedi.') % {'codes': ', '.join(unrated)}, 'cash'))
    for row in position.accounts:
        if row['close'] < 0 and row['type'] == 'CASH':
            items.append(('warning', _('Nakit kasa ekside'), f'{account_name(row)}: {show(row["close"], "fx")} {row["code"]}', 'cash'))
    gap = ledger_gap(position)
    if abs(gap) >= 1:
        items.append(('info', _('Kasa defteri mutabakatı'), ' '.join((
            _('Ödeme kayıtları ile kasa defteri arasında %(gap)s fark var.') % {'gap': show(abs(gap))},
            _('Bu ekran ödeme kayıtlarını kullanır; eski işlemler kasa defterine yazılmamış olabilir.'))), 'cash'))
    return [dict(zip(('type', 'title', 'text', 'detail'), item)) for item in items]


def formula(position, money):
    """Net varlığın iki sütunlu dökümü: işçiliksiz has ve işçilik dahil değer."""
    show = lambda value: format_value(value, 'has')
    metal, labor = total(position.classes, 'metal'), total(position.classes, 'labor')
    parties = [(1 if line.side == ASSET else -1, line) for line in position.lines
               if line.group in ('receivable', 'payable', 'order')]
    party_rows = [{'label': f'{line.label} · {line.unit} ({"+" if sign > 0 else "−"})', 'value': show(line.has)}
                  for sign, line in parties]
    owed, cash_has = sum((sign * dec(line.has) for sign, line in parties), ZERO), dec(position.in_has(money['total']))
    # Altın sınıfları dışındaki stok: pırlanta, saat, gümüş, yoldaki ve sipariş için alınan ürünler
    gold = {line['key'] for line in position.classes if line['gold']}
    extra = [line for line in position.lines if line.group == 'stock' and line.key not in gold]
    others = sum((dec(line.has) for line in extra), ZERO)
    left = [{'label': _('Stoktaki altının hası'), 'value': show(metal)}, *party_rows,
            {'label': _('Stok ve cari net has (kasa hariç)'), 'value': show(metal + owed), 'total': True},
            {'label': _('Kasa / Banka has karşılığı (+)'), 'value': show(cash_has)},
            {'label': _('Toplam (kasa dahil)'), 'value': show(metal + owed + cash_has), 'total': True}]
    right = [{'label': _('Stoktaki altının hası'), 'value': show(metal)},
             {'label': _('Stoktaki tedarikçi işçiliği (+)'), 'value': show(labor)},
             {'label': _('İşçilik dahil altın stok'), 'value': show(metal + labor), 'total': True}, *party_rows,
             *[{'label': f'{line.label} (+) · {format_value(line.value, "money", position.ctx.symbol)}',
                'value': show(line.has)} for line in extra],
             {'label': _('Net varlık (kasa hariç)'), 'value': show(metal + labor + owed + others), 'total': True},
             {'label': _('Kasa / Banka has karşılığı (+)'), 'value': show(cash_has)},
             {'label': _('Net varlık (kasa dahil)'), 'value': show(metal + labor + owed + others + cash_has), 'total': True}]
    return left, right


def screen_data(position):
    ctx, balance, money = position.ctx, build_balance([position]), money_split(position)

    def show(value, kind='money'):
        return format_value(value, kind, ctx.symbol)

    def side(*keys):
        """Cari kalemlerinin alacak, borç ve net toplamı; para ve has karşılığıyla."""
        lines = [line for line in position.lines if line.key.startswith(keys) and line.group != 'stock']
        value = {s: sum((dec(line.value) for line in lines if line.side == s), ZERO) for s in (ASSET, DEBT)}
        has = {s: sum((dec(line.has) for line in lines if line.side == s), ZERO) for s in (ASSET, DEBT)}
        net = has[ASSET] - has[DEBT]
        return {'asset': show(value[ASSET]), 'debt': show(value[DEBT]), 'asset_has': show(has[ASSET], 'has'),
                'debt_has': show(has[DEBT], 'has'), 'net': show(abs(value[ASSET] - value[DEBT])),
                'net_has': show(abs(net), 'has'), 'way': (net > 0) - (net < 0), 'count': sum(line.items for line in lines)}

    net, gold = balance.net, [line for line in position.classes if line['gold']]
    cash_has = position.in_has(money['total'])
    without_cash = net.value - money['total'] if net.value is not None else None
    top = max((line['metal'] for line in gold), default=ZERO)
    left, right = formula(position, money)
    alerts = checks(position)
    labor, held = position.labor, position.custody
    return {
        'hero': {'has': show(net.has - dec(cash_has) if net.has is not None else None, 'has'), 'value': show(without_cash),
                 'full': show(net.value), 'full_has': show(net.has, 'has'), 'missing': net.missing,
                 'tone': 'is-loss' if dec(without_cash) < 0 else 'is-profit'},
        'stock': {'metal': show(total(gold, 'metal'), 'has'), 'labor': show(total(gold, 'labor'), 'has'),
                  'full': show(total(gold, 'has'), 'has'), 'gram': show(total(gold, 'gram'), 'gram'),
                  'value': show(balance.total(ASSET, 'stock').value),
                  'piece': show(total(position.classes, 'piece'), 'int'),
                  'other': show(total([line for line in position.classes if not line['gold']], 'value'))},
        'supplier': side('suppliers_'), 'customer': side('customers'), 'order': side('orders_'),
        'has_orders': bool(position.orders),
        'supplier_units': [{'code': line['code'], 'debt': show(line['debt'], 'gram3'), 'paid': show(line['paid'], 'gram3')}
                           for line in unit_totals(position.suppliers)],
        'money': {key: show(value) for key, value in money.items()},
        'money_has': {key: show(position.in_has(value), 'has') for key, value in money.items()},
        'has_fx': any(row['code'] != ctx.currency for row in position.accounts),
        'accounts': [{'name': account_name(row), 'type': row['type'], 'type_name': row['type_name'], 'code': row['code'],
                      'icon': ACCOUNT_ICONS.get(row['type'], 'fa-wallet'), 'balance': show(row['close'], 'fx'),
                      'zero': not row['close'], 'minus': row['close'] < 0} for row in position.accounts],
        'fx': [{'name': account_name(row), 'code': row['code'], 'balance': show(row['close'], 'fx'), 'minus': row['close'] < 0}
               for row in position.accounts if row['code'] != ctx.currency],
        'custody': {'has': show(held['has'], 'has'), 'gram': show(held['gram'], 'gram'), 'piece': held['piece'],
                    'count': held['count']},
        'classes': [{**line, 'gram': show(line['gram'] if line['gold'] else None, 'gram'),
                     'metal': show(line['metal'] if line['gold'] else None, 'has'),
                     'labor': show(line['labor'] or None, 'has'),
                     'full': show(line['has'] if line['gold'] else line['value_has'], 'has'),
                     'value': show(line['value']), 'unit_cost': show(line['unit_cost'], 'fx'), 'piece': show(line['piece'], 'int'),
                     'share': int(max(2, line['metal'] / top * 100)) if top and line['metal'] else 0} for line in position.classes],
        'labor': {'now': show(total(gold, 'labor'), 'has'), 'total': show(labor['total'], 'has'),
                  'held': show(labor['held'], 'has'), 'gone': show(labor['gone'], 'has'), 'count': show(labor['count'], 'int'),
                  'share': int(labor['gone'] / labor['total'] * 100) if labor['total'] else 0},
        'formula_left': left, 'formula_right': right,
        'alerts': alerts, 'first_alerts': alerts[:3], 'has_rate': show(ctx.has_rate),
        'details': [{'slug': slug, 'title': title, 'icon': icon} for slug, (title, icon, _build) in DETAILS.items()
                    if slug != 'general' and (slug not in STOCK_CLASSES or slug in {line['key'] for line in position.classes})
                    and (slug != 'orders' or position.orders)],
    }


@page_required('assets')
@require_GET
def index(request):
    store = pick_store(request)
    data = {'stores': stores_of(request.user), 'shown': store, 'now': timezone.localtime()}
    if store is not None:
        data.update(screen_data(StorePosition(store, request.user)))
    page = '_assets_panel' if request.GET.get('panel') else 'assets'
    return render(request, f'management/reports/{page}.html', data)


@page_required('assets')
@require_GET
def detail(request, slug, output='view'):
    if slug not in DETAILS:
        raise Http404
    store = pick_store(request)
    if store is None:
        return error(_('Kullanıcıya bağlı mağaza bulunamadı.'))
    title, _icon, build = DETAILS[slug]
    position = StorePosition(store, request.user)
    result = build(position)
    if output != 'view':
        return download(position.ctx, str(title), result, output)
    view = present(result, position.ctx.symbol, MAX_ROWS)
    for table in view['tables']:  # sayfanın kullanmadığı alanlar binlerce satırda yanıtı büyütür
        table['rows'] = [[{key: cell[key] for key in ('text', 'num', 'tone')} for cell in row] for row in table['rows']]
    return JsonResponse({'title': title, 'store': store.title, 'made': format_value(timezone.now(), 'datetime'), **view})


urlpatterns = [
    path('assets/', index, name='assets'),
    path('assets/detail/<slug:slug>/', detail, name='assets_detail'),
    path('assets/detail/<slug:slug>/<slug:output>/', detail, name='assets_file'),
]
