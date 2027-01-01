"""İşlem Merkezi ve İşlem Özetleri: ortak süzgeç, sayaç, toplam, Excel ve hareket listesi (salt okuma).

Ödeme, fatura ve arama süzgeçleri fişin tamamına bakar: bir satırı uyan fişin bütün satırları listelenir.
İptal işlemi satırı ``is_deleted`` yaptığı için iptaller ayrıca dahil edilir (``visible``).
"""
from datetime import datetime, timedelta
from decimal import Decimal

from django.db.models import Count, Exists, OuterRef, Q, Sum
from django.http import HttpResponse
from django.utils import timezone, translation
from django.utils.translation import gettext as _

from apps.process.models import Payment, Process
from apps.roles.decorators import MENU_STORE, has_menu

ENTRY = ('PURCHASE', 'STOCK_IN', 'RETURN', 'ORDER_IN')
EXIT = ('SALE', 'SUPPLIER_RETURN')
PAY_TYPES = {'CASH': 'CASH', 'CARD': 'CREDIT_CARD', 'BANK': 'TRANSFER'}
WAITING = ('PENDING', 'OPEN_BINDING', 'WAITING_STOCK')
STATUS_TABS = {'all': ('COMPLETED', 'CANCELED', *WAITING), 'COMPLETED': ('COMPLETED',),
               'PENDING': WAITING, 'CANCELED': ('CANCELED',)}
EXPORT_LIMIT = 5000


def visible(rows):
    return rows.filter(Q(is_deleted=False) | Q(is_status='CANCELED'))


def day(raw):
    for pattern in ('%Y-%m-%d', '%d/%m/%Y'):
        try:
            return datetime.strptime((raw or '').strip(), pattern)
        except ValueError:
            continue
    return None


def period(date_from, date_to):
    """Yerel günlerden (başlangıç, bitiş); bitiş hariçtir."""
    start, end = day(date_from), day(date_to)
    return (timezone.make_aware(start) if start else None,
            timezone.make_aware(end + timedelta(days=1)) if end else None)


def search(rows, term):
    term = (term or '').strip()
    if not term:
        return rows
    match = (Q(process_no__icontains=term) | Q(customer__phone__icontains=term)
             | Q(supplier__company_name__icontains=term) | Q(product__name__icontains=term)
             | Q(product__barcode__iexact=term))
    person = Q()
    for word in term.split():
        person &= Q(customer__first_name__icontains=word) | Q(customer__last_name__icontains=word)
    found = rows.filter(match | person)
    return rows.filter(Q(pk__in=found.values('pk')) | Q(process_no__in=found.exclude(
        process_no__isnull=True).values('process_no')))


def narrow(rows, params):
    """Ödeme türü, işlem yönü, fatura ve kasa onayı süzgeçleri; birlikte (VE) çalışır."""
    from apps.invoices.models import Invoice
    paid = Payment.objects.filter(process_no=OuterRef('process_no'), is_cancelled=False)
    pay = PAY_TYPES.get((params.get('pay') or '').upper())
    if pay:
        rows = rows.filter(Exists(paid.filter(payment_type=pay)))
    if params.get('approval') == '1':
        rows = rows.filter(Exists(paid.filter(is_approved=False)))
    direction = (params.get('direction') or '').upper()
    if direction in ('PURCHASE', 'SALE'):
        rows = rows.filter(transaction_type__in=ENTRY if direction == 'PURCHASE' else EXIT, bank_account__isnull=True)
    invoiced = Exists(Invoice.objects.filter(
        process_no=OuterRef('process_no'), store_id=OuterRef('store_id'), kind=Invoice.Kind.INVOICE,
        status=Invoice.Status.ISSUED))
    if params.get('invoice') == 'YES':
        rows = rows.filter(invoiced)
    elif params.get('invoice') == 'NO':
        rows = rows.filter(~invoiced, transaction_type='SALE').exclude(is_status='CANCELED')
    return rows


def kind_counts(rows):
    return rows.aggregate(
        ALL=Count('pk'), RETAIL=Count('pk', filter=Q(process_type='RETAIL')),
        WHOLESALE=Count('pk', filter=Q(process_type='WHOLESALE')),
        FAST=Count('pk', filter=Q(process_type='FAST_PROCESS')),
        CANCELED=Count('pk', filter=Q(is_status='CANCELED')))


def totals(rows):
    """Süzülen tamamlanmış ürün satırlarının toplamı. unknown: maliyeti bilinmeyen satış sayısı."""
    entry, exit_ = Q(transaction_type__in=ENTRY), Q(transaction_type__in=EXIT)
    priced = Q(transaction_type__in=('SALE', 'RETURN'))
    sums = rows.filter(is_status='COMPLETED', bank_account__isnull=True).order_by().aggregate(
        buy=Sum('amount', filter=entry), sale=Sum('amount', filter=exit_),
        has_in=Sum('price_hs', filter=entry), has_out=Sum('price_hs', filter=exit_),
        cost=Sum('cost_amount_eur', filter=priced), profit=Sum('gross_profit', filter=priced & ~Q(cost_amount_eur=0)),
        unknown=Count('pk', filter=Q(transaction_type='SALE', cost_amount_eur=0)))
    clean = {key: value or Decimal('0') for key, value in sums.items()}
    return {'buy': clean['buy'], 'sale': clean['sale'], 'net': clean['sale'] - clean['buy'],
            'net_hs': clean['has_in'] - clean['has_out'], 'profit': clean['profit'], 'unknown': clean['unknown']}


def sees_profit(user):
    """Maliyet ve kâr, kârlılık raporuyla aynı yetkiye bağlıdır."""
    return has_menu(user, MENU_STORE)


def totals_json(rows, user):
    result = {key: float(value) for key, value in totals(rows).items()}
    if not sees_profit(user):
        result['profit'] = None
    return result


def row_profit(process):
    """(maliyet, kâr) euro; bilinmiyorsa None. Alış satırında kâr, kart fiyatına göre alış kârıdır."""
    from apps.process.profit_engine import components
    if process.bank_account_id or process.is_status == 'CANCELED':
        return None, None
    part = components(process)
    return part['cost'], part['total'] if part['total'] is not None else part['purchase']


def party(process):
    if process.customer_id:
        return f"{process.customer.first_name or ''} {process.customer.last_name or ''}".strip()
    return (process.supplier.company_name or '') if process.supplier_id else ''


def payments_by_no(numbers):
    """Fiş numarası → {ödeme türleri, onay bekliyor mu}."""
    result = {}
    for payment in Payment.objects.filter(process_no__in={n for n in numbers if n}, is_cancelled=False):
        entry = result.setdefault(payment.process_no, {'labels': [], 'pending': False})
        label = str(payment.get_payment_type_display())
        if label not in entry['labels']:
            entry['labels'].append(label)
        entry['pending'] |= not payment.is_approved
    return result


def table(rows, user):
    """Excel ve yazdırma için başlıklar ve satırlar; sayılar sayı olarak kalır."""
    rows = list(rows.select_related('product', 'bank_account', 'customer', 'supplier', 'employee')
                .order_by('-date', '-pk')[:EXPORT_LIMIT])
    paid = payments_by_no(p.process_no for p in rows)
    head = [_('Tarih'), _('İşlem No'), _('Bölüm'), _('İşlem'), _('Durum'), _('Müşteri / Tedarikçi'), _('Ürün'),
            _('Adet'), _('Gram'), _('Has'), _('Tutar'), _('Para Birimi'), _('Ödeme'), _('Çalışan')]
    profit_too = sees_profit(user)
    if profit_too:
        head += [_('Maliyet (€)'), _('Kâr (€)')]
    body = []
    for p in rows:
        currency = (p.payment_currency or 'EUR').upper() if p.bank_account_id else 'EUR'
        body.append([
            timezone.localtime(p.date).replace(tzinfo=None), p.process_no or '', str(p.get_process_type_display()),
            str(p.get_transaction_type_display()), str(p.get_is_status_display()), party(p),
            p.product.name if p.product else p.bank_account.name if p.bank_account else '',
            p.piece or 0, p.gram or 0, p.price_hs or 0, p.amount or 0, 'EUR' if currency == 'TRY' else currency,
            ', '.join(paid.get(p.process_no, {}).get('labels', [])),
            f"{p.employee.first_name or ''} {p.employee.last_name or ''}".strip() if p.employee else '',
            *(row_profit(p) if profit_too else ())])
    return head, body


def excel(rows, title, user):
    import openpyxl
    from openpyxl.styles import Font
    from apps.helpers.spreadsheets import plain_cells
    head, body = table(rows, user)
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = title[:31]
    sheet.append(head)
    for cell in sheet[1]:
        cell.font = Font(bold=True)
    for row in body:
        sheet.append(row)
    for column, width in zip('ABCDEFGHIJKLMNOP', (18, 18, 12, 14, 14, 26, 32, 8, 10, 10, 12, 8, 20, 20, 12, 12)):
        sheet.column_dimensions[column].width = width
    sheet.freeze_panes = 'A2'
    response = HttpResponse(content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    response['Content-Disposition'] = f'attachment; filename="islemler-{timezone.localdate():%Y%m%d}.xlsx"'
    plain_cells(book).save(response)
    return response


# ── Fişin kasa, stok ve cari hareketleri ───────────────────────────────────

def movements(process_no, processes):
    """Fişin yazdığı defter satırları, eskiden yeniye. İptal karşı kayıtları da görünür."""
    from apps.banking.models import CashboxLedger
    from apps.customers.cari_flow_views import _LEDGER_LABEL
    from apps.customers.models import CustomerLedger
    from apps.stock_management.models import StockLedger
    from apps.suppliers.models import SupplierLedger
    store_ids = {p.store_id for p in processes}
    rows = []

    def add(at, area, title, text, value, unit, incoming):
        rows.append({'at': at, 'area': area, 'title': str(title), 'text': text or '',
                     'value': float(abs(value or 0)), 'unit': unit, 'in': incoming})

    cash = CashboxLedger.objects.filter(store_id__in=store_ids, related_payment__process_no=process_no)
    linked = set()
    for r in cash.select_related('cashbox'):
        linked.add(r.related_payment_id)
        add(r.created_on, 'cash', r.get_movement_type_display(),
            _('%(account)s · sonraki bakiye %(balance)s') % {'account': r.cashbox.name, 'balance': r.balance_snapshot}
            if r.balance_snapshot is not None else r.cashbox.name,
            r.amount, r.currency, r.amount > 0)
    for p in Payment.objects.filter(process_no=process_no).exclude(pk__in=linked).select_related('bank_account'):
        note = _('İptal Edildi') if p.is_cancelled else '' if p.is_approved else _('Onay bekliyor')
        add(p.date, 'cash', p.get_payment_type_display(),
            ' · '.join(filter(None, [p.bank_account.name if p.bank_account else '', note])),
            p.amount, 'EUR', not p.is_output)

    own = StockLedger.objects.filter(store_id__in=store_ids, ref_id__in=[str(p.pk) for p in processes])
    stock = StockLedger.objects.filter(store_id__in=store_ids).filter(
        Q(pk__in=own.values('pk')) | Q(paired_entry__in=own.values('pk')))
    for r in stock.select_related('product'):
        by_piece = bool(r.quantity_pieces)
        add(r.created_on, 'stock', r.get_reason_display(), r.product.name,
            r.quantity_pieces if by_piece else r.quantity_gram, 'pcs' if by_piece else 'g', r.direction == 'IN')

    for r in CustomerLedger.objects.filter(store_id__in=store_ids, process_no=process_no).select_related('customer'):
        kind = r.transaction_type
        text = '' if r.is_approved else _('Onay bekliyor')
        name = f"{r.customer.first_name or ''} {r.customer.last_name or ''}".strip()
        add(r.created_on, 'customer', _LEDGER_LABEL.get(kind, kind), ' · '.join(filter(None, [name, text])),
            r.amount_hs or r.amount_eur, 'HS' if r.amount_hs else 'EUR', None)
    for r in SupplierLedger.objects.filter(
            supplier__store_id__in=store_ids, process_no=process_no).select_related('supplier'):
        add(r.created_on, 'supplier', r.get_transaction_type_display(),
            ' · '.join(filter(None, [r.supplier.company_name, '' if r.is_active else _('İptal Edildi')])),
            r.amount_value, r.currency, None)
    rows.sort(key=lambda row: row['at'])
    for row in rows:
        row['at'] = timezone.localtime(row['at']).strftime('%d.%m.%Y %H:%M')
    return rows


# ── Şubeler arası transferler ──────────────────────────────────────────────

def transfers(store, start, end, term=''):
    from apps.store_transfers.models import StoreTransfer
    rows = StoreTransfer.objects.filter(Q(source_store=store) | Q(destination_store=store))
    if start:
        rows = rows.filter(initiated_at__gte=start)
    if end:
        rows = rows.filter(initiated_at__lt=end)
    if term:
        rows = rows.filter(transfer_no__icontains=term)
    return rows


def transfer_rows(store, rows):
    result = []
    for t in rows.select_related('source_store', 'destination_store', 'initiated_by').order_by('-initiated_at')[:500]:
        out = t.source_store_id == store.pk
        other = t.destination_store if out else t.source_store
        result.append({
            'date': timezone.localtime(t.initiated_at).strftime('%Y-%m-%d %H:%M'), 'no': t.transfer_no or '',
            'out': out, 'store': str(getattr(other, 'title', '') or other), 'type': str(t.get_transfer_type_display()),
            'lines': t.line_count, 'eur': float(t.total_cash_tl_equivalent or 0), 'hs': float(t.total_stock_hs or 0),
            'status': str(t.get_status_display())})
    return result
