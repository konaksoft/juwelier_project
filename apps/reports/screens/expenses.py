"""Gelir-Gider: elle girilen gelir ve giderlerin dönem, kategori ve kasa kırılımı."""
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

from apps.roles.decorators import MENU_CASH, has_menu

from ..engine import ZERO, PeriodError, day_start, dec, parse_period
from ..pages import page_required, pick_store, stores_of
from ..profit import person
from ..views import error

MAX_SHOWN = 500
FILTERS = {'category': 'expense_category_id', 'account': 'related_payment__bank_account_id', 'user': 'created_by_id'}


Entry = IncomeExpenseLedger.EntryType
KINDS = {'expense': (Entry.OTHER_EXPENSE,), 'income': (Entry.OTHER_INCOME,), 'all': (Entry.OTHER_INCOME, Entry.OTHER_EXPENSE)}


def pick_kind(request):
    kind = request.GET.get('kind')
    return kind if kind in KINDS else 'expense'


def entries(store, kind):
    # Kasa fazlası da OTHER_INCOME yazar ama cari harekete bağlıdır; elle girilmemiştir.
    return IncomeExpenseLedger.objects.filter(
        store=store, entry_type__in=KINDS[kind], parent__isnull=True).exclude(
        entry_type=Entry.OTHER_INCOME, related_customer_ledger__isnull=False)


@page_required('expenses')
@require_GET
def index(request):
    store = pick_store(request)
    kind = pick_kind(request)
    context = {'store': store, 'stores': stores_of(request.user), 'kind': kind}
    if store:
        used = entries(store, kind).order_by()
        accounts = BankAccount.objects.filter(store=store).filter(
            Q(is_deleted=False) | Q(pk__in=used.values('related_payment__bank_account_id'))).order_by('name')
        context.update(
            symbol=get_store_primary_currency_symbol(store),
            # Gider girişi ve kategoriler kullanıcının kendi mağazasını düzenler; başka şubeye bakarken gösterilmez.
            own=store.pk == request.user.store_id and has_menu(request.user, MENU_CASH),
            categories=[{'id': c.pk, 'name': _cat_label(c.name), 'kind': c.kind}
                        for c in ExpenseCategory.objects.filter(store=store).order_by('name')
                        if kind == 'all' or c.kind.lower() == kind],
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
        line['income'] = row['income']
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
    kind = pick_kind(request)
    queryset = entries(store, kind).filter(created_on__gte=day_start(start), created_on__lt=day_start(end + timedelta(days=1)))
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
        income = entry.entry_type == Entry.OTHER_INCOME
        # Ortak görünümde gider eksi sayılır; tek yönlü görünümde tutar olduğu gibi kalır.
        amount = -dec(entry.amount_eur) if kind == 'all' and not income else dec(entry.amount_eur)
        head = category.name if category else 'Kategorisiz'
        text = entry.description or ''
        rows.append({
            'id': str(entry.pk), 'income': income, 'group': (income, entry.expense_category_id),
            'account_id': str(account.pk) if account else '', 'raw': str(entry.related_payment.amount) if account else '',
            'note': text[len(head) + 2:] if text.startswith(head + ': ') else '' if text == head else text,
            'when': when, 'day': when.date(), 'amount': amount, 'reversed': entry.is_reversed,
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
        'income': str(sum((row['amount'] for row in counted if row['income']), ZERO)),
        'expense': str(sum((abs(row['amount']) for row in counted if not row['income']), ZERO)),
        'loose': str(sum((row['amount'] for row in counted if not row['kind']), ZERO)),
        'categories': [bar_json(line) for line in sorted(grouped(counted, 'group'), key=lambda line: -abs(line['total']))],
        'days': [bar_json(line) for line in sorted(grouped(counted, 'day'), key=lambda line: line['date'])],
        'all_rows': len(rows),
        'rows': [{'date': row['when'].strftime('%d.%m.%Y %H:%M'), 'category': row['category'], 'text': row['text'],
                  'account': row['account'], 'kind': row['kind'], 'amount': str(row['amount']), 'user': row['user'],
                  'reversed': row['reversed'], 'id': row['id'], 'income': row['income'], 'raw': row['raw'],
                  'note': row['note'], 'category_id': row['category_id'], 'account_id': row['account_id']} for row in rows[:MAX_SHOWN]]})


urlpatterns = [
    path('expenses/', index, name='expenses'),
    path('expenses/data/', data, name='expenses_data'),
]
