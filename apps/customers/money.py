"""Müşterinin para emaneti ve ana para birimi dışındaki döviz carisi.

Tek defter (`CustomerMoney`), iki sütun: `custody` bizde duran emanet para, `account` döviz carisi (artı: müşteri borçlu).
Satır değiştirilmez ve silinmez; geri alma karşı satır yazar. Ana para birimindeki cari CustomerLedger'da tutulur:
Euro emaneti kasaya alınınca müşterinin alacağı oraya yazılır, iki ayrı Euro bakiyesi oluşmaz.
Emanet para kasaya alınana kadar ne kasada ne de bilançoda görünür.
"""
import uuid
from decimal import Decimal, InvalidOperation

from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Max, Q, Sum
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.http import require_GET, require_POST

from apps.activity_logs.views import write_log
from apps.banking.exchange_rate_service import get_current_fx_rate, get_current_has_rate
from apps.banking.models import BankAccount, CashboxLedger
from apps.customers.models import CustomerMoney, Customers
from apps.customers.services import extract_audit_context
from apps.customers.services.ledger import LedgerService
from apps.roles.decorators import MENU_CUSTODY, MENU_CUSTOMERS, menu_required
from apps.settings.currency import get_store_primary_currency

ZERO, CENT, LIMIT = Decimal('0'), Decimal('0.01'), 200
CURRENCIES = ('EUR', 'USD', 'GBP', 'CHF', 'TRY')
Kind = CustomerMoney.Kind
# İşlem → (emanete etkisi, cariye etkisi, kasaya etkisi)
EFFECTS = {
    Kind.CUSTODY_IN: (1, 0, 0), Kind.CUSTODY_OUT: (-1, 0, 0), Kind.CUSTODY_CASH: (-1, -1, 1),
    Kind.LEND: (0, 1, -1), Kind.COLLECT: (0, -1, 1), Kind.DEBT: (0, 1, 0), Kind.CREDIT: (0, -1, 0),
}


def balances(store, customers=None, until=None):
    """[{customer, currency, custody, account}]; sıfır olanlar yoktur."""
    rows = CustomerMoney.objects.filter(store=store)
    if customers is not None:
        rows = rows.filter(customer__in=customers)
    if until:
        rows = rows.filter(created_on__lt=until)
    return list(rows.values('customer', 'currency').annotate(
        custody=Sum('custody_change'), account=Sum('account_change'), last=Max('created_on'),
    ).exclude(custody=0, account=0).order_by('customer', 'currency'))


def usable_accounts(store):
    return BankAccount.objects.filter(store=store, is_active=True, is_deleted=False,
                                      is_inter_branch_transit_account=False).order_by('name')


def _amount(raw):
    text = (raw or '').strip().replace(' ', '')
    if ',' in text:  # 1.250,50
        text = text.replace('.', '').replace(',', '.')
    try:
        value = Decimal(text)
    except InvalidOperation:
        raise ValidationError(_('Tutarı yazın.'))
    if not value.is_finite() or value != value.quantize(CENT) or not ZERO < value < Decimal('100000000'):
        raise ValidationError(_('Tutar sıfırdan büyük olmalı ve en çok iki ondalık içermelidir.'))
    return value.quantize(CENT)


def _in_primary(store, amount, currency):
    primary = get_store_primary_currency(store)
    rate = Decimal('1') if currency == primary else get_current_fx_rate(currency, store)
    if not rate:
        raise ValidationError(_('%(code)s kuru bulunamadı; tutar çevrilemedi.') % {'code': currency})
    return (amount * Decimal(rate)).quantize(CENT), Decimal(rate)


def _cash(request, store, account, sign, amount, currency, text, process_no, parent=None):
    value, rate = (parent.amount_eur_equivalent, parent.exchange_rate) if parent else _in_primary(store, amount, currency)
    balance = Decimal(str(account.get_balance(currency=currency))) + sign * amount
    return CashboxLedger.objects.create(
        cashbox=account, store=store, amount=amount, currency=currency, amount_eur_equivalent=value, exchange_rate=rate,
        movement_type=CashboxLedger.MovementType.INCOME if sign > 0 else CashboxLedger.MovementType.EXPENSE,
        balance_snapshot=balance.quantize(CENT), process_no=process_no, parent=parent, description=text[:255],
        created_by=request.user, ip_address=request.META.get('REMOTE_ADDR') or None,
        user_agent=(request.META.get('HTTP_USER_AGENT') or '')[:512])


def _main_ledger(request, row, side, value, text, has=None, rate=None):
    """Ana para birimindeki alacak/borç müşterinin asıl carisine yazılır."""
    rate = rate or get_current_has_rate(row.store)
    if not rate:
        raise ValidationError(_('Has kuru bulunamadı; müşteri carisine yazılamadı.'))
    write = LedgerService.write_credit if side < 0 else LedgerService.write_debt
    return write(customer=row.customer, store=row.store, amount_eur=value, exchange_rate_eur=rate,
                 amount_hs=has if has is not None else (value / Decimal(rate)).quantize(Decimal('0.001')),
                 process_no=row.process_no, description=text[:255], audit=extract_audit_context(request))


def _label(row):
    return ' '.join(filter(None, (str(row.get_kind_display()), row.note and f'· {row.note}')))


@transaction.atomic
def book(request, customer, kind, currency, amount, account=None, note='', key=''):
    store = request.user.store
    Customers.objects.select_for_update().get(pk=customer.pk)
    done = CustomerMoney.objects.filter(store=store, request_key=key).first()
    if done:
        return done
    primary = get_store_primary_currency(store)
    if currency not in {*CURRENCIES, primary}:
        raise ValidationError(_('Para birimi geçersiz.'))
    custody, own, cash = EFFECTS[kind]
    main = own and currency == primary
    if main and kind != Kind.CUSTODY_CASH:
        raise ValidationError(_('%(code)s hesabı Cari Detay sekmesinden işlenir.') % {'code': primary})
    if custody < 0:
        held = CustomerMoney.objects.filter(store=store, customer=customer, currency=currency).aggregate(
            total=Sum('custody_change'))['total'] or ZERO
        if amount > held:
            raise ValidationError(_('Emanette %(held)s %(code)s var; daha fazlası çıkarılamaz.') % {
                'held': held, 'code': currency})
    if cash and (account is None or account.currency not in (currency, 'FX')):
        raise ValidationError(_('%(code)s tutan bir kasa seçin.') % {'code': currency})
    if cash < 0 and Decimal(str(account.get_balance(currency=currency))) < amount:
        raise ValidationError(_('Kasada bu kadar para yok.'))
    row = CustomerMoney(
        store=store, customer=customer, kind=kind, currency=currency, amount=amount, note=note[:200],
        custody_change=custody * amount, account_change=ZERO if main else own * amount,
        process_no=f'CM-{uuid.uuid4().hex[:10].upper()}', request_key=key, created_by=request.user)
    if cash:
        row.cash_entry = _cash(request, store, account, cash, amount, currency, f'{customer} · {_label(row)}', row.process_no)
    if main:
        row.ledger_entry = _main_ledger(request, row, own, amount, _label(row))
    row.save()
    write_log(request, 'Cari', f'{customer}: {kind} {amount} {currency} ({row.process_no})')
    return row


@transaction.atomic
def undo(request, row, reason):
    Customers.objects.select_for_update().get(pk=row.customer_id)
    if row.reversal_of_id or CustomerMoney.objects.filter(reversal_of=row).exists():
        raise ValidationError(_('Bu işlem zaten geri alınmış.'))
    if row.custody_change > 0:
        held = CustomerMoney.objects.filter(store=row.store, customer=row.customer, currency=row.currency).aggregate(
            total=Sum('custody_change'))['total'] or ZERO
        if held < row.custody_change:
            raise ValidationError(_('Bu emanetin bir kısmı çıkmış. Önce sonraki çıkışları geri alın.'))
    back = CustomerMoney(
        store=row.store, customer=row.customer, kind=row.kind, currency=row.currency, amount=row.amount,
        custody_change=-row.custody_change, account_change=-row.account_change, process_no=row.process_no,
        note=(reason or '')[:200], reversal_of=row, created_by=request.user)
    text = f'{row.customer} · {_("Geri alındı")}: {_label(row)}'
    if row.cash_entry:
        sign = -1 if row.cash_entry.movement_type == CashboxLedger.MovementType.INCOME else 1
        if sign < 0 and Decimal(str(row.cash_entry.cashbox.get_balance(currency=row.currency))) < row.amount:
            raise ValidationError(_('Kasada bu kadar para yok.'))
        back.cash_entry = _cash(request, row.store, row.cash_entry.cashbox, sign, row.amount, row.currency, text,
                                row.process_no, parent=row.cash_entry)
    if row.ledger_entry:
        entry = row.ledger_entry
        side = 1 if entry.transaction_type == entry.CREDIT else -1
        back.ledger_entry = _main_ledger(request, row, side, entry.amount_eur, text, entry.amount_hs, entry.exchange_rate_eur)
    back.save()
    write_log(request, 'Cari', f'{row.customer}: {row.kind} geri alındı ({row.process_no})')
    return back


def _customer(request, pk):
    return get_object_or_404(Customers, pk=pk, store=request.user.store, is_deleted=False)


def _state(request, customer):
    rows = CustomerMoney.objects.filter(store=request.user.store, customer=customer).select_related(
        'created_by', 'cash_entry__cashbox').order_by('-created_on', '-pk')[:LIMIT]
    undone = set(CustomerMoney.objects.filter(customer=customer, reversal_of__isnull=False).values_list('reversal_of', flat=True))
    return JsonResponse({'result': True, 'balances': [
        {'currency': line['currency'], 'custody': str(line['custody']), 'account': str(line['account'])}
        for line in balances(request.user.store, [customer])], 'rows': [{
            'id': str(row.pk), 'at': timezone.localtime(row.created_on).strftime('%d.%m.%Y %H:%M'), 'no': row.process_no,
            'kind': str(row.get_kind_display()), 'amount': str(row.amount), 'currency': row.currency, 'note': row.note,
            'cash': row.cash_entry.cashbox.name if row.cash_entry else '',
            'who': (row.created_by.get_full_name() or row.created_by.username) if row.created_by else '',
            'reversal': row.reversal_of_id is not None, 'undone': row.pk in undone} for row in rows]})


def panel_context(store):
    primary = get_store_primary_currency(store)
    return {'money_kinds': Kind.choices, 'money_currencies': [primary, *(c for c in CURRENCIES if c != primary)],
            'money_primary': primary, 'money_accounts': usable_accounts(store)}


@login_required(login_url='login')
@menu_required(MENU_CUSTODY, MENU_CUSTOMERS)
@require_GET
def index(request):
    """Mağazadaki bütün para emanetleri ve döviz carileri."""
    store = request.user.store
    query, only = (request.GET.get('q') or '').strip(), request.GET.get('only') or ''
    rows = balances(store)
    if only in ('custody', 'account'):
        rows = [row for row in rows if row[only]]
    people = Customers.objects.filter(store=store, pk__in={row['customer'] for row in rows})
    for word in query.split():
        people = people.filter(Q(first_name__icontains=word) | Q(last_name__icontains=word) | Q(phone__icontains=word))
    people = people.in_bulk()
    rows = [{**row, 'customer': people[row['customer']]} for row in rows if row['customer'] in people]
    rows.sort(key=lambda row: (str(row['customer']).lower(), row['currency']))
    totals = {}
    for row in rows:
        line = totals.setdefault(row['currency'], {'currency': row['currency'], 'custody': ZERO, 'debt': ZERO, 'credit': ZERO})
        line['custody'] += row['custody']
        line['debt' if row['account'] > 0 else 'credit'] += abs(row['account'])
    return render(request, 'management/customers/money.html', {
        'title': _('Para Emaneti ve Döviz Carisi'), 'rows': rows, 'totals': sorted(totals.values(), key=lambda t: t['currency']),
        'query': query, 'only': only, **panel_context(store)})


@login_required(login_url='login')
@menu_required(MENU_CUSTODY, MENU_CUSTOMERS)
@require_GET
def state(request, customer_id):
    return _state(request, _customer(request, customer_id))


@login_required(login_url='login')
@menu_required(MENU_CUSTODY, MENU_CUSTOMERS)
@require_POST
def add(request, customer_id):
    customer, post = _customer(request, customer_id), request.POST
    try:
        if post.get('kind') not in Kind.values:
            raise ValidationError(_('İşlem türünü seçin.'))
        key = (post.get('key') or '').strip()[:64]
        if not key:
            raise ValidationError(_('İstek geçersiz. Pencereyi yeniden açın.'))
        account = None
        if post.get('account'):
            account = next((a for a in usable_accounts(request.user.store) if str(a.pk) == post['account']), None)
        book(request, customer, post['kind'], post.get('currency') or '', _amount(post.get('amount')), account,
             (post.get('note') or '').strip(), key)
    except ValidationError as error:
        return JsonResponse({'result': False, 'error_msg': ' '.join(error.messages)}, status=400)
    return _state(request, customer)


@login_required(login_url='login')
@menu_required(MENU_CUSTODY, MENU_CUSTOMERS)
@require_POST
def reverse_row(request, customer_id, row_id):
    customer = _customer(request, customer_id)
    row = get_object_or_404(CustomerMoney, pk=row_id, customer=customer, store=request.user.store)
    try:
        undo(request, row, (request.POST.get('reason') or '').strip())
    except ValidationError as error:
        return JsonResponse({'result': False, 'error_msg': ' '.join(error.messages)}, status=400)
    return _state(request, customer)
