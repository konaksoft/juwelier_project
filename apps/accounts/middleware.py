"""Silinen kullanıcının ve askıya alınan mağazanın açık oturumlarını keser; personeli rolündeki bölümlerle sınırlar."""
from django.utils import timezone
from django.utils.translation import gettext as _kpt, gettext_lazy as _lazy
from django.contrib.auth import logout
from django.http import JsonResponse
from django.shortcuts import redirect, render

from apps.accounts.store_context import enter_chosen_store
from apps.roles.sections import section_allows
from apps.stores.models import Stores

# Mağazası kapalı kullanıcıya açık kalan ekranlar: çıkış, tanıtım sitesi, destek ve sözleşme imzalama
OPEN_NAMESPACES = {'supports', 'kuyumplus', 'contact-forms'}
OPEN_VIEWS = {
    '', 'login', 'accounts:login', 'accounts:logout', 'contact-page', 'kp-set-language',
    'contracts:public_view', 'contracts:public_send_sms', 'contracts:public_confirm', 'contracts:download_pdf',
}
CLOSED_VIEWS = {'supports:get-customers'}  # açık bölümde olsa da kapalı mağazaya verilmez
ROLE_MESSAGE = _lazy('Bu işlem için rolünüzde yetki yok.')
CLOSED_MESSAGE = _lazy('Mağazanız kullanıma kapalı. Lütfen KuyumPlus ile iletişime geçin.')


def is_store_closed(user):
    """Mağaza silindi, askıya alındı, süresi doldu ya da firması pasife alındı.

    is_active=False bir mağaza yalnız sözleşmesi henüz imzalanmamış demektir; kapalı sayılmaz.
    """
    if user.is_superuser or not user.store_id:
        return False
    store = (Stores.objects.filter(pk=user.store_id)
             .values('status', 'is_deleted', 'demo_expires_at', 'company_id', 'company__is_active',
                     'company__is_deleted').first())
    if store is None:
        return True
    if store['is_deleted'] or store['status'] in ('SUSPENDED', 'EXPIRED'):
        return True
    # Demo süresi dolmuş ama gece görevi henüz EXPIRED yapmamış olabilir.
    if store['status'] == 'DEMO' and store['demo_expires_at'] and store['demo_expires_at'] <= timezone.now():
        return True
    return bool(store['company_id']) and (store['company__is_deleted'] or not store['company__is_active'])


def _wants_json(request):
    return request.headers.get('x-requested-with') == 'XMLHttpRequest' or request.method != 'GET'


def _refuse(request, message, status):
    message = str(message)
    return JsonResponse({'result': False, 'error': True, 'error_msg': message, 'msg': message, 'message': message},
                        status=status)


class AccountAccessMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        enter_chosen_store(request)
        return self.get_response(request)

    def process_view(self, request, view_func, view_args, view_kwargs):
        user = request.user
        if not user.is_authenticated:
            return None

        if user.is_deleted:
            logout(request)
            if _wants_json(request):
                return _refuse(request, _kpt('Oturumunuz kapatıldı.'), 401)
            return redirect('login')

        match = request.resolver_match
        is_open = match.view_name in OPEN_VIEWS or (
            OPEN_NAMESPACES.intersection(match.namespaces) and match.view_name not in CLOSED_VIEWS)
        if not is_open and is_store_closed(user):
            if _wants_json(request):
                return _refuse(request, CLOSED_MESSAGE, 403)
            return render(request, 'management/accounts/error.html', {
                'error_title': _kpt('Mağaza Kullanıma Kapalı'),
                'error_summary': CLOSED_MESSAGE,
                'show_logout': True,
            }, status=403)
        if not section_allows(user, match.view_name, request.method):
            if _wants_json(request) or 'text/html' not in request.headers.get('accept', ''):
                return _refuse(request, ROLE_MESSAGE, 403)
            return render(request, 'management/accounts/error.html', {
                'error_title': _kpt('Yetkiniz Yok'), 'error_summary': ROLE_MESSAGE,
            }, status=403)
        return None
