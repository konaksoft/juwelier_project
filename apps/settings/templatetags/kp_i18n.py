"""Çeviri yardımcıları.

{% tjs "Metin" %}  → çevrilmiş metni JS dizesi içine güvenle koyar (escapejs).
{% kp_js_locale %} → etkin dile göre 'tr-TR' / 'de-DE' / 'en-GB'.
"""
from django import template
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
