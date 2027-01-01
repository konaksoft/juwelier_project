"""Mağazanın bugünkü ya da geçmiş bir günün sonundaki mali durumu: para, stok, alacaklar ve borçlar.

Varlık Raporu ve Genel Bilanço bu hesabı ortak kullanır; ikisinin toplamı bu yüzden aynıdır.
Her kalemin ana para birimi karşılığı ve has karşılığı güncel alış kuruyla bulunur. Değeri bilinmeyen kalem
0 sayılmaz: toplama girmez, `missing` ile gösterilir. Müşteri emanetleri ne varlık ne borçtur.
"""
from dataclasses import dataclass, field, replace
from decimal import Decimal
from typing import Any, Optional

from django.db.models import Case, Count, DecimalField, Exists, ExpressionWrapper, F, OuterRef, Q, Sum, Value, When
from django.utils import timezone
from django.utils.functional import cached_property
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy as _lazy

from apps.banking.models import CashboxLedger, IncomeExpenseLedger
from apps.customer_orders.models import CustomerOrderDelivery, CustomerOrderProcurement
from apps.customers import money
from apps.gold_purchases.models import GoldPurchases
from apps.scraps.workshop import at_workshop
from apps.products.fx_rates import get_fx_rates_for_store
from apps.stock_management.models import StockLedger, StockSnapshot
from apps.store_transfers.models import StoreTransfer, StoreTransferItem
from apps.stores.services import compute_store_has_tl
from apps.suppliers.models import Suppliers

from .cash import account_lines
from .engine import ZERO, Context, dec
from .operations import custody_lines
from .parties import customer_balances, order_balances, supplier_balances
from .profit import supplier_name, total
from .stock import PIECE_MATERIALS, stock_rows

ASSET, DEBT = 'asset', 'debt'
GROUPS = {'cash': _lazy('Kasa ve Banka'), 'stock': _lazy('Stok'), 'receivable': _lazy('Alacaklar'),
          'payable': _lazy('Borçlar'), 'order': _lazy('Siparişler')}

# Sınıf → (ad, simge). Sıra ekrandaki sıradır.
STOCK_CLASSES = {
    'bullion': (_lazy('Has ve Gram Altın'), 'fa-bars-staggered'),
    'ziynet': (_lazy('Ziynet ve Sarrafiye'), 'fa-coins'),
    'bracelet': (_lazy('Bilezik'), 'fa-circle-notch'),
    'barcode': (_lazy('Barkodlu Ürünler'), 'fa-barcode'),
    'scrap': (_lazy('Hurda'), 'fa-recycle'),
    'other': (_lazy('Diğer Altın'), 'fa-gem'),
    'silver': (_lazy('Gümüş'), 'fa-ring'),
    'diamond': (_lazy('Pırlanta'), 'fa-gem'),
    'watch': (_lazy('Saat'), 'fa-clock'),
}
NOT_GOLD = ('silver', 'diamond', 'watch')


@dataclass
class Line:
    side: str
    group: str
    key: str
    label: Any
    value: Optional[Decimal]
    has: Optional[Decimal]
    amount: Optional[Decimal] = None
    unit: str = ''
    items: int = 1
    missing: int = 0


def add(left, right):
    return right if left is None else left if right is None else left + right


def stock_class(product):
    material = (product.material_type or 'GOLD').lower()
    if material in NOT_GOLD:
        return material
    category = (product.category.name if product.category else '').lower()
    if product.is_scrap or 'hurda' in category:
        return 'scrap'
    if 'bilezik' in category:
        return 'bracelet'
    if 'ziynet' in category or 'sarrafiye' in category:
        return 'ziynet'
    if product.barcode:
        return 'barcode'
    return 'bullion' if product.is_gram_bullion else 'other'


def split_labor(row):
    """Has maliyetini (saf metal, işçilik) olarak ayırır.

    Ağırlıklı has maliyeti tedarikçi işçiliğini içerir. Ürünün milyemi kadarı metaldir, fazlası işçiliktir.
    """
    product, has = row['item'].product, row['has']
    metal = row['gram'] * dec(product.product_mileage) / 1000
    return (metal, has - metal) if ZERO < metal < has else (has, ZERO)


class PastContext(Context):
    """Geçmiş günün kurları: o güne kadar kaydedilmiş son işlem kuru. Hiç yoksa güncel kur kullanılır."""

    def __init__(self, store, user, day):
        super().__init__(store, user, day, day)
        self.rate_days, self.known = {}, {}

    def remember(self, code, found, live):
        """found: (kur, kayıt anı)"""
        if code not in self.known:
            self.rate_days[code] = timezone.localdate(found[1]) if found else None
            self.known[code] = dec(found[0]) if found else live()
        return self.known[code]

    @cached_property
    def has_rate(self):
        found = [row for row in (
            StockLedger.objects.filter(store=self.store, hs_rate_eur__gt=0, created_on__lt=self.bounds[1])
            .order_by('-created_on').values_list('hs_rate_eur', 'created_on').first(),
            IncomeExpenseLedger.objects.filter(store=self.store, exchange_rate_eur__gt=0, created_on__lt=self.bounds[1])
            .order_by('-created_on').values_list('exchange_rate_eur', 'created_on').first()) if row]
        return self.remember('HS', max(found, key=lambda row: row[1], default=None),
                             lambda: Context(self.store, self.user, self.start, self.end).has_rate)

    def fx_rate(self, code):
        if code == self.currency:
            return Decimal('1')
        if code in self.known:
            return self.known[code]
        found = CashboxLedger.objects.filter(
            store=self.store, currency=code, exchange_rate__gt=0, created_on__lt=self.bounds[1]).order_by(
            '-created_on').values_list('exchange_rate', 'created_on').first() if len(code) == 3 else None
        return self.remember(code, found, lambda: super(PastContext, self).fx_rate(code))


class StorePosition:
    def __init__(self, store, user, day=None):
        today = timezone.localdate()
        self.store, self.past = store, day is not None and day < today
        self.ctx = PastContext(store, user, day) if self.past else Context(store, user, today, today)
        # Geçmişte yalnız bu andan önceki kayıtlar sayılır; bugün için süzgeç yoktur
        self.until = self.ctx.bounds[1] if self.past else None

    def in_has(self, value):
        return value / self.ctx.has_rate if value is not None and self.ctx.has_rate else None

    def line(self, side, group, key, label, amount, unit, items=1):
        value = self.ctx.in_primary(amount, unit)
        # Has miktarı, has fiyatı bilinmese de bilinir.
        has = amount if unit == 'HS' else self.in_has(value)
        return Line(side, group, key, label, value, has, amount, unit, items, int(value is None))

    # ---- kasa

    @cached_property
    def accounts(self):
        """Hesap ve para birimi başına bakiye."""
        rows = [row for row in account_lines(self.ctx) if not row['transit'] or row['close']]
        for row in rows:
            row['rate'] = self.ctx.fx_rate(row['code'])
            row['value'] = self.ctx.in_primary(row['close'], row['code'])
            row['has'] = self.in_has(row['value'])
        return rows

    def cash_lines(self):
        totals = {}
        for row in self.accounts:
            totals[row['code']] = totals.get(row['code'], ZERO) + row['close']
        # Ana para birimi önce
        for code in sorted(totals, key=lambda code: (code != self.ctx.currency, code)):
            if totals[code]:
                yield self.line(ASSET, 'cash', f'cash_{code}', code, totals[code], code)

    # ---- stok

    @cached_property
    def stock(self):
        rows = stock_rows(self.store, self.until)
        for row in rows:
            row['class'] = stock_class(row['item'].product)
            row['gold'] = row['class'] not in NOT_GOLD
            if row['gold']:
                row['metal'], row['labor'] = split_labor(row)
                row['missing'] = not row['has']
                row['value'] = self.ctx.in_primary(row['has'], 'HS') if row['has'] else None
                row['value_has'] = row['has'] or None
            else:
                row['metal'], row['labor'] = ZERO, ZERO
                row['missing'] = row['cost'] is None
                row['value'], row['value_has'] = row['cost'], self.in_has(row['cost'])
            weight = row['gram']
            row['unit_cost'] = row['has'] / weight * 1000 if row['gold'] and weight else None
        return rows

    @cached_property
    def classes(self):
        """Stok sınıfı başına toplam."""
        groups = {}
        for row in self.stock:
            line = groups.setdefault(row['class'], {
                'key': row['class'], 'label': STOCK_CLASSES[row['class']][0], 'icon': STOCK_CLASSES[row['class']][1],
                'gold': row['gold'], 'kinds': 0, 'missing': 0, 'piece': 0, 'gram': ZERO, 'metal': ZERO, 'labor': ZERO,
                'has': ZERO, 'value': None, 'value_has': None})
            line['kinds'] += 1
            line['missing'] += row['missing']
            for key in ('piece', 'gram', 'metal', 'labor', 'has'):
                line[key] += row[key] or 0
            line['value'], line['value_has'] = add(line['value'], row['value']), add(line['value_has'], row['value_has'])
        for line in groups.values():
            weighed = line['gram'] if line['gold'] else ZERO
            line['mill'] = line['metal'] / weighed * 1000 if weighed else None
            line['labor_mill'] = line['labor'] / weighed * 1000 if weighed else None
            line['unit_cost'] = line['has'] / weighed * 1000 if weighed else None
        return [groups[key] for key in STOCK_CLASSES if key in groups]

    def stock_lines(self):
        for line in self.classes:
            yield Line(ASSET, 'stock', line['key'], line['label'], line['value'], line['value_has'],
                       items=line['kinds'], missing=line['missing'])
        yield from self.transit_stock()
        yield from self.supplied_goods()
        yield from self.workshop_scrap()

    def transit_stock(self):
        """Yoldaki ürün, karşı şube kabul edene kadar gönderen şubenindir."""
        value = has = None
        items = missing = 0
        if self.past:
            on_way = Q(transfer__dispatched_at__lt=self.until) & ~Q(transfer__status=StoreTransfer.Status.CANCELLED) & (
                Q(transfer__completed_at__isnull=True, transfer__status=StoreTransfer.Status.IN_TRANSIT)
                | Q(transfer__completed_at__gte=self.until))
        else:
            on_way = Q(transfer__status=StoreTransfer.Status.IN_TRANSIT)
        for item in StoreTransferItem.objects.filter(
                on_way, transfer__source_store=self.store, item_type='STOCK').select_related('product'):
            by_piece = item.product.material_type in PIECE_MATERIALS
            if item.product.material_type == 'GOLD':
                known = dec(item.quantity_gram) * dec(item.unit_cost_hs) or None
                worth = self.ctx.in_primary(known, 'HS') if known else None
            else:
                worth = (item.quantity_pieces if by_piece else dec(item.quantity_gram)) * dec(item.unit_cost_eur) or None
                known = self.in_has(worth)
            items, missing = items + 1, missing + (worth is None)
            value, has = add(value, worth), add(has, known)
        if items:
            yield Line(ASSET, 'stock', 'transit', _('Şubeler arası yolda'), value, has, items=items, missing=missing)

    def workshop_scrap(self):
        """Atölyedeki hurda mağazanındır; dönen kadarı düşer, kalan fiş kapanınca fire olur."""
        value = has = None
        items = missing = 0
        for row in at_workshop(self.store, self.until):
            known = row['has'] if row['material'] == 'GOLD' else self.in_has(row['cost'] or None)
            worth = self.ctx.in_primary(row['has'], 'HS') if row['material'] == 'GOLD' else row['cost'] or None
            items, missing = items + 1, missing + (worth is None)
            value, has = add(value, worth), add(has, known)
        if items:
            yield Line(ASSET, 'stock', 'workshop', _('Atölyedeki hurda'), value, has, items=items, missing=missing)

    def supplied_goods(self):
        """Sipariş için teslim alınan, stok kartı olmayan ürünler; borcu tedarikçi carisindedir."""
        value = has = None
        items = missing = 0
        supplies = CustomerOrderProcurement.objects.filter(
            item__order__store=self.store, status=CustomerOrderProcurement.Status.RECEIVED,
            product__isnull=True).select_related('item')
        gone = {}
        if self.past:
            supplies = supplies.filter(received_at__lt=self.until)
            gone = dict(CustomerOrderDelivery.objects.filter(
                item__order__store=self.store, is_reversed=False, created_at__lt=self.until).values_list('item').annotate(
                total=Sum('quantity')))
        for supply in supplies:
            left = supply.item.quantity - gone.get(supply.item_id, ZERO) if self.past else supply.item.open_quantity
            open_part = left / supply.item.quantity if supply.item.quantity else ZERO
            if not open_part:
                continue
            line = self.line(ASSET, 'stock', '', '', dec(supply.amount) * open_part, supply.currency)
            items, missing = items + 1, missing + line.missing
            value, has = add(value, line.value), add(has, line.has)
        if items:
            yield Line(ASSET, 'stock', 'supplied', _('Sipariş için alınan ürünler'), value, has, items=items,
                       missing=missing)

    # ---- cariler

    @cached_property
    def customers(self):
        return customer_balances(self.store, self.until)

    @cached_property
    def suppliers(self):
        return [row for row in supplier_balances(self.store, self.until) if row['balance']]

    @cached_property
    def customer_money(self):
        """Müşterilerin döviz carisi ve bizde duran emanet paraları. Emanet bilançoya girmez."""
        return money.balances(self.store, until=self.until)

    def party_lines(self):
        for side, group, sign, name in ((ASSET, 'receivable', 1, _('Müşterilerden döviz alacağı')),
                                        (DEBT, 'payable', -1, _('Müşterilere döviz borcu'))):
            totals = {}
            for row in self.customer_money:
                if row['account'] * sign > 0:
                    totals.setdefault(row['currency'], []).append(row['account'] * sign)
            for code in sorted(totals):
                yield self.line(side, group, f'customer_money_{code}', name, sum(totals[code]), code, len(totals[code]))
        for side, group, sign, name in ((ASSET, 'receivable', 1, _('Müşterilerden alacak')),
                                        (DEBT, 'payable', -1, _('Müşterilere borç'))):
            rows = [row for row in self.customers if row['money'] * sign > 0]
            if rows:
                yield self.line(side, group, 'customers', name, sum(row['money'] for row in rows) * sign,
                                self.ctx.currency, len(rows))
        for side, group, sign, name in ((ASSET, 'receivable', -1, _('Tedarikçilerden alacak')),
                                        (DEBT, 'payable', 1, _('Tedarikçilere borç'))):
            totals = {}
            for row in self.suppliers:
                if row['balance'] * sign > 0:
                    totals.setdefault(row['code'], []).append(row['balance'] * sign)
            # Has borcu önce
            for code in sorted(totals, key=lambda code: (code != 'HS', code)):
                yield self.line(side, group, f'suppliers_{code}', name, sum(totals[code]), code, len(totals[code]))

    # ---- siparişler

    @cached_property
    def orders(self):
        return order_balances(self.store, self.until)

    def order_lines(self):
        for side, group, sign, name in ((ASSET, 'receivable', -1, _('Teslim edilen siparişlerden alacak')),
                                        (DEBT, 'order', 1, _('Ödenmiş, teslim edilmemiş sipariş'))):
            totals = {}
            for row in self.orders:
                if row['balance'] * sign > 0:
                    totals.setdefault(row['code'], []).append(row['balance'] * sign)
            for code in sorted(totals):
                yield self.line(side, group, f'orders_{code}', name, sum(totals[code]), code, len(totals[code]))

    # ---- bilgi

    @cached_property
    def lines(self):
        return [*self.cash_lines(), *self.stock_lines(), *self.party_lines(), *self.order_lines()]

    @cached_property
    def custody(self):
        rows = list(custody_lines(self.store))
        return {'count': len(rows), 'piece': sum(row.remaining_quantity_piece for row in rows),
                'gram': sum((row.remaining_quantity_gram for row in rows), ZERO),
                'has': sum((row.remaining_amount_hs for row in rows), ZERO)}

    @cached_property
    def rates(self):
        """[(kod, alış, satış)]; önce has, sonra kullanılan dövizler."""
        codes = {line.unit for line in self.lines if line.unit} - {'HS', 'HG', self.ctx.currency}
        if self.past:
            return [('HS', self.ctx.has_rate, None), *((code, self.ctx.fx_rate(code), None) for code in sorted(codes))]
        buy, sale = compute_store_has_tl(self.store)
        found = get_fx_rates_for_store(self.store, codes, self.ctx.currency)
        return [('HS', self.ctx.has_rate, sale or buy or None)] + [
            (code, found[code].buy if code in found else None, found[code].sale if code in found else None)
            for code in sorted(codes)]

    @cached_property
    def labor(self):
        """Barkodlu alışların tedarikçi işçiliği: bugüne kadar alınan ve hâlâ stokta olan."""
        amount = ExpressionWrapper(F('product__gram') * F('product__labor_mileage') / Value(Decimal('1000')),
                                   output_field=DecimalField(max_digits=20, decimal_places=4))
        in_stock = Exists(StockSnapshot.objects.filter(
            store=self.store, product=OuterRef('product'), stock_gram__gt=0))
        rows = GoldPurchases.objects.filter(
            store=self.store, is_deleted=False, product__material_type='GOLD', product__labor_mileage__gt=0,
        ).annotate(here=in_stock).values('supplier').annotate(
            count=Count('pk'), gram=Sum('product__gram'), total=Sum(amount),
            held=Sum(Case(When(here=True, then=amount), output_field=DecimalField(max_digits=20, decimal_places=4)))
        ).order_by('-total')
        rows = [{**row, 'gram': dec(row['gram']), 'total': dec(row['total']), 'held': dec(row['held'])} for row in rows]
        people = Suppliers.objects.in_bulk([row['supplier'] for row in rows if row['supplier']])
        for row in rows:
            row['gone'] = row['total'] - row['held']
            row['supplier'] = supplier_name(people[row['supplier']]) if row['supplier'] in people else _('Tedarikçi yazılmamış')
        return {'rows': rows, 'count': sum(row['count'] for row in rows),
                **{key: total(rows, key) for key in ('total', 'held', 'gone')}}


@dataclass
class Totals:
    value: Optional[Decimal] = None
    has: Optional[Decimal] = None
    missing: int = 0

    def add(self, line):
        self.value, self.has = add(self.value, line.value), add(self.has, line.has)
        self.missing += line.missing


@dataclass
class Balance:
    """Bir ya da birkaç mağazanın satırları, ilk mağazanın ana para biriminde."""
    stores: list
    lines: list = field(default_factory=list)

    def total(self, side, group=None):
        result = Totals()
        for line in self.lines:
            if line.side == side and group in (None, line.group):
                result.add(line)
        return result

    def groups(self, side):
        return [{'key': key, 'title': GROUPS[key], 'total': self.total(side, key),
                 'lines': [line for line in self.lines if line.side == side and line.group == key]}
                for key in GROUPS if any(line.side == side and line.group == key for line in self.lines)]

    @property
    def net(self):
        assets, debts = self.total(ASSET), self.total(DEBT)
        if assets.value is None and debts.value is None and assets.has is None and debts.has is None:
            return Totals(missing=assets.missing + debts.missing)
        return Totals(dec(assets.value) - dec(debts.value), dec(assets.has) - dec(debts.has),
                      assets.missing + debts.missing)


def build_balance(positions):
    home, merged = positions[0].ctx, {}
    for position in positions:
        for line in position.lines:
            if position.ctx.currency != home.currency and line.value is not None:
                line = replace(line, value=home.in_primary(line.value, position.ctx.currency))
            key = (line.side, line.group, line.key)
            if key not in merged:
                merged[key] = replace(line)
                continue
            into = merged[key]
            if into.unit == line.unit:
                into.amount = add(into.amount, line.amount)
            else:  # ana para birimi farklı şubelerin müşteri carisi
                into.amount, into.unit = None, ''
            into.value, into.has = add(into.value, line.value), add(into.has, line.has)
            into.items, into.missing = into.items + line.items, into.missing + line.missing
    order = {key: index for index, key in enumerate((*STOCK_CLASSES, 'transit', 'supplied'))}
    lines = sorted(merged.values(), key=lambda line: order.get(line.key, -1) if line.group == 'stock' else 0)
    return Balance([position.store for position in positions], lines)


def operating_expenses(ctx):
    """Dönemde kaydedilen işletme giderleri. Has karşılığı kayıt anındaki kurla; kur yazılmamışsa bilinmez."""
    groups, result = {}, {'count': 0, 'amount': ZERO, 'has': ZERO, 'unknown': 0, 'unknown_amount': ZERO}
    for entry in ctx.in_period(IncomeExpenseLedger.objects.filter(
            store=ctx.store, entry_type=IncomeExpenseLedger.EntryType.OTHER_EXPENSE, is_reversed=False,
            parent__isnull=True), 'created_on').select_related('expense_category'):
        amount, rate = dec(entry.amount_eur), dec(entry.exchange_rate_eur)
        has = dec(entry.amount_hs) or (amount / rate if rate else None)
        name = entry.expense_category.name if entry.expense_category else _('Kategorisiz')
        line = groups.setdefault(name, {'name': name, 'count': 0, 'amount': ZERO, 'has': None})
        for target in (line, result):
            target['count'] += 1
            target['amount'] += amount
            target['has'] = add(target['has'], has)
        if has is None:
            result['unknown'] += 1
            result['unknown_amount'] += amount
    result['rows'] = sorted(groups.values(), key=lambda line: -line['amount'])
    return result
