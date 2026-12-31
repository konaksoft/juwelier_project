"""Müşteri detayı — Cari Detay akışı (salt okuma).

Müşterinin alış, satış, iade fişlerini, fişlere bağlı peşin ödemeleri,
cari hareketleri (tahsilat, ödeme, iskonto, iptal, düzeltme...) ve emanet
hareketlerini TEK kronolojik akışta döndürür.

Bakiye kuralı (cari bakiyeyle birebir):
    "Kalan Bakiye" yalnız CustomerLedger satırlarından yürür ve
    ``Customers.balance_hs`` / ``balance_eur`` ile AYNI filtre ve işaret
    kurallarını kullanır (is_active=True, is_approved=True; DEBT +,
    DEBT_DECREASING −, REVERSAL hedef tipe göre ters, CORRECTION işaretli).
    Böylece akışın son bakiyesi her zaman üstteki cari bakiyeye eşittir.

    Fişin peşin ödenen kısmı cariyi etkilemez; fişte kalan fark (veresiye /
    fazla ödeme) checkout'ta DEBT/CREDIT satırı olarak yazılır. Bu satırlar
    ayrı satır olarak değil, ait oldukları fiş satırının "cari etkisi"
    olarak gösterilir (aynı tutar iki kez görünmesin diye).

    Emanet hareketleri bilgi amaçlıdır (cari etkisi 0); emanetin cariye
    mahsubu zaten CUSTODY_OFFSET / CREDIT cari satırı olarak akışta yer alır.
"""
from __future__ import annotations

from collections import OrderedDict
from decimal import Decimal

from django.contrib.auth.decorators import login_required
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.http import require_GET

from apps.custody.models import CustomerCustodyLedger
from apps.customers.models import Customers, CustomerLedger
from apps.customers.services.customer_virman import is_virman
from apps.process.models import Process, Payment
from apps.roles.decorators import role_required
from django.utils.translation import gettext as _, gettext_lazy as _lazy

D0 = Decimal('0')

_TX_SALE = {'SALE', 'ORDER_OUT'}
_TX_BUY = {'PURCHASE', 'STOCK_IN', 'ORDER_IN'}
_TX_RETURN = {'RETURN'}

_LEDGER_LABEL = {
    'DEBT': _lazy('Borç'),
    'CREDIT': _lazy('Alacak'),
    'COLLECTION_TL': _lazy('Tahsilat'),
    'COLLECTION_FX': _lazy('Tahsilat (Döviz)'),
    'COLLECTION_HS': _lazy('Tahsilat (Has)'),
    'FX_GAIN': _lazy('Kur Farkı'),
    'FX_LOSS': _lazy('Kur Farkı'),
    'DISCOUNT': _lazy('İskonto'),
    'WRITEOFF': _lazy('Borç Silme'),
    'CUSTODY_OFFSET': _lazy('Emanet Mahsubu'),
    'REVERSAL': _lazy('İptal'),
    'CORRECTION': _lazy('Düzeltme'),
    'OVERPAYMENT': _lazy('Fazla Ödeme'),
}

_PAY_LABEL = {'CASH': _lazy('Nakit'), 'CREDIT_CARD': _lazy('Kart'), 'TRANSFER': _lazy('Havale'), 'COMMISSION': _lazy('Komisyon')}

_CUSTODY_LABEL = {
    'IN': _lazy('Emanet Bırakıldı'),
    'OUT': _lazy('Emanet Teslim'),
    'STOCK': _lazy('Emanet Stoğa'),
    'OFFSET': _lazy('Emanet Mahsup'),
    'REVERSAL': _lazy('Emanet İptal'),
}


def _d(v) -> Decimal:
    try:
        return Decimal(v or 0)
    except Exception:  # noqa: BLE001
        return D0


def _signed(r: CustomerLedger):
    """(hs, eur) bakiye etkisi — Customers._ledger_aggregate(_eur) ile aynı kural."""
    inc = set(Customers.DEBT_INCREASING_TYPES)
    dec = set(Customers.DEBT_DECREASING_TYPES)
    hs, eur = _d(r.amount_hs), _d(r.amount_eur)
    t = r.transaction_type
    if t == CustomerLedger.CORRECTION:
        s = _d(r.amount_hs_signed)
        if s > 0:
            return s, eur
        if s < 0:
            return s, -eur
        return D0, D0
    if t == CustomerLedger.REVERSAL:
        tt = r.reversal_target_type
        if tt in inc:
            return -hs, -eur
        if tt in dec:
            return hs, eur
        return D0, D0
    if t in inc:
        return hs, eur
    if t in dec:
        return -hs, -eur
    return D0, D0


def _clean_desc(desc, code, label):
    """Eski kayıtlarda açıklama ham tip koduyla başlıyor (ör. "COLLECTION_TL — EUR 50")."""
    desc = (desc or '').strip()
    if code and desc.upper().startswith(code):
        rest = desc[len(code):].lstrip(' -—:·')
        return f'{label} — {rest}' if rest else label
    return desc


def _iso(dt):
    return timezone.localtime(dt).isoformat() if dt else None


def build_flow(customer, store) -> list:
    """Kronolojik hareketler; her birinde işlem sonrası bakiye (``bal_hs``/``bal_eur``)."""
    # ── 1) Fişler (Process, process_no bazında gruplu) ──
    procs = (
        Process.objects
        .filter(store=store, customer=customer)
        # İptal edilen satırlar silinmiş (is_deleted) işaretlenir; "İptaller"
        # filtresinde görünsün diye alınır ama toplamlara girmez.
        .filter(Q(is_deleted=False) | Q(is_status='CANCELED'))
        .select_related('product')
        .order_by('date', 'id')
    )
    fis = OrderedDict()
    for p in procs:
        pno = p.process_no or f'PRC-{p.id}'
        g = fis.get(pno)
        if g is None:
            g = fis[pno] = {
                'process_no': pno, 'date': p.date, 'process_type': p.process_type or '',
                'sale_eur': D0, 'sale_hs': D0, 'buy_eur': D0, 'buy_hs': D0,
                'ret_eur': D0, 'ret_hs': D0, 'items': [], 'n': 0, 'n_cancel': 0,
                'cancel_eur': D0, 'cancel_hs': D0,
            }
        tx = (p.transaction_type or 'SALE').upper()
        cancelled = (p.is_status or '').upper() == 'CANCELED'
        g['n'] += 1
        if cancelled:
            g['n_cancel'] += 1
        name = p.product.name if p.product else '-'
        if name not in g['items']:
            g['items'].append(name)
        amt, hs = _d(p.amount), _d(p.price_hs)
        if cancelled:
            g['cancel_eur'] += amt; g['cancel_hs'] += hs
            continue
        if tx in _TX_SALE:
            g['sale_eur'] += amt; g['sale_hs'] += hs
        elif tx in _TX_RETURN:
            g['ret_eur'] += amt; g['ret_hs'] += hs
        elif tx in _TX_BUY:
            g['buy_eur'] += amt; g['buy_hs'] += hs

    # ── 2) Fişe bağlı peşin ödemeler (cariyi etkilemez) ──
    pay_by_pno = {}
    if fis:
        for y in Payment.objects.filter(process_no__in=list(fis.keys()), is_cancelled=False):
            b = pay_by_pno.setdefault(y.process_no, {'in': D0, 'out': D0, 'types': []})
            b['out' if y.is_output else 'in'] += _d(y.amount)
            lbl = _PAY_LABEL.get(y.payment_type, y.payment_type or '')
            if lbl and lbl not in b['types']:
                b['types'].append(lbl)

    # ── 3) Cari hareketler ──
    ledger = list(
        CustomerLedger.objects
        .filter(customer=customer, is_active=True, is_approved=True)
        .select_related('related_payment')
        .order_by('created_on', 'id')
    )
    # Fişin checkout farkı (DEBT/CREDIT, ödeme bağı yok) fiş satırına katılır.
    merged_ids = set()
    fis_effect = {}
    for r in ledger:
        if (r.transaction_type in (CustomerLedger.DEBT, CustomerLedger.CREDIT)
                and not r.related_payment_id and r.process_no in fis):
            merged_ids.add(r.id)
            hs, eur = _signed(r)
            e = fis_effect.setdefault(r.process_no, [D0, D0])
            e[0] += hs; e[1] += eur

    events = []
    for pno, g in fis.items():
        pay = pay_by_pno.get(pno, {'in': D0, 'out': D0, 'types': []})
        eff = fis_effect.get(pno, [D0, D0])
        if g['sale_eur'] and (g['buy_eur'] or g['ret_eur']):
            kind = 'MIXED'
        elif g['sale_eur']:
            kind = 'SALE'
        elif g['ret_eur']:
            kind = 'RETURN'
        elif g['buy_eur']:
            kind = 'PURCHASE'
        else:
            kind = 'CANCELED' if g['n_cancel'] else 'SALE'
        events.append({
            'sort': g['date'], 'cat': 'fis', 'kind': kind,
            'date': _iso(g['date']), 'process_no': pno,
            'process_type': g['process_type'],
            'items': g['items'][:4], 'items_more': max(0, len(g['items']) - 4),
            'sale_eur': g['sale_eur'], 'sale_hs': g['sale_hs'],
            'buy_eur': g['buy_eur'] + g['ret_eur'], 'buy_hs': g['buy_hs'] + g['ret_hs'],
            'paid_in': pay['in'], 'paid_out': pay['out'], 'pay_types': pay['types'],
            'cancelled': bool(g['n_cancel'] and g['n_cancel'] == g['n']),
            'partly_cancelled': bool(g['n_cancel'] and g['n_cancel'] < g['n']),
            'cancel_eur': g['cancel_eur'], 'cancel_hs': g['cancel_hs'],
            'eff_hs': eff[0], 'eff_eur': eff[1],
        })

    for r in ledger:
        if r.id in merged_ids:
            continue
        hs, eur = _signed(r)
        t = r.transaction_type
        label = _LEDGER_LABEL.get(t, t)
        if t == CustomerLedger.REVERSAL and r.reversal_target_type:
            label = f"{_LEDGER_LABEL['REVERSAL']} · {_LEDGER_LABEL.get(r.reversal_target_type, r.reversal_target_type)}"
        pay_type = ''
        if r.related_payment_id and r.related_payment:
            pay_type = _PAY_LABEL.get(r.related_payment.payment_type, r.related_payment.payment_type or '')
        if t == CustomerLedger.REVERSAL:
            cat = 'cancel'
        elif t in ('COLLECTION_TL', 'COLLECTION_FX', 'COLLECTION_HS', 'DEBT') and r.related_payment_id:
            cat = 'payment'
        elif t.startswith('COLLECTION'):
            cat = 'payment'
        elif t == 'CUSTODY_OFFSET':
            cat = 'custody'
        else:
            cat = 'ledger'
        # Müşteriye yapılan ödeme (ödeme bağlı DEBT) → "Ödeme"
        if t == CustomerLedger.DEBT and r.related_payment_id:
            label = 'Ödeme'
        if t != CustomerLedger.REVERSAL and is_virman(r.process_no):
            label = _('Müşteriler Arası Virman')
        events.append({
            'sort': r.created_on, 'cat': cat, 'kind': t,
            'date': _iso(r.created_on), 'process_no': r.process_no or '',
            'label': label, 'description': _clean_desc(r.description, t, label), 'pay_type': pay_type,
            'amount_hs': _d(r.amount_hs), 'amount_eur': _d(r.amount_eur), 'currency': r.currency or '',
            'eff_hs': hs, 'eff_eur': eur,
        })

    # ── 4) Emanet hareketleri (bilgi amaçlı) ──
    for c in (CustomerCustodyLedger.objects
              .filter(customer=customer, store=store, is_deleted=False, is_active=True)
              .select_related('product').order_by('created_on')):
        events.append({
            'sort': c.created_on, 'cat': 'custody', 'kind': 'CUSTODY_' + (c.custody_type or ''),
            'date': _iso(c.created_on), 'process_no': c.process_no or '',
            'label': _CUSTODY_LABEL.get(c.custody_type, c.custody_type),
            'description': (c.product.name if c.product else '') or c.description or '',
            'gram': _d(c.quantity_gram), 'piece': c.quantity_piece or 0,
            'amount_hs': _d(c.amount_hs), 'amount_eur': _d(c.amount_eur),
            'eff_hs': D0, 'eff_eur': D0,
        })

    # ── 5) Kronolojik sıra + yürüyen bakiye ──
    _min = timezone.now().replace(year=1970)
    events.sort(key=lambda e: e['sort'] or _min)
    run_hs, run_eur = D0, D0
    for e in events:
        run_hs += e['eff_hs']; run_eur += e['eff_eur']
        e['bal_hs'], e['bal_eur'] = run_hs, run_eur
        e['at'] = e.pop('sort')
    return events


@login_required
@role_required('CUSTOMERS_CUSTOMER_DETAIL_VIEW')
@require_GET
def cari_flow(request, customer_id):
    store = request.user.store
    customer = get_object_or_404(Customers, pk=customer_id, store=store, is_deleted=False)
    events = build_flow(customer, store)
    for e in events:
        del e['at']
    run_hs, run_eur = (events[-1]['bal_hs'], events[-1]['bal_eur']) if events else (D0, D0)

    def _out(v):
        if isinstance(v, Decimal):
            return str(v)
        if isinstance(v, dict):
            return {k: _out(x) for k, x in v.items()}
        if isinstance(v, list):
            return [_out(x) for x in v]
        return v

    totals = {
        'sale_eur': sum((e['sale_eur'] for e in events if e['cat'] == 'fis'), D0),
        'sale_hs': sum((e['sale_hs'] for e in events if e['cat'] == 'fis'), D0),
        'buy_eur': sum((e['buy_eur'] for e in events if e['cat'] == 'fis'), D0),
        'buy_hs': sum((e['buy_hs'] for e in events if e['cat'] == 'fis'), D0),
        'paid_in': sum((e['paid_in'] for e in events if e['cat'] == 'fis'), D0),
        'paid_out': sum((e['paid_out'] for e in events if e['cat'] == 'fis'), D0),
        'debt_eur': sum((e['eff_eur'] for e in events if e['eff_eur'] > 0), D0),
        'credit_eur': -sum((e['eff_eur'] for e in events if e['eff_eur'] < 0), D0),
        'balance_hs': run_hs, 'balance_eur': run_eur,
        'cari_balance_hs': customer.balance_hs, 'cari_balance_eur': customer.balance_eur,
    }
    totals['consistent'] = (abs(run_hs - _d(customer.balance_hs)) < Decimal('0.0005')
                            and abs(run_eur - _d(customer.balance_eur)) < Decimal('0.005'))
    return JsonResponse({'result': True, 'rows': _out(events), 'totals': _out(totals),
                         'count': len(events)})
