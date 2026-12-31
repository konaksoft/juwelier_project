"""Hurdalar: müşteriden ve tedarikçiden alınan her hurda tek satırdır. Havuz toplamları ayrı sayfadadır."""
from decimal import Decimal
from io import BytesIO
from urllib.parse import urlencode

from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db.models import Count, Q, Sum
from django.http import HttpResponse
from django.shortcuts import render
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.utils.translation import gettext as _
from django.views.decorators.http import require_GET

from apps.gold_purchases.listing import _plain
from apps.process.models import Process
from apps.roles.decorators import MENU_SCRAPS, menu_required

PAGE = 50


def _day(text):
    try:
        return parse_date(text)
    except ValueError:
        return None


def _filtered(request):
    rows = Process.objects.filter(store=request.user.store, product__is_scrap=True, transaction_type='PURCHASE',
                                  is_status='COMPLETED', is_deleted=False)
    chosen = {key: (request.GET.get(key) or '').strip() for key in ('q', 'party', 'karat', 'start', 'end')}
    karats = list(rows.order_by('product__name').values_list('product__name', flat=True).distinct())
    for word in chosen['q'].split():
        rows = rows.filter(Q(process_no__icontains=word) | Q(customer__first_name__icontains=word) |
                           Q(customer__last_name__icontains=word) | Q(supplier__company_name__icontains=word))
    if chosen['party'] in ('customer', 'supplier'):
        rows = rows.filter(**{f"{chosen['party']}__isnull": False})
    elif chosen['party'] == 'none':
        rows = rows.filter(customer__isnull=True, supplier__isnull=True)
    if chosen['karat']:
        rows = rows.filter(product__name=chosen['karat'])
    start, end = _day(chosen['start']), _day(chosen['end'])
    if start:
        rows = rows.filter(date__date__gte=start)
    if end:
        rows = rows.filter(date__date__lte=end)
    return rows.select_related('product', 'customer', 'supplier', 'employee').order_by('-date', '-pk'), chosen, karats


def _dress(row):
    """Alınan hurdanın kendi milyemi: has ÷ gram. Havuzun milyemi ortalamadır, burada kullanılmaz."""
    gram, has = row.gram or Decimal('0'), row.price_hs or Decimal('0')
    row.mileage = (has / gram * 1000).quantize(Decimal('1')) if gram and has else None
    row.party = str(row.customer) if row.customer else row.supplier.company_name if row.supplier else ''
    return row


def _totals(rows):
    return {key: value or 0 for key, value in rows.order_by().aggregate(
        count=Count('pk'), gram=Sum('gram'), has=Sum('price_hs'), amount=Sum('amount')).items()}


@login_required(login_url='login')
@menu_required(MENU_SCRAPS)
@require_GET
def index(request):
    rows, chosen, karats = _filtered(request)
    page = Paginator(rows, PAGE).get_page(request.GET.get('page'))
    page.object_list = [_dress(row) for row in page.object_list]
    return render(request, 'management/scraps/records.html', {
        'title': _('Hurdalar'), 'page': page, 'totals': _totals(rows), 'chosen': chosen, 'karats': karats,
        'export': urlencode({key: value for key, value in chosen.items() if value})})


@login_required(login_url='login')
@menu_required(MENU_SCRAPS)
@require_GET
def excel(request):
    from openpyxl import Workbook
    from openpyxl.styles import Font
    rows, _chosen, _karats = _filtered(request)
    book = Workbook()
    sheet = book.active
    sheet.title = _('Hurdalar')
    sheet.append([_('Tarih'), _('İşlem No'), _('Kimden'), _('Havuz'), _('Gram'), _('Milyem'), _('Has'), _('Tutar'), _('Personel')])
    for row in map(_dress, rows.iterator(chunk_size=500)):
        staff = row.employee
        sheet.append([_plain(value) for value in (
            timezone.localtime(row.date).replace(tzinfo=None) if row.date else None, row.process_no, row.party,
            _(row.product.name), row.gram, row.mileage, row.price_hs, row.amount,
            (staff.get_full_name() or staff.username) if staff else '')])
    totals = _totals(rows)
    sheet.append([_('Toplam'), None, None, None, totals['gram'], None, totals['has'], totals['amount']])
    for cell in (*sheet[1], *sheet[sheet.max_row]):
        cell.font = Font(bold=True)
    for column, width in zip('ABCDEFGHI', (17, 16, 28, 18, 12, 10, 12, 14, 20)):
        sheet.column_dimensions[column].width = width
    sheet.freeze_panes = 'A2'
    output = BytesIO()
    book.save(output)
    response = HttpResponse(output.getvalue(),
                            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    response['Content-Disposition'] = f'attachment; filename="altgold_{timezone.localdate():%Y-%m-%d}.xlsx"'
    return response
