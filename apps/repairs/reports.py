"""Tamirde giden/gelen gram farkı ve atölyelerde bekleyen ürünler. Salt okunur; yalnız kendi mağazası."""
from datetime import timedelta
from decimal import Decimal
from io import BytesIO
from urllib.parse import urlencode
from uuid import UUID

from django.contrib.auth.decorators import login_required
from django.db.models import Count, F, Q, Sum
from django.http import HttpResponse
from django.shortcuts import render
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy as _lazy
from django.views.decorators.http import require_GET

from apps.accounts.models import Users
from apps.gold_purchases.listing import _plain
from apps.repairs.models import Repairs
from apps.roles.decorators import MENU_REPAIRS, MENU_WORKSHOPS, menu_required

ZERO, LIMIT = Decimal('0'), 500
PERIODS = {'all': (_lazy('Tümü'), None), 'daily': (_lazy('Son 24 saat'), 1), 'weekly': (_lazy('Son 7 gün'), 7),
           'monthly': (_lazy('Son 30 gün'), 30)}
TYPES = dict(Repairs.JEWELRY_TYPE_CHOICES)


def type_label(repair):
    names = [name.strip() for name in (repair.product_type or '').split(',') if name.strip()]
    return ', '.join(str(TYPES.get(name, name)) for name in names)


def _day(text):
    try:
        return parse_date(text)
    except ValueError:
        return None


def _filtered(request):
    rows = Repairs.objects.filter(store=request.user.store, is_deleted=False).annotate(
        difference=F('incoming_gram') - F('gram')).select_related('customer', 'received_by', 'workshop')
    chosen = {key: (request.GET.get(key) or '').strip() for key in ('start', 'end', 'status', 'staff', 'q', 'diff')}
    start, end = _day(chosen['start']), _day(chosen['end'])
    if start:
        rows = rows.filter(created_at__date__gte=start)
    if end:
        rows = rows.filter(created_at__date__lte=end)
    if chosen['status'] in dict(Repairs.LOCATION_CHOICES):
        rows = rows.filter(status=chosen['status'])
    try:
        rows = rows.filter(received_by=UUID(chosen['staff'])) if chosen['staff'] else rows
    except ValueError:
        pass
    for word in chosen['q'].split():
        rows = rows.filter(Q(customer__first_name__icontains=word) | Q(customer__last_name__icontains=word) |
                           Q(tracking_code__icontains=word))
    if chosen['diff'] == 'missing':
        rows = rows.filter(incoming_gram__isnull=True)
    elif chosen['diff']:
        rows = rows.filter({'less': Q(difference__lt=0), 'more': Q(difference__gt=0)}.get(
            chosen['diff'], Q(difference__lt=0) | Q(difference__gt=0)))
    return rows.order_by('-created_at'), chosen


def _totals(rows):
    """Giden ve fark, yalnız geri tartılmış ürünlerden; henüz dönmeyen ürün fire gibi görünmez."""
    back = Q(incoming_gram__isnull=False)
    return {key: value or 0 for key, value in rows.order_by().aggregate(
        count=Count('pk'), weighed=Count('pk', filter=back), sent=Sum('gram', filter=back), received=Sum('incoming_gram'),
        net=Sum('difference'), less=Sum('difference', filter=Q(difference__lt=0)),
        more=Sum('difference', filter=Q(difference__gt=0))).items()}


@login_required(login_url='login')
@menu_required(MENU_REPAIRS)
@require_GET
def gram_report(request):
    rows, chosen = _filtered(request)
    shown = list(rows[:LIMIT])
    for row in shown:
        row.types = type_label(row)
    return render(request, 'management/repairs/gram_report.html', {
        'title': _('Tamir Gram Raporu'), 'rows': shown, 'totals': _totals(rows), 'limit': LIMIT, 'chosen': chosen,
        'statuses': Repairs.LOCATION_CHOICES, 'export': urlencode({k: v for k, v in chosen.items() if v}),
        'staff': Users.objects.filter(store=request.user.store, is_active=True).order_by('first_name', 'username')})


@login_required(login_url='login')
@menu_required(MENU_REPAIRS)
@require_GET
def gram_report_excel(request):
    from openpyxl import Workbook
    from openpyxl.styles import Font
    rows, _chosen = _filtered(request)
    book = Workbook()
    sheet = book.active
    sheet.title = _('Tamir')
    sheet.append([_('Tamir No'), _('Tarih'), _('Müşteri'), _('Telefon'), _('Ürün Türü'), _('Atölye'), _('Giden gram'),
                  _('Gelen gram'), _('Fark'), _('Durum'), _('Teslim Alan'), _('Not')])
    for row in rows:
        staff = row.received_by
        sheet.append([_plain(value) for value in (
            row.tracking_code, timezone.localtime(row.created_at).replace(tzinfo=None), str(row.customer),
            row.customer.phone, type_label(row), row.workshop.company_name if row.workshop else '', row.gram,
            row.incoming_gram, row.difference, str(row.get_status_display()),
            (staff.get_full_name() or staff.username) if staff else '', row.product_description)])
    totals = _totals(rows)
    sheet.append([])
    sheet.append([_('Geri tartılanların toplamı'), None, None, None, None, None, totals['sent'], totals['received'], totals['net']])
    for cell in (*sheet[1], *sheet[sheet.max_row]):
        cell.font = Font(bold=True)
    for column, width in zip('ABCDEFGHIJKL', (14, 17, 24, 16, 16, 20, 12, 12, 12, 20, 18, 34)):
        sheet.column_dimensions[column].width = width
    for column in 'GHI':
        for cell in sheet[column][1:]:
            cell.number_format = '#,##0.000'
    sheet.freeze_panes = 'A2'
    output = BytesIO()
    book.save(output)
    response = HttpResponse(output.getvalue(),
                            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    response['Content-Disposition'] = f'attachment; filename="reparaturen_{timezone.localdate():%Y-%m-%d}.xlsx"'
    return response


@login_required(login_url='login')
@menu_required(MENU_WORKSHOPS)
@require_GET
def workshop_report(request):
    """Şu anda atölyelerde duran ürünler, atölyeye göre. Süre seçimi gönderilme tarihine bakar."""
    period = request.GET.get('period') if request.GET.get('period') in PERIODS else 'all'
    now, days = timezone.now(), PERIODS[period][1]
    rows = Repairs.objects.filter(store=request.user.store, status='workshop', is_deleted=False)
    if days:
        rows = rows.filter(moved_to_workshop_at__gte=now - timedelta(days=days))
    groups = {}
    for row in rows.select_related('workshop', 'customer').order_by('workshop__company_name', 'moved_to_workshop_at'):
        row.types = type_label(row)
        row.days = (now - row.moved_to_workshop_at).days if row.moved_to_workshop_at else None
        group = groups.setdefault(row.workshop_id, {'workshop': row.workshop, 'rows': [], 'gram': ZERO})
        group['rows'].append(row)
        group['gram'] += row.gram or ZERO
    groups = list(groups.values())
    waits = [row.days for group in groups for row in group['rows'] if row.days is not None]
    return render(request, 'management/workshops/report.html', {
        'title': _('Atölye Toplu Rapor'), 'groups': groups, 'period': period,
        'periods': [(key, label) for key, (label, _days) in PERIODS.items()],
        'count': sum(len(group['rows']) for group in groups), 'gram': sum((group['gram'] for group in groups), ZERO),
        'longest': max(waits) if waits else None})
