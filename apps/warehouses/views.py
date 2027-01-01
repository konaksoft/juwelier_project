"""Depo ve gişe ekranları. Yönetici bütün depoları, personel yalnız atandığı depoları görür."""
import json
from datetime import datetime, timedelta
from functools import wraps
from decimal import Decimal

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.http import require_GET, require_POST

from apps.activity_logs.views import write_log
from apps.products.models import Products
from apps.stock_management.models import StockLedger
from apps.warehouses import scope, stock, transfers
from apps.warehouses.models import Warehouse, WarehouseTransfer

ZERO = Decimal('0')
LISTED = 60


def _page(view):
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if not scope.can_open(request.user):
            raise PermissionDenied
        return view(request, *args, **kwargs)
    return login_required(wrapped)


def _save(view):
    """Kaydeden uçlar: hata metni 400 ile, başarı {'result': True} ile döner."""
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        try:
            with transaction.atomic():
                extra = view(request, *args, **kwargs)
        except ValidationError as error:
            return JsonResponse({'result': False, 'error_msg': ' '.join(error.messages)}, status=400)
        return JsonResponse({'result': True, **(extra or {})})
    return _page(require_POST(wrapped))


def _manager_only(request):
    if not scope.is_manager(request.user):
        raise PermissionDenied


def _own(request, warehouse_id):
    """Kullanıcının çalışabildiği açık depo; değilse 404."""
    return get_object_or_404(Warehouse, pk__in=[w.pk for w in scope.usable(request.user, request.user.store)
                                                if w.pk == warehouse_id])


def _transfer(request, transfer_id):
    return get_object_or_404(WarehouseTransfer.objects.select_related('store', 'source', 'target', 'reversal'),
                             pk=transfer_id, store=request.user.store_id)


def _stock_rows(store, warehouse):
    held = stock.quantities(store, warehouse)
    products = Products.objects.filter(pk__in=held, is_deleted=False).select_related('category').order_by('name')
    rows = []
    for product in products:
        gram, pieces = held[product.pk]
        metal = product.material_type not in ('DIAMOND', 'WATCH')
        rows.append({'product': product, 'gram': gram, 'pieces': pieces, 'scrap': product.is_scrap,
                     'has': gram * Decimal(product.product_mileage or 0) / 1000 if metal else ZERO})
    return rows


def _cash_rows(store, warehouse, money):
    accounts = transfers.cash_accounts(store).filter(warehouse=None if warehouse.is_main else warehouse)
    return [{'account': a, 'balances': [(c, v) for c, v in money.get(a.pk, {}).items() if v or c != 'FX']}
            for a in accounts.order_by('name')]


def _visible_transfers(user, store):
    rows = (WarehouseTransfer.objects.filter(store=store)
            .select_related('store', 'source', 'target', 'created_by', 'decided_by', 'reversal')
            .prefetch_related('items__product', 'items__source_account', 'items__target_account'))
    if not scope.is_manager(user):
        mine = [w.pk for w in scope.usable(user, store)]
        rows = rows.filter(Q(source__in=mine) | Q(target__in=mine))
    return rows


def _with_rights(user, rows):
    rows = list(rows)
    for row in rows:
        row.can_accept = transfers.may_decide(user, row)
        row.can_cancel = transfers.may_cancel(user, row)
        row.can_reverse = transfers.may_reverse(user, row)
    return rows


@_page
@require_GET
def index(request):
    store, user = request.user.store, request.user
    mine = scope.usable(user, store)
    money = transfers.balances(store) if mine else {}
    cards = []
    for warehouse in mine:
        rows = _stock_rows(store, warehouse)
        cards.append({'warehouse': warehouse, 'kinds': len(rows), 'pieces': sum(r['pieces'] for r in rows),
                      'gram': sum((r['gram'] for r in rows), ZERO), 'has': sum((r['has'] for r in rows), ZERO),
                      'scrap': sum((r['gram'] for r in rows if r['scrap']), ZERO),
                      'cash': _cash_rows(store, warehouse, money),
                      'staff': [s.user for s in warehouse.staff.select_related('user')]})
    listed = _visible_transfers(user, store)
    return render(request, 'management/warehouses/index.html', {
        'cards': cards, 'warehouses': scope.warehouses(store), 'manager': scope.is_manager(user),
        'current': scope.current(request), 'kinds': [k for k in Warehouse.Kind.choices if k[0] != Warehouse.Kind.MAIN],
        'pending': _with_rights(user, listed.filter(status__in=WarehouseTransfer.PENDING)),
        'transfers': _with_rights(user, listed.exclude(status__in=WarehouseTransfer.PENDING)[:LISTED]),
        'mine': [str(w.pk) for w in mine],
        'accounts': _account_list(store, money, {w.pk for w in mine}),
    })


def _account_list(store, money, mine):
    """Geçiş penceresindeki kasalar. Bakiye yalnız kullanıcının kendi depolarında görünür."""
    main = Warehouse.objects.filter(store=store, is_main=True).values_list('pk', flat=True).first()
    return [{'id': str(a.pk), 'name': a.name, 'currency': a.currency, 'warehouse': str(a.warehouse_id or main),
             'balances': {c: str(v) for c, v in money.get(a.pk, {}).items()} if (a.warehouse_id or main) in mine else {}}
            for a in transfers.cash_accounts(store).order_by('name')]


def _day(request):
    try:
        return datetime.strptime(request.GET.get('day', ''), '%Y-%m-%d').date()
    except ValueError:
        return timezone.localdate()


@_page
@require_GET
def detail(request, warehouse_id):
    warehouse, store, day = _own(request, warehouse_id), request.user.store, _day(request)
    rows, money = _stock_rows(store, warehouse), transfers.balances(store)
    from apps.stores.branches import staff_of
    return render(request, 'management/warehouses/detail.html', {
        'warehouse': warehouse, 'current': scope.current(request), 'rows': rows, 'day': day, 'today': timezone.localdate(),
        'moves': _moves(store, warehouse, day), 'cash': _cash_day(store, warehouse, money, day),
        'manager': scope.is_manager(request.user), 'kinds': [k for k in Warehouse.Kind.choices if k[0] != 'MAIN'],
        'total_gram': sum((r['gram'] for r in rows), ZERO), 'total_has': sum((r['has'] for r in rows), ZERO),
        'total_pieces': sum(r['pieces'] for r in rows), 'staff': [s.user for s in warehouse.staff.select_related('user')],
        'people': staff_of(store).order_by('first_name', 'last_name') if scope.is_manager(request.user) else [],
        'has_own_cash': transfers.cash_accounts(store).filter(warehouse=warehouse).exists(),
    })


def _bounds(day):
    start = timezone.make_aware(datetime.combine(day, datetime.min.time()))
    return start, timezone.make_aware(datetime.combine(day + timedelta(days=1), datetime.min.time()))


def _moves(store, warehouse, day):
    """Günün stok hareketleri: defter satırları ve tamamlanan geçişler, yeniden eskiye."""
    start, end = _bounds(day)
    rows = []
    ledger = (StockLedger.objects.filter(store=store, created_on__gte=start, created_on__lt=end,
                                         warehouse=None if warehouse.is_main else warehouse, product__is_currency=False)
              .exclude(reason__in=stock.CUSTODY).select_related('product', 'created_by'))
    for entry in ledger:
        rows.append({'time': entry.created_on, 'incoming': entry.direction == 'IN', 'text': entry.get_reason_display(),
                     'product': entry.product, 'gram': entry.quantity_gram, 'pieces': entry.quantity_pieces,
                     'user': entry.created_by})
    done = WarehouseTransfer.objects.filter(
        store=store, status=WarehouseTransfer.Status.DONE, decided_on__gte=start, decided_on__lt=end).filter(
        Q(source=warehouse) | Q(target=warehouse)).select_related('source', 'target', 'decided_by').prefetch_related(
        'items__product')
    for transfer in done:
        incoming = transfer.target_id == warehouse.pk
        other = transfer.source if incoming else transfer.target
        for item in transfer.items.all():
            if item.product_id:
                rows.append({'time': transfer.decided_on, 'incoming': incoming, 'text': f'{transfer.label} · {other.name}',
                             'product': item.product, 'gram': item.gram, 'pieces': item.pieces, 'user': transfer.decided_by})
    return sorted(rows, key=lambda r: r['time'], reverse=True)


def _cash_day(store, warehouse, money, day):
    """Kasaların günü: giren, çıkan ve şu anki bakiye. Döviz kasasında yalnız bakiyeler gösterilir."""
    from apps.banking.bank_views import get_bank_balance_qs
    since = {a.pk: (a.total_in or ZERO, a.total_out or ZERO) for a in get_bank_balance_qs(store, since=day)}
    later = {a.pk: (a.total_in or ZERO, a.total_out or ZERO)
             for a in get_bank_balance_qs(store, since=day + timedelta(days=1))}
    rows = _cash_rows(store, warehouse, money)
    for row in rows:
        key, currency = row['account'].pk, row['account'].currency
        if currency != 'FX':
            (total_in, total_out), after = since.get(key, (ZERO, ZERO)), later.get(key, (ZERO, ZERO))
            row['incoming'], row['outgoing'] = total_in - after[0], total_out - after[1]
            row['closing'] = money.get(key, {}).get(currency, ZERO) - after[0] + after[1]
            row['opening'] = row['closing'] - row['incoming'] + row['outgoing']
    return rows


@_page
@require_GET
def products(request):
    """Geçiş penceresindeki ürün arama: çıkan depoda bulunan ürünler."""
    store = request.user.store
    warehouse = get_object_or_404(Warehouse, pk=request.GET.get('warehouse'), store=store, is_active=True)
    found = Products.objects.filter(is_deleted=False, stock_snapshots__store=store, is_currency=False)
    for word in (request.GET.get('q') or '').split()[:5]:
        found = found.filter(Q(name__icontains=word) | Q(barcode__icontains=word) | Q(category__name__icontains=word))
    held = stock.quantities(store, warehouse, list(found.values_list('pk', flat=True)))
    rows = Products.objects.filter(pk__in=held).select_related('category').order_by('name')[:30]
    return JsonResponse({'result': True, 'products': [{
        'id': str(p.pk), 'name': p.name, 'barcode': p.barcode or '', 'category': p.category.name if p.category else '',
        'gram': f'{held[p.pk][0]:.2f}', 'pieces': held[p.pk][1], 'text': stock.amount_text(*held[p.pk])} for p in rows]})


@_save
def save(request, warehouse_id=None):
    _manager_only(request)
    warehouse = _own(request, warehouse_id) if warehouse_id else None
    saved = transfers.save_warehouse(request.user.store, request.POST, warehouse)
    if 'has_staff' in request.POST:
        transfers.set_staff(saved, request.POST.getlist('staff'))
    write_log(request, _('Depo kaydedildi'), saved.name)


@_save
def close(request, warehouse_id):
    _manager_only(request)
    warehouse = _own(request, warehouse_id)
    transfers.close_warehouse(warehouse, request.user)
    write_log(request, _('Depo kapatıldı'), warehouse.name)


@_save
def transfer_create(request):
    store = request.user.store
    places = {str(w.pk): w for w in scope.warehouses(store)}
    source, target = places.get(request.POST.get('source')), places.get(request.POST.get('target'))
    if source is None or target is None:
        raise ValidationError(_('İki farklı depo seçin.'))
    try:
        lines = json.loads(request.POST.get('lines') or '{}')
        goods, cash = [[row for row in lines.get(key) or [] if isinstance(row, dict)] for key in ('products', 'cash')]
    except (AttributeError, TypeError, ValueError):
        raise ValidationError(_('Geçersiz istek.'))
    transfer = transfers.create(request.user, source, target, goods, cash, request.POST.get('note'))
    write_log(request, _('Depo geçişi'), f'{transfer.label}: {source.name} -> {target.name}')


@_save
def transfer_accept(request, transfer_id):
    transfers.accept(_transfer(request, transfer_id), request.user)


@_save
def transfer_close(request, transfer_id):
    transfers.close(_transfer(request, transfer_id), request.user, request.POST.get('note'))


@_save
def transfer_reverse(request, transfer_id):
    transfer = _transfer(request, transfer_id)
    transfers.reverse(transfer, request.user)
    write_log(request, _('Depo geçişi geri alındı'), transfer.label)


@_page
@require_GET
def transfer_print(request, transfer_id):
    row = get_object_or_404(_visible_transfers(request.user, request.user.store), pk=transfer_id)
    return render(request, 'management/warehouses/print.html', {'transfer': row, 'store': request.user.store})


@login_required
@require_POST
def choose(request):
    """Çalışılan depoyu değiştirir."""
    warehouse = next((w for w in scope.usable(request.user, request.user.store)
                      if str(w.pk) == request.POST.get('warehouse')), None)
    if warehouse is None:
        return JsonResponse({'result': False, 'error_msg': _('Bu depo için yetkiniz yok.')}, status=403)
    return scope.choose(JsonResponse({'result': True}), request.user, warehouse)
