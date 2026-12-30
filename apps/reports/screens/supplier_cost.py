"""Tedarikçi Alım ve Maliyet: tek tedarikçinin alım satırları ve tüm tedarikçilerin karşılaştırması.

İki ekran da `purchases()` satırlarını okur, bu yüzden toplamları her zaman birbirini tutar.
"""
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import render
from django.urls import path
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.http import require_GET

from apps.process.models import Process
from apps.settings.currency import get_store_primary_currency_symbol
from apps.stock_management.models import StockLedger
from apps.suppliers.models import Suppliers

from ..engine import ZERO, PeriodError, dec, day_start
from ..pages import page_required, pick_store, stores_of
from ..parties import supplier_entries
from ..profit import product_name, supplier_name
from ..views import error

# Tedarikçiden mal girişi sayılan işlem türleri
INCOMING = ('PURCHASE', 'STOCK_IN', 'ORDER_IN')
SUMS = ('gram', 'weighed_hs', 'material', 'labor', 'total', 'amount')


def optional_period(params):
    """start / end; biri ya da ikisi boş olabilir (tüm zamanlar)."""
    days = []
    for name in ('start', 'end'):
        text = params.get(name) or ''
        try:
            days.append(datetime.strptime(text, '%Y-%m-%d').date() if text else None)
        except ValueError:
            raise PeriodError(_('Tarih aralığı geçersiz.'))
    if days[0] and days[1] and days[0] > days[1]:
        raise PeriodError(_('Başlangıç tarihi, bitiş tarihinden sonra olamaz!'))
    return days


def booked_ids(store, rows):
    """Stoğa işlenmiş satırlar. Taslaktan çıkarılan satır da İptal durumundadır ama stoğa hiç girmemiştir."""
    names = {str(row.pk): row.pk for row in rows}
    found = set()
    keys = list(names) + [row.process_no for row in rows if row.process_no]
    for start in range(0, len(keys), 500):
        found.update(StockLedger.objects.filter(store=store, ref_id__in=keys[start:start + 500]).values_list(
            'ref_id', flat=True).distinct())
    return {row.pk for row in rows if str(row.pk) in found or (row.process_no and row.process_no in found)}


def split_cost(process):
    """(mal has, işçilik has, toplam has). İşçilik, ödenen hasın ürünün kendi milyeminin üstünde kalan kısmıdır."""
    total, gram = dec(process.price_hs), dec(process.gram)
    try:
        mileage = Decimal(str(process.process_mileage or '0').replace(',', '.'))
    except InvalidOperation:
        mileage = ZERO
    if not gram or not mileage.is_finite() or not 0 < mileage <= 1000:
        return total, ZERO, total
    labor = total - gram * mileage / 1000
    # Üç basamağa yuvarlanmış has, milyem hesabından kıl payı ayrılabilir; bu işçilik değildir.
    labor = labor if labor > Decimal('0.0015') else ZERO
    return total - labor, labor, total


def purchases(store, start, end, supplier=None):
    """(tamamlanan satırlar, iptal edilen satırlar)."""
    rows = Process.objects.filter(
        store=store, supplier__isnull=False, transaction_type__in=INCOMING, bank_account__isnull=True,
    ).filter(Q(is_status='COMPLETED', is_deleted=False) | Q(is_status='CANCELED')).exclude(product__is_currency=True)
    if supplier is not None:
        rows = rows.filter(supplier=supplier)
    if start:
        rows = rows.filter(date__gte=day_start(start))
    if end:
        rows = rows.filter(date__lt=day_start(end + timedelta(days=1)))
    rows = list(rows.select_related('product', 'supplier').order_by('-date', '-id'))
    canceled = [row for row in rows if row.is_status == 'CANCELED']
    booked = booked_ids(store, canceled)
    return [row for row in rows if row.is_status != 'CANCELED'], [row for row in canceled if row.pk in booked]


def summarize(rows):
    result = {**dict.fromkeys(SUMS, ZERO), 'piece': 0, 'lines': len(rows), 'unpriced': 0,
              'receipts': len({row.process_no or row.pk for row in rows})}
    for row in rows:
        material, labor, total = split_cost(row)
        gram = dec(row.gram)
        result['gram'] += gram
        result['piece'] += row.piece or 0
        result['material'] += material
        result['labor'] += labor
        result['total'] += total
        result['weighed_hs'] += total if gram else ZERO
        result['amount'] += dec(row.amount)
        result['unpriced'] += not row.amount
    result['average'] = result['weighed_hs'] / result['gram'] if result['gram'] else None
    return result


def as_json(summary):
    return {key: str(value) if isinstance(value, Decimal) else value for key, value in summary.items()}


def row_json(row):
    material, labor, total = split_cost(row)
    gram, piece = dec(row.gram), row.piece or 0
    basis = gram or piece
    mileage = str(row.process_mileage or '')
    return {
        'date': timezone.localtime(row.date).strftime('%d.%m.%Y %H:%M') if row.date else '',
        'process_no': row.process_no or '', 'product': product_name(row),
        'mileage': '' if mileage.strip('0.,') == '' else mileage,
        'quantity': str(basis), 'by_gram': bool(gram), 'piece': piece,
        'unit_material': str(material / basis) if basis else None, 'material': str(material),
        'unit_labor': str(labor / basis) if basis else None, 'labor': str(labor), 'total': str(total),
        'amount': str(row.amount) if row.amount else None, 'canceled': row.is_status == 'CANCELED'}


def notes_for(summary, canceled):
    notes = []
    if canceled:
        notes.append(_('%(count)s iptal edilmiş satır toplamlara katılmadı.') % {'count': canceled})
    if summary['unpriced']:
        notes.append(_('%(count)s satırın alış günü para karşılığı kayıtlı değil. Bugünkü kurla hesaplamak geçmiş '
                       'maliyeti yanlış göstereceği için boş bırakıldı.') % {'count': summary['unpriced']})
    return notes


def balances_of(store):
    """Tedarikçi → {birim: bakiye}. Artı bakiye mağazanın borcudur."""
    result = {}
    for entry in supplier_entries(store).iterator(chunk_size=2000):
        units = result.setdefault(entry.supplier_id, {})
        amount = dec(entry.amount_value)
        units[entry.currency] = units.get(entry.currency, ZERO) + (amount if entry.transaction_type == 'ENTRY' else -amount)
    return {pk: {code: value for code, value in units.items() if value} for pk, units in result.items()}


def supplier_list(store):
    items = [{'id': str(s.pk), 'name': supplier_name(s) or '—'}
             for s in Suppliers.objects.filter(store=store, is_deleted=False)]
    return sorted(items, key=lambda item: item['name'].lower())


def with_store(view):
    """Mağaza ve dönemi hazırlar; sorun varsa JSON hata döner."""
    def wrapped(request):
        store = pick_store(request)
        if store is None:
            return error(_('Kullanıcıya bağlı mağaza bulunamadı.'))
        try:
            start, end = optional_period(request.GET)
        except PeriodError as problem:
            return error(problem)
        return view(request, store, start, end)
    return wrapped


def page_context(request):
    store = pick_store(request)
    return {'store': store, 'stores': stores_of(request.user),
            'symbol': get_store_primary_currency_symbol(store) if store else ''}


@page_required('supplier_cost')
@require_GET
def index(request):
    context = page_context(request)
    context['suppliers'] = supplier_list(context['store']) if context['store'] else []
    return render(request, 'management/reports/supplier_cost.html', context)


@page_required('supplier_cost')
@require_GET
@with_store
def data(request, store, start, end):
    try:
        supplier = Suppliers.objects.filter(store=store, is_deleted=False, pk=request.GET.get('supplier_id') or None).first()
    except (ValueError, ValidationError):
        supplier = None
    if supplier is None:
        return error(_('Lütfen bir tedarikçi seçin.'), 404)
    rows, canceled = purchases(store, start, end, supplier)
    summary = summarize(rows)
    shown = rows + canceled if request.GET.get('canceled') else rows
    shown.sort(key=lambda row: row.date or day_start(timezone.localdate()), reverse=True)
    balances = balances_of(store).get(supplier.pk, {})
    return JsonResponse({
        'result': True, 'summary': as_json(summary), 'notes': notes_for(summary, len(canceled)),
        'balances': [{'code': code, 'amount': str(abs(value)), 'debt': value > 0} for code, value in sorted(balances.items())],
        'rows': [row_json(row) for row in shown]})


@page_required('supplier_cost_all')
@require_GET
def compare(request):
    return render(request, 'management/reports/supplier_cost_all.html', page_context(request))


@page_required('supplier_cost_all')
@require_GET
@with_store
def compare_data(request, store, start, end):
    rows, canceled = purchases(store, start, end)
    groups, balances = {}, balances_of(store)
    for index_, source in enumerate((rows, canceled)):
        for row in source:
            groups.setdefault(row.supplier_id, (row.supplier, [], []))[index_ + 1].append(row)
    lines = []
    for supplier, done, dropped in groups.values():
        balance = balances.get(supplier.pk, {})
        last = max((row.date for row in done if row.date), default=None)
        summary = summarize(done)
        lines.append({
            **as_json(summary), 'id': str(supplier.pk), 'name': supplier_name(supplier) or '—',
            # Silinmiş tedarikçinin detay sayfası açılmaz; bağlantı verilmez.
            'open': not supplier.is_deleted, 'phone': supplier.phone or '', 'canceled': len(dropped),
            'last': timezone.localtime(last).strftime('%d.%m.%Y') if last else '',
            'last_sort': last.isoformat() if last else '',
            'amount': str(summary['amount']) if done and not summary['unpriced'] else None,
            'balance_hs': str(balance.get('HS', ZERO)), 'other_balance': any(code != 'HS' for code in balance)})
    totals = summarize(rows)
    notes = notes_for(totals, len(canceled))
    notes.append(_('Alış günü tutarı, bütün satırlarının tutarı kayıtlı olan tedarikçilerde gösterilir.'))
    notes.append(_('Tedarikçiye yapılan iadeler bu tabloya girmez; Güncel Cari sütununda yer alır.'))
    return JsonResponse({'result': True, 'rows': lines, 'notes': notes, 'totals': {
        **as_json(totals), 'suppliers': sum(1 for line in lines if line['lines'])}})


urlpatterns = [
    path('supplier-cost/', index, name='supplier_cost'),
    path('supplier-cost/data/', data, name='supplier_cost_data'),
    path('supplier-cost/all/', compare, name='supplier_cost_all'),
    path('supplier-cost/all/data/', compare_data, name='supplier_cost_all_data'),
]
