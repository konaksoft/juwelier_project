"""Günlük WhatsApp raporu: Rapor Merkezi'ndeki bir raporun özeti her gün seçilen saatte gönderilir.

Mesaj Meta'da onaylı bir şablonla gider; serbest metin, alıcı son 24 saatte yazmadıysa ulaşmaz.
Şablon metninde beş değişken vardır: alıcı, mağaza, rapor, tarih, özet. Düğmesi /bericht/<imzalı bağlantı> adresini açar.
Bağlantı tek mağazanın tek gününe ait tek raporu gösterir ve 72 saat geçerlidir.
"""
import logging
import re
from datetime import date

from django.conf import settings
from django.core import signing
from django.core.cache import cache
from django.urls import reverse
from django.utils import timezone, translation
from django.utils.translation import gettext as _

from apps.accounts.middleware import is_store_closed
from apps.process.views import whatsapp_phone
from apps.settings.language import store_language
from apps.whatsapp.services import send_whatsapp_template_guarded, wa_preflight

from .access import can_open
from .engine import Context, format_value
from .models import WhatsAppReportLog, WhatsAppReportSchedule
from .pages import stores_of
from .registry import REGISTRY

log = logging.getLogger(__name__)

# Ekrandaki sırayla; hepsi Rapor Merkezi raporudur ve aynı hesabı kullanır.
TYPES = ('day_end', 'profit_all', 'cash_bank', 'stock_now', 'currency', 'processes', 'sales_by_product', 'purchases',
         'profit_ziynet', 'profit_bracelet', 'profit_gold', 'profit_scrap', 'profit_barcode', 'assets')
WINDOW = 30             # dakika: kaçan tur bu süre içinde yeniden dener
LOCK_SECONDS = 420
LINK_SECONDS = 72 * 3600
SALT = 'kp.reports.whatsapp.v1'
PRODUCT_LINES = 8
SUMMARY_LENGTH = 700


class ReportError(ValueError):
    """Kullanıcıya gösterilen hata."""


def template_name():
    return getattr(settings, 'META_REPORT_TEMPLATE', '') or 'tagesbericht_v1'


def types_for(user):
    return [REGISTRY[key] for key in TYPES if can_open(user, REGISTRY[key])]


def phone_number(raw):
    """Ülke kodlu numara; kod yazılmamışsa Almanya. Geçersizse ''."""
    number = re.sub(r'\D', '', whatsapp_phone(raw) or '')
    return number if 10 <= len(number) <= 15 else ''


def mask(number):
    return f'{number[:4]}***{number[-3:]}'


# ── Bağlantı ──

def make_token(store, key, day):
    # ':' bazı uygulamalarda bağlantıyı böler; '~' imzada hiç geçmez.
    return signing.dumps([store.pk if isinstance(store.pk, int) else str(store.pk), key, day.isoformat()],
                         salt=SALT, compress=True).replace(':', '~')


def read_token(token):
    """(mağaza no, rapor, gün). Bozuksa BadSignature, süresi dolduysa SignatureExpired."""
    store, key, day = signing.loads(token.replace('~', ':'), salt=SALT, max_age=LINK_SECONDS)
    if key not in TYPES:
        raise signing.BadSignature(key)
    return store, key, date.fromisoformat(day)


def link(token):
    return settings.APP_DOMAIN.rstrip('/') + reverse('whatsapp-report', args=[token])


# ── Mesaj ──

def one_line(text, limit=SUMMARY_LENGTH):
    """Meta değişkende satır sonu, sekme ve boş değer kabul etmez."""
    text = ' '.join(str(text or '').split())
    return (text if len(text) <= limit else text[:limit - 1].rstrip() + '…') or '-'


def summary(ctx, key, result):
    """Rapor kartları; ürün satışında ayrıca en çok satan ürünler."""
    parts = [f'{card.label}: {format_value(card.value, card.kind, ctx.symbol)}' for card in result.cards]
    if key == 'sales_by_product' and result.tables:
        rows = result.tables[0].rows
        for row in rows[:PRODUCT_LINES]:
            amount = (format_value(row['piece'], 'int') + ' ' + _('Adet') if row.get('piece')
                      else format_value(row.get('gram'), 'gram'))
            parts.append(f'{row["name"]}: {amount}')
        if len(rows) > PRODUCT_LINES:
            parts.append(_('%(count)s ürün daha raporda') % {'count': len(rows) - PRODUCT_LINES})
    return ' | '.join(parts) or _('Bu gün için kayıt yok.')


def message(schedule, day, test=False):
    """(şablon değişkenleri, bağlantı imzası, mesajın görünen hali)"""
    store, spec = schedule.store, REGISTRY[schedule.report]
    ctx = Context(store, schedule.user, day, day)
    title = str(spec.title)
    text = (summary(ctx, spec.key, spec.build(ctx)) if schedule.with_summary
            else _('Ayrıntılar için rapor düğmesine dokunun.'))
    values = [one_line(value, limit) for value, limit in (
        (schedule.recipient or _('Yetkili'), 80), (store.title, 80), (f'[TEST] {title}' if test else title, 80),
        (f'{day:%d.%m.%Y}', 20), (text, SUMMARY_LENGTH))]
    token = make_token(store, spec.key, day)
    preview = '\n'.join((
        _('Otomatik Rapor'), '', f'{_("Alıcı")}: {values[0]}', f'{_("Mağaza")}: {values[1]}', f'{_("Rapor")}: {values[2]}',
        f'{_("Tarih")}: {values[3]}', '', values[4], '', f'[{_("Raporu Görüntüle")}]', link(token)))
    return values, token, preview


def reason_text(code, detail=''):
    text = {
        'DISABLED': _('Bu mağaza için WhatsApp gönderimi kapalı.'),
        'DEMO': _('Demo mağaza WhatsApp mesajı gönderemez.'),
        'NOT_ALLOWED': _('"%(name)s" şablonu bu mağazanın izinli WhatsApp şablonları arasında değil.'),
        'NEG_CACHE': _('"%(name)s" şablonu Meta tarafında bulunamadı. Şablonun onaylandığını kontrol edin.'),
        'DAILY_LIMIT': _('Günlük WhatsApp gönderim limiti doldu.'),
        'MONTHLY_LIMIT': _('Aylık WhatsApp gönderim limiti doldu.'),
        'CREDIT_EMPTY': _('WhatsApp kontörünüz bitti.'),
        'INVALID_MSISDN': _('Telefon numarası geçersiz.'),
        'HTTP_ERROR': _('WhatsApp (Meta) mesajı kabul etmedi.'),
    }.get((code or '').upper()) or _('WhatsApp mesajı gönderilemedi.')
    text = text % {'name': template_name()} if '%(name)s' in text else text
    return f'{text} {detail}'.strip()


def deliver(schedule, values, token, user=None):
    """Hata metni; gönderildiyse ''."""
    store = schedule.store
    allowed, reason, language = wa_preflight(store, template_name(), store_language(store))
    if not allowed:
        return reason_text(reason)
    detail = []
    sent, code = send_whatsapp_template_guarded(
        store=store, user=user, to=f'+{schedule.phone}', template=template_name(), language=language,
        body_params=values, button_params=[token], validate=False, return_reason=True, detail=detail)
    return '' if sent else reason_text(code, ' '.join(detail))


def send(schedule, *, day=None, test=False, user=None):
    """Raporu üretip gönderir, sonucu kaydeder. (gönderildi mi, hata, görünen mesaj)"""
    day, preview = day or timezone.localdate(), ''
    with translation.override(store_language(schedule.store)):
        try:
            check_owner(schedule)
            values, token, preview = message(schedule, day, test)
            error = deliver(schedule, values, token, user)
        except ReportError as problem:
            error = str(problem)
        except Exception:
            log.exception('WhatsApp raporu gönderilemedi: mağaza %s, rapor %s', schedule.store_id, schedule.report)
            error = _('Rapor hazırlanamadı.')
    WhatsAppReportLog.objects.create(
        store=schedule.store, report=schedule.report, day=day, phone=mask(schedule.phone), is_test=test,
        is_sent=not error, text=preview, error=error[:500], user=user)
    return not error, error, preview


def check_owner(schedule):
    """Rapor, ayarı kaydeden kişinin yetkisiyle gider; yetkisi kalkınca gönderim de durur."""
    user, spec = schedule.user, REGISTRY.get(schedule.report)
    if spec is None or spec.key not in TYPES:
        raise ReportError(_('Rapor bulunamadı.'))
    if (user is None or not user.is_active or is_store_closed(user) or not can_open(user, spec)
            or schedule.store_id not in [store.pk for store in stores_of(user)]):
        raise ReportError(_('Ayarı kaydeden kullanıcının bu rapor için yetkisi yok. Ayarı yeniden kaydedin.'))


# ── Zamanlama ──

def is_due(schedule, now):
    late = now.hour * 60 + now.minute - schedule.send_at.hour * 60 - schedule.send_at.minute
    return 0 <= late < WINDOW and schedule.sent_day != now.date()


def send_due(now=None):
    """Saati gelen raporları gönderir. Biri hata verirse diğerleri etkilenmez."""
    now = timezone.localtime(now)
    result = {'sent': 0, 'failed': 0}
    for schedule in WhatsAppReportSchedule.objects.filter(is_active=True, store__is_deleted=False).select_related(
            'store', 'user'):
        if not is_due(schedule, now):
            continue
        key = f'kp-wa-report:{schedule.pk}:{now:%Y%m%d}'
        if not cache.add(key, 1, LOCK_SECONDS):
            continue
        try:
            schedule.refresh_from_db(fields=['sent_day', 'is_active'])
            if not schedule.is_active or not is_due(schedule, now):
                continue
            sent, error, _preview = send(schedule, day=now.date())
            changes = {'error': error[:500]}
            if sent:
                changes.update(sent_day=now.date(), sent_at=timezone.now())
            WhatsAppReportSchedule.objects.filter(pk=schedule.pk).update(**changes)
            result['sent' if sent else 'failed'] += 1
        finally:
            cache.delete(key)
    return result
