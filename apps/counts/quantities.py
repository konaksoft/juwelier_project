"""Barkodsuz ürünlerin (ziynet, külçe, gram altın, hurda) adet veya gramla sayımı ve farkın stoğa yazılması."""
from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext as _

from apps.bracelets.models import Bracelets
from apps.counts.models import InventoryCountItem, InventoryCountSession
from apps.products.models import Products
from apps.stock_management.models import StockSnapshot
from apps.stock_management.services.stock_service import StockService
from apps.warehouses.models import Warehouse
from apps.warehouses.scope import working_in
from apps.warehouses.stock import quantities

LIMIT = Decimal('9999999')
PLACES = Decimal('0.001')
PIECE_MATERIALS = ('DIAMOND', 'WATCH')


def by_gram(product):
    return bool(product.is_gram_bullion or product.is_scrap) and product.material_type not in PIECE_MATERIALS


def products(session):
    """Mağazada stoğu olan barkodsuz ürünler ile mağazanın kendi barkodsuz ürünleri. Döviz kasada sayılır."""
    from apps.counts.views import _build_scope_q_for_product
    in_stock = StockSnapshot.objects.filter(store=session.store).exclude(stock_gram=0, stock_pieces=0)
    return (Products.objects.filter(Q(barcode__isnull=True) | Q(barcode=''), is_deleted=False, is_active=True)
            .exclude(is_currency=True)
            .filter(Q(store=session.store) | Q(pk__in=in_stock.values('product_id')))
            .filter(_build_scope_q_for_product(session.scope_type, session.scope_filter))
            .select_related('category').order_by('category__name', 'name'))


def _stock(product, snapshot):
    if by_gram(product):
        return snapshot.stock_gram if snapshot else Decimal('0')
    return Decimal(snapshot.stock_pieces if snapshot else 0)


def _warehouse(session):
    """Yalnız bir depo sayılıyorsa o depo."""
    if session.scope_type != InventoryCountSession.ScopeType.WAREHOUSE:
        return None
    return Warehouse.objects.filter(pk__in=session.scope_filter.get('warehouse_ids') or [], store=session.store).first()


def _snapshots(session):
    """{ürün kimliği: stok}; depo sayımında deponun, diğerlerinde mağazanın stoğu."""
    warehouse = _warehouse(session)
    if warehouse is None:
        return {s.product_id: s for s in StockSnapshot.objects.filter(store=session.store)}
    return {key: StockSnapshot(product_id=key, stock_gram=gram, stock_pieces=pieces)
            for key, (gram, pieces) in quantities(session.store, warehouse).items()}


def sheet(session):
    """Giriş ekranının satırları. Sayılmış satırda sayım anındaki stok gösterilir."""
    items = {item.product_id: item for item in session.items.filter(counted__isnull=False)}
    snapshots = _snapshots(session)
    result = []
    for product in products(session):
        item = items.get(product.pk)
        result.append({'product': product, 'unit': _('Gram') if by_gram(product) else _('Adet'),
                       'gram': by_gram(product), 'counted': item.counted if item else None,
                       'expected': item.expected if item else _stock(product, snapshots.get(product.pk)),
                       'note': item.difference_note if item else ''})
    return result


@transaction.atomic
def save(session, values):
    """``values``: {ürün kimliği: (sayılan, açıklama)}. Boş miktar satırı sayımdan çıkarır; hiç yazılmayana dokunulmaz.

    Sayılan miktarla birlikte o anki stok da saklanır: sayımdan sonra yapılan satış farkı bozmaz.
    """
    session = InventoryCountSession.objects.select_for_update().get(pk=session.pk)
    if session.is_closed:
        raise ValidationError(_('Bu sayım kapatılmış.'))
    allowed = {str(p.pk): p for p in products(session)}
    items = {str(item.product_id): item for item in session.items.filter(product_id__in=allowed)}
    snapshots = {str(key): value for key, value in _snapshots(session).items()}
    saved = 0
    for key, (text, note) in values.items():
        product, text, note = allowed.get(key), (text or '').strip(), (note or '').strip()
        if product is None:
            raise ValidationError(_('Ürün bulunamadı.'))
        item = items.get(key)
        if not text:
            if item:
                item.delete()
            continue
        counted = _quantity(product, text)
        if item and item.counted == counted and item.difference_note == note:
            saved += 1
            continue
        if not item or item.counted is None or item.counted != counted:
            expected = _stock(product, snapshots.get(key)).quantize(PLACES)
        else:
            expected = item.expected
        if counted != expected and not note:
            raise ValidationError(_('"%(product)s" için fark var; açıklama yazın.') % {'product': product.name})
        note = note[:255]
        item = item or InventoryCountItem(session=session, product=product)
        item.is_counted, item.counted, item.expected, item.difference_note = True, counted, expected, note
        item.save()
        saved += 1
    return saved


def _quantity(product, text):
    try:
        value = Decimal(text.replace(',', '.'))
        if not value.is_finite() or not 0 <= value <= LIMIT:
            raise InvalidOperation
    except InvalidOperation:
        raise ValidationError(_('"%(product)s" için geçerli bir miktar yazın.') % {'product': product.name})
    if not by_gram(product) and value != value.to_integral_value():
        raise ValidationError(_('"%(product)s" adetle sayılır; tam sayı yazın.') % {'product': product.name})
    return value.quantize(PLACES)


def counted_rows(session):
    return [{'name': item.product.name if item.product else '-', 'counted': item.counted, 'expected': item.expected,
             'unit': _('Gram') if item.product and by_gram(item.product) else _('Adet'),
             'difference': item.counted - item.expected, 'note': item.difference_note}
            for item in session.items.filter(counted__isnull=False).select_related('product').order_by('product__name')]


def differences(session):
    return [item for item in session.items.filter(counted__isnull=False, product__isnull=False).select_related('product')
            if item.counted != item.expected]


@transaction.atomic
def apply(session, user):
    """Farkları stok defterine yazar; bir sayım yalnız bir kez uygulanır."""
    session = InventoryCountSession.objects.select_for_update().get(pk=session.pk)
    if not session.is_closed:
        raise ValidationError(_('Önce sayımı bitirin.'))
    if session.applied_at:
        raise ValidationError(_('Bu sayımın farkları zaten stoğa uygulanmış.'))
    items = differences(session)
    if not items:
        raise ValidationError(_('Stoğa uygulanacak fark yok.'))
    warehouse = _warehouse(session)
    if warehouse and not warehouse.is_active:
        raise ValidationError(_('Sayılan depo kapatılmış; fark uygulanamıyor.'))
    for item in items:
        product = item.product
        snapshot = StockSnapshot.objects.select_for_update().filter(store=session.store, product=product).first()
        # Sayımdan sonraki alış ve satışlar korunur: bugünkü stoğa yalnız fark eklenir
        actual = _stock(product, snapshot) + item.counted - item.expected
        held = quantities(session.store, warehouse, [product.pk]).get(product.pk, (0, 0)) if warehouse else None
        if actual < 0 or held and held[0 if by_gram(product) else 1] + item.counted - item.expected < 0:
            raise ValidationError(_('"%(product)s" stoğu sayımdan sonra azalmış; fark uygulanamıyor.')
                                  % {'product': product.name})
        grams = snapshot.stock_gram if snapshot else Decimal('0')
        pieces = snapshot.stock_pieces if snapshot else 0
        if by_gram(product):
            grams = actual
        else:
            pieces = int(actual)
        with working_in(warehouse):
            StockService.adjustment(product=product, store=session.store, actual_gram=grams, actual_pieces=pieces,
                                    ref_id=str(session.pk), user=user,
                                    notes=_('Sayım farkı: %(note)s') % {'note': item.difference_note})
        if by_gram(product) and Bracelets.objects.filter(product=product).exists():
            Products.objects.filter(pk=product.pk).update(gram=actual)
    session.applied_at, session.applied_by = timezone.now(), user
    session.save(update_fields=['applied_at', 'applied_by'])
    return len(items)
