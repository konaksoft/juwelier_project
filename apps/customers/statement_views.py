"""Müşteri cari ekstresi (yazdırılabilir) ve müşteriler arası virman uçları."""
from datetime import datetime, time
from decimal import Decimal, InvalidOperation

from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db.models import Q
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.utils.translation import gettext as _
from django.views.decorators.http import require_GET, require_POST

from apps.activity_logs.views import write_log
from apps.customers.cari_flow_views import build_flow
from apps.customers.models import CustomerLedger, Customers
from apps.customers.services import customer_virman, extract_audit_context
from apps.customers.services.exceptions import LedgerError
from apps.roles.decorators import role_required
from apps.settings.currency import get_store_primary_currency_symbol
from apps.settings.language import in_store_language

D0 = Decimal('0')


def _day(raw):
    try:
        return parse_date((raw or '').strip())
    except ValueError:
        return None


def _title(row):
    if row['cat'] != 'fis':
        return row['label']
    return {'SALE': _('Satış'), 'PURCHASE': _('Alış'), 'RETURN': _('İade'),
            'MIXED': _('Satış + Alış'), 'CANCELED': _('İptal')}[row['kind']]


@login_required
@role_required('CUSTOMERS_CUSTOMER_DETAIL_VIEW')
@require_GET
@in_store_language
def statement(request, customer_id):
    """Dönem başı bakiyesi, cariyi etkileyen hareketler ve dönem sonu bakiyesi."""
    store = request.user.store
    customer = get_object_or_404(Customers, pk=customer_id, store=store, is_deleted=False)
    start, end = _day(request.GET.get('start')), _day(request.GET.get('end'))
    if start and end and start > end:
        start, end = end, start
    since = timezone.make_aware(datetime.combine(start, time.min)) if start else None
    until = timezone.make_aware(datetime.combine(end, time.max)) if end else None

    opening, rows = (D0, D0), []
    debt, credit = [D0, D0], [D0, D0]
    for event in build_flow(customer, store):
        hs, eur = event['eff_hs'], event['eff_eur']
        if not hs and not eur:
            continue  # peşin fiş ve emanet cariyi değiştirmez
        at = event['at']
        if until and at and at > until:
            break
        if since and (at is None or at < since):
            opening = (event['bal_hs'], event['bal_eur'])
            continue
        side = debt if (hs or eur) > 0 else credit
        side[0] += abs(hs)
        side[1] += abs(eur)
        rows.append({
            'at': at, 'no': event['process_no'], 'title': _title(event),
            'text': ', '.join(event['items']) if event['cat'] == 'fis' else event['description'],
            'debt_hs': hs if hs > 0 else None, 'credit_hs': -hs if hs < 0 else None,
            'debt_eur': eur if eur > 0 else None, 'credit_eur': -eur if eur < 0 else None,
            'bal_hs': event['bal_hs'], 'bal_eur': event['bal_eur']})
    closing = (rows[-1]['bal_hs'], rows[-1]['bal_eur']) if rows else opening
    write_log(request, 'Müşteriler', f'Cari ekstre görüntülendi. ID= {customer.id}')
    return render(request, 'management/customers/statement.html', {
        'customer': customer, 'store': store, 'rows': rows, 'start': start, 'end': end,
        'opening': opening, 'closing': closing, 'debt': debt, 'credit': credit,
        'now': timezone.localtime()})


# ── Müşteriler arası virman ────────────────────────────────────────
def _pair(request, customer_id):
    pool = Customers.objects.filter(store=request.user.store, is_deleted=False)
    source = get_object_or_404(pool, pk=customer_id)
    try:
        target = pool.filter(pk=request.POST.get('target') or None).first()
    except ValidationError:  # geçersiz UUID
        target = None
    return source, target


def _number(raw):
    try:
        return Decimal((raw or '').strip().replace(',', '.'))
    except InvalidOperation:
        return None


def _fail(message):
    return JsonResponse({'result': False, 'error_msg': message}, status=400)


@login_required
@role_required('CUSTOMERS_CUSTOMER_DETAIL_VIEW')
@require_POST
def virman_preview(request, customer_id):
    source, target = _pair(request, customer_id)
    try:
        result = customer_virman.plan(source=source, target=target, store=request.user.store,
                                      amount=_number(request.POST.get('amount')))
    except LedgerError as exc:
        return _fail(exc.message)
    return JsonResponse({'result': True, 'data': customer_virman.payload(result, source, target)})


@login_required
@role_required('CUSTOMERS_CUSTOMER_DETAIL_VIEW')
@require_POST
def virman_create(request, customer_id):
    source, target = _pair(request, customer_id)
    try:
        result = customer_virman.create(
            source=source, target=target, store=request.user.store,
            amount=_number(request.POST.get('amount')),
            expected=_number(request.POST.get('expected')),
            request_key=(request.POST.get('request_key') or '').strip()[:64],
            audit=extract_audit_context(request), note=request.POST.get('note') or '')
    except LedgerError as exc:
        return _fail(exc.message)
    if not result['duplicate']:
        write_log(request, 'Cari', f"Virman {result['process_no']}: {source} → {target}, "
                                   f"{result['amount']} HS")
    return JsonResponse({'result': True, 'data': result})


@login_required
@role_required('CUSTOMERS_CUSTOMER_DETAIL_VIEW')
@require_GET
@in_store_language
def collection_receipt(request, customer_id):
    """Tahsilat ya da müşteriye ödeme makbuzu (58/80 mm). Var olan cari satırları gösterir, kayıt oluşturmaz."""
    store = request.user.store
    customer = get_object_or_404(Customers, pk=customer_id, store=store, is_deleted=False)
    process_no = (request.GET.get('process_no') or '').strip()
    rows = list(CustomerLedger.objects.filter(
        customer=customer, store=store, process_no=process_no, is_active=True, is_approved=True).filter(
        Q(transaction_type__in=CustomerLedger.COLLECTION_TYPES)
        | Q(transaction_type__in=(CustomerLedger.DEBT, CustomerLedger.CREDIT), related_payment__isnull=False)
    ).select_related('related_payment', 'created_by').order_by('created_on', 'id')) if process_no else []
    if not rows:
        raise Http404
    undone = set(CustomerLedger.objects.filter(
        parent__in=rows, transaction_type=CustomerLedger.REVERSAL, is_active=True).values_list('parent_id', flat=True))
    live = [row for row in rows if row.pk not in undone]
    signed = [(-1 if row.transaction_type == CustomerLedger.DEBT else 1, row) for row in live or rows]
    total = sum((sign * (row.amount_eur or 0) for sign, row in signed), Decimal('0'))
    kinds = {'CASH': _('Nakit'), 'CREDIT_CARD': _('Kart'), 'TRANSFER': _('Havale')}
    balance = customer.balance_eur
    return render(request, 'management/customers/collection_receipt.html', {
        'title': _('Ödeme Makbuzu') if total < 0 else _('Tahsilat Makbuzu'), 'store': store, 'customer': customer,
        'process_no': process_no, 'date': timezone.localtime(rows[0].created_on), 'canceled': not live,
        'staff': rows[0].created_by.first_name if rows[0].created_by else '',
        'rows': [{'label': kinds.get(row.related_payment.payment_type if row.related_payment else '')
                  or (_('Has altın') if row.transaction_type == CustomerLedger.COLLECTION_HS else _('Tahsilat')),
                  'has': row.amount_hs if row.transaction_type == CustomerLedger.COLLECTION_HS else None,
                  'fx': row.amount_fx if row.transaction_type == CustomerLedger.COLLECTION_FX else None,
                  'currency': row.currency, 'amount': abs(row.amount_eur or 0), 'undone': row.pk in undone} for row in rows],
        'total': abs(total), 'balance': abs(balance), 'in_debt': balance > 0, 'symbol': get_store_primary_currency_symbol(store),
        'paper': '58' if request.GET.get('paper') == '58' else '80',
    })
