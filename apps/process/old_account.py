"""Perakendede eski hesabı kapatma: sepet ile müşterinin önceki bakiyesi tek ödemede birleşir.

İşaret her yerde aynıdır: + müşteri borçlu, − müşteri alacaklı. Kapanacak toplam ``sepet + eski bakiye``;
ödenmeyen kısmı müşterinin hesabında kalır. Yeni tablo yoktur, fişin kendi cari satırları yazılır.
Eski bakiyenin kapanan kısmı kendi yazıldığı has oranıyla düşülür; günün kuru kullanılsaydı tam ödemede
hesapta gram artığı kalırdı. Eski bakiyeyi aşan kısım günün satış kuruyla yazılır.
"""
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.utils.translation import gettext as _

ZERO = Decimal('0')
CENT = Decimal('0.01')
GRAM = Decimal('0.001')
#: Cari satırının açıklaması bununla başlar; Gün Sonu bu fişin ödeme farkını buradan tanır.
MARK = 'Eski hesap bu fişte kapatıldı'


def balance(customer):
    """(euro, has) ya da kapatılacak bir şey yoksa None."""
    eur, has = Decimal(customer.balance_eur), Decimal(customer.balance_hs)
    if not eur or not has or (eur > 0) != (has > 0):
        return None
    return eur, has


def check_lines(lines, custody):
    """Sipariş, emanet ve dövizin kendi ödeme akışı vardır; eski hesap onlarla karıştırılmaz."""
    if custody or any(line.transaction_type not in ('SALE', 'PURCHASE', 'RETURN') for line in lines):
        raise ValidationError(_('Sipariş ya da emanet içeren sepette eski hesap kapatılamaz.'))
    if any(line.product and line.product.is_currency for line in lines):
        raise ValidationError(_('Döviz içeren sepette eski hesap kapatılamaz.'))


def changes(old, basket, paid, sale_rate):
    """Hesaba yazılacak satırlar: [(işaretli euro, işaretli has, oran)].

    ``paid``: + müşteriden alınan, − müşteriye ödenen (kart komisyonu hariç).
    """
    old_eur, old_has = old
    total = basket + old_eur
    if paid and (paid > 0) != (total > 0):
        raise ValidationError(_('Ödemenin yönü kapanacak tutarla uyuşmuyor. Pencereyi kapatıp yeniden açın.'))
    if abs(paid) > abs(total) + CENT:
        raise ValidationError(_('Ödenen tutar, eski hesapla birlikte toplamdan büyük olamaz.'))
    if abs(total - paid) <= CENT:
        return [(-old_eur, -old_has, (old_eur / old_has).quantize(Decimal('0.000001')))]
    change, rows = basket - paid, []
    if change and (change > 0) != (old_eur > 0):
        closing = min(abs(change), abs(old_eur))
        has = abs(old_has) if closing == abs(old_eur) else (closing * old_has / old_eur).quantize(GRAM)
        sign = 1 if change > 0 else -1
        rows.append((sign * closing, sign * has, (old_eur / old_has).quantize(Decimal('0.000001'))))
        change -= sign * closing
    if change:
        if sale_rate <= 0:
            raise ValidationError(_('Has altın kuru okunamadı; işlem kaydedilmedi.'))
        rows.append((change, (change / sale_rate).quantize(GRAM), sale_rate))
    return rows
