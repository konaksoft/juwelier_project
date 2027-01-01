"""Fatura ekranları. Yazma işlemleri yalnız kullanıcının kendi mağazasında yapılır; aynı firmada erişimi
olan şubelerin faturaları yalnız görüntülenir."""
import io
import re
import uuid
from decimal import Decimal, InvalidOperation
from functools import wraps

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy as _lazy
from django.views.decorators.http import require_GET, require_POST
from PIL import Image, ImageOps

from apps.activity_logs.views import write_log
from apps.banking.exchange_rate_service import get_current_has_rate
from apps.customers.models import Customers
from apps.invoices import documents, listing, overview, services
from apps.invoices.einvoice import build_xrechnung
from apps.invoices.models import TAX_NOTES, Invoice, InvoiceLine, InvoiceSettings, TaxTreatment
from apps.reports.engine import present, write_excel, write_pdf
from apps.roles.decorators import MENU_BANK, MENU_STORE, has_menu, menu_required
from apps.settings.currency import get_store_primary_currency
from apps.suppliers.models import Suppliers

MAX_AMOUNT = Decimal('9999999999')
MAX_BULK = 100
PDF_ROWS = 3000
XLSX = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'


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


def _visible(user, invoice_id):
    return get_object_or_404(listing.visible_invoices(user).select_related('store'), pk=invoice_id)


def _is_ajax(request):
    return request.headers.get('X-Requested-With') == 'XMLHttpRequest'


def _refuse(error, status=400):
    return JsonResponse({'result': False, 'errors': error.messages}, status=status)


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
    stores = list(listing.visible_stores(request.user))
    return render(request, 'management/invoices/index.html', {
        'stores': stores if len(stores) > 1 else [], 'statuses': Invoice.Status.choices, 'kinds': Invoice.Kind.choices,
        'payment_methods': Invoice.PaymentMethod.choices, 'page_sizes': listing.PAGE_SIZES,
        'settings_missing': not InvoiceSettings.objects.filter(store=store).exists()})


@require_GET
@invoice_view
def overview_page(request, store):
    stores = list(listing.visible_stores(request.user))
    try:
        found = overview.build(request.user, request.GET)
    except ValidationError as error:
        found = {'error': ' '.join(error.messages)}
    return render(request, 'management/invoices/overview.html', {
        'stores': stores if len(stores) > 1 else [], 'presets': overview.PRESETS, **found})


@require_GET
@invoice_view
def data(request, store):
    """Tablonun bir sayfası, kartlar ve sekme sayıları."""
    params = request.GET
    try:
        rows = listing.filtered(request.user, params)
        shown = listing.ordered(listing.in_tab(rows, params.get('tab') or 'draft'), params)
    except ValidationError as error:
        return _refuse(error)
    size = int(params['size']) if params.get('size') in map(str, listing.PAGE_SIZES) else 25
    page = Paginator(listing.for_display(shown), size).get_page(params.get('page'))
    invoices = listing.mark_rows(list(page), request.user, has_menu(request.user, MENU_STORE))
    return JsonResponse({
        'result': True, 'summary': listing.summary(rows), 'count': page.paginator.count, 'page': page.number,
        'pages': page.paginator.num_pages,
        'rows': render_to_string('management/invoices/_rows.html', {'invoices': invoices}, request)})


@require_GET
@invoice_view
def export(request, store, what, output):
    if what not in ('invoices', 'lines', 'products') or output not in ('xlsx', 'pdf'):
        raise Http404
    try:
        title, result = listing.report(request.user, request.GET, what)
        start, end = listing.period(request.GET)
    except ValidationError as error:
        return _refuse(error)
    chosen = listing.visible_stores(request.user).filter(pk=request.GET['store']).first() \
        if request.GET.get('store', 'ALL') not in ('', 'ALL') else None
    dates = ' – '.join(f'{day:%d.%m.%Y}' if day else '…' for day in (start, end)) if start or end else _('Tüm zamanlar')
    subtitle = f'{(chosen or store).title or ""} · {dates}' if chosen or listing.visible_stores(request.user).count() == 1 \
        else f'{_("Tüm Yetkili Şubeler")} · {dates}'
    stream = io.BytesIO()
    if output == 'xlsx':
        write_excel(title, subtitle, result, '€', stream)
    else:
        for table in result.tables:
            # Toplam bütün satırlardan hesaplanır, sonra liste kısaltılır
            table.totals, count = table.total_row(), len(table.rows)
            if count > PDF_ROWS:
                table.rows = table.rows[:PDF_ROWS]
                table.note = _('İlk %(shown)s satır gösteriliyor, toplam %(count)s satır. Tamamı Excel dosyasındadır.') % {
                    'shown': PDF_ROWS, 'count': count}
        write_pdf(title, subtitle, present(result, '€'), stream)
    name = {'invoices': 'Rechnungen', 'lines': 'Rechnungspositionen', 'products': 'Produktuebersicht'}[what]
    return _download(stream.getvalue(), XLSX if output == 'xlsx' else 'application/pdf',
                     f'{name}-{timezone.localdate():%Y%m%d}.{output}', 'attachment')


def _chosen_ids(request):
    try:
        ids = {uuid.UUID(value) for value in request.POST.getlist('ids')}
    except ValueError:
        raise ValidationError(_('Geçersiz filtre.'))
    if not ids:
        raise ValidationError(_('Önce fatura seçin.'))
    if len(ids) > MAX_BULK:
        raise ValidationError(_('Bir seferde en fazla %(count)s fatura seçilebilir.') % {'count': MAX_BULK})
    return ids


@require_POST
@invoice_view
def action(request, store, name):
    """Listedeki kesme, silme ve iptal. Her fatura ayrı işlenir; biri olmazsa diğerleri etkilenmez."""
    if name not in ('issue', 'delete', 'cancel'):
        raise Http404
    try:
        ids = _chosen_ids(request)
        if name == 'cancel' and len(ids) > 1:
            raise ValidationError(_('Faturalar tek tek iptal edilir.'))
        if name == 'cancel' and not has_menu(request.user, MENU_STORE):
            raise ValidationError(_('Fatura iptali için mağaza yönetimi yetkisi gerekir.'))
    except ValidationError as error:
        return _refuse(error)
    done, failed = [], []
    # Numaralar taslakların açılış sırasına göre verilir
    invoices = list(Invoice.objects.filter(pk__in=ids, store=store).defer('pdf', 'xml').order_by('created_at', 'pk'))
    for invoice in invoices:
        label = invoice.number or invoice.buyer_name or invoice.process_no or _('Taslak')
        try:
            if name == 'issue':
                number = services.issue(invoice.pk, store).number
                write_log(request, 'Faturalar', f'Fatura kesildi: {number}')
                done.append(number)
            elif name == 'delete':
                services.delete_draft(invoice.pk, store)
                done.append(label)
            else:
                storno = services.cancel(invoice.pk, store, request.user)
                write_log(request, 'Faturalar', f'Fatura iptal edildi: {invoice.number} / {storno.number}')
                done.append(storno.number)
        except Invoice.DoesNotExist:
            failed.append({'label': label, 'errors': [_('Fatura bulunamadı.')]})
        except ValidationError as error:
            failed.append({'label': label, 'errors': error.messages})
    missing = len(ids) - len(invoices)
    if missing:
        failed.append({'label': str(missing), 'errors': [_('Fatura bulunamadı.')]})
    return JsonResponse({'result': not failed, 'done': done, 'failed': failed})


@require_POST
@invoice_view
def bulk_pdf(request, store):
    """mode=print: hepsi tek PDF'te; mode=download: tek fatura kendi PDF'i, çoksa ZIP."""
    try:
        ids = _chosen_ids(request)
    except ValidationError as error:
        return _refuse(error)
    invoices = list(listing.visible_invoices(request.user).filter(pk__in=ids).select_related('store', 'original')
                    .order_by('issued_at', 'number', 'created_at'))
    if len(invoices) != len(ids):
        return _refuse(ValidationError(_('Fatura bulunamadı.')), 404)
    if request.POST.get('mode') == 'print':
        return _download(documents.merged(invoices), 'application/pdf', 'Rechnungen.pdf', 'inline')
    if len(invoices) == 1:
        return _download(documents.content(invoices[0]), 'application/pdf',
                         f'{invoices[0].number or "Entwurf"}.pdf', 'attachment')
    return _download(documents.zipped(invoices), 'application/zip',
                     f'Rechnungen-{timezone.localdate():%Y%m%d}.zip', 'attachment')


@require_GET
@invoice_view
def buyers(request, store):
    """Alıcı seçimi: mağazanın müşterileri (bireysel) ve tedarikçileri (işletme)."""
    query = request.GET.get('q', '').strip()
    customers = Customers.objects.filter(store=store, is_deleted=False, is_active=True).select_related('city')
    suppliers = Suppliers.objects.filter(store=store, is_deleted=False, is_active=True).select_related('city')
    for word in query.split():
        customers = customers.filter(Q(first_name__icontains=word) | Q(last_name__icontains=word)
                                     | Q(phone__icontains=word) | Q(customer_number__icontains=word))
        suppliers = suppliers.filter(Q(company_name__icontains=word) | Q(phone__icontains=word))
    found = [('c', row, services.customer_buyer(row)) for row in customers.order_by('first_name', 'last_name')[:20]]
    found += [('s', row, services.supplier_buyer(row)) for row in suppliers.order_by('company_name')[:20]]
    return JsonResponse({'result': True, 'rows': [
        {'ref': f'{kind}:{row.pk}', 'phone': row.phone or '', 'business': kind == 's',
         **{name: values.get(name, '') for name in (
             'buyer_name', 'buyer_street', 'buyer_postal_code', 'buyer_city', 'buyer_email')}}
        for kind, row, values in found]})


@require_GET
@invoice_view
def sales(request, store):
    return render(request, 'management/invoices/_sales.html', {
        'sales': listing.pending_sales(store, request.GET.get('q', '').strip())})


def _editor(request, store, invoice, **extra):
    config = services.get_settings(store)
    has_rate = get_current_has_rate(store) if get_store_primary_currency(store) == 'EUR' else None
    return render(request, 'management/invoices/edit.html', {
        'invoice': invoice, 'treatments': TaxTreatment.choices, 'units': InvoiceLine.Unit.choices,
        'payment_methods': Invoice.PaymentMethod.choices, 'has_rate': has_rate,
        'vat_percent': services.VAT_PERCENT,
        'default_treatment': TaxTreatment.SMALL_BUSINESS if config.small_business else TaxTreatment.STANDARD,
        'settings_missing': config._state.adding, **extra})


@invoice_view
def new(request, store):
    if request.method == 'POST':
        try:
            with transaction.atomic():
                invoice = services.new_draft(store, request.user)
                # Boş gönderim yalnız boş taslak açar
                if 'payment_method' in request.POST:
                    _save_draft(request, store, invoice.pk)
        except ValidationError as error:
            if _is_ajax(request):
                return _refuse(error)
            _show_errors(request, error)
            return redirect('invoices:new')
        return _saved(request, store, invoice.pk)
    invoice = Invoice(store=store, delivery_date=timezone.localdate(), payment_method='TRANSFER')
    return _editor(request, store, invoice, is_new=True, lines=[], sales=listing.pending_sales(store))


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
    if request.method == 'POST':
        _own(store, invoice_id)
        try:
            _save_draft(request, store, invoice_id)
        except ValidationError as error:
            if _is_ajax(request):
                return _refuse(error)
            _show_errors(request, error)
            return redirect('invoices:detail', invoice_id)
        return _saved(request, store, invoice_id)
    invoice = _visible(request.user, invoice_id)
    own, lines = invoice.store_id == store.pk, list(invoice.lines.all())
    if own and invoice.is_draft:
        return _editor(
            request, store, invoice, lines=lines, warnings=services.warnings(invoice),
            errors=services.issue_errors(invoice, services.get_settings(store)) if lines else [])
    can_change = (own and has_menu(request.user, MENU_STORE) and invoice.status == Invoice.Status.ISSUED
                  and invoice.kind == Invoice.Kind.INVOICE)
    corrections = list(invoice.corrections.defer('pdf', 'xml').order_by('issued_at'))
    return render(request, 'management/invoices/detail.html', {
        'invoice': invoice, 'lines': lines, 'breakdown': invoice.tax_breakdown(), 'own': own,
        'seller': services.get_settings(invoice.store).seller_snapshot() if invoice.is_draft else invoice.seller,
        'notes': [TAX_NOTES[t] for t in dict.fromkeys(l.tax_treatment for l in lines) if t in TAX_NOTES],
        'sale_cancelled': services.sale_is_cancelled(invoice),
        'can_cancel': can_change and not corrections, 'corrections': corrections,
        'returnable': [line for line in services.returnable(invoice) if line.left > 0] if can_change else [],
        'cancellation': Invoice.objects.filter(original=invoice).defer('pdf', 'xml').first()})


def _saved(request, store, invoice_id):
    """Kayıttan sonra: 'issue' istendiyse faturayı da keser."""
    if 'issue' in request.POST:
        response = _issue(request, store, invoice_id)
    else:
        if 'payment_method' in request.POST:
            messages.success(request, _('Taslak kaydedildi.'))
        response = redirect('invoices:detail', invoice_id)
    return JsonResponse({'result': True, 'url': response.url}) if _is_ajax(request) else response


@require_POST
@invoice_view
def preview(request, store, invoice_id=None):
    """Formdaki, henüz kaydedilmemiş hâlin PDF ön izlemesi; yazılan her şey geri alınır."""
    try:
        with transaction.atomic():
            invoice = _own(store, invoice_id) if invoice_id else services.new_draft(store, request.user)
            _save_draft(request, store, invoice.pk)
            content = documents.preview_pdf(Invoice.objects.select_related('store').get(pk=invoice.pk))
            transaction.set_rollback(True)
    except ValidationError as error:
        return _refuse(error)
    return _download(content, 'application/pdf', 'Entwurf.pdf', 'inline')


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
    if 'buyer_ref' in post and not invoice.process_no:
        invoice.customer, invoice.supplier = _linked_buyer(store, post['buyer_ref'])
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


def _linked_buyer(store, reference):
    """'c:<müşteri>' ya da 's:<tedarikçi>'; boşsa fatura hiçbir karta bağlanmaz."""
    if not reference:
        return None, None
    kind, _sep, key = reference.partition(':')
    model = {'c': Customers, 's': Suppliers}.get(kind)
    try:
        found = model and model.objects.filter(pk=uuid.UUID(key), store=store, is_deleted=False).first()
    except ValueError:
        found = None
    if not found:
        raise ValidationError(_('Seçilen müşteri bulunamadı.'))
    return (found, None) if kind == 'c' else (None, found)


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
def correct(request, store, invoice_id):
    invoice = _own(store, invoice_id)
    if not has_menu(request.user, MENU_STORE):
        messages.error(request, _('İade faturası için mağaza yönetimi yetkisi gerekir.'))
        return redirect('invoices:detail', invoice_id)
    try:
        quantities = {line.position: _decimal(request.POST.get(f'quantity_{line.position}') or '0', 3)
                      for line in invoice.lines.all()}
        correction = services.correct(invoice_id, store, request.user, quantities, request.POST.get('reason') or '')
    except ValidationError as error:
        _show_errors(request, error)
        return redirect('invoices:detail', invoice_id)
    write_log(request, 'Faturalar', f'İade faturası kesildi: {correction.corrects.number} / {correction.number}')
    messages.success(request, _('İade faturası kesildi: %(number)s') % {'number': correction.number})
    return redirect('invoices:detail', correction.pk)


@require_POST
@invoice_view
def delete(request, store, invoice_id):
    _own(store, invoice_id)
    try:
        services.delete_draft(invoice_id, store)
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
    """Kesilmiş faturanın kayıtlı PDF'i; taslakta filigranlı ön izleme."""
    invoice = _visible(request.user, invoice_id)
    return _download(documents.content(invoice), 'application/pdf', f'{invoice.number or "Entwurf"}.pdf', 'inline')


@require_GET
@invoice_view
def xrechnung(request, store, invoice_id):
    invoice = _visible(request.user, invoice_id)
    if invoice.is_draft:
        raise Http404
    try:
        content = build_xrechnung(invoice)
    except ValidationError as error:
        if _is_ajax(request):
            return _refuse(error)
        _show_errors(request, error)
        return redirect('invoices:detail', invoice_id)
    return _download(content.encode('utf-8'), 'application/xml', f'{invoice.number}.xml', 'attachment')


SETTINGS_GROUPS = (
    (_lazy('Firma bilgileri'), 'fa-building', ('legal_name', 'street', 'postal_code', 'city', 'register_info')),
    (_lazy('Vergi bilgileri'), 'fa-scale-balanced', ('tax_number', 'vat_id', 'small_business')),
    (_lazy('İletişim'), 'fa-address-card', ('contact_name', 'phone', 'email')),
    (_lazy('Banka bilgileri'), 'fa-building-columns', ('bank_name', 'iban', 'bic')),
    (_lazy('Numara ve ödeme'), 'fa-hashtag', ('number_prefix', 'first_number', 'payment_days')),
    (_lazy('Fatura görünümü'), 'fa-palette', ('logo_file', 'remove_logo', 'logo_side', 'show_name', 'accent_color',
                                              'intro_text', 'closing_text')),
)


class SettingsForm(forms.ModelForm):
    logo_file = forms.ImageField(label=_lazy('Logo'), required=False,
                                 help_text=_lazy('PNG, JPG ya da WebP. En fazla 5 MB.'))
    remove_logo = forms.BooleanField(label=_lazy('Logoyu kaldır'), required=False)

    class Meta:
        model = InvoiceSettings
        exclude = ['store', 'logo']
        widgets = {'accent_color': forms.TextInput(attrs={'type': 'color'}),
                   'intro_text': forms.Textarea(attrs={'rows': 2}), 'closing_text': forms.Textarea(attrs={'rows': 2})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name, field in self.fields.items():
            kinds = {forms.CheckboxInput: 'form-check-input', forms.Select: 'form-select'}
            field.widget.attrs['class'] = kinds.get(type(field.widget), 'form-control')
        self.fields['accent_color'].widget.attrs['class'] += ' form-control-color w-100'

    def clean_number_prefix(self):
        prefix = self.cleaned_data['number_prefix'].strip().upper()
        if not prefix.replace('-', '').isalnum() or not prefix.isascii():
            raise ValidationError(_('Ön ek yalnız harf, rakam ve tire içerebilir.'))
        if services.prefix_in_use(self.instance.store, prefix):
            raise ValidationError(_('Bu ön eki firmanızın başka şubesi kullanıyor.'))
        return prefix

    def clean_logo_file(self):
        upload = self.cleaned_data['logo_file']
        if not upload:
            return None
        if upload.size > 5 * 1024 * 1024:
            raise ValidationError(_('Logo en fazla 5 MB olabilir.'))
        try:
            upload.seek(0)
            with Image.open(upload, formats=('PNG', 'JPEG', 'WEBP')) as picture:
                if picture.width * picture.height > 40_000_000:
                    raise ValidationError(_('Logo dosyası okunamadı.'))
                picture = ImageOps.exif_transpose(picture).convert('RGBA')
        except (OSError, ValueError, Image.DecompressionBombError):
            raise ValidationError(_('Logo dosyası okunamadı.'))
        picture.thumbnail((900, 900))
        # PDF/A için saydamlık beyaz zemine basılır
        flat = Image.new('RGB', picture.size, 'white')
        flat.paste(picture, mask=picture.getchannel('A'))
        output = io.BytesIO()
        flat.save(output, 'PNG', optimize=True)
        return output.getvalue()

    def clean_accent_color(self):
        color = self.cleaned_data['accent_color'].lower()
        if not re.fullmatch(r'#[0-9a-f]{6}', color):
            raise ValidationError(_('Renk geçersiz.'))
        return color

    def _post_clean(self):
        super()._post_clean()
        if self.cleaned_data.get('logo_file'):
            self.instance.logo = self.cleaned_data['logo_file']
        elif self.cleaned_data.get('remove_logo'):
            self.instance.logo = None

    def clean_iban(self):
        iban = self.cleaned_data['iban'].replace(' ', '').upper()
        if iban:
            if not services.valid_iban(iban):
                raise ValidationError(_('IBAN geçersiz.'))
        return iban

    def clean_vat_id(self):
        return self.cleaned_data['vat_id'].replace(' ', '').upper()


@invoice_view
@require_POST
def settings_sample(request, store):
    """Formdaki (henüz kaydedilmemiş) görünümle örnek fatura."""
    if not has_menu(request.user, MENU_STORE):
        raise PermissionDenied
    form = SettingsForm(request.POST, request.FILES, instance=services.get_settings(store))
    if not form.is_valid():
        return JsonResponse({'errors': [str(error) for errors in form.errors.values() for error in errors]}, status=400)
    return _download(documents.sample_pdf(form.instance), 'application/pdf', 'Muster.pdf', 'inline')


@invoice_view
def settings_view(request, store):
    can_edit = has_menu(request.user, MENU_STORE)
    form = SettingsForm(request.POST or None, request.FILES or None, instance=services.get_settings(store))
    if request.method == 'POST':
        if not can_edit:
            messages.error(request, _('Fatura ayarları için mağaza yönetimi yetkisi gerekir.'))
        elif form.is_valid():
            form.save()
            write_log(request, 'Faturalar', 'Fatura ayarları güncellendi.')
            messages.success(request, _('Fatura ayarları kaydedildi.'))
            return redirect('invoices:settings')
    return render(request, 'management/invoices/settings.html', {
        'form': form, 'groups': [(title, icon, [form[name] for name in names
                                                if name != 'remove_logo' or form.instance.logo])
                                 for title, icon, names in SETTINGS_GROUPS],
        'can_edit': can_edit, 'year': timezone.localdate().year})
