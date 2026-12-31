"""Sayım geçmişi, raporu, adet ve gram girişi. Şubelerin sayımı görüntülenir; yazma yalnız kendi mağazasındadır."""
import io

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from apps.activity_logs.views import write_log
from apps.counts import quantities, reporting
from apps.counts.models import InventoryCountSession
from apps.invoices.listing import visible_stores
from apps.reports.engine import present, write_excel
from apps.roles.decorators import MENU_COUNTS, MENU_STORE, has_menu, menu_required
from apps.settings.currency import get_store_primary_currency_symbol

XLSX = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'


def _stores(user):
    return visible_stores(user) if user.store_id else []


def _visible(user, session_id):
    return get_object_or_404(InventoryCountSession.objects.select_related('store', 'created_by', 'applied_by'),
                             pk=session_id, store__in=_stores(user))


@require_GET
@menu_required(MENU_COUNTS)
def history(request):
    stores = list(_stores(request.user))
    rows = InventoryCountSession.objects.filter(store__in=stores).select_related('store', 'created_by').defer('report')
    chosen = request.GET.get('store') or ''
    if chosen in {str(store.pk) for store in stores}:
        rows = rows.filter(store_id=chosen)
    page = Paginator(rows.order_by('-start_time'), 25).get_page(request.GET.get('page'))
    for session in page:
        session.figures = session.summary or (None if session.is_closed else reporting.summary_of(reporting.rows_of(session)))
    return render(request, 'management/counts/history.html', {
        'title': _('Sayım Geçmişi'), 'page': page, 'stores': stores if len(stores) > 1 else [], 'chosen': chosen})


@require_GET
@menu_required(MENU_COUNTS)
def report(request, session_id):
    session = _visible(request.user, session_id)
    own = session.store_id == request.user.store_id
    return render(request, 'management/counts/report.html', {
        'title': _('Sayım Raporu'), 'session': session,
        # Bu sürümden önce kapanan sayımın satırları saklanmamış; gösterilen bugünkü durumdur
        'not_frozen': session.is_closed and not session.report,
        'view': present(reporting.build(session), get_store_primary_currency_symbol(session.store)),
        'differences': len(quantities.differences(session)), 'own': own,
        'can_apply': own and session.is_closed and not session.applied_at and has_menu(request.user, MENU_STORE)})


@require_GET
@menu_required(MENU_COUNTS)
def excel(request, session_id):
    session = _visible(request.user, session_id)
    started = timezone.localtime(session.start_time)
    stream = io.BytesIO()
    write_excel(_('Sayım Raporu'), f'{session.store.title} · {started:%d.%m.%Y %H:%M}', reporting.build(session),
                get_store_primary_currency_symbol(session.store), stream)
    response = HttpResponse(stream.getvalue(), content_type=XLSX)
    response['Content-Disposition'] = f'attachment; filename="Inventur_{started:%Y%m%d_%H%M}.xlsx"'
    return response


@require_http_methods(['GET', 'POST'])
@menu_required(MENU_COUNTS)
def quantity_sheet(request):
    session = InventoryCountSession.objects.filter(store=request.user.store_id, is_closed=False).first() \
        if request.user.store_id else None
    if session is None:
        messages.error(request, _('Önce sayımı başlatın.'))
        return redirect('counts:index')
    rows = quantities.sheet(session)
    if request.method == 'POST':
        values = {key[2:]: (text, request.POST.get(f'n_{key[2:]}'))
                  for key, text in request.POST.items() if key.startswith('q_')}
        try:
            count = quantities.save(session, values)
        except ValidationError as error:
            messages.error(request, ' '.join(error.messages))
            for row in rows:
                typed = values.get(str(row['product'].pk))
                if typed:
                    row['counted'], row['note'] = typed
        else:
            messages.success(request, _('%(count)s ürünün sayımı kaydedildi.') % {'count': count})
            return redirect('counts:quantities')
    return render(request, 'management/counts/quantities.html', {
        'title': _('Adet ve Gram Girişi'), 'session': session, 'rows': rows})


@require_POST
@menu_required(MENU_COUNTS)
def apply_differences(request, session_id):
    session = get_object_or_404(InventoryCountSession, pk=session_id, store__isnull=False, store=request.user.store_id)
    if not has_menu(request.user, MENU_STORE):
        messages.error(request, _('Farkı stoğa uygulamak için mağaza yönetimi yetkisi gerekir.'))
        return redirect('counts:report', session_id)
    try:
        count = quantities.apply(session, request.user)
    except ValidationError as error:
        messages.error(request, ' '.join(error.messages))
    else:
        write_log(request, 'Sayım', f'Sayım farkı stoğa uygulandı: {count} ürün')
        messages.success(request, _('%(count)s ürünün stoğu sayıma göre düzeltildi.') % {'count': count})
    return redirect('counts:report', session_id)
