"""Yeni transferin iki şubedeki tahmini etkisi (salt okunur) ve gelen malın hedef listede görünmesi."""
from decimal import Decimal, InvalidOperation
from uuid import UUID

from django.utils.translation import gettext as _

from apps.banking.models import BankAccount
from apps.products.models import Products
from apps.stock_management.models import StockSnapshot

ZERO = Decimal('0')


def _dec(value):
    try:
        number = Decimal(str(value or 0))
    except InvalidOperation:
        return ZERO
    return number if number.is_finite() and number > 0 else ZERO


def _uuid(value):
    try:
        return UUID(str(value))
    except ValueError:
        return None


def _cash(store, currency):
    from apps.process.wholesale_engine import account_balance
    """Şubenin o para birimindeki kasa toplamı; yoldaki parayı tutan transit hesap sayılmaz."""
    accounts = BankAccount.objects.filter(
        store=store, is_active=True, is_deleted=False, is_inter_branch_transit_account=False,
        currency=currency)
    return sum((Decimal(account_balance(account, currency) or 0) for account in accounts), ZERO)


def _stock(store, product, field):
    if product is None:
        return ZERO
    snap = StockSnapshot.objects.filter(store=store, product=product).first()
    return Decimal(getattr(snap, field) or 0) if snap else ZERO


def _row(label, unit, source_now, target_now, amount):
    return {
        'label': label, 'unit': unit, 'amount': str(amount),
        'source_now': str(source_now), 'source_after': str(source_now - amount),
        'target_now': str(target_now), 'target_after': str(target_now + amount),
        'short': source_now < amount,
    }


def build(source, target, items):
    from apps.store_transfers.services import match_destination_product
    cash, goods = {}, {}
    for item in items:
        if str(item.get('item_type') or 'CASH').upper() == 'CASH':
            currency = str(item.get('currency') or '').upper()
            if currency in ('EUR', 'USD', 'TRY', 'GBP', 'HS'):
                cash[currency] = cash.get(currency, ZERO) + _dec(item.get('amount'))
        elif key := _uuid(item.get('product_id')):
            gram, pieces = goods.get(key, (ZERO, ZERO))
            goods[key] = (gram + _dec(item.get('quantity_gram')), pieces + _dec(item.get('quantity_pieces')))

    rows = [_row(_('Has') if currency == 'HS' else currency, 'gr' if currency == 'HS' else currency,
                 _cash(source, currency), _cash(target, currency), amount)
            for currency, amount in cash.items() if amount]
    # Yalnız kaynak şubenin ürünleri: başka mağazanın ürün adı ve stoğu sızmaz.
    for product in Products.objects.filter(pk__in=goods, store=source, is_deleted=False).order_by('name'):
        twin = match_destination_product(product, target)
        for amount, field, unit in zip(goods[product.pk], ('stock_gram', 'stock_pieces'), ('gr', _('adet'))):
            if amount:
                rows.append(_row(product.name or '-', unit, _stock(source, product, field),
                                 _stock(target, twin, field), amount))
    return rows


def ensure_list_row(source_product, source_store, product, store, user=None):
    """Barkodsuz ürünler ekranı Scraps, bilezik ekranı Bracelets satırından kurulur; stoktan değil.

    Kaynak şubede hangi listedeyse hedefte de o listede görünür. Silinmiş satır yeni mal gelince açılır.
    """
    from apps.bracelets.models import Bracelets
    from apps.scraps.models import Scraps
    for model in (Bracelets, Scraps):
        if not model.objects.filter(product=source_product, store=source_store).exists():
            continue
        rows = model.objects.filter(product=product, store=store)
        if rows.filter(is_deleted=False).exists():
            return
        row = rows.order_by('-created_on').first()
        if row is None:
            model.objects.create(product=product, store=store, created_by=user)
        else:
            row.is_deleted, row.is_active = False, True
            row.save(update_fields=['is_deleted', 'is_active'])
        return
