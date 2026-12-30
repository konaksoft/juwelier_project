"""Mağazanın bugünkü mali durumu: para, stok, alacaklar ve borçlar.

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
from apps.customer_orders.models import CustomerOrder, CustomerOrderDelivery, CustomerOrderProcurement
from apps.gold_purchases.models import GoldPurchases
from apps.products.fx_rates import get_fx_rates_for_store
from apps.stock_management.models import StockSnapshot
from apps.store_transfers.models import StoreTransfer, StoreTransferItem
from apps.stores.services import compute_store_has_tl
from apps.suppliers.models import Suppliers

from .cash import account_lines
from .engine import ZERO, Context, dec
from .operations import custody_lines
from .parties import customer_balances, supplier_balances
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


def ledger_only_cash(store):
    """Yalnız kasa defterine yazılan para: sipariş tahsilatları ve şubeler arası transferler.

    Kasa bakiyesi Payment kayıtlarından okunur; bu iki işlem Payment oluşturmaz.
    """
    entries = CashboxLedger.objects.filter(cashbox__store=store, cashbox__is_deleted=False).filter(
        Q(pk__in=CashboxLedger.objects.filter(customer_order_payments__isnull=False).values('pk'))
        | Exists(StoreTransfer.objects.filter(transfer_no=OuterRef('process_no'))))
    lines = {}
    for entry in entries.select_related('cashbox'):
        account = entry.cashbox
        line = lines.setdefault((account.name, account.account_type, entry.currency), {
            'account': account.name, 'type': account.account_type, 'type_name': account.get_account_type_display(),
            'code': entry.currency, 'close': ZERO, 'transit': account.is_inter_branch_transit_account})
        line['close'] += entry.signed_amount
    return lines


class StorePosition:
    def __init__(self, store, user):
        today = timezone.localdate()
        self.store, self.ctx = store, Context(store, user, today, today)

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
        lines = {(row['account'], row['type'], row['code']): {**row, 'transit': False} for row in account_lines(self.ctx)}
        for key, extra in ledger_only_cash(self.store).items():
            if key in lines:
                lines[key]['close'] += extra['close']
            else:
                lines[key] = extra
        for row in lines.values():
            row['rate'] = self.ctx.fx_rate(row['code'])
            row['value'] = self.ctx.in_primary(row['close'], row['code'])
            row['has'] = self.in_has(row['value'])
        return sorted((row for row in lines.values() if not row['transit'] or row['close']),
                      key=lambda row: (row['type_name'], row['account'], row['code']))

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
        rows = stock_rows(self.store)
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

    def transit_stock(self):
        """Yoldaki ürün, karşı şube kabul edene kadar gönderen şubenindir."""
        value = has = None
        items = missing = 0
        for item in StoreTransferItem.objects.filter(
                transfer__source_store=self.store, transfer__status=StoreTransfer.Status.IN_TRANSIT,
                item_type='STOCK').select_related('product'):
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

    def supplied_goods(self):
        """Sipariş için teslim alınan, stok kartı olmayan ürünler; borcu tedarikçi carisindedir."""
        value = has = None
        items = missing = 0
        for supply in CustomerOrderProcurement.objects.filter(
                item__order__store=self.store, status=CustomerOrderProcurement.Status.RECEIVED,
                product__isnull=True).select_related('item'):
            open_part = supply.item.open_quantity / supply.item.quantity if supply.item.quantity else ZERO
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
        return customer_balances(self.store)

    @cached_property
    def suppliers(self):
        return [row for row in supplier_balances(self.store) if row['balance']]

    def party_lines(self):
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
        """Alınan para ile teslim edilen ürünün farkı. Artı: müşteriye ürün (ya da iade) borcu."""
        handed = dict(CustomerOrderDelivery.objects.filter(
            item__order__store=self.store, is_reversed=False).values_list('item__order').annotate(total=Sum('amount')))
        rows = []
        for order in CustomerOrder.objects.filter(store=self.store).select_related('customer'):
            paid = order.collected + order.transferred
            delivered = handed.get(order.pk, ZERO)
            if paid != delivered:
                rows.append({'order': order, 'paid': paid, 'delivered': delivered, 'balance': paid - delivered,
                             'code': order.currency})
        return rows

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
        buy, sale = compute_store_has_tl(self.store)
        codes = {line.unit for line in self.lines if line.unit} - {'HS', 'HG', self.ctx.currency}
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
