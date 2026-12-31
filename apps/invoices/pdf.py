"""Fatura PDF'i (belge dili Almanca). E-fatura XML'i içine gömülür: ZUGFeRD / Factur-X, PDF/A-3 yapısı."""
import io
import os
from functools import partial
from xml.sax.saxutils import escape

from django.conf import settings
from PIL import ImageCms
from pypdf import PdfReader, PdfWriter
from pypdf.generic import (
    ArrayObject, ByteStringObject, DecodedStreamObject, DictionaryObject, NameObject, NumberObject,
    TextStringObject,
)
from reportlab.lib import colors
from reportlab.lib.enums import TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Image, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from apps.invoices.models import TAX_NOTES, Invoice, InvoiceLine, InvoiceSettings, TaxTreatment

FONT, BOLD = 'KPInvoice', 'KPInvoiceBold'
XML_NAME = 'factur-x.xml'
WIDTH = A4[0] - 40 * mm
# reportlab'ın varsayılanı gömülmeyen Helvetica'dır; PDF/A bütün yazı tiplerinin gömülmesini ister
CELL_FONT = ('FONT', (0, 0), (-1, -1), FONT, 9)
PAYMENT_LABELS = {'CASH': 'Barzahlung', 'CARD': 'Kartenzahlung', 'TRANSFER': 'Überweisung'}
UNIT_LABELS = {InvoiceLine.Unit.PIECE: 'Stk.', InvoiceLine.Unit.GRAM: 'g'}

XMP = """<?xpacket begin="\ufeff" id="W5M0MpCehiHzreSzNTczkc9d"?>
<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
<rdf:Description rdf:about="" xmlns:pdfaid="http://www.aiim.org/pdfa/ns/id/">
<pdfaid:part>3</pdfaid:part><pdfaid:conformance>B</pdfaid:conformance></rdf:Description>
<rdf:Description rdf:about="" xmlns:dc="http://purl.org/dc/elements/1.1/">
<dc:title><rdf:Alt><rdf:li xml:lang="x-default">{title}</rdf:li></rdf:Alt></dc:title></rdf:Description>
{facturx}</rdf:RDF></x:xmpmeta>
<?xpacket end="w"?>"""
FACTURX_XMP = """<rdf:Description rdf:about="" xmlns:fx="urn:factur-x:pdfa:CrossIndustryDocument:invoice:1p0#">
<fx:DocumentType>INVOICE</fx:DocumentType><fx:DocumentFileName>factur-x.xml</fx:DocumentFileName>
<fx:Version>1.0</fx:Version><fx:ConformanceLevel>EN 16931</fx:ConformanceLevel></rdf:Description>
<rdf:Description rdf:about="" xmlns:pdfaExtension="http://www.aiim.org/pdfa/ns/extension/"
 xmlns:pdfaSchema="http://www.aiim.org/pdfa/ns/schema#" xmlns:pdfaProperty="http://www.aiim.org/pdfa/ns/property#">
<pdfaExtension:schemas><rdf:Bag><rdf:li rdf:parseType="Resource">
<pdfaSchema:schema>Factur-X PDFA Extension Schema</pdfaSchema:schema>
<pdfaSchema:namespaceURI>urn:factur-x:pdfa:CrossIndustryDocument:invoice:1p0#</pdfaSchema:namespaceURI>
<pdfaSchema:prefix>fx</pdfaSchema:prefix><pdfaSchema:property><rdf:Seq>{properties}</rdf:Seq>
</pdfaSchema:property></rdf:li></rdf:Bag></pdfaExtension:schemas></rdf:Description>
"""
FACTURX_PROPERTY = """<rdf:li rdf:parseType="Resource"><pdfaProperty:name>{0}</pdfaProperty:name>
<pdfaProperty:valueType>Text</pdfaProperty:valueType><pdfaProperty:category>external</pdfaProperty:category>
<pdfaProperty:description>{0}</pdfaProperty:description></rdf:li>"""


def _register_fonts():
    if FONT in pdfmetrics.getRegisteredFontNames():
        return
    folder = os.path.join(settings.BASE_DIR, 'static', 'fonts')
    pdfmetrics.registerFont(TTFont(FONT, os.path.join(folder, 'DejaVuSans.ttf')))
    pdfmetrics.registerFont(TTFont(BOLD, os.path.join(folder, 'DejaVuSans-Bold.ttf')))


def euro(value):
    return f'{value:,.2f}'.replace(',', ' ').replace('.', ',').replace(' ', '.') + ' €'


def number(value):
    text = f'{value:f}'.rstrip('0').rstrip('.') if '.' in f'{value:f}' else f'{value:f}'
    return text.replace('.', ',')


def day(value):
    return value.strftime('%d.%m.%Y')


def _styles(accent='#000000'):
    base = ParagraphStyle('base', fontName=FONT, fontSize=9, leading=12.5)
    return {
        'base': base,
        'bold': ParagraphStyle('bold', parent=base, fontName=BOLD),
        'right': ParagraphStyle('right', parent=base, alignment=TA_RIGHT),
        'right_bold': ParagraphStyle('right_bold', parent=base, alignment=TA_RIGHT, fontName=BOLD),
        'small': ParagraphStyle('small', parent=base, fontSize=7, leading=9, textColor=colors.HexColor('#555555')),
        'title': ParagraphStyle('title', parent=base, fontName=BOLD, fontSize=15, leading=20,
                                textColor=colors.HexColor(accent)),
    }


NUMBER_LABELS = {Invoice.Kind.INVOICE: 'Rechnungsnummer', Invoice.Kind.CANCELLATION: 'Stornonummer',
                 Invoice.Kind.CORRECTION: 'Korrekturnummer'}


def _text(value, style):
    return Paragraph(escape(str(value)).replace('\n', '<br/>'), style)


def _footer(seller, canvas, document):
    parts = [
        [seller['legal_name'], f"{seller['street']}, {seller['postal_code']} {seller['city']}",
         seller.get('register_info')],
        [f"Tel. {seller['phone']}" if seller.get('phone') else '', seller.get('email'),
         f"Steuernummer: {seller['tax_number']}" if seller.get('tax_number') else '',
         f"USt-IdNr.: {seller['vat_id']}" if seller.get('vat_id') else '',
         f"{seller.get('bank_name') or ''} IBAN: {seller['iban']}".strip() if seller.get('iban') else ''],
    ]
    style = _styles()['small']
    y = 24 * mm
    canvas.saveState()
    canvas.setStrokeColor(colors.HexColor('#cccccc'))
    canvas.line(20 * mm, y + 2 * mm, A4[0] - 20 * mm, y + 2 * mm)
    for part in parts:
        paragraph = _text(' · '.join(p for p in part if p), style)
        _, height = paragraph.wrap(WIDTH, 20 * mm)
        paragraph.drawOn(canvas, 20 * mm, y - height)
        y -= height
    canvas.setFont(FONT, 7)
    canvas.drawRightString(A4[0] - 20 * mm, 8 * mm, f'Seite {document.page}')
    canvas.restoreState()


def _letterhead(seller, styles, design):
    name = _text(seller['legal_name'], styles['title'])
    if not design.logo:
        return name
    width, height = ImageReader(io.BytesIO(bytes(design.logo))).getSize()
    scale = min(60 * mm / width, 24 * mm / height)
    left = design.logo_side == design.LogoSide.LEFT
    logo = Image(io.BytesIO(bytes(design.logo)), width * scale, height * scale, hAlign='LEFT' if left else 'RIGHT')
    row, widths = [logo, name if design.show_name else ''], [66 * mm, WIDTH - 66 * mm]
    table = Table([row if left else row[::-1]], colWidths=widths if left else widths[::-1])
    table.setStyle(TableStyle([CELL_FONT, ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'), ('LEFTPADDING', (0, 0), (-1, -1), 0),
                               ('RIGHTPADDING', (0, 0), (-1, -1), 0)]))
    return table


def _head(invoice, styles, design):
    seller = invoice.seller
    buyer = [invoice.buyer_name, invoice.buyer_street,
             f'{invoice.buyer_postal_code} {invoice.buyer_city}'.strip(),
             invoice.buyer_country if invoice.buyer_country != 'DE' else '',
             f'USt-IdNr.: {invoice.buyer_vat_id}' if invoice.buyer_vat_id else '']
    details = [(NUMBER_LABELS[invoice.kind], invoice.number),
               ('Rechnungsdatum', day(invoice.issue_date)), ('Lieferdatum', day(invoice.delivery_date))]
    if invoice.process_no:
        details.append(('Vorgang', invoice.process_no))
    if invoice.buyer_reference:
        details.append(('Ihre Referenz', invoice.buyer_reference))
    detail_table = Table([[_text(k, styles['base']), _text(v, styles['right'])] for k, v in details],
                         colWidths=[34 * mm, 41 * mm])
    detail_table.setStyle(TableStyle([CELL_FONT, ('TOPPADDING', (0, 0), (-1, -1), 1), ('BOTTOMPADDING', (0, 0), (-1, -1), 1),
                                      ('RIGHTPADDING', (0, 0), (-1, -1), 0)]))
    sender = f"{seller['legal_name']} · {seller['street']} · {seller['postal_code']} {seller['city']}"
    address = [_text(sender, styles['small']), Spacer(1, 2 * mm)]
    address += [_text(row, styles['base']) for row in buyer if row]
    head = Table([[address, detail_table]], colWidths=[WIDTH - 75 * mm, 75 * mm])
    head.setStyle(TableStyle([CELL_FONT, ('VALIGN', (0, 0), (-1, -1), 'TOP'), ('LEFTPADDING', (0, 0), (-1, -1), 0),
                              ('RIGHTPADDING', (0, 0), (-1, -1), 0)]))
    return [_letterhead(seller, styles, design), Spacer(1, 8 * mm), head, Spacer(1, 10 * mm)]


def _line_table(invoice, styles, accent):
    rows = [[_text(t, styles[s]) for t, s in (('Pos.', 'bold'), ('Bezeichnung', 'bold'), ('Menge', 'right_bold'),
                                              ('Einzelpreis netto', 'right_bold'), ('USt.', 'right_bold'),
                                              ('Betrag netto', 'right_bold'))]]
    for line in invoice.lines.all():
        description = [_text(line.description, styles['base'])]
        if line.tax_note:
            description.append(_text(line.tax_note, styles['small']))
        rate = f'{number(line.vat_rate)} %' if line.tax_treatment == TaxTreatment.STANDARD else '–'
        rows.append([_text(line.position, styles['base']), description,
                     _text(f'{number(line.quantity)} {UNIT_LABELS[line.unit]}', styles['right']),
                     _text(euro(line.net_unit_price), styles['right']), _text(rate, styles['right']),
                     _text(euro(line.net), styles['right'])])
    table = Table(rows, repeatRows=1, colWidths=[11 * mm, WIDTH - 111 * mm, 23 * mm, 30 * mm, 17 * mm, 30 * mm])
    table.setStyle(TableStyle([
        CELL_FONT, ('VALIGN', (0, 0), (-1, -1), 'TOP'), ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#f1f1f1')),
        ('LINEBELOW', (0, 0), (-1, -1), 0.4, colors.HexColor('#cccccc')),
        ('LINEBELOW', (0, 0), (-1, 0), 1, colors.HexColor(accent)),
        ('LEFTPADDING', (0, 0), (-1, -1), 3), ('RIGHTPADDING', (0, 0), (-1, -1), 3)]))
    return table


def _totals(invoice, styles):
    rows = []
    # KDV'siz tutar, KDV ile karışmasın diye türüne göre ayrı yazılır (§14 (4) Nr. 7)
    for group in invoice.tax_breakdown():
        if group['category'] == 'S':
            rows += [('Nettobetrag', group['net']), (f"zzgl. {number(group['rate'])} % USt.", group['vat'])]
        else:
            rows.append(('Betrag ohne USt.-Ausweis', group['net']))
    if invoice.rounding:
        rows.append(('Rundung', invoice.rounding))
    cells = [[_text(k, styles['base']), _text(euro(v), styles['right'])] for k, v in rows]
    cells.append([_text('Gesamtbetrag', styles['bold']), _text(euro(invoice.total), styles['right_bold'])])
    if invoice.paid_amount:
        cells.append([_text('Bereits bezahlt', styles['base']), _text(euro(invoice.paid_amount), styles['right'])])
        cells.append([_text('Offener Betrag', styles['bold']), _text(euro(invoice.open_amount), styles['right_bold'])])
    table = Table(cells, colWidths=[50 * mm, 32 * mm], hAlign='RIGHT')
    table.setStyle(TableStyle([CELL_FONT, ('LINEABOVE', (0, len(rows)), (-1, len(rows)), 0.6, colors.black),
                               ('TOPPADDING', (0, 0), (-1, -1), 2), ('BOTTOMPADDING', (0, 0), (-1, -1), 2),
                               ('RIGHTPADDING', (0, 0), (-1, -1), 3)]))
    return table


def _notes(invoice, styles):
    notes = []
    for treatment in dict.fromkeys(line.tax_treatment for line in invoice.lines.all()):
        if treatment in TAX_NOTES:
            notes.append(TAX_NOTES[treatment] + '.')
    if invoice.kind == Invoice.Kind.INVOICE:
        method = PAYMENT_LABELS[invoice.payment_method]
        if invoice.open_amount <= 0:
            notes.append(f'Betrag dankend erhalten ({method}).')
        else:
            notes.append(f'Zahlbar bis {day(invoice.due_date)} ({method}). '
                         f'Bitte geben Sie die Rechnungsnummer {invoice.number} an.')
    if invoice.note:
        notes.append(invoice.note)
    return [item for note in notes for item in (_text(note, styles['base']), Spacer(1, 2 * mm))]


def build_pdf(invoice, design=None):
    _register_fonts()
    design = design or InvoiceSettings.objects.filter(store_id=invoice.store_id).first() or InvoiceSettings()
    styles = _styles(design.accent_color)
    title = f'Rechnung {invoice.number}'
    story = _head(invoice, styles, design)
    if invoice.reference:
        name = 'Rechnungskorrektur' if invoice.kind == Invoice.Kind.CORRECTION else 'Stornorechnung'
        title = f'{name} {invoice.number}'
        story += [_text(name, styles['title']),
                  _text(f'zur Rechnung {invoice.reference.number} vom {day(invoice.reference.issue_date)}',
                        styles['base'])]
    else:
        story.append(_text('Rechnung', styles['title']))
    own = invoice.kind == Invoice.Kind.INVOICE  # selam ve teşekkür yazısı iptal ve iade belgesine girmez
    if own and design.intro_text:
        story += [Spacer(1, 3 * mm), _text(design.intro_text, styles['base'])]
    story += [Spacer(1, 4 * mm), _line_table(invoice, styles, design.accent_color), Spacer(1, 4 * mm),
              _totals(invoice, styles), Spacer(1, 8 * mm), *_notes(invoice, styles)]
    if own and design.closing_text:
        story += [Spacer(1, 2 * mm), _text(design.closing_text, styles['base'])]
    buffer = io.BytesIO()
    # Çerçevenin 6 puntoluk iç boşluğu düşülür; yazılar tablolarla aynı hizada başlar
    document = SimpleDocTemplate(buffer, pagesize=A4, leftMargin=20 * mm - 6, rightMargin=20 * mm - 6,
                                 topMargin=18 * mm, bottomMargin=32 * mm, initialFontName=FONT)
    footer = partial(_footer, invoice.seller)
    document.build(story, onFirstPage=footer, onLaterPages=footer)
    return _archive(buffer.getvalue(), title, invoice)


def _stream(writer, data, **entries):
    stream = DecodedStreamObject()
    stream.set_data(data)
    stream.update({NameObject(f'/{key}'): value for key, value in entries.items()})
    return writer._add_object(stream)


def _archive(content, title, invoice):
    """PDF/A-3 bilgilerini (renk profili, XMP) ve varsa e-fatura XML'ini ekler."""
    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(content)))
    writer._info = None  # belge bilgisi yalnız XMP'de; ikisi çelişirse PDF/A bozulur
    root = writer._root_object
    profile = _stream(writer, ImageCms.ImageCmsProfile(ImageCms.createProfile('sRGB')).tobytes(), N=NumberObject(3))
    root[NameObject('/OutputIntents')] = ArrayObject([DictionaryObject({
        NameObject('/Type'): NameObject('/OutputIntent'), NameObject('/S'): NameObject('/GTS_PDFA1'),
        NameObject('/OutputConditionIdentifier'): TextStringObject('sRGB'),
        NameObject('/DestOutputProfile'): profile})])
    facturx = ''
    if invoice.xml:
        data = invoice.xml.encode('utf-8')
        modified = TextStringObject(invoice.issued_at.strftime('D:%Y%m%d%H%M%SZ'))
        embedded = _stream(writer, data, Type=NameObject('/EmbeddedFile'), Subtype=NameObject('/text/xml'),
                           Params=DictionaryObject({NameObject('/ModDate'): modified,
                                                    NameObject('/Size'): NumberObject(len(data))}))
        spec = writer._add_object(DictionaryObject({
            NameObject('/Type'): NameObject('/Filespec'), NameObject('/F'): TextStringObject(XML_NAME),
            NameObject('/UF'): TextStringObject(XML_NAME), NameObject('/Desc'): TextStringObject('Rechnungsdaten'),
            NameObject('/AFRelationship'): NameObject('/Alternative'),
            NameObject('/EF'): DictionaryObject({NameObject('/F'): embedded, NameObject('/UF'): embedded})}))
        root[NameObject('/AF')] = ArrayObject([spec])
        root[NameObject('/Names')] = DictionaryObject({NameObject('/EmbeddedFiles'): DictionaryObject({
            NameObject('/Names'): ArrayObject([TextStringObject(XML_NAME), spec])})})
        names = ('DocumentType', 'DocumentFileName', 'Version', 'ConformanceLevel')
        facturx = FACTURX_XMP.format(properties=''.join(FACTURX_PROPERTY.format(name) for name in names))
    xmp = XMP.format(title=escape(title), facturx=facturx).encode('utf-8')
    root[NameObject('/Metadata')] = _stream(writer, xmp, Type=NameObject('/Metadata'), Subtype=NameObject('/XML'))
    identifier = ByteStringObject(invoice.pk.bytes)
    writer._ID = ArrayObject([identifier, identifier])
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()
