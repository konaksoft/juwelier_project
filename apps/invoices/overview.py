"""Fatura özeti: seçilen dönemde kesilen faturaların tutarı, dağılımı ve açık alacaklar."""
import uuid
from datetime import timedelta
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db.models import Count, Q, Sum
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.utils.translation import gettext as _

from apps.invoices import listing
from apps.invoices.models import Invoice

ZERO = Decimal('0')
PRESETS = (7, 30, 90, 365)
DAILY = 92  # daha uzun dönem aylara bölünür
LISTED = 10
ISSUED = Invoice.Status.ISSUED


def chosen_period(params):
    """(ilk gün, son gün). Boşsa son 30 gün."""
    today = timezone.localdate()
    if params.get('from') or params.get('to'):
        try:
            start, end = (parse_date(params.get(name) or '') for name in ('from', 'to'))
        except ValueError:
            start = end = None
        if not start or not end:
            raise ValidationError(_('Geçersiz tarih.'))
        if start > end:
            raise ValidationError(_('Başlangıç tarihi, bitiş tarihinden sonra olamaz!'))
        if (end - start).days > 3 * 366:
            raise ValidationError(_('En fazla 3 yıllık dönem seçilebilir.'))
        return start, end
    days = int(params['days']) if params.get('days') in map(str, PRESETS) else 30
    return today - timedelta(days=days - 1), today


def _bars(rows, start, end):
    daily = (end - start).days < DAILY
    sums = {}
    for day, total in rows.values_list('issue_date').annotate(t=Sum('total')).order_by('issue_date'):
        key = day if daily else day.replace(day=1)
        sums[key] = sums.get(key, ZERO) + total
    keys, day = [], start if daily else start.replace(day=1)
    while day <= end:
        keys.append(day)
        day = day + timedelta(days=1) if daily else (day + timedelta(days=32)).replace(day=1)
    top = max([*sums.values(), Decimal('1')])
    return [{'label': f'{key:%d.%m.%Y}' if daily else f'{key:%m.%Y}', 'total': sums.get(key, ZERO),
             'height': int(max(sums.get(key, ZERO), ZERO) * 100 / top)} for key in keys]


def _shares(groups):
    top = max([*(g['count'] for g in groups), 1])
    return [{**g, 'width': g['count'] * 100 // top} for g in groups]


def build(user, params):
    start, end = chosen_period(params)
    scope = listing.visible_invoices(user).defer('pdf', 'xml')
    if params.get('store'):
        try:
            scope = scope.filter(store_id=uuid.UUID(params['store']))
        except ValueError:
            raise ValidationError(_('Geçersiz filtre.'))
    issued = scope.filter(issue_date__range=(start, end))
    # İptal edilen fatura ile iptal faturası birbirini götürür; iade faturası eksi tutarla düşer
    valid = issued.filter(status=ISSUED, kind__in=(Invoice.Kind.INVOICE, Invoice.Kind.CORRECTION))
    sums = valid.aggregate(net=Sum('total_net'), vat=Sum('total_vat'), total=Sum('total'),
                           count=Count('pk', filter=Q(kind=Invoice.Kind.INVOICE)))
    waiting = [i for i in scope.filter(status=ISSUED, kind=Invoice.Kind.INVOICE).select_related('store')
               .prefetch_related(listing.CORRECTIONS).order_by('due_date', 'issue_date') if i.open_amount > 0]
    today = timezone.localdate()
    for invoice in waiting:
        invoice.late = bool(invoice.due_date and invoice.due_date < today)
    methods, kinds = dict(Invoice.PaymentMethod.choices), dict(Invoice.Kind.choices)
    by_method = [{'label': methods.get(m, m), 'count': n, 'total': t} for m, n, t in valid.filter(
        kind=Invoice.Kind.INVOICE).values_list('payment_method').annotate(n=Count('pk'), t=Sum('total')).order_by('-n')]
    by_kind = [{'label': kinds.get(k, k), 'count': n, 'total': t} for k, n, t in issued.exclude(
        status=Invoice.Status.DRAFT).values_list('kind').annotate(n=Count('pk'), t=Sum('total')).order_by('-n')]
    return {
        'start': start, 'end': end, 'sums': {k: v or 0 for k, v in sums.items()}, 'bars': _bars(valid, start, end),
        'drafts': scope.filter(status=Invoice.Status.DRAFT).count(), 'by_method': _shares(by_method),
        'by_kind': _shares(by_kind), 'open_total': sum((i.open_amount for i in waiting), ZERO), 'open_count': len(waiting),
        'late_total': sum((i.open_amount for i in waiting if i.late), ZERO), 'waiting': waiting[:LISTED],
        'latest': scope.exclude(status=Invoice.Status.DRAFT).order_by('-issued_at')[:LISTED]}
