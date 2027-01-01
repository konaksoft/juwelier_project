"""Müşteriye Göster: mağazanın banka bilgisi ve ödeme için GiroCode.

GiroCode, Avrupa Ödeme Konseyi'nin EPC069-12 kare kodudur; müşterinin banka uygulaması okuyunca alıcı, IBAN,
tutar ve açıklama havale formuna dolar. Program ödemeyi görmez; para geldiğinde tahsilat ayrıca işlenir.
"""
from decimal import Decimal, InvalidOperation

import qrcode
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST
from qrcode.image.svg import SvgPathImage

from apps.banking.models import BankAccount
from apps.invoices.services import get_settings, valid_iban
from apps.roles.decorators import MENU_CUSTOMERS, MENU_RETAIL, menu_required

MAX_AMOUNT = Decimal('999999999.99')
NAME_LENGTH, NOTE_LENGTH = 70, 140


def one_line(text, length):
    return ' '.join(str(text or '').split())[:length]


def giro_code(name, iban, bic='', amount=None, note=''):
    """EPC069-12 metni; satır sırası standartta sabittir."""
    lines = ['BCD', '002', '1', 'SCT', bic, one_line(name, NAME_LENGTH), iban, f'EUR{amount:.2f}' if amount else '', '', '',
             one_line(note, NOTE_LENGTH)]
    return '\n'.join(lines).rstrip('\n')


def qr_svg(text):
    code = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, border=2)
    code.add_data(text.encode('utf-8'))
    code.make(fit=True)
    return code.make_image(image_factory=SvgPathImage).to_string(encoding='unicode')


def bank_details(store):
    """Fatura ayarındaki hesap ve mağazanın IBAN girilmiş avro hesapları; aynı IBAN bir kez."""
    config = get_settings(store)
    holder, found = config.legal_name or store.title or '', {}
    if config.iban:
        found[config.iban] = {'bank': config.bank_name, 'bic': config.bic}
    accounts = (BankAccount.objects.filter(store=store, account_type='BANK', currency='EUR', is_active=True, is_deleted=False,
                                           is_inter_branch_transit_account=False)
                .exclude(iban__isnull=True).exclude(iban='').order_by('name'))
    for account in accounts:
        iban = account.iban.replace(' ', '').upper()
        found.setdefault(iban, {'bank': account.bank_name or account.name, 'bic': ''})
    return [{'holder': holder, 'iban': iban, **row} for iban, row in found.items() if valid_iban(iban)]


def read_amount(raw):
    raw = str(raw or '').strip()
    if not raw:
        return None
    try:
        amount = Decimal(raw)
    except InvalidOperation:
        amount = Decimal('NaN')
    if not amount.is_finite() or not Decimal('0.01') <= amount <= MAX_AMOUNT:
        raise ValueError(_('Geçerli bir tutar girin.'))
    return amount.quantize(Decimal('0.01'))


@login_required(login_url='login')
@menu_required(MENU_CUSTOMERS, MENU_RETAIL)
@require_POST
def share(request):
    store = request.user.store
    if store is None:
        return JsonResponse({'msg': _('Kullanıcıya bağlı mağaza bulunamadı.')}, status=400)
    try:
        amount = read_amount(request.POST.get('amount'))
    except ValueError as problem:
        return JsonResponse({'msg': str(problem)}, status=400)
    note = one_line(request.POST.get('note'), NOTE_LENGTH)
    return JsonResponse({'accounts': [
        {**row, 'iban_text': ' '.join(row['iban'][i:i + 4] for i in range(0, len(row['iban']), 4)),
         'qr': qr_svg(giro_code(row['holder'], row['iban'], row['bic'], amount, note))} for row in bank_details(store)]})
