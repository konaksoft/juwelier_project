import re

from django import template
from django.utils.html import escape
from django.utils.safestring import mark_safe

register = template.Library()

# Sistem kayıtlarında kullanılan sabit biçim etiketleri (kaçışlanmış halleriyle)
_LOG_TAG = re.compile(r'&lt;(/?(?:i|strong|small|br))((?: class=&#x27;[\w\s-]*&#x27;)?)&gt;')


@register.filter
def support_log(message):
    """Sistem kaydını basar: yalnız kendi biçim etiketlerimiz çalışır, kullanıcı metni yazı olarak kalır."""
    return mark_safe(_LOG_TAG.sub(
        lambda m: f"<{m[1]}{m[2].replace('&#x27;', chr(39))}>", escape(message or '')))
