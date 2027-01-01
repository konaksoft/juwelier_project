"""Çeviri yardımcıları.

{% tjs "Metin" %}  → çevrilmiş metni JS dizesi içine güvenle koyar (escapejs).
{% kp_js_locale %} → etkin dile göre 'tr-TR' / 'de-DE' / 'en-GB'.
"""
import re

from django import template
from django.utils.safestring import SafeData, mark_safe
from django.utils.html import escapejs
from django.utils.translation import get_language, gettext

from apps.settings.language import JS_LOCALES

register = template.Library()


@register.simple_tag
def tjs(text):
    return escapejs(gettext(text))


@register.simple_tag
def kp_js_locale():
    return JS_LOCALES.get((get_language() or 'de').split('-')[0], 'de-DE')


_TR_NUM_RE = re.compile(
    r'(?P<pre>\s*[^\d\s,.\-]{0,3}\s*)'
    r'(?P<num>-?\d{1,3}(?:\.\d{3})+(?:,\d+)?|-?\d+,\d+)'
    r'(?P<post>\s*[^\d\s,.]{0,4}\s*)'
)


@register.filter
def kp_num(value):
    """Sunucuda Türkçe biçimlenmiş sayıyı (1.234,56) İngilizcede 1,234.56 gösterir.

    Türkçe ve Almancada değeri hiç değiştirmez. Sayıya benzemeyen metinler aynen döner.
    """
    if value is None or get_language() != 'en' or not isinstance(value, str):
        return value
    m = _TR_NUM_RE.fullmatch(value)
    if not m:
        return value
    num = m.group('num').replace('.', '\x00').replace(',', '.').replace('\x00', ',')
    out = m.group('pre') + num + m.group('post')
    return mark_safe(out) if isinstance(value, SafeData) else out


@register.filter
def kp_plain(value):
    """Noktalı ham sayıyı (1234.5) sayfa dilinde yazar: 1.234,5 ya da 1,234.5."""
    from decimal import Decimal, InvalidOperation
    from django.utils.formats import number_format
    try:
        return number_format(Decimal(str(value)), force_grouping=True)
    except InvalidOperation:
        return value


_TR_NUM_IN_TEXT_RE = re.compile(r'(?<![\d.,])-?\d{1,3}(?:\.\d{3})*,\d+(?![\d.,])')


@register.filter
def kp_nums(value):
    """Metin içindeki Türkçe ondalıklı tutarları (Nakit 84,78 · Havale 1.200,00) İngilizcede çevirir."""
    if value is None or get_language() != 'en' or not isinstance(value, str):
        return value
    out = _TR_NUM_IN_TEXT_RE.sub(
        lambda m: m.group(0).replace('.', '\x00').replace(',', '.').replace('\x00', ','), value)
    return mark_safe(out) if isinstance(value, SafeData) else out
