"""Toptan işlem ekranının JSON uçları. Kurallar `wholesale_engine` içindedir; burada yalnız istek/yanıt vardır."""
import json
from collections import defaultdict
from datetime import datetime, time, timedelta
from decimal import Decimal
from urllib.parse import quote, urlencode
from uuid import UUID

from django.contrib.auth.decorators import login_required
from django.core import signing
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.http import Http404, HttpResponse, JsonResponse, QueryDict
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils import timezone, translation
from django.utils.translation import gettext as _
from django.views.decorators.http import require_GET, require_POST

from apps.banking.models import BankAccount
from apps.helpers.errors import error_text
from apps.process import profit_engine, wholesale_engine as engine
from apps.process.models import Process, WholesaleReceipt
from apps.products.models import Products
from apps.roles.decorators import (
    MENU_CASH, MENU_OPERATIONS, MENU_STORE, MENU_WHOLESALE, has_menu, menu_required, user_has_permission,
)
from apps.settings.currency import get_store_primary_currency
from apps.settings.language import in_store_language, store_language
from apps.suppliers.models import SupplierLedger, Suppliers
from apps.warehouses.scope import order_accounts

PAGE = 40
EXPORT_LIMIT = 5000
SHARE_SALT = 'wholesale-receipt'
SHARE_MAX_AGE = 365 * 24 * 60 * 60
Kind, Status = WholesaleReceipt.Kind, WholesaleReceipt.Status


def _num(value):
    """Sayı metni: JSON'da kayıp olmadan, gereksiz sıfırlar atılmış."""
    text = f'{Decimal(value or 0):f}'
    return text.rstrip('0').rstrip('.') if '.' in text else text


def _nums(mapping):
    return {c: _num(v) for c, v in sorted(mapping.items()) if v}


def _screen(view):
    """Toptan menüsü olan ve mağazası bulunan kullanıcı."""
    def wrapped(request, *args, **kwargs):
        if request.user.store_id is None:
            return JsonResponse({'result': False, 'error_msg': _('Mağaza bilgisi bulunamadı.')}, status=400)
        return view(request, *args, **kwargs)
    return login_required(menu_required(MENU_WHOLESALE)(wrapped))


def _uuid(value):
    try:
        return UUID(str(value))
    except ValueError:
        raise ValidationError(_('Kayıt bulunamadı.'))


def _supplier(request, value):
    supplier = Suppliers.objects.filter(pk=_uuid(value), store=request.user.store, is_deleted=False).first()
    if supplier is None:
        raise ValidationError(_('Tedarikçi bulunamadı.'))
    return supplier


def _receipt(request, value):
    return get_object_or_404(WholesaleReceipt.objects.select_related('supplier', 'target_supplier', 'employee', 'store'),
                             pk=value, store=request.user.store)


# ── Okuma ──────────────────────────────────────────────────────────────────

def _suppliers(store):
    totals = defaultdict(lambda: defaultdict(Decimal))
    from django.db.models import Sum
    for row in (SupplierLedger.objects.filter(supplier__store=store, is_active=True)
                .values('supplier_id', 'currency', 'transaction_type').annotate(total=Sum('amount_value'))):
        sign = 1 if row['transaction_type'] == 'EXIT' else -1
        totals[row['supplier_id']][(row['currency'] or 'HS').upper()] += sign * row['total']
    return [{'id': str(s.pk), 'name': s.company_name, 'phone': s.phone or '',
             'active': s.is_active, 'person': ' '.join(filter(None, (s.person_name, s.person_surname))), 'nets': _nums(totals[s.pk])}
            for s in Suppliers.objects.filter(store=store, is_deleted=False).order_by('company_name')]


def _accounts(request, store):
    return [{'id': str(a.pk), 'name': a.name, 'type': a.account_type,
             'balances': {c: _num(engine.account_balance(a, c)) for c in engine.account_currencies(a)}}
            for a in order_accounts(request, BankAccount.objects.filter(store=store, is_active=True, is_deleted=False)
                                    .select_related('store').order_by('account_type', 'name'))]


def _drafts(store):
    return [_brief(r) for r in WholesaleReceipt.objects.filter(store=store, status=Status.DRAFT)
            .select_related('supplier', 'target_supplier', 'employee')[:50]]


def _granted(user, operation):
    """Yetki tablosundaki kod görünüm adından türer (SUPPLIERS_SUPPLIER_...); eski uçlar kısa adı sorar."""
    return any(user_has_permission(user, f'{prefix}_{operation}') for prefix in ('SUPPLIERS_SUPPLIER', 'SUPPLIERS'))


def _rights(user):
    """Eski uçlarla aynı kurallar: iptal yöneticiye, sepetsiz ödeme/tahsilat kasa yetkisine bağlıdır."""
    return {'cancel': has_menu(user, MENU_OPERATIONS) and (user.is_staff or has_menu(user, MENU_STORE)),
            'settle': has_menu(user, MENU_CASH),
            'adjust': _granted(user, 'ADJUSTMENT_CREATE'),
            'opening': _granted(user, 'OPENING_BALANCE_CREATE')}


def _allow(request, right):
    if not _rights(request.user)[right]:
        raise ValidationError(_('Bu işlem için yetkiniz yok.'))


def _state(request):
    store = request.user.store
    return {
        'base': get_store_primary_currency(store), 'axes': engine.axes(store),
        'suppliers': _suppliers(store), 'accounts': _accounts(request, store), 'drafts': _drafts(store),
        'rates': {c: {k: _num(v) for k, v in r.items()} for c, r in engine.rates(store).items()},
        'can': _rights(request.user),
    }


@_screen
@require_GET
def ws_state(request):
    return JsonResponse({'result': True, **_state(request)})


def _in_group(rows, group, store):
    """Ürün listesindeki kategori düğmeleri."""
    from apps.bracelets.models import Bracelets
    coded = ~Q(barcode='') & Q(barcode__isnull=False)
    bracelet = Q(pk__in=Bracelets.objects.filter(store=store, is_deleted=False).values('product_id')) | Q(
        category__name__iexact='Bilezik')
    groups = {
        'BRACELET': bracelet & ~coded, 'COIN': Q(category__name__iexact='Ziynet') & ~coded,
        'SCRAP': Q(is_scrap=True), 'BARCODED': coded & Q(is_scrap=False),
        'PLAIN': ~coded & Q(is_scrap=False) & ~bracelet & ~Q(category__name__iexact='Ziynet'),
    }
    return rows.filter(groups[group]) if group in groups else rows


@_screen
@require_GET
def ws_products(request):
    store = request.user.store
    query = (request.GET.get('q') or '').strip()
    rows = (engine.usable_products(store).filter(is_active=True, is_currency=False)
            .select_related('category').order_by('name'))
    exact = rows.filter(barcode=query) if query else rows.none()
    if exact.exists():
        rows = exact
    elif query:
        for word in query.split()[:5]:
            rows = rows.filter(Q(name__icontains=word) | Q(barcode__icontains=word) | Q(category__name__icontains=word))
    if not exact.exists():
        rows = _in_group(rows, request.GET.get('group'), store)
        if request.GET.get('stock') == '1':
            from apps.stock_management.models import StockSnapshot
            rows = rows.filter(pk__in=StockSnapshot.objects.filter(store=store).filter(
                Q(stock_gram__gt=0) | Q(stock_pieces__gt=0)).values('product_id'))
    if request.GET.get('direction') == 'OUT':
        # Satılmış barkodlu ürün yeniden verilemez.
        rows = rows.exclude(Q(barcode__isnull=False) & ~Q(barcode='') & Q(is_completed=True))
    rows = list(rows[:PAGE])
    from apps.stock_management.models import StockSnapshot
    stock = {s.product_id: s for s in StockSnapshot.objects.filter(store=store, product__in=rows)}
    data = []
    for p in rows:
        snap = stock.get(p.pk)
        priced = p.material_type in ('WATCH', 'DIAMOND')
        by_gram = bool(p.is_gram_bullion) and not priced
        unit_hs = p.buy_price_hs or (p.gram or 0) * (p.product_mileage or 0) / 1000
        data.append({
            'id': str(p.pk), 'name': p.name or '-', 'barcode': p.barcode or '',
            'category': p.category.name if p.category else '',
            'scrap': p.is_scrap, 'mode': 'PRICED' if priced else 'GRAM' if by_gram else 'PIECE',
            'mileage': _num(p.product_mileage), 'gram': _num(p.gram), 'unit_hs': _num(round(unit_hs, 3)),
            'stock_gram': _num(snap.stock_gram if snap else 0), 'stock_piece': snap.stock_pieces if snap else 0})
    return JsonResponse({'result': True, 'data': data, 'exact': bool(query) and len(data) == 1 and data[0]['barcode'] == query})


def _slip_date(r):
    """Elle girilmiş belge tarihi (gg.aa.yyyy) ya da ''."""
    value = r.meta.get('slip_date')
    return datetime.strptime(value, '%Y-%m-%d').strftime('%d.%m.%Y') if value else ''


def _code(supplier):
    """Fişteki cari kodu (Türkiye sürümüyle aynı): ünvanın baş harfleri + kimlikten türeyen üç haneli sabit sayı."""
    if supplier is None:
        return ''
    name = (supplier.company_name or '').replace('i', 'İ').upper()
    initials = ''.join(word[0] for word in name.split() if word[0].isalnum())[:3] or 'TDR'
    return f'{initials}{int(supplier.pk.hex[-4:], 16) % 999 + 1:03d}'


def _brief(r):
    target = r.target_supplier.company_name if r.target_supplier else ''
    return {'id': str(r.pk), 'no': r.process_no, 'kind': r.kind, 'kind_label': str(r.get_kind_display()),
            'status': r.status, 'status_label': str(r.get_status_display()),
            'supplier_id': str(r.supplier_id or ''), 'supplier': r.supplier.company_name if r.supplier else '',
            'target_id': str(r.target_supplier_id or ''), 'target': target, 'note': r.note,
            'slip_date': _slip_date(r), 'at': timezone.localtime(r.created_at).strftime('%d.%m.%Y %H:%M'),
            'employee': (r.employee.get_full_name() or r.employee.username) if r.employee else ''}


def _day(value, *, end=False):
    if not value:
        return None
    try:
        day = datetime.strptime(value, '%Y-%m-%d')
    except ValueError:
        raise ValidationError(_('Tarih geçersiz.'))
    if end:
        day += timedelta(days=1)
    return timezone.make_aware(datetime.combine(day, time.min))


CARI_KINDS = (Kind.PAYMENT, Kind.COLLECTION, Kind.CONVERT, Kind.VIRMAN, Kind.ADJUST, Kind.OPENING, Kind.OTHER)


def _of_group(rows, group, store):
    """Listenin üstündeki tür düğmeleri. Hem alış hem satış içeren fiş iki düğmede de görünür."""
    def having(**extra):
        return Exists(Process.objects.filter(store=store, process_no=OuterRef('process_no'),
                                             process_type='WHOLESALE', product__isnull=False, **extra))
    if group == 'alis':
        return rows.filter(having(transaction_type='PURCHASE'))
    if group == 'satis':
        return rows.filter(having(transaction_type='SALE'))
    if group == 'karisik':
        return rows.filter(having(transaction_type='PURCHASE'), having(transaction_type='SALE'))
    if group == 'iade':
        return rows.filter(having(transaction_type='SUPPLIER_RETURN'))
    if group == 'cari':
        return rows.filter(Q(kind__in=CARI_KINDS) | Q(kind=Kind.GOODS)).filter(~having())
    if group == 'bagla':
        return rows.filter(kind=Kind.BINDING)
    if group == 'wm':
        return rows.filter(Q(meta__labor=True) | Q(having(iscilik_milyem__gt=0)))
    return rows


def _filtered(request):
    get, store = request.GET, request.user.store
    rows = WholesaleReceipt.objects.filter(store=store).select_related('supplier', 'target_supplier', 'employee')
    supplier = _supplier(request, get['supplier']) if get.get('supplier') else None
    if supplier:
        rows = rows.filter(Q(supplier=supplier) | Q(target_supplier=supplier))
    kinds = [k for k in (get.get('kind') or '').split(',') if k in Kind.values]
    if kinds:
        rows = rows.filter(kind__in=kinds)
    rows = _of_group(rows, get.get('group'), store)
    status = get.get('status')
    rows = rows.filter(status=status) if status in Status.values else rows.exclude(status=Status.DRAFT)
    start, end = _day(get.get('from')), _day(get.get('to'), end=True)
    if start:
        rows = rows.filter(created_at__gte=start)
    if end:
        rows = rows.filter(created_at__lt=end)
    query = (get.get('q') or '').strip()
    if query:
        by_line = Process.objects.filter(store=store, process_type='WHOLESALE').filter(
            Q(product__name__icontains=query) | Q(product__barcode=query) | Q(item_note__icontains=query))
        rows = rows.filter(Q(process_no__icontains=query) | Q(note__icontains=query)
                           | Q(supplier__company_name__icontains=query)
                           | Q(target_supplier__company_name__icontains=query)
                           | Q(process_no__in=by_line.values('process_no')))
    return rows, supplier


def _ledger(store, numbers, supplier):
    rows = SupplierLedger.objects.filter(supplier__store=store, process_no__in=numbers, is_active=True)
    if supplier:
        rows = rows.filter(supplier=supplier)
    return rows.values_list('process_no', 'supplier_id', 'transaction_type', 'currency', 'amount_value', 'product_id')


def _effects(store, receipts, supplier):
    """{fiş no: {birim: net}}; süzülen tedarikçinin, yoksa fişin kendi tedarikçisinin gözünden."""
    owners = {r.process_no: supplier.pk if supplier else r.supplier_id for r in receipts}
    out = defaultdict(lambda: defaultdict(Decimal))
    for no, sup, side, currency, amount, _product in _ledger(store, list(owners), supplier):
        if sup == owners[no]:
            out[no][currency] += amount if side == 'EXIT' else -amount
    return out


def _summary(store, receipts, supplier):
    """Süzülen dönemin toplamı: mal alınan, mal verilen, para/çevirme etkisi, net."""
    boxes = {k: defaultdict(Decimal) for k in ('received', 'given', 'other', 'net')}
    numbers = receipts.order_by().values('process_no')
    for _no, _sup, side, currency, amount, product in _ledger(store, numbers, supplier):
        signed = amount if side == 'EXIT' else -amount
        boxes['net'][currency] += signed
        if product:
            boxes['given' if side == 'EXIT' else 'received'][currency] += amount
        else:
            boxes['other'][currency] += signed
    return {k: _nums(v) for k, v in boxes.items()}


def _group(receipt, lines):
    """Fişin listedeki türü: alis, satis, iade, karisik, bagla ya da cari."""
    goods = {line['type'] for line in lines if not line['cash']}
    names = {'PURCHASE': 'alis', 'SALE': 'satis', 'SUPPLIER_RETURN': 'iade'}
    if len(goods) > 1:
        return 'karisik'
    if goods:
        return names.get(goods.pop(), 'cari')
    return 'bagla' if receipt.kind == Kind.BINDING else 'cari'


def _rows(store, receipts, supplier):
    """Liste satırları: fiş, içindeki hareketler, cari etkisi, önceki ve sonraki bakiye."""
    numbers = [r.process_no for r in receipts]
    lines = defaultdict(list)
    for p in (Process.objects.filter(store=store, process_no__in=numbers, process_type='WHOLESALE')
              .exclude(is_status='IN_PROGRESS').select_related('product', 'bank_account').order_by('date', 'id')):
        lines[p.process_no].append(_line(p))
    effects = _effects(store, receipts, supplier)
    data = []
    for r in receipts:
        own = lines[r.process_no]
        live = own if r.status == Status.CANCELED else [x for x in own if not x['canceled']]
        mirrored = supplier and r.target_supplier_id == supplier.pk
        data.append({**_brief(r), 'effect': _nums(effects[r.process_no]), 'lines': live, 'group': _group(r, live),
                     'exchange': r.meta.get('exchange'), 'others': {} if mirrored else r.meta.get('others') or {},
                     'balances': r.meta.get('target_balances' if mirrored else 'balances') or {}})
    return data


def _reads(view):
    """Okuma ucunda kural hatası 400 JSON döner."""
    def wrapped(request, *args, **kwargs):
        try:
            return view(request, *args, **kwargs)
        except ValidationError as e:
            return JsonResponse({'result': False, 'error_msg': ' '.join(e.messages)}, status=400)
    return wrapped


@_screen
@require_GET
@_reads
def ws_receipts(request):
    rows, supplier = _filtered(request)
    page = max(int(request.GET.get('page') or 1) if (request.GET.get('page') or '1').isdigit() else 1, 1)
    chunk = list(rows[(page - 1) * PAGE:page * PAGE + 1])
    more, chunk = len(chunk) > PAGE, chunk[:PAGE]
    first = page == 1
    return JsonResponse({
        'result': True, 'more': more, 'data': _rows(request.user.store, chunk, supplier),
        'total': rows.count() if first else None, 'can_cancel': _rights(request.user)['cancel'],
        'summary': _summary(request.user.store, rows, supplier) if first else None})


@_screen
@require_GET
@_reads
def ws_export(request):
    import openpyxl
    from openpyxl.styles import Font
    from apps.helpers.spreadsheets import plain_cells
    store = request.user.store
    rows, supplier = _filtered(request)
    receipts = list(rows[:EXPORT_LIMIT])
    effects = _effects(store, receipts, supplier)
    units = sorted({c for e in effects.values() for c, v in e.items() if v})
    with translation.override(store_language(request.user)):
        book = openpyxl.Workbook()
        sheet = book.active
        sheet.title = _('Toptan İşlemler')[:31]
        sheet.append([_('Tarih'), _('İşlem No'), _('Tür'), _('Durum'), _('Tedarikçi'), _('Hedef Tedarikçi'),
                      _('Not'), _('Çalışan'), *units])
        for cell in sheet[1]:
            cell.font = Font(bold=True)
        for r in receipts:
            b = _brief(r)
            sheet.append([timezone.localtime(r.created_at).replace(tzinfo=None), b['no'], b['kind_label'],
                          b['status_label'], b['supplier'], b['target'], b['note'], b['employee'],
                          *[float(effects[r.process_no].get(u, 0)) for u in units]])
        for column, width in zip('ABCDEFGH', (18, 20, 20, 14, 28, 28, 30, 20)):
            sheet.column_dimensions[column].width = width
    response = HttpResponse(content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    response['Content-Disposition'] = f'attachment; filename="toptan-{timezone.localdate():%Y%m%d}.xlsx"'
    plain_cells(book).save(response)
    return response


def _line(p):
    unit, amount = engine.line_effect(p)
    out = engine.is_out(p)
    cash = p.bank_account_id is not None
    if cash:
        label = _('Kasadan çıkış') if out else _('Kasaya giriş')
    elif p.transaction_type == 'SUPPLIER_RETURN':
        label = _('İade')
    else:
        label = _('Mal verdik') if out else _('Mal aldık')
    return {
        'id': str(p.pk), 'cash': cash, 'out': out, 'label': label, 'type': p.transaction_type,
        'name': p.bank_account.name if cash else p.product.name if p.product else '-',
        'barcode': (p.product.barcode or '') if p.product else '',
        'unit': 'g' if p.product and (not p.piece or p.product.is_gram_bullion) else 'pcs',
        'piece': p.piece, 'gram': _num(p.gram), 'mileage': _num(p.process_mileage or 0),
        'labor_mileage': _num(p.iscilik_milyem), 'labor_hs': _num(engine.labor_of(p)),
        'scrap': bool(p.product and p.product.is_scrap), 'hs': _num(p.price_hs),
        'cash_currency': (p.payment_currency or p.bank_account.currency) if cash else '',
        'cash_amount': _num(p.amount) if cash else '', 'rate': _num(p.settlement_rate or 0),
        'effect_unit': unit, 'effect': _num(amount if out else -amount), 'note': p.item_note or '',
        'bound': {'currency': p.bound_currency, 'rate': _num(p.bound_rate), 'amount': _num(p.bound_amount)}
        if p.bound_currency else None,
        'canceled': p.is_status == 'CANCELED' or p.is_deleted}


def _profit(p, draft):
    """Verilen malın kârı {amount, unit, estimate}; maliyet bilinmiyorsa None. Taslakta bugünkü stok maliyetiyle tahmindir."""
    if p.transaction_type != 'SALE' or p.bank_account_id or not p.product or p.is_status == 'CANCELED' or p.is_deleted:
        return None
    in_has = not p.ledger_currency
    if draft:
        cost = profit_engine.resolve_cost(p)
        cost, price = (cost.hs, p.price_hs) if in_has else (cost.eur, p.amount)
        value = None if cost is None else (price or Decimal('0')) - cost
    else:
        value = p.gross_profit_hs if in_has else p.gross_profit
        if not (p.cost_amount_hs if in_has else p.cost_amount_eur):
            value = None
    if value is None:
        return None
    unit = 'HS' if in_has else get_store_primary_currency(p.store)
    return {'amount': _num(engine.quant(value, unit)), 'unit': unit, 'estimate': draft}


def _bindings(receipt):
    """Bağlama geçmişi, eskiden yeniye. Satırın son kaydı geçerlidir; öncekiler düzeltilmiş sayılır."""
    rows = receipt.meta.get('bindings') or []
    last, count, result = {row['line']: i for i, row in enumerate(rows)}, {}, []
    for i, row in enumerate(rows):
        count[row['line']] = number = count.get(row['line'], 0) + 1
        at = timezone.localtime(datetime.fromisoformat(row['at']))
        result.append({**row, 'at': f'{at:%d.%m.%Y %H:%M}', 'number': number,
                       'state': 'cleared' if not row.get('currency') else 'active' if last[row['line']] == i else 'replaced'})
    return result


def _detail(receipt, user=None):
    draft = receipt.status == Status.DRAFT
    rows = engine.draft_rows(receipt) if draft else engine.receipt_rows(receipt).filter(supplier__isnull=False)
    rows = list(rows)
    lines = [_line(p) for p in rows]
    if user and has_menu(user, MENU_STORE):  # kârlılık raporuyla aynı yetki
        for line, p in zip(lines, rows):
            line['profit'] = _profit(p, draft)
    data = {**_brief(receipt), 'lines': lines, 'meta': receipt.meta, 'group': _group(receipt, lines),
            'phone': (receipt.supplier.phone or '') if receipt.supplier else '', 'code': _code(receipt.supplier),
            'cancel_reason': receipt.cancel_reason, 'bindings': _bindings(receipt),
            'canceled_at': timezone.localtime(receipt.canceled_at).strftime('%d.%m.%Y %H:%M') if receipt.canceled_at else ''}
    if draft:
        data['effect'] = _nums(engine.effects(engine.draft_rows(receipt)))
        if receipt.supplier:
            before, after = engine.projected(receipt, receipt.supplier)
            data.update(before=_nums(before), after=_nums(after))
    else:
        moves = SupplierLedger.objects.filter(
            supplier__store_id=receipt.store_id, process_no=receipt.process_no, is_active=True,
        ).select_related('supplier').order_by('created_on', 'id')
        data['moves'] = [{'supplier': m.supplier.company_name, 'unit': m.currency,
                          'amount': _num(m.amount_value if m.transaction_type == 'EXIT' else -m.amount_value)}
                         for m in moves]
        data['effect'] = _nums(_effects(receipt.store, [receipt], None)[receipt.process_no])
        data['blocked'] = engine.cancel_block_reason(receipt)
    return data


def _invoice(user, receipt, lines):
    """Detay penceresinin fatura sekmesi. Yalnız kendi satışımıza fatura kesilir; alışın faturasını tedarikçi keser."""
    from apps.invoices import services
    from apps.invoices.models import Invoice
    sold = [line for line in lines if line['type'] == 'SALE' and not line['cash']]
    if not sold:
        return {'state': 'NONE'}
    if user.store_id != receipt.store_id or not has_menu(user, services.MENU_BANK):
        return {'state': 'DENIED'}
    documents = Invoice.objects.filter(store=receipt.store, process_no=receipt.process_no).defer('pdf', 'xml')
    data = {'state': 'READY', 'documents': [{
        'label': d.get_kind_display(), 'no': d.number or '—', 'status': d.get_status_display(),
        'at': f'{d.issue_date:%d.%m.%Y}' if d.issue_date else '', 'total': _num(d.total),
        'url': reverse('invoices:detail', args=[d.pk]), 'stale': services.sale_is_cancelled(d),
    } for d in documents.order_by('created_at')]}
    live = [line for line in sold if not line['canceled']]
    if not live or services.active_invoice(receipt.store, receipt.process_no):
        return data
    # Hasla fiyatlanan satırın para tutarı yoktur; fatura tutarını kullanıcı belirler.
    priced = services.sale_rows(receipt.store, receipt.process_no).count()
    data['can_draft'], data['unpriced'] = priced == len(live), priced != len(live)
    return data


@_screen
@require_GET
def ws_receipt(request, pk):
    receipt = _receipt(request, pk)
    data = _detail(receipt, request.user)
    if receipt.status != Status.DRAFT:
        from apps.process.views import whatsapp_phone
        link = request.build_absolute_uri(reverse('process:ws-public', args=[
            signing.dumps(str(receipt.pk), salt=SHARE_SALT, compress=True)]))
        text = _('%(store)s, işlem fişiniz %(no)s: %(link)s') % {
            'store': receipt.store.title or '', 'no': receipt.process_no, 'link': link}
        phone = whatsapp_phone(receipt.supplier.phone) if receipt.supplier else ''
        data['invoice'] = _invoice(request.user, receipt, data['lines'])
        data.update(share=link, whatsapp=f'https://wa.me/{phone}?{urlencode({"text": text}, quote_via=quote)}')
    return JsonResponse({'result': True, 'receipt': data})


@_screen
@require_GET
@_reads
def ws_returnable(request):
    """Bu tedarikçiden alınmış, iadesi tamamlanmamış satırlar."""
    supplier = _supplier(request, request.GET.get('supplier'))
    rows = (Process.objects.filter(store=request.user.store, supplier=supplier, process_type='WHOLESALE',
                                   transaction_type='PURCHASE', is_status='COMPLETED', is_deleted=False,
                                   product__isnull=False).select_related('product').order_by('-date'))
    query = (request.GET.get('q') or '').strip()
    if query:
        rows = rows.filter(Q(product__name__icontains=query) | Q(process_no__icontains=query)
                           | Q(product__barcode=query))
    data = []
    for p in rows[:200]:
        left, line = engine.returnable(p), _line(p)
        quantity = left['gram' if line['unit'] == 'g' else 'piece']
        if quantity > 0:
            data.append({**line, 'left': _num(quantity), 'no': p.process_no,
                         'at': timezone.localtime(p.date).strftime('%d.%m.%Y')})
    return JsonResponse({'result': True, 'data': data})


# ── Yazma ──────────────────────────────────────────────────────────────────

def _open(request, data):
    supplier = _supplier(request, data['supplier_id']) if data.get('supplier_id') else None
    receipt = engine.new_receipt(store=request.user.store, user=request.user, supplier=supplier, kind=Kind.GOODS,
                                 note=data.get('note'))
    if data.get('date'):
        engine.set_slip_date(receipt, data['date'])
        receipt.save(update_fields=['meta'])
    return receipt


def _set_receipt(request, data):
    receipt = engine.lock_draft(_uuid(data.get('receipt_id')), request.user.store)
    if data.get('supplier_id'):
        supplier = _supplier(request, data['supplier_id'])
        if receipt.supplier_id != supplier.pk and engine.draft_rows(receipt).filter(
                Q(returned_from__isnull=False) | Q(settlement_rate__isnull=False)).exists():
            raise ValidationError(_('Fişte bu tedarikçiye bağlı iade ya da ödeme satırı var; önce o satırı silin.'))
        receipt.supplier = supplier
    if 'note' in data:
        receipt.note = str(data['note'] or '')[:255]
    if 'date' in data:
        engine.set_slip_date(receipt, data['date'])
    receipt.save(update_fields=['supplier', 'note', 'meta'])
    return receipt


def _add(function):
    def action(request, data):
        pk = _uuid(data.get('receipt_id'))
        function(pk, user=request.user, data=data)
        return WholesaleReceipt.objects.get(pk=pk)
    return action


def _add_pool(request, data):
    """Hurda ya da bilezik havuzuna alış; havuzu bulan/açan kural eski uçlardadır."""
    from apps.process.wholesale_views import add_bracelet_to_wholesale_process, add_scrap_to_wholesale_process
    receipt = engine.lock_draft(_uuid(data.get('receipt_id')), request.user.store)

    def local(key):
        return _num(engine.dec(data.get(key))).replace('.', ',')

    scrap = data.get('pool') != 'BRACELET'
    if scrap and data.get('entry_mode') == 'PIECE':
        # Hurda havuzu toplam gramla tutulur: adet başı gram, adetle çarpılır.
        piece = engine.dec(data.get('piece'), _('Adet'), positive=True)
        data = {**data, 'gram': str(engine.dec(data.get('gram'), _('Gram')) * piece)}
    fields = {'wholesale_process_no': receipt.process_no, 'gram': local('gram'), 'product_mileage': local('mileage'),
              'iscilik_milyem': local('labor_mileage'), 'piece': str(data.get('piece') or 1),
              'entry_mode': 'PIECE' if data.get('entry_mode') == 'PIECE' else 'GRAM',
              'scrap_name' if scrap else 'bracelet_name': str(data.get('name') or '').strip()[:120]}
    post = QueryDict(mutable=True)
    post.update(fields)
    request.POST = post
    response = (add_scrap_to_wholesale_process if scrap else add_bracelet_to_wholesale_process)(request)
    body = json.loads(response.content)
    if not body.get('result'):
        raise ValidationError(body.get('error_msg') or _('Satır eklenemedi.'))
    engine.price_line(body['line_id'], user=request.user, data=data)
    return receipt


def _add_pools(request, data):
    """Hazırlanan kalemlerin tamamı fişe birlikte girer; biri hatalıysa hiçbiri girmez."""
    items = data.get('items')
    if not isinstance(items, list) or not 0 < len(items) <= 100 or not all(isinstance(i, dict) for i in items):
        raise ValidationError(_('Listeye en az bir kalem ekleyin.'))
    for item in items:
        receipt = _add_pool(request, {**item, 'receipt_id': data.get('receipt_id')})
    return receipt


def _cancel(request, data):
    _allow(request, 'cancel')
    return engine.cancel(_receipt(request, _uuid(data.get('receipt_id'))), request=request, reason=data.get('reason'))


def _settle(request, data):
    _allow(request, 'settle')
    return engine.settle(user=request.user, supplier=_supplier(request, data.get('supplier_id')), data=data)


def _adjust(request, data):
    _allow(request, 'adjust')
    return engine.adjust(user=request.user, supplier=_supplier(request, data.get('supplier_id')), data=data)


def _opening(request, data):
    _allow(request, 'opening')
    return engine.opening(user=request.user, supplier=_supplier(request, data.get('supplier_id')), data=data)


def _bind(request, data):
    if data.get('receipt_id'):
        return engine.bind_receipt(_uuid(data['receipt_id']), user=request.user, data=data)
    line = engine.bind_line(_uuid(data.get('line_id')), user=request.user, data=data)
    return get_object_or_404(WholesaleReceipt, store=request.user.store, process_no=line.process_no)


ACTIONS = {
    'open': _open,
    'set': _set_receipt,
    'goods': _add(engine.add_goods),
    'return': _add(engine.add_return),
    'cash': _add(engine.add_cash),
    'pool': _add_pool,
    'pools': _add_pools,
    'remove': lambda request, data: engine.remove_line(_uuid(data.get('line_id')), user=request.user),
    'complete': lambda request, data: engine.complete(_uuid(data.get('receipt_id')), user=request.user),
    'discard': lambda request, data: engine.cancel_draft(_uuid(data.get('receipt_id')), user=request.user),
    'settle': _settle,
    'exchange': lambda request, data: engine.exchange(
        user=request.user, supplier=_supplier(request, data.get('supplier_id')), data=data),
    'virman': lambda request, data: engine.virman(
        user=request.user, source=_supplier(request, data.get('supplier_id')),
        target=_supplier(request, data.get('target_id')), data=data),
    'adjust': _adjust,
    'opening': _opening,
    'bind': _bind,
    'cancel': _cancel,
}
# Bakiyeleri değiştiren işlemlerin yanıtı güncel ekran durumunu da taşır.
REFRESH = {'complete', 'discard', 'settle', 'exchange', 'virman', 'adjust', 'opening', 'cancel', 'open', 'set'}


@_screen
@require_POST
def ws_action(request, name):
    action = ACTIONS.get(name)
    if action is None:
        raise Http404
    try:
        data = json.loads(request.body or b'{}')
        if not isinstance(data, dict):
            raise ValueError
    except ValueError:
        return JsonResponse({'result': False, 'error_msg': _('Geçersiz istek')}, status=400)
    try:
        with transaction.atomic():
            receipt = action(request, data)
    except ValidationError as e:
        return JsonResponse({'result': False, 'error_msg': ' '.join(e.messages)}, status=400)
    except Http404:
        return JsonResponse({'result': False, 'error_msg': _('Fiş bulunamadı.')}, status=404)
    except Exception as e:
        import logging
        logging.getLogger('apps.process.wholesale').exception('wholesale action failed: %s', name)
        return JsonResponse({'result': False, 'error_msg': error_text(e)}, status=500)
    receipt = _receipt(request, receipt.pk)
    payload = {'result': True, 'receipt': _detail(receipt, request.user)}
    if name in REFRESH:
        payload['state'] = _state(request)
    return JsonResponse(payload)


# ── Fiş çıktısı ────────────────────────────────────────────────────────────

def _slip(request, receipt, *, public=False):
    detail = _detail(receipt)

    def money(value, unit):
        return f"{engine.show(Decimal(str(value)), unit)} {_('HAS') if unit == 'HS' else unit}"

    lines = [line for line in detail['lines'] if not line['canceled']]
    for line in lines:
        line['effect_text'] = money(line['effect'], line['effect_unit'])
        if line['cash']:
            line['cash_text'] = money(line['cash_amount'], line['cash_currency'])
    exchange = receipt.meta.get('exchange')
    if exchange:
        exchange = {**exchange, 'from_text': money(exchange['from_amount'], exchange['from']),
                    'to_text': money(exchange['to_amount'], exchange['to'])}
    balances = [{'before': money(b, u), 'after': money(a, u), 'unit': _('HAS') if u == 'HS' else u}
                for u, (b, a) in (receipt.meta.get('balances') or {}).items()]
    return render(request, 'management/process/wholesale_slip.html', {
        'receipt': detail, 'store': receipt.store, 'balances': balances, 'public': public,
        'lines': lines, 'exchange': exchange, 'narrow': request.GET.get('w') == '80'})


@_screen
@require_GET
@in_store_language
def ws_print(request, pk):
    return _slip(request, _receipt(request, pk))


@require_GET
def ws_public(request, token):
    """Girişsiz, imzalı bağlantı: tedarikçi yalnız kendi fişini görür."""
    try:
        pk = signing.loads(token, salt=SHARE_SALT, max_age=SHARE_MAX_AGE)
    except signing.BadSignature:
        raise Http404
    receipt = WholesaleReceipt.objects.exclude(status=Status.DRAFT).select_related(
        'supplier', 'target_supplier', 'employee', 'store').filter(pk=pk).first()
    if receipt is None:
        raise Http404
    with translation.override(store_language(receipt.store)):
        return _slip(request, receipt, public=True)
