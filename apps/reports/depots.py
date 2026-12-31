"""Depo ve gişe raporu: malın ve paranın depolara dağılımı, dönemde yapılan geçişler."""
from decimal import Decimal

from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy as _lazy

from .engine import MAX_ROWS, ZERO, Card, Column, Report, Table, report
from .profit import PROFIT, person


@report('warehouses', _lazy('Depo ve Gişe Raporu'), 'assets', permission=PROFIT,
        description=_lazy('Depolardaki mal ve para, depolar arası geçişler'))
def warehouses(ctx):
    from apps.products.models import Products
    from apps.warehouses import scope, transfers
    from apps.warehouses.models import WarehouseTransfer
    from apps.warehouses.stock import quantities
    places = scope.warehouses(ctx.store)
    if not places:
        return Report(notes=[_('Bu mağaza depolara ayrılmamış.')])
    held = {place: quantities(ctx.store, place) for place in places}
    products = Products.objects.select_related('category').in_bulk({key for found in held.values() for key in found})
    goods, totals = [], []
    for place, found in held.items():
        rows = [_goods(place, products[key], *amount) for key, amount in found.items() if not products[key].is_deleted]
        goods += sorted(rows, key=lambda row: row['product'] or '')
        totals.append({'warehouse': place.name, 'kind': place.get_kind_display(), 'kinds': len(rows),
                       **{name: sum((row[name] for row in rows), ZERO) for name in ('piece', 'gram', 'has')}})
    money, names = transfers.balances(ctx.store), {place.pk: place.name for place in places}
    cash = [{'warehouse': names.get(account.warehouse_id, places[0].name), 'account': account.name,
             'currency': currency, 'amount': amount}
            for account in transfers.cash_accounts(ctx.store).order_by('name')
            for currency, amount in money.get(account.pk, {}).items()]
    moves = (WarehouseTransfer.objects.filter(store=ctx.store, status=WarehouseTransfer.Status.DONE,
                                              decided_on__gte=ctx.bounds[0], decided_on__lt=ctx.bounds[1])
             .select_related('source', 'target', 'decided_by').prefetch_related('items__product', 'items__source_account')
             .order_by('-decided_on'))
    lines = [{'date': move.decided_on, 'no': move.label, 'source': move.source.name, 'target': move.target.name,
              'what': item.product.name if item.product_id else item.source_account.name,
              'piece': item.pieces, 'gram': item.gram, 'amount': item.amount or None, 'currency': item.currency,
              'staff': person(move.decided_by)}
             for move in moves[:MAX_ROWS] for item in move.items.all()]
    piece, gram, has = Column('piece', _('Adet'), 'int', True), Column('gram', _('Gram'), 'gram', True), Column(
        'has', _('Has Karşılığı'), 'has', True)
    place = Column('warehouse', _('Depo'))
    return Report(
        cards=[Card(_('Depo'), len(places), 'int'), Card(_('Has Karşılığı'), sum((r['has'] for r in totals), ZERO), 'has'),
               Card(_('Geçiş'), len({line['no'] for line in lines}), 'int')],
        tables=[
            Table(_('Depolara Göre'), [place, Column('kind', _('Tür')), Column('kinds', _('Ürün Çeşidi'), 'int'),
                                       piece, gram, has], totals),
            Table(_('Kasalar'), [place, Column('account', _('Kasa')), Column('amount', _('Bakiye'), 'fx'),
                                 Column('currency', _('Para Birimi'))], cash),
            Table(_('Depolar Arası Geçişler'), [
                Column('date', _('Tarih'), 'datetime'), Column('no', _('No')), Column('source', _('Çıkan depo')),
                Column('target', _('Giren depo')), Column('what', _('Ürün / Kasa')), Column('piece', _('Adet'), 'int'),
                Column('gram', _('Gram'), 'gram'), Column('amount', _('Tutar'), 'fx'),
                Column('currency', _('Para Birimi')), Column('staff', _('Personel'))], lines),
            Table(_('Ürünler'), [place, Column('product', _('Ürün')), Column('barcode', _('Barkod')),
                                 Column('category', _('Kategori')), piece, gram, has], goods)],
        notes=[_('Mal ve kasa dağılımı şu anki durumdur; seçilen dönem yalnız geçişler için geçerlidir.')])


def _goods(place, product, gram, pieces):
    metal = product.material_type not in ('DIAMOND', 'WATCH')
    return {'warehouse': place.name, 'product': product.name, 'barcode': product.barcode,
            'category': product.category.name if product.category else _('Kategorisiz'), 'piece': pieces, 'gram': gram,
            'has': gram * Decimal(product.product_mileage or 0) / 1000 if metal else ZERO}
