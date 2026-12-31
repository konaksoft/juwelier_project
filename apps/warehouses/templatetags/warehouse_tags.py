from django import template

from apps.reports.engine import format_number
from apps.warehouses import scope, stock

register = template.Library()


@register.inclusion_tag('management/warehouses/_switch.html', takes_context=True)
def warehouse_switch(context, css=''):
    """Üst çubuktaki depo seçimi; depolu çalışmayan mağazada görünmez."""
    request = context['request']
    user = request.user
    choices = scope.usable(user, user.store) if user.is_authenticated and user.store_id else []
    return {'choices': choices, 'current': scope.current(request) if choices else None, 'css': css,
            'csrf_token': context.get('csrf_token')}


@register.filter
def amount(row):
    """'3 adet / 12,40 g'"""
    if isinstance(row, dict):
        return stock.amount_text(row['gram'], row['pieces'])
    return stock.amount_text(row.gram, row.pieces)


@register.filter
def num(value):
    return format_number(value, 2)


@register.simple_tag(takes_context=True)
def warehouse_count(context):
    """Depolu çalışan mağazada kullanıcının depo sayısı; kapalıysa 0."""
    user = context['request'].user
    return len(scope.usable(user, user.store)) if user.store_id else 0
