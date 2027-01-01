"""Kasa Yönetimi ekranının yan bilgileri: bugünün hareketi, son hareketler ve satır satır yürüyen bakiye.

Yeni bir para hesabı yoktur; ölçü kasa listesiyle aynıdır (get_bank_balance_qs): onaylı, iptal edilmemiş
ödemeler (mağazanın para biriminde net tutar, dövizde döviz tutarı) ve Payment oluşturmayan defter satırları
(apps.banking.book). Para birimleri birbiriyle toplanmaz.
"""
from datetime import datetime
from decimal import Decimal

from django.contrib.auth.decorators import login_required
from django.db.models import Case, DecimalField, Max, Q, Sum, When
from django.db.models.functions import Coalesce
from django.http import JsonResponse
from django.utils import timezone
from django.utils.translation import gettext as _

from apps.banking.bank_views import (
    _extract_fx_code_from_reference, _get_store, _get_store_primary_currency, get_bank_balance_qs)
from apps.banking.book import INFLOW, OUTFLOW, Movement, book_entries
from apps.banking.models import BankAccount, CashboxLedger
from apps.process.models import Payment

ZERO = Decimal('0')


def chip(qs, name, primary):
    """Liste sekmesi. Döviz bir kasa tipi değil para birimidir; nakit sekmesi yalnız ana para birimini gösterir."""
    if name == 'FX':
        return qs.exclude(currency=primary)
    if name == 'CASH':
        return qs.filter(account_type='CASH', currency=primary)
    return qs.filter(account_type=name) if name in ('BANK', 'POS') else qs


def today_net(store):
    """{kasa: (giriş, çıkış)}; yalnız bugün."""
    return {a.pk: (a.total_in, a.total_out) for a in get_bank_balance_qs(store, since=timezone.localdate())}


def last_dates(store):
    dates = dict(Payment.objects.filter(bank_account__store=store, is_cancelled=False, is_approved=True)
                 .values_list('bank_account').annotate(Max('date')))
    for account, date in book_entries(store).order_by().values_list('cashbox').annotate(Max('created_on')):
        dates[account] = max(dates.get(account, date), date)
    return dates


def effect(primary):
    """Ödemenin kasaya işaretli etkisi."""
    amount = Case(
        When(bank_account__currency=primary, then=Coalesce('net_amount', 'amount')),
        default=Coalesce('currency_amount', 'amount'), output_field=DecimalField(max_digits=15, decimal_places=2))
    return Case(When(is_output=True, then=-amount), default=amount,
                output_field=DecimalField(max_digits=15, decimal_places=2))


def moment(row):
    return row.created_on if isinstance(row, CashboxLedger) else row.date


def running(account, page):
    """{satır: (önceki bakiye, sonraki bakiye)}. Çok dövizli merkez kasada tek bakiye olmadığı için boştur."""
    dates = [moment(row) for row in page if getattr(row, 'is_approved', True)]
    if account.currency == 'FX' or not dates:
        return {}
    first, last = min(dates), max(dates)
    rows = Payment.objects.filter(bank_account=account, is_cancelled=False, is_approved=True)
    sign = effect(_get_store_primary_currency(account.store, default='TRY'))
    entries = book_entries(account.store).filter(cashbox=account, created_on__lte=last)
    balance = rows.filter(date__lt=first).aggregate(s=Sum(sign))['s'] or ZERO
    moves = [(date, str(pk), pk, change) for pk, date, change in rows.filter(
        date__gte=first, date__lte=last).annotate(change=sign).values_list('pk', 'date', 'change')]
    for entry in entries:
        if entry.created_on < first:
            balance += entry.signed_amount
        else:
            moves.append((entry.created_on, str(entry.pk), entry.pk, entry.signed_amount))
    out = {}
    for _date, _order, pk, change in sorted(moves):
        out[pk] = (balance, balance + change)
        balance += change
    return out


def book_rows(account, params, date_from='', date_to='', search=''):
    """Kasa defterinde duran hareketler, ekrandaki süzgeçlerle. Ödeme tipi ve mutabakat bunlarda yoktur."""
    if params.get('payment_type') or params.get('recon_status'):
        return []
    rows = book_entries(account.store).filter(cashbox=account).select_related('created_by')
    for value, lookup in ((date_from, 'created_on__date__gte'), (date_to, 'created_on__date__lte')):
        try:
            rows = rows.filter(**{lookup: datetime.strptime(value, '%Y-%m-%d').date()})
        except ValueError:
            pass
    if params.get('direction') in ('IN', 'OUT'):
        rows = rows.filter(movement_type__in=INFLOW if params['direction'] == 'IN' else OUTFLOW)
    if search:
        rows = rows.filter(Q(process_no__icontains=search) | Q(description__icontains=search))
    return list(rows)


def merged_page(payments, book, column, descending, start, length):
    """Ödemeler ile defter satırlarını tek sırada birleştirip istenen sayfayı verir."""
    end = None if length == -1 else start + length
    if not book:
        return list(payments.order_by(f'-{column}' if descending else column, '-pk' if descending else 'pk')[start:end])
    own = {'date': 'created_on', 'amount': 'amount', 'net_amount': 'amount', 'process_no': 'process_no'}

    def value(entry):
        if column == 'is_output':
            return not entry.is_inflow
        return getattr(entry, own[column]) if column in own else ''

    keys = [((v is not None, v), str(pk), pk, None) for pk, v in payments.values_list('pk', column)]
    keys += [((value(e) is not None, value(e)), str(e.pk), None, e) for e in book]
    keys.sort(key=lambda k: (k[0][0], k[0][1] if k[0][0] else 0, k[1]), reverse=descending)
    keys = keys[start:end]
    loaded = payments.in_bulk([k[2] for k in keys if k[3] is None])
    return [k[3] or loaded[k[2]] for k in keys]


def book_row(entry, balances):
    before, after = balances.get(entry.pk, (None, None))
    transfer = entry.movement_type in (Movement.TRANSFER_IN, Movement.TRANSFER_OUT)
    person = entry.created_by
    return {
        'id': str(entry.pk), 'date': timezone.localtime(entry.created_on).strftime('%d.%m.%Y %H:%M'),
        'date_raw': entry.created_on.isoformat(), 'process_no': entry.process_no or '-', 'payment_type': '',
        'payment_type_display': _('Şube Transferi') if transfer else _('Sipariş Ödemesi'),
        'amount': str(entry.amount), 'amount_eur': str(entry.amount_eur_equivalent), 'net_amount': str(entry.amount),
        'commission_amount': '0', 'commission_rate': '', 'currency_amount': str(entry.amount), 'exchange_rate': None,
        'before': None if before is None else str(before), 'after': None if after is None else str(after),
        'is_approved': True, 'is_output': not entry.is_inflow, 'direction': 'IN' if entry.is_inflow else 'OUT',
        'reconciliation_status': 'NOT_REQUIRED',
        'reconciliation_display': str(Payment.ReconciliationStatus.NOT_REQUIRED.label),
        'customer_name': '-', 'installment': 1, 'reference': f'[{entry.currency}]', 'notes': entry.description or '',
        'performed_by_name': f'{person.first_name} {person.last_name}'.strip() if person else '-', 'is_transfer': False,
    }


@login_required(login_url='login')
def cash_board(request):
    store = _get_store(request)
    if not store:
        return JsonResponse({'result': False})
    primary = _get_store_primary_currency(store, default='TRY')
    accounts = BankAccount.objects.filter(store=store, is_deleted=False, is_inter_branch_transit_account=False)
    today = {kind: [ZERO, ZERO] for kind in ('CASH', 'BANK', 'POS')}
    for account in get_bank_balance_qs(store, since=timezone.localdate()).filter(is_active=True, currency=primary):
        if account.account_type in today:
            today[account.account_type][0] += account.total_in
            today[account.account_type][1] += account.total_out
    limit = 50 if request.GET.get('all') else 8
    recent = [{
        'account_id': str(p.bank_account_id), 'account': p.bank_account.name, 'process_no': p.process_no or '',
        'type': str(p.get_payment_type_display()), 'at': p.date, 'change': str(p.change),
        'currency': (_extract_fx_code_from_reference(p.reference) or '') if p.bank_account.currency == 'FX'
        else p.bank_account.currency,
    } for p in Payment.objects.filter(bank_account__in=accounts, is_cancelled=False, is_approved=True)
        .select_related('bank_account').annotate(change=effect(primary)).order_by('-date', '-pk')[:limit]]
    recent += [{
        'account_id': str(e.cashbox_id), 'account': e.cashbox.name, 'process_no': e.process_no or '',
        'type': book_row(e, {})['payment_type_display'], 'at': e.created_on, 'change': str(e.signed_amount),
        'currency': e.currency,
    } for e in book_entries(store).filter(cashbox__in=accounts).select_related('cashbox', 'created_by')
        .order_by('-created_on')[:limit]]
    recent = sorted(recent, key=lambda row: row['at'], reverse=True)[:limit]
    for row in recent:
        row['date'] = timezone.localtime(row.pop('at')).strftime('%d.%m.%Y %H:%M')
    return JsonResponse({
        'result': True,
        'counts': {name: chip(accounts, name, primary).count() for name in ('ALL', 'BANK', 'POS', 'CASH', 'FX')},
        'today': {kind: {'in': str(i), 'out': str(o), 'net': str(i - o)} for kind, (i, o) in today.items()},
        'recent': recent,
    })
