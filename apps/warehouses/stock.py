"""Stok defterine yazılan her hareketi depoların miktarına işler.

StockLedger'a satır yazan bütün yollar (satış, alış, iptal, dönüşüm, şube transferi) önce defter satırını, sonra
StockSnapshot'ı yazar. Bu yüzden satır yazıldığı anda StockSnapshot hâlâ hareketten önceki toplamdır.
"""
from decimal import Decimal

from django.db.models import Sum
from django.utils.translation import gettext as _

from apps.stock_management.models import StockLedger, StockSnapshot
from apps.stock_management.services.stock_service import InsufficientStockError
from apps.warehouses import scope
from apps.warehouses.models import Warehouse, WarehouseStock

ZERO = Decimal('0')
Reason = StockLedger.Reason
CUSTODY = (Reason.CUSTODY_IN, Reason.CUSTODY_OUT)


class WarehouseStockError(InsufficientStockError):
    """Ürün mağazada var ama çalışılan depoda yok. Mesaj ürünün nerede olduğunu söyler."""

    def __init__(self, product, warehouse, available, requested, unit, places):
        super().__init__(product_name=product.name, available=available, requested=requested, unit=unit)
        self.user_message = _('"%(product)s" ürünü "%(warehouse)s" deposunda yeterli değil.') % {
            'product': product.name, 'warehouse': warehouse.name}
        if places:
            self.user_message += ' ' + _('Bulunduğu yer: %(places)s') % {'places': ', '.join(places)}

    def __str__(self):
        return self.user_message


def quantities(store, warehouse, products=None):
    """{ürün kimliği: (gram, adet)}; sıfır olanlar yoktur."""
    rows = WarehouseStock.objects.filter(warehouse__store=store)
    if products is not None:
        rows = rows.filter(product__in=products)
    if not warehouse.is_main:
        found = {p: (g, n) for p, g, n in rows.filter(warehouse=warehouse).values_list('product_id', 'gram', 'pieces')}
    else:
        away = {r['product_id']: r for r in rows.values('product_id').annotate(g=Sum('gram'), n=Sum('pieces'))}
        total = StockSnapshot.objects.filter(store=store, product__is_currency=False)
        if products is not None:
            total = total.filter(product__in=products)
        found = {}
        for product, gram, pieces in total.values_list('product_id', 'stock_gram', 'stock_pieces'):
            other = away.get(product)
            if other:
                gram, pieces = max(ZERO, gram - other['g']), max(0, pieces - other['n'])
            found[product] = (gram, pieces)
    return {p: q for p, q in found.items() if q[0] > 0 or q[1] > 0}


def places(store, product):
    """[(depo, gram, adet)]: ürünün bulunduğu depolar, ana depo önce."""
    result = []
    for warehouse in Warehouse.objects.filter(store=store, is_active=True):
        found = quantities(store, warehouse, [product.pk]).get(product.pk)
        if found:
            result.append((warehouse, *found))
    return result


def amount_text(gram, pieces):
    from apps.reports.engine import format_number
    parts = [_('%(count)s adet') % {'count': pieces}] if pieces else []
    if gram > 0:
        parts.append(f'{format_number(gram, 2)} g')
    return ' / '.join(parts) or '0'


def add(warehouse, product, gram, pieces):
    """Depodaki miktarı değiştirir. Ana deponun satırı yoktur, toplamdan çıkar."""
    if warehouse.is_main:
        return
    row, _created = WarehouseStock.objects.select_for_update().get_or_create(warehouse=warehouse, product=product)
    row.pieces = max(0, row.pieces + pieces)
    row.gram = max(ZERO, row.gram + gram)
    # Adetli parça bitince gram artığı kalmaz (StockService ile aynı kural)
    if pieces < 0 and row.pieces == 0:
        row.gram = ZERO
    row.save(update_fields=['gram', 'pieces']) if row.gram or row.pieces else row.delete()


def _is_reversal(entry):
    return entry.ref_type.endswith('_cancel') or entry.ref_type.startswith('cancel_')


def _original(entry):
    """İptal satırının geri aldığı hareketin deposu; hareket yoksa None."""
    opposite = StockLedger.Direction.OUT if entry.direction == StockLedger.Direction.IN else StockLedger.Direction.IN
    row = (StockLedger.objects.filter(product_id=entry.product_id, store_id=entry.store_id, direction=opposite,
                                      ref_id__in={entry.ref_id, entry.ref_id.removeprefix('cancel_')})
           .exclude(pk=entry.pk).select_related('warehouse').order_by('-created_on').first())
    return row.warehouse if row and row.warehouse and row.warehouse.is_active else None


def on_ledger_entry(sender, instance, created, raw=False, **_kwargs):
    if not created or raw or instance.reason in CUSTODY or instance.product.is_currency:
        return
    rows = scope.warehouses(instance.store)
    if not rows:
        return
    main = rows[0]
    if _is_reversal(instance):
        warehouse, strict = _original(instance) or main, False
    else:
        warehouse, strict = scope.working_warehouse(instance.store_id)
        warehouse = warehouse or main
        # Elle stok düzeltmesi mağaza toplamını değiştirir; çalışılan depoda yetmezse diğerlerinden düşülür
        strict = strict and (instance.reason != Reason.ADJUSTMENT_MINUS or scope.is_forced())
    if instance.direction == StockLedger.Direction.IN:
        add(warehouse, instance.product, instance.quantity_gram, instance.quantity_pieces)
    else:
        warehouse = _take(instance, rows, warehouse, strict)
    if not warehouse.is_main:
        # Defter satırı değiştirilemez; depo bilgisi yalnız yazıldığı anda eklenir
        StockLedger.objects.filter(pk=instance.pk).update(warehouse=warehouse)
        instance.warehouse = warehouse


def _take(entry, rows, warehouse, strict):
    """Çıkışı depodan düşer. Döner: malın çıktığı (ilk) depo."""
    product, gram, pieces = entry.product, entry.quantity_gram, entry.quantity_pieces
    held = {w: (g, n) for w, g, n in places(entry.store, product)}

    def enough(place):
        have_gram, have_pieces = held.get(place, (ZERO, 0))
        return have_pieces >= pieces if pieces else have_gram >= gram

    if not enough(warehouse):
        elsewhere = [w for w in rows if enough(w)]
        if product.barcode and elsewhere:
            # Barkodlu parça tektir: okutulan parça hangi depodaysa oradan çıkar
            warehouse = elsewhere[0]
        elif strict:
            have = held.get(warehouse, (ZERO, 0))
            raise WarehouseStockError(
                product, warehouse, Decimal(have[1]) if pieces else have[0], Decimal(pieces) if pieces else gram,
                _('adet') if pieces else 'g',
                [f'{w.name} ({amount_text(g, n)})' for w, (g, n) in held.items() if w != warehouse])
    first = None
    for place in sorted(rows, key=lambda w: (w != warehouse, not w.is_main)):
        have_gram, have_pieces = held.get(place, (ZERO, 0))
        take_gram, take_pieces = min(gram, have_gram), min(pieces, have_pieces)
        if take_gram or take_pieces:
            add(place, product, -take_gram, -take_pieces)
            gram, pieces, first = gram - take_gram, pieces - take_pieces, first or place
        if (entry.quantity_pieces and not pieces) or not (gram or pieces):
            break
    return first or warehouse
