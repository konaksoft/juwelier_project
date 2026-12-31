"""Müşteriler arası virman: bir müşterinin alacağını ya da borcunu başka müşteriye devretme.

Yeni tablo yoktur. Ortak ``CVR-…`` numaralı iki CustomerLedger satırı yazılır:
    alacak devri : kaynak DEBT   · hedef CREDIT
    borç devri   : kaynak CREDIT · hedef DEBT
İki müşterinin toplam has ve Euro bakiyesi değişmez; kasa, stok ve kâr etkilenmez.
Euro karşılığı kaynağın kendi oranıyla taşınır, günün kuruyla değil; yoksa tam
devirde kaynakta Euro artığı kalırdı.
İptal ve iptal onayı iki satıra birlikte uygulanır (``legs``).
"""
import hashlib
from decimal import Decimal

from django.db import transaction
from django.utils.translation import gettext as _

from apps.banking.exchange_rate_service import get_current_has_rate
from apps.customers.models import CustomerLedger, Customers
from apps.customers.services.exceptions import LedgerError
from apps.customers.services.ledger import LedgerService

PREFIX = 'CVR-'
GRAM = Decimal('0.001')
CENT = Decimal('0.01')


class VirmanError(LedgerError):
    error_code = 'CUSTOMER_VIRMAN'


def is_virman(process_no) -> bool:
    return (process_no or '').startswith(PREFIX)


def name_of(customer) -> str:
    return f"{customer.first_name or ''} {customer.last_name or ''}".strip() or _('(İsimsiz)')


def legs(entry) -> list:
    """Virmanın iki satırı; virman değilse yalnız satırın kendisi."""
    if not is_virman(entry.process_no):
        return [entry]
    kinds = ([CustomerLedger.REVERSAL] if entry.transaction_type == CustomerLedger.REVERSAL
             else [CustomerLedger.DEBT, CustomerLedger.CREDIT])
    return list(CustomerLedger.objects.filter(
        process_no=entry.process_no, store_id=entry.store_id, transaction_type__in=kinds))


def _face(hs, eur) -> dict:
    return {'hs': str(hs), 'eur': str(eur)}


def plan(*, source, target, store, amount) -> dict:
    """Doğrular ve önce/sonra bakiyeleri verir. Önizleme ve kayıt bunu kullanır."""
    if target is None:
        raise VirmanError(_('Aktarılacak müşteriyi seçin.'))
    if source.pk == target.pk:
        raise VirmanError(_('Aynı müşteriye aktarım yapılamaz.'))
    if not target.is_active:
        raise VirmanError(_('Seçilen müşteri pasif; aktarım yapılamaz.'))
    balance, balance_eur = Decimal(source.balance_hs), Decimal(source.balance_eur)
    if balance == 0:
        raise VirmanError(_('Bu müşterinin aktarılacak has bakiyesi yok.'))
    if amount is None or not amount.is_finite() or amount.quantize(GRAM) <= 0:
        raise VirmanError(_('Aktarılacak tutarı yazın.'))
    amount = amount.quantize(GRAM)
    if amount > abs(balance):
        raise VirmanError(_('Aktarılacak tutar müşterinin bakiyesinden büyük olamaz.'))

    if balance * balance_eur > 0:
        eur = (abs(balance_eur) if amount == abs(balance)
               else (abs(balance_eur) * amount / abs(balance)).quantize(CENT))
    else:  # has ve Euro yönü tutmuyor: kaynağın oranı kullanılamaz
        eur = (amount * (get_current_has_rate(store) or Decimal('0'))).quantize(CENT)

    receivable = balance < 0  # müşteri alacaklı
    sign = 1 if receivable else -1
    target_hs, target_eur = Decimal(target.balance_hs), Decimal(target.balance_eur)
    return {
        'amount': amount, 'eur': eur, 'receivable': receivable,
        'source_before': (balance, balance_eur),
        'source_after': (balance + sign * amount, balance_eur + sign * eur),
        'target_before': (target_hs, target_eur),
        'target_after': (target_hs - sign * amount, target_eur - sign * eur),
    }


def payload(result, source, target) -> dict:
    return {
        'amount': str(result['amount']), 'eur': str(result['eur']),
        'receivable': result['receivable'],
        'source': {'name': name_of(source), 'before': _face(*result['source_before']),
                   'after': _face(*result['source_after'])},
        'target': {'name': name_of(target), 'before': _face(*result['target_before']),
                   'after': _face(*result['target_after'])},
    }


@transaction.atomic
def create(*, source, target, store, amount, expected, request_key, audit, note='') -> dict:
    """``expected``: ekranda görülen kaynak bakiyesi; kilit altında farklıysa yazılmaz.
    ``request_key``: aynı isteğin tekrarı ikinci fiş açmaz."""
    if target is None:
        raise VirmanError(_('Aktarılacak müşteriyi seçin.'))
    if not request_key:
        raise VirmanError(_('İstek geçersiz. Pencereyi yeniden açın.'))
    # Sabit sıra: ters yönlü iki eşzamanlı virman birbirini kilitlemesin.
    locked = {c.pk: c for c in Customers.objects.select_for_update()
              .filter(pk__in=[source.pk, target.pk]).order_by('pk')}
    source, target = locked[source.pk], locked[target.pk]

    seed = f'{store.pk}|{source.pk}|{request_key}'
    process_no = PREFIX + hashlib.sha256(seed.encode()).hexdigest()[:12].upper()
    if CustomerLedger.objects.filter(process_no=process_no).exists():
        return {'process_no': process_no, 'duplicate': True}

    result = plan(source=source, target=target, store=store, amount=amount)
    if expected != result['source_before'][0]:
        raise VirmanError(_('Bakiye siz ekrandayken değişti. Pencereyi kapatıp yeniden açın.'))

    tail = f' · {note.strip()[:180]}' if note.strip() else ''
    rate = (result['eur'] / result['amount']).quantize(Decimal('0.000001'))
    common = dict(store=store, amount_hs=result['amount'], amount_eur=result['eur'],
                  exchange_rate_eur=rate, process_no=process_no, audit=audit)
    write_source, write_target = LedgerService.write_debt, LedgerService.write_credit
    if not result['receivable']:
        write_source, write_target = write_target, write_source
    write_source(customer=source, description=_('Virman: %(name)s müşterisine aktarıldı') % {
        'name': name_of(target)} + tail, **common)
    write_target(customer=target, description=_('Virman: %(name)s müşterisinden aktarıldı') % {
        'name': name_of(source)} + tail, **common)
    return {'process_no': process_no, 'duplicate': False, **payload(result, source, target)}
