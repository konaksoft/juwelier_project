"""Alman faturası: KDV türleri, numara, değişmezlik, iptal, e-fatura dosyası ve mağaza izolasyonu."""
import io
from decimal import Decimal as D

from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone
from lxml import etree
from pypdf import PdfReader

from apps.backups.services import BackupService
from apps.customers.models import Customers
from apps.invoices import services
from apps.invoices.einvoice import NS
from apps.invoices.models import Invoice, InvoiceCounter, InvoiceLine, InvoiceSettings, TaxTreatment
from apps.process.models import Payment, Process
from apps.products.models import Products
from apps.stores.models import Stores
from apps.stores.testing import TwoStoreTestCase

BUYER = {'buyer_name': 'Erika Muster', 'buyer_street': 'Weg 1', 'buyer_postal_code': '50667', 'buyer_city': 'Köln'}


class InvoiceTests(TwoStoreTestCase):
    permission_codes = ('PROCESS_GET_ALL',)

    def setUp(self):
        super().setUp()
        for store in (self.store_a, self.store_b):
            self.configure(store)
        self.year = timezone.localdate().year

    def configure(self, store, **extra):
        values = {'legal_name': 'Juwelier Test GmbH', 'street': 'Hauptstr. 5', 'postal_code': '10115',
                  'city': 'Berlin', 'tax_number': '12/345/67890', 'vat_id': 'DE123456789', 'contact_name': 'A. Test',
                  'phone': '+49 30 123456', 'email': 'info@test.local', 'iban': 'DE89370400440532013000', **extra}
        return InvoiceSettings.objects.update_or_create(store=store, defaults=values)[0]

    def sale(self, amount='1190', vat='190', no='P1', store=None, **extra):
        store = store or self.store_a
        product = Products.objects.create(name='Goldring 585', store=store, is_gram_bullion=False)
        return Process.objects.create(**{
            'process_no': no, 'store': store, 'product': product, 'transaction_type': 'SALE',
            'is_status': 'COMPLETED', 'piece': 1, 'amount': D(amount), 'vat_amount': D(vat), **extra})

    def draft(self, **extra):
        invoice = services.draft_from_sale(self.store_a, 'P1', self.user)
        Invoice.objects.filter(pk=invoice.pk).update(**{**BUYER, **extra})
        invoice.refresh_from_db()
        return invoice

    def free(self, lines, **extra):
        invoice = Invoice.objects.create(store=self.store_a, delivery_date=timezone.localdate(), **{**BUYER, **extra})
        for n, (qty, price, treatment) in enumerate(lines, 1):
            line = InvoiceLine(invoice=invoice, position=n, description='X', quantity=D(qty), unit_price=D(price),
                               tax_treatment=treatment)
            line.calculate()
            line.save()
        invoice.recalculate()
        invoice.save()
        return invoice

    def xml(self, invoice, path):
        return [n.text for n in etree.fromstring(invoice.xml.encode()).iterfind(f'.//{path}', NS)]

    def test_exempt_coin_is_suggested_as_investment_gold(self):
        row = self.sale(amount='500', vat='0')
        product = row.product
        for exempt, mileage, vat, expected in (
                (True, '916.6', '0', 'INVESTMENT_GOLD'), (False, '916.6', '0', 'STANDARD'),
                (True, '585', '0', 'STANDARD'), (True, '916.6', '80', 'STANDARD')):
            with self.subTest(exempt=exempt, mileage=mileage, vat=vat):
                product.is_vat_exempt, product.product_mileage, row.vat_amount = exempt, D(mileage), D(vat)
                self.assertEqual(services.suggest_treatment(row, False), expected)

    def test_sale_becomes_invoice_with_the_charged_amount(self):
        row = self.sale()
        Payment.objects.create(process_no='P1', payment_type='CREDIT_CARD', amount=D('1190'))
        invoice = services.issue(self.draft().pk, self.store_a)
        self.assertEqual((invoice.total_net, invoice.total_vat, invoice.rounding, invoice.total),
                         (D('1000'), D('190'), D('0'), D('1190')))
        self.assertEqual((invoice.number, invoice.paid_amount, invoice.payment_method),
                         (f'RE-{self.year}-00001', D('1190'), 'CARD'))
        row.refresh_from_db()
        self.assertEqual(row.invoice_no, invoice.number)
        self.assertEqual(services.draft_from_sale(self.store_a, 'P1', self.user).pk, invoice.pk)

    def test_total_always_equals_what_the_customer_paid(self):
        for cents in range(1, 400, 7):
            amounts = [D(cents) / 100, D(cents * 3 + 1) / 100]
            invoice = self.free([(1, a, TaxTreatment.STANDARD) for a in amounts])
            with self.subTest(amounts=amounts):
                self.assertEqual(invoice.total, sum(amounts))
                self.assertEqual(invoice.total_vat, services.money(invoice.total_net * D('0.19')))
                self.assertLessEqual(abs(invoice.rounding), D('0.02'))

    def test_tax_treatments(self):
        cases = {TaxTreatment.MARGIN: ('E', 'Gebrauchtgegenstände/Sonderregelung'),
                 TaxTreatment.INVESTMENT_GOLD: ('E', '§ 25c UStG'),
                 TaxTreatment.REVERSE_CHARGE: ('AE', 'Steuerschuldnerschaft des Leistungsempfängers')}
        for treatment, (category, text) in cases.items():
            with self.subTest(treatment=treatment):
                invoice = services.issue(self.free([(2, 500, treatment)], buyer_is_business=True,
                                                   buyer_vat_id='DE999999999').pk, self.store_a)
                self.assertEqual((invoice.total, invoice.total_vat), (D('1000'), D('0')))
                self.assertEqual(set(self.xml(invoice, 'ram:CategoryCode')), {category})
                self.assertIn(text, self.xml(invoice, 'ram:ExemptionReason')[0])
                page = ' '.join(PdfReader(io.BytesIO(bytes(invoice.pdf))).pages[0].extract_text().split())
                self.assertIn(text, page)
                self.assertNotIn('zzgl.', page)

    def test_missing_data_blocks_issue(self):
        invoice = self.free([(1, 1000, TaxTreatment.REVERSE_CHARGE)], buyer_street='')
        with self.assertRaises(ValidationError) as caught:
            services.issue(invoice.pk, self.store_a)
        self.assertEqual(len(caught.exception.messages), 2)
        self.assertFalse(InvoiceCounter.objects.exists())
        small = self.free([(1, 250, TaxTreatment.STANDARD)], buyer_name='', buyer_street='')
        self.assertEqual(services.issue(small.pk, self.store_a).xml, '')
        self.configure(self.store_a, small_business=True)
        with self.assertRaises(ValidationError):
            services.issue(self.free([(1, 10, TaxTreatment.STANDARD)]).pk, self.store_a)
        exempt = services.issue(self.free([(1, 10, TaxTreatment.SMALL_BUSINESS)]).pk, self.store_a)
        self.assertEqual(exempt.total_vat, 0)

    def test_issued_invoice_is_locked_and_cancellation_mirrors_it(self):
        row = self.sale('100.03', '15.97')
        invoice = services.issue(self.draft().pk, self.store_a)
        invoice.note = 'x'
        for change in (invoice.save, invoice.delete, invoice.lines.first().save, invoice.lines.first().delete):
            with self.assertRaises(ValidationError):
                change()
        storno = services.cancel(invoice.pk, self.store_a, self.user)
        invoice = Invoice.objects.get(pk=invoice.pk)
        self.assertEqual((storno.total, storno.total_vat, storno.number),
                         (-invoice.total, -invoice.total_vat, f'RE-{self.year}-00002'))
        self.assertEqual(self.xml(storno, 'ram:IssuerAssignedID'), [invoice.number])
        self.assertTrue(all(D(v) >= 0 for v in self.xml(storno, 'ram:ChargeAmount')))
        self.assertEqual(invoice.status, 'CANCELLED')
        row.refresh_from_db()
        self.assertIsNone(row.invoice_no)
        with self.assertRaises(ValidationError):
            services.cancel(invoice.pk, self.store_a, self.user)
        self.assertNotEqual(services.draft_from_sale(self.store_a, 'P1', self.user).pk, invoice.pk)

    def test_changed_sale_blocks_the_draft(self):
        row = self.sale()
        invoice = self.draft()
        Process.objects.filter(pk=row.pk).update(is_status='CANCELED')
        with self.assertRaises(ValidationError):
            services.issue(invoice.pk, self.store_a)

    def test_branches_of_one_company_never_share_a_number(self):
        branch = Stores.objects.create(store_id='99', company=self.store_a.company, title='Şube')
        self.assertEqual(services.get_settings(branch).number_prefix, 'RE2')
        self.assertTrue(services.prefix_in_use(branch, 're'))
        self.assertFalse(services.prefix_in_use(self.store_b, 'RE'))

    def test_xml_totals_and_embedded_file(self):
        invoice = services.issue(self.free([(3, '33.35', TaxTreatment.STANDARD), ('2.5', '71.11', TaxTreatment.MARGIN)],
                                           payment_method='TRANSFER').pk, self.store_a)
        one = lambda path: D(self.xml(invoice, path)[0])
        lines = [D(v) for v in self.xml(invoice, 'ram:SpecifiedTradeSettlementLineMonetarySummation/ram:LineTotalAmount')]
        header = 'ram:SpecifiedTradeSettlementHeaderMonetarySummation/ram:'
        self.assertEqual(one(header + 'LineTotalAmount'), sum(lines))
        self.assertEqual(one(header + 'GrandTotalAmount'), one(header + 'TaxBasisTotalAmount') + one(header + 'TaxTotalAmount'))
        self.assertEqual(one(header + 'DuePayableAmount'), one(header + 'GrandTotalAmount') + invoice.rounding)
        reader = PdfReader(io.BytesIO(bytes(invoice.pdf)))
        self.assertEqual(reader.attachments['factur-x.xml'][0].decode(), invoice.xml)
        fonts = [f.get_object() for f in reader.pages[0]['/Resources']['/Font'].values()]
        self.assertTrue(fonts and all('/FontFile2' in f['/FontDescriptor'] for f in fonts))
        self.assertIn('<fx:ConformanceLevel>EN 16931', reader.trailer['/Root']['/Metadata'].get_data().decode())

    def test_cancellation_has_no_negative_zero_tax(self):
        invoice = services.issue(self.free([(1, '450', TaxTreatment.MARGIN)]).pk, self.store_a)
        storno = services.cancel(invoice.pk, self.store_a, self.user)
        self.assertEqual(self.xml(storno, 'ram:ApplicableTradeTax/ram:CalculatedAmount'), ['0.00'])

    def test_screens(self):
        self.sale()
        for name in ('index', 'new', 'settings'):
            self.assertEqual(self.client.get(reverse(f'invoices:{name}')).status_code, 200, name)
        response = self.client.post(reverse('invoices:from-sale'), {'process_no': 'P1'})
        invoice = Invoice.objects.get()
        url = reverse('invoices:detail', args=[invoice.pk])
        self.assertRedirects(response, url)
        line = invoice.lines.get()
        data = {**BUYER, 'buyer_country': 'DE', 'buyer_email': 'e@test.local', 'buyer_is_business': 'on',
                'delivery_date': '2026-12-01', 'payment_method': 'CASH', 'paid_amount': '1190,00',
                f'description_{line.pk}': 'Ring', f'treatment_{line.pk}': 'STANDARD', 'issue': '1'}
        self.assertRedirects(self.client.post(url, data), url)
        invoice.refresh_from_db()
        self.assertEqual((invoice.status, invoice.lines.get().description), ('ISSUED', 'Ring'))
        self.assertEqual(self.client.get(reverse('invoices:pdf', args=[invoice.pk])).content[:5], b'%PDF-')
        xrechnung = self.client.get(reverse('invoices:xrechnung', args=[invoice.pk]))
        self.assertIn(b'xrechnung_3.0', xrechnung.content)
        self.assertContains(self.client.get(url), 'disabled')
        self.client.post(reverse('invoices:cancel', args=[invoice.pk]))
        self.assertEqual(Invoice.objects.filter(kind='CANCELLATION').count(), 1)
        self.assertEqual(self.client.get(reverse('process:detail', args=['P1'])).status_code, 200)

    def test_free_invoice_form(self):
        self.client.post(reverse('invoices:new'))
        invoice = Invoice.objects.get()
        data = {'buyer_country': 'DE', 'delivery_date': '2026-12-01', 'payment_method': 'CASH', 'paid_amount': '0',
                'prices_include_vat': '0', 'description': ['Gravur', ''], 'quantity': ['2', '1'],
                'unit': ['C62', 'C62'], 'unit_price': ['50,00', ''], 'treatment': ['STANDARD', 'STANDARD']}
        self.client.post(reverse('invoices:detail', args=[invoice.pk]), data)
        invoice.refresh_from_db()
        self.assertEqual((invoice.lines.count(), invoice.total_net, invoice.total), (1, D('100'), D('119')))
        self.client.post(reverse('invoices:detail', args=[invoice.pk]), {**data, 'unit_price': ['NaN', '']})
        invoice.refresh_from_db()
        self.assertEqual(invoice.total, D('119'))

    def test_other_store_and_missing_menu_are_refused(self):
        self.sale(store=self.store_b, no='B1')
        foreign = services.draft_from_sale(self.store_b, 'B1', self.admin)
        for name in ('detail', 'pdf', 'xrechnung'):
            self.assertEqual(self.client.get(reverse(f'invoices:{name}', args=[foreign.pk])).status_code, 404, name)
        for name in ('detail', 'issue', 'cancel', 'delete'):
            if name != 'detail':
                self.assertEqual(self.client.post(reverse(f'invoices:{name}', args=[foreign.pk])).status_code, 404, name)
        self.client.post(reverse('invoices:from-sale'), {'process_no': 'B1'})
        self.assertFalse(Invoice.objects.filter(store=self.store_a).exists())
        self.user.role.role_details.all().delete() if hasattr(self.user.role, 'role_details') \
            else self.user.role.roledetail_set.all().delete()
        self.assertEqual(self.client.get(reverse('invoices:index')).status_code, 403)

    def test_backup_round_trip_and_later_invoice_protection(self):
        customer = Customers.objects.create(first_name='A', last_name='B')
        customer.store.add(self.store_a)
        self.sale(customer=customer)
        invoice = services.issue(self.draft().pk, self.store_a)
        services.cancel(invoice.pk, self.store_a, self.user)
        service = BackupService(self.store_a.company_id)
        backup = service.create_backup_zip()
        ok, message = service.restore_backup(backup.pk, self.admin)
        self.assertTrue(ok, message)
        restored = Invoice.objects.get(pk=invoice.pk)
        self.assertEqual((bytes(restored.pdf), restored.lines.count()), (bytes(invoice.pdf), 1))
        later = services.issue(self.free([(1, 10, TaxTreatment.STANDARD)]).pk, self.store_a)
        self.assertEqual(later.number, f'RE-{self.year}-00003')
        ok, _ = service.restore_backup(backup.pk, self.admin)
        self.assertFalse(ok)
        self.assertTrue(Invoice.objects.filter(pk=later.pk).exists())
