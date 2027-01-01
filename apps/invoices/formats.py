"""Etkin dilin yazımıyla tutar, yüzde ve miktar metni."""
from django.utils.translation import get_language

from apps.reports.engine import format_number


def eur(value):
    """1234.5 → 1.234,50 € (İngilizcede 1,234.50 €)."""
    return f'{format_number(value, 2)} €'


def plain_number(value, places=3):
    """Sondaki sıfırlar olmadan: 2.500 → 2,5."""
    return format_number(value, places).rstrip('0').rstrip('.,')


def percent_text(text):
    """Türkçede %19, Almanca ve İngilizcede 19 %."""
    return f'%{text}' if (get_language() or '').startswith('tr') else f'{text} %'


def percent(value):
    return percent_text(plain_number(value, 2))
