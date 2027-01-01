"""Hızlı İşlem: tek üründen oluşan satış ya da alışı ödemesiyle birlikte tek istekte kaydeder.

Kendi hesabı yoktur. Satır `add_process`, ödeme `complete_process` ile yazılır; KDV, stok, kasa, cari ve
kâr kuralları perakendeyle aynıdır. Ödeme reddedilirse satır da geri alınır, yarım sepet kalmaz.
"""
import json

from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import JsonResponse
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from apps.process.retail_views import add_process, complete_process

LINE = ('product_id', 'operationType', 'piece', 'gram', 'unit_price', 'total_price', 'sale_price_hs', 'labor_price',
        'customer_id')
PAYMENT = ('customer_id', 'cash_status', 'paymentType', 'is_manual_payment', 'channel', 'manual_cash', 'manual_card',
           'manual_transfer', 'bank_account_cash', 'bank_account_card', 'bank_account_transfer', 'bank_account_fx',
           'payment_due_date')


def _ask(request, view, source, names, **extra):
    data = source.copy()
    for name in list(data):
        if name not in names:
            del data[name]
    data.update(extra)
    request.POST = data
    response = view(request)
    return response, json.loads(response.content)


@login_required(login_url='login')
@require_POST
def fast_checkout(request):
    source = request.POST
    if source.get('operationType') not in ('SALE', 'PURCHASE'):
        return JsonResponse({'error': True, 'error_msg': _('Geçersiz işlem türü.')}, status=400)
    try:
        with transaction.atomic():
            response, answer = _ask(request, add_process, source, LINE)
            if answer.get('result'):
                response, answer = _ask(request, complete_process, source, PAYMENT, process_no=answer['process_no'])
            if not answer.get('result'):
                transaction.set_rollback(True)
            return response
    finally:
        request.POST = source
