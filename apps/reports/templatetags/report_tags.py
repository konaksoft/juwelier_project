from django import template

from apps.reports.pages import PAGES, can_open_page, open_pages

register = template.Library()


@register.simple_tag
def report_menu(user):
    """Üst çubuktaki Raporlar menüsünün satırları."""
    return open_pages(user, menu_only=True) if user.is_authenticated else []


@register.filter
def opens_report(user, key):
    return can_open_page(user, PAGES[key])
