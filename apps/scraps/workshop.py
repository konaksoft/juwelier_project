"""Hurdayı atölyeye gönderme, dönüş ve fire.

Gönderilen gram havuzdan çıkar ama mağazanın varlığı olarak kalır (`at_workshop`). Dönen metal kendi ayarının
havuzuna girer. Fiş kapanınca eksik has fire olur; gönderilen malın alış maliyeti dönen metale aktarılır.
Ölçü hastır: eritilen metalin gramı değişir, içindeki saf altın değişmez.
"""
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.utils.translation import gettext as _
from django.views.decorators.http import require_GET, require_POST

from apps.activity_logs.views import write_log
from apps.definitions.categories.models import Categories
from apps.products.models import Products
from apps.roles.decorators import MENU_SCRAPS, menu_required
from apps.scraps.models import Scraps, WorkshopBatch, WorkshopBatchItem, WorkshopBatchReturn
from apps.stock_management.models import StockLedger, StockSnapshot
from apps.stock_management.services.stock_service import InsufficientStockError, StockService
from apps.stores.models import Stores
from apps.workshops.models import Workshops

ZERO, GRAM, TOLERANCE = Decimal('0'), Decimal('0.001'), Decimal('0.001')
SENT, BACK = 'scrap_workshop', 'scrap_workshop_return'
Status = WorkshopBatch.Status
KARATS = {333: 8, 416: 10, 417: 10, 585: 14, 750: 18, 875: 21, 916: 22, 995: 24, 999: 24, 1000: 24}


def number(raw, label, limit, places=GRAM, zero=False):
    text = (raw or '').strip().replace(' ', '').replace(',', '.')
    if not text and zero:
        return ZERO
    try:
        value = Decimal(text)
    except InvalidOperation:
        raise ValidationError(_('%(field)s bir sayı olmalı.') % {'field': label})
    if not value.is_finite() or value < 0 or (value == 0 and not zero) or value > limit:
        raise ValidationError(_('%(field)s geçersiz.') % {'field': label})
    return value.quantize(places, rounding=ROUND_HALF_UP)


def figures(batch, until=None):
    """Fişin gönderilen, dönen ve kalan miktarı. Önceden çekilmiş satırları kullanır."""
    items, backs = list(batch.items.all()), [
        row for row in batch.returns.all() if row.undone_on is None and (until is None or row.created_on < until)]
    sent = {'gram': sum((row.gram for row in items), ZERO), 'has': sum((row.has for row in items), ZERO),
            'cost': sum((row.gram * row.cost_eur for row in items), ZERO)}
    back = {'gram': sum((row.gram for row in backs), ZERO), 'has': sum((row.has for row in backs), ZERO),
            'cost': sum((row.gram * row.cost_eur for row in backs), ZERO)}
    return {'sent': sent, 'back': back, 'open_has': max(sent['has'] - back['has'], ZERO),
            'open_cost': max(sent['cost'] - back['cost'], ZERO), 'difference': back['has'] - sent['has'],
            'count': len(backs)}


def at_workshop(store, until=None):
    """Açık fişlerin atölyede kalan hası ve maliyeti; `until` verilirse o andaki durum."""
    rows = WorkshopBatch.objects.filter(store=store).prefetch_related('items', 'returns')
    if until:
        rows = rows.filter(created_on__lt=until).filter(Q(closed_on__isnull=True) | Q(closed_on__gte=until))
    else:
        rows = rows.filter(status__in=WorkshopBatch.ACTIVE)
    for batch in rows:
        line = figures(batch, until)
        if line['open_has']:
            yield {'batch': batch, 'material': batch.material, 'has': line['open_has'], 'cost': line['open_cost']}


def pools(store, material='GOLD'):
    """Gönderilebilecek hurda havuzları."""
    return StockSnapshot.objects.filter(
        store=store, stock_gram__gt=0, product__is_scrap=True, product__is_deleted=False,
        product__material_type=material, product__store=store).select_related('product').order_by('product__name')


def _pool_for(request, material, mileage, name):
    """Dönen metalin havuzu: seçilen ad, yoksa milyemin ayarı."""
    from apps.scraps.views import extract_scrap_karat_label, find_scrap_pool_by_selected_karat
    store = request.user.store
    if not name:
        karat = KARATS.get(int(mileage)) if material == 'GOLD' else None
        name = f'{karat} Ayar' if karat else f'{int(mileage)} Milyem'
    name = extract_scrap_karat_label(name, None, material)[:100]
    # Adında "Hurda" geçen birden çok kategori olabilir; var olan havuz hangisindeyse metal oraya döner.
    categories = list(Categories.objects.filter(name__icontains='Hurda').order_by('name', 'pk'))
    product = next((pool for pool in (
        find_scrap_pool_by_selected_karat(store, category, scrap_name=name, material_type=material)
        for category in categories) if pool), None)
    if product is None:
        category = categories[0] if categories else Categories.objects.create(name='Hurda')
        price = (mileage / 1000).quantize(GRAM)
        product = Products.objects.create(
            store=store, category=category, name=name, gram=ZERO, product_mileage=mileage, buy_price_hs=price,
            sale_price_hs=price, is_scrap=True, is_gram_bullion=True, is_active=True, material_type=material)
    return product


def _enter(request, product, gram, mileage, cost_eur, ref_type, ref_id, note, reason=StockLedger.Reason.CONVERSION_IN,
           cost_hs=None):
    from apps.scraps.views import update_scrap_pool_weighted_mileage
    store = request.user.store
    row, _created = Scraps.objects.get_or_create(product=product, store=store, defaults={'created_by': request.user})
    if row.is_deleted or not row.is_active:
        row.is_deleted, row.is_active = False, True
        row.save(update_fields=['is_deleted', 'is_active'])
    if not product.is_active:
        Products.objects.filter(pk=product.pk).update(is_active=True)
    update_scrap_pool_weighted_mileage(product, store, gram, mileage)
    StockService.record_entry(
        product=product, store=store, quantity_gram=gram, reason=reason, ref_type=ref_type, ref_id=str(ref_id),
        unit_cost_hs=mileage / 1000 if cost_hs is None else cost_hs, unit_cost_eur=cost_eur, user=request.user, notes=note)


def _take_back(request, row, note):
    """Dönüş girişini geri alır; havuzun milyemi ve maliyeti o girişten önceki ortalamaya döner."""
    store = request.user.store
    snapshot = StockSnapshot.objects.select_for_update().filter(product=row.product, store=store).first()
    gram, has, eur = ((snapshot.stock_gram, snapshot.weighted_avg_cost_hs, snapshot.weighted_avg_cost_eur)
                      if snapshot else (ZERO, ZERO, ZERO))
    StockService.record_exit(
        product=row.product, store=store, quantity_gram=row.gram, reason=StockLedger.Reason.CONVERSION_OUT,
        ref_type=f'{BACK}_cancel', ref_id=str(row.pk), unit_cost_hs=row.mileage / 1000, unit_cost_eur=row.cost_eur,
        user=request.user, notes=note)
    left = gram - row.gram
    if left <= 0:
        return
    has = ((gram * has - row.gram * row.mileage / 1000) / left).quantize(Decimal('0.0001'))
    eur = max((gram * eur - row.gram * row.cost_eur) / left, ZERO).quantize(Decimal('0.01'))
    if ZERO < has <= 1:
        StockSnapshot.objects.filter(pk=snapshot.pk).update(weighted_avg_cost_hs=has, weighted_avg_cost_eur=eur)
        Products.objects.filter(pk=row.product_id).update(
            product_mileage=(has * 1000).quantize(Decimal('1'), rounding=ROUND_HALF_UP),
            buy_price_hs=has.quantize(GRAM), sale_price_hs=has.quantize(GRAM))


def _locked(request, batch_id):
    return get_object_or_404(WorkshopBatch.objects.select_for_update(), pk=batch_id, store=request.user.store)


def _reply(view):
    """Kural hatasını 400 ve anlaşılır metinle döndürür; hiçbir şey yazılmaz."""
    def wrapped(request, *args, **kwargs):
        try:
            with transaction.atomic():
                return JsonResponse({'result': True, **(view(request, *args, **kwargs) or {})})
        except InsufficientStockError:
            message = _('Havuzda bu kadar gram yok.')
        except ValidationError as error:
            message = ' '.join(error.messages)
        return JsonResponse({'result': False, 'error_msg': message}, status=400)
    return login_required(login_url='login')(menu_required(MENU_SCRAPS)(require_POST(wrapped)))


@_reply
def send(request):
    store, post = request.user.store, request.POST
    Stores.objects.select_for_update().get(pk=store.pk)
    key = (post.get('key') or '')[:64] or None
    if key and WorkshopBatch.objects.filter(store=store, request_key=key).exists():
        return None
    try:
        workshop = Workshops.objects.filter(pk=post.get('workshop') or None, store=store, is_deleted=False, is_active=True).first()
        chosen = {str(row.product_id): row.product for row in StockSnapshot.objects.filter(
            store=store, product__in=post.getlist('product'), product__is_scrap=True, product__is_deleted=False,
            product__store=store).select_related('product')}
    except (ValidationError, ValueError):
        workshop, chosen = None, {}
    if workshop is None:
        raise ValidationError(_('Atölye seçin.'))
    lines = [(chosen.get(pk), number(gram, _('Gram'), Decimal('1000000')))
             for pk, gram in zip(post.getlist('product'), post.getlist('gram')) if (gram or '').strip()]
    if not lines or any(product is None for product, _gram in lines):
        raise ValidationError(_('Gönderilecek hurdayı ve gramını seçin.'))
    if len({product.pk for product, _gram in lines}) != len(lines):
        raise ValidationError(_('Aynı havuz iki kez seçilmiş.'))
    materials = {product.material_type for product, _gram in lines}
    if len(materials) != 1:
        raise ValidationError(_('Altın ve gümüş aynı fişte gönderilemez.'))
    due = post.get('expected_on') or ''
    try:
        due = parse_date(due) if due else None
    except ValueError:
        due = None
    last = WorkshopBatch.objects.filter(store=store).count()
    batch = WorkshopBatch.objects.create(
        store=store, workshop=workshop, number=f'AT{last + 1:05d}', material=materials.pop(), request_key=key,
        work=post.get('work') if post.get('work') in WorkshopBatch.Work.values else WorkshopBatch.Work.MELT,
        expected_on=due if isinstance(due, date) else None,
        expected_loss=number(post.get('expected_loss'), _('Beklenen fire'), Decimal('1000000'), zero=True) or None,
        note=(post.get('note') or '').strip()[:500], created_by=request.user)
    for product, gram in lines:
        if not product.product_mileage or not 0 < product.product_mileage <= 1000:
            raise ValidationError(_('%(name)s havuzunun milyemi yok; önce havuzu düzeltin.') % {'name': product.name})
        entry = StockService.record_exit(
            product=product, store=store, quantity_gram=gram, reason=StockLedger.Reason.CONVERSION_OUT, ref_type=SENT,
            ref_id=str(batch.pk), user=request.user, notes=f'Atölyeye gönderildi: {batch.number} {workshop.company_name}')
        WorkshopBatchItem.objects.create(batch=batch, product=product, gram=gram, mileage=product.product_mileage,
                                         cost_hs=entry.unit_cost_hs, cost_eur=entry.unit_cost_eur)
    write_log(request, 'Hurda', f'{batch.number} atölyeye gönderildi: {workshop.company_name}')
    return {'id': str(batch.pk)}


@_reply
def receive(request, batch_id):
    from apps.banking.expense_views import EXPENSE, MissingRate, write_entry
    from apps.banking.models import ExpenseCategory
    from apps.customers.money import usable_accounts
    batch, post = _locked(request, batch_id), request.POST
    key = (post.get('key') or '')[:64] or None
    if key and batch.returns.filter(request_key=key).exists():
        return None
    if batch.status not in WorkshopBatch.ACTIVE:
        raise ValidationError(_('Bu fiş kapalı.'))
    gram = number(post.get('gram'), _('Dönen gram'), Decimal('1000000'))
    mileage = number(post.get('mileage'), _('Milyem'), Decimal('1000'))
    labor = number(post.get('labor'), _('İşçilik tutarı'), Decimal('10000000'), Decimal('0.01'), zero=True)
    note, before = (post.get('note') or '').strip()[:500], figures(batch)
    has = (gram * mileage / 1000).quantize(GRAM)
    if has > before['open_has'] + TOLERANCE and not note:
        raise ValidationError(_('Dönen has (%(back)s) atölyede kalandan (%(open)s) fazla. Nedenini nota yazın.') % {
            'back': has, 'open': before['open_has']})
    closing = post.get('finish') == '1' or before['open_has'] - has <= TOLERANCE
    cost = before['open_cost'] if closing or not before['open_has'] else before['open_cost'] * has / before['open_has']
    cost = (cost / gram).quantize(Decimal('0.01'))
    product = _pool_for(request, batch.material, mileage, (post.get('pool') or '').strip())
    row = WorkshopBatchReturn.objects.create(batch=batch, product=product, gram=gram, mileage=mileage, cost_eur=cost,
                                             note=note, request_key=key, created_by=request.user)
    _enter(request, product, gram, mileage, cost, BACK, row.pk, f'Atölyeden döndü: {batch.number}')
    if labor:
        account = next((a for a in usable_accounts(batch.store) if str(a.pk) == post.get('account')), None)
        if account is None:
            raise ValidationError(_('İşçiliğin ödendiği kasayı seçin.'))
        try:
            row.labor_entry = write_entry(
                request, batch.store, EXPENSE, account=account, amount=labor,
                category=ExpenseCategory.objects.filter(store=batch.store, kind='EXPENSE', name='Atölye').first(),
                description=f'{batch.number} · {batch.workshop.company_name}')
        except MissingRate as problem:
            raise ValidationError(str(problem))
        row.save(update_fields=['labor_entry'])
    _set_status(batch, Status.DONE if closing else Status.PARTIAL)
    write_log(request, 'Hurda', f'{batch.number} dönüş: {gram} gr {mileage} milyem')


def _set_status(batch, status):
    batch.status, batch.closed_on = status, timezone.now() if status in (Status.DONE, Status.CANCELED) else None
    batch.save(update_fields=['status', 'closed_on'])


@_reply
def close(request, batch_id):
    """Kalanı fire sayıp fişi kapatır."""
    batch = _locked(request, batch_id)
    if batch.status not in WorkshopBatch.ACTIVE:
        raise ValidationError(_('Bu fiş kapalı.'))
    _set_status(batch, Status.DONE)
    write_log(request, 'Hurda', f'{batch.number} kapatıldı; fire {figures(batch)["open_has"]} has')


@_reply
def cancel(request, batch_id):
    batch = _locked(request, batch_id)
    if batch.status == Status.CANCELED:
        raise ValidationError(_('Bu fiş kapalı.'))
    if batch.returns.filter(undone_on__isnull=True).exists():
        raise ValidationError(_('Bu fişten dönüş alınmış. Önce dönüşleri geri alın.'))
    for item in batch.items.select_related('product'):
        _enter(request, item.product, item.gram, item.mileage, item.cost_eur, f'{SENT}_cancel', batch.pk,
               f'Atölye fişi iptal: {batch.number}', cost_hs=item.cost_hs)
    _set_status(batch, Status.CANCELED)
    write_log(request, 'Hurda', f'{batch.number} iptal edildi')


@_reply
def undo_return(request, return_id):
    from apps.banking.expense_views import EXPENSE, _undo
    row = get_object_or_404(WorkshopBatchReturn, pk=return_id, batch__store=request.user.store)
    batch = _locked(request, row.batch_id)
    row = WorkshopBatchReturn.objects.select_related('product', 'labor_entry__related_payment').get(pk=row.pk)
    if row.undone_on:
        raise ValidationError(_('Bu dönüş zaten geri alınmış.'))
    _take_back(request, row, f'Atölye dönüşü geri alındı: {batch.number}')
    if row.labor_entry and not row.labor_entry.is_reversed:
        _undo(request, batch.store, EXPENSE, row.labor_entry)
    row.undone_by, row.undone_on = request.user, timezone.now()
    row.save(update_fields=['undone_by', 'undone_on'])
    _set_status(batch, Status.PARTIAL if batch.returns.filter(undone_on__isnull=True).exists() else Status.OPEN)
    write_log(request, 'Hurda', f'{batch.number} dönüşü geri alındı')


@login_required(login_url='login')
@menu_required(MENU_SCRAPS)
@require_GET
def index(request):
    from apps.customers.money import usable_accounts
    store, tab = request.user.store, request.GET.get('tab')
    tab = tab if tab in ('closed', 'all') else 'open'
    batches = WorkshopBatch.objects.filter(store=store).select_related('workshop', 'created_by').prefetch_related(
        'items', 'returns')
    if tab != 'all':
        batches = batches.filter(status__in=WorkshopBatch.ACTIVE) if tab == 'open' else batches.exclude(
            status__in=WorkshopBatch.ACTIVE)
    batches, today = list(batches[:300]), timezone.localdate()
    for batch in batches:
        batch.figures = figures(batch)
        batch.late = batch.status in WorkshopBatch.ACTIVE and batch.expected_on and batch.expected_on < today
    waiting = [row for row in at_workshop(store) if row['material'] == 'GOLD']
    labels = {f'{karat} Ayar' for karat in KARATS.values()}
    return render(request, 'management/scraps/workshop.html', {
        'title': _('Atölyedeki Hurda'), 'batches': batches, 'tab': tab, 'works': WorkshopBatch.Work.choices,
        'waiting': len(waiting), 'waiting_has': sum((row['has'] for row in waiting), ZERO),
        'late': sum(1 for row in waiting if row['batch'].expected_on and row['batch'].expected_on < today),
        'workshops': Workshops.objects.filter(store=store, is_deleted=False, is_active=True),
        'pools': [*pools(store), *pools(store, 'SILVER')], 'accounts': usable_accounts(store),
        'pool_names': sorted(labels | set(Products.objects.filter(
            store=store, is_scrap=True, is_deleted=False).values_list('name', flat=True)))})


@login_required(login_url='login')
@menu_required(MENU_SCRAPS)
@require_GET
def detail(request, batch_id):
    batch = get_object_or_404(WorkshopBatch.objects.select_related('workshop', 'created_by').prefetch_related(
        'items__product', 'returns__product', 'returns__created_by', 'returns__labor_entry'),
        pk=batch_id, store=request.user.store)
    return render(request, 'management/scraps/_workshop_detail.html', {
        'batch': batch, 'figures': figures(batch), 'active': batch.status in WorkshopBatch.ACTIVE})
