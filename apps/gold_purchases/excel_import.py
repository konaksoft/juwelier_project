"""Excel'den toplu barkodlu altın ürün yükleme: önce denetim, sonra kayıt.

Her satır yeni ürün ve açılış stoğudur; kayıtlı barkodun üzerine yazılmaz, tedarikçiye borç işlenmez.
"""
import io
from collections import Counter
from decimal import Decimal, InvalidOperation

import pandas as pd
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy as _lazy
from django.utils.translation import override

from apps.banking.exchange_rate_service import get_current_has_rate
from apps.definitions.categories.models import Categories
from apps.gold_purchases.models import GoldPurchases, ProductCategory
from apps.products.importers import _intish_barcode, _norm
from apps.products.mileage import normalize_mileage
from apps.products.models import Products
from apps.stock_management.models import StockLedger
from apps.stock_management.services.stock_service import StockService
from apps.suppliers.models import Suppliers

MAX_ROWS = 3000
ZERO = Decimal('0')
# (anahtar, başlık, kabul edilen diğer başlıklar, zorunlu mu)
COLUMNS = (
    ('barcode', _lazy('Barkod'), ('Barkod', 'Barkod No', 'Barcode', 'Strichcode'), False),
    ('rfid', _lazy('RFID Kodu'), ('RFID Kodu', 'RFID', 'RFID-Code', 'RFID code'), False),
    ('type', _lazy('Takı Tipi'), ('Takı Tipi', 'Ürün', 'Ürün Adı', 'Ürün Cinsi', 'Cinsi', 'Schmuckart', 'Artikel',
                                  'Bezeichnung', 'Jewelry type', 'Product'), True),
    ('mileage', _lazy('Milyem'), ('Milyem', 'Ürün Milyemi', 'Ayar', 'Feingehalt', 'Karat', 'Fineness'), True),
    ('gram', _lazy('Gram'), ('Gram', 'Gramaj', 'Ağırlık', 'Gramm', 'Gewicht', 'Weight'), True),
    ('labor', _lazy('İşçilik Milyemi'), ('İşçilik Milyemi', 'İşçilik', 'Fasson', 'Labour'), False),
    ('cost', _lazy('Maliyet (Has)'), ('Maliyet (Has)', 'Maliyet(Has)', 'Maliyet Has', 'Kosten (Feingold)', 'Cost'), False),
    ('sale', _lazy('Satış (Has)'), ('Satış (Has)', 'Satış(Has)', 'Satış Has', 'Verkauf (Feingold)', 'Sale'), False),
    ('size', _lazy('Boy / Ölçü'), ('Boy / Ölçü', 'Ölçü', 'Boy', 'Größe', 'Grösse', 'Länge', 'Size'), False),
    ('supplier', _lazy('Tedarikçi'), ('Tedarikçi', 'Firma', 'Firma Adı', 'Lieferant', 'Supplier'), False),
)


def template():
    """Başlıkları kullanıcının dilinde olan, tek örnek satırlı boş dosya."""
    from openpyxl import Workbook
    from openpyxl.styles import Font
    book = Workbook()
    sheet = book.active
    sheet.append([str(label) for _key, label, _names, _must in COLUMNS])
    sheet.append(['', '', _('Yüzük'), 585, 3.45, 40, '', '', '54', ''])
    for cell in sheet[1]:
        cell.font = Font(bold=True)
        sheet.column_dimensions[cell.column_letter].width = 20
    stream = io.BytesIO()
    book.save(stream)
    return stream.getvalue()


def _text(value):
    return '' if value is None or (isinstance(value, float) and pd.isna(value)) else str(value).strip()


def _number(value):
    """1.234,5 ve 1234.5 yazımlarını okur; boşsa None."""
    text = _text(value).replace(' ', '')
    if not text:
        return None
    if isinstance(value, str) and ',' in text:
        text = text.replace('.', '').replace(',', '.')
    number = Decimal(text)
    if not number.is_finite():
        raise InvalidOperation
    return number


def _read(file):
    try:
        raw = pd.read_excel(file, sheet_name=0, header=None, dtype=object)
    except Exception:
        raise ValidationError(_('Dosya okunamadı. Excel dosyası (.xlsx) seçin.'))
    aliases = {}
    for language, _name in settings.LANGUAGES:  # örnek dosya başka dilde indirilmiş olabilir
        with override(language):
            aliases |= {_norm(name): key for key, label, names, _must in COLUMNS for name in (*names, str(label))}
    for index, row in raw.head(20).iterrows():
        found = {}
        for position, value in enumerate(row):
            key = aliases.get(_norm(_text(value)))
            if key and key not in found:
                found[key] = position
        if 'type' in found and 'gram' in found:
            break
    else:
        raise ValidationError(_('Başlık satırı bulunamadı. Örnek dosyadaki başlıkları kullanın.'))
    missing = [str(label) for key, label, _names, must in COLUMNS if must and key not in found]
    if missing:
        raise ValidationError(_('Eksik sütun: %(columns)s') % {'columns': ', '.join(missing)})
    rows = [(number + 1, {key: line.iloc[position] for key, position in found.items()})
            for number, line in raw.iloc[index + 1:].iterrows()
            if any(_text(value) for value in line)]
    if not rows:
        raise ValidationError(_('Dosyada ürün satırı yok.'))
    if len(rows) > MAX_ROWS:
        raise ValidationError(_('Bir dosyada en fazla %(count)s ürün olabilir.') % {'count': MAX_ROWS})
    return rows


def _check(data):
    """Tek satırın değerleri ve hataları."""
    errors, item = [], {'barcode': (_intish_barcode(data.get('barcode')) or '').upper(),
                        'rfid': (_intish_barcode(data.get('rfid')) or '').upper(), 'type': _text(data.get('type')),
                        'supplier': _text(data.get('supplier')), 'size': _intish_barcode(data.get('size')) or ''}
    for key in ('mileage', 'gram', 'labor', 'cost', 'sale'):
        try:
            item[key] = _number(data.get(key))
        except InvalidOperation:
            item[key] = None
            errors.append(_('"%(value)s" sayı değil.') % {'value': _text(data.get(key))})
        if item[key] is not None and not 0 <= item[key] < 1000000:
            item[key] = None
            errors.append(_('Sayı sınırların dışında.'))
    item['mileage'] = normalize_mileage(item['mileage'])
    if not item['type']:
        errors.append(_('Takı tipi boş.'))
    if not item['mileage'] or not 100 <= item['mileage'] <= 1000:
        errors.append(_('Milyem 100 ile 1000 arasında olmalı.'))
    if not item['gram']:
        errors.append(_('Gram boş ya da sıfır.'))
    for key, field in (('barcode', 'barcode'), ('rfid', 'rfid_code'), ('type', 'jewelry_type'), ('size', 'ring_size')):
        limit = Products._meta.get_field(field).max_length
        if limit and len(item[key]) > limit:
            errors.append(_('"%(value)s" çok uzun.') % {'value': item[key][:30]})
    if not errors:
        item['gram'] = item['gram'].quantize(Decimal('0.001'))
        if not item['cost']:
            item['cost'] = (item['mileage'] + (item['labor'] or ZERO)) / 1000 * item['gram']
        item['cost'] = item['cost'].quantize(Decimal('0.001'))
    return item, errors


def analyze(file, store):
    """[{'row': satır no, 'errors': [...], ...değerler}]; hiçbir şey kaydetmez."""
    result = []
    for number, data in _read(file):
        item, errors = _check(data)
        result.append({'row': number, 'errors': errors, **item})
    codes = Counter(item['barcode'] for item in result if item['barcode'])
    tags = Counter(item['rfid'] for item in result if item['rfid'])
    taken = {code.upper() for code in Products.objects.filter(store=store, is_deleted=False)
             .exclude(barcode__isnull=True).values_list('barcode', flat=True)}
    tagged = {code.upper() for code in Products.objects.exclude(rfid_code__isnull=True).values_list('rfid_code', flat=True)}
    for item in result:
        if item['barcode'] and item['barcode'] in taken:
            item['errors'].append(_('Bu barkod zaten kayıtlı.'))
        if item['rfid'] and item['rfid'] in tagged:
            item['errors'].append(_('Bu RFID kodu zaten kayıtlı.'))
        if codes[item['barcode']] > 1 or tags[item['rfid']] > 1:
            item['errors'].append(_('Aynı kod dosyada birden çok kez var.'))
    return result


def _supplier(cache, store, name):
    if not name:
        return None, False
    key = _norm(name)
    if key in cache:
        return cache[key], False
    cache[key] = Suppliers.objects.create(company_name=name, store=store)
    return cache[key], True


@transaction.atomic
def commit(file, store, user):
    """Hatasız satırları kaydeder. Dönen: {'created', 'skipped', 'suppliers', 'ids'}"""
    from apps.gold_purchases.views import generate_barcode, generate_rfid_hex
    # Aynı dosyanın iki isteği aynı anda gelirse ikincisi barkodları kayıtlı görür
    type(store).objects.select_for_update().get(pk=store.pk)
    rows = analyze(file, store)
    good = [item for item in rows if not item['errors']]
    if not good:
        raise ValidationError(_('Yüklenebilecek satır yok.'))
    category = (Categories.objects.filter(name='Barkodlu Ürünler', is_deleted=False).first()
                or Categories.objects.filter(is_deleted=False).first())
    suppliers = {_norm(s.company_name): s for s in Suppliers.objects.filter(store=store, is_deleted=False)}
    prefixes = dict(ProductCategory.objects.filter(store=store, is_deleted=False).values_list('name', 'barcode_prefix'))
    rate = Decimal(str(get_current_has_rate(store) or 0))
    # Barkodu yazılmış satırlar önce kaydedilir; üretilen barkod onlarla çakışmaz
    good.sort(key=lambda item: not item['barcode'])
    ids, new_suppliers = [], 0
    for item in good:
        supplier, is_new = _supplier(suppliers, store, item['supplier'])
        new_suppliers += is_new
        product = Products.objects.create(
            store=store, category=category, name=item['type'], jewelry_type=item['type'], created_on=timezone.now(),
            barcode=item['barcode'] or generate_barcode(item['type'], store=store, prefix=prefixes.get(item['type'])),
            rfid_code=item['rfid'] or generate_rfid_hex(), product_mileage=item['mileage'], gold_rate=item['mileage'],
            labor_mileage=item['labor'] or ZERO, buy_price_hs=item['cost'], sale_price_hs=item['sale'] or ZERO,
            gram=item['gram'], ring_size=item['size'], is_gram_bullion=False)
        purchase = GoldPurchases.objects.create(product=product, store=store, supplier=supplier, created_by=user,
                                                is_status=True)
        unit_cost = (item['cost'] / item['gram']).quantize(Decimal('0.0001'))
        StockService.record_entry(
            product=product, store=store, quantity_gram=item['gram'], quantity_pieces=1,
            reason=StockLedger.Reason.INITIAL, ref_type='initial_stock', ref_id=f'gold_purchase_{purchase.pk}',
            unit_cost_hs=unit_cost, unit_cost_eur=(unit_cost * rate).quantize(Decimal('0.01')), hs_rate_eur=rate,
            user=user, notes=_('Excel ile açılış stoğu'))
        ids.append(str(purchase.pk))
    return {'created': len(good), 'skipped': len(rows) - len(good), 'suppliers': new_suppliers, 'ids': ids}
