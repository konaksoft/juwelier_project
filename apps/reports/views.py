import io

from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db.models import Q
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.utils.text import slugify
from django.utils.translation import gettext as _
from django.views.decorators.http import require_GET

from apps.customers.models import Customers
from apps.dashboard import views as _dashboard_fonts  # noqa: F401  (PDF yazı tipini kaydeder)
from apps.roles.decorators import has_menu
from apps.suppliers.models import Suppliers

from .access import can_open, open_reports
from .engine import Context, PeriodError, parse_period, present, write_excel, write_pdf
from .overview import allowed, overview
from .pages import PAGES, can_open_page, page_required, pick_store, stores_of
from .profit import customer_name, person, supplier_name
from .registry import CATEGORIES, REGISTRY, Group, Link
from .screens.whatsapp import can_edit as can_edit_whatsapp

XLSX = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
PDF_ROWS = 3000


def error(message, status=400):
    return JsonResponse({'result': False, 'msg': str(message)}, status=status)


def resolve(user, item):
    """Kategori listesindeki bir satır; kullanıcıya kapalıysa None."""
    if isinstance(item, Group):
        items = [row for row in (resolve(user, part) for part in item.items) if row]
        if len(items) < 2:
            return items[0] if items else None
        return {'kind': 'group', 'title': item.title, 'items': items, 'count': len(items),
                'search': ' '.join([str(item.title)] + [row['search'] for row in items])}
    if isinstance(item, Link):
        return {'kind': 'link', 'title': item.title, 'icon': item.icon, 'url': reverse(item.url_name), 'count': 1,
                'search': str(item.title)} if has_menu(user, *item.menus) else None
    if item.startswith('page:'):
        page = PAGES[item[5:]]
        return {'kind': 'page', 'title': page.title, 'icon': page.icon, 'url': reverse(page.url_name), 'count': 1,
                'search': str(page.title)} if can_open_page(user, page) else None
    spec = REGISTRY[item]
    return {'kind': 'report', 'title': spec.title, 'icon': 'fa-file-lines', 'spec': spec, 'count': 1,
            'search': f'{spec.title} {spec.description}'} if can_open(user, spec) else None


@page_required('center')
@require_GET
def center(request):
    user = request.user
    categories = []
    for category in CATEGORIES:
        rows = [row for row in (resolve(user, item) for item in category.rows) if row]
        if rows:
            categories.append({'info': category, 'rows': rows})
    stores, store = stores_of(user), pick_store(request)
    return render(request, 'management/reports/center.html', {
        'categories': categories, 'today': timezone.localdate(), 'stores': stores, 'store': store,
        'whatsapp_store': user.store_id if can_edit_whatsapp(user, user.store) else None, 'can': allowed(user), 'open_assets': can_open_page(user, PAGES['assets'])})


@page_required('center')
@require_GET
def summary(request):
    """Mağaza özeti kartları ve dönem şeridi."""
    store = pick_store(request)
    if store is None:
        return error(_('Kullanıcıya bağlı mağaza bulunamadı.'))
    try:
        start, end = parse_period(request.GET)
    except PeriodError as problem:
        return error(problem)
    return JsonResponse(overview(store, request.user, start, end))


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
    store = pick_store(request)
    if store is None:
        return JsonResponse({'items': []})
    queryset, words = parties(store, picker), (request.GET.get('q') or '').split()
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
    store = pick_store(request)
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
    chosen = {name[2:]: value for name, value in request.GET.items() if name.startswith('f_') and value}
    context = Context(store, request.user, start, end, party, chosen)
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
        write_excel(title, ' · '.join(filter(None, (f'{data["store"]} · {period}', context.filter_text))), result,
                    context.symbol, stream)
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
        write_pdf(title, f'{data["store"]} · {period}', present(result, context.symbol, PDF_ROWS), stream,
                  author=person(request.user), filters=context.filter_text)
        response = HttpResponse(stream.getvalue(), content_type='application/pdf')
        response['Content-Disposition'] = f'inline; filename="{filename}"'
        return response
    data.update(present(result, context.symbol))
    data.update(start=start, end=end, filters=context.filters, filtered=sum(1 for f in context.filters if f['value']),
                wide=any(len(table['columns']) > 11 for table in data['tables']))
    return render(request, 'management/reports/result.html', data)
