"""Belge çıktıları: taslak ön izlemesi ve toplu PDF. Kesilmiş faturanın kayıtlı PDF'i hiç değiştirilmez."""
import copy
import io
import zipfile
from datetime import timedelta
from decimal import Decimal

from django.utils import timezone
from pypdf import PdfReader, PdfWriter
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen.canvas import Canvas

from apps.invoices import services
from apps.invoices.models import Invoice, InvoiceLine, TaxTreatment
from apps.invoices.pdf import BOLD, build_pdf


def _watermark():
    buffer = io.BytesIO()
    canvas = Canvas(buffer, pagesize=A4)
    canvas.translate(A4[0] / 2, A4[1] / 2)
    canvas.rotate(50)
    canvas.setFillColor(colors.HexColor('#b3271c'), alpha=0.16)
    canvas.setFont(BOLD, 84)
    canvas.drawCentredString(0, 0, 'ENTWURF')
    canvas.setFont(BOLD, 22)
    canvas.drawCentredString(0, -36, 'keine gültige Rechnung')
    canvas.save()
    return PdfReader(io.BytesIO(buffer.getvalue())).pages[0]


def sample_pdf(config):
    """Kaydedilmemiş görünüm ayarlarıyla örnek fatura; veritabanına hiçbir şey yazmaz."""
    invoice = Invoice(store=config.store, buyer_name='Erika Mustermann', buyer_street='Musterweg 1',
                      buyer_postal_code='10115', buyer_city='Berlin', payment_method=Invoice.PaymentMethod.TRANSFER)
    lines = [InvoiceLine(invoice=invoice, position=n, description=text, quantity=1, unit_price=Decimal(price))
             for n, (text, price) in enumerate((('Goldring 585, 4,20 g', '490'), ('Halskette 750, 6,80 g', '890')), 1)]
    for line in lines:
        if config.small_business:
            line.tax_treatment = TaxTreatment.SMALL_BUSINESS
        line.calculate()
    invoice._prefetched_objects_cache = {'lines': lines}
    invoice.recalculate()
    return preview_pdf(invoice, config)


def preview_pdf(invoice, config=None):
    """Taslağın kesildiğinde alacağı görünüm. Numara vermez, hiçbir şey kaydetmez, e-fatura eki koymaz."""
    config, today = config or services.get_settings(invoice.store), timezone.localdate()
    shown = copy.copy(invoice)
    shown.number, shown.xml, shown.seller = 'ENTWURF', '', config.seller_snapshot()
    shown.issue_date, shown.delivery_date = today, invoice.delivery_date or today
    shown.due_date = invoice.due_date or today + timedelta(days=config.payment_days)
    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(build_pdf(shown, config))))
    stamp = _watermark()
    for page in writer.pages:
        page.merge_page(stamp)
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


def content(invoice):
    return preview_pdf(invoice) if invoice.is_draft else bytes(invoice.pdf)


def merged(invoices):
    """Yazdırmak için hepsi tek dosyada."""
    writer = PdfWriter()
    for invoice in invoices:
        writer.append(io.BytesIO(content(invoice)), import_outline=False)
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


def zipped(invoices):
    """Her fatura kendi özgün dosyasıyla: birleştirilmiş PDF'te gömülü e-fatura verisi kaybolurdu."""
    output = io.BytesIO()
    with zipfile.ZipFile(output, 'w', zipfile.ZIP_DEFLATED) as archive:
        for position, invoice in enumerate(invoices, 1):
            archive.writestr(f'{invoice.number or f"Entwurf-{position}"}.pdf', content(invoice))
    return output.getvalue()
