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

    def __init__(self, store, user, start, end, party=None):
        self.store, self.user, self.start, self.end, self.party = store, user, start, end, party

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


def present(result, symbol):
    """Şablonların kullandığı biçimlenmiş görünüm."""
    tables = []
    for table in result.tables:
        shown = table.rows[:MAX_ROWS]
        total = table.total_row()
        tables.append({
            'title': table.title, 'note': table.note,
            'columns': [{'label': c.label, 'num': c.is_number} for c in table.columns],
            'rows': [[{'text': format_value(row.get(c.key), c.kind, symbol), 'num': c.is_number,
                       'tone': tone_of(row.get(c.key), c.kind)} for c in table.columns] for row in shown],
            'total': [{'text': format_value(total[c.key], c.kind, symbol) if c.key in total else (_('Toplam') if i == 0 else ''),
                       'num': c.is_number} for i, c in enumerate(table.columns)] if total else None,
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

    bold, head_fill = Font(bold=True), PatternFill('solid', fgColor='F3E7C4')
    book = Workbook()
    summary = book.active
    summary.title = _('Özet')[:31]
    summary.append([str(title)])
    summary['A1'].font = Font(bold=True, size=14)
    summary.append([subtitle])
    summary.append([])
    for card in result.cards:
        summary.append([str(card.label), excel_value(card.value, card.kind), str(card.sub)])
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
            cell.font, cell.fill, cell.alignment = bold, head_fill, Alignment(wrap_text=True, vertical='center')
        total = table.total_row()
        for row in table.rows:
            sheet.append([excel_value(row.get(c.key), c.kind) for c in table.columns])
        if total:
            sheet.append([excel_value(total[c.key], c.kind) if c.key in total else (_('Toplam') if i == 0 else None)
                          for i, c in enumerate(table.columns)])
            for cell in sheet[sheet.max_row]:
                cell.font = bold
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
    plain_cells(book).save(stream)


PDF_FONT = 'DejaVuSansCustom'


def write_pdf(title, subtitle, view, stream):
    """present() çıktısını PDF'e yazar. Uzun listelerde de hızlı kalsın diye doğrudan reportlab kullanır."""
    from xml.sax.saxutils import escape

    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.pdfbase.pdfmetrics import stringWidth
    from reportlab.platypus import LongTable, Paragraph, SimpleDocTemplate, Spacer
    from reportlab.platypus import Table as PdfTable

    ink, muted, line = colors.HexColor('#1e293b'), colors.HexColor('#64748b'), colors.HexColor('#dbe2ea')
    red, head, foot = colors.HexColor('#b91c1c'), colors.HexColor('#f3e7c4'), colors.HexColor('#faf6ea')

    def style(size, color=ink, **options):
        return ParagraphStyle(f's{size}', fontName=PDF_FONT, fontSize=size, leading=size * 1.35, textColor=color, **options)

    normal, small, heading = style(8), style(7, muted), style(10, spaceBefore=10, spaceAfter=4, keepWithNext=1)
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

    story = [Paragraph(escape(title), style(15)), Paragraph(escape(subtitle), small), Spacer(1, 8)]
    if view['cards']:
        cells = [[Paragraph(escape(str(card['label'])), small),
                  Paragraph(escape(card['value']), style(10, red if card['tone'] == 'neg' else ink)),
                  *([Paragraph(escape(str(card['sub'])), small)] if card['sub'] else [])] for card in view['cards']]
        cells += [''] * (-len(cells) % 4)
        story.append(PdfTable([cells[i:i + 4] for i in range(0, len(cells), 4)], colWidths=[width / 4] * 4, style=[
            ('GRID', (0, 0), (-1, -1), 0.5, line), ('VALIGN', (0, 0), (-1, -1), 'TOP')]))
        story.append(Spacer(1, 6))
    story += [Paragraph('• ' + escape(str(note)), small) for note in view['notes']]
    for table in view['tables']:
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
            natural = [max(stringWidth(str(row[i]['text']), PDF_FONT, size) for row in lines) + pad + 1
                       for i in range(len(table['columns']))]
            fixed = sum(n for n, c in zip(natural, table['columns']) if c['num'])
            texts = sum(1 for c in table['columns'] if not c['num'])
            if fixed + texts * 40 <= width or size <= 4.5:
                break
            size -= 0.5
        wanted = [max(n, min(stringWidth(str(c['label']), PDF_FONT, size) + pad + 1, 70))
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
                 ('LINEBELOW', (0, 0), (-1, -1), 0.4, line), ('BACKGROUND', (0, 0), (-1, 0), head),
                 ('VALIGN', (0, 0), (-1, -1), 'MIDDLE')]
        rules += [('ALIGN', (i, 0), (i, -1), 'RIGHT') for i, c in enumerate(table['columns']) if c['num']]
        if table['total']:
            rules.append(('BACKGROUND', (0, -1), (-1, -1), foot))
        data = [[Paragraph(escape(str(c['label'])), ParagraphStyle(
            'h', fontName=PDF_FONT, fontSize=size, leading=size * 1.25, textColor=ink, alignment=2 if c['num'] else 0))
            for c in table['columns']]]
        for y, row in enumerate(lines, 1):
            data.append([str(cell['text']) if cell['num'] else fit(str(cell['text']), w - pad, size)
                         for cell, w in zip(row, wanted)])
            rules += [('TEXTCOLOR', (x, y), (x, y), red) for x, cell in enumerate(row) if cell.get('tone') == 'neg']
        story.append(LongTable(data, colWidths=wanted, repeatRows=1, style=rules))

    def footer(canvas, document):
        canvas.setFont(PDF_FONT, 7)
        canvas.setFillColor(muted)
        canvas.drawString(margin, 7 * mm, fit(f'{title} · {subtitle}', width - 60, 7))
        canvas.drawRightString(page[0] - margin, 7 * mm, f'{_("Sayfa")} {document.page}')

    SimpleDocTemplate(stream, pagesize=page, leftMargin=margin, rightMargin=margin, topMargin=margin,
                      bottomMargin=14 * mm, title=title).build(story, onFirstPage=footer, onLaterPages=footer)
