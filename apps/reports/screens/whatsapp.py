"""WhatsApp günlük rapor ayarı (Rapor Merkezi penceresi) ve mesajdaki düğmenin açtığı sayfa."""
import io
import logging
from datetime import datetime

from django.core import signing
from django.core.cache import cache
from django.http import HttpResponse, JsonResponse
from django.shortcuts import render
from django.urls import path
from django.utils import timezone, translation
from django.utils.translation import gettext as _
from django.views.decorators.http import require_GET, require_POST

from apps.accounts.access import is_store_manager
from apps.settings.language import store_language
from apps.stores.models import Stores

from .. import whatsapp
from ..engine import Context, present, write_pdf
from ..models import WhatsAppReportSchedule
from ..pages import page_required, pick_store
from ..registry import REGISTRY

log = logging.getLogger(__name__)
OPENS_PER_MINUTE = 30


def can_edit(user, store):
    """Rapor dışarıdaki bir telefona gider; yalnız mağaza yöneticisi, kendi mağazası için ayarlar."""
    return store is not None and user.store_id == store.pk and (user.is_superuser or is_store_manager(user))


def as_json(schedule):
    if schedule is None:
        return None
    return {'report': schedule.report, 'send_at': f'{schedule.send_at:%H:%M}', 'phone': f'+{schedule.phone}',
            'recipient': schedule.recipient, 'is_active': schedule.is_active, 'with_summary': schedule.with_summary,
            'sent_at': f'{timezone.localtime(schedule.sent_at):%d.%m.%Y %H:%M}' if schedule.sent_at else '',
            'error': schedule.error}


def answer(schedule=None, message='', ok=True, status=200, **extra):
    return JsonResponse({'result': ok, 'msg': str(message), 'schedule': as_json(schedule), **extra}, status=status)


def filled(request, store):
    """Formdaki ayar; kaydedilmemiş."""
    post = request.POST
    if post.get('report') not in [spec.key for spec in whatsapp.types_for(request.user)]:
        raise whatsapp.ReportError(_('Rapor seçin.'))
    try:
        send_at = datetime.strptime(post.get('send_at') or '', '%H:%M').time()
    except ValueError:
        raise whatsapp.ReportError(_('Geçerli bir saat girin.')) from None
    phone = whatsapp.phone_number(post.get('phone'))
    if not phone:
        raise whatsapp.ReportError(_('Geçerli bir telefon numarası girin.'))
    return {'store': store, 'report': post['report'], 'send_at': send_at, 'phone': phone,
            'recipient': ' '.join((post.get('recipient') or '').split())[:80], 'is_active': post.get('is_active') == '1',
            'with_summary': post.get('with_summary') == '1', 'user': request.user}


@page_required('center')
def settings_view(request):
    store = pick_store(request)
    if not can_edit(request.user, store):
        return answer(message=_('Bu işlem için yetkiniz yok.'), ok=False, status=403)
    schedule = WhatsAppReportSchedule.objects.filter(store=store).first()
    if request.method != 'POST':
        return answer(schedule, types=[{'key': spec.key, 'title': str(spec.title)}
                                       for spec in whatsapp.types_for(request.user)])
    try:
        values = filled(request, store)
    except whatsapp.ReportError as problem:
        return answer(schedule, problem, ok=False, status=400)
    # Rapor, saat ya da alıcı değiştiyse yeni ayar bugün de gönderilebilir.
    changed = schedule and any(getattr(schedule, name) != values[name] for name in ('report', 'send_at', 'phone'))
    schedule, _created = WhatsAppReportSchedule.objects.update_or_create(
        store=store, defaults={**values, 'error': '', **({'sent_day': None} if changed else {})})
    return answer(schedule, _('WhatsApp rapor ayarı kaydedildi.'))


@page_required('center')
@require_POST
def test_view(request):
    """Formdaki ayarla, kaydetmeden, hemen bir deneme mesajı gönderir."""
    store = pick_store(request)
    if not can_edit(request.user, store):
        return answer(message=_('Bu işlem için yetkiniz yok.'), ok=False, status=403)
    try:
        schedule = WhatsAppReportSchedule(**filled(request, store))
    except whatsapp.ReportError as problem:
        return answer(message=problem, ok=False, status=400)
    if not cache.add(f'kp-wa-report-test:{store.pk}', 1, 20):
        return answer(message=_('Yeni bir deneme için 20 saniye bekleyin.'), ok=False, status=429)
    sent, error, preview = whatsapp.send(schedule, test=True, user=request.user)
    return answer(message=_('Deneme mesajı gönderildi.') if sent else error, ok=sent, preview=preview)


# ── Mesajdaki düğmenin açtığı sayfa ──

def refused(request, message, status):
    return closed(render(request, 'management/reports/public.html', {'problem': message}, status=status))


def closed(response):
    """Bağlantı aramaya, önbelleğe ya da başka siteye sızmasın."""
    response['X-Robots-Tag'] = 'noindex, nofollow'
    response['Referrer-Policy'] = 'no-referrer'
    response['Cache-Control'] = 'private, no-store'
    return response


def too_many(request):
    key = f'kp-wa-report-open:{request.META.get("REMOTE_ADDR", "")}'
    cache.add(key, 0, 60)
    try:
        return cache.incr(key) > OPENS_PER_MINUTE
    except ValueError:  # süre tam bu anda doldu
        return False


@require_GET
def public_report(request, token):
    """Girişsiz, salt okunur: bağlantı yalnız içindeki mağazanın o günkü raporunu açar."""
    if too_many(request):
        return refused(request, _('Çok fazla istek. Lütfen biraz sonra yeniden deneyin.'), 429)
    try:
        store_id, key, day = whatsapp.read_token(token)
    except signing.SignatureExpired:
        return refused(request, _('Bu rapor bağlantısının süresi doldu.'), 410)
    except (signing.BadSignature, ValueError, TypeError):
        return refused(request, _('Bu rapor bağlantısı geçersiz.'), 404)
    store = Stores.objects.filter(pk=store_id, is_deleted=False).exclude(status__in=('SUSPENDED', 'EXPIRED')).first()
    if store is None:
        return refused(request, _('Bu rapor bağlantısı geçersiz.'), 404)
    log.info('WhatsApp raporu açıldı: mağaza %s, rapor %s, gün %s', store.pk, key, day)
    with translation.override(store_language(store)):
        spec = REGISTRY[key]
        ctx = Context(store, None, day, day)
        view, period = present(spec.build(ctx), ctx.symbol), f'{day:%d.%m.%Y}'
        if request.GET.get('pdf') == '1':
            stream = io.BytesIO()
            write_pdf(str(spec.title), f'{store.title} · {period}', view, stream)
            response = HttpResponse(stream.getvalue(), content_type='application/pdf')
            response['Content-Disposition'] = f'inline; filename="{key}-{day:%Y%m%d}.pdf"'
            return closed(response)
        return closed(render(request, 'management/reports/public.html', {
            **view, 'title': spec.title, 'store': store, 'period': period, 'now': timezone.localtime()}))


urlpatterns = [
    path('whatsapp/', settings_view, name='whatsapp'),
    path('whatsapp/test/', test_view, name='whatsapp_test'),
]
