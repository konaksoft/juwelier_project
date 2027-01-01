"""Canlı ekranın mağaza fiyatları: altın, sarrafiye ve döviz bölümleri, herkese açık bağlantı.

Yalnız gösterimdir. Fiyatlar ürün listesiyle aynı kuralla bulunur; mağazanın ekrana koyduğu fark
hiçbir satışa, stoğa ya da kasaya yansımaz. `LiveBoardSettings.items` sıradır; listede olmayan ürün sona gelir.
"""
import json
import uuid
from decimal import Decimal, InvalidOperation

from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.db.models import OuterRef, Q, Subquery
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import get_language
from django.utils.translation import gettext as _
from django.views.decorators.http import require_GET, require_POST

from apps.activity_logs.views import write_log
from apps.banking.services import get_currency_code_from_product
from apps.live_board.models import LiveBoardSettings
from apps.products.fx_rates import get_fx_rates_for_store
from apps.products.models import Products
from apps.products.store_products import effective_has_prices, with_store_settings
from apps.settings.currency import get_store_primary_currency_symbol
from apps.stock_management.models import StockSnapshot
from apps.stores.services import compute_store_has_tl

ZERO = Decimal('0')
GOLD, COIN, FX = 'gold', 'coin', 'fx'
MAX_ITEMS = 300
PUBLIC_CACHE = 20  # saniye


def _section(product):
    if product.is_currency:
        return FX
    category = (product.category.name if product.category else '').lower()
    return COIN if 'ziynet' in category or 'sarrafiye' in category or not product.is_gram_bullion else GOLD


def board_items(store):
    """Ekrana girebilecek ürünler, mağazanın sırasıyla. Barkodlu tek parça ve hurda fiyat ürünü değildir."""
    products = with_store_settings(Products.objects.filter(
        Q(store=store) | Q(store__isnull=True), Q(barcode='') | Q(barcode__isnull=True),
        is_deleted=False, is_active=True, is_scrap=False).exclude(material_type__in=('DIAMOND', 'WATCH')), store).filter(
        store_hidden=False).select_related('category')
    snapshot = StockSnapshot.objects.filter(store=store, product=OuterRef('pk'))
    products = products.annotate(**{f'own_{name}': Subquery(snapshot.values(field)[:1]) for name, field in (
        ('use', 'use_custom_pricing'), ('buy', 'custom_buy_price_hs'), ('sale', 'custom_sale_price_hs'),
        ('labor', 'custom_fixed_labor'))}).order_by('store_order', 'name')
    products = list(products[:MAX_ITEMS])
    codes = {product.pk: get_currency_code_from_product(product) for product in products if product.is_currency}
    rates = get_fx_rates_for_store(store, codes.values()) if codes else {}
    has_buy, has_sale = compute_store_has_tl(store)
    board = LiveBoardSettings.objects.filter(store=store).first()
    chosen = {str(row.get('id')): (index, row) for index, row in enumerate(board.items if board else [])}
    rows = []
    for product in products:
        section = _section(product)
        if section == FX:
            code, rate = codes[product.pk], rates.get(codes[product.pk])
            if not rate:
                continue
            name, buy, sale, places = code, rate.buy, rate.sale, 4
        else:
            buy_has, sale_has = effective_has_prices(
                product.buy_price_hs, product.sale_price_hs, product.own_use, product.own_buy, product.own_sale)
            labor = product.own_labor if product.own_use and product.own_labor else product.fixed_labor_amount or ZERO
            name, places = _(product.name), 2
            buy, sale = buy_has * has_buy, sale_has * has_sale + labor if sale_has and has_sale else ZERO
        index, row = chosen.get(str(product.pk), (MAX_ITEMS, {}))
        rows.append({'id': str(product.pk), 'name': name, 'section': section, 'places': places, 'order': index,
                     'hidden': bool(row.get('hidden')), 'base_buy': buy, 'base_sale': sale,
                     'add_buy': Decimal(str(row.get('buy') or 0)), 'add_sale': Decimal(str(row.get('sale') or 0))})
    return sorted(rows, key=lambda row: row['order'])


def _shown(value, extra, places):
    """Bilinmeyen fiyat 0 yazılmaz; fark tek başına fiyat olmaz."""
    total = value + extra if value else ZERO
    return str(total.quantize(Decimal(1).scaleb(-places))) if total > 0 else None


def board_data(store):
    board = LiveBoardSettings.objects.filter(store=store).first()
    sections = {key: [] for key, on in ((GOLD, board and board.show_gold), (COIN, board and board.show_coins),
                                        (FX, board and board.show_fx)) if on}
    for row in board_items(store) if sections else ():
        if row['section'] not in sections or row['hidden']:
            continue
        buy = _shown(row['base_buy'], row['add_buy'], row['places'])
        sale = _shown(row['base_sale'], row['add_sale'], row['places'])
        if buy or sale:
            sections[row['section']].append({'name': row['name'], 'buy': buy, 'sale': sale, 'places': row['places']})
    return {'status': 'success', 'symbol': get_store_primary_currency_symbol(store), 'sections': sections,
            'time': timezone.now().isoformat()}


@login_required(login_url='login')
@require_GET
def prices(request):
    if not request.user.store:
        return JsonResponse({'status': 'error'}, status=404)
    return JsonResponse(board_data(request.user.store))


def public_board(token):
    board = get_object_or_404(LiveBoardSettings.objects.select_related('store'), public_token=token)
    store = board.store
    if store.is_deleted or not store.is_active:
        raise Http404
    return board


def public_view(request, token):
    from apps.live_board.views import render_board
    response = render_board(request, public_board(token).store, token)
    response['X-Robots-Tag'] = 'noindex, nofollow'
    response['Referrer-Policy'] = 'no-referrer'
    return response


@require_GET
def public_data(request, token):
    store = public_board(token).store
    key = f'live_board_public:{token}:{get_language()}'
    data = cache.get(key)
    if data is None:
        data = board_data(store)
        cache.set(key, data, PUBLIC_CACHE)
    return JsonResponse(data)


def _difference(raw):
    try:
        value = Decimal(str(raw or '0').strip().replace(',', '.'))
    except InvalidOperation:
        raise ValueError(_('Fiyat farkı bir sayı olmalı.'))
    if not value.is_finite() or abs(value) > 100000 or value != value.quantize(Decimal('0.0001')):
        raise ValueError(_('Fiyat farkı geçersiz.'))
    return value


@login_required(login_url='login')
@require_POST
def save_board(request):
    """Bölümler, tema, yön, sıra, gizlenenler, fark ve herkese açık bağlantı."""
    store = request.user.store
    if not store:
        return JsonResponse({'status': 'error', 'message': _('Mağaza bulunamadı.')}, status=404)
    try:
        body = json.loads(request.body)
        if not isinstance(body, dict):
            raise TypeError
        known, items = {row['id'] for row in board_items(store)}, []
        for row in body.get('items') or []:
            if str(row.get('id')) in known:
                known.discard(str(row['id']))
                items.append({'id': str(row['id']), 'hidden': row.get('hidden') is True,
                              'buy': str(_difference(row.get('buy'))), 'sale': str(_difference(row.get('sale')))})
    except ValueError as problem:
        text = _('Ayarlar okunamadı.') if isinstance(problem, json.JSONDecodeError) else str(problem)
        return JsonResponse({'status': 'error', 'message': text}, status=400)
    except (AttributeError, TypeError):
        return JsonResponse({'status': 'error', 'message': _('Ayarlar okunamadı.')}, status=400)
    board, _created = LiveBoardSettings.objects.get_or_create(store=store)
    for name in ('show_gold', 'show_coins', 'show_fx', 'show_brand'):
        if name in body:
            setattr(board, name, body[name] is True)
    for name, choices in (('theme', board.Theme.values), ('orientation', board.Orientation.values)):
        if body.get(name) in choices:
            setattr(board, name, body[name])
    if 'items' in body:
        board.items = items
    link = body.get('public')
    if link == 'off':
        board.public_token = None
    elif link == 'new' or (link == 'on' and not board.public_token):
        board.public_token = uuid.uuid4()
    board.save()
    write_log(request, 'Canlı Ekran', 'Canlı ekran bölümleri ve bağlantısı güncellendi.')
    return JsonResponse({'status': 'success', 'message': _('Ayarlar kaydedildi.'), 'public': public_url(request, board)})


def public_url(request, board):
    return request.build_absolute_uri(reverse('live_board:public', args=[board.public_token])) if board.public_token else ''
