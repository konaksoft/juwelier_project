"""Müşteri siparişi iş kuralları. Her işlem siparişi kilitler ve tek veritabanı işleminde biter."""
import re
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Optional

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F, Sum
from django.db.models.functions import Greatest
from django.utils import timezone
from django.utils.translation import gettext as _

from apps.banking.exchange_rate_service import get_current_fx_rate, get_current_has_rate
from apps.banking.models import CashboxLedger
from apps.customer_orders.models import (
    KARATS, ZERO, CustomerOrder, CustomerOrderDelivery, CustomerOrderEvent, CustomerOrderItem, CustomerOrderPayment,
    CustomerOrderProcurement, has_of,
)
from apps.customers.services.collection import quote_payment
from apps.customers.services.ledger import LedgerService
from apps.gold_purchases.models import GoldPurchases
from apps.process.fast_views import _calculate_and_save_profit
from apps.process.models import Process
from apps.process.views import generate_process_no
from apps.products.models import Products
from apps.settings.currency import get_store_primary_currency
from apps.stock_management.models import StockLedger, StockSnapshot
from apps.stock_management.services.stock_service import InsufficientStockError, StockService, wac_per_unit
from apps.stores.models import Stores
from apps.stores.services import compute_store_has_tl

CENT = Decimal('0.01')
MILLI = Decimal('0.001')
# Kasa parası sipariş parasına çevrilirken oluşan kuruş farkı
ROUNDING_TOLERANCE = Decimal('0.02')
ORDER_CURRENCIES = ('EUR', 'USD')

Kind = CustomerOrderPayment.Kind
Action = CustomerOrderEvent.Action
Status = CustomerOrder.Status
ItemStatus = CustomerOrderItem.Status
Movement = CashboxLedger.MovementType


class OrderError(ValidationError):
    """Kullanıcıya gösterilecek kural mesajı."""

    def __init__(self, message, code=None):
        super().__init__(message, code=code)

    def __str__(self):
        return self.message


@dataclass
class ItemInput:
    name: str
    quantity: Decimal
    unit_price: Decimal
    vat_rate: Decimal = ZERO
    unit: str = 'PIECE'
    order_type: str = 'JEWELRY'
    gram: Optional[Decimal] = None
    karat: Optional[int] = None
    description: str = ''
    product: Optional[Products] = None
    supplier: object = None
    ready: bool = False
    item_id: Optional[str] = None       # düzenlemede var olan satır
    fineness: Optional[Decimal] = None  # yalnız GRAM; boşsa stok kartından ya da ayardan gelir
    labor_per_gram: Decimal = ZERO


@dataclass
class DeliveryLine:
    item_id: str
    quantity: Decimal
    is_final: bool = False      # GRAM üründe tartılan ağırlık farklı olsa da satırı kapatır
    adjust_price: bool = False  # fiyatı teslim edilen ağırlığa göre yeniden hesaplar
    product: Optional[Products] = None
    fineness: Optional[Decimal] = None  # teslim edilen ürünün milyemi; boşsa anlaşılan milyem
    settle_has: bool = False    # son teslimde has farkını güncel has fiyatıyla tutara yansıtır


@dataclass
class Money:
    """Kasaya giren ya da kasadan çıkan tutar (kasanın para biriminde)."""
    cashbox: object
    amount: Decimal


def money(value):
    return Decimal(value).quantize(CENT, ROUND_HALF_UP)


def current_rate(currency, store):
    """1 birim paranın mağaza ana para birimindeki güncel karşılığı."""
    if currency == get_store_primary_currency(store):
        return Decimal('1')
    rate = get_current_fx_rate(currency, store)
    if not rate or rate <= 0:
        raise OrderError(_('Döviz kuru alınamadı. Lütfen biraz sonra tekrar deneyin.'))
    return Decimal(rate)


def is_unique_product(product):
    return bool(product and product.barcode)


# ---------------------------------------------------------------- ortak

def _lock(order_id, store, request_key=None):
    """Siparişi kilitler; aynı istek daha önce işlendiyse (order, True) döner."""
    qs = CustomerOrder.objects.select_for_update(of=('self',)).filter(pk=order_id, store=store)
    order = qs.select_related('customer', 'store').first()
    if order is None:
        raise OrderError(_('Sipariş bulunamadı.'))
    done = bool(request_key) and order.events.filter(request_key=request_key).exists()
    return order, done


def _require_open(order):
    if order.status == Status.CANCELED:
        raise OrderError(_('Bu sipariş iptal edilmiş.'))


def _log(order, action, audit, detail='', request_key=None):
    CustomerOrderEvent.objects.create(
        order=order, action=action, status=order.status, detail=detail[:500],
        request_key=request_key or None, user=audit.get('actor'))


# Perakende sepetinden açılan siparişin CREATED kaydındaki işaret
RETAIL_KEY = 'source:retail'


def _fmt(amount, currency):
    return f'{money(amount):.2f} {currency}'


def _next_order_no(store):
    """Mağaza satırı kilitli olduğundan aynı numara iki kez verilmez."""
    numbers = (int(match.group()) for no in CustomerOrder.objects.filter(store=store).values_list('order_no', flat=True)
               if (match := re.search(r'\d+$', no)))
    return f'SP{max(numbers, default=0) + 1:04d}'


def _refresh_item(item):
    """Teslim satırlarından ürünün teslim miktarını, tutarını ve durumunu yeniden kurar."""
    active = list(item.deliveries.filter(is_reversed=False))
    delivered = sum((d.quantity for d in active), ZERO)
    amount = sum((d.amount for d in active), ZERO)
    vat = sum((d.vat_amount for d in active), ZERO)
    closed = any(d.is_final for d in active) or item.remainder_canceled or delivered >= item.quantity
    item.delivered_quantity = delivered
    full, full_vat = item.price_for(item.quantity)
    if item.status == ItemStatus.CANCELED:
        item.total = item.vat_amount = ZERO
    elif active and (item.remainder_canceled or any(d.price_adjusted for d in active)):
        item.total, item.vat_amount = amount, vat
    else:
        item.total, item.vat_amount = full, full_vat
    if item.status != ItemStatus.CANCELED:
        if active:
            item.status = ItemStatus.DELIVERED if closed else ItemStatus.PARTIALLY_DELIVERED
        elif item.status in (ItemStatus.DELIVERED, ItemStatus.PARTIALLY_DELIVERED):
            item.status = ItemStatus.READY
    item.save(update_fields=['delivered_quantity', 'total', 'vat_amount', 'status', 'remainder_canceled'])


def _refresh_order(order):
    items = list(order.items.all())
    order.total = sum((i.total for i in items), ZERO)
    sums = {row['kind']: row['total'] for row in
            order.payments.order_by().values('kind').annotate(total=Sum('amount_order'))}
    order.collected = sums.get(Kind.COLLECTION, ZERO) - sums.get(Kind.REFUND, ZERO)
    order.transferred = sums.get(Kind.LEDGER, ZERO) - sums.get(Kind.LEDGER_REVERSAL, ZERO)
    if order.status != Status.CANCELED:
        live = [i for i in items if i.status != ItemStatus.CANCELED]
        if any(i.delivered_quantity > 0 for i in live):
            done = all(i.status == ItemStatus.DELIVERED for i in live)
            order.status = Status.DELIVERED if done else Status.PARTIALLY_DELIVERED
        elif order.status in (Status.DELIVERED, Status.PARTIALLY_DELIVERED):
            order.status = Status.READY
    order.save(update_fields=['total', 'collected', 'transferred', 'status', 'updated_at'])


# ---------------------------------------------------------------- para

def _write_cash(*, order, cash, movement, amount_base, rate, audit, description, parent=None):
    register = cash.cashbox
    currency = (register.currency or 'TRY').upper()
    sign = 1 if movement == Movement.INCOME else -1
    return CashboxLedger.objects.create(
        cashbox=register, store=order.store, movement_type=movement, amount=cash.amount, currency=currency,
        amount_eur_equivalent=amount_base, exchange_rate=rate,
        balance_snapshot=register.get_balance(currency=currency) + sign * cash.amount,
        parent=parent, process_no=order.ledger_ref, description=description[:255],
        created_by=audit.get('actor'), ip_address=audit.get('ip_address'), user_agent=audit.get('user_agent') or '')


def _quote(order, cash):
    """(kasa kuru bilgisi, sipariş para birimindeki karşılık)"""
    if cash.cashbox is None or cash.cashbox.store_id != order.store_id:
        raise OrderError(_('Lütfen bir kasa seçin.'))
    cash.amount = money(cash.amount)
    if cash.amount <= 0:
        raise OrderError(_('Tutar sıfırdan büyük olmalıdır.'))
    base = get_store_primary_currency(order.store)
    currency = (cash.cashbox.currency or 'TRY').upper()
    if currency == 'TRY':  # ana para kasaları eski kayıtlarda TRY koduyla durabilir
        currency = base
    quote = quote_payment(amount=cash.amount, currency=currency, store=order.store, bank_account=cash.cashbox)
    if currency == order.currency:
        return quote, currency, cash.amount
    return quote, currency, money(quote.amount_base / current_rate(order.currency, order.store))


def _collect(order, cash, audit, is_deposit=False):
    quote, currency, amount_order = _quote(order, cash)
    remaining = order.remaining
    if amount_order > remaining + ROUNDING_TOLERANCE:
        raise OrderError(_('Tahsilat kalan tutardan (%(remaining)s) fazla olamaz.')
                         % {'remaining': _fmt(remaining, order.currency)})
    if abs(amount_order - remaining) <= ROUNDING_TOLERANCE and currency != order.currency:
        amount_order = remaining
    if amount_order > remaining:
        raise OrderError(_('Tahsilat kalan tutardan (%(remaining)s) fazla olamaz.')
                         % {'remaining': _fmt(remaining, order.currency)})
    if amount_order <= 0:
        raise OrderError(_('Tutar sıfırdan büyük olmalıdır.'))
    label = _('Sipariş kaporası') if is_deposit else _('Sipariş tahsilatı')
    entry = _write_cash(order=order, cash=cash, movement=Movement.INCOME, amount_base=quote.amount_base,
                        rate=quote.fx_rate, audit=audit, description=f'{label} — {order.order_no} — {order.customer}')
    payment = CustomerOrderPayment.objects.create(
        order=order, kind=Kind.COLLECTION, payment_type=quote.payment_type, amount=cash.amount, currency=currency,
        amount_order=amount_order, amount_base=quote.amount_base, exchange_rate=quote.fx_rate, cashbox=cash.cashbox,
        cashbox_entry=entry, is_deposit=is_deposit, created_by=audit.get('actor'))
    _refresh_order(order)
    return payment


def _counter_payment(payment, audit):
    """Para hareketini kendi para biriminde, aynı kasada karşı satırla geri alır."""
    if payment.kind not in (Kind.COLLECTION, Kind.REFUND) or payment.parent_id:
        raise OrderError(_('Bu hareket iptal edilemez.'))
    if CustomerOrderPayment.objects.filter(parent=payment).exists():
        raise OrderError(_('Bu hareket zaten iptal edilmiş.'))
    if payment.cashbox is None:
        raise OrderError(_('Hareketin kasası bulunamadı.'))
    incoming = payment.kind == Kind.COLLECTION
    order = payment.order
    cash = Money(payment.cashbox, payment.amount)
    entry = _write_cash(
        order=order, cash=cash, movement=Movement.REVERSAL if incoming else Movement.INCOME,
        amount_base=payment.amount_base, rate=payment.exchange_rate, audit=audit, parent=payment.cashbox_entry,
        description=f"{_('Sipariş tahsilat iptali') if incoming else _('Sipariş iade iptali')}"
                    f' — {order.order_no} — {order.customer}')
    return CustomerOrderPayment.objects.create(
        order=order, kind=Kind.REFUND if incoming else Kind.COLLECTION, payment_type=payment.payment_type,
        amount=payment.amount, currency=payment.currency, amount_order=payment.amount_order,
        amount_base=payment.amount_base, exchange_rate=payment.exchange_rate, cashbox=payment.cashbox,
        cashbox_entry=entry, parent=payment, created_by=audit.get('actor'))


def _transfer(order, amount, audit):
    """Tutarı müşteri carisine borç yazar."""
    rate = current_rate(order.currency, order.store)
    base = money(amount * rate)
    has_rate = Decimal(compute_store_has_tl(order.store)[1] or 0)
    if has_rate <= 0:
        has_rate = Decimal(get_current_has_rate(order.store) or 0)
    if has_rate <= 0:
        raise OrderError(_('Has altın fiyatı alınamadığı için cariye aktarılamıyor.'))
    entry = LedgerService.write_debt(
        customer=order.customer, store=order.store, amount_hs=(base / has_rate).quantize(MILLI, ROUND_HALF_UP),
        process_no=order.ledger_ref, audit=audit, amount_eur=base, exchange_rate_eur=has_rate,
        description=_('Sipariş kalan tutarı') + f' — {order.order_no}')
    CustomerOrderPayment.objects.create(
        order=order, kind=Kind.LEDGER, amount=amount, currency=order.currency, amount_order=amount, amount_base=base,
        exchange_rate=rate, ledger_entry=entry, created_by=audit.get('actor'))
    _refresh_order(order)


def _reverse_transfers(order, audit, reason):
    """Cariye aktarılan tutarları geri alır. Yönetici onayı bekleyen karşı kayıt varsa True döner."""
    pending = False
    for transfer in order.payments.filter(kind=Kind.LEDGER, counter__isnull=True).select_related('ledger_entry'):
        reversal = None
        if transfer.ledger_entry:
            reversal = LedgerService.reverse_entry(original=transfer.ledger_entry, audit=audit, reason=reason)
            pending = pending or not reversal.is_approved
        CustomerOrderPayment.objects.create(
            order=order, kind=Kind.LEDGER_REVERSAL, amount=transfer.amount, currency=transfer.currency,
            amount_order=transfer.amount_order, amount_base=transfer.amount_base, parent=transfer,
            exchange_rate=transfer.exchange_rate, ledger_entry=reversal, created_by=audit.get('actor'))
    return pending


# ---------------------------------------------------------------- oluşturma ve düzenleme

def agreed_fineness(line):
    if line.unit != 'GRAM':
        return None
    card = line.product.product_mileage if line.product else None
    value = line.fineness or (card if card and 0 < card <= 1000 else None) or KARATS.get(line.karat)
    if value is None:
        return None
    if not 0 < value <= 1000:
        raise OrderError(_('Milyem 0 ile 1000 arasında olmalıdır.'))
    return Decimal(value).quantize(CENT, ROUND_HALF_UP)


def _check_supply(item, line):
    """Tedarikçiye bağlı satırın birimi, teslim alınanın stok kartı da değişmez."""
    supply = item.active_supply
    if supply and (line.unit != item.unit or (
            supply.status == supply.Status.RECEIVED and line.product != item.product)):
        raise OrderError(_('“%(product)s” tedarikçiye bağlı. Önce tedarikçi kaydını iptal edin.')
                         % {'product': item.name})
    return supply


def _write_items(order, lines, known=None):
    """known: düzenlemede var olan satırlar. Eşleşen güncellenir, listede olmayan silinir."""
    known = known or {}
    if not lines:
        raise OrderError(_('Siparişe en az bir ürün ekleyin.'))
    for position, line in enumerate(lines):
        if not line.name.strip():
            raise OrderError(_('Ürün adı boş olamaz.'))
        if line.quantity <= 0:
            raise OrderError(_('Miktar sıfırdan büyük olmalıdır.'))
        if line.unit_price < 0:
            raise OrderError(_('Fiyat negatif olamaz.'))
        if line.unit == 'PIECE' and line.quantity != line.quantity.to_integral_value():
            raise OrderError(_('Adet tam sayı olmalıdır.'))
        if is_unique_product(line.product) and (line.unit != 'PIECE' or line.quantity != 1):
            raise OrderError(_('Barkodlu ürün yalnız 1 adet sipariş edilebilir.'))
        if line.labor_per_gram < 0:
            raise OrderError(_('Fiyat negatif olamaz.'))
        item = known.pop(str(line.item_id), None) or CustomerOrderItem(order=order)
        supply = _check_supply(item, line)
        values = {
            'position': position, 'product': line.product, 'name': line.name.strip()[:255],
            'description': line.description[:500], 'order_type': line.order_type, 'unit': line.unit,
            'quantity': line.quantity.quantize(MILLI, ROUND_HALF_UP), 'karat': line.karat,
            'gram': line.gram if line.unit == 'PIECE' else None, 'fineness': agreed_fineness(line),
            'labor_per_gram': money(line.labor_per_gram) if line.unit == 'GRAM' else ZERO,
            'unit_price': money(line.unit_price), 'vat_rate': line.vat_rate,
        }
        if not supply:
            values['supplier'] = line.supplier
            values['status'] = ItemStatus.READY if line.ready else ItemStatus.WAITING_SUPPLY
        for name, value in values.items():
            setattr(item, name, value)
        item.total, item.vat_amount = item.price_for(item.quantity)
        item.ordered_total = item.total
        item.save()
    for item in known.values():
        if item.active_supply:
            raise OrderError(_('“%(product)s” tedarikçiye bağlı. Önce tedarikçi kaydını iptal edin.')
                             % {'product': item.name})
        drop_image(item)
        item.delete()


def drop_image(item):
    """Resim dosyasını işlem kaydedildikten sonra siler."""
    if item.image:
        storage, name = item.image.storage, item.image.name
        transaction.on_commit(lambda: storage.delete(name))


def _close_basket(store, user, process_ids):
    """Siparişe dönüşen perakende sepet satırlarını kapatır. Satırlar stok ve kasa hareketi yapmamıştır."""
    rows = Process.objects.select_for_update(of=('self',)).filter(
        pk__in=process_ids, store=store, employee=user, process_type='RETAIL', transaction_type__in=('SALE', 'ORDER_IN'),
        is_status='IN_PROGRESS', is_deleted=False).exclude(process_mileage='CUSTODY')
    if len(rows) != len(set(process_ids)):
        raise OrderError(_('Sepet bu arada değişmiş. Lütfen perakende ekranından tekrar deneyin.'))
    Process.objects.filter(pk__in=[row.pk for row in rows]).update(is_status='CANCELED', is_deleted=True)


@transaction.atomic
def create_order(*, store, customer, currency, lines, audit, notes='', estimated_delivery=None, deposit=None,
                 request_key=None, basket=()):
    """Siparişi açar. Aynı request_key ikinci kez gelirse ilk siparişi döndürür. (order, yeni mi)

    basket: siparişe dönüşen perakende sepet satırları (Process id).
    """
    Stores.objects.select_for_update().get(pk=store.pk)
    if request_key:
        existing = CustomerOrder.objects.filter(store=store, request_key=request_key).first()
        if existing:
            return existing, False
    if currency not in (*ORDER_CURRENCIES, get_store_primary_currency(store)):
        raise OrderError(_('Geçersiz para birimi.'))
    if basket:
        _close_basket(store, audit.get('actor'), basket)
    order = CustomerOrder.objects.create(
        order_no=_next_order_no(store), store=store, customer=customer, currency=currency,
        fx_rate=current_rate(currency, store), notes=notes, estimated_delivery=estimated_delivery,
        request_key=request_key or None, created_by=audit.get('actor'))
    _write_items(order, lines)
    _refresh_order(order)
    _log(order, Action.CREATED, audit, _fmt(order.total, currency), RETAIL_KEY if basket else None)
    if deposit:
        payment = _collect(order, deposit, audit, is_deposit=True)
        _log(order, Action.COLLECTED, audit, _fmt(payment.amount, payment.currency))
    return order, True


@transaction.atomic
def update_order(*, order_id, store, customer, lines, audit, notes='', estimated_delivery=None):
    """Teslim başlamadıysa ürünler de değişir; başladıysa yalnız not ve teslim tarihi."""
    order, _done = _lock(order_id, store)
    _require_open(order)
    order.notes, order.estimated_delivery = notes, estimated_delivery
    if CustomerOrderDelivery.objects.filter(item__order=order).exists():
        order.save(update_fields=['notes', 'estimated_delivery', 'updated_at'])
    else:
        if customer.pk != order.customer_id and order.payments.exists():
            raise OrderError(_('Tahsilat alınmış siparişin müşterisi değiştirilemez.'))
        order.customer = customer
        order.save(update_fields=['notes', 'estimated_delivery', 'customer', 'updated_at'])
        _write_items(order, lines, {
            str(item.pk): item for item in order.items.exclude(status=ItemStatus.CANCELED).select_related('product')})
        _refresh_order(order)
        if order.total < order.collected + order.transferred:
            raise OrderError(_('Sipariş toplamı alınan tahsilattan (%(collected)s) az olamaz.')
                             % {'collected': _fmt(order.collected + order.transferred, order.currency)})
    _log(order, Action.UPDATED, audit)
    return order


# ---------------------------------------------------------------- durum

@transaction.atomic
def set_status(*, order_id, store, status, audit, note=''):
    order, _done = _lock(order_id, store)
    _require_open(order)
    if status not in CustomerOrder.MANUAL_STATUSES:
        raise OrderError(_('Geçersiz durum.'))
    if order.status not in CustomerOrder.MANUAL_STATUSES:
        raise OrderError(_('Teslimi başlayan siparişin durumu elle değiştirilemez.'))
    if status == Status.READY and _bound(order).exists():
        raise OrderError(_('Tedarikçiden beklenen ürün var. Önce ürünü teslim alın ya da tedarikçi kaydını iptal edin.'))
    if order.status != status:
        order.status = status
        order.save(update_fields=['status', 'updated_at'])
        if status == Status.READY:
            order.items.filter(status=ItemStatus.WAITING_SUPPLY).update(status=ItemStatus.READY)
        _log(order, Action.STATUS, audit, note)
    return order


@transaction.atomic
def set_item_ready(*, order_id, store, item_id, ready, audit):
    order, _done = _lock(order_id, store)
    _require_open(order)
    item = _get_item(order, item_id)
    if item.status not in (ItemStatus.WAITING_SUPPLY, ItemStatus.READY):
        raise OrderError(_('Bu ürünün tedarik durumu değiştirilemez.'))
    if item.active_supply:
        raise OrderError(_('“%(product)s” tedarikçiye bağlı. Durumu tedarikçi kaydından değişir.') % {'product': item.name})
    item.status = ItemStatus.READY if ready else ItemStatus.WAITING_SUPPLY
    item.save(update_fields=['status'])
    refresh_supply(order)
    _log(order, Action.ITEM_STATUS, audit, f'{item.name}: {item.get_status_display()}')
    return order


@transaction.atomic
def set_item_image(*, order_id, store, item_id, image, audit):
    """image None ise resim kaldırılır."""
    order, _done = _lock(order_id, store)
    _require_open(order)
    item = _get_item(order, item_id)
    drop_image(item)
    item.image = image
    item.save(update_fields=['image'])
    _log(order, Action.UPDATED, audit, f"{item.name}: {_('resim eklendi') if image else _('resim kaldırıldı')}")
    return order


def _bound(order):
    return CustomerOrderProcurement.objects.filter(item__order=order, status=CustomerOrderProcurement.Status.BOUND)


def refresh_supply(order):
    """Teslimi başlamamış siparişin durumunu ürünlerin tedarik durumuna uydurur."""
    if order.status in CustomerOrder.MANUAL_STATUSES:
        waiting = order.items.filter(status=ItemStatus.WAITING_SUPPLY).exists()
        if not waiting:
            order.status = Status.READY
        elif order.status == Status.READY:
            order.status = Status.PREPARING
        order.save(update_fields=['status', 'updated_at'])


def _get_item(order, item_id):
    item = order.items.select_related('product').filter(pk=item_id).first()
    if item is None:
        raise OrderError(_('Ürün satırı bulunamadı.'))
    item.order = order
    return item


# ---------------------------------------------------------------- tahsilat, iade, cari

@transaction.atomic
def collect(*, order_id, store, cash, audit, request_key=None):
    order, done = _lock(order_id, store, request_key)
    if done:
        return order
    _require_open(order)
    payment = _collect(order, cash, audit)
    _log(order, Action.COLLECTED, audit, _fmt(payment.amount, payment.currency), request_key)
    return order


@transaction.atomic
def transfer_remaining(*, order_id, store, audit, request_key=None):
    order, done = _lock(order_id, store, request_key)
    if done:
        return order
    _require_open(order)
    if order.status not in (Status.DELIVERED, Status.PARTIALLY_DELIVERED):
        raise OrderError(_('Kalan tutar ancak teslimden sonra cariye aktarılabilir.'))
    amount = order.remaining
    if amount <= 0:
        raise OrderError(_('Siparişin kalan tutarı yok.'))
    _transfer(order, amount, audit)
    _log(order, Action.LEDGER, audit, _fmt(amount, order.currency), request_key)
    return order


@transaction.atomic
def reverse_payment(*, order_id, store, payment_id, audit):
    """Yanlış girilen tahsilatı ya da iadeyi geri alır."""
    order, _done = _lock(order_id, store)
    payment = order.payments.select_related('cashbox', 'cashbox_entry').filter(pk=payment_id).first()
    if payment is None:
        raise OrderError(_('Hareket bulunamadı.'))
    payment.order = order
    _counter_payment(payment, audit)
    _refresh_order(order)
    if order.collected < 0:
        raise OrderError(_('Müşteriye iade yapılmış; önce iadeyi iptal edin.'))
    if payment.kind == Kind.REFUND and order.status != Status.CANCELED and (
            order.collected + order.transferred > order.total and order.transferred > 0):
        raise OrderError(_('Kalan tutar cariye aktarıldığı için bu iade iptal edilemez.'))
    _log(order, Action.PAYMENT_REVERSED, audit, _fmt(payment.amount, payment.currency))
    return order


@transaction.atomic
def refund(*, order_id, store, cash, audit, request_key=None):
    """Fazla tahsilatı ya da iptal edilen siparişin kaporasını müşteriye öder."""
    order, done = _lock(order_id, store, request_key)
    if done:
        return order
    limit = order.refundable
    quote, currency, amount_order = _quote(order, cash)
    if currency != order.currency and abs(amount_order - limit) <= ROUNDING_TOLERANCE:
        amount_order = limit
    if limit <= 0 or amount_order <= 0 or amount_order > limit:
        raise OrderError(_('İade en fazla %(limit)s olabilir.') % {'limit': _fmt(limit, order.currency)})
    entry = _write_cash(order=order, cash=cash, movement=Movement.EXPENSE, amount_base=quote.amount_base,
                        rate=quote.fx_rate, audit=audit,
                        description=_('Sipariş iadesi') + f' — {order.order_no} — {order.customer}')
    CustomerOrderPayment.objects.create(
        order=order, kind=Kind.REFUND, payment_type=quote.payment_type, amount=cash.amount, currency=currency,
        amount_order=amount_order, amount_base=quote.amount_base, exchange_rate=quote.fx_rate, cashbox=cash.cashbox,
        cashbox_entry=entry, created_by=audit.get('actor'))
    _refresh_order(order)
    _log(order, Action.REFUNDED, audit, _fmt(cash.amount, currency), request_key)
    return order


# ---------------------------------------------------------------- teslim

def has_rates(order, rates=None):
    """1 gram hasın sipariş para birimindeki (alış, satış) fiyatı; fiyat yoksa 0."""
    buy, sale = rates or (Decimal(value or 0) for value in compute_store_has_tl(order.store))
    return tuple((value / order.fx_rate).quantize(Decimal('0.0001'), ROUND_HALF_UP) for value in (buy or sale, sale or buy))


def _has_settlement(item, line, metal_has, rates):
    """Teslim edilen has ile sipariş edilen has arasındaki farkın hesabı.

    Fazla verilen hası müşteri satış fiyatından öder; eksik verilen has alış fiyatından düşülür. Gram işçiliği
    girilmişse ağırlık farkının işçiliği de eklenir.
    """
    past = item.deliveries.filter(is_reversed=False).aggregate(q=Sum('quantity'), h=Sum('metal_has'))
    diff = (past['h'] or ZERO) + metal_has - item.right_has
    buy, sale = has_rates(item.order, rates)
    rate = sale if diff >= 0 else buy
    if rate <= 0:
        raise OrderError(_('Has altın fiyatı alınamadığı için has farkı hesaplanamıyor.'))
    weight_diff = (past['q'] or ZERO) + line.quantity - item.quantity
    return {'has_diff': diff, 'has_rate': rate, 'metal_diff_amount': money(diff * rate),
            'labor_diff_amount': money(weight_diff * item.labor_per_gram)}


def _delivery_share(item, line, is_final, extra_net=ZERO):
    """Teslim edilen miktarın (tutar, KDV) payı. Son teslim kuruş farkını üstlenir."""
    active = item.deliveries.filter(is_reversed=False).aggregate(q=Sum('quantity'), a=Sum('amount'), v=Sum('vat_amount'))
    past_amount, past_vat = active['a'] or ZERO, active['v'] or ZERO
    if is_final:
        if line.adjust_price:
            total, vat = item.price_for((active['q'] or ZERO) + line.quantity)
        else:
            total, vat = item.price_for(item.quantity, extra_net)
        return total - past_amount, vat - past_vat
    full, full_vat = item.price_for(item.quantity)
    ratio = line.quantity / item.quantity
    return money(full * ratio), money(full_vat * ratio)


def _take_from_stock(item, product, process, audit, rate_buy):
    is_scrap = bool(product.is_scrap)
    gram, piece = process.gram, process.piece
    if is_unique_product(product):
        gp = GoldPurchases.objects.select_for_update().filter(product=product, is_deleted=False, is_status=True).first()
        product_sold = Products.objects.filter(pk=product.pk, is_completed=True).exists()
        if gp is None or product_sold:
            raise OrderError(_('“%(product)s” tezgahta değil veya daha önce satılmış.') % {'product': product.name})
        Products.objects.filter(pk=product.pk).update(is_completed=True)
    try:
        StockService.record_exit(
            product=product, store=item.order.store, quantity_gram=gram, quantity_pieces=piece,
            reason=StockLedger.Reason.SALE, ref_type='process', ref_id=str(process.pk), hs_rate_eur=rate_buy or ZERO,
            user=audit.get('actor'), notes=f'{item.order.order_no} sipariş teslimi')
    except InsufficientStockError as exc:
        raise OrderError(_('“%(product)s” için yeterli stok yok. Önce ürünü stoğa ekleyin.')
                         % {'product': product.name}, code='INSUFFICIENT_STOCK') from exc
    if is_scrap and gram > 0:
        Products.objects.filter(pk=product.pk).update(gram=Greatest(F('gram') - gram, ZERO))


def _deliver_line(order, line, process_no, audit, rates):
    item = _get_item(order, line.item_id)
    if not item.is_open:
        raise OrderError(_('“%(product)s” zaten teslim edilmiş ya da iptal edilmiş.') % {'product': item.name})
    line.quantity = line.quantity.quantize(MILLI, ROUND_HALF_UP)
    if line.quantity <= 0:
        raise OrderError(_('Teslim miktarı sıfırdan büyük olmalıdır.'))
    by_gram = item.unit == CustomerOrderItem.Unit.GRAM
    if not by_gram and line.quantity != line.quantity.to_integral_value():
        raise OrderError(_('Adet tam sayı olmalıdır.'))
    if not (by_gram and line.is_final) and line.quantity > item.open_quantity:
        raise OrderError(_('“%(product)s” için kalan miktardan fazla teslim edilemez.') % {'product': item.name})
    is_final = (line.is_final and by_gram) or line.quantity >= item.open_quantity

    if line.product and line.product.pk != item.product_id:
        if item.deliveries.filter(is_reversed=False).exists():
            raise OrderError(_('Teslimi başlayan ürünün stok kartı değiştirilemez.'))
        item.product = line.product
        item.save(update_fields=['product'])
    product = item.product
    if product:
        product_by_gram = bool(product.is_scrap or (product.is_gram_bullion and not product.barcode))
        if product_by_gram != by_gram:
            raise OrderError(_('“%(product)s” stok kartının birimi (adet/gram) sipariş satırıyla aynı değil.')
                             % {'product': product.name})
        if is_unique_product(product) and (by_gram or line.quantity != 1):
            raise OrderError(_('Barkodlu ürün yalnız 1 adet teslim edilebilir.'))

    fineness, metal_has, settlement = None, None, {}
    if by_gram:
        fineness = line.fineness or item.fineness
        if fineness is not None:
            if not 0 < fineness <= 1000:
                raise OrderError(_('Milyem 0 ile 1000 arasında olmalıdır.'))
            fineness = fineness.quantize(CENT, ROUND_HALF_UP)
            metal_has = has_of(line.quantity, fineness)
        if line.settle_has:
            if item.right_has is None:
                raise OrderError(_('“%(product)s” için milyem girilmemiş; has farkı hesaplanamaz.') % {'product': item.name})
            line.adjust_price = False
            if is_final:
                settlement = _has_settlement(item, line, metal_has, rates)
    amount, vat = _delivery_share(
        item, line, is_final, sum((settlement[k] for k in ('metal_diff_amount', 'labor_diff_amount') if settlement), ZERO))
    if amount < 0:
        raise OrderError(_('Teslim edilen ağırlığın tutarı daha önce teslim edilenden az olamaz.'))
    base, base_vat = money(amount * order.fx_rate), money(vat * order.fx_rate)
    unit_net = money((base - base_vat) / line.quantity)
    rate_buy, rate_sale = rates
    process = Process.objects.create(
        process_no=process_no, process_type='RETAIL', transaction_type='SALE', is_status='COMPLETED',
        customer=order.customer, product=product, store=order.store, employee=audit.get('actor'),
        piece=0 if by_gram else int(line.quantity), gram=line.quantity if by_gram else ZERO,
        unit_price=unit_net, amount=base, vat_amount=base_vat, karat=item.karat,
        hs_rate_buy_eur=rate_buy or None, hs_rate_sale_eur=rate_sale or None,
        price_hs=(base / rate_sale).quantize(MILLI, ROUND_HALF_UP) if rate_sale else ZERO, date=timezone.now())
    if product:
        _take_from_stock(item, product, process, audit, rate_buy)
        snapshot = StockSnapshot.objects.filter(product=product, store=order.store).first()
        # Sikke ve külçede stok maliyeti gram başınadır, satış adetle yapılır
        cost = wac_per_unit(product, snapshot.weighted_avg_cost_eur if snapshot else ZERO) or product.buy_price_eur or ZERO
        _calculate_and_save_profit(process=process, operation_type='SALE', purchase_amount=cost, sale_amount=unit_net,
                                   qty=line.quantity, vat_exempt=product.is_vat_exempt)
    CustomerOrderDelivery.objects.create(
        item=item, quantity=line.quantity, amount=amount, vat_amount=vat, amount_base=base, is_final=is_final,
        price_adjusted=is_final and by_gram and (line.adjust_price or line.settle_has), process=process,
        fineness=fineness, metal_has=metal_has, delivered_by=audit.get('actor'), **settlement)
    _refresh_item(item)
    unit = item.get_unit_display()
    return f'{item.name} {line.quantity.normalize():f} {unit}'


@transaction.atomic
def deliver(*, order_id, store, lines, audit, cash=None, to_ledger=False, request_key=None):
    """Seçilen ürünleri teslim eder. Sipariş tamamen teslim edilirken kalan tutar tahsil edilir ya da cariye geçer."""
    order, done = _lock(order_id, store, request_key)
    if done:
        return order
    _require_open(order)
    if not lines:
        raise OrderError(_('Teslim edilecek ürünü seçin.'))
    if len({str(line.item_id) for line in lines}) != len(lines):
        raise OrderError(_('Aynı ürün satırı iki kez gönderildi.'))
    rates = tuple(Decimal(value or 0) for value in compute_store_has_tl(store))
    process_no = generate_process_no()
    delivered = [_deliver_line(order, line, process_no, audit, rates) for line in lines]
    _refresh_order(order)
    _log(order, Action.DELIVERED, audit, ', '.join(delivered), request_key)
    if cash:
        payment = _collect(order, cash, audit)
        _log(order, Action.COLLECTED, audit, _fmt(payment.amount, payment.currency))
    if to_ledger and order.remaining > 0:
        amount = order.remaining
        _transfer(order, amount, audit)
        _log(order, Action.LEDGER, audit, _fmt(amount, order.currency))
    if order.status == Status.DELIVERED and order.remaining > 0:
        raise OrderError(
            _('Kalan %(remaining)s için tahsilat alın ya da tutarı müşteri carisine aktarın.')
            % {'remaining': _fmt(order.remaining, order.currency)}, code='SETTLEMENT_REQUIRED')
    return order


def on_process_canceled(process, user=None):
    """Teslimin satış kaydı İşlemler ekranından iptal edilirse ürün siparişte yeniden açılır."""
    link = CustomerOrderDelivery.objects.filter(process=process, is_reversed=False).values_list(
        'item_id', 'item__order_id').first()
    if not link:
        return
    order = CustomerOrder.objects.select_for_update(of=('self',)).get(pk=link[1])
    for delivery in CustomerOrderDelivery.objects.filter(process=process, is_reversed=False):
        delivery.is_reversed = True
        delivery.save(update_fields=['is_reversed'])
    item = _get_item(order, link[0])
    # Kapanmış satır yeniden açılır; sonraki teslim kalan tutarı üstlenir
    item.deliveries.filter(is_reversed=False).update(
        is_final=False, price_adjusted=False, has_diff=None, has_rate=None, metal_diff_amount=None,
        labor_diff_amount=None)
    item.remainder_canceled = False
    _refresh_item(item)
    _refresh_order(order)
    _log(order, Action.DELIVERY_REVERSED, {'actor': user}, item.name)


# ---------------------------------------------------------------- iptal

@transaction.atomic
def cancel_item(*, order_id, store, item_id, audit):
    """Ürünün teslim edilmemiş kısmını iptal eder. Fazla tahsilat müşteriye iade edilebilir hale gelir.

    (order, cari iptali onay bekliyor mu) döner.
    """
    order, _done = _lock(order_id, store)
    _require_open(order)
    item = _get_item(order, item_id)
    if not item.is_open:
        raise OrderError(_('“%(product)s” zaten teslim edilmiş ya da iptal edilmiş.') % {'product': item.name})
    others = order.items.exclude(pk=item.pk).exclude(status=ItemStatus.CANCELED).exists()
    if item.delivered_quantity <= 0 and not others:
        raise OrderError(_('Siparişte başka ürün yok. Siparişin tamamını iptal edin.'))
    return order, _close_items(order, [item], audit)


def _close_items(order, items, audit):
    """Ürünlerin teslim edilmeyen kısmını kapatır; cari iptali yönetici onayı bekliyorsa True döner."""
    for item in items:
        if item.delivered_quantity > 0:
            item.remainder_canceled = True
        else:
            item.status = ItemStatus.CANCELED
        _bound(order).filter(item=item).update(status=CustomerOrderProcurement.Status.CANCELED)
        _refresh_item(item)
    _refresh_order(order)
    names = ', '.join(item.name for item in items)
    pending = False
    if order.transferred > 0 and order.collected + order.transferred > order.total:
        pending = _reverse_transfers(order, audit, f'{order.order_no} {names}')
        _refresh_order(order)
        if order.remaining > 0:
            _transfer(order, order.remaining, audit)
    _log(order, Action.ITEM_CANCELED, audit, names)
    return pending


def remainder(order):
    """Bir kısmı teslim edilmiş siparişin iptal edilebilecek kalanı: açık ürünler ve toplamdan düşecek tutar.

    Teslim başlamadıysa ya da açık ürün kalmadıysa None.
    """
    if order.status != Status.PARTIALLY_DELIVERED:
        return None
    items = [item for item in order.items.prefetch_related('deliveries') if item.is_open]
    if not items:
        return None
    amount = sum((item.total - sum((d.amount for d in item.deliveries.all() if not d.is_reversed), ZERO)
                  for item in items), ZERO)
    paid = order.collected + order.transferred
    return {'items': items, 'amount': amount, 'credit': max(paid - (order.total - amount), ZERO)}


@transaction.atomic
def cancel_remainder(*, order_id, store, audit):
    """Kısmen teslim edilmiş siparişte teslim edilmeyen her şeyi iptal eder; teslim edilen satış değişmez.

    (order, cari iptali onay bekliyor mu) döner.
    """
    order, _done = _lock(order_id, store)
    _require_open(order)
    rest = remainder(order)
    if rest is None:
        raise OrderError(_('Siparişin iptal edilecek kalanı yok.'))
    items = rest['items']
    for item in items:
        item.order = order
    return order, _close_items(order, items, audit)


@transaction.atomic
def cancel_order(*, order_id, store, refund_payments, audit):
    """Siparişi kapatır. refund_payments: tahsilatlar alındıkları kasadan, alındıkları para biriminde iade edilir.
    None: seçim yapılmamış; tahsilatı olan sipariş kapatılmaz.

    (order, cari iptali onay bekliyor mu) döner.
    """
    order, _done = _lock(order_id, store)
    _require_open(order)
    if CustomerOrderDelivery.objects.filter(item__order=order, is_reversed=False).exists():
        raise OrderError(_('Teslim edilmiş ürün var. Önce teslimin satışını İşlemler ekranından iptal edin.'))
    if refund_payments is None and order.collected > 0:
        raise OrderError(_('Bu siparişte kapora var. İade edilip edilmeyeceğini seçin.'), code='DEPOSIT_CHOICE_REQUIRED')
    pending = _reverse_transfers(order, audit, f"{order.order_no} {_('sipariş iptali')}")
    if refund_payments:
        open_rows = order.payments.filter(
            kind__in=(Kind.COLLECTION, Kind.REFUND), parent__isnull=True, counter__isnull=True)
        for payment in open_rows.select_related('cashbox', 'cashbox_entry'):
            payment.order = order
            _counter_payment(payment, audit)
    # Teslim alınmış ürün mağazanın stoğunda, borcu tedarikçi carisinde kalır
    _bound(order).update(status=CustomerOrderProcurement.Status.CANCELED)
    order.items.update(status=ItemStatus.CANCELED)
    order.status = Status.CANCELED
    total = order.total
    _refresh_order(order)
    CustomerOrder.objects.filter(pk=order.pk).update(total=total)
    order.total = total
    detail = ''
    if order.collected > 0:
        detail = _('Kapora mağazada kaldı') + f': {_fmt(order.collected, order.currency)}'
    _log(order, Action.CANCELED, audit, detail)
    return order, pending
