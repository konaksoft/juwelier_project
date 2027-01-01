"""Sipariş ürününün tedarikçiden alınması: anlaşma, teslim alma (stok ve tedarikçi carisi) ve iptal."""
from decimal import ROUND_HALF_UP, Decimal

from django.db import transaction
from django.db.models import F, Sum
from django.utils import timezone
from django.utils.translation import gettext as _

from apps.customer_orders import services
from apps.customer_orders.models import ZERO, CustomerOrder, CustomerOrderItem, CustomerOrderProcurement
from apps.customer_orders.services import MILLI, Action, ItemStatus, OrderError, is_unique_product, money
from apps.process.models import Process
from apps.process.views import generate_process_no
from apps.process.wholesale_views import book_supplier_tx
from apps.products.models import Products
from apps.settings.currency import get_store_primary_currency
from apps.stock_management.models import StockLedger
from apps.stock_management.services.stock_service import StockService
from apps.stores.services import compute_store_has_tl
from apps.suppliers.models import SupplierLedger

Supply = CustomerOrderProcurement.Status
HAS = 'HS'


def currencies(store):
    """Alış tutarının girilebileceği birimler; tedarikçi carisi de bu birimde tutulur."""
    return tuple(dict.fromkeys((HAS, get_store_primary_currency(store), *services.ORDER_CURRENCIES)))


def _check(item, product, quantity, amount, currency):
    if currency not in currencies(item.order.store):
        raise OrderError(_('Geçersiz para birimi.'))
    if quantity <= 0:
        raise OrderError(_('Miktar sıfırdan büyük olmalıdır.'))
    if amount <= 0:
        raise OrderError(_('Tutar sıfırdan büyük olmalıdır.'))
    by_gram = item.unit == CustomerOrderItem.Unit.GRAM
    if not by_gram and quantity != quantity.to_integral_value():
        raise OrderError(_('Adet tam sayı olmalıdır.'))
    if product is None:
        return
    if is_unique_product(product):
        raise OrderError(_('Barkodlu ürünün alışı barkodlu ürün giriş ekranından yapılır.'))
    if bool(product.is_scrap or product.is_gram_bullion) != by_gram:
        raise OrderError(_('“%(product)s” stok kartının birimi (adet/gram) sipariş satırıyla aynı değil.')
                         % {'product': product.name})


@transaction.atomic
def procure(*, order_id, store, item_id, supplier, quantity, amount, currency, audit, product=None, note='',
            receive=False, request_key=None):
    """Ürünü tedarikçiye bağlar; receive ile aynı anda ya da sonradan teslim alır."""
    order, done = services._lock(order_id, store, request_key)
    if done:
        return order
    services._require_open(order)
    item = services._get_item(order, item_id)
    quantity = quantity.quantize(MILLI, ROUND_HALF_UP)
    amount = amount.quantize(MILLI, ROUND_HALF_UP) if currency == HAS else money(amount)
    _check(item, product, quantity, amount, currency)
    supply = item.active_supply
    if supply and supply.status == Supply.RECEIVED:
        raise OrderError(_('“%(product)s” tedarikçiden zaten teslim alınmış.') % {'product': item.name})
    if not supply:
        if not item.is_open:
            raise OrderError(_('“%(product)s” zaten teslim edilmiş ya da iptal edilmiş.') % {'product': item.name})
        supply = CustomerOrderProcurement(item=item, created_by=audit.get('actor'))
    supply.supplier, supply.product, supply.quantity = supplier, product, quantity
    supply.amount, supply.currency, supply.note = amount, currency, note[:255]
    supply.save()
    item.supplier = supplier
    if product and not item.product_id:
        item.product = product
    if item.status == ItemStatus.READY:
        item.status = ItemStatus.WAITING_SUPPLY
    text = f'{item.name} · {supplier.company_name} · {amount.normalize():f} {currency}'
    if receive:
        _receive(order, item, supply, audit)
    item.save(update_fields=['supplier', 'product', 'status'])
    services.refresh_supply(order)
    services._log(order, Action.SUPPLY_RECEIVED if receive else Action.SUPPLY_BOUND, audit, text, request_key)
    return order


def _values(supply, store, buy_rate):
    """Alışın (ana para, has) karşılığı."""
    if supply.currency == HAS:
        if buy_rate <= 0:
            raise OrderError(_('Has altın fiyatı alınamadığı için teslim alınamıyor.'))
        return money(supply.amount * buy_rate), supply.amount
    base = money(supply.amount * services.current_rate(supply.currency, store))
    return base, (base / buy_rate).quantize(MILLI, ROUND_HALF_UP) if buy_rate > 0 else ZERO


def _receive(order, item, supply, audit):
    store, product, quantity = order.store, supply.product, supply.quantity
    buy, sale = (Decimal(value or 0) for value in compute_store_has_tl(store))
    buy = buy or sale
    base, has = _values(supply, store, buy)
    by_gram = item.unit == CustomerOrderItem.Unit.GRAM
    piece, gram = (0, quantity) if by_gram else (int(quantity), ZERO)
    process = Process.objects.create(
        process_no=generate_process_no(store), process_type='WHOLESALE', transaction_type='PURCHASE', is_status='COMPLETED',
        supplier=supply.supplier, product=product, store=store, employee=audit.get('actor'), piece=piece, gram=gram,
        unit_price=money(base / quantity), amount=base, price_hs=has, karat=item.karat,
        process_mileage=f'{(item.fineness or ZERO).normalize():f}', hs_rate_buy_eur=buy or None,
        hs_rate_sale_eur=sale or None, date=timezone.now())
    if product:
        if by_gram:
            _pool_fineness(product, store, gram, has if supply.currency == HAS else None, item.fineness)
        StockService.record_entry(
            product=product, store=store, quantity_gram=gram, quantity_pieces=piece,
            reason=StockLedger.Reason.PURCHASE, ref_type='process', ref_id=str(process.pk),
            unit_cost_hs=has / quantity, unit_cost_eur=money(base / quantity), hs_rate_eur=buy,
            user=audit.get('actor'), notes=f'{order.order_no} sipariş tedariği')
        if by_gram:
            Products.objects.filter(pk=product.pk).update(gram=F('gram') + gram)
    # auto_setoff kapalı: bakiye aynı çıkar, ama iptal başka satırları bozmadan yapılabilir
    book_supplier_tx(
        supplier=supply.supplier, transaction_type=SupplierLedger.ENTRY, amount_value=supply.amount,
        currency=supply.currency, process_no=process.process_no, product=product, quantity_piece=piece,
        quantity_gram=gram, description=f'{order.order_no} · {item.name}', auto_setoff=False,
        source_process_id=process.pk)
    supply.process, supply.status, supply.received_at = process, Supply.RECEIVED, timezone.now()
    supply.save(update_fields=['process', 'status', 'received_at'])
    if item.status == ItemStatus.WAITING_SUPPLY:
        item.status = ItemStatus.READY


def _pool_fineness(product, store, gram, has, fineness):
    """Hurda ve bilezik havuzunun ortalama milyemi; stok girişinden önce hesaplanır."""
    mileage = has / gram * 1000 if has else fineness
    if not mileage:
        return
    if product.is_scrap:
        from apps.scraps.views import update_scrap_pool_weighted_mileage as update
    else:
        from apps.bracelets.models import Bracelets
        if not Bracelets.objects.filter(product=product, store=store).exists():
            return
        from apps.bracelets.views import update_bracelet_pool_weighted_mileage as update
    update(product=product, store=store, new_gram=gram, new_mileage=Decimal(mileage))


@transaction.atomic
def cancel_procurement(*, order_id, store, item_id, audit):
    """Bekleyen anlaşmayı kapatır; teslim alınmışsa stok girişini ve tedarikçi borcunu geri alır."""
    order, _done = services._lock(order_id, store)
    item = services._get_item(order, item_id)
    supply = item.active_supply
    if not supply:
        raise OrderError(_('Tedarikçi kaydı bulunamadı.'))
    if supply.status == Supply.BOUND:
        supply.status = Supply.CANCELED
        supply.save(update_fields=['status'])
        services._log(order, Action.SUPPLY_CANCELED, audit, item.name)
        return order
    if item.delivered_quantity > 0:
        raise OrderError(_('Ürün müşteriye teslim edilmiş. Önce teslimin satışını İşlemler ekranından iptal edin.'))
    _reverse_purchase(supply, audit, f'{order.order_no} {item.name}')
    order.refresh_from_db()
    return order


def _reverse_purchase(supply, audit, reason):
    from apps.bracelets.services.cancel_bracelet_service import (
        CancelBraceletError, cancel_bracelet_purchase, is_bracelet_product,
    )
    from apps.process.operations import _mark_process_canceled, _revert_process_stock
    from apps.scraps.services.cancel_scrap_service import CancelScrapError, cancel_scrap_purchase
    from apps.suppliers.services import reverse_supplier_ledger_for_process

    process, user = supply.process, audit.get('actor')
    if process is None:
        raise OrderError(_('Tedarikçi kaydı bulunamadı.'))
    process.canceled_by = user
    own = SupplierLedger.objects.filter(source_process_id=process.pk, transaction_type=SupplierLedger.ENTRY, is_active=True)
    left = own.aggregate(total=Sum('amount_value'))['total'] or ZERO
    failed = OrderError(_('Stok geri alınamadı. Ürün satılmış ya da stoğu değişmiş olabilir.'))
    try:
        if process.product and process.product.is_scrap:
            cancel_scrap_purchase(process_id=process.pk, user=user)
        elif process.product and is_bracelet_product(process.product):
            cancel_bracelet_purchase(process_id=process.pk, user=user)
        else:
            if not _revert_process_stock(process, user).get('success'):
                raise failed
            _mark_process_canceled(process, user)
            reverse_supplier_ledger_for_process(audit=audit, reason=reason, process_id=process.pk)
    except (CancelScrapError, CancelBraceletError) as exc:
        raise failed from exc
    if left < supply.amount:
        # Borcun bir kısmı arada ödenmiş ve kapanmış; ödenen kısım tedarikçiden alacak olur
        book_supplier_tx(
            supplier=supply.supplier, transaction_type=SupplierLedger.EXIT, amount_value=supply.amount - left,
            currency=supply.currency, process_no=process.process_no, product=process.product,
            description=reason, auto_setoff=False)


def on_purchase_canceled(process):
    """Alış hangi ekrandan iptal edilirse edilsin ürün siparişte yeniden tedarik bekler."""
    link = CustomerOrderProcurement.objects.filter(process=process, status=Supply.RECEIVED).values_list(
        'pk', 'item_id', 'item__order_id').first()
    if not link:
        return
    order = CustomerOrder.objects.select_for_update(of=('self',)).get(pk=link[2])
    CustomerOrderProcurement.objects.filter(pk=link[0]).update(status=Supply.CANCELED)
    item = services._get_item(order, link[1])
    if item.status == ItemStatus.READY:
        item.status = ItemStatus.WAITING_SUPPLY
        item.save(update_fields=['status'])
        services.refresh_supply(order)
    services._log(order, Action.SUPPLY_CANCELED, {'actor': getattr(process, 'canceled_by', None)}, item.name)
