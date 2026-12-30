from django.http import Http404, JsonResponse
from django.shortcuts import render
from django.urls import path
from django.views.decorators.http import require_GET

from ..engine import Context, PeriodError
from ..pages import page_required, pick_store, stores_of
from ..patron_data import branches, parties, performance, period_of, plain, stock

ALL = 'all'
SECTIONS = {'performance': performance, 'branches': branches, 'stock': stock, 'parties': parties}


def can_sum(user, stores):
    """Bütün şubeler ancak para birimleri aynıysa tek toplamda gösterilir."""
    return len(stores) > 1 and len({Context(store, user, None, None).currency for store in stores}) == 1


@page_required('patron')
@require_GET
def index(request):
    stores, store = stores_of(request.user), pick_store(request)
    return render(request, 'management/reports/patron.html', {
        'stores': stores, 'store': store, 'can_sum': can_sum(request.user, stores),
        'symbol': Context(store, request.user, None, None).symbol if store else '',
    })


@page_required('patron')
@require_GET
def data(request, section):
    if section not in SECTIONS:
        raise Http404
    store = pick_store(request)
    if store is None:
        raise Http404
    try:
        start, end, label = period_of(request.GET)
    except PeriodError as error:
        return JsonResponse({'result': False, 'msg': str(error)}, status=400)
    everyone = stores_of(request.user)
    stores = everyone if request.GET.get('store') == ALL and can_sum(request.user, everyone) else [store]
    ctxs = [Context(item, request.user, start, end) for item in stores]
    payload = {'result': True, 'period': label, 'symbol': ctxs[0].symbol}
    if section == 'performance':
        payload['data'] = performance(ctxs)
    elif section == 'branches':
        payload['data'] = branches([Context(item, request.user, start, end) for item in everyone])
    else:
        # Stok ve müşteri şubeye aittir; şubeler toplanmaz, yan yana sunulur.
        payload['by_store'] = [{'id': str(ctx.store.pk), 'title': str(ctx.store.title), 'symbol': ctx.symbol,
                                'data': SECTIONS[section](ctx)} for ctx in ctxs]
    return JsonResponse(plain(payload))


urlpatterns = [
    path('patron/', index, name='patron'),
    path('patron/data/<slug:section>/', data, name='patron_data'),
]
