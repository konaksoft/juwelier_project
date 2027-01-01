"""Fatura iş kuralları: satıştan taslak, kesme, iptal."""
import uuid
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone
from django.utils.translation import gettext as _

from apps.invoices.einvoice import build_xml
from apps.invoices.models import (
    Invoice, InvoiceCounter, InvoiceLine, InvoiceSettings, TaxTreatment, money,
)
from apps.invoices.pdf import build_pdf
from apps.process.models import Payment, Process
from apps.roles.decorators import MENU_BANK, has_menu
from apps.stores.models import Stores

SMALL_AMOUNT_LIMIT = Decimal('250')  # §33 UStDV: bu tutara kadar alıcı bilgisi gerekmez
VAT_PERCENT = (settings.VAT_RATE * 100).normalize()
PAYMENT_METHODS = {'CASH': 'CASH', 'CREDIT_CARD': 'CARD', 'TRANSFER': 'TRANSFER'}


def valid_iban(iban):
    """Boşluksuz, büyük harfli IBAN'ın uzunluğu ve kontrol sayısı doğru mu?"""
    if not 15 <= len(iban) <= 34 or not (iban.isascii() and iban.isalnum()):
        return False
    return int(''.join(str(int(char, 36)) for char in iban[4:] + iban[:4])) % 97 == 1


def get_settings(store):
    """Mağazanın fatura bilgileri; ilk açılışta mağaza ve firma kaydından doldurulur."""
    found = InvoiceSettings.objects.filter(store=store).first()
    if found:
        return found
    company = store.company
    return InvoiceSettings(
        store=store, legal_name=(company and company.title) or store.title or '',
        street=(store.address or (company and company.address) or '')[:255],
        postal_code=store.postal_code or (company and company.postal_code) or '',
        city=store.city or (company and company.city) or '',
        phone=store.phone or '', email=store.email or '', iban=(company and company.iban) or '',
        number_prefix=free_prefix(store))


def prefix_in_use(store, prefix):
    """Aynı firmanın başka şubesi bu ön eki kullanıyor mu? Numara firma genelinde tek olmalıdır."""
    if not store.company_id:
        return False
    return InvoiceSettings.objects.filter(
        store__company_id=store.company_id, number_prefix__iexact=prefix).exclude(store=store).exists()


def free_prefix(store):
    prefix, n = 'RE', 1
    while prefix_in_use(store, prefix):
        n += 1
        prefix = f'RE{n}'
    return prefix


def sale_rows(store, process_no):
    return (Process.objects.filter(store=store, process_no=process_no, transaction_type='SALE',
                                   is_status='COMPLETED', is_deleted=False, amount__gt=0)
            .select_related('product', 'product__category', 'customer', 'supplier').order_by('date'))


def is_currency(process):
    product = process.product
    return bool(product and (product.is_currency or getattr(product.category, 'name', '') == 'Döviz'))


def suggest_treatment(process, small_business):
    """Taslaktaki ilk öneri; son kararı kullanıcı verir. Satışta KDV alındıysa fatura da KDV'lidir."""
    if small_business:
        return TaxTreatment.SMALL_BUSINESS
    product = process.product
    if process.vat_amount or not product or product.is_scrap or product.material_type != 'GOLD':
        return TaxTreatment.STANDARD
    # §25c: külçe en az 995, sikke en az 900 milyem; sikkede ürün kartındaki KDV muafiyeti belirler
    minimum = 995 if product.is_gram_bullion else 900
    if (product.is_gram_bullion or product.is_vat_exempt) and (product.product_mileage or 0) >= minimum:
        return TaxTreatment.INVESTMENT_GOLD
    return TaxTreatment.STANDARD


def customer_buyer(customer):
    return {
        'customer': customer, 'buyer_name': str(customer).strip()[:255],
        'buyer_is_business': customer.customer_type == customer.CustomerType.COMPANY, 'buyer_vat_id': customer.vat_id,
        'buyer_street': (customer.address or '')[:255], 'buyer_postal_code': customer.postal_code,
        'buyer_city': customer.city.name if customer.city else '', 'buyer_email': customer.email or ''}


def supplier_buyer(supplier):
    return {
        'supplier': supplier, 'buyer_is_business': True, 'buyer_name': supplier.company_name or '',
        'buyer_street': (supplier.company_address or '')[:255],
        'buyer_postal_code': supplier.post_code or '',
        'buyer_city': supplier.city.name if supplier.city else '', 'buyer_email': supplier.email or ''}


def _buyer_fields(rows):
    customer = next((r.customer for r in rows if r.customer), None)
    if customer:
        return customer_buyer(customer)
    supplier = next((r.supplier for r in rows if r.supplier), None)
    return supplier_buyer(supplier) if supplier else {}


def _paid_for_sale(store, process_no, total):
    """Satış için alınan para ve takasta sayılan mal; ödeme yöntemi en büyük ödemeden gelir."""
    payments = Payment.objects.filter(
        process_no=process_no, is_cancelled=False, payment_type__in=PAYMENT_METHODS)
    received = payments.filter(is_output=False)
    paid = received.aggregate(s=Sum('amount'))['s'] or Decimal('0')
    paid -= payments.filter(is_output=True).aggregate(s=Sum('amount'))['s'] or Decimal('0')
    paid += Process.objects.filter(
        store=store, process_no=process_no, transaction_type__in=['PURCHASE', 'RETURN'],
        is_status='COMPLETED', is_deleted=False).aggregate(s=Sum('amount'))['s'] or Decimal('0')
    biggest = received.order_by('-amount').first()
    method = PAYMENT_METHODS[biggest.payment_type] if biggest else Invoice.PaymentMethod.CASH
    return max(Decimal('0'), min(money(paid), total)), method


def active_invoice(store, process_no):
    return Invoice.objects.filter(
        store=store, process_no=process_no, kind=Invoice.Kind.INVOICE,
        status__in=[Invoice.Status.DRAFT, Invoice.Status.ISSUED]).first()


@transaction.atomic
def draft_from_sale(store, process_no, user):
    """Tamamlanmış satıştan taslak hazırlar; satışın geçerli faturası varsa onu döner."""
    # Aynı satış için iki isteğin iki taslak açmasını önler
    locked = list(sale_rows(store, process_no).select_related(None).select_for_update())
    existing = active_invoice(store, process_no)
    if existing:
        return existing
    rows = [r for r in sale_rows(store, process_no) if not is_currency(r)] if locked else []
    if not rows:
        raise ValidationError(_('Bu işlemde faturası kesilebilecek tamamlanmış satış yok.'))
    config = get_settings(store)
    total = sum((money(r.amount) for r in rows), Decimal('0'))
    paid, method = _paid_for_sale(store, process_no, total)
    invoice = Invoice.objects.create(
        store=store, process_no=process_no, created_by=user, prices_include_vat=True,
        delivery_date=timezone.localtime(rows[0].date).date(), paid_amount=paid, payment_method=method,
        **_buyer_fields(rows))
    for position, row in enumerate(rows, 1):
        by_piece = bool(row.piece) and not (row.product and row.product.is_gram_bullion and row.gram)
        quantity = Decimal(row.piece) if by_piece else (row.gram or Decimal('1'))
        unit = InvoiceLine.Unit.GRAM if not by_piece and row.gram else InvoiceLine.Unit.PIECE
        amount = money(row.amount)
        line = InvoiceLine(
            invoice=invoice, position=position, process=row, from_sale=True, sale_vat=row.vat_amount or 0,
            description=((row.product and row.product.name) or 'Schmuck')[:255], quantity=quantity, unit=unit,
            unit_price=(amount / quantity).quantize(Decimal('0.0001')), amount=amount,
            tax_treatment=suggest_treatment(row, config.small_business))
        line.calculate()
        line.save()
    invoice.recalculate()
    invoice.save()
    return invoice


def new_draft(store, user):
    invoice = Invoice.objects.create(store=store, created_by=user,
                                     delivery_date=timezone.localdate(), payment_method='TRANSFER')
    return invoice


def issue_errors(invoice, config):
    """Faturanın kesilmesine engel eksikler; hepsi birden gösterilir."""
    errors = []
    lines = list(invoice.lines.all())
    treatments = {line.tax_treatment for line in lines}
    if not all([config.legal_name, config.street, config.postal_code, config.city]):
        errors.append(_('Fatura ayarlarında firma unvanı ve tam adres yazılmalıdır.'))
    if not (config.tax_number or config.vat_id):
        errors.append(_('Fatura ayarlarında vergi numarası ya da KDV numarası yazılmalıdır.'))
    if not lines:
        errors.append(_('Faturada en az bir kalem olmalıdır.'))
    if any(l.quantity <= 0 or l.amount <= 0 or not l.description.strip() for l in lines):
        errors.append(_('Her kalemin açıklaması, miktarı ve tutarı olmalıdır.'))
    if not invoice.delivery_date:
        errors.append(_('Teslim tarihi yazılmalıdır.'))
    needs_buyer = invoice.total > SMALL_AMOUNT_LIMIT or TaxTreatment.REVERSE_CHARGE in treatments
    if needs_buyer and not all([invoice.buyer_name, invoice.buyer_street, invoice.buyer_postal_code,
                                invoice.buyer_city]):
        errors.append(_('250 € üzerindeki faturada alıcının adı ve tam adresi yazılmalıdır.'))
    if TaxTreatment.REVERSE_CHARGE in treatments and not (invoice.buyer_is_business and invoice.buyer_vat_id):
        errors.append(_('KDV alıcıdaysa (§13b) alıcı işletme olmalı ve KDV numarası yazılmalıdır.'))
    if config.small_business and treatments - {TaxTreatment.SMALL_BUSINESS}:
        errors.append(_('Küçük işletme olarak ayarlısınız; bütün kalemler §19 seçilmelidir.'))
    if not config.small_business and TaxTreatment.SMALL_BUSINESS in treatments:
        errors.append(_('§19 yalnız ayarlarda küçük işletme seçiliyse kullanılabilir.'))
    if not Decimal('0') <= invoice.paid_amount <= max(invoice.total, Decimal('0')):
        errors.append(_('Ödenen tutar sıfır ile fatura toplamı arasında olmalıdır.'))
    if invoice.process_no and not _sale_unchanged(invoice, lines):
        errors.append(_('Satış iptal edilmiş ya da değişmiş; taslağı silip yeniden hazırlayın.'))
    return errors


def _sale_unchanged(invoice, lines):
    rows = {r.pk: money(r.amount) for r in sale_rows(invoice.store, invoice.process_no) if not is_currency(r)}
    return rows == {l.process_id: l.amount for l in lines if l.from_sale}


def warnings(invoice):
    """Kesmeyi engellemeyen, kullanıcının bilmesi gereken durumlar."""
    result = []
    if any(l.sale_vat and l.tax_treatment != TaxTreatment.STANDARD for l in invoice.lines.all()):
        result.append(_(
            'Bu satışta müşteriden KDV alınmış ama kalemde KDV yok; satış kaydı ile fatura farklı KDV gösterecek.'))
    return result


def _next_number(store, config, year):
    # Aynı firmanın şubeleri numarayı sırayla alır; benzersizlik denetimi yarışa girmez
    list(Stores.objects.filter(company_id=store.company_id, company__isnull=False)
         .order_by('pk').select_for_update().values_list('pk', flat=True))
    counter, created = InvoiceCounter.objects.select_for_update().get_or_create(
        store=store, year=year, defaults={'last_number': max(config.first_number, 1) - 1})
    counter.last_number += 1
    counter.save(update_fields=['last_number'])
    number = f'{config.number_prefix}-{year}-{counter.last_number:05d}'
    same_issuer = Invoice.objects.filter(number__iexact=number)
    same_issuer = same_issuer.filter(store__company_id=store.company_id) if store.company_id \
        else same_issuer.filter(store=store)
    if same_issuer.exists():
        raise ValidationError(_('Bu fatura numarası daha önce kullanılmış; ayarlardan ön eki değiştirin.'))
    return number


def _finalize(invoice, config):
    today = timezone.localdate()
    invoice.number = _next_number(invoice.store, config, today.year)
    invoice.status = Invoice.Status.ISSUED
    invoice.issue_date = today
    invoice.issued_at = timezone.now()
    if invoice.open_amount > 0:
        invoice.due_date = invoice.due_date or today + timedelta(days=config.payment_days)
    else:
        invoice.due_date = None
    invoice.xml = build_xml(invoice) if invoice.buyer_name else ''
    invoice.pdf = build_pdf(invoice)
    invoice.save()


@transaction.atomic
def issue(invoice_id, store):
    invoice = Invoice.objects.select_for_update().get(pk=invoice_id, store=store)
    if not invoice.is_draft:
        raise ValidationError(_('Bu fatura zaten kesilmiş.'))
    config = get_settings(store)
    for line in invoice.lines.all():
        line.calculate()
        line.save()
    invoice.recalculate()
    errors = issue_errors(invoice, config)
    if errors:
        raise ValidationError(errors)
    invoice.seller = config.seller_snapshot()
    _finalize(invoice, config)
    if invoice.process_no:
        _mark_sale(invoice, invoice.number)
    return invoice


@transaction.atomic
def delete_draft(invoice_id, store):
    """Satır kilitlenir: o sırada kesilen fatura taslak sanılıp silinemez."""
    Invoice.objects.select_for_update().get(pk=invoice_id, store=store).delete()


def _mark_sale(invoice, number):
    ids = [l.process_id for l in invoice.lines.all() if l.process_id]
    Process.objects.filter(pk__in=ids, store=invoice.store).update(invoice_no=number)


# İptal ve iade faturasının asıl faturadan aynen aldığı alanlar
COPIED = ('process_no', 'delivery_date', 'customer', 'supplier', 'buyer_is_business', 'buyer_name', 'buyer_street',
          'buyer_postal_code', 'buyer_city', 'buyer_country', 'buyer_vat_id', 'buyer_email', 'buyer_reference',
          'seller', 'prices_include_vat', 'payment_method')


@transaction.atomic
def cancel(invoice_id, store, user):
    """İptal faturası keser: aynı kalemler eksi miktarla, asıl faturaya atıfla."""
    original = Invoice.objects.select_for_update().get(pk=invoice_id, store=store)
    if original.status != Invoice.Status.ISSUED or original.kind != Invoice.Kind.INVOICE:
        raise ValidationError(_('Yalnız kesilmiş ve iptal edilmemiş fatura iptal edilebilir.'))
    if original.corrections.exists():
        raise ValidationError(_('İade faturası kesilmiş fatura iptal edilemez; kalan kalemleri de iade faturasıyla düzeltin.'))
    storno = Invoice.objects.create(
        store=store, kind=Invoice.Kind.CANCELLATION, original=original, created_by=user,
        **{name: getattr(original, name) for name in COPIED})
    for line in original.lines.all():
        line.pk, line._state.adding, line.invoice = uuid.uuid4(), True, storno
        line.quantity, line.amount, line.net = -line.quantity, -line.amount, -line.net
        line.save()
    storno.total_net, storno.total_vat = -original.total_net, -original.total_vat
    storno.rounding, storno.total = -original.rounding, -original.total
    original.status = Invoice.Status.CANCELLED
    original.save()
    _finalize(storno, get_settings(store))
    if original.process_no:
        _mark_sale(original, None)
    return storno


def returnable(invoice):
    """Faturanın kalemleri; ``left`` ve ``left_amount`` henüz iade edilmemiş miktar ve tutardır.

    İade satırı asıl kalemin sıra numarasını taşır, eşleşme onunla kurulur.
    """
    lines = list(invoice.lines.all())
    done = {row['position']: row for row in InvoiceLine.objects.filter(invoice__corrects=invoice).order_by().values(
        'position').annotate(quantity=Sum('quantity'), amount=Sum('amount'))}
    for line in lines:
        back = done.get(line.position, {'quantity': 0, 'amount': 0})
        line.left, line.left_amount = line.quantity + back['quantity'], line.amount + back['amount']
    return lines


@transaction.atomic
def correct(invoice_id, store, user, quantities, reason):
    """İade faturası keser: seçilen kalemler eksi miktarla. Para ve stok bu belgeyle hareket etmez."""
    original = Invoice.objects.select_for_update().get(pk=invoice_id, store=store)
    if original.status != Invoice.Status.ISSUED or original.kind != Invoice.Kind.INVOICE:
        raise ValidationError(_('Yalnız kesilmiş ve iptal edilmemiş fatura için iade faturası kesilebilir.'))
    if not reason.strip():
        raise ValidationError(_('İade nedenini yazın.'))
    lines = [(line, quantities.get(line.position) or Decimal('0')) for line in returnable(original)]
    if any(quantity < 0 or quantity > line.left for line, quantity in lines):
        raise ValidationError(_('İade miktarı kalemin kalan miktarından fazla olamaz.'))
    lines = [(line, quantity) for line, quantity in lines if quantity]
    if not lines:
        raise ValidationError(_('İade edilecek en az bir kalem seçin.'))
    correction = Invoice.objects.create(
        store=store, kind=Invoice.Kind.CORRECTION, corrects=original, created_by=user, note=reason.strip(),
        **{name: getattr(original, name) for name in COPIED})
    for line, quantity in lines:
        # Son iadede kuruş farkı kalmasın diye kalan tutarın tamamı alınır
        amount = line.left_amount if quantity == line.left else money(line.amount * quantity / line.quantity)
        with_vat = line.tax_treatment == TaxTreatment.STANDARD and original.prices_include_vat
        net = money(amount / (1 + line.vat_rate / 100)) if with_vat else amount
        InvoiceLine.objects.create(
            invoice=correction, position=line.position, process_id=line.process_id, from_sale=line.from_sale,
            description=line.description, quantity=-quantity, unit=line.unit, unit_price=line.unit_price,
            amount=-amount, tax_treatment=line.tax_treatment, vat_rate=line.vat_rate, net=-net)
    correction.recalculate()
    _finalize(correction, get_settings(store))
    return correction


def user_store(user):
    """Fatura her zaman kullanıcının kendi mağazası adına kesilir."""
    return user.store if user.store_id else None


def can_invoice(user, processes):
    """İşlemin yanında fatura düğmesi görünsün mü? Kendi mağazasının tamamlanmış satışı ve menü yetkisi gerekir."""
    if not user.store_id or not any(
            p.store_id == user.store_id and p.transaction_type == 'SALE' and p.is_status == 'COMPLETED'
            and p.amount > 0 for p in processes):
        return False
    if not hasattr(user, '_invoice_menu'):
        user._invoice_menu = has_menu(user, MENU_BANK)
    return user._invoice_menu


def sale_is_cancelled(invoice):
    if not invoice.process_no or invoice.status != Invoice.Status.ISSUED or invoice.kind != Invoice.Kind.INVOICE:
        return False
    return not _sale_unchanged(invoice, list(invoice.lines.all()))
