"""Barkodlu ürün listesinin süzgeçleri ve aynı süzgeçlerle inen Excel raporu."""
from decimal import Decimal
from io import BytesIO

from django.contrib.auth.decorators import login_required
from django.db.models import Q
from django.http import HttpResponse
from django.utils import timezone
from django.utils.translation import gettext as _

from apps.gold_purchases.models import GoldPurchases
from apps.roles.decorators import role_required

ZERO = Decimal('0')
SOLD = Q(is_status=False) | Q(product__is_completed=True)


def filtered(store, params):
    """Liste ile rapor aynı ürünleri göstersin diye bütün süzgeçler buradan geçer."""
    from apps.gold_purchases.views import _gold_rate_filter_values, _parse_tr_date
    rows = GoldPurchases.objects.filter(is_deleted=False, store=store)
    label = params.get('label_status', 'not_printed')
    if label in ('printed', 'not_printed'):
        rows = rows.filter(is_labeled=label == 'printed')
    status = params.get('status_filter', 'all')
    if status == 'on_shelf':
        rows = rows.exclude(SOLD)
    elif status == 'sold':
        rows = rows.filter(SOLD)
    material = (params.get('material_type') or '').upper().strip()
    if material in ('GOLD', 'SILVER', 'DIAMOND', 'WATCH'):
        rows = rows.filter(product__material_type=material)
    start, end = (_parse_tr_date((params.get(key) or '').strip()) for key in ('date_from', 'date_to'))
    if start:
        rows = rows.filter(created_on__date__gte=start)
    if end:
        rows = rows.filter(created_on__date__lte=end)
    if params.get('gold_rate'):
        rows = rows.filter(product__gold_rate__in=_gold_rate_filter_values(params['gold_rate']))
    if params.get('jewelry_type'):
        rows = rows.filter(product__jewelry_type=params['jewelry_type'])
    supplier = params.get('supplier') or ''
    if supplier == 'none':
        rows = rows.filter(supplier__isnull=True)
    elif supplier:
        # Tedarikçi başka mağazanın ya da bozuk bir değerse liste boş kalır.
        rows = rows.filter(supplier_id__in=[s for s in _supplier_ids(store) if str(s) == supplier])
    model = (params.get('model') or '').strip()
    if model:
        rows = rows.filter(Q(product__model_name__icontains=model) | Q(product__watch_detail__model_name__icontains=model)
                           | Q(product__watch_detail__brand__icontains=model))
    size = (params.get('size') or '').strip()
    if size:
        rows = rows.filter(product__ring_size__iexact=size)
    return rows


def _supplier_ids(store):
    from apps.suppliers.models import Suppliers
    return Suppliers.objects.filter(store=store).values_list('pk', flat=True)


def _cost_hs(product):
    """Has maliyeti; perakende alışta yazılan birim değer (1,05 ve altı) gramla çarpılır, listedeki toplamla aynı kural."""
    cost = product.buy_price_hs or ZERO
    return cost if cost > Decimal('1.05') else cost * (product.gram or ZERO)


@login_required(login_url='login')
@role_required('GOLD_PURCHASES_GOLD_PURCHASES_INDEX')
def report_excel(request):
    from openpyxl import Workbook
    from openpyxl.styles import Font
    from apps.gold_purchases.views import _mileage_to_ayar, user_can_view_cost
    store, can_see_cost = request.user.store, user_can_view_cost(request.user)
    purchases = filtered(store, request.GET).select_related('product', 'supplier').order_by('-created_on')
    book = Workbook()
    sheet = book.active
    sheet.title = _('Ürünler')
    heads = [_('Barkod'), _('Tedarikçi'), _('Takı Tipi'), _('Model Adı'), _('Boy / Ölçü'), _('Ayar'), _('Gram'), _('Ürün Milyem'),
             _('Ürün Has')]
    if can_see_cost:
        heads += [_('İşçilik Milyem'), _('Parça İşçilik (Has)'), _('İşçilik Has'), _('Maliyet (Has)')]
    heads += [_('Satış (Has)'), _('En düşük satış (Has)'), _('Statü'), _('Tarih')]
    sheet.append(heads)
    groups = ({}, {})
    for row in purchases:
        product = row.product
        if product is None:
            continue
        gram, mileage = product.gram or ZERO, product.product_mileage or ZERO
        pure, sold = gram * mileage / 1000, row.is_status is False or bool(product.is_completed)
        cost = _cost_hs(product)
        supplier = row.supplier.company_name if row.supplier else ''
        values = [product.barcode, supplier, product.jewelry_type, product.model_name, product.ring_size,
                  str(_mileage_to_ayar(mileage) or ''), gram, mileage, round(pure, 3)]
        if can_see_cost:
            labor = gram * (product.labor_mileage or ZERO) / 1000 + (product.piece_labor or ZERO)
            values += [product.labor_mileage, product.piece_labor, round(labor, 3), round(cost, 3)]
        values += [product.sale_price_hs, product.min_sale_price_hs, _('Satıldı') if sold else _('Tezgahta'),
                   timezone.localtime(row.created_on).replace(tzinfo=None) if row.created_on else None]
        sheet.append([_plain(value) for value in values])
        for group, name in zip(groups, (supplier or _('Tedarikçisiz'), product.jewelry_type or '-')):
            total = group.setdefault(name, [0, 0, ZERO, ZERO, ZERO])
            for index, amount in enumerate((0 if sold else 1, 1 if sold else 0, gram, pure, cost)):
                total[index] += amount
    for title, group in zip((_('Tedarikçiye göre'), _('Takı tipine göre')), groups):
        page = book.create_sheet(title[:31])
        page.append([title, _('Tezgahta'), _('Satıldı'), _('Gram'), _('Ürün Has')] + ([_('Maliyet (Has)')] if can_see_cost else []))
        for name, total in sorted(group.items()):
            page.append([_plain(name), *total[:2], *(round(t, 3) for t in total[2:5 if can_see_cost else 4])])
    for page in book:
        page.freeze_panes = 'A2'
        for cell in page[1]:
            cell.font = Font(bold=True)
        for column in page.columns:
            page.column_dimensions[column[0].column_letter].width = min(34, max(len(str(c.value or '')) for c in column) + 3)
    output = BytesIO()
    book.save(output)
    response = HttpResponse(output.getvalue(),
                            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    response['Content-Disposition'] = f'attachment; filename="produkte_{timezone.localdate():%Y-%m-%d}.xlsx"'
    return response


def _plain(value):
    """Formül gibi başlayan metin Excel'de çalıştırılmaz, yazı olarak kalır."""
    return "'" + value if isinstance(value, str) and value[:1] in '=+-@' and len(value) > 1 else value
