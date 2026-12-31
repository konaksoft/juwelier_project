"""Depolar arası geçiş: ürün, hurda ve kasa parası aynı fişte.

Mal ve para, geçiş tamamlanınca yer değiştirir. Kullanıcı iki depoyu da kullanabiliyorsa geçiş hemen tamamlanır;
yalnız çıkan depoyu kullanıyorsa karşı taraf teslim alır, yalnız gireni kullanıyorsa çıkan taraf talebi onaylar.
Mağaza toplam stoğu değişmediği için stok defterine satır yazılmaz; para geçişi kasalarda virman olarak görünür.
"""
import uuid
from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Max
from django.utils import timezone
from django.utils.translation import gettext as _

from apps.banking.models import BankAccount
from apps.products.models import Products
from apps.stock_management.models import StockSnapshot
from apps.stores.models import Stores
from apps.warehouses import scope, stock
from apps.warehouses.models import Warehouse, WarehouseStock, WarehouseTransfer, WarehouseTransferItem

ZERO = Decimal('0')
Status = WarehouseTransfer.Status
LIMIT = Decimal('99999999')


def number(text, places):
    """Formdaki sayı; boşsa sıfır."""
    try:
        value = Decimal(str(text or '0').strip().replace(',', '.'))
        if not value.is_finite() or not 0 <= value <= LIMIT:
            raise InvalidOperation
    except InvalidOperation:
        raise ValidationError(_('Geçerli bir miktar yazın.'))
    return value.quantize(Decimal(1).scaleb(-places))


def base_currency(store):
    from apps.banking.bank_views import _get_store_primary_currency
    return _get_store_primary_currency(store, default='EUR')


def balances(store):
    """{hesap kimliği: {para birimi: bakiye}}; yalnız nakit kasalar."""
    from apps.banking.bank_views import _get_fx_breakdown, get_bank_balance_qs
    result = {}
    for account in cash_accounts(store, get_bank_balance_qs(store)):
        if account.currency == 'FX':
            result[account.pk] = {c: Decimal(str(v)) for c, v in (_get_fx_breakdown(account) or {}).items()}
        else:
            result[account.pk] = {account.currency: (account.total_in or ZERO) - (account.total_out or ZERO)}
    return result


def cash_accounts(store, accounts=None):
    accounts = BankAccount.objects.filter(store=store) if accounts is None else accounts
    return accounts.filter(account_type='CASH', is_active=True, is_deleted=False, is_inter_branch_transit_account=False)


def _belongs(account, warehouse):
    return account.warehouse_id == (None if warehouse.is_main else warehouse.pk)


def _product_line(store, line):
    product = Products.objects.filter(pk=line.get('product'), is_deleted=False, is_currency=False,
                                      stock_snapshots__store=store).first()
    if product is None:
        raise ValidationError(_('Ürün bulunamadı.'))
    pieces = number(line.get('pieces'), 0)
    item = WarehouseTransferItem(product=product, gram=number(line.get('gram'), 4), pieces=int(pieces))
    if not item.gram and not item.pieces:
        raise ValidationError(_('"%(product)s" için miktar yazın.') % {'product': product.name})
    return item


def _cash_line(store, source, target, line):
    accounts = {str(a.pk): a for a in cash_accounts(store)}
    giver, taker = accounts.get(str(line.get('source_account'))), accounts.get(str(line.get('target_account')))
    if giver is None or taker is None or not _belongs(giver, source) or not _belongs(taker, target):
        raise ValidationError(_('Kasa seçimi depolarla uyuşmuyor.'))
    if giver.currency != taker.currency:
        raise ValidationError(_('İki kasanın para birimi aynı olmalı.'))
    currency = (line.get('currency') or '').strip().upper()[:10] if giver.currency == 'FX' else giver.currency
    if not currency:
        raise ValidationError(_('Para birimini seçin.'))
    amount = number(line.get('amount'), 2)
    if not amount:
        raise ValidationError(_('Tutar yazın.'))
    return WarehouseTransferItem(source_account=giver, target_account=taker, currency=currency, amount=amount)


@transaction.atomic
def create(user, source, target, products=(), cash=(), note=''):
    store = source.store
    if source.pk == target.pk or target.store_id != store.pk:
        raise ValidationError(_('İki farklı depo seçin.'))
    mine = {w.pk for w in scope.usable(user, store)}
    gives, takes = source.pk in mine, target.pk in mine
    if not gives and not takes:
        raise ValidationError(_('Bu depolar için yetkiniz yok.'))
    if cash and not gives:
        raise ValidationError(_('Para talep edilemez; parayı kasanın bulunduğu depo gönderir.'))
    items = [_product_line(store, line) for line in products] + [_cash_line(store, source, target, c) for c in cash]
    if not items:
        raise ValidationError(_('En az bir ürün ya da tutar ekleyin.'))
    if len({i.product_id for i in items if i.product_id}) != sum(1 for i in items if i.product_id):
        raise ValidationError(_('Aynı ürün listede iki kez var.'))
    transfer = _new(store, source, target, Status.SENT if gives else Status.REQUESTED, user, note)
    for item in items:
        item.transfer = transfer
        item.save()
    check(transfer)
    if gives and takes:
        _complete(transfer, user)
    return transfer


def _new(store, source, target, status, user, note, **extra):
    Stores.objects.select_for_update().get(pk=store.pk)  # numara sırası
    last = WarehouseTransfer.objects.filter(store=store).aggregate(m=Max('number'))['m'] or 0
    return WarehouseTransfer.objects.create(store=store, number=last + 1, source=source, target=target, status=status,
                                            created_by=user, note=(note or '').strip()[:255], **extra)


def check(transfer):
    """Çıkan depoda mal ve para yetiyor mu? Yetmeyen ilk satırda hata verir."""
    items = list(transfer.items.select_related('product', 'source_account'))
    held = stock.quantities(transfer.store, transfer.source, [i.product_id for i in items if i.product_id])
    for item in items:
        if item.product_id:
            gram, pieces = held.get(item.product_id, (ZERO, 0))
            if gram < item.gram or pieces < item.pieces:
                raise ValidationError(_('"%(product)s" için "%(warehouse)s" deposunda yalnız %(amount)s var.') % {
                    'product': item.product.name, 'warehouse': transfer.source.name,
                    'amount': stock.amount_text(gram, pieces)})
    money = balances(transfer.store) if any(i.source_account_id for i in items) else {}
    for item in items:
        if item.source_account_id:
            left = money.get(item.source_account_id, {}).get(item.currency, ZERO)
            if left < item.amount:
                raise ValidationError(_('"%(account)s" kasasında yeterli %(currency)s yok.') % {
                    'account': item.source_account.name, 'currency': item.currency})
            money[item.source_account_id][item.currency] = left - item.amount


def _complete(transfer, user):
    items = list(transfer.items.select_related('product', 'source_account', 'target_account'))
    # Satış aynı satırı kilitler; sıra sabit olduğu için iki geçiş birbirini beklemede tutmaz
    list(StockSnapshot.objects.select_for_update().filter(
        store=transfer.store, product__in=[i.product_id for i in items if i.product_id]).order_by('pk'))
    list(BankAccount.objects.select_for_update().filter(
        pk__in=[i.source_account_id for i in items if i.source_account_id]).order_by('pk'))
    if not transfer.source.is_active or not transfer.target.is_active:
        raise ValidationError(_('Depo kapatılmış.'))
    check(transfer)
    held = stock.quantities(transfer.store, transfer.source, [i.product_id for i in items if i.product_id])
    for item in items:
        if item.product_id:
            _settle_amounts(item, *held[item.product_id])
            item.save(update_fields=['gram', 'pieces'])
            stock.add(transfer.source, item.product, -item.gram, -item.pieces)
            stock.add(transfer.target, item.product, item.gram, item.pieces)
        else:
            _pay(transfer, item, user)
    transfer.status, transfer.decided_by, transfer.decided_on = Status.DONE, user, timezone.now()
    transfer.save(update_fields=['status', 'decided_by', 'decided_on'])


def _settle_amounts(item, gram, pieces):
    """Yalnız adet yazıldıysa gramı orantılı gider; son adetle birlikte kalan gramın hepsi gider."""
    if item.pieces and item.pieces == pieces:
        item.gram = gram
    elif item.pieces and not item.gram:
        item.gram = (gram * item.pieces / pieces).quantize(Decimal('0.0001'))


def _pay(transfer, item, user):
    from apps.process.models import Payment
    from apps.process.process_utils import _get_exchange_rate_for_currency
    item.process_no = f'V-{uuid.uuid4().hex[:12].upper()}'
    fields = {'amount': item.amount}
    text = f'{transfer.label}: {transfer.source.name} -> {transfer.target.name}'
    if item.source_account.currency == 'FX':
        rate = _get_exchange_rate_for_currency(item.currency, transfer.store)
        if not rate:
            raise ValidationError(_('%(currency)s için kur bulunamadı.') % {'currency': item.currency})
        fields = {'currency_amount': item.amount, 'exchange_rate': rate,
                  'amount': (item.amount * rate).quantize(Decimal('0.01'))}
        text = f'[{item.currency}] {text}'
    elif item.currency != base_currency(transfer.store):
        fields.update(currency_amount=item.amount, exchange_rate=Decimal('1'))
    for account, is_output in ((item.source_account, True), (item.target_account, False)):
        Payment.objects.create(
            process_no=item.process_no, payment_type='CASH', is_output=is_output, bank_account=account, reference=text,
            reconciliation_status='NOT_REQUIRED', date=timezone.now(), performed_by=user, notes=transfer.note, **fields)
    item.save(update_fields=['process_no'])


def _locked(transfer):
    return WarehouseTransfer.objects.select_for_update(of=('self',)).select_related(
        'store', 'source', 'target').get(pk=transfer.pk)


def may_decide(user, transfer):
    """Teslim alan ya da talebi onaylayan taraf."""
    place = transfer.target_id if transfer.status == Status.SENT else transfer.source_id
    return transfer.is_pending and place in {w.pk for w in scope.usable(user, transfer.store)}


def may_cancel(user, transfer):
    return transfer.is_pending and (scope.is_manager(user) or transfer.created_by_id == user.pk)


def may_reverse(user, transfer):
    return (transfer.status == Status.DONE and transfer.reversal_of_id is None
            and not hasattr(transfer, 'reversal') and scope.is_manager(user))


@transaction.atomic
def accept(transfer, user):
    transfer = _locked(transfer)
    if not may_decide(user, transfer):
        raise ValidationError(_('Bu geçişi onaylama yetkiniz yok ya da geçiş artık beklemiyor.'))
    _complete(transfer, user)


@transaction.atomic
def close(transfer, user, note=''):
    """Bekleyen geçişten vazgeçer: açan iptal eder, karşı taraf reddeder. Stok hiç değişmemiştir."""
    transfer = _locked(transfer)
    if may_cancel(user, transfer):
        transfer.status = Status.CANCELLED
    elif may_decide(user, transfer):
        transfer.status = Status.REJECTED
    else:
        raise ValidationError(_('Bu geçişi iptal etme yetkiniz yok ya da geçiş artık beklemiyor.'))
    transfer.decided_by, transfer.decided_on = user, timezone.now()
    transfer.decision_note = (note or '').strip()[:255]
    transfer.save(update_fields=['status', 'decided_by', 'decided_on', 'decision_note'])


@transaction.atomic
def reverse(transfer, user):
    """Tamamlanmış geçişi ters yönde yeni bir geçişle geri alır."""
    transfer = _locked(transfer)
    if not may_reverse(user, transfer):
        raise ValidationError(_('Bu geçiş geri alınamaz.'))
    back = _new(transfer.store, transfer.target, transfer.source, Status.SENT, user,
                _('%(number)s geri alındı') % {'number': transfer.label}, reversal_of=transfer)
    for item in transfer.items.all():
        WarehouseTransferItem.objects.create(
            transfer=back, product_id=item.product_id, gram=item.gram, pieces=item.pieces, currency=item.currency,
            amount=item.amount, source_account_id=item.target_account_id, target_account_id=item.source_account_id)
    _complete(back, user)
    return back


# ── Depo açma, değiştirme, kapatma ───────────────────────────────────────────

@transaction.atomic
def save_warehouse(store, data, warehouse=None):
    """Depo açar ya da düzenler. İlk depo açılırken mağazanın bütün stoğu 'Ana Depo'da başlar."""
    name = (data.get('name') or '').strip()[:120]
    if not name:
        raise ValidationError(_('Depo adı yazın.'))
    Stores.objects.select_for_update().get(pk=store.pk)
    if not Warehouse.objects.filter(store=store, is_main=True).exists():
        Warehouse.objects.create(store=store, name=_('Ana Depo'), kind=Warehouse.Kind.MAIN, is_main=True)
    warehouse = warehouse or Warehouse(store=store)
    if Warehouse.objects.filter(store=store, name__iexact=name, is_active=True).exclude(pk=warehouse.pk).exists():
        raise ValidationError(_('Bu adla bir depo var.'))
    warehouse.name, warehouse.note = name, (data.get('note') or '').strip()[:255]
    warehouse.code = (data.get('code') or '').strip()[:20]
    if not warehouse.is_main:
        kind = data.get('kind')
        if kind not in Warehouse.Kind.values or kind == Warehouse.Kind.MAIN:
            raise ValidationError(_('Depo türünü seçin.'))
        warehouse.kind = kind
    warehouse.save()
    if data.get('own_cash') == '1' and not warehouse.is_main:
        open_cash(warehouse)
    return warehouse


def open_cash(warehouse):
    """Depoya kendi nakit kasasını (ve mağazada döviz kasası varsa döviz kasasını) açar."""
    base = base_currency(warehouse.store)
    kinds = [base] + (['FX'] if cash_accounts(warehouse.store).filter(currency='FX').exists() else [])
    for currency in kinds:
        if not cash_accounts(warehouse.store).filter(warehouse=warehouse, currency=currency).exists():
            title = _('Döviz Kasası') if currency == 'FX' else _('Nakit Kasa')
            BankAccount.objects.create(store=warehouse.store, warehouse=warehouse, account_type='CASH',
                                       currency=currency, name=f'{warehouse.name} · {title}'[:150], is_active=True)


@transaction.atomic
def set_staff(warehouse, user_ids):
    from apps.stores.branches import staff_of
    chosen = set(staff_of(warehouse.store).filter(pk__in=user_ids).values_list('pk', flat=True))
    warehouse.staff.exclude(user__in=chosen).delete()
    for pk in chosen:
        warehouse.staff.get_or_create(user_id=pk)


@transaction.atomic
def close_warehouse(warehouse, user):
    """Depoyu kapatır: içindeki mal ve para bir geçişle ana depoya döner, kayıtları kalır."""
    if warehouse.is_main:
        raise ValidationError(_('Ana depo kapatılamaz.'))
    pending = WarehouseTransfer.objects.filter(status__in=WarehouseTransfer.PENDING)
    if pending.filter(source=warehouse).exists() or pending.filter(target=warehouse).exists():
        raise ValidationError(_('Bu deponun bekleyen geçişi var; önce onu tamamlayın ya da iptal edin.'))
    store = warehouse.store
    main = Warehouse.objects.get(store=store, is_main=True)
    own = list(cash_accounts(store).filter(warehouse=warehouse))
    money, shared = balances(store), {a.currency: a for a in cash_accounts(store).filter(warehouse=None)}
    items = [WarehouseTransferItem(product_id=row.product_id, gram=row.gram, pieces=row.pieces)
             for row in WarehouseStock.objects.filter(warehouse=warehouse)]
    for account in own:
        for currency, amount in money.get(account.pk, {}).items():
            if amount < 0 or (amount and account.currency not in shared):
                raise ValidationError(_('"%(account)s" kasasının bakiyesi ana depoya aktarılamıyor; önce kasayı düzeltin.')
                                      % {'account': account.name})
            if amount:
                items.append(WarehouseTransferItem(source_account=account, target_account=shared[account.currency],
                                                   currency=currency, amount=amount))
    if items:
        transfer = _new(store, warehouse, main, Status.SENT, user, _('Depo kapatıldı'))
        for item in items:
            item.transfer = transfer
            item.save()
        _complete(transfer, user)
    BankAccount.objects.filter(pk__in=[a.pk for a in own]).update(is_active=False)
    warehouse.staff.all().delete()
    warehouse.is_active = False
    warehouse.save(update_fields=['is_active'])
