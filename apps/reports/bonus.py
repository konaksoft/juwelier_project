"""Personel primi: prim = personelin dönem kârı × prim oranı.

Kâr, Personel Performansı raporundaki rakamdır. Hesaplanan prim saklanmaz; ödeme yapılınca dönemin rakamları
ödeme kaydında dondurulur. Para hareketini İşletme Giderleri ile aynı kod yazar ve geri alır.
"""
import re
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import translation
from django.utils.translation import gettext as _

from apps.accounts.access import is_store_manager
from apps.accounts.models import Users
from apps.banking.expense_views import EXPENSE, MissingRate, _undo, write_entry
from apps.banking.models import BankAccount, ExpenseCategory, IncomeExpenseLedger
from apps.process.models import Process
from apps.roles.decorators import MENU_BANK, MENU_CASH, has_menu
from apps.settings.language import store_language
from apps.stores.models import Stores

from .engine import ZERO, format_number
from .models import StaffBonusPayment, StaffBonusRate
from .profit import person

CENT = Decimal('0.01')
CATEGORY = 'PRIM'  # Gider kategorisinin kısa kodu


class BonusError(ValueError):
    """Kullanıcıya gösterilen ret. `confirm` ise kullanıcı onaylarsa işlem yapılabilir."""

    def __init__(self, message, confirm=False):
        super().__init__(message)
        self.confirm = confirm


def can_edit(user, store):
    """Oranı mağaza yöneticisi belirler; yalnız çalıştığı mağazada."""
    return user.store_id == store.pk and (user.is_superuser or is_store_manager(user))


def can_pay(user, store):
    return can_edit(user, store) and has_menu(user, MENU_CASH, MENU_BANK)


def number(raw, message):
    """'5', '5,5', '1.250,50' → Decimal, en fazla iki ondalık. '1.250' bin iki yüz ellidir."""
    text = str(raw or '').strip().replace(' ', '')
    if ',' in text or re.fullmatch(r'\d{1,3}(\.\d{3})+', text):
        text = text.replace('.', '').replace(',', '.')
    try:
        value = Decimal(text)
    except InvalidOperation:
        raise BonusError(message) from None
    if not value.is_finite() or abs(value) >= Decimal('1e12') or value != value.quantize(CENT):
        raise BonusError(message)
    return value.quantize(CENT)


def employee_of(store, pk):
    """Bu mağazanın personeli ya da burada işlem yapmış kişi."""
    worked = Process.objects.filter(store=store, employee__isnull=False).order_by().values('employee_id')
    try:
        found = Users.objects.filter(Q(store=store) | Q(pk__in=worked), pk=pk or None).first()
    except (ValidationError, ValueError):
        found = None
    if found is None:
        raise BonusError(_('Personel bu mağazada bulunamadı.'))
    return found


# ── Oran ve hesap ──

def rates_of(store):
    """(genel oran, {personel: özel oran})"""
    rates = dict(StaffBonusRate.objects.filter(store=store).values_list('employee_id', 'rate'))
    return rates.pop(None, ZERO), {str(key): rate for key, rate in rates.items()}


@transaction.atomic
def set_rate(store, employee_id, raw, user):
    """Personelde boş değer özel oranı kaldırır; mağazada 0 yapar."""
    employee = employee_of(store, employee_id) if employee_id else None
    if not str(raw or '').strip():
        if employee:
            StaffBonusRate.objects.filter(store=store, employee=employee).delete()
            return
        raw = '0'
    rate = number(str(raw).replace('%', ''), _('Prim oranı 0 ile 100 arasında, en fazla iki ondalıklı bir sayı olmalıdır.'))
    if not 0 <= rate <= 100:
        raise BonusError(_('Prim oranı 0 ile 100 arasında, en fazla iki ondalıklı bir sayı olmalıdır.'))
    StaffBonusRate.objects.update_or_create(store=store, employee=employee, defaults={'rate': rate, 'updated_by': user})


def bonus_of(profit, rate):
    """Zararda prim 0'dır."""
    return (profit * rate / 100).quantize(CENT, ROUND_HALF_UP) if profit > 0 else ZERO


def active_payments(store):
    return StaffBonusPayment.objects.filter(store=store, entry__is_reversed=False)


def add_bonus(ctx, data):
    """Performans sonucuna oran, prim ve dönem içinde ödenmiş primi ekler."""
    default, custom = rates_of(ctx.store)
    paid = {}
    for key, amount in active_payments(ctx.store).filter(start__gte=ctx.start, end__lte=ctx.end).values_list(
            'employee_id', 'paid'):
        paid[str(key)] = paid.get(str(key), ZERO) + amount
    for line in data['employees']:
        known = line['id'] != 'unknown'
        line['custom_rate'] = line['id'] in custom
        line['rate'] = custom.get(line['id'], default) if known else ZERO
        line['bonus'] = bonus_of(line['profit'], line['rate'])
        line['bonus_paid'] = paid.get(line['id'], ZERO)
    data['summary']['bonus'] = sum((line['bonus'] for line in data['employees']), ZERO)
    data['summary']['bonus_paid'] = sum((line['bonus_paid'] for line in data['employees']), ZERO)
    data['default_rate'] = default
    return data


def period_account(ctx, employee):
    """Personelin dönem hesabı. Dönemle yalnız kısmen çakışan ödeme kalandan düşülmez, ayrıca sayılır."""
    from .screens.staff import Filters, performance
    data = add_bonus(ctx, performance(ctx, Filters({'employee': str(employee.pk)})))
    line = next(iter(data['employees']), None)
    default, custom = rates_of(ctx.store)
    mine = active_payments(ctx.store).filter(employee=employee)
    inside = mine.filter(start__gte=ctx.start, end__lte=ctx.end)
    paid = sum(inside.values_list('paid', flat=True), ZERO)
    bonus = line['bonus'] if line else ZERO
    return {'profit': line['profit'] if line else ZERO, 'rate': custom.get(str(employee.pk), default), 'bonus': bonus,
            'paid': paid, 'rest': max(bonus - paid, ZERO),
            'overlaps': mine.filter(start__lte=ctx.end, end__gte=ctx.start).exclude(pk__in=inside.values('pk')).count()}


# ── Ödeme ──

def accounts_of(ctx):
    """Primin ödenebileceği, mağazanın ana parasıyla çalışan kasa ve banka hesapları."""
    return BankAccount.objects.filter(store=ctx.store, currency=ctx.currency, is_deleted=False, is_active=True,
                                      is_inter_branch_transit_account=False).order_by('name')


def balance_of(ctx, account):
    return Decimal(str(account.get_balance(currency=ctx.currency))).quantize(CENT)


@transaction.atomic
def pay(request, ctx, employee_id, account_id, amount, note='', confirmed=False):
    # Aynı anda gelen ikinci istek kalan primi eski haliyle görmesin.
    Stores.objects.select_for_update().get(pk=ctx.store.pk)
    employee = employee_of(ctx.store, employee_id)
    amount = number(amount, _('Ödenen tutar sıfırdan büyük, en fazla iki ondalıklı bir sayı olmalıdır.'))
    if amount <= 0:
        raise BonusError(_('Ödenen tutar sıfırdan büyük, en fazla iki ondalıklı bir sayı olmalıdır.'))
    try:
        account = accounts_of(ctx).filter(pk=account_id or None).first()
    except (ValidationError, ValueError):
        account = None
    if account is None:
        raise BonusError(_('Ödemenin çıkacağı kasayı seçin.'))
    state = period_account(ctx, employee)
    if not confirmed:
        warnings = []
        if state['overlaps']:
            warnings.append(_('Bu dönemle kısmen çakışan başka bir prim ödemesi var. Aynı satışlara iki kez prim ödenebilir.'))
        if amount > state['rest']:
            warnings.append(_('Tutar bu dönemin kalan priminden fazla (kalan %(rest)s).') % {
                'rest': f'{format_number(state["rest"], 2)} {ctx.symbol}'})
        if amount > balance_of(ctx, account):
            warnings.append(_('"%(account)s" kasası bu ödemeyle eksiye düşer.') % {'account': account.name})
        if warnings:
            raise BonusError(' '.join(warnings), confirm=True)
    category = ExpenseCategory.objects.filter(store=ctx.store, kind=EXPENSE.kind, short_code=CATEGORY).first()
    if category is None:
        with translation.override(store_language(ctx.store)):
            category = ExpenseCategory.objects.create(
                store=ctx.store, kind=EXPENSE.kind, name=_('Personel Primi'), short_code=CATEGORY, icon='bi-coin',
                created_by=request.user)
    note = (note or '').strip()[:120]
    text = f'{person(employee)} · {ctx.start:%d.%m.%Y} – {ctx.end:%d.%m.%Y}' + (f' · {note}' if note else '')
    try:
        entry = write_entry(request, ctx.store, EXPENSE, account=account, category=category, amount=amount, description=text)
    except MissingRate as problem:
        raise BonusError(str(problem)) from None
    return StaffBonusPayment.objects.create(
        store=ctx.store, employee=employee, start=ctx.start, end=ctx.end, profit=state['profit'], rate=state['rate'],
        bonus=state['bonus'], paid=amount, note=note, entry=entry, created_by=request.user)


@transaction.atomic
def cancel(request, store, payment_id):
    """Gider ters kayıtla geri alınır; prim ödemesi listede iptal olarak kalır."""
    try:
        payment = StaffBonusPayment.objects.filter(store=store, pk=payment_id or None).first()
    except (ValidationError, ValueError):
        payment = None
    if payment is None:
        raise BonusError(_('Prim ödemesi bulunamadı.'))
    entry = IncomeExpenseLedger.objects.select_for_update().get(pk=payment.entry_id)
    if entry.is_reversed:
        raise BonusError(_('Bu ödeme zaten iptal edilmiş.'))
    _undo(request, store, EXPENSE, entry)


def history(store, employee=None, limit=200):
    rows = StaffBonusPayment.objects.filter(store=store).select_related(
        'employee', 'created_by', 'entry__related_payment__bank_account')
    if employee:
        rows = rows.filter(employee=employee)
    return [{'id': str(row.pk), 'employee': person(row.employee), 'period': f'{row.start:%d.%m.%Y} – {row.end:%d.%m.%Y}',
             'profit': row.profit, 'rate': row.rate, 'bonus': row.bonus, 'paid': row.paid, 'note': row.note,
             'account': getattr(row.entry.related_payment.bank_account, 'name', ''), 'by': person(row.created_by),
             'at': row.created_on, 'cancelled': row.entry.is_reversed} for row in rows[:limit]]
