"""Sipariş, fatura, atölye ve veri kontrol raporları."""
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy as _lazy

from apps.customer_orders.models import CustomerOrder, CustomerOrderItem, CustomerOrderPayment
from apps.invoices.models import Invoice, InvoiceLine, TaxTreatment, money
from apps.process.models import Payment
from apps.repairs.models import Repairs
from apps.roles.decorators import MENU_BANK, MENU_CUSTOMERS, MENU_REPAIRS, MENU_RETAIL, MENU_WORKSHOPS

from .engine import ZERO, Card, Column, Report, Table, dec, format_number, report
from .profit import PROFIT, customer_name, goods, person, sale_row, supplier_name, total
from .stock import snapshots, stock_value

ORDER_MENUS = (MENU_RETAIL, MENU_CUSTOMERS)


@report('orders', _lazy('Sipariş Raporu'), 'operations', menus=ORDER_MENUS,
        description=_lazy('Alınan siparişler, tahsilat ve kalan tutar'))
def orders(ctx):
    today = timezone.localdate()
    rows = []
    for order in ctx.in_period(CustomerOrder.objects.filter(store=ctx.store), 'created_at').select_related(
            'customer', 'created_by').order_by('-created_at'):
        # Sipariş kendi para biriminde tutulur; toplamlar sipariş günündeki kurla ana para birimine çevrilir.
        rate = dec(order.fx_rate)
        waiting = order.status in CustomerOrder.OPEN_STATUSES
        rows.append({
            'date': order.created_at, 'no': order.order_no, 'customer': customer_name(order.customer),
            'status': str(order.get_status_display()), 'open': waiting, 'due': order.estimated_delivery,
            'late': waiting and order.estimated_delivery is not None and order.estimated_delivery < today,
            'code': order.currency, 'total': order.total * rate if order.status != 'CANCELED' else ZERO,
            'collected': (order.collected + order.transferred) * rate, 'remaining': order.remaining * rate,
            'employee': person(order.created_by)})
    rows = ctx.narrow(rows, status=_('Durum'), employee=_('Personel'))
    groups = {}
    for row in rows:
        line = groups.setdefault(row['status'], {'status': row['status'], 'count': 0, 'total': ZERO, 'collected': ZERO,
                                                 'remaining': ZERO})
        line['count'] += 1
        for key in ('total', 'collected', 'remaining'):
            line[key] += row[key]
    late = sum(1 for row in rows if row['late'])
    foreign = any(row['code'] != ctx.currency for row in rows)
    return Report(
        cards=[Card(_('Sipariş Sayısı'), len(rows), 'int'), Card(_('Açık Sipariş'), sum(1 for r in rows if r['open']), 'int'),
               Card(_('Geciken Sipariş'), late, 'int', tone='neg' if late else ''),
               Card(_('Sipariş Tutarı'), total(rows, 'total')), Card(_('Tahsil Edilen'), total(rows, 'collected')),
               Card(_('Kalan'), total(rows, 'remaining'))],
        tables=[Table(_('Siparişler'), [
            Column('date', _('Tarih'), 'datetime'), Column('no', _('Sipariş No')), Column('customer', _('Müşteri')),
            Column('status', _('Durum')), Column('due', _('Teslim Tarihi'), 'date'), Column('employee', _('Personel')),
            Column('total', _('Tutar'), 'money', True), Column('collected', _('Tahsil Edilen'), 'money', True),
            Column('remaining', _('Kalan'), 'money', True)], rows),
            Table(_('Duruma Göre'), [
                Column('status', _('Durum')), Column('count', _('Adet'), 'int', True),
                Column('total', _('Tutar'), 'money', True), Column('collected', _('Tahsil Edilen'), 'money', True),
                Column('remaining', _('Kalan'), 'money', True)], list(groups.values()))],
        notes=[_('Başka para birimindeki siparişler, sipariş günündeki kurla %(code)s olarak gösterilir.')
               % {'code': ctx.currency}] if foreign else [])


@report('order_items', _lazy('Sipariş Ürünleri'), 'operations', menus=ORDER_MENUS,
        description=_lazy('Sipariş edilen ürünler, tedarik ve teslim durumu'))
def order_items(ctx):
    rows = [{'date': i.order.created_at, 'no': i.order.order_no, 'customer': customer_name(i.order.customer),
             'product': i.name, 'type': str(i.get_order_type_display()), 'karat': i.karat or '',
             'quantity': f'{format_number(i.quantity, 0 if i.unit == "PIECE" else 3)} {i.get_unit_display()}',
             'delivered': f'{format_number(i.delivered_quantity, 0 if i.unit == "PIECE" else 3)} {i.get_unit_display()}',
             'supplier': supplier_name(i.supplier), 'status': str(i.get_status_display()), 'due': i.order.estimated_delivery,
             'total': i.total * dec(i.order.fx_rate) if i.status != 'CANCELED' else ZERO}
            for i in ctx.in_period(CustomerOrderItem.objects.filter(order__store=ctx.store), 'order__created_at')
            .select_related('order', 'order__customer', 'supplier').order_by('-order__created_at', 'position')]
    rows = ctx.narrow(rows, status=_('Durum'), type=_('Tür'), supplier=_('Tedarikçi'))
    return Report(
        cards=[Card(_('Ürün Satırı'), len(rows), 'int'), Card(_('Tutar'), total(rows, 'total'))],
        tables=[Table(_('Sipariş Ürünleri'), [
            Column('date', _('Tarih'), 'date'), Column('no', _('Sipariş No')), Column('customer', _('Müşteri')),
            Column('product', _('Ürün')), Column('type', _('Tür')), Column('karat', _('Ayar')),
            Column('quantity', _('Miktar')), Column('delivered', _('Teslim Edilen')), Column('supplier', _('Tedarikçi')),
            Column('status', _('Durum')), Column('due', _('Teslim Tarihi'), 'date'),
            Column('total', _('Tutar'), 'money', True)], rows)])


@report('order_payments', _lazy('Sipariş Tahsilatları'), 'cash', menus=ORDER_MENUS,
        description=_lazy('Siparişlerden alınan kaparo ve ödemeler, iadeler'))
def order_payments(ctx):
    kinds = dict(Payment.PAYMENT_TYPE_CHOICES)
    rows = []
    for p in ctx.in_period(CustomerOrderPayment.objects.filter(
            order__store=ctx.store, kind__in=('COLLECTION', 'REFUND')), 'created_at').select_related(
            'order', 'order__customer', 'cashbox', 'created_by').order_by('-created_at'):
        amount = abs(p.amount_base)
        rows.append({'date': p.created_at, 'no': p.order.order_no, 'customer': customer_name(p.order.customer),
                     'kind': str(p.get_kind_display()), 'deposit': _('Kaparo') if p.is_deposit else '',
                     'type': str(kinds.get(p.payment_type, p.payment_type)), 'account': p.cashbox.name if p.cashbox else '',
                     'in': amount if p.kind == 'COLLECTION' else None, 'out': amount if p.kind == 'REFUND' else None,
                     'user': person(p.created_by)})
    rows = ctx.narrow(rows, type=_('Ödeme Türü'), account=_('Hesap'))
    money_in, money_out = total(rows, 'in'), total(rows, 'out')
    return Report(
        cards=[Card(_('Tahsilat'), money_in), Card(_('İade'), money_out), Card(_('Net'), money_in - money_out)],
        tables=[Table(_('Tahsilatlar'), [
            Column('date', _('Tarih'), 'datetime'), Column('no', _('Sipariş No')), Column('customer', _('Müşteri')),
            Column('kind', _('İşlem Türü')), Column('deposit', _('Kaparo')), Column('type', _('Ödeme Türü')),
            Column('account', _('Hesap')), Column('user', _('Personel')), Column('in', _('Giren'), 'money', True),
            Column('out', _('Çıkan'), 'money', True)], rows)])


def issued(ctx):
    """Dönemde kesilen faturalar ve iptal faturaları; iptal faturası eksi tutarlıdır."""
    return Invoice.objects.filter(store=ctx.store, issue_date__range=(ctx.start, ctx.end)).exclude(status='DRAFT')


@report('invoices', _lazy('Fatura Raporu'), 'control', menus=(MENU_BANK,),
        description=_lazy('Kesilen faturalar, KDV ve açık tutarlar'))
def invoices(ctx):
    rows = [{'date': i.issue_date, 'no': i.number, 'kind': str(i.get_kind_display()), 'buyer': i.buyer_name,
             'status': str(i.get_status_display()), 'live': i.kind == 'INVOICE' and i.status == 'ISSUED',
             'payment': str(i.get_payment_method_display()), 'due': i.due_date, 'net': i.total_net, 'vat': i.total_vat,
             'total': i.total, 'open': i.open_amount if i.kind == 'INVOICE' and i.status == 'ISSUED' else ZERO}
            for i in issued(ctx).defer('pdf', 'xml').prefetch_related('corrections').order_by('-issue_date', '-number')]
    rows = ctx.narrow(rows, kind=_('Tür'), status=_('Durum'), payment=_('Ödeme Türü'))
    return Report(
        cards=[Card(_('Fatura Sayısı'), len(rows), 'int'), Card(_('Net Tutar'), total(rows, 'net')),
               Card(_('KDV'), total(rows, 'vat')), Card(_('Toplam'), total(rows, 'total')),
               Card(_('Açık Tutar'), total(rows, 'open'))],
        tables=[Table(_('Faturalar'), [
            Column('date', _('Fatura Tarihi'), 'date'), Column('no', _('Fatura No')), Column('kind', _('Tür')),
            Column('buyer', _('Alıcı')), Column('status', _('Durum')), Column('payment', _('Ödeme Türü')),
            Column('due', _('Vade'), 'date'), Column('net', _('Net Tutar'), 'money', True),
            Column('vat', _('KDV'), 'money', True), Column('total', _('Toplam'), 'money', True),
            Column('open', _('Açık Tutar'), 'money', True)], rows)],
        notes=[_('Taslaklar bu rapora girmez. İptal faturası eksi tutarla yer alır ve iptal edilen faturayı sıfırlar.')])


@report('invoice_vat', _lazy('KDV Özeti'), 'control', menus=(MENU_BANK,),
        description=_lazy('Kesilen faturaların KDV türüne ve oranına göre dökümü'))
def invoice_vat(ctx):
    names, groups, months = dict(TaxTreatment.choices), {}, {}
    for line in InvoiceLine.objects.filter(invoice__in=issued(ctx).order_by().values('pk')).values(
            'tax_treatment', 'vat_rate', 'net', 'invoice_id'):
        group = groups.setdefault((line['tax_treatment'], line['vat_rate']), {
            'name': str(names.get(line['tax_treatment'], line['tax_treatment'])), 'rate': line['vat_rate'],
            'invoices': set(), 'net': ZERO, 'by': {}})
        group['invoices'].add(line['invoice_id'])
        group['net'] += line['net']
        group['by'][line['invoice_id']] = group['by'].get(line['invoice_id'], ZERO) + line['net']
    for group in groups.values():
        # KDV her faturada bir kez yuvarlanır; faturadaki tutarla aynı kalması için fatura fatura hesaplanır.
        group['vat'] = sum((money(net * group['rate'] / 100) for net in group['by'].values()), ZERO)
        group['count'] = len(group['invoices'])
    net = vat = gross = ZERO
    for i in issued(ctx).only('issue_date', 'total_net', 'total_vat', 'total'):
        line = months.setdefault(i.issue_date.replace(day=1), {'month': f'{i.issue_date:%m.%Y}', 'count': 0, 'net': ZERO,
                                                               'vat': ZERO, 'total': ZERO})
        line['count'] += 1
        line['net'] += i.total_net
        line['vat'] += i.total_vat
        line['total'] += i.total
        net, vat, gross = net + i.total_net, vat + i.total_vat, gross + i.total
    return Report(
        cards=[Card(_('Net Tutar'), net), Card(_('KDV'), vat), Card(_('Toplam'), gross)],
        tables=[Table(_('KDV Türüne Göre'), [
            Column('name', _('KDV Türü')), Column('rate', _('Oran %'), 'fx'), Column('count', _('Fatura Sayısı'), 'int'),
            Column('net', _('Net Tutar'), 'money', True), Column('vat', _('KDV'), 'money', True)],
            sorted(groups.values(), key=lambda g: -g['net'])),
            Table(_('Aylara Göre'), [
                Column('month', _('Ay')), Column('count', _('Fatura Sayısı'), 'int', True),
                Column('net', _('Net Tutar'), 'money', True), Column('vat', _('KDV'), 'money', True),
                Column('total', _('Toplam'), 'money', True)], [months[key] for key in sorted(months)])],
        notes=[_('Yalnız kesilen faturaları içerir; faturasız satışlar dahil değildir. Vergi beyanı için mali müşavirinize danışın.')])


@report('uninvoiced', _lazy('Faturası Kesilmemiş Satışlar'), 'control', menus=(MENU_BANK,),
        description=_lazy('Tamamlanmış ama faturası olmayan satışlar'))
def uninvoiced(ctx):
    lines = {}
    for p in goods(ctx).filter(transaction_type='SALE').exclude(process_no__isnull=True).exclude(process_no=''):
        line = lines.setdefault(p.process_no, {
            'date': p.date, 'no': p.process_no, 'channel': str(p.get_process_type_display()),
            'customer': customer_name(p.customer) or supplier_name(p.supplier), 'employee': person(p.employee),
            'count': 0, 'amount': ZERO})
        line['count'] += 1
        line['amount'] += dec(p.amount)
    done = set(Invoice.objects.filter(store=ctx.store, kind='INVOICE', status='ISSUED').exclude(
        process_no='').values_list('process_no', flat=True))
    rows = sorted((line for no, line in lines.items() if no not in done), key=lambda line: line['date'], reverse=True)
    rows = ctx.narrow(rows, channel=_('Kanal'), employee=_('Personel'))
    return Report(
        cards=[Card(_('Satış Sayısı'), len(lines), 'int'), Card(_('Faturasız Satış'), len(rows), 'int'),
               Card(_('Faturasız Tutar'), total(rows, 'amount'))],
        tables=[Table(_('Faturası Kesilmemiş Satışlar'), [
            Column('date', _('Tarih'), 'datetime'), Column('no', _('İşlem No')), Column('channel', _('Kanal')),
            Column('customer', _('Müşteri')), Column('employee', _('Personel')), Column('count', _('Ürün Satırı'), 'int', True),
            Column('amount', _('Tutar'), 'money', True)], rows)])


@report('workshops', _lazy('Atölye Toplu Rapor'), 'operations', menus=(MENU_WORKSHOPS, MENU_REPAIRS),
        description=_lazy('Atölye atölye tamirler, bekleyen ve teslim edilenler'))
def workshops(ctx):
    lines, waiting, now = {}, [], timezone.now()
    repairs = Repairs.objects.filter(store=ctx.store, is_deleted=False, workshop__isnull=False).select_related(
        'workshop', 'customer').order_by('created_at')

    def line_of(workshop):
        return lines.setdefault(workshop.pk, {'name': workshop.company_name, 'phone': workshop.phone or '', 'count': 0,
                                              'inside': 0, 'gram': ZERO, 'price': ZERO})
    for r in ctx.in_period(repairs, 'created_at'):
        line = line_of(r.workshop)
        line['count'] += 1
        line['gram'] += dec(r.gram)
        line['price'] += dec(r.price)
    # Atölyede bekleyenler döneme bakılmadan gösterilir.
    for r in repairs.filter(status='workshop'):
        line_of(r.workshop)['inside'] += 1
        since = r.moved_to_workshop_at or r.created_at
        waiting.append({'name': r.workshop.company_name, 'code': r.tracking_code, 'customer': customer_name(r.customer),
                        'product': r.product_description or r.get_product_type_display(), 'since': since,
                        'days': (now - since).days, 'gram': r.gram})
    rows = sorted(lines.values(), key=lambda line: -line['count'])
    return Report(
        cards=[Card(_('Atölye Sayısı'), len(rows), 'int'), Card(_('Tamir Adedi'), total(rows, 'count'), 'int'),
               Card(_('Şu An Atölyede'), len(waiting), 'int'), Card(_('Toplam Ücret'), total(rows, 'price'))],
        tables=[Table(_('Atölyeler'), [
            Column('name', _('Atölye')), Column('phone', _('Telefon')), Column('count', _('Tamir Adedi'), 'int', True),
            Column('inside', _('Şu An Atölyede'), 'int', True), Column('gram', _('Gram'), 'gram', True),
            Column('price', _('Ücret'), 'money', True)], rows),
            Table(_('Atölyede Bekleyenler'), [
                Column('name', _('Atölye')), Column('code', _('Takip Kodu')), Column('customer', _('Müşteri')),
                Column('product', _('Ürün')), Column('since', _('Gönderilme'), 'date'),
                Column('days', _('Bekleme (gün)'), 'int'), Column('gram', _('Gram'), 'gram', True)], waiting)])


def findings(ctx):
    """Raporları yanlış gösterebilecek kayıtlar: (başlık, açıklama, satır listesi)."""
    sales = [sale_row(p) for p in goods(ctx).filter(transaction_type='SALE')]
    missing = [(r['no'], r['product']) for r in sales if r['cost'] is None and r['revenue']]
    losses = [(r['no'], r['product']) for r in sales if r['profit'] is not None and r['profit'] < 0]
    unnamed = [(r['no'], r['product']) for r in sales if not r['employee']]
    negative, costless = [], []
    for item in snapshots(ctx.store):
        if item.stock_pieces < 0 or dec(item.stock_gram) < 0:
            negative.append(('', item.product.name))
        elif stock_value(item)[1] is None:
            costless.append(('', item.product.name))
    loose = ctx.in_period(Payment.objects.filter(
        Q(bank_account__isnull=True) & Q(process_group__store=ctx.store), is_cancelled=False, is_approved=True))
    return [
        (_('Maliyeti kayıtlı olmayan satış'), _('Bu satışlar kâra girmez.'), missing),
        (_('Maliyetinin altında satış'), _('Satış fiyatını ya da ürün maliyetini kontrol edin.'), losses),
        (_('Personeli belli olmayan satış'), _('Personel raporunda adsız görünür.'), unnamed),
        (_('Eksiye düşen stok'), _('Eksik alış girişi ya da fazla satış olabilir.'), negative),
        (_('Maliyeti olmayan stok'), _('Bu ürünler varlık toplamına maliyetsiz girer.'), costless),
        (_('Kasaya bağlı olmayan para hareketi'), _('Hiçbir kasa bakiyesinde görünmez.'),
         [(p.process_no or '', p.get_payment_type_display()) for p in loose]),
    ]


@report('data_quality', _lazy('Veri Kalitesi Raporu'), 'control', permission=PROFIT,
        description=_lazy('Raporları etkileyen eksik ve hatalı kayıtlar'))
def data_quality(ctx):
    found = findings(ctx)
    return Report(
        cards=[Card(title, len(items), 'int', tone='neg' if items else '') for title, _text, items in found],
        tables=[Table(_('Kontroller'), [
            Column('title', _('Kontrol')), Column('count', _('Adet'), 'int'), Column('text', _('Açıklama'))],
            [{'title': title, 'count': len(items), 'text': text} for title, text, items in found]),
            Table(_('Kayıtlar'), [Column('title', _('Kontrol')), Column('no', _('İşlem No')), Column('name', _('Kayıt'))],
                  [{'title': title, 'no': no, 'name': name} for title, _text, items in found for no, name in items])],
        notes=[_('Satış ve para hareketleri seçili dönemden, stok bugünkü durumdan okunur.')])
