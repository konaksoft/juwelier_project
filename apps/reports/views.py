import io

from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db.models import Q
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import render
from django.utils import timezone
from django.utils.text import slugify
from django.utils.translation import gettext as _
from django.views.decorators.http import require_GET

from apps.customers.models import Customers
from apps.dashboard import views as _dashboard_fonts  # noqa: F401  (PDF yazı tipini kaydeder)
from apps.suppliers.models import Suppliers

from .access import can_open, open_reports
from .engine import Context, PeriodError, parse_period, present, write_excel, write_pdf
from .profit import customer_name, supplier_name
from .registry import CATEGORIES, REGISTRY

XLSX = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
PDF_ROWS = 3000


def error(message, status=400):
    return JsonResponse({'result': False, 'msg': str(message)}, status=status)


@login_required(login_url='login')
@require_GET
def center(request):
    reports = open_reports(request.user)
    groups = [{'key': key, 'title': title, 'icon': icon, 'reports': [spec for spec in reports if spec.category == key]}
              for key, title, icon in CATEGORIES]
    start, end = parse_period({})
    return render(request, 'management/reports/center.html', {
        'groups': [group for group in groups if group['reports']], 'start': start, 'end': end,
        'today': timezone.localdate(), 'no_store': request.user.store is None})


def parties(store, picker):
    if picker == 'supplier':
        return Suppliers.objects.filter(store=store, is_deleted=False)
    return Customers.objects.filter(store=store, is_deleted=False).distinct()


@login_required(login_url='login')
@require_GET
def party_list(request, picker):
    """Ekstre için kişi arama; yalnız ekstreyi açabilen kullanıcıya ve kendi mağazasından."""
    if picker not in ('supplier', 'customer'):
        raise Http404
    if not any(spec.picker == picker for spec in open_reports(request.user)):
        return error(_('Bu rapor için yetkiniz yok.'), 403)
    if request.user.store is None:
        return JsonResponse({'items': []})
    queryset, words = parties(request.user.store, picker), (request.GET.get('q') or '').split()
    fields = (('company_name', 'person_name', 'person_surname', 'phone') if picker == 'supplier'
              else ('first_name', 'last_name', 'phone', 'customer_number'))
    for word in words[:5]:
        rule = Q()
        for name in fields:
            rule |= Q(**{f'{name}__icontains': word})
        queryset = queryset.filter(rule)
    name = supplier_name if picker == 'supplier' else customer_name
    items = [{'id': str(p.pk), 'name': name(p), 'phone': p.phone or ''} for p in queryset.order_by(fields[0])[:30]]
    return JsonResponse({'items': items})


@login_required(login_url='login')
@require_GET
def run(request, key, output):
    """Raporu ekran parçası, Excel ya da PDF olarak verir."""
    spec = REGISTRY.get(key)
    if spec is None or output not in ('view', 'xlsx', 'pdf'):
        raise Http404
    if not can_open(request.user, spec):
        return error(_('Bu rapor için yetkiniz yok.'), 403)
    store = request.user.store
    if store is None:
        return error(_('Kullanıcıya bağlı mağaza bulunamadı.'))
    try:
        start, end = parse_period(request.GET) if spec.dated else (timezone.localdate(),) * 2
    except PeriodError as problem:
        return error(problem)
    party = None
    if spec.picker:
        try:
            party = parties(store, spec.picker).filter(pk=request.GET.get('party') or None).first()
        except (ValueError, ValidationError):
            pass
        if party is None:
            return error(_('Lütfen bir müşteri seçin.') if spec.picker == 'customer' else _('Lütfen bir tedarikçi seçin.'))
    context = Context(store, request.user, start, end, party)
    result = spec.build(context)

    title = str(spec.title)
    if party is not None:
        title += ' — ' + (supplier_name(party) if spec.picker == 'supplier' else customer_name(party))
    now = timezone.localtime()
    period = (f'{start:%d.%m.%Y} – {end:%d.%m.%Y}' if spec.dated else f'{now:%d.%m.%Y %H:%M}')
    data = {'title': title, 'period': period, 'store': store.title or '', 'now': now, 'spec': spec}
    filename = f'{slugify(str(spec.title).replace("ı", "i")) or spec.key}-{end:%Y%m%d}.{output}'

    if output == 'xlsx':
        stream = io.BytesIO()
        write_excel(title, f'{data["store"]} · {period}', result, context.symbol, stream)
        response = HttpResponse(stream.getvalue(), content_type=XLSX)
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        return response
    if output == 'pdf':
        for table in result.tables:
            # Toplam bütün satırlardan hesaplanır, sonra liste kısaltılır.
            table.totals, count = table.total_row(), len(table.rows)
            if count > PDF_ROWS:
                table.rows = table.rows[:PDF_ROWS]
                table.note = _('İlk %(shown)s satır gösteriliyor, toplam %(count)s satır. Tamamı Excel dosyasındadır.') % {
                    'shown': PDF_ROWS, 'count': count}
        stream = io.BytesIO()
        write_pdf(title, f'{data["store"]} · {period}', present(result, context.symbol), stream)
        response = HttpResponse(stream.getvalue(), content_type='application/pdf')
        response['Content-Disposition'] = f'inline; filename="{filename}"'
        return response
    data.update(present(result, context.symbol))
    return render(request, 'management/reports/result.html', data)
