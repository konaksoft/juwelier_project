"""Emanet listesinin süzgeçleri; tablo, rapor sayfası ve Excel aynı kümeyi okur."""
from decimal import Decimal
from io import BytesIO
from urllib.parse import urlencode
from uuid import UUID

from django.contrib.auth.decorators import login_required
from django.db.models import DecimalField, F, OuterRef, Q, Subquery, Sum
from django.db.models.functions import Coalesce
from django.http import HttpResponse
from django.shortcuts import render
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.utils.translation import gettext as _
from django.views.decorators.http import require_GET

from apps.bracelets.models import Bracelets
from apps.custody.models import CustomerCustodyLedger as Ledger
from apps.roles.decorators import role_required

ZERO, DUST = Decimal('0'), Decimal('0.0005')
KEYS = ('q', 'date_from', 'date_to', 'kind', 'state', 'custody_type', 'customer_id', 'show_inactive')
REPORT_ROWS = 1000


def day(text):
    try:
        return parse_date(text or '')
    except ValueError:
        return None


def _gone(field):
    """Emanetten çıkan miktar: teslim, mahsup ve stoğa geçiş satırları."""
    rows = Ledger.objects.filter(parent=OuterRef('pk'), custody_type__in=Ledger.CUSTODY_DECREASING_TYPES,
                                 is_active=True, is_deleted=False).order_by().values('parent')
    return Coalesce(Subquery(rows.annotate(total=Sum(field)).values('total')), ZERO,
                    output_field=DecimalField(max_digits=18, decimal_places=3))


def scoped(store, params):
    """Sekme sayaçlarının kümesi: tarih, tür ve kalan süzgeci sayaçlara da yansır; sekme ve arama yansımaz."""
    rows = Ledger.objects.filter(store=store).select_related('customer', 'product', 'created_by', 'parent')
    if (params.get('show_inactive') or '').lower() != 'true':
        rows = rows.filter(is_active=True, is_deleted=False)
    if params.get('customer_id'):
        rows = rows.filter(customer_id=params['customer_id'])
    start, end = day(params.get('date_from')), day(params.get('date_to'))
    if start:
        rows = rows.filter(created_on__date__gte=start)
    if end:
        rows = rows.filter(created_on__date__lte=end)
    bracelets = Bracelets.objects.filter(is_deleted=False).values('product_id')
    kind = params.get('kind')
    if kind == 'scrap':
        rows = rows.filter(product__is_scrap=True)
    elif kind == 'bracelet':
        rows = rows.filter(product__in=bracelets)
    elif kind == 'coin':
        rows = rows.filter(product__is_scrap=False).exclude(product__in=bracelets)
    state = params.get('state')
    if state in ('open', 'partial', 'closed'):
        rows = rows.filter(custody_type=Ledger.CUSTODY_IN).annotate(gone=_gone('amount_hs'))
        closed = Q(gone__gte=F('amount_hs') - DUST) | Q(is_returned=True)
        rows = rows.filter(closed) if state == 'closed' else rows.exclude(closed)
        if state == 'partial':
            rows = rows.filter(gone__gt=DUST)
    return rows


def narrowed(rows, params, text):
    types = [part.strip() for part in (params.get('custody_type') or '').split(',') if part.strip()]
    if types:
        rows = rows.filter(custody_type__in=types)
    if params.get('is_returned'):
        rows = rows.filter(is_returned=params['is_returned'].lower() == 'true')
    for word in (text or '').split():
        rows = rows.filter(
            Q(customer__first_name__icontains=word) | Q(customer__last_name__icontains=word) |
            Q(process_no__icontains=word) | Q(description__icontains=word) | Q(product__name__icontains=word) |
            Q(created_by__first_name__icontains=word) | Q(created_by__last_name__icontains=word))
    return rows


def _report(request):
    params = request.GET.copy()
    try:
        params['customer_id'] = str(UUID(params['customer_id'])) if params.get('customer_id') else ''
    except ValueError:
        params['customer_id'] = ''
    rows = narrowed(scoped(request.user.store, params), params, params.get('q'))
    if not params.get('state'):
        rows = rows.annotate(gone=_gone('amount_hs'))
    rows = rows.annotate(gone_gram=_gone('quantity_gram')).order_by('-created_on', '-pk')
    return rows, {key: (params.get(key) or '').strip() for key in KEYS}


def _dress(row):
    row.is_in = row.custody_type == Ledger.CUSTODY_IN
    row.left_hs = max(row.amount_hs - row.gone, ZERO) if row.is_in and not row.is_returned else ZERO
    row.left_gram = max(row.quantity_gram - row.gone_gram, ZERO) if row.is_in and not row.is_returned else ZERO
    if not row.is_active or row.is_deleted:
        row.left_hs = row.left_gram = ZERO
    row.movement = {
        Ledger.CUSTODY_IN: _('Emanet'), Ledger.CUSTODY_OUT: _('Teslim'), Ledger.CUSTODY_OFFSET: _('Mahsup'),
        Ledger.CUSTODY_REVERSAL: _('İptal'), Ledger.CUSTODY_STOCK_TRANSFER: _('Stoğa Transfer')}[row.custody_type]
    return row


def _totals(rows):
    result = {'count': len(rows), 'left': ZERO, 'left_gram': ZERO, **dict.fromkeys(('IN', 'OUT', 'OFFSET', 'STOCK'), ZERO)}
    customers = {}
    for row in rows:
        result['left'] += row.left_hs
        result['left_gram'] += row.left_gram
        if row.is_active and not row.is_deleted and row.custody_type in result:
            result[row.custody_type] += row.amount_hs
        if row.left_hs > DUST:
            line = customers.setdefault(row.customer_id, {'customer': row.customer, 'count': 0, 'left': ZERO, 'gram': ZERO})
            line['count'] += 1
            line['left'] += row.left_hs
            line['gram'] += row.left_gram
    result['customers'] = sorted(customers.values(), key=lambda line: -line['left'])
    return result


@login_required
@role_required('CUSTODY_CUSTODY_GET_ALL')
@require_GET
def report(request):
    from apps.banking.exchange_rate_service import get_current_has_rate
    rows, chosen = _report(request)
    rows = [_dress(row) for row in rows]
    totals = _totals(rows)
    rate = get_current_has_rate(request.user.store) or ZERO
    return render(request, 'management/custody/report.html', {
        'title': _('Emanet Raporu'), 'rows': rows[:REPORT_ROWS], 'limit': REPORT_ROWS, 'totals': totals, 'chosen': chosen,
        'value': totals['left'] * rate, 'types': [(code, label) for code, label in (
            ('IN', _('Emanet')), ('OUT', _('Teslim')), ('OFFSET', _('Mahsup')), ('STOCK', _('Stoğa Transfer')),
            ('REVERSAL', _('İptal')))],
        'export': urlencode({key: value for key, value in chosen.items() if value})})


@login_required
@role_required('CUSTODY_CUSTODY_GET_ALL')
@require_GET
def excel(request):
    from openpyxl import Workbook
    from openpyxl.styles import Font

    from apps.gold_purchases.listing import _plain
    rows, _chosen = _report(request)
    book = Workbook()
    sheet = book.active
    sheet.title = _('Emanet Raporu')[:31]
    sheet.append([_('Tarih'), _('Fiş No'), _('Müşteri'), _('Hareket'), _('Ürün'), _('Adet'), _('Gram'), _('Has'),
                  _('Kalan gram'), _('Kalan has'), _('Personel'), _('Not')])
    rows = [_dress(row) for row in rows]
    for row in rows:
        staff = row.created_by
        sheet.append([_plain(value) for value in (
            timezone.localtime(row.created_on).replace(tzinfo=None), row.process_no, str(row.customer), row.movement,
            row.product.name if row.product else '', row.quantity_piece or None, row.quantity_gram, row.amount_hs,
            row.left_gram if row.is_in else None, row.left_hs if row.is_in else None,
            (staff.get_full_name() or staff.username) if staff else '', row.description)])
    totals = _totals(rows)
    sheet.append([_('Toplam'), *[None] * 7, totals['left_gram'], totals['left']])
    for cell in (*sheet[1], *sheet[sheet.max_row]):
        cell.font = Font(bold=True)
    for column, width in zip('ABCDEFGHIJKL', (17, 16, 26, 14, 24, 8, 12, 12, 12, 12, 20, 34)):
        sheet.column_dimensions[column].width = width
    sheet.freeze_panes = 'A2'
    output = BytesIO()
    book.save(output)
    response = HttpResponse(output.getvalue(),
                            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    response['Content-Disposition'] = f'attachment; filename="verwahrung_{timezone.localdate():%Y-%m-%d}.xlsx"'
    return response
