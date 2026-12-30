"""Fatura ekranları. Her sorgu kullanıcının kendi mağazasıyla sınırlıdır."""
from decimal import Decimal, InvalidOperation
from functools import wraps

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Max, Q, Sum
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.utils.translation import gettext as _
from django.views.decorators.http import require_GET, require_POST

from apps.activity_logs.views import write_log
from apps.invoices import services
from apps.invoices.einvoice import build_xrechnung
from apps.invoices.models import Invoice, InvoiceLine, InvoiceSettings, TaxTreatment
from apps.process.models import Process
from apps.roles.decorators import MENU_BANK, MENU_STORE, has_menu, menu_required

MAX_AMOUNT = Decimal('9999999999')


def invoice_view(view):
    """Giriş, menü yetkisi ve mağaza denetimi; görünüme mağazayı verir."""
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        store = services.user_store(request.user)
        if store is None:
            messages.error(request, _('Fatura için bir mağazaya bağlı olmalısınız.'))
            return redirect('dashboard:index')
        return view(request, store, *args, **kwargs)
    return login_required(login_url='login')(menu_required(MENU_BANK)(wrapped))


def _show_errors(request, error):
    for message in error.messages:
        messages.error(request, message)


def _own(store, invoice_id):
    return get_object_or_404(Invoice.objects.defer('pdf', 'xml'), pk=invoice_id, store=store)


def _decimal(value, places):
    try:
        number = Decimal(str(value or '0').strip().replace(',', '.'))
        if not number.is_finite() or abs(number) > MAX_AMOUNT:
            raise InvalidOperation
        return number.quantize(Decimal(1).scaleb(-places))
    except InvalidOperation:
        raise ValidationError(_('Geçersiz sayı: %(value)s') % {'value': value})


@require_GET
@invoice_view
def index(request, store):
    rows = Invoice.objects.filter(store=store).defer('pdf', 'xml').select_related('original')
    query, status = request.GET.get('q', '').strip(), request.GET.get('status', '')
    if query:
        rows = rows.filter(Q(number__icontains=query) | Q(buyer_name__icontains=query)
                           | Q(process_no__icontains=query))
    if status in Invoice.Status.values:
        rows = rows.filter(status=status)
    page = Paginator(rows.order_by('-created_at'), 50).get_page(request.GET.get('page'))
    return render(request, 'management/invoices/index.html', {
        'page': page, 'q': query, 'status': status, 'statuses': Invoice.Status.choices,
        'settings_missing': not InvoiceSettings.objects.filter(store=store).exists()})


@invoice_view
def new(request, store):
    if request.method == 'POST':
        return redirect('invoices:detail', services.new_draft(store, request.user).pk)
    query = request.GET.get('q', '').strip()
    sales = Process.objects.filter(
        store=store, transaction_type='SALE', is_status='COMPLETED', is_deleted=False, amount__gt=0,
    ).exclude(process_no__isnull=True).exclude(process_no='').exclude(product__is_currency=True).exclude(
        process_no__in=Invoice.objects.filter(
            store=store, kind=Invoice.Kind.INVOICE, status__in=['DRAFT', 'ISSUED']).values('process_no'))
    if query:
        sales = sales.filter(Q(process_no__icontains=query) | Q(customer__first_name__icontains=query)
                             | Q(customer__last_name__icontains=query)
                             | Q(supplier__company_name__icontains=query))
    sales = (sales.values('process_no', 'customer__first_name', 'customer__last_name', 'supplier__company_name')
             .annotate(total=Sum('amount'), last=Max('date')).order_by('-last')[:50])
    return render(request, 'management/invoices/new.html', {'sales': sales, 'q': query})


@require_POST
@invoice_view
def from_sale(request, store):
    try:
        invoice = services.draft_from_sale(store, request.POST.get('process_no', '').strip(), request.user)
    except ValidationError as error:
        _show_errors(request, error)
        return redirect('invoices:new')
    return redirect('invoices:detail', invoice.pk)


@invoice_view
def detail(request, store, invoice_id):
    invoice = _own(store, invoice_id)
    if request.method == 'POST':
        try:
            _save_draft(request, store, invoice_id)
            messages.success(request, _('Taslak kaydedildi.'))
        except ValidationError as error:
            _show_errors(request, error)
            return redirect('invoices:detail', invoice_id)
        if 'issue' in request.POST:
            return _issue(request, store, invoice_id)
        return redirect('invoices:detail', invoice_id)
    config = services.get_settings(store)
    lines = list(invoice.lines.all())
    return render(request, 'management/invoices/detail.html', {
        'invoice': invoice, 'lines': lines, 'treatments': TaxTreatment.choices, 'units': InvoiceLine.Unit.choices,
        'payment_methods': Invoice.PaymentMethod.choices, 'breakdown': invoice.tax_breakdown(),
        'errors': services.issue_errors(invoice, config) if invoice.is_draft and lines else [],
        'warnings': services.warnings(invoice) if invoice.is_draft else [],
        'default_treatment': TaxTreatment.SMALL_BUSINESS if config.small_business else TaxTreatment.STANDARD,
        'sale_cancelled': services.sale_is_cancelled(invoice),
        'can_cancel': has_menu(request.user, MENU_STORE),
        'cancellation': Invoice.objects.filter(original=invoice).defer('pdf', 'xml').first()})


@transaction.atomic
def _save_draft(request, store, invoice_id):
    invoice = Invoice.objects.select_for_update().get(pk=invoice_id, store=store)
    if not invoice.is_draft:
        raise ValidationError(_('Kesilmiş fatura değiştirilemez.'))
    post = request.POST
    for name in ('buyer_name', 'buyer_street', 'buyer_postal_code', 'buyer_city', 'buyer_country', 'buyer_vat_id',
                 'buyer_email', 'buyer_reference', 'note'):
        setattr(invoice, name, post.get(name, '').strip())
    invoice.buyer_country = (invoice.buyer_country or 'DE').upper()
    invoice.buyer_vat_id = invoice.buyer_vat_id.replace(' ', '').upper()
    invoice.buyer_is_business = 'buyer_is_business' in post
    for name in ('delivery_date', 'due_date'):
        try:
            setattr(invoice, name, parse_date(post.get(name, '')))
        except ValueError:
            raise ValidationError(_('Geçersiz tarih.'))
    invoice.payment_method = post.get('payment_method', '')
    invoice.paid_amount = _decimal(post.get('paid_amount'), 2)
    if not invoice.process_no:
        invoice.prices_include_vat = post.get('prices_include_vat') == '1'
        _replace_lines(invoice, post)
    else:
        # Satıştan gelen miktar ve tutar kasaya girenle aynı kalır; yalnız ad ve KDV türü seçilir
        for line in invoice.lines.all():
            line.invoice = invoice
            line.description = post.get(f'description_{line.pk}', line.description).strip()
            line.tax_treatment = post.get(f'treatment_{line.pk}', line.tax_treatment)
            line.full_clean(exclude=['invoice', 'process'])
            line.calculate()
            line.save()
    invoice.recalculate()
    invoice.full_clean(exclude=['store', 'customer', 'supplier', 'created_by', 'seller', 'pdf'])
    invoice.save()


def _replace_lines(invoice, post):
    invoice.lines.all().delete()
    columns = [post.getlist(name) for name in ('description', 'quantity', 'unit', 'unit_price', 'treatment')]
    position = 0
    for description, quantity, unit, price, treatment in zip(*columns):
        if not description.strip() and not price.strip():
            continue
        position += 1
        line = InvoiceLine(invoice=invoice, position=position, description=description.strip(),
                           quantity=_decimal(quantity, 3), unit=unit, unit_price=_decimal(price, 4),
                           amount=Decimal('0'), tax_treatment=treatment)
        line.calculate()
        line.full_clean(exclude=['invoice', 'process'])
        line.save()


def _issue(request, store, invoice_id):
    try:
        invoice = services.issue(invoice_id, store)
    except ValidationError as error:
        _show_errors(request, error)
        return redirect('invoices:detail', invoice_id)
    write_log(request, 'Faturalar', f'Fatura kesildi: {invoice.number}')
    messages.success(request, _('Fatura kesildi: %(number)s') % {'number': invoice.number})
    return redirect('invoices:detail', invoice_id)


@require_POST
@invoice_view
def issue(request, store, invoice_id):
    _own(store, invoice_id)
    return _issue(request, store, invoice_id)


@require_POST
@invoice_view
def cancel(request, store, invoice_id):
    _own(store, invoice_id)
    if not has_menu(request.user, MENU_STORE):
        messages.error(request, _('Fatura iptali için mağaza yönetimi yetkisi gerekir.'))
        return redirect('invoices:detail', invoice_id)
    try:
        storno = services.cancel(invoice_id, store, request.user)
    except ValidationError as error:
        _show_errors(request, error)
        return redirect('invoices:detail', invoice_id)
    write_log(request, 'Faturalar', f'Fatura iptal edildi: {storno.original.number} / {storno.number}')
    messages.success(request, _('İptal faturası kesildi: %(number)s') % {'number': storno.number})
    return redirect('invoices:detail', storno.pk)


@require_POST
@invoice_view
def delete(request, store, invoice_id):
    try:
        _own(store, invoice_id).delete()
        messages.success(request, _('Taslak silindi.'))
    except ValidationError as error:
        _show_errors(request, error)
        return redirect('invoices:detail', invoice_id)
    return redirect('invoices:index')


def _download(content, content_type, name, disposition):
    response = HttpResponse(content, content_type=content_type)
    response['Content-Disposition'] = f'{disposition}; filename="{name}"'
    response['X-Content-Type-Options'] = 'nosniff'
    return response


@require_GET
@invoice_view
def pdf(request, store, invoice_id):
    invoice = get_object_or_404(Invoice.objects.exclude(status='DRAFT'), pk=invoice_id, store=store)
    return _download(bytes(invoice.pdf), 'application/pdf', f'{invoice.number}.pdf', 'inline')


@require_GET
@invoice_view
def xrechnung(request, store, invoice_id):
    invoice = get_object_or_404(Invoice.objects.exclude(status='DRAFT'), pk=invoice_id, store=store)
    try:
        content = build_xrechnung(invoice)
    except ValidationError as error:
        _show_errors(request, error)
        return redirect('invoices:detail', invoice_id)
    return _download(content.encode('utf-8'), 'application/xml', f'{invoice.number}.xml', 'attachment')


class SettingsForm(forms.ModelForm):
    class Meta:
        model = InvoiceSettings
        exclude = ['store']

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name, field in self.fields.items():
            checkbox = isinstance(field.widget, forms.CheckboxInput)
            field.widget.attrs['class'] = 'form-check-input' if checkbox else 'form-control'

    def clean_number_prefix(self):
        prefix = self.cleaned_data['number_prefix'].strip().upper()
        if not prefix.replace('-', '').isalnum() or not prefix.isascii():
            raise ValidationError(_('Ön ek yalnız harf, rakam ve tire içerebilir.'))
        if services.prefix_in_use(self.instance.store, prefix):
            raise ValidationError(_('Bu ön eki firmanızın başka şubesi kullanıyor.'))
        return prefix

    def clean_iban(self):
        iban = self.cleaned_data['iban'].replace(' ', '').upper()
        if iban:
            digits = ''.join(str(int(c, 36)) for c in iban[4:] + iban[:4]) if iban.isascii() and iban.isalnum() else ''
            if len(iban) < 15 or not digits or int(digits) % 97 != 1:
                raise ValidationError(_('IBAN geçersiz.'))
        return iban

    def clean_vat_id(self):
        return self.cleaned_data['vat_id'].replace(' ', '').upper()


@invoice_view
def settings_view(request, store):
    can_edit = has_menu(request.user, MENU_STORE)
    form = SettingsForm(request.POST or None, instance=services.get_settings(store))
    if request.method == 'POST':
        if not can_edit:
            messages.error(request, _('Fatura ayarları için mağaza yönetimi yetkisi gerekir.'))
        elif form.is_valid():
            form.save()
            write_log(request, 'Faturalar', 'Fatura ayarları güncellendi.')
            messages.success(request, _('Fatura ayarları kaydedildi.'))
            return redirect('invoices:settings')
    return render(request, 'management/invoices/settings.html', {
        'form': form, 'can_edit': can_edit, 'year': timezone.localdate().year})
