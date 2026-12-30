"""Rapor motoru: bir rapor bir kez hesaplanır; ekran, Excel ve PDF aynı sonucu gösterir.

Hesaplayıcılar (apps/reports/builders) ham değer döner. Sayı ve tarih biçimi yalnız burada verilir;
Excel'e her zaman ham sayı yazılır.
"""
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Callable, Optional

from django.utils import timezone
from django.utils.functional import cached_property
from django.utils.translation import get_language
from django.utils.translation import gettext as _

from apps.settings.currency import get_store_primary_currency, get_store_primary_currency_symbol

ZERO = Decimal('0')
MAX_DAYS = 366 * 3
MAX_ROWS = 5000
# Pencerede gösterilen en çok satır; tamamı Excel dosyasındadır.
SCREEN_ROWS = 500

# Sütun türü → ondalık basamak
DECIMALS = {'int': 0, 'gram3': 3, 'money': 2, 'fx': 2, 'gram': 3, 'has': 3, 'pct': 1, 'rate': 4}


def dec(value):
    if value is None or value == '':
        return ZERO
    return value if isinstance(value, Decimal) else Decimal(str(value))


def ratio(part, whole):
    """Yüzde; payda sıfırsa oran yoktur."""
    whole = dec(whole)
    return dec(part) / whole * 100 if whole else None


def format_number(value, places):
    """1.234,56 (tr, de) ya da 1,234.56 (en)."""
    value = dec(value).quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)
    text = f'{value + ZERO:,.{places}f}'
    if text.startswith('-') and not text.strip('-0.,'):
        text = text[1:]
    if (get_language() or 'de').startswith('en'):
        return text
    return text.replace(',', '\0').replace('.', ',').replace('\0', '.')


@dataclass
class Column:
    key: str
    label: str
    kind: str = 'text'
    total: bool = False

    @property
    def is_number(self):
        return self.kind in DECIMALS


@dataclass
class Table:
    title: str
    columns: list
    rows: list
    totals: Optional[dict] = None
    note: str = ''

    def total_row(self):
        if self.totals is not None:
            return self.totals
        keys = [c.key for c in self.columns if c.total]
        if not keys or not self.rows:
            return None
        return {key: sum((dec(row.get(key)) for row in self.rows), ZERO) for key in keys}


@dataclass
class Card:
    label: str
    value: Any
    kind: str = 'money'
    tone: str = ''
    sub: str = ''


@dataclass
class Report:
    cards: list = field(default_factory=list)
    tables: list = field(default_factory=list)
    notes: list = field(default_factory=list)


@dataclass(frozen=True)
class Spec:
    key: str
    title: Any
    category: str
    build: Callable
    description: Any = ''
    dated: bool = True
    # Rolde bu menülerden biri açık olmalı (Raporlar menüsü her raporda ayrıca aranır)
    menus: tuple = ()
    # Paket yetkisi
    permission: str = ''
    # 'supplier' ya da 'customer' : önce kişi seçilir
    picker: str = ''


REGISTRY = OrderedDict()


def report(key, title, category, **options):
    def register(build):
        REGISTRY[key] = Spec(key=key, title=title, category=category, build=build, **options)
        return build
    return register


class PeriodError(ValueError):
    pass


def parse_period(params):
    """start / end (YYYY-MM-DD). İkisi de boşsa içinde bulunulan ay."""
    today = timezone.localdate()
    start_text, end_text = params.get('start') or '', params.get('end') or ''
    if not start_text and not end_text:
        return today.replace(day=1), today
    try:
        start = datetime.strptime(start_text, '%Y-%m-%d').date()
        end = datetime.strptime(end_text, '%Y-%m-%d').date()
    except ValueError:
        raise PeriodError(_('Tarih aralığı geçersiz.'))
    if start > end:
        raise PeriodError(_('Başlangıç tarihi, bitiş tarihinden sonra olamaz!'))
    if (end - start).days > MAX_DAYS:
        raise PeriodError(_('En fazla 3 yıllık dönem seçilebilir.'))
    return start, end


def day_start(day):
    return timezone.make_aware(datetime.combine(day, time.min))


class Context:
    """Raporun mağazası, dönemi ve para birimi."""

    def __init__(self, store, user, start, end, party=None, chosen=None):
        self.store, self.user, self.start, self.end, self.party = store, user, start, end, party
        # Tablo süzgeçleri: seçilen değerler ve raporun sunduğu süzgeçler
        self.chosen, self.filters = chosen or {}, []

    def narrow(self, rows, **labels):
        """Satırları seçili süzgeçlere göre daraltır. Kartlar ve toplamlar kalan satırlardan hesaplanır."""
        rows = list(rows)
        for key, label in labels.items():
            value = self.chosen.get(key) or ''
            options = sorted({str(row[key]) for row in rows if row.get(key)} | ({value} if value else set()))
            self.filters.append({'key': key, 'label': label, 'options': options, 'value': value})
        for key in labels:
            if self.chosen.get(key):
                rows = [row for row in rows if str(row.get(key) or '') == self.chosen[key]]
        return rows

    @property
    def filter_text(self):
        return ' · '.join(f'{f["label"]}: {f["value"]}' for f in self.filters if f['value'])

    @cached_property
    def currency(self):
        return get_store_primary_currency(self.store)

    @cached_property
    def symbol(self):
        return get_store_primary_currency_symbol(self.store)

    @cached_property
    def has_rate(self):
        from apps.banking.exchange_rate_service import get_current_has_rate
        return get_current_has_rate(self.store)

    def fx_rate(self, code):
        """Döviz biriminin ana para birimindeki güncel değeri; bilinmiyorsa None."""
        if code == self.currency:
            return Decimal('1')
        from apps.banking.exchange_rate_service import get_current_fx_rate
        return get_current_fx_rate(code, self.store)

    @cached_property
    def bounds(self):
        """Mağaza saatine göre [ilk günün başı, son günün ertesi)."""
        return day_start(self.start), day_start(self.end + timedelta(days=1))

    def in_period(self, queryset, name='date'):
        since, until = self.bounds
        return queryset.filter(**{f'{name}__gte': since, f'{name}__lt': until})

    def in_primary(self, amount, code):
        """Tutarın ana para birimindeki karşılığı; kur yoksa None."""
        if not dec(amount):
            return ZERO
        rate = self.has_rate if code == 'HS' else self.fx_rate(code)
        return dec(amount) * rate if rate else None


def format_value(value, kind, symbol=''):
    if value is None or value == '':
        return '—'
    if kind in DECIMALS:
        text = format_number(value, DECIMALS[kind])
        return text + {'money': f' {symbol}' if symbol else '', 'gram': ' g', 'has': ' g', 'pct': ' %'}.get(kind, '')
    if kind == 'datetime':
        return timezone.localtime(value).strftime('%d.%m.%Y %H:%M')
    if kind == 'date':
        if isinstance(value, datetime):
            value = timezone.localtime(value)
        return value.strftime('%d.%m.%Y')
    return str(value)


def tone_of(value, kind):
    return 'neg' if kind in DECIMALS and value not in (None, '') and dec(value) < 0 else ''


# Telefonda satır kart olur; bu adlar kartın başlığını ve köşesini belirler (kp-report-center.css).
CARD_KEYS = {'datetime': 'datetime', 'source': 'cost_source', 'kind': 'stage', 'name': 'product'}


def sort_value(value):
    if value is None:
        return ''
    if isinstance(value, datetime):
        return value.timestamp()
    return value.toordinal() if isinstance(value, date) else value


def present(result, symbol, screen_rows=SCREEN_ROWS):
    """Şablonların kullandığı biçimlenmiş görünüm."""
    tables = []
    for table in result.tables:
        shown = table.rows[:screen_rows]
        total = table.total_row()
        tables.append({
            'title': table.title, 'note': table.note,
            'columns': [{'key': c.key, 'label': c.label, 'num': c.is_number} for c in table.columns],
            'rows': [[{'text': format_value(row.get(c.key), c.kind, symbol), 'num': c.is_number,
                       'tone': tone_of(row.get(c.key), c.kind), 'key': CARD_KEYS.get(c.kind) or CARD_KEYS.get(c.key, c.key),
                       'label': c.label, 'sort': sort_value(row.get(c.key))} for c in table.columns] for row in shown],
            'total': [{'text': format_value(total[c.key], c.kind, symbol) if c.key in total else (_('Toplam') if i == 0 else ''),
                       'num': c.is_number, 'label': c.label} for i, c in enumerate(table.columns)] if total else None,
            'hidden': _('%(count)s satır daha var. Tamamı Excel dosyasındadır.') % {'count': len(table.rows) - len(shown)}
            if len(table.rows) > len(shown) else '',
        })
    cards = [{'label': c.label, 'value': format_value(c.value, c.kind, symbol), 'sub': c.sub,
              'tone': c.tone or tone_of(c.value, c.kind)} for c in result.cards]
    return {'cards': cards, 'tables': tables, 'notes': result.notes}


def excel_value(value, kind):
    if value is None:
        return None
    if kind in DECIMALS:
        return int(value) if kind == 'int' else dec(value)
    if isinstance(value, datetime):
        return timezone.localtime(value).replace(tzinfo=None)
    return value if isinstance(value, date) else str(value)


def excel_format(kind, symbol):
    if kind in DECIMALS:
        places = DECIMALS[kind]
        text = '#,##0' + ('.' + '0' * places if places else '')
        return text + {'money': f' "{symbol}"', 'gram': ' "g"', 'has': ' "g"', 'pct': ' "%"'}.get(kind, '')
    return {'date': 'dd.mm.yyyy', 'datetime': 'dd.mm.yyyy hh:mm'}.get(kind)


def write_excel(title, subtitle, result, symbol, stream):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    from apps.helpers.spreadsheets import plain_cells

    bold, head_fill = Font(bold=True), PatternFill('solid', fgColor='EFE7D2')
    total_fill = PatternFill('solid', fgColor='F6F1E3')
    book = Workbook()
    summary = book.active
    summary.title = _('Özet')[:31]
    store, _dot, period = subtitle.partition(' · ')
    for line in (store, str(title), period):
        summary.append([line])
    summary['A1'].font = summary['A2'].font = Font(bold=True, size=13)
    summary.append([])
    for card in result.cards:
        summary.append([str(card.label), excel_value(card.value, card.kind), str(card.sub)])
        summary.cell(summary.max_row, 1).font = bold
        summary.cell(summary.max_row, 2).number_format = excel_format(card.kind, symbol) or 'General'
    if result.notes:
        summary.append([])
        for note in result.notes:
            summary.append([str(note)])
    summary.column_dimensions['A'].width, summary.column_dimensions['B'].width = 40, 22

    used = {summary.title.lower()}
    for index, table in enumerate(result.tables, 1):
        name = ''.join(ch for ch in str(table.title) if ch not in '[]:*?/\\')[:31].strip("' ") or f'{index}'
        if name.lower() in used:
            name = f'{name[:27]} {index}'
        used.add(name.lower())
        sheet = book.create_sheet(name)
        sheet.append([str(c.label) for c in table.columns])
        for cell in sheet[1]:
            number = table.columns[cell.column - 1].is_number
            cell.font, cell.fill = bold, head_fill
            cell.alignment = Alignment(wrap_text=True, vertical='center', horizontal='right' if number else 'left')
        total = table.total_row()
        for row in table.rows:
            sheet.append([excel_value(row.get(c.key), c.kind) for c in table.columns])
        if total:
            sheet.append([excel_value(total[c.key], c.kind) if c.key in total else (_('Toplam') if i == 0 else None)
                          for i, c in enumerate(table.columns)])
            for cell in sheet[sheet.max_row]:
                cell.font, cell.fill = bold, total_fill
        for position, column in enumerate(table.columns, 1):
            letter, number_format = get_column_letter(position), excel_format(column.kind, symbol)
            if number_format:
                for line in range(2, sheet.max_row + 1):
                    sheet.cell(line, position).number_format = number_format
            longest = max([len(str(column.label))] + [len(str(row.get(column.key) or '')) for row in table.rows[:200]])
            sheet.column_dimensions[letter].width = min(max(longest + 3, 11), 42)
        sheet.freeze_panes = 'A2'
        if table.rows:
            sheet.auto_filter.ref = f'A1:{get_column_letter(len(table.columns))}{len(table.rows) + 1}'
        # Yazdırınca sayfa genişliğine sığar.
        sheet.page_setup.paperSize, sheet.page_setup.orientation = sheet.PAPERSIZE_A4, 'landscape'
        sheet.page_setup.fitToWidth, sheet.page_setup.fitToHeight = 1, 0
        sheet.sheet_properties.pageSetUpPr.fitToPage = True
    if result.tables:
        # Dosya özetle değil listeyle açılır; özet ilk sekmede durur.
        book.active = 1
        summary.sheet_view.tabSelected = False
    plain_cells(book).save(stream)


PDF_FONT, PDF_BOLD = 'DejaVuSansCustom', 'DejaVuSansReportBold'


def bold_font():
    from django.conf import settings
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    if PDF_BOLD not in pdfmetrics.getRegisteredFontNames():
        path = settings.BASE_DIR / 'static' / 'management' / 'fonts' / 'DejaVuSans-Bold.ttf'
        pdfmetrics.registerFont(TTFont(PDF_BOLD, str(path)))
    return PDF_BOLD


def write_pdf(title, subtitle, view, stream, *, author='', filters=''):
    """present() çıktısını PDF'e yazar. Uzun listelerde de hızlı kalsın diye doğrudan reportlab kullanır.

    subtitle: 'mağaza · dönem'.
    """
    from xml.sax.saxutils import escape

    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.pdfbase.pdfmetrics import stringWidth
    from reportlab.platypus import CondPageBreak, HRFlowable, LongTable, Paragraph, SimpleDocTemplate, Spacer
    from reportlab.platypus import Table as PdfTable

    ink, muted, line = colors.HexColor('#1a1a1a'), colors.HexColor('#6b7280'), colors.HexColor('#d1d5db')
    red, head, foot = colors.HexColor('#b91c1c'), colors.HexColor('#f3f4f6'), colors.HexColor('#f8fafc')

    bold = bold_font()

    def style(size, color=ink, **options):
        font = bold if options.pop('strong', False) else PDF_FONT
        return ParagraphStyle(f's{size}', fontName=font, fontSize=size, leading=size * 1.35, textColor=color, **options)

    normal, small = style(8), style(7, muted)
    heading = style(10, spaceBefore=12, spaceAfter=5, alignment=1, strong=True)
    wide = any(len(table['columns']) > 7 for table in view['tables'])
    page = landscape(A4) if wide else A4
    margin = 12 * mm
    width = page[0] - 2 * margin

    def fit(text, room, size):
        """Sığmayan metni üç noktayla keser; sayılar hiç kesilmez (sütun genişliği onlara göredir)."""
        text = ' '.join(text.split())
        if stringWidth(text, PDF_FONT, size) <= room:
            return text
        while text and stringWidth(text + '…', PDF_FONT, size) > room:
            text = text[:-1]
        return text.rstrip() + '…'

    store, _dot, period = subtitle.partition(' · ')
    amber = colors.HexColor('#92400e')
    story = [Paragraph(escape(store), style(14, alignment=1, strong=True)),
             Paragraph(escape(_('Rapor Merkezi')), style(8, muted, alignment=1)),
             Paragraph(escape(title), style(11, alignment=1, spaceBefore=8, strong=True)),
             Paragraph(escape(period), style(8.5, muted, alignment=1))]
    if filters:
        story.append(Paragraph(escape(f'{_("Uygulanan filtreler")}: {filters}'),
                               style(8.5, colors.HexColor('#8a6a12'), alignment=1)))
    story.append(HRFlowable(width='100%', thickness=1.2, color=ink, spaceBefore=4, spaceAfter=4))
    made = f'{_("Oluşturulma")}: {timezone.localtime():%d.%m.%Y %H:%M}'
    story.append(PdfTable([[Paragraph(escape(f'{_("Hazırlayan")}: {author}') if author else '', small),
                            Paragraph(escape(made), style(7, muted, alignment=2))]], colWidths=[width / 2] * 2,
                          style=[('LEFTPADDING', (0, 0), (-1, -1), 0), ('RIGHTPADDING', (0, 0), (-1, -1), 0)]))
    story.append(Spacer(1, 4))
    if view['cards']:
        cells = [[Paragraph(escape(str(card['label'])), small),
                  Paragraph(escape(card['value']), style(10, red if card['tone'] == 'neg' else ink, strong=True)),
                  *([Paragraph(escape(str(card['sub'])), small)] if card['sub'] else [])] for card in view['cards']]
        across = min(len(cells), 6 if wide else 4)
        while len(cells) % across:
            cells.append('')
        story.append(PdfTable([cells[i:i + across] for i in range(0, len(cells), across)],
                              colWidths=[width / across] * across, style=[
            ('GRID', (0, 0), (-1, -1), 0.6, line), ('BACKGROUND', (0, 0), (-1, -1), foot),
            ('VALIGN', (0, 0), (-1, -1), 'TOP'), ('TOPPADDING', (0, 0), (-1, -1), 5),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 6)]))
        story.append(Spacer(1, 8))
    for note in view['notes']:
        story.append(PdfTable([[Paragraph(escape(str(note)), style(8, amber))]], colWidths=[width], style=[
            ('BACKGROUND', (0, 0), (-1, -1), colors.HexColor('#fdf1e3'))]))
        story.append(Spacer(1, 3))
    for table in view['tables']:
        # Başlık sayfa sonunda tek başına kalmaz.
        story.append(CondPageBreak(90))
        story.append(Paragraph(escape(str(table['title'])), heading))
        if table['note']:
            story.append(Paragraph(escape(str(table['note'])), small))
        if not table['rows']:
            story.append(Paragraph(escape(_('Kayıt yok.')), normal))
            continue
        lines = table['rows'] + ([table['total']] if table['total'] else [])
        size, pad = 7, 6
        while True:
            # Sayı sütunları tam sığar, kalan yer metin sütunlarına paylaştırılır.
            natural = [max(stringWidth(str(row[i]['text']), bold if row is table['total'] else PDF_FONT, size) for row in lines) + pad + 1
                       for i in range(len(table['columns']))]
            # Başlık harf harf bölünmesin: sütun en az başlığın en uzun sözcüğü kadardır.
            natural = [max(n, max(stringWidth(word, bold, size) for word in (str(c['label']) or ' ').split(' ')) + pad + 1)
                       for n, c in zip(natural, table['columns'])]
            fixed = sum(n for n, c in zip(natural, table['columns']) if c['num'])
            texts = sum(1 for c in table['columns'] if not c['num'])
            if fixed + texts * 40 <= width or size <= 4.5:
                break
            size -= 0.5
        wanted = [max(n, min(stringWidth(str(c['label']), bold, size) + pad + 1, 70))
                  for n, c in zip(natural, table['columns'])]
        spare = width - sum(wanted)
        if spare < 0:
            wanted = list(natural)
            room = max(width - fixed, texts * 20)
            # Kısa metin sütunları olduğu gibi kalır, uzunlar daralır.
            open_columns = [i for i, c in enumerate(table['columns']) if not c['num']]
            while open_columns:
                share = room / len(open_columns)
                short = [i for i in open_columns if natural[i] <= share]
                if not short:
                    for i in open_columns:
                        wanted[i] = share
                    break
                room -= sum(natural[i] for i in short)
                open_columns = [i for i in open_columns if i not in short]
        else:
            wanted = [w + spare / len(wanted) for w in wanted]
        rules = [('FONT', (0, 0), (-1, -1), PDF_FONT, size), ('TEXTCOLOR', (0, 0), (-1, -1), ink),
                 ('LEFTPADDING', (0, 0), (-1, -1), pad / 2), ('RIGHTPADDING', (0, 0), (-1, -1), pad / 2),
                 ('TOPPADDING', (0, 0), (-1, -1), 2), ('BOTTOMPADDING', (0, 0), (-1, -1), 2.5),
                 ('GRID', (0, 0), (-1, -1), 0.4, line), ('BACKGROUND', (0, 0), (-1, 0), head),
                 ('VALIGN', (0, 0), (-1, -1), 'MIDDLE')]
        rules += [('ALIGN', (i, 0), (i, -1), 'RIGHT') for i, c in enumerate(table['columns']) if c['num']]
        if table['total']:
            rules += [('BACKGROUND', (0, -1), (-1, -1), foot), ('FONT', (0, -1), (-1, -1), bold, size), ('LINEABOVE', (0, -1), (-1, -1), 1, ink)]
        data = [[Paragraph(escape(str(c['label'])), ParagraphStyle(
            'h', fontName=bold, fontSize=size, leading=size * 1.25, textColor=ink, alignment=2 if c['num'] else 0))
            for c in table['columns']]]
        for y, row in enumerate(lines, 1):
            data.append([str(cell['text']) if cell['num'] else fit(str(cell['text']), w - pad, size)
                         for cell, w in zip(row, wanted)])
            rules += [('TEXTCOLOR', (x, y), (x, y), red) for x, cell in enumerate(row) if cell.get('tone') == 'neg']
        story.append(LongTable(data, colWidths=wanted, repeatRows=1, style=rules))

    def footer(canvas, document):
        canvas.setFont(PDF_FONT, 7)
        canvas.setFillColor(muted)
        canvas.drawString(margin, 7 * mm, fit(f'KuyumPlus · {title} · {subtitle}', width - 60, 7))
        canvas.drawRightString(page[0] - margin, 7 * mm, f'{_("Sayfa")} {document.page}')

    SimpleDocTemplate(stream, pagesize=page, leftMargin=margin, rightMargin=margin, topMargin=margin,
                      bottomMargin=14 * mm, title=title).build(story, onFirstPage=footer, onLaterPages=footer)
