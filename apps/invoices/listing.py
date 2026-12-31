"""Fatura listesi: kapsam, süzme, sıralama, özet ve indirilen raporlar.

Tablo, özet kartları ve Excel/PDF aynı süzgeci kullanır; ekranda görünen ile inen dosya ayrışmaz.
"""
import uuid
from datetime import datetime, time, timedelta
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db.models import BooleanField, Case, Count, Max, Prefetch, Q, Sum, Value, When
from django.db.models.functions import Coalesce
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.utils.translation import gettext as _

from apps.accounts.store_context import get_accessible_stores
from apps.invoices import services
from apps.invoices.formats import eur, percent_text
from apps.invoices.models import Invoice, InvoiceLine
from apps.process.models import Process
from apps.reports.engine import Card, Column, Report, Table, format_number
from apps.stores.models import Stores

TABS = ('draft', 'issued')
DATES = ('today', 'yesterday', 'this_week', 'this_month', 'custom')
PAGE_SIZES = (10, 25, 50, 100)
SORTS = {'number': 'number', 'buyer': 'buyer_name', 'date': 'moment', 'total': 'total', 'status': 'status'}
DRAFT, ISSUED, CANCELLED = Invoice.Status.DRAFT, Invoice.Status.ISSUED, Invoice.Status.CANCELLED


def visible_stores(user):
    """Kendi mağazası ve aynı firmada erişimi olan şubeler. Yazma işlemleri yalnız kendi mağazasında yapılır."""
    allowed = Q(pk=user.store_id)
    if user.store.company_id:
        allowed |= Q(pk__in=get_accessible_stores(user).filter(company_id=user.store.company_id).values('pk'))
    return Stores.objects.filter(allowed).order_by('title')


def visible_invoices(user):
    return Invoice.objects.filter(store__in=visible_stores(user))


def _bad_filter():
    return ValidationError(_('Geçersiz filtre.'))


def period(params):
    """(ilk gün, son gün); tarih seçilmemişse (None, None)."""
    choice, today = params.get('date') or '', timezone.localdate()
    if not choice or choice == 'all':
        return None, None
    if choice not in DATES:
        raise _bad_filter()
    if choice == 'today':
        return today, today
    if choice == 'yesterday':
        return (today - timedelta(days=1),) * 2
    if choice == 'this_week':
        return today - timedelta(days=today.weekday()), today
    if choice == 'this_month':
        return today.replace(day=1), today
    try:
        start, end = (parse_date(params.get(name) or '') for name in ('from', 'to'))
    except ValueError:
        raise ValidationError(_('Geçersiz tarih.'))
    if start and end and start > end:
        raise ValidationError(_('Başlangıç tarihi, bitiş tarihinden sonra olamaz!'))
    return start, end


def _day_start(day):
    return timezone.make_aware(datetime.combine(day, time.min))


def filtered(user, params):
    """Sekme dışındaki bütün süzgeçler uygulanmış faturalar."""
    rows = visible_invoices(user).annotate(moment=Coalesce('issued_at', 'created_at'))
    store = params.get('store') or 'ALL'
    if store != 'ALL':
        try:
            rows = rows.filter(store_id=uuid.UUID(store))
        except ValueError:
            raise _bad_filter()
    start, end = period(params)
    if start:
        rows = rows.filter(moment__gte=_day_start(start))
    if end:
        rows = rows.filter(moment__lt=_day_start(end + timedelta(days=1)))
    for name, field, allowed in (('status', 'status', Invoice.Status.values), ('kind', 'kind', Invoice.Kind.values),
                                 ('payment', 'payment_method', Invoice.PaymentMethod.values)):
        value = params.get(name) or ''
        if value:
            if value not in allowed:
                raise _bad_filter()
            rows = rows.filter(**{field: value})
    buyer = params.get('buyer') or ''
    if buyer:
        if buyer not in ('business', 'private'):
            raise _bad_filter()
        rows = rows.filter(buyer_is_business=buyer == 'business')
    query = (params.get('q') or '').strip()
    if query:
        rows = rows.filter(Q(number__icontains=query) | Q(buyer_name__icontains=query)
                           | Q(process_no__icontains=query) | Q(buyer_vat_id__icontains=query.replace(' ', ''))
                           | Q(original__number__icontains=query) | Q(corrects__number__icontains=query))
    return rows


def in_tab(rows, tab):
    if tab not in TABS:
        raise _bad_filter()
    return rows.filter(status=DRAFT) if tab == 'draft' else rows.exclude(status=DRAFT)


def ordered(rows, params):
    name = params.get('sort') or '-date'
    field = SORTS.get(name.lstrip('-'))
    if not field:
        raise _bad_filter()
    sign = '-' if name.startswith('-') else ''
    return rows.order_by(sign + field, '-moment', '-number', 'pk')


CORRECTIONS = Prefetch('corrections', Invoice.objects.defer('pdf', 'xml'))


def summary(rows):
    """Kart değerleri. İptal edilen fatura ile iptal faturası birbirini götürdüğü için tutara girmez; iade düşülür."""
    valid = Q(kind__in=(Invoice.Kind.INVOICE, Invoice.Kind.CORRECTION))
    data = rows.aggregate(
        count=Count('pk'), draft=Count('pk', filter=Q(status=DRAFT)), issued=Count('pk', filter=Q(status=ISSUED)),
        cancelled=Count('pk', filter=Q(status=CANCELLED)),
        issued_sum=Sum('total', filter=valid & Q(status=ISSUED)), draft_sum=Sum('total', filter=valid & Q(status=DRAFT)))
    issued_sum, draft_sum = data['issued_sum'] or Decimal('0'), data['draft_sum'] or Decimal('0')

    def share(part):
        return percent_text(format_number(Decimal(part) * 100 / data['count'] if data['count'] else 0, 1))

    return {
        'total': data['count'], 'issued': data['issued'], 'draft': data['draft'], 'cancelled': data['cancelled'],
        'issued_share': share(data['issued']), 'draft_share': share(data['draft']),
        'cancelled_share': share(data['cancelled']), 'amount': eur(issued_sum + draft_sum),
        'amount_note': _('Kesilen: %(issued)s € · Taslak: %(draft)s € · iptal edilenler hariç') % {
            'issued': format_number(issued_sum, 2), 'draft': format_number(draft_sum, 2)},
        'tabs': {'draft': data['draft'], 'issued': data['count'] - data['draft']}}


def for_display(rows):
    """Tablo satırları: büyük alanlar okunmaz, XML'in varlığı ayrıca bildirilir."""
    return rows.annotate(has_xml=Case(When(xml='', then=Value(False)), default=Value(True), output_field=BooleanField())
                         ).defer('pdf', 'xml').select_related('store', 'original', 'corrects').prefetch_related('lines', CORRECTIONS)


def mark_rows(invoices, user, can_cancel):
    """Satıra düğmelerin ve e-fatura sütununun durumunu ekler."""
    configs = {}
    for invoice in invoices:
        invoice.own = invoice.store_id == user.store_id
        invoice.can_cancel = (invoice.own and can_cancel and invoice.status == ISSUED
                              and invoice.kind == Invoice.Kind.INVOICE and not invoice.corrections.all())
        if invoice.is_draft:
            if invoice.store_id not in configs:
                configs[invoice.store_id] = services.get_settings(invoice.store)
            invoice.missing = services.issue_errors(invoice, configs[invoice.store_id])
    return invoices


def pending_sales(store, query=''):
    """Faturası ya da taslağı olmayan tamamlanmış satışlar."""
    sales = Process.objects.filter(
        store=store, transaction_type='SALE', is_status='COMPLETED', is_deleted=False, amount__gt=0,
    ).exclude(process_no__isnull=True).exclude(process_no='').exclude(product__is_currency=True).exclude(
        process_no__in=Invoice.objects.filter(
            store=store, kind=Invoice.Kind.INVOICE, status__in=[DRAFT, ISSUED]).values('process_no'))
    if query:
        sales = sales.filter(Q(process_no__icontains=query) | Q(customer__first_name__icontains=query)
                             | Q(customer__last_name__icontains=query)
                             | Q(supplier__company_name__icontains=query))
    return (sales.values('process_no', 'customer__first_name', 'customer__last_name', 'supplier__company_name')
            .annotate(total=Sum('amount'), last=Max('date')).order_by('-last')[:50])


# ── İndirilen raporlar ──

def _invoice_table(rows, title, many_stores):
    columns = [Column('number', _('Fatura No')), Column('date', _('Tarih'), 'date'), Column('buyer', _('Müşteri')),
               Column('vat_id', _('KDV numarası (USt-IdNr.)')), Column('process', _('İşlem No')),
               Column('payment', _('Ödeme')), Column('kind', _('Belge Tipi')), Column('status', _('Durum')),
               Column('net', _('Net'), 'money', True), Column('vat', _('KDV'), 'money', True),
               Column('rounding', _('Yuvarlama'), 'money', True), Column('total', _('Toplam'), 'money', True),
               Column('open', _('Açık tutar'), 'money', True)]
    if many_stores:
        columns.insert(1, Column('store', _('Mağaza')))
    data = []
    for invoice in rows.defer('pdf', 'xml').select_related('store').prefetch_related(CORRECTIONS):
        counts = invoice.kind == Invoice.Kind.INVOICE and invoice.status == ISSUED
        data.append({
            'number': invoice.number or _('Taslak'), 'date': invoice.issue_date or timezone.localtime(invoice.created_at).date(),
            'buyer': invoice.buyer_name, 'vat_id': invoice.buyer_vat_id, 'process': invoice.process_no,
            'payment': invoice.get_payment_method_display(), 'kind': invoice.get_kind_display(),
            'status': invoice.get_status_display(), 'net': invoice.total_net, 'vat': invoice.total_vat,
            'rounding': invoice.rounding, 'total': invoice.total, 'open': invoice.open_amount if counts else None, 'store': invoice.store.title})
    return Table(title, columns, data)


def _lines(rows):
    return InvoiceLine.objects.filter(invoice__in=rows.order_by().values('pk'))


def _line_table(rows, title):
    lines = _lines(rows).select_related('invoice').defer('invoice__pdf', 'invoice__xml').order_by(
        '-invoice__issued_at', '-invoice__number', 'position')
    return Table(title, [
        Column('number', _('Fatura No')), Column('date', _('Tarih'), 'date'), Column('buyer', _('Müşteri')),
        Column('description', _('Açıklama')), Column('quantity', _('Miktar'), 'gram3'), Column('unit', _('Birim')),
        Column('price', _('Birim fiyat (net)'), 'money'), Column('treatment', _('KDV türü')),
        Column('rate', _('KDV Oranı'), 'pct'), Column('net', _('Net'), 'money', True)],
        [{'number': line.invoice.number, 'date': line.invoice.issue_date, 'buyer': line.invoice.buyer_name,
          'description': line.description, 'quantity': line.quantity, 'unit': line.get_unit_display(),
          'price': line.net_unit_price, 'treatment': line.get_tax_treatment_display(), 'rate': line.vat_rate,
          'net': line.net} for line in lines])


def _product_table(rows, title):
    units = dict(InvoiceLine.Unit.choices)
    groups = (_lines(rows).values('description', 'unit').order_by('description', 'unit')
              .annotate(quantity=Sum('quantity'), net=Sum('net'), invoices=Count('invoice', distinct=True)))
    return Table(title, [
        Column('description', _('Ürün / Hizmet')), Column('quantity', _('Miktar'), 'gram3'), Column('unit', _('Birim')),
        Column('invoices', _('Belge sayısı'), 'int'), Column('net', _('Net'), 'money', True)],
        [{**group, 'unit': str(units[group['unit']])} for group in groups],
        note=_('İptal ve iade faturaları miktar ve tutardan düşülmüştür.'))


def report(user, params, what):
    """what: 'invoices' | 'lines' | 'products'. Kalem raporları yalnız kesilmiş belgelerden çıkar."""
    tab = params.get('tab') or 'draft'
    rows = ordered(in_tab(filtered(user, params), tab), params)
    if what == 'invoices':
        title = _('Taslak Faturalar') if tab == 'draft' else _('Kesilen Faturalar')
        store = params.get('store') or 'ALL'
        table = _invoice_table(rows, title, store == 'ALL' and visible_stores(user).count() > 1)
        total = table.total_row() or {}
        cards = [Card(_('Belge sayısı'), len(table.rows), 'int'), Card(_('Net'), total.get('net', 0)),
                 Card(_('KDV'), total.get('vat', 0)), Card(_('Toplam'), total.get('total', 0))]
        return title, Report(cards=cards, tables=[table])
    if tab != 'issued':
        raise ValidationError(_('Bu rapor yalnız kesilen faturalar için alınır.'))
    title, build = {'lines': (_('Fatura Kalemleri'), _line_table), 'products': (_('Ürün Özeti'), _product_table)}[what]
    return title, Report(tables=[build(rows, title)])
