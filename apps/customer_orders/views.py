import json
import re
import uuid
from datetime import date
from decimal import Decimal
from functools import wraps
from uuid import UUID
from urllib.parse import quote

from django.contrib.auth.decorators import login_required
from django.db.models import Count, Exists, OuterRef, Prefetch, Q, Sum
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils import timezone, translation
from django.utils.translation import gettext as _
from django.views.decorators.clickjacking import xframe_options_sameorigin
from django.views.decorators.http import require_GET, require_POST

from apps.activity_logs.views import write_log
from apps.banking.exchange_rate_service import get_current_fx_rate
from apps.banking.models import BankAccount
from apps.customer_orders import procurement, services
from apps.customer_orders.models import (
    KARATS, CustomerOrder, CustomerOrderDelivery, CustomerOrderEvent, CustomerOrderItem, CustomerOrderPayment,
    CustomerOrderProcurement, default_vat_rate,
)
from apps.customer_orders.services import DeliveryLine, ItemInput, Money, OrderError
from apps.customers.models import Customers
from apps.customers.services.audit import extract_audit_context
from apps.helpers.errors import error_text
from apps.helpers.image_resize import clean_image_upload
from apps.helpers.numbers import parse_decimal_locale
from apps.process.models import Process
from apps.process.views import whatsapp_phone
from apps.products.models import Products
from apps.products.store_products import effective_has_prices, with_store_settings
from apps.roles.decorators import (
    MENU_CUSTOMERS, MENU_RETAIL, MENU_STORE, MENU_WHOLESALE, has_menu, menu_required,
)
from apps.settings.currency import get_store_primary_currency
from apps.settings.language import store_language
from apps.stock_management.models import StockSnapshot
from apps.stores.access import scope_products
from apps.stores.services import compute_store_has_tl
from apps.suppliers.models import Suppliers

SYMBOLS = {'EUR': '€', 'USD': '$', 'GBP': '£', 'TRY': '₺'}
MAX_LINES = 100
IMAGE_MAX_MB = 10
Status = CustomerOrder.Status
ItemStatus = CustomerOrderItem.Status
Kind = CustomerOrderPayment.Kind


def staff_view(view):
    """Oturum, menü yetkisi ve mağaza denetimi; kural hatalarını JSON mesajına çevirir."""
    @login_required(login_url='login')
    @menu_required(MENU_RETAIL, MENU_CUSTOMERS)
    @wraps(view)
    def _wrapped(request, *args, **kwargs):
        if not request.user.store_id:
            return _fail(_('Bu işlem için bir mağazaya bağlı olmalısınız.'), 403)
        try:
            return view(request, *args, **kwargs)
        except OrderError as exc:
            return _fail(str(exc), code=exc.code)
        except ValueError as exc:  # cari ve stok servislerinin kural mesajları
            return _fail(error_text(exc))
        except Exception as exc:
            from apps.customers.services.exceptions import InvalidLedgerStateError
            if isinstance(exc, InvalidLedgerStateError):
                return _fail(str(exc))
            raise
    return _wrapped


def _fail(message, status=400, code=None):
    return JsonResponse({'result': False, 'error': True, 'error_msg': message, 'code': code}, status=status)


def _ok(order, message, **extra):
    order = _orders(order.store).get(pk=order.pk)
    return JsonResponse({'result': True, 'message': message, 'id': str(order.pk), 'order_no': order.order_no, **extra})


# ---------------------------------------------------------------- girdi okuma

def _payload(request):
    try:
        data = json.loads(request.body or '{}')
    except ValueError:
        raise OrderError(_('Geçersiz istek.'))
    if not isinstance(data, dict):
        raise OrderError(_('Geçersiz istek.'))
    return data


def _decimal(raw, limit=Decimal('9999999')):
    """Boş değer None; sayı olmayan ya da sınır dışı değer hata."""
    text = str(raw if raw is not None else '').strip()
    if not text:
        return None
    if not re.fullmatch(r'[+-]?[\d.,\s\u00a0]*\d[\d.,\s\u00a0]*', text):
        raise OrderError(_('Geçersiz sayı: %(value)s') % {'value': text[:30]})
    value = parse_decimal_locale(text, default='NaN')
    if not value.is_finite() or abs(value) > limit:
        raise OrderError(_('Geçersiz sayı: %(value)s') % {'value': text[:30]})
    return value


def _uuid(raw):
    try:
        return uuid.UUID(str(raw))
    except ValueError:
        raise OrderError(_('Geçersiz istek.'))


def _key(data):
    return str(data.get('request_key') or '')[:64] or None


def _date(raw):
    if not raw:
        return None
    try:
        return date.fromisoformat(str(raw))
    except ValueError:
        raise OrderError(_('Geçersiz tarih.'))


def _list(data, name):
    rows = data.get(name) or []
    if not isinstance(rows, list) or len(rows) > MAX_LINES or not all(isinstance(row, dict) for row in rows):
        raise OrderError(_('Geçersiz istek.'))
    return rows


def _cashboxes(store):
    codes = {'EUR', 'USD', get_store_primary_currency(store), 'TRY'}
    return BankAccount.objects.filter(
        store=store, is_active=True, is_deleted=False, is_inter_branch_transit_account=False,
        currency__in=codes).order_by('account_type', 'name')


def _money(store, raw):
    """{cashbox, amount} → Money; tutar boş ya da 0 ise None."""
    if not isinstance(raw, dict):
        return None
    amount = _decimal(raw.get('amount'))
    if not amount:
        return None
    if not raw.get('cashbox'):
        raise OrderError(_('Lütfen bir kasa seçin.'))
    cashbox = _cashboxes(store).filter(pk=_uuid(raw['cashbox'])).first()
    if cashbox is None:
        raise OrderError(_('Seçilen kasa bulunamadı.'))
    return Money(cashbox, amount)


def _orderable(user):
    return scope_products(Products.objects.filter(is_deleted=False, is_active=True, is_currency=False), user)


def _product(user, raw):
    if not raw:
        return None
    product = _orderable(user).filter(pk=_uuid(raw)).first()
    if product is None:
        raise OrderError(_('Ürün bulunamadı.'))
    return product


def _supplier(user, raw):
    supplier = Suppliers.objects.filter(pk=_uuid(raw), store=user.store_id, is_deleted=False).first() if raw else None
    if supplier is None:
        raise OrderError(_('Tedarikçi bulunamadı.'))
    return supplier


def _item_input(user, row, known):
    order_type = row.get('order_type') or 'JEWELRY'
    unit = row.get('unit') or 'PIECE'
    if order_type not in CustomerOrderItem.OrderType.values or unit not in CustomerOrderItem.Unit.values:
        raise OrderError(_('Geçersiz istek.'))
    karat = _decimal(row.get('karat'))
    if karat is not None and karat not in KARATS:
        raise OrderError(_('Geçersiz ayar.'))
    supplier = _supplier(user, row['supplier']) if row.get('supplier') else None
    product_id = row.get('product')
    # Düzenlemede, sonradan pasife alınmış ürün siparişte kalabilir
    product = known.get(str(product_id)) or _product(user, product_id)
    return ItemInput(
        name=str(row.get('name') or (product.name if product else '') or ''), quantity=_decimal(row.get('quantity')) or
        Decimal('0'), unit_price=_decimal(row.get('unit_price')) or Decimal('0'),
        vat_rate=default_vat_rate() if row.get('vat') else Decimal('0'), unit=unit, order_type=order_type,
        gram=_decimal(row.get('gram')), karat=int(karat) if karat else None,
        description=str(row.get('description') or ''), product=product, supplier=supplier, ready=bool(row.get('ready')),
        item_id=str(_uuid(row['id'])) if row.get('id') else None, fineness=_decimal(row.get('fineness')),
        labor_per_gram=_decimal(row.get('labor_per_gram')) or Decimal('0'))


# ---------------------------------------------------------------- okuma

def _orders(store):
    retail = CustomerOrderEvent.objects.filter(order=OuterRef('pk'), request_key=services.RETAIL_KEY)
    return CustomerOrder.objects.filter(store=store).select_related('customer', 'store', 'created_by').annotate(
        is_retail=Exists(retail))


def _get(request, order_id):
    return get_object_or_404(_orders(request.user.store), pk=order_id)


def _local(value):
    return timezone.localtime(value).strftime('%d.%m.%Y %H:%M') if value else ''


def _person(user):
    if not user:
        return ''
    return f'{user.first_name or ""} {user.last_name or ""}'.strip() or user.username


def _track_url(request, order):
    return request.build_absolute_uri(reverse('customer_orders:track', args=[order.public_token]))


def _number(value):
    """1.500 → '1.5' (JavaScript'in okuyacağı biçim)"""
    return f'{value.normalize():f}' if value is not None else None


def _summary(order):
    return {
        'id': str(order.pk), 'order_no': order.order_no, 'created_at': _local(order.created_at),
        'customer': str(order.customer), 'customer_id': str(order.customer_id),
        'customer_phone': order.customer.phone or '', 'branch': order.store.title or '', 'retail': order.is_retail,
        'currency': order.currency, 'total': str(order.total), 'collected': str(order.collected),
        'transferred': str(order.transferred), 'remaining': str(order.remaining),
        'refundable': str(order.refundable), 'status': order.status, 'status_display': order.get_status_display(),
        'estimated_delivery': order.estimated_delivery.isoformat() if order.estimated_delivery else '',
        'overdue': bool(order.estimated_delivery and order.status in CustomerOrder.OPEN_STATUSES
                        and order.estimated_delivery < timezone.localdate()),
    }


def _whatsapp_url(request, order):
    phone = whatsapp_phone(order.customer.phone)
    if not phone:
        return ''
    with translation.override(store_language(order)):
        ready = order.status == Status.READY
        text = (_('Merhaba %(name)s, %(order_no)s numaralı siparişiniz teslime hazır.') if ready else
                _('Merhaba %(name)s, %(order_no)s numaralı siparişinizin durumunu buradan takip edebilirsiniz:'))
        text = text % {'name': str(order.customer), 'order_no': order.order_no}
    return f'https://wa.me/{phone}?text={quote(f"{text} {_track_url(request, order)}")}'


def _can_procure(user):
    """Tedarikçi carisine yazabilen personel; alış tutarını da yalnız o görür."""
    return has_menu(user, MENU_WHOLESALE, MENU_STORE)


def _page_context(request):
    """Liste ve detay sayfasının ortak verisi (pencereler ve JavaScript ayarları)."""
    store = request.user.store
    primary = get_store_primary_currency(store)
    currencies = list(dict.fromkeys((primary, *services.ORDER_CURRENCIES)))
    rates = {code: _number(Decimal('1') if code == primary else Decimal(get_current_fx_rate(code, store) or 0))
             for code in currencies}
    accounts = _cashboxes(store) if store else BankAccount.objects.none()
    cashboxes = [{
        'id': str(account.pk), 'name': account.name, 'type': account.account_type,
        'currency': primary if account.currency.upper() == 'TRY' else account.currency.upper(),
    } for account in accounts]
    return {
        'karats': KARATS.items(),
        'manual_statuses': [(status.value, status.label) for status in CustomerOrder.MANUAL_STATUSES],
        'order_types': CustomerOrderItem.OrderType.choices,
        'suppliers': Suppliers.objects.filter(store=store, is_deleted=False).order_by('company_name') if store else [],
        'config': {
            'primary': primary, 'currencies': currencies, 'rates': rates, 'symbols': SYMBOLS, 'cashboxes': cashboxes,
            'vatRate': _number(default_vat_rate()), 'canManage': has_menu(request.user, MENU_STORE),
            'canProcure': _can_procure(request.user), 'karats': KARATS,
            'supplyCurrencies': procurement.currencies(store),
        },
    }


@login_required(login_url='login')
@menu_required(MENU_RETAIL, MENU_CUSTOMERS)
def index(request):
    write_log(request, 'Müşteri Siparişleri', 'Müşteri siparişleri görüntülendi.')
    return render(request, 'management/customer_orders/index.html', {
        'title': _('Müşteri Siparişleri'), **_page_context(request)})


@login_required(login_url='login')
@menu_required(MENU_RETAIL, MENU_CUSTOMERS)
@require_GET
def detail_page(request, order_id):
    order = _get(request, order_id)
    return render(request, 'management/customer_orders/detail.html', {
        'title': f"{_('Sipariş')} {order.order_no}", 'order': order, **_page_context(request)})


SORTS = {'1': 'created_at', '2': 'customer__first_name', '4': 'total', '5': 'estimated_delivery', '6': 'status'}


def _supply_label(items, stock):
    """Listenin tedarik sütunu: (kod, metin)."""
    live = [item for item in items if item.status != ItemStatus.CANCELED]
    waiting = [item for item in live if item.status == ItemStatus.WAITING_SUPPLY]
    if not live:
        return 'none', _('İptal Edildi')
    if not waiting:
        return 'ready', _('Hazır')
    if all(_covered(item, stock) for item in waiting):
        return 'stock', _('Stokta Mevcut')
    if any(item.active_supply for item in waiting):
        return 'bound', _('Tedarikçiden bekleniyor')
    return 'waiting', _('Tedarik Bekliyor')


def _delivery_label(items):
    live = [item for item in items if item.status != ItemStatus.CANCELED]
    done = [item for item in live if item.status == ItemStatus.DELIVERED]
    if not live:
        return 'none', _('İptal Edildi')
    if len(done) == len(live):
        if any(item.remainder_canceled for item in live) or len(live) < len(items):
            return 'partial', _('Kalanı İptal')
        return 'done', _('Teslim Edildi')
    if done:
        return 'partial', _('Kısmi') + f' ({len(done)}/{len(live)})'
    if any(item.status == ItemStatus.PARTIALLY_DELIVERED for item in live):
        return 'partial', _('Kısmi Teslim')
    return 'waiting', _('Bekliyor')


def _covered(item, stock):
    row = stock.get(item.product_id)
    if row is None:
        return False
    return (row.stock_gram if item.unit == 'GRAM' else row.stock_pieces) >= item.quantity


def _line(item):
    live = [row for row in item.deliveries.all() if not row.is_reversed]
    return {
        'name': item.name, 'quantity': _number(item.quantity), 'by_gram': item.unit == 'GRAM',
        'unit': item.get_unit_display(), 'karat': item.karat, 'fineness': _number(item.fineness),
        'gram': _number(item.gram), 'right_has': _number(item.right_has), 'status': item.status,
        'status_display': item.get_status_display(), 'delivered': _number(item.delivered_quantity),
        'rest_canceled': item.remainder_canceled,
        # Sipariş edilenden başka stok kartıyla teslim
        'delivered_as': sorted({row.process.product.name for row in live if row.process and row.process.product
                                and row.process.product.name != item.name}),
    }


def _settlement(items):
    """Teslimdeki ağırlık/has farkının sipariş parasındaki etkisi ve teslim fişleri."""
    rows = [row for item in items for row in item.deliveries.all() if not row.is_reversed]
    diff = sum((item.total - item.ordered_total for item in items
                if item.status == ItemStatus.DELIVERED and any(
                    row.price_adjusted for row in item.deliveries.all() if not row.is_reversed)), Decimal('0'))
    return {'amount': str(diff), 'receipts': list(dict.fromkeys(
        row.process.process_no for row in rows if row.process and row.process.process_no))}


@staff_view
@require_GET
def order_list(request):
    params = request.GET
    base = _orders(request.user.store)
    if params.get('customer'):  # müşteri detayındaki Siparişler sekmesi
        try:
            base = base.filter(customer=UUID(params['customer']))
        except ValueError:
            base = base.none()
    stocked = StockSnapshot.objects.filter(store=request.user.store, product=OuterRef('product'))
    waiting = CustomerOrderItem.objects.filter(order=OuterRef('pk'), status=ItemStatus.WAITING_SUPPLY).exclude(
        Q(unit='GRAM') & Exists(stocked.filter(stock_gram__gte=OuterRef('quantity')))).exclude(
        Q(unit='PIECE') & Exists(stocked.filter(stock_pieces__gte=OuterRef('quantity'))))
    base = base.annotate(has_waiting=Exists(waiting))  # stoktan karşılanamayan ürünü var
    opened = Q(status__in=CustomerOrder.OPEN_STATUSES)
    counts = base.aggregate(
        all=Count('pk'), open=Count('pk', filter=opened),
        waiting=Count('pk', filter=opened & Q(has_waiting=True)), ready=Count('pk', filter=Q(status=Status.READY)),
        delivered=Count('pk', filter=Q(status=Status.DELIVERED)),
        canceled=Count('pk', filter=Q(status=Status.CANCELED)),
        overdue=Count('pk', filter=opened & Q(estimated_delivery__lt=timezone.localdate())))
    money = {}
    for row in base.exclude(status=Status.CANCELED).order_by().values('currency').annotate(
            total=Sum('total'), collected=Sum('collected'), transferred=Sum('transferred')):
        money[row['currency']] = str(
            services.money(max(row['total'] - row['collected'] - row['transferred'], Decimal('0'))))

    qs = base
    tab = params.get('tab')
    if tab == 'open':
        qs = qs.filter(opened)
    elif tab == 'delivered':
        qs = qs.filter(status=Status.DELIVERED)
    elif tab == 'canceled':
        qs = qs.filter(status=Status.CANCELED)
    supply = params.get('supply')
    if supply == 'waiting':
        qs = qs.filter(opened, has_waiting=True)
    elif supply == 'in_stock':
        qs = qs.filter(opened, has_waiting=False)
    elif supply == 'ready':
        qs = qs.filter(status=Status.READY)
    kind = params.get('kind')
    if kind in ('retail', 'orders'):
        qs = qs.filter(is_retail=kind == 'retail')
    elif kind == 'overdue':
        qs = qs.filter(opened, estimated_delivery__lt=timezone.localdate())
    total = qs.count()
    for word in (params.get('search[value]') or '').split():
        found = CustomerOrderItem.objects.filter(order=OuterRef('pk'), name__icontains=word)
        qs = qs.filter(Q(order_no__icontains=word) | Q(customer__first_name__icontains=word)
                       | Q(customer__last_name__icontains=word) | Q(customer__phone__icontains=word) | Exists(found))
    sort = SORTS.get(params.get('order[0][column]'), 'created_at')
    prefix = '' if params.get('order[0][dir]') == 'asc' else '-'

    def number(name, default):
        try:
            return max(int(params.get(name, default)), 0)
        except ValueError:
            return default
    start, length = number('start', 0), min(number('length', 25) or 25, 200)
    filtered = qs.count()
    page = list(qs.order_by(f'{prefix}{sort}', '-created_at').prefetch_related(
        Prefetch('items', CustomerOrderItem.objects.order_by('position')), 'items__procurements',
        Prefetch('items__deliveries', CustomerOrderDelivery.objects.select_related('process__product')),
    )[start:start + length])
    stock = {row.product_id: row for row in StockSnapshot.objects.filter(store=request.user.store, product__in={
        item.product_id for order in page for item in order.items.all() if item.product_id})}
    rows = []
    for order in page:
        items = list(order.items.all())
        supply_code, supply_text = _supply_label(items, stock)
        delivery_code, delivery_text = _delivery_label(items)
        rows.append({
            **_summary(order), 'items': [_line(item) for item in items], 'settlement': _settlement(items),
            'supply': {'code': supply_code, 'text': supply_text},
            'delivery': {'code': delivery_code, 'text': delivery_text},
        })
    return JsonResponse({'draw': number('draw', 1), 'recordsTotal': total, 'recordsFiltered': filtered, 'data': rows,
                         'counts': counts, 'receivable': money})


def _sale_price(product, snapshot, has_sale):
    """Önerilen satış fiyatı: euro fiyatı yoksa (sikke, külçe) has fiyatından."""
    if product.sale_price_eur:
        return product.sale_price_eur
    _buy, sale_hs = effective_has_prices(
        product.buy_price_hs, product.sale_price_hs, snapshot and snapshot.use_custom_pricing,
        snapshot and snapshot.custom_buy_price_hs, snapshot and snapshot.custom_sale_price_hs)
    return (sale_hs * has_sale).quantize(Decimal('0.01'))


@staff_view
@require_GET
def product_search(request):
    store = request.user.store
    qs = with_store_settings(_orderable(request.user), store).filter(store_hidden=False).exclude(is_completed=True)
    for word in (request.GET.get('q') or '').split():
        qs = qs.filter(Q(name__icontains=word) | Q(barcode__istartswith=word))
    products = list(qs.select_related('category').order_by('store_order', 'name')[:30])
    stock = {row.product_id: row for row in StockSnapshot.objects.filter(store=store, product__in=products)}
    has_sale = Decimal(compute_store_has_tl(store)[1] or 0)
    rows = []
    for product in products:
        snapshot = stock.get(product.pk)
        by_gram = bool(product.is_scrap or (product.is_gram_bullion and not product.barcode))
        available = (snapshot.stock_gram if by_gram else Decimal(snapshot.stock_pieces)) if snapshot else Decimal('0')
        rows.append({
            'id': str(product.pk), 'text': product.name or '', 'barcode': product.barcode or '',
            'unit': 'GRAM' if by_gram else 'PIECE', 'gram': _number(product.gram or Decimal('0')),
            'fineness': _number(product.product_mileage) if 0 < (product.product_mileage or 0) <= 1000 else None,
            'vat': not product.is_vat_exempt, 'price': str(_sale_price(product, snapshot, has_sale)), 'stock': _number(max(available, Decimal('0'))),
        })
    return JsonResponse({'results': rows})


@staff_view
@require_GET
def basket(request):
    """Kullanıcının perakende sepetindeki satışları sipariş satırı olarak verir; sepete dokunmaz."""
    rows = list(Process.objects.filter(
        store=request.user.store, employee=request.user, process_type='RETAIL', is_status='IN_PROGRESS',
        is_deleted=False).select_related('product').order_by('date'))
    if not rows:
        raise OrderError(_('Sepette ürün yok.'))
    if any(row.transaction_type not in ('SALE', 'ORDER_IN') for row in rows):
        raise OrderError(_('Sepette alış ya da iade satırı var. Siparişe yalnız satış satırları dönüştürülebilir.'))
    if any(row.process_mileage == 'CUSTODY' or not row.product or row.product.is_currency for row in rows):
        raise OrderError(_('Sepette siparişe dönüştürülemeyen satır var (döviz ya da emanet).'))
    stock = {row.product_id: row for row in StockSnapshot.objects.filter(
        store=request.user.store, product__in=[row.product_id for row in rows])}
    items = []
    for row in rows:
        by_gram, snapshot = not row.piece, stock.get(row.product_id)
        quantity = row.gram if by_gram else Decimal(row.piece)
        available = (snapshot.stock_gram if by_gram else snapshot.stock_pieces) if snapshot else 0
        items.append({
            'product': str(row.product_id), 'product_name': row.product.name, 'name': row.product.name,
            'unit': 'GRAM' if by_gram else 'PIECE', 'quantity': _number(quantity),
            'gram': None if by_gram else _number(row.product.gram or None), 'karat': row.karat if row.karat in KARATS else '',
            'order_type': 'GRAM' if by_gram else 'JEWELRY', 'unit_price': str(row.unit_price),
            'vat': bool(row.vat_amount), 'status': 'READY' if available >= quantity else 'WAITING_SUPPLY',
        })
    return JsonResponse({'result': True, 'rows': [str(row.pk) for row in rows], 'items': items})


def _supply(item, can_procure):
    row = item.active_supply
    if row is None:
        return None
    data = {'status': row.status, 'status_display': row.get_status_display(), 'quantity': _number(row.quantity),
            'supplier': str(row.supplier_id or ''), 'supplier_name': row.supplier.company_name if row.supplier else ''}
    if can_procure:
        data.update({
            'amount': _number(row.amount), 'currency': row.currency, 'note': row.note,
            'product': str(row.product_id or ''), 'product_name': row.product.name if row.product else '',
            'process_no': row.process.process_no if row.process else ''})
    return data


def _deliveries(item):
    return [{
        'quantity': _number(row.quantity), 'amount': str(row.amount), 'is_final': row.is_final,
        'process_no': row.process.process_no if row.process else '',
        'product': row.process.product.name if row.process and row.process.product else '',
        'reversed': row.is_reversed, 'user': _person(row.delivered_by), 'at': _local(row.created_at),
        'fineness': _number(row.fineness), 'metal_has': _number(row.metal_has), 'has_diff': _number(row.has_diff),
        'has_rate': _number(row.has_rate), 'metal_diff': str(row.metal_diff_amount or 0),
        'labor_diff': str(row.labor_diff_amount or 0), 'price_adjusted': row.price_adjusted,
    } for row in item.deliveries.all()]


def _estimate(order, item):
    """Teslim edilmemiş ama tedarikçiden alınmış ürünün beklenen kârı (ana para birimi, KDV hariç)."""
    supply = item.active_supply
    if not item.is_open or supply is None or supply.status != 'RECEIVED' or not supply.process:
        return None
    cost = services.money((supply.process.amount or 0) / supply.quantity * item.quantity)
    revenue = services.money((item.total - item.vat_amount) * order.fx_rate)
    return _figures(revenue, cost, estimated=True)


def _figures(revenue, cost, estimated=False):
    gross = revenue - cost
    return {'known': True, 'estimated': estimated, 'revenue': str(revenue), 'cost': str(cost), 'gross': str(gross),
            'margin': str((gross / revenue * 100).quantize(Decimal('0.01'))) if revenue > 0 else None}


def _order_profit(items):
    """Siparişin geneli: gerçekleşen ve beklenen kâr ayrı toplanır; maliyeti bilinmeyen ürün sayılmaz, bildirilir."""
    result = {}
    for key, estimated in (('done', False), ('expected', True)):
        rows = [row['profit'] for row in items if row['profit'] and row['profit']['known']
                and row['profit']['estimated'] == estimated]
        if rows:
            result[key] = _figures(*(sum((Decimal(row[name]) for row in rows), Decimal('0')) for name in ('revenue', 'cost')),
                                   estimated=estimated)
    if not result:
        return None
    result['missing'] = sum(1 for row in items if row['status'] != ItemStatus.CANCELED
                            and not (row['profit'] and row['profit']['known']))
    return result


def _profit(order, item, can_manage):
    """Teslim edilen kısmın satış kaydındaki kârı (ana para birimi, KDV hariç); yalnız Mağaza Yönetimi görür."""
    if not can_manage:
        return None
    sales = [(row, row.process) for row in item.deliveries.all() if not row.is_reversed and row.process]
    if not sales:
        return _estimate(order, item)
    if any(sale.cost_amount_eur is None or sale.cost_amount_eur <= 0 for _row, sale in sales):
        return {'known': False, 'estimated': False}
    cost = sum((sale.cost_amount_eur for _row, sale in sales), Decimal('0'))
    gross = sum((sale.gross_profit or 0 for _row, sale in sales), Decimal('0'))
    return _figures(cost + gross, cost)


@staff_view
@require_GET
def detail(request, order_id):
    order = _get(request, order_id)
    can_procure, can_manage = _can_procure(request.user), has_menu(request.user, MENU_STORE)
    rest = services.remainder(order)
    buy, sale = services.has_rates(order)
    items = [{
        'id': str(item.pk), 'name': item.name, 'description': item.description, 'order_type': item.order_type,
        'order_type_display': item.get_order_type_display(), 'unit': item.unit, 'unit_display': item.get_unit_display(),
        'quantity': _number(item.quantity), 'gram': _number(item.gram), 'karat': item.karat,
        'unit_price': str(item.unit_price), 'vat': item.vat_rate > 0, 'vat_amount': str(item.vat_amount),
        'total': str(item.total), 'status': item.status, 'status_display': item.get_status_display(),
        'delivered': _number(item.delivered_quantity), 'open': _number(item.open_quantity),
        'product': str(item.product_id) if item.product_id else '',
        'product_name': item.product.name if item.product else '', 'ordered_total': str(item.ordered_total),
        'rest_canceled': item.remainder_canceled, 'deliveries': _deliveries(item), 'profit': _profit(order, item, can_manage),
        'supplier': str(item.supplier_id) if item.supplier_id else '',
        'supplier_name': item.supplier.company_name if item.supplier else '',
        'fineness': _number(item.fineness), 'labor_per_gram': str(item.labor_per_gram), 'right_has': _number(item.right_has),
        'delivered_has': _number(sum((d.metal_has or 0 for d in item.deliveries.all() if not d.is_reversed), Decimal('0'))),
        'image': item.image.url if item.image else '', 'supply': _supply(item, can_procure),
    } for item in order.items.select_related('product', 'supplier').prefetch_related(Prefetch(
        'deliveries', CustomerOrderDelivery.objects.select_related('process__product', 'delivered_by')), Prefetch(
        'procurements', CustomerOrderProcurement.objects.select_related('supplier', 'product', 'process')))]
    payments = [{
        'id': str(row.pk), 'kind': row.kind, 'kind_display': _('Kapora') if row.is_deposit else row.get_kind_display(),
        'amount': str(row.amount), 'currency': row.currency, 'amount_order': str(row.amount_order),
        'cashbox': row.cashbox.name if row.cashbox else '', 'at': _local(row.created_at),
        'user': _person(row.created_by), 'is_counter': row.parent_id is not None, 'reversed': row.reversed,
    } for row in order.payments.select_related('cashbox', 'created_by').annotate(
        reversed=Exists(CustomerOrderPayment.objects.filter(parent=OuterRef('pk'))))]
    events = [{
        'action': row.get_action_display(), 'status': row.get_status_display(), 'detail': row.detail,
        'user': _person(row.user), 'at': _local(row.created_at),
    } for row in order.events.select_related('user')]
    return JsonResponse({'result': True, 'order': {
        **_summary(order), 'notes': order.notes, 'fx_rate': _number(order.fx_rate),
        'created_by': _person(order.created_by), 'items': items, 'payments': payments, 'events': events,
        'delivered': any(not row['reversed'] for item in items for row in item['deliveries']), 'track_url': _track_url(request, order), 'whatsapp': _whatsapp_url(request, order),
        'items_locked': any(item['deliveries'] for item in items), 'has_rates': {'buy': str(buy), 'sale': str(sale)},
        'profit': _order_profit(items), 'manual': order.status in CustomerOrder.MANUAL_STATUSES,
        'remainder': {'amount': str(rest['amount']), 'credit': str(rest['credit'])} if rest else None,
    }})


# ---------------------------------------------------------------- işlemler

@staff_view
@require_POST
def save(request):
    data, store, audit = _payload(request), request.user.store, extract_audit_context(request)
    customer = Customers.objects.filter(pk=_uuid(data.get('customer')), store=store, is_deleted=False).first() \
        if data.get('customer') else None
    if customer is None:
        raise OrderError(_('Lütfen bir müşteri seçin.'))
    known = {}
    if data.get('id'):
        known = {str(item.product_id): item.product for item in CustomerOrderItem.objects.filter(
            order=_uuid(data['id']), order__store=store, product__isnull=False).select_related('product')}
    lines = [_item_input(request.user, row, known) for row in _list(data, 'items')]
    common = {'store': store, 'customer': customer, 'lines': lines, 'audit': audit,
              'notes': str(data.get('notes') or '')[:2000], 'estimated_delivery': _date(data.get('estimated_delivery'))}
    if data.get('id'):
        order = services.update_order(order_id=_uuid(data['id']), **common)
        write_log(request, 'Müşteri Siparişi', f'{order.order_no} güncellendi.')
        return _ok(order, _('Sipariş güncellendi.'), items=_item_ids(order))
    order, created = services.create_order(
        currency=str(data.get('currency') or ''), deposit=_money(store, data.get('deposit')), request_key=_key(data),
        basket=[_uuid(row) for row in (data.get('basket') or [])[:MAX_LINES]], **common)
    if created:
        write_log(request, 'Müşteri Siparişi', f'{order.order_no} oluşturuldu.')
    return _ok(order, _('Sipariş kaydedildi.'), items=_item_ids(order))


def _item_ids(order):
    return [str(pk) for pk in order.items.exclude(status=ItemStatus.CANCELED).order_by('position').values_list('pk', flat=True)]


def _context(request, order_id):
    return _payload(request), {
        'order_id': order_id, 'store': request.user.store, 'audit': extract_audit_context(request)}


@staff_view
@require_POST
def change_status(request, order_id):
    data, common = _context(request, order_id)
    note = str(data.get('note') or '').strip()[:500]
    return _ok(services.set_status(status=data.get('status'), note=note, **common), _('Durum güncellendi.'))


@staff_view
@require_POST
def item_ready(request, order_id):
    data, common = _context(request, order_id)
    order = services.set_item_ready(item_id=_uuid(data.get('item')), ready=bool(data.get('ready')), **common)
    return _ok(order, _('Durum güncellendi.'))


@staff_view
@require_POST
def procure(request, order_id):
    data, common = _context(request, order_id)
    if not _can_procure(request.user):
        return _fail(_('Bu işlem için yetkiniz yok.'), 403)
    order = procurement.procure(
        item_id=_uuid(data.get('item')), supplier=_supplier(request.user, data.get('supplier')),
        product=_product(request.user, data.get('product')), quantity=_decimal(data.get('quantity')) or Decimal('0'),
        amount=_decimal(data.get('amount')) or Decimal('0'), currency=str(data.get('currency') or ''),
        note=str(data.get('note') or ''), receive=bool(data.get('receive')), request_key=_key(data), **common)
    write_log(request, 'Müşteri Siparişi', f'{order.order_no} için tedarikçi kaydı yapıldı.')
    return _ok(order, _('Ürün teslim alındı, tedarikçi carisine yazıldı.') if data.get('receive')
               else _('Ürün tedarikçiye bağlandı.'))


@staff_view
@require_POST
def cancel_procurement(request, order_id):
    data, common = _context(request, order_id)
    order = procurement.cancel_procurement(item_id=_uuid(data.get('item')), **common)
    write_log(request, 'Müşteri Siparişi', f'{order.order_no} tedarikçi kaydı iptal edildi.')
    return _ok(order, _('Tedarikçi kaydı iptal edildi.'))


@staff_view
@require_POST
def item_image(request, order_id):
    """Resim yükler ya da kaldırır (multipart: item, image)."""
    upload = request.FILES.get('image')
    if upload is None and not request.POST.get('remove'):
        raise OrderError(_('Lütfen bir resim seçin.'))
    if upload and upload.size > IMAGE_MAX_MB * 1024 * 1024:
        raise OrderError(_('Resim en fazla %(size)s MB olabilir.') % {'size': IMAGE_MAX_MB})
    order = services.set_item_image(
        order_id=order_id, store=request.user.store, item_id=_uuid(request.POST.get('item')),
        image=clean_image_upload(upload), audit=extract_audit_context(request))
    return _ok(order, _('Resim kaydedildi.') if upload else _('Resim kaldırıldı.'))


def _required_money(store, data):
    cash = _money(store, data)
    if cash is None:
        raise OrderError(_('Tutar sıfırdan büyük olmalıdır.'))
    return cash


@staff_view
@require_POST
def collect(request, order_id):
    data, common = _context(request, order_id)
    order = services.collect(cash=_required_money(common['store'], data), request_key=_key(data), **common)
    write_log(request, 'Müşteri Siparişi', f'{order.order_no} için tahsilat alındı.')
    return _ok(order, _('Tahsilat kaydedildi.'))


@staff_view
@require_POST
def deliver(request, order_id):
    data, common = _context(request, order_id)
    lines = [DeliveryLine(
        item_id=str(_uuid(row.get('item'))), quantity=_decimal(row.get('quantity')) or Decimal('0'),
        is_final=bool(row.get('final')), adjust_price=bool(row.get('adjust_price')),
        settle_has=bool(row.get('settle_has')), fineness=_decimal(row.get('fineness')),
        product=_product(request.user, row.get('product'))) for row in _list(data, 'items')]
    order = services.deliver(
        lines=lines, cash=_money(common['store'], data.get('payment')), to_ledger=bool(data.get('to_ledger')),
        request_key=_key(data), **common)
    write_log(request, 'Müşteri Siparişi', f'{order.order_no} teslim edildi.')
    return _ok(order, _('Teslim kaydedildi.'))


@staff_view
@require_POST
def transfer(request, order_id):
    data, common = _context(request, order_id)
    order = services.transfer_remaining(request_key=_key(data), **common)
    write_log(request, 'Müşteri Siparişi', f'{order.order_no} kalan tutarı cariye aktarıldı.')
    return _ok(order, _('Kalan tutar müşteri carisine aktarıldı.'))


@staff_view
@require_POST
def refund(request, order_id):
    data, common = _context(request, order_id)
    order = services.refund(cash=_required_money(common['store'], data), request_key=_key(data), **common)
    write_log(request, 'Müşteri Siparişi', f'{order.order_no} için müşteriye iade yapıldı.')
    return _ok(order, _('İade kaydedildi.'))


@staff_view
@require_POST
def reverse_payment(request, order_id):
    data, common = _context(request, order_id)
    order = services.reverse_payment(payment_id=_uuid(data.get('payment')), **common)
    write_log(request, 'Müşteri Siparişi', f'{order.order_no} para hareketi iptal edildi.')
    return _ok(order, _('Hareket iptal edildi.'))


def _with_pending(message, pending):
    if pending:
        message += ' ' + _('Müşteri carisindeki iptal kaydı yönetici onayı bekliyor.')
    return message


@staff_view
@require_POST
def cancel_item(request, order_id):
    data, common = _context(request, order_id)
    order, pending = services.cancel_item(item_id=_uuid(data.get('item')), **common)
    write_log(request, 'Müşteri Siparişi', f'{order.order_no} içinden ürün iptal edildi.')
    return _ok(order, _with_pending(_('Ürün iptal edildi.'), pending))


@staff_view
@require_POST
def cancel(request, order_id):
    data, common = _context(request, order_id)
    refund_payments = data.get('refund')
    order, pending = services.cancel_order(
        refund_payments=None if refund_payments is None else bool(refund_payments), **common)
    write_log(request, 'Müşteri Siparişi', f'{order.order_no} iptal edildi.')
    return _ok(order, _with_pending(_('Sipariş iptal edildi.'), pending))


@staff_view
@require_POST
def cancel_remainder(request, order_id):
    _data, common = _context(request, order_id)
    order, pending = services.cancel_remainder(**common)
    write_log(request, 'Müşteri Siparişi', f'{order.order_no} siparişinin kalanı iptal edildi.')
    return _ok(order, _with_pending(_('Siparişin kalanı iptal edildi.'), pending))


# ---------------------------------------------------------------- fiş ve takip

def _store_meta(store):
    company = getattr(store, 'company', None)
    return {'company_title': getattr(company, 'title', None), 'branch_title': store.title,
            'phone': getattr(store, 'phone', None), 'address': getattr(store, 'address', None)}


@xframe_options_sameorigin
@login_required(login_url='login')
@menu_required(MENU_RETAIL, MENU_CUSTOMERS)
@require_GET
def receipt(request, order_id):
    order = _get(request, order_id)
    items = list(order.items.prefetch_related(
        Prefetch('deliveries', CustomerOrderDelivery.objects.select_related('process'))))
    with translation.override(store_language(order)):
        return render(request, 'management/customer_orders/order_thermal.html', {
            'order': order, 'items': items, 'diff': Decimal(_settlement(items)['amount']), 'store_meta': _store_meta(order.store),
            'symbol': SYMBOLS.get(order.currency, order.currency), 'created_at': _local(order.created_at),
            'created_by': _person(order.created_by), 'vat_total': sum((i.vat_amount for i in items), 0),
            'track_url': _track_url(request, order), 'paper': '58' if request.GET.get('paper') == '58' else '80',
            'auto_print': request.GET.get('print') == '1',
        })


STEPS = (Status.CREATED, Status.PREPARING, Status.READY, Status.DELIVERED)


@require_GET
def public_track(request, token):
    """Müşterinin takip sayfası: fiyat, tahsilat, telefon ve iç not gösterilmez."""
    order = get_object_or_404(CustomerOrder.objects.select_related('store', 'customer'), public_token=token)
    with translation.override(store_language(order)):
        reached = STEPS.index(order.status) if order.status in STEPS else 2
        response = render(request, 'management/customer_orders/public_track.html', {
            'order': order,
            'greeting': _('Merhaba %(name)s, siparişinizin güncel durumu:') % {'name': order.customer.first_name},
            'items': [i for i in order.items.all() if i.status != ItemStatus.CANCELED or order.status == Status.CANCELED],
            'store_meta': _store_meta(order.store), 'created_at': _local(order.created_at),
            'updated_at': _local(order.updated_at),
            'canceled': order.status == Status.CANCELED,
            'steps': [{'label': step.label, 'done': position <= reached, 'current': position == reached}
                      for position, step in enumerate(STEPS)],
        })
    response['X-Robots-Tag'] = 'noindex, nofollow'
    response['Referrer-Policy'] = 'no-referrer'
    return response
