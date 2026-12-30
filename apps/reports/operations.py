"""İşlem listeleri: işlemler, alışlar, iptaller, tamirler, emanetler ve mağaza hareketleri."""
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy as _lazy

from apps.activity_logs.models import ActivityLogs
from apps.custody.models import CustomerCustodyLedger
from apps.process.models import Process
from apps.repairs.models import Repairs
from apps.roles.decorators import MENU_CUSTODY, MENU_REPAIRS, MENU_STORE

from .engine import ZERO, Card, Column, Report, Table, dec, report
from .profit import category_name, customer_name, goods, person, product_name, supplier_name, total


def process_row(process):
    return {
        'date': process.date, 'no': process.process_no, 'kind': process.get_transaction_type_display(),
        'channel': process.get_process_type_display(), 'product': product_name(process),
        'category': category_name(process), 'employee': person(process.employee),
        'party': customer_name(process.customer) or supplier_name(process.supplier),
        'piece': process.piece, 'gram': dec(process.gram), 'hs': dec(process.price_hs),
        'amount': dec(process.amount), 'vat': dec(process.vat_amount),
    }


def process_columns():
    return [Column('date', _('Tarih'), 'datetime'), Column('no', _('İşlem No')), Column('kind', _('İşlem Türü')),
            Column('channel', _('Kanal')), Column('product', _('Ürün')), Column('party', _('Müşteri / Tedarikçi')),
            Column('employee', _('Personel')), Column('piece', _('Adet'), 'int'), Column('gram', _('Gram'), 'gram'),
            Column('hs', _('Has'), 'has'), Column('vat', _('KDV'), 'money'), Column('amount', _('Tutar'), 'money')]


@report('processes', _lazy('İşlem Raporu'), 'operations', description=_lazy('Dönemdeki bütün satış, alış ve iadeler'))
def processes(ctx):
    rows = ctx.narrow([process_row(p) for p in goods(ctx).order_by('-date')],
                      kind=_('İşlem Türü'), channel=_('Kanal'), category=_('Kategori'), employee=_('Personel'))
    groups = {}
    for row in rows:
        line = groups.setdefault((row['kind'], row['channel']), {
            'kind': row['kind'], 'channel': row['channel'], 'count': 0, 'gram': ZERO, 'hs': ZERO, 'vat': ZERO,
            'amount': ZERO})
        line['count'] += 1
        for key in ('gram', 'hs', 'vat', 'amount'):
            line[key] += row[key]
    return Report(
        cards=[Card(_('Ürün Satırı'), len(rows), 'int'),
               Card(_('İşlem Sayısı'), len({row['no'] for row in rows if row['no']}), 'int'),
               *[Card(kind, sum((g['amount'] for g in groups.values() if g['kind'] == kind), ZERO))
                 for kind in dict.fromkeys(g['kind'] for g in groups.values())]],
        tables=[Table(_('Türlere Göre'), [
            Column('kind', _('İşlem Türü')), Column('channel', _('Kanal')), Column('count', _('Adet'), 'int'),
            Column('gram', _('Gram'), 'gram'), Column('hs', _('Has'), 'has'), Column('vat', _('KDV'), 'money'),
            Column('amount', _('Tutar'), 'money')], sorted(groups.values(), key=lambda g: (g['kind'], g['channel']))),
            Table(_('İşlemler'), process_columns(), rows)])


@report('purchases', _lazy('Ürün Alış Raporu'), 'operations', description=_lazy('Alınan ürünler, gram ve has karşılığı'))
def purchases(ctx):
    rows = ctx.narrow([process_row(p) for p in goods(ctx).filter(transaction_type='PURCHASE').order_by('-date')],
                      category=_('Kategori'), party=_('Müşteri / Tedarikçi'), employee=_('Personel'))
    groups = {}
    for row in rows:
        line = groups.setdefault(row['product'], {'product': row['product'], 'count': 0, 'piece': 0, 'gram': ZERO,
                                                  'hs': ZERO, 'amount': ZERO})
        line['count'] += 1
        for key in ('piece', 'gram', 'hs', 'amount'):
            line[key] += row[key] or 0
    return Report(
        cards=[Card(_('Alış Adedi'), len(rows), 'int'), Card(_('Alınan Gram'), total(rows, 'gram'), 'gram'),
               Card(_('Alınan Has'), total(rows, 'hs'), 'has'), Card(_('Alış Tutarı'), total(rows, 'amount'))],
        tables=[Table(_('Ürünlere Göre'), [
            Column('product', _('Ürün')), Column('count', _('Alış Adedi'), 'int', True),
            Column('piece', _('Adet'), 'int', True), Column('gram', _('Gram'), 'gram', True),
            Column('hs', _('Has'), 'has', True), Column('amount', _('Tutar'), 'money', True)],
            sorted(groups.values(), key=lambda g: -g['hs'])),
            Table(_('Alışlar'), process_columns(), rows)])


@report('cancelled', _lazy('İptal Edilen İşlemler'), 'control', description=_lazy('Dönemde açılıp iptal edilen işlemler'))
def cancelled(ctx):
    queryset = ctx.in_period(Process.objects.filter(store=ctx.store, is_status='CANCELED', bank_account__isnull=True))
    rows = [process_row(p) for p in queryset.select_related(
        'product', 'product__category', 'customer', 'supplier', 'employee').order_by('-date')]
    return Report(cards=[Card(_('İptal Edilen Satır'), len(rows), 'int')],
                  tables=[Table(_('İptal Edilen İşlemler'), process_columns(), rows)],
                  notes=[_('Tarih, işlemin yapıldığı tarihtir.')])


@report('repairs', _lazy('Tamir Raporu'), 'operations', menus=(MENU_REPAIRS,),
        description=_lazy('Alınan, atölyedeki ve teslim edilen tamirler'))
def repairs(ctx):
    queryset = ctx.in_period(Repairs.objects.filter(store=ctx.store, is_deleted=False), 'created_at')
    rows = [{'date': r.created_at, 'code': r.tracking_code, 'customer': customer_name(r.customer),
             'product': r.product_description or r.get_product_type_display(), 'status': r.get_status_display(),
             'workshop': r.workshop.company_name if r.workshop else '', 'gram': r.gram, 'price': r.price}
            for r in queryset.select_related('customer', 'workshop').order_by('-created_at')]
    groups = {}
    for row in rows:
        line = groups.setdefault(row['status'], {'status': row['status'], 'count': 0, 'price': ZERO})
        line['count'] += 1
        line['price'] += dec(row['price'])
    return Report(
        cards=[Card(_('Tamir Adedi'), len(rows), 'int'), Card(_('Toplam Ücret'), total(rows, 'price'))],
        tables=[Table(_('Duruma Göre'), [Column('status', _('Durum')), Column('count', _('Adet'), 'int', True),
                                         Column('price', _('Ücret'), 'money', True)], list(groups.values())),
                Table(_('Tamirler'), [
                    Column('date', _('Tarih'), 'datetime'), Column('code', _('Takip Kodu')),
                    Column('customer', _('Müşteri')), Column('product', _('Ürün')), Column('status', _('Durum')),
                    Column('workshop', _('Atölye')), Column('gram', _('Gram'), 'gram', True),
                    Column('price', _('Ücret'), 'money', True)], rows)])


def custody_lines(store):
    """Müşteriye henüz teslim edilmemiş emanetler."""
    queryset = CustomerCustodyLedger.objects.filter(
        store=store, custody_type='IN', is_active=True, is_deleted=False, is_returned=False)
    for entry in queryset.select_related('customer', 'product').order_by('created_on'):
        if not entry.is_fully_delivered:
            yield entry


@report('custody', _lazy('Emanet Raporu'), 'customers', dated=False, menus=(MENU_CUSTODY,),
        description=_lazy('Teslim edilmemiş müşteri emanetleri'))
def custody(ctx):
    today = timezone.now()
    rows = [{'date': e.created_on, 'days': (today - e.created_on).days, 'customer': customer_name(e.customer),
             'product': e.product.name if e.product else (e.description or ''), 'piece': e.remaining_quantity_piece,
             'gram': e.remaining_quantity_gram, 'hs': e.remaining_amount_hs} for e in custody_lines(ctx.store)]
    return Report(
        cards=[Card(_('Açık Emanet'), len(rows), 'int'), Card(_('Toplam Has'), total(rows, 'hs'), 'has')],
        tables=[Table(_('Emanetler'), [
            Column('date', _('Tarih'), 'date'), Column('days', _('Bekleme (gün)'), 'int'),
            Column('customer', _('Müşteri')), Column('product', _('Ürün')), Column('piece', _('Adet'), 'int', True),
            Column('gram', _('Gram'), 'gram', True), Column('hs', _('Has'), 'has', True)], rows)])


@report('activity', _lazy('Mağaza Hareketleri'), 'staff', menus=(MENU_STORE,),
        description=_lazy('Kim, ne zaman, ne yaptı'))
def activity(ctx):
    queryset = ctx.in_period(ActivityLogs.objects.filter(
        Q(created_by__store=ctx.store), is_deleted=False), 'created_on')
    rows = [{'date': a.created_on, 'user': person(a.created_by), 'title': a.title, 'text': a.description}
            for a in queryset.select_related('created_by').order_by('-created_on')[:5000]]
    groups = {}
    for row in rows:
        groups[row['user']] = groups.get(row['user'], 0) + 1
    return Report(
        cards=[Card(_('Hareket Sayısı'), len(rows), 'int')],
        tables=[Table(_('Personele Göre'), [Column('user', _('Personel')), Column('count', _('Adet'), 'int', True)],
                      [{'user': u, 'count': c} for u, c in sorted(groups.items(), key=lambda g: -g[1])]),
                Table(_('Hareketler'), [Column('date', _('Tarih'), 'datetime'), Column('user', _('Personel')),
                                        Column('title', _('Başlık')), Column('text', _('Açıklama'))], rows)],
        notes=[_('En yeni 5000 hareket gösterilir.')] if len(rows) == 5000 else [])
