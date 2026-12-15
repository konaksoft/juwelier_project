"""Emanetin nakit/döviz karşılığı müşteriye ödenir: kasadan çıkış yazılır.

Her emanet çıkış satırının kendi ödemesi vardır (Payment.reference ile bağlı);
satır iptal edilince yalnız onun parası kasaya geri girer. Cari hesaba
dokunulmaz: emanet bakiyesi düşer, karşılığı kasadan ödenmiştir.
"""
from decimal import Decimal, ROUND_HALF_UP

from django.utils import timezone

from apps.banking.exchange_rate_service import get_current_has_rate
from apps.banking.models import CashboxLedger
from apps.customers.services.collection import quote_payment
from apps.customers.services.exceptions import InvalidLedgerStateError
from apps.process.models import Payment
from apps.stores.services import compute_store_has_tl

_CENT = Decimal('0.01')


def _reference(custody_out):
    return f'EMANET-{custody_out.pk}'


def _write_movement(*, payment, movement_type, description, audit, parent=None):
    register = payment.bank_account
    currency = (register.currency or 'TRY').upper()
    amount = payment.currency_amount or payment.amount
    sign = 1 if movement_type == CashboxLedger.MovementType.INCOME else -1
    return CashboxLedger.objects.create(
        cashbox=register, store=register.store, movement_type=movement_type,
        amount=amount, currency=currency, amount_eur_equivalent=payment.amount,
        exchange_rate=payment.exchange_rate,
        balance_snapshot=register.get_balance(currency=currency) + sign * amount,
        related_payment=payment, parent=parent, process_no=payment.process_no,
        description=description[:255], created_by=audit.get('actor'),
        ip_address=audit.get('ip_address'), user_agent=audit.get('user_agent') or '',
    )


def pay_custody_outs(*, outs, bank_account, amount, currency, audit):
    """Tutarı emanet çıkış satırlarına Has ağırlığıyla dağıtıp kasadan öder."""
    quote = quote_payment(
        amount=amount, currency=currency, store=outs[0].store, bank_account=bank_account)
    total_hs = sum(out.amount_hs for out in outs)
    rate = max(compute_store_has_tl(outs[0].store)[1], get_current_has_rate(outs[0].store) or Decimal('0'))
    limit = (total_hs * rate * Decimal('1.10')).quantize(_CENT, ROUND_HALF_UP)
    if rate > 0 and quote.amount_base > limit:
        raise InvalidLedgerStateError(
            f'Ödeme tutarı emanetin güncel değerinden ({limit}) fazla olamaz.')
    left, payments = Decimal(amount).quantize(_CENT, ROUND_HALF_UP), []
    for index, out in enumerate(outs, 1):
        share = left if index == len(outs) else (
            Decimal(amount) * out.amount_hs / total_hs).quantize(_CENT, ROUND_HALF_UP)
        left -= share
        if share <= 0:
            continue
        payment = Payment(
            process_no=out.process_no, payment_type=quote.payment_type,
            amount=(share * (quote.fx_rate or 1)).quantize(_CENT, ROUND_HALF_UP),
            currency_amount=share if quote.fx_rate else None, exchange_rate=quote.fx_rate,
            date=timezone.now(), is_output=True, is_approved=True,
            reference=_reference(out), bank_account=bank_account,
            reconciliation_status=quote.reconciliation_status,
            performed_by=audit.get('actor'), notes=f'Emanet karşılığı ödeme — {out.customer}',
        )
        payment.clean()
        payment.save()
        _write_movement(
            payment=payment, movement_type=CashboxLedger.MovementType.EXPENSE, audit=audit,
            description=f'Emanet karşılığı ödeme ({quote.label}) — {out.customer}')
        payments.append(payment)
    return payments


def reverse_custody_payout(*, custody_out, audit, reason):
    """İptal edilen emanet çıkışının parasını kasaya geri yazar (bir kez)."""
    payments = Payment.objects.select_for_update(of=('self',)).select_related('bank_account').filter(
        reference=_reference(custody_out), process_no=custody_out.process_no, is_cancelled=False,
        bank_account__store=custody_out.store)
    for payment in payments:
        original = CashboxLedger.objects.filter(
            related_payment=payment, movement_type=CashboxLedger.MovementType.EXPENSE).first()
        # REVERSAL satırı bakiyede her zaman çıkış sayılır; çıkışın iadesi giriş yazılır.
        _write_movement(
            payment=payment, movement_type=CashboxLedger.MovementType.INCOME, parent=original,
            audit=audit, description=f'İPTAL: Emanet karşılığı ödeme — {reason}')
        payment.is_cancelled = True
        payment.cancelled_at = timezone.now()
        payment.save(update_fields=['is_cancelled', 'cancelled_at'])
