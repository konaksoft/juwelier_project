"""Üst çubuktaki zil: mağazada bekleyen işler.

Kayıt tutulmaz; her satır o anki veriden hesaplanır ve iş bitince kendiliğinden kaybolur.
Kullanıcı yalnız açabildiği ekranların satırlarını görür.
"""
from datetime import timedelta

from django.contrib.auth.decorators import login_required
from django.db.models import Q
from django.http import JsonResponse
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.http import require_GET

from apps.customer_orders.models import CustomerOrder
from apps.customers import payment_due
from apps.process.models import Process
from apps.repairs.models import Repairs
from apps.reports.models import DayEndClosing
from apps.reports.pages import PAGES, can_open_page
from apps.roles.decorators import (
    MENU_CUSTOMERS, MENU_REPAIRS, MENU_RETAIL, has_menu, user_has_permission,
)
from apps.store_transfers.models import StoreTransfer

PICKUP_DAYS = 14
DAY_END_LOOK_BACK = 7


def unclosed_day(store, today):
    """Son işlem gününün kapanışı yapılmadıysa o gün. Hiç gün kapatmamış mağazaya hatırlatılmaz."""
    closings = DayEndClosing.objects.filter(store=store)
    if not closings.exists():
        return None
    last = (Process.objects.filter(store=store, is_deleted=False, is_status='COMPLETED', date__date__lt=today,
                                   date__date__gte=today - timedelta(days=DAY_END_LOOK_BACK))
            .order_by('-date').values_list('date', flat=True).first())
    day = timezone.localtime(last).date() if last else None
    return day if day and not closings.filter(date=day, is_closed=True).exists() else None


def notices(user):
    store, today, found = user.store, timezone.localdate(), []

    def add(count, icon, tone, title, text, url):
        if count:
            found.append({'count': count, 'icon': icon, 'tone': tone, 'title': title, 'text': text, 'url': url})

    if user_has_permission(user, 'STORE_TRANSFERS_TRANSFER_INDEX'):
        waiting = StoreTransfer.objects.filter(destination_store=store, status=StoreTransfer.Status.IN_TRANSIT)
        late = waiting.filter(expected_arrival_date__lt=today).count()
        add(waiting.count(), 'fa-truck-arrow-right', 'danger' if late else 'primary', _('Kabul bekleyen transfer'),
            _('%(count)s transferin beklenen günü geçti.') % {'count': late} if late
            else _('Başka şubeden gönderildi, kabul etmenizi bekliyor.'), reverse('store_transfers:index'))
    if has_menu(user, MENU_CUSTOMERS) and user_has_permission(user, 'CUSTOMERS_CUSTOMER_DETAIL_VIEW'):
        add(payment_due.call_count(store), 'fa-phone', 'warning', _('Aranacak müşteri'),
            _('Ödeme tarihi gelen ya da geçen müşteriler.'), reverse('customers:payment-due'))
    if has_menu(user, MENU_RETAIL, MENU_CUSTOMERS):
        orders = CustomerOrder.objects.filter(store=store, status__in=CustomerOrder.OPEN_STATUSES)
        ready = CustomerOrder.Status.READY
        add(orders.filter(status=ready).count(), 'fa-box-open', 'success', _('Teslime hazır sipariş'),
            _('Müşterinin teslim alması bekleniyor.'), reverse('customer_orders:index'))
        add(orders.filter(~Q(status=ready), estimated_delivery__lte=today).count(), 'fa-hourglass-end', 'danger',
            _('Teslim günü gelen sipariş'), _('Henüz hazır değil.'), reverse('customer_orders:index'))
    if has_menu(user, MENU_REPAIRS):
        old = Repairs.objects.filter(store=store, is_deleted=False, status='ready_for_pickup',
                                     ready_for_pickup_at__lt=timezone.now() - timedelta(days=PICKUP_DAYS))
        add(old.count(), 'fa-screwdriver-wrench', 'warning', _('Teslim alınmayan tamir'),
            _('%(days)s günden uzun süredir hazır bekliyor.') % {'days': PICKUP_DAYS}, reverse('repairs:index'))
    if can_open_page(user, PAGES['day_end']):
        day = unclosed_day(store, today)
        add(1 if day else 0, 'fa-calendar-xmark', 'warning', _('Kapatılmamış gün'),
            _('%(date)s günü henüz kapatılmadı.') % {'date': f'{day:%d.%m.%Y}'} if day else '',
            f"{reverse('reports:day_end')}?date={day}")
    return found


@login_required(login_url='login')
@require_GET
def notice_list(request):
    rows = notices(request.user) if request.user.store_id else []
    return JsonResponse({'items': rows, 'total': sum(row['count'] for row in rows)})
