"""Payment oluşturmayan para hareketleri: sipariş ödemeleri ve şubeler arası transferler.

Bu ikisi yalnız kasa defterinde (CashboxLedger) durur. Kasa bakiyesi = Payment kayıtları + bu satırlar;
kasa ekranı, transferdeki yeterlilik kontrolü ve raporlar aynı kümeyi kullanır. Defterin geri kalanı
Payment'ın denetim kopyasıdır, ayrıca toplanmaz.
"""
from decimal import Decimal

from django.db.models import DecimalField, Exists, OuterRef, Q, Subquery, Sum, Value
from django.db.models.functions import Coalesce

from apps.banking.models import CashboxLedger

MONEY = DecimalField(max_digits=15, decimal_places=2)
Movement = CashboxLedger.MovementType
INFLOW = (Movement.INCOME, Movement.TRANSFER_IN, Movement.DAILY_OPEN)
OUTFLOW = (Movement.EXPENSE, Movement.TRANSFER_OUT, Movement.REVERSAL)


def book_entries(store):
    from apps.store_transfers.models import StoreTransfer
    return CashboxLedger.objects.filter(cashbox__store=store, cashbox__is_deleted=False).filter(
        Q(pk__in=CashboxLedger.objects.filter(customer_order_payments__isnull=False).values('pk'))
        | Exists(StoreTransfer.objects.filter(transfer_no=OuterRef('process_no'))))


def with_book(accounts, store, since=None):
    """Kasa sorgusuna book_in ve book_out ekler."""
    entries = book_entries(store).filter(cashbox=OuterRef('pk'))
    if since:
        entries = entries.filter(created_on__date__gte=since)
    return accounts.annotate(**{
        name: Coalesce(Subquery(entries.filter(movement_type__in=types).order_by().values('cashbox')
                                .annotate(s=Sum('amount')).values('s'), output_field=MONEY),
                       Value(Decimal('0')), output_field=MONEY)
        for name, types in (('book_in', INFLOW), ('book_out', OUTFLOW))})


def book_sums(accounts, store):
    """Verilen kasaların toplam (giriş, çıkış) defter hareketi."""
    row = book_entries(store).filter(cashbox__in=accounts).aggregate(
        i=Sum('amount', filter=Q(movement_type__in=INFLOW)), o=Sum('amount', filter=Q(movement_type__in=OUTFLOW)))
    return row['i'] or Decimal('0'), row['o'] or Decimal('0')
