"""Müşteri ödeme tarihi ve arama takibi.

Müşteri başına tek tarih vardır. Kayıtlar yalnız eklenir: geçerli tarih, tarihi değiştiren son satırdır.
Bakiye buradan değişmez; bakiyesi kapanan müşteri listeden kendiliğinden düşer.
"""
from datetime import timedelta

from django.contrib.auth.decorators import login_required
from django.db.models import DateField, OuterRef, Q, Subquery
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.utils.translation import gettext as _
from django.views.decorators.http import require_GET, require_POST

from apps.activity_logs.views import write_log
from apps.customers.models import CustomerFollowUp, Customers
from apps.roles.decorators import role_required
from apps.settings.currency import get_store_primary_currency_symbol
from apps.stores.gold_rate import store_config

MAX_DAYS = 730
OVERDUE, TODAY, UPCOMING, WAITING, UNDATED = 'overdue', 'today', 'upcoming', 'waiting', 'undated'
TABS = ('call', 'dated', UNDATED)


def is_enabled(store):
    config = store_config(store)
    return bool(config and config.payment_due_tracking)


def clean_date(raw):
    """Boşsa None; okunamayan, geçmiş ya da iki yıldan uzak tarihte ValueError."""
    raw = str(raw or '').strip()
    if not raw:
        return None
    try:
        day = parse_date(raw)
    except ValueError:
        day = None
    if day is None:
        raise ValueError(_('Ödeme tarihi okunamadı.'))
    today = timezone.localdate()
    if day < today:
        raise ValueError(_('Ödeme tarihi bugünden önce olamaz.'))
    if day > today + timedelta(days=MAX_DAYS):
        raise ValueError(_('Ödeme tarihi en fazla iki yıl ileri verilebilir.'))
    return day


def add_entry(customer, store, user, kind, due_date=None, text=''):
    if kind not in CustomerFollowUp.Kind.values:
        raise ValueError(_('Geçersiz seçim.'))
    if kind in (CustomerFollowUp.Kind.DATE, CustomerFollowUp.Kind.PROMISE) and not due_date:
        raise ValueError(_('Ödeme tarihini girin.'))
    if kind not in CustomerFollowUp.DATE_KINDS:
        due_date = None
    return CustomerFollowUp.objects.create(customer=customer, store=store, created_by=user, kind=kind,
                                           due_date=due_date, text=' '.join(text.split())[:500])


def with_due_date(customers):
    dated = CustomerFollowUp.objects.filter(customer=OuterRef('pk'), kind__in=CustomerFollowUp.DATE_KINDS)
    return customers.annotate(payment_due=Subquery(
        dated.order_by('-created_on', '-pk').values('due_date')[:1], output_field=DateField()))


def status(due_date, days_before):
    if due_date is None:
        return UNDATED
    left = (due_date - timezone.localdate()).days
    return OVERDUE if left < 0 else TODAY if left == 0 else UPCOMING if left <= days_before else WAITING


def summary(customer, store):
    """Müşteri kartı için geçerli tarih, durumu ve geçmiş."""
    config = store_config(store)
    day = with_due_date(Customers.objects.filter(pk=customer.pk)).values_list('payment_due', flat=True).first()
    return {'date': day, 'status': status(day, config.payment_reminder_days if config else 0),
            'days': (timezone.localdate() - day).days if day else 0,
            'suggested': timezone.localdate() + timedelta(days=config.payment_due_days if config else 0),
            'kinds': [k for k in CustomerFollowUp.Kind.choices if k[0] not in ('DATE', 'CLEARED')],
            'history': customer.follow_ups.select_related('created_by')[:50]}


def open_customers(store):
    """Bakiyesi açık müşteriler; geçerli tarihleriyle."""
    from apps.customers.views import _balance_eur_subquery, _balance_hs_subquery
    qs = Customers.objects.filter(store=store, is_deleted=False).annotate(
        open_hs=_balance_hs_subquery(), open_eur=_balance_eur_subquery())
    return with_due_date(qs.filter(~Q(open_hs=0) & Q(open_hs__isnull=False) | ~Q(open_eur=0) & Q(open_eur__isnull=False)))


def call_limit(store):
    config = store_config(store)
    return timezone.localdate() + timedelta(days=config.payment_reminder_days if config else 0)


def call_count(store):
    return open_customers(store).filter(payment_due__lte=call_limit(store)).count() if is_enabled(store) else 0


@login_required
@role_required('CUSTOMERS_CUSTOMER_DETAIL_VIEW')
@require_GET
def index(request):
    store = request.user.store
    config, qs = store_config(store), open_customers(store)
    groups = {'call': qs.filter(payment_due__lte=call_limit(store)).order_by('payment_due'),
              'dated': qs.filter(payment_due__isnull=False).order_by('payment_due'),
              UNDATED: qs.filter(payment_due__isnull=True).order_by('-open_eur')}
    tab = request.GET.get('tab') if request.GET.get('tab') in TABS else 'call'
    rows = list(groups[tab][:500])
    last = {}
    for entry in (CustomerFollowUp.objects.filter(customer__in=rows).exclude(kind__in=('DATE', 'CLEARED'))
                  .select_related('created_by').order_by('created_on')):
        last[entry.customer_id] = entry
    for row in rows:
        row.due_status = status(row.payment_due, config.payment_reminder_days if config else 0)
        row.late_days = (timezone.localdate() - row.payment_due).days if row.payment_due else 0
        row.last_call = last.get(row.pk)
    return render(request, 'management/customers/payment_due.html', {
        'rows': rows, 'tab': tab, 'symbol': get_store_primary_currency_symbol(store), 'enabled': is_enabled(store),
        'tabs': [(key, label, groups[key].count()) for key, label in
                 (('call', _('Aranacaklar')), ('dated', _('Tarihi olanlar')), (UNDATED, _('Tarihsiz bakiyeler')))]})


@login_required
@role_required('CUSTOMERS_CUSTOMER_DETAIL_VIEW')
@require_POST
def save(request, customer_id):
    store = request.user.store
    customer = get_object_or_404(Customers, pk=customer_id, store=store, is_deleted=False)
    if not is_enabled(store):
        return JsonResponse({'result': False, 'error_msg': _('Ödeme tarihi takibi mağaza ayarlarında kapalı.')}, status=400)
    try:
        entry = add_entry(customer, store, request.user, request.POST.get('kind', ''),
                          clean_date(request.POST.get('due_date')), request.POST.get('text', ''))
    except ValueError as exc:
        return JsonResponse({'result': False, 'error_msg': str(exc)}, status=400)
    write_log(request, 'Müşteriler', f'Ödeme takibi: {entry.get_kind_display()} {entry.due_date or ""} ID= {customer.pk}')
    return JsonResponse({'result': True})
