from django import template

from apps.accounts import store_context
from apps.reports.pages import PAGES, can_open_page, open_pages

register = template.Library()


@register.simple_tag
def report_menu(user):
    """Üst çubuktaki Raporlar menüsünün satırları."""
    return open_pages(user, menu_only=True) if user.is_authenticated else []


@register.filter
def opens_report(user, key):
    return can_open_page(user, PAGES[key])


@register.simple_tag
def switchable_stores(user):
    """Üst çubuktaki şube seçimi; tek mağazası olanda görünmez."""
    if not user.is_authenticated or not user.store_id:
        return []
    return list(store_context.switchable_stores(user))
