from django import template

from apps.invoices import formats

register = template.Library()
register.filter('eur', formats.eur)
register.filter('plain_number', formats.plain_number)
register.filter('percent', formats.percent)
