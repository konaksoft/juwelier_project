"""İşletme Giderleri: elle girilen giderlerin dönem, kategori ve kasa kırılımı."""
from datetime import timedelta

from django.core.exceptions import ValidationError
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import render
from django.urls import path
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.http import require_GET

from apps.accounts.models import Users
from apps.banking.expense_views import _cat_label
from apps.banking.models import BankAccount, ExpenseCategory, IncomeExpenseLedger
from apps.settings.currency import get_store_primary_currency_symbol

from ..engine import ZERO, PeriodError, day_start, dec, parse_period
from ..pages import page_required, pick_store, stores_of
from ..profit import person
from ..views import error

MAX_SHOWN = 500
FILTERS = {'category': 'expense_category_id', 'account': 'related_payment__bank_account_id', 'user': 'created_by_id'}


def entries(store):
    return IncomeExpenseLedger.objects.filter(
        store=store, entry_type=IncomeExpenseLedger.EntryType.OTHER_EXPENSE, parent__isnull=True)


@page_required('expenses')
@require_GET
def index(request):
    store = pick_store(request)
    context = {'store': store, 'stores': stores_of(request.user)}
    if store:
        used = entries(store).order_by()
        accounts = BankAccount.objects.filter(store=store).filter(
            Q(is_deleted=False) | Q(pk__in=used.values('related_payment__bank_account_id'))).order_by('name')
        context.update(
            symbol=get_store_primary_currency_symbol(store),
            # Gider girişi ve kategoriler kullanıcının kendi mağazasını düzenler; başka şubeye bakarken gösterilmez.
            own=store.pk == request.user.store_id,
            categories=[{'id': c.pk, 'name': _cat_label(c.name)}
                        for c in ExpenseCategory.objects.filter(store=store).order_by('name')],
            accounts=accounts,
            users=[{'id': u.pk, 'name': person(u)}
                   for u in Users.objects.filter(pk__in=used.values('created_by_id')).order_by('first_name', 'username')])
    return render(request, 'management/reports/expenses.html', context)


def grouped(rows, key):
    groups = {}
    for row in rows:
        line = groups.setdefault(row[key], {'total': ZERO, 'count': 0, 'name': row['category'], 'color': row['color'],
                                            'icon': row['icon'], 'date': row['day']})
        line['total'] += row['amount']
        line['count'] += 1
    return list(groups.values())


def bar_json(line):
    return {**line, 'total': str(line['total']), 'date': line['date'].strftime('%d.%m.%Y')}


@page_required('expenses')
@require_GET
def data(request):
    store = pick_store(request)
    if store is None:
        return error(_('Kullanıcıya bağlı mağaza bulunamadı.'))
    try:
        start, end = parse_period(request.GET)
    except PeriodError as problem:
        return error(problem)
    queryset = entries(store).filter(created_on__gte=day_start(start), created_on__lt=day_start(end + timedelta(days=1)))
    with_reversed = bool(request.GET.get('reversed'))
    if not with_reversed:
        queryset = queryset.filter(is_reversed=False)
    try:
        for name, field in FILTERS.items():
            if request.GET.get(name):
                queryset = queryset.filter(**{field: request.GET[name]})
        queryset = list(queryset.select_related('expense_category', 'related_payment__bank_account', 'created_by').order_by(
            '-created_on', '-id'))
    except (ValueError, ValidationError):
        return error(_('Süzgeç geçersiz.'))

    rows = []
    for entry in queryset:
        category = entry.expense_category
        account = entry.related_payment.bank_account if entry.related_payment_id else None
        when = timezone.localtime(entry.created_on)
        rows.append({
            'when': when, 'day': when.date(), 'amount': dec(entry.amount_eur), 'reversed': entry.is_reversed,
            'category_id': entry.expense_category_id, 'category': _cat_label(category.name) if category else _('Kategorisiz'),
            'color': (category.color_css if category else '') or '', 'icon': (category.icon if category else '') or '',
            'text': entry.description or '', 'account': account.name if account else '',
            'kind': account.account_type if account else '', 'user': person(entry.created_by)})
    # İptal edilenler listede görünür ama hiçbir toplama girmez.
    counted = [row for row in rows if not row['reversed']]
    total = sum((row['amount'] for row in counted), ZERO)

    def paid_from(cash):
        return str(sum((row['amount'] for row in counted if row['kind'] and (row['kind'] == 'CASH') == cash), ZERO))

    return JsonResponse({
        'result': True, 'start': start.strftime('%d.%m.%Y'), 'end': end.strftime('%d.%m.%Y'),
        'total': str(total), 'count': len(counted), 'average': str(total / len(counted)) if counted else '0',
        'cash': paid_from(True), 'bank': paid_from(False),
        'loose': str(sum((row['amount'] for row in counted if not row['kind']), ZERO)),
        'categories': [bar_json(line) for line in sorted(grouped(counted, 'category_id'), key=lambda line: -line['total'])],
        'days': [bar_json(line) for line in sorted(grouped(counted, 'day'), key=lambda line: line['date'])],
        'all_rows': len(rows),
        'rows': [{'date': row['when'].strftime('%d.%m.%Y %H:%M'), 'category': row['category'], 'text': row['text'],
                  'account': row['account'], 'kind': row['kind'], 'amount': str(row['amount']), 'user': row['user'],
                  'reversed': row['reversed']} for row in rows[:MAX_SHOWN]]})


urlpatterns = [
    path('expenses/', index, name='expenses'),
    path('expenses/data/', data, name='expenses_data'),
]
