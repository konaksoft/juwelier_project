"""Müşteri listesi: sekmeler, süzgeçler, arşivleme ve arşivden geri alma."""
from decimal import Decimal

from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import DecimalField, Exists, OuterRef, Q
from django.db.models.functions import Coalesce
from django.http import JsonResponse
from django.utils.translation import gettext as _
from django.views.decorators.http import require_GET, require_POST

from apps.accounts.models import Users
from apps.activity_logs.views import write_log
from apps.customer_orders.models import CustomerOrder
from apps.customers.models import Customers
from apps.customers.money import balances
from apps.reports.operations import custody_lines
from apps.roles.decorators import role_required

ZERO = Decimal('0')
TABS = ('all', 'debtors', 'creditors', 'orders', 'archive')
NO_REPRESENTATIVE = 'none'
MAX_ROWS = 5000
SORTS = {'first_name': ('first_name', 'last_name'), 'customer_number': ('customer_number',), 'phone': ('phone',),
         'balance_hs': ('balance_hs_db',), 'balance_eur': ('balance_eur_db',), 'is_active': ('is_active', 'first_name')}


def staff_options(store):
    """Temsilci olarak seçilebilecek çalışanlar; ayrılmış ama müşterisi kalmış olanlar da listede durur."""
    return (Users.objects.filter(Q(store=store, is_active=True) | Q(represented_customers__store=store))
            .distinct().order_by('first_name', 'last_name'))


def with_balance(queryset):
    from apps.customers.views import _balance_eur_subquery, _balance_hs_subquery
    return queryset.annotate(
        balance_hs_db=Coalesce(_balance_hs_subquery(), ZERO),
        balance_eur_db=Coalesce(_balance_eur_subquery(), ZERO, output_field=DecimalField(max_digits=14, decimal_places=2)))


def in_tab(queryset, tab):
    if tab == 'debtors':
        return queryset.filter(balance_hs_db__gt=0)
    if tab == 'creditors':
        return queryset.filter(balance_hs_db__lt=0)
    if tab == 'orders':
        return queryset.filter(Exists(CustomerOrder.objects.filter(
            customer=OuterRef('pk'), status__in=CustomerOrder.OPEN_STATUSES)))
    return queryset


def filtered(queryset, params):
    if params.get('status') in ('active', 'passive'):
        queryset = queryset.filter(is_active=params['status'] == 'active')
    if params.get('type') in Customers.CustomerType.values:
        queryset = queryset.filter(customer_type=params['type'])
    representative = params.get('representative') or ''
    if representative == NO_REPRESENTATIVE:
        queryset = queryset.filter(representative__isnull=True)
    elif representative.isdigit():
        queryset = queryset.filter(representative_id=int(representative))
    return queryset


def searched(queryset, text):
    """Her kelime ad, soyad, telefon ya da numaralardan birinde geçmeli."""
    for word in text.split():
        queryset = queryset.filter(
            Q(first_name__icontains=word) | Q(last_name__icontains=word) | Q(contact_name__icontains=word)
            | Q(phone__icontains=word) | Q(customer_number__icontains=word) | Q(identification_number__icontains=word))
    return queryset


def number(raw, default):
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default


@login_required(login_url='login')
@role_required('CUSTOMERS_GET_ALL')
@require_GET
def get_all(request):
    params = request.GET
    tab = params.get('filter_type') if params.get('filter_type') in TABS else 'all'
    everyone = with_balance(Customers.objects.filter(store=request.user.store).select_related('representative'))
    alive = filtered(everyone.filter(is_deleted=False), params)
    archived = filtered(everyone.filter(is_deleted=True), params)
    tabs = {key: archived if key == 'archive' else in_tab(alive, key) for key in TABS}
    counts = {key: queryset.count() for key, queryset in tabs.items()}

    text = (params.get('search[value]') or '').strip()
    rows = searched(tabs[tab], text)
    found = rows.count() if text else counts[tab]
    column = params.get(f"columns[{params.get('order[0][column]')}][data]")
    sign = '-' if params.get('order[0][dir]') == 'desc' else ''
    rows = rows.order_by(*(sign + field for field in SORTS.get(column, SORTS['first_name'])), 'pk')
    start, length = max(number(params.get('start'), 0), 0), number(params.get('length'), 50)
    rows = rows[start:start + (length if 0 < length <= MAX_ROWS else MAX_ROWS)]

    return JsonResponse({'draw': number(params.get('draw'), 0), 'recordsTotal': counts[tab], 'recordsFiltered': found,
                         'counts': counts, 'data': [{
        'id': str(c.pk), 'first_name': c.first_name or '', 'last_name': c.last_name or '',
        'customer_type': c.customer_type, 'contact_name': c.contact_name,
        'representative': c.representative.get_full_name() or c.representative.username if c.representative else '',
        'customer_number': c.customer_number or '', 'phone': c.phone or '', 'gender': c.gender or '',
        'is_active': bool(c.is_active), 'balance_hs': str(c.balance_hs_db),
        'balance_eur': str(c.balance_eur_db.quantize(Decimal('0.01')))} for c in rows]})


def fail(message, status=400):
    return JsonResponse({'result': False, 'error': True, 'error_msg': message}, status=status)


def chosen(request):
    from django.core.exceptions import ValidationError
    try:
        return list(with_balance(Customers.objects.filter(pk__in=request.POST.getlist('ids[]'), store=request.user.store)))
    except (ValidationError, ValueError):
        return []


def open_matters(customers, store):
    """Arşivlenmesini engelleyen müşteriler: açık bakiye, teslim edilmemiş emanet ya da açık sipariş."""
    ids = {customer.pk for customer in customers}
    custody = {entry.customer_id for entry in custody_lines(store) if entry.customer_id in ids}
    orders = set(CustomerOrder.objects.filter(customer__in=ids, status__in=CustomerOrder.OPEN_STATUSES)
                 .values_list('customer_id', flat=True))
    money = {row['customer'] for row in balances(store, ids)}
    found = []
    for customer in customers:
        reasons = [text for hit, text in (
            (customer.balance_hs_db or customer.balance_eur_db, _('açık bakiye')),
            (customer.pk in custody, _('teslim edilmemiş emanet')), (customer.pk in orders, _('açık sipariş')),
            (customer.pk in money, _('para emaneti ya da döviz bakiyesi'))) if hit]
        if reasons:
            found.append(f"{customer}: {', '.join(reasons)}")
    return found


@login_required(login_url='login')
@role_required('CUSTOMERS_DELETE')
@require_POST
def delete(request):
    """Müşteriyi arşive kaldırır; geçmişi durur ve Arşiv sekmesinden geri alınabilir."""
    customers = [customer for customer in chosen(request) if not customer.is_deleted]
    if not customers:
        return fail(_('Müşteri bulunamadı.'), 404)
    blocked = open_matters(customers, request.user.store)
    if blocked:
        return fail(' '.join((_('Arşivlenemedi.'), '; '.join(blocked[:5]))), 409)
    Customers.objects.filter(pk__in=[customer.pk for customer in customers]).update(is_deleted=True)
    write_log(request, 'Müşteriler', 'Müşteri arşivlendi. ID= ' + ', '.join(str(c.pk).upper() for c in customers))
    return JsonResponse({'result': True, 'count': len(customers)})


@login_required(login_url='login')
@role_required('CUSTOMERS_DELETE')
@require_POST
def restore(request):
    """Arşivden geri alır. Aynı telefon ya da kimlik numarası bu arada başka müşteriye verildiyse hiçbirini almaz."""
    store = request.user.store
    customers = [customer for customer in chosen(request) if customer.is_deleted]
    if not customers:
        return fail(_('Müşteri bulunamadı.'), 404)
    with transaction.atomic():
        for customer in customers:
            same = Q()
            if customer.phone:
                same |= Q(phone=customer.phone)
            if customer.identification_number:
                same |= Q(identification_number=customer.identification_number)
            other = Customers.objects.filter(same, store=store, is_deleted=False).first() if same else None
            if other:
                transaction.set_rollback(True)
                return fail(_('Geri alınamadı: %(name)s ile aynı telefon ya da kimlik numarası %(other)s kaydında var.')
                            % {'name': customer, 'other': other}, 409)
            Customers.objects.filter(pk=customer.pk).update(is_deleted=False)
    write_log(request, 'Müşteriler', 'Müşteri arşivden geri alındı. ID= ' + ', '.join(str(c.pk).upper() for c in customers))
    return JsonResponse({'result': True, 'count': len(customers)})
