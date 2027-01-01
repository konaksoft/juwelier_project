"""E-fatura XML'i: EN 16931, UN/CEFACT CII söz dizimi (ZUGFeRD ve XRechnung aynı yapıyı kullanır)."""
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.utils.translation import gettext as _
from lxml import etree

from apps.invoices.models import Invoice, TaxTreatment, money

NS = {
    'rsm': 'urn:un:unece:uncefact:data:standard:CrossIndustryInvoice:100',
    'ram': 'urn:un:unece:uncefact:data:standard:ReusableAggregateBusinessInformationEntity:100',
    'udt': 'urn:un:unece:uncefact:data:standard:UnqualifiedDataType:100',
    'qdt': 'urn:un:unece:uncefact:data:standard:QualifiedDataType:100',
}
ZUGFERD = 'urn:cen.eu:en16931:2017'
XRECHNUNG = 'urn:cen.eu:en16931:2017#compliant#urn:xeinkauf.de:kosit:xrechnung_3.0'
PROCESS_ID = 'urn:fdc:peppol.eu:2017:poacc:billing:01:1.0'
# Vergi muafiyeti kodları (VATEX); yatırım altını ve §19 için ayrı kod yok, metin yeterlidir
VATEX = {TaxTreatment.MARGIN: 'VATEX-EU-F', TaxTreatment.REVERSE_CHARGE: 'VATEX-EU-AE'}
TYPE_CODES = {Invoice.Kind.INVOICE: '380', Invoice.Kind.CANCELLATION: '384', Invoice.Kind.CORRECTION: '384'}


def _add(parent, path, text=None, **attributes):
    """'ram:A/ram:B' yolunu ekler; metin ve öznitelikler son düğüme yazılır."""
    node = parent
    for part in path.split('/'):
        prefix, name = part.split(':')
        node = etree.SubElement(node, f'{{{NS[prefix]}}}{name}')
    if text is not None:
        node.text = str(text)
    for key, value in attributes.items():
        node.set(key, value)
    return node


def _plain(value):
    text = f'{value:f}'
    return text.rstrip('0').rstrip('.') if '.' in text else text


def _date(parent, path, value, prefix='udt'):
    _add(parent, f'{path}/{prefix}:DateTimeString', value.strftime('%Y%m%d'), format='102')


def _address(party, postal_code, street, city, country):
    node = _add(party, 'ram:PostalTradeAddress')
    for name, value in (('PostcodeCode', postal_code), ('LineOne', street), ('CityName', city),
                        ('CountryID', country)):
        if value:
            _add(node, f'ram:{name}', value)


def _seller(agreement, seller):
    party = _add(agreement, 'ram:SellerTradeParty')
    _add(party, 'ram:Name', seller['legal_name'])
    if seller.get('contact_name') or seller.get('phone') or seller.get('email'):
        contact = _add(party, 'ram:DefinedTradeContact')
        if seller.get('contact_name'):
            _add(contact, 'ram:PersonName', seller['contact_name'])
        if seller.get('phone'):
            _add(contact, 'ram:TelephoneUniversalCommunication/ram:CompleteNumber', seller['phone'])
        if seller.get('email'):
            _add(contact, 'ram:EmailURIUniversalCommunication/ram:URIID', seller['email'])
    _address(party, seller['postal_code'], seller['street'], seller['city'], 'DE')
    if seller.get('email'):
        _add(party, 'ram:URIUniversalCommunication/ram:URIID', seller['email'], schemeID='EM')
    for key, scheme in (('tax_number', 'FC'), ('vat_id', 'VA')):
        if seller.get(key):
            _add(party, 'ram:SpecifiedTaxRegistration/ram:ID', seller[key], schemeID=scheme)


def _buyer(agreement, invoice):
    party = _add(agreement, 'ram:BuyerTradeParty')
    _add(party, 'ram:Name', invoice.buyer_name)
    _address(party, invoice.buyer_postal_code, invoice.buyer_street, invoice.buyer_city, invoice.buyer_country)
    if invoice.buyer_email:
        _add(party, 'ram:URIUniversalCommunication/ram:URIID', invoice.buyer_email, schemeID='EM')
    if invoice.buyer_vat_id:
        _add(party, 'ram:SpecifiedTaxRegistration/ram:ID', invoice.buyer_vat_id, schemeID='VA')


def _line(transaction, line):
    item = _add(transaction, 'ram:IncludedSupplyChainTradeLineItem')
    document = _add(item, 'ram:AssociatedDocumentLineDocument')
    _add(document, 'ram:LineID', line.position)
    if line.tax_note:
        _add(document, 'ram:IncludedNote/ram:Content', line.tax_note)
    _add(item, 'ram:SpecifiedTradeProduct/ram:Name', line.description)
    price = _add(item, 'ram:SpecifiedLineTradeAgreement/ram:NetPriceProductTradePrice')
    quantity, net = abs(line.quantity), abs(line.net)
    if money(line.net_unit_price * quantity) == net:
        _add(price, 'ram:ChargeAmount', _plain(line.net_unit_price))
    else:
        # Birim fiyat kuruşa tam bölünmüyorsa: "bu miktar için bu tutar"
        _add(price, 'ram:ChargeAmount', _plain(net))
        _add(price, 'ram:BasisQuantity', _plain(quantity), unitCode=line.unit)
    _add(item, 'ram:SpecifiedLineTradeDelivery/ram:BilledQuantity', _plain(line.quantity), unitCode=line.unit)
    settlement = _add(item, 'ram:SpecifiedLineTradeSettlement')
    tax = _add(settlement, 'ram:ApplicableTradeTax')
    _add(tax, 'ram:TypeCode', 'VAT')
    _add(tax, 'ram:CategoryCode', line.category)
    _add(tax, 'ram:RateApplicablePercent', _plain(line.vat_rate))
    _add(settlement, 'ram:SpecifiedTradeSettlementLineMonetarySummation/ram:LineTotalAmount', line.net)


def _payment_means(settlement, invoice):
    seller = invoice.seller
    means = _add(settlement, 'ram:SpecifiedTradeSettlementPaymentMeans')
    if invoice.payment_method == Invoice.PaymentMethod.TRANSFER and seller.get('iban'):
        _add(means, 'ram:TypeCode', '58')
        account = _add(means, 'ram:PayeePartyCreditorFinancialAccount')
        _add(account, 'ram:IBANID', seller['iban'].replace(' ', ''))
        _add(account, 'ram:AccountName', seller['legal_name'])
        if seller.get('bic'):
            _add(means, 'ram:PayeeSpecifiedCreditorFinancialInstitution/ram:BICID', seller['bic'])
    elif invoice.payment_method == Invoice.PaymentMethod.CASH:
        _add(means, 'ram:TypeCode', '10')
    else:
        # 1 = "tanımlı değil": kart ve IBAN'sız havalede ek zorunlu alan istemez
        _add(means, 'ram:TypeCode', '1')
        _add(means, 'ram:Information', 'Kartenzahlung' if invoice.payment_method == 'CARD' else 'Überweisung')


def build_xml(invoice, profile=ZUGFERD):
    root = etree.Element(f'{{{NS["rsm"]}}}CrossIndustryInvoice', nsmap=NS)
    context = _add(root, 'rsm:ExchangedDocumentContext')
    if profile == XRECHNUNG:
        _add(context, 'ram:BusinessProcessSpecifiedDocumentContextParameter/ram:ID', PROCESS_ID)
    _add(context, 'ram:GuidelineSpecifiedDocumentContextParameter/ram:ID', profile)

    document = _add(root, 'rsm:ExchangedDocument')
    _add(document, 'ram:ID', invoice.number)
    _add(document, 'ram:TypeCode', TYPE_CODES[invoice.kind])
    _date(document, 'ram:IssueDateTime', invoice.issue_date)
    for text in (invoice.note, invoice.seller.get('register_info')):
        if text:
            _add(document, 'ram:IncludedNote/ram:Content', text)

    transaction = _add(root, 'rsm:SupplyChainTradeTransaction')
    for line in invoice.lines.all():
        _line(transaction, line)

    agreement = _add(transaction, 'ram:ApplicableHeaderTradeAgreement')
    reference = invoice.buyer_reference or ('-' if profile == XRECHNUNG else '')
    if reference:
        _add(agreement, 'ram:BuyerReference', reference)
    _seller(agreement, invoice.seller)
    _buyer(agreement, invoice)
    delivery = _add(transaction, 'ram:ApplicableHeaderTradeDelivery')
    _date(delivery, 'ram:ActualDeliverySupplyChainEvent/ram:OccurrenceDateTime', invoice.delivery_date)

    settlement = _add(transaction, 'ram:ApplicableHeaderTradeSettlement')
    _add(settlement, 'ram:PaymentReference', invoice.number)
    _add(settlement, 'ram:InvoiceCurrencyCode', 'EUR')
    _payment_means(settlement, invoice)
    for group in invoice.tax_breakdown():
        tax = _add(settlement, 'ram:ApplicableTradeTax')
        _add(tax, 'ram:CalculatedAmount', group['vat'])
        _add(tax, 'ram:TypeCode', 'VAT')
        if group['notes']:
            _add(tax, 'ram:ExemptionReason', '; '.join(group['notes']))
        _add(tax, 'ram:BasisAmount', group['net'])
        _add(tax, 'ram:CategoryCode', group['category'])
        if len(group['treatments']) == 1 and group['treatments'][0] in VATEX:
            _add(tax, 'ram:ExemptionReasonCode', VATEX[group['treatments'][0]])
        _add(tax, 'ram:RateApplicablePercent', _plain(group['rate']))
    if invoice.due_date:
        terms = _add(settlement, 'ram:SpecifiedTradePaymentTerms')
        _date(terms, 'ram:DueDateDateTime', invoice.due_date)
    totals = _add(settlement, 'ram:SpecifiedTradeSettlementHeaderMonetarySummation')
    _add(totals, 'ram:LineTotalAmount', invoice.total_net)
    _add(totals, 'ram:TaxBasisTotalAmount', invoice.total_net)
    _add(totals, 'ram:TaxTotalAmount', invoice.total_vat, currencyID='EUR')
    if invoice.rounding:
        _add(totals, 'ram:RoundingAmount', invoice.rounding)
    _add(totals, 'ram:GrandTotalAmount', invoice.total_net + invoice.total_vat)
    if invoice.paid_amount:
        _add(totals, 'ram:TotalPrepaidAmount', invoice.paid_amount)
    _add(totals, 'ram:DuePayableAmount', invoice.open_amount)
    if invoice.reference:
        reference = _add(settlement, 'ram:InvoiceReferencedDocument')
        _add(reference, 'ram:IssuerAssignedID', invoice.reference.number)
        _date(reference, 'ram:FormattedIssueDateTime', invoice.reference.issue_date, prefix='qdt')
    return etree.tostring(root, xml_declaration=True, encoding='UTF-8', pretty_print=True).decode('utf-8')


def build_xrechnung(invoice):
    """XRechnung, EN 16931'e ek olarak iletişim ve elektronik adres ister; eksikse nedenini söyler."""
    errors = []
    if not all(invoice.seller.get(k) for k in ('contact_name', 'phone', 'email')):
        errors.append(_(
            'XRechnung için fatura ayarlarında iletişim kişisi, telefon ve e-posta olmalıdır; kesilmiş faturaya eklenemez.'))
    if not all([invoice.buyer_name, invoice.buyer_postal_code, invoice.buyer_city, invoice.buyer_email]):
        errors.append(_('XRechnung için alıcının adı, posta kodu, şehri ve e-postası olmalıdır.'))
    if errors:
        raise ValidationError(errors)
    return build_xml(invoice, XRECHNUNG)
