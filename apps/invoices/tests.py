"""Alman faturası: KDV türleri, numara, değişmezlik, iptal, e-fatura dosyası ve mağaza izolasyonu."""
import io
import zipfile
from datetime import timedelta
from decimal import Decimal as D

from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from lxml import etree
from openpyxl import load_workbook
from PIL import Image
from pypdf import PdfReader

from apps.accounts.models import UserStoreAccess
from apps.backups.services import BackupService
from apps.customers.models import Customers
from apps.invoices import services
from apps.invoices.einvoice import NS
from apps.invoices.models import Invoice, InvoiceCounter, InvoiceLine, InvoiceSettings, TaxTreatment
from apps.process.models import Payment, Process
from apps.products.models import Products
from apps.roles.decorators import MENU_STORE
from apps.stores.models import Stores
from apps.stores.testing import TwoStoreTestCase

BUYER = {'buyer_name': 'Erika Muster', 'buyer_street': 'Weg 1', 'buyer_postal_code': '50667', 'buyer_city': 'Köln'}


class InvoiceBase(TwoStoreTestCase):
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


class InvoiceTests(InvoiceBase):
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

    def test_overview_counts_only_valid_invoices(self):
        paid, open_one, wrong = (self.free([(1, n, 'STANDARD')], buyer_name=f'Kunde {n}') for n in (100, 200, 400))
        Invoice.objects.filter(pk=paid.pk).update(paid_amount=D('100'))
        for invoice in (paid, open_one, wrong):
            services.issue(invoice.pk, self.store_a)
        services.cancel(wrong.pk, self.store_a, self.user)
        Invoice.objects.filter(pk=open_one.pk).update(due_date=timezone.localdate() - timedelta(days=1))
        url = reverse('invoices:overview')
        page = self.client.get(url).context
        self.assertEqual((page['sums']['total'], page['sums']['count']), (D('300'), 2))
        self.assertEqual((page['open_total'], page['late_total'], page['open_count']), (D('200'), D('200'), 1))
        self.assertEqual((len(page['bars']), page['bars'][-1]['total']), (30, D('300')))
        self.assertIn(len(self.client.get(url, {'days': '365'}).context['bars']), (12, 13))
        for bad in ({'from': 'x', 'to': 'y'}, {'from': '2026-05-02', 'to': '2026-05-01'}, {'store': 'x'}):
            self.assertContains(self.client.get(url, bad), 'alert-warning')
        self.assertEqual(self.client.get(url, {'store': self.store_b.pk}).context['sums']['total'], 0)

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

    # ── Liste ekranı ──

    def data(self, **params):
        return self.client.get(reverse('invoices:data'), params).json()

    def act(self, name, *invoices):
        return self.client.post(reverse('invoices:action', args=[name]), {'ids': [i.pk for i in invoices]}).json()

    def test_list_filters_sorts_and_counts(self):
        gold = self.free([('1', '100', 'INVESTMENT_GOLD')], buyer_name='Anna Klein')
        firm = self.free([('1', '200', 'STANDARD')], buyer_name='Weber GmbH', buyer_is_business=True,
                         buyer_vat_id='DE111', payment_method='CARD')
        old = self.free([('1', '50', 'STANDARD')], buyer_name='<b>Alt</b>')
        Invoice.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(days=60))
        services.issue(gold.pk, self.store_a)
        services.cancel(gold.pk, self.store_a, self.user)
        result = self.data(tab='draft')
        self.assertEqual((result['count'], result['summary']['tabs']), (2, {'draft': 2, 'issued': 2}))
        self.assertEqual((result['summary']['total'], result['summary']['cancelled']), (4, 1))
        self.assertIn('250,00', result['summary']['amount'])
        self.assertIn('&lt;b&gt;Alt', result['rows'])
        for params, expected in (
                ({'tab': 'draft', 'buyer': 'business'}, 1), ({'tab': 'draft', 'payment': 'CARD'}, 1),
                ({'tab': 'draft', 'q': 'de111'}, 1), ({'tab': 'draft', 'date': 'today'}, 1),
                ({'tab': 'draft', 'date': 'custom', 'to': str(timezone.localdate() - timedelta(days=30))}, 1),
                ({'tab': 'issued', 'kind': 'CANCELLATION'}, 1), ({'tab': 'issued', 'status': 'CANCELLED'}, 1),
                ({'tab': 'issued', 'q': gold.buyer_name}, 2), ({'tab': 'draft', 'store': str(self.store_b.pk)}, 0)):
            with self.subTest(params):
                self.assertEqual(self.data(**params)['count'], expected)
        rows = self.data(tab='draft', sort='-total')['rows']
        self.assertLess(rows.index(str(firm.pk)), rows.index(str(old.pk)))
        for params in ({'sort': 'pdf'}, {'tab': 'x'}, {'store': 'x'}, {'status': 'x'}, {'date': 'x'},
                       {'date': 'custom', 'from': '2026-13-40'},
                       {'date': 'custom', 'from': '2026-02-02', 'to': '2026-01-01'}):
            with self.subTest(params):
                self.assertEqual(self.client.get(reverse('invoices:data'), params).status_code, 400)

    def test_list_pages_on_the_server_without_extra_queries(self):
        for _n in range(3):
            self.free([('1', '10', 'STANDARD')])
        self.data()
        with CaptureQueriesContext(connection) as few:
            self.data()
        for _n in range(9):
            self.free([('1', '10', 'STANDARD')])
        with CaptureQueriesContext(connection) as many:
            result = self.data(size='10', page='1')
        self.assertEqual((result['count'], result['pages'], result['rows'].count('<tr')), (12, 2, 10))
        self.assertLessEqual(len(many), len(few))
        self.assertEqual(self.data(size='10', page='99')['page'], 2)

    def test_bulk_issue_reports_each_invoice(self):
        good, second = self.free([('1', '10', 'STANDARD')]), self.free([('1', '20', 'STANDARD')])
        empty = self.free([])
        result = self.act('issue', second, empty, good)
        self.assertEqual((len(result['done']), len(result['failed'])), (2, 1))
        good.refresh_from_db(), second.refresh_from_db(), empty.refresh_from_db()
        self.assertEqual((good.number, second.number, empty.status),
                         (f'RE-{self.year}-00001', f'RE-{self.year}-00002', 'DRAFT'))
        result = self.act('delete', good, empty)
        self.assertEqual((len(result['done']), len(result['failed'])), (1, 1))
        self.assertTrue(Invoice.objects.filter(pk=good.pk).exists())
        self.assertFalse(self.act('cancel', good, second)['result'])
        self.assertTrue(self.act('cancel', good)['result'])
        self.assertFalse(self.act('issue')['result'])
        self.assertEqual(self.client.post(reverse('invoices:action', args=['x'])).status_code, 404)

    def test_cancel_from_list_needs_store_menu(self):
        invoice = self.free([('1', '10', 'STANDARD')])
        services.issue(invoice.pk, self.store_a)
        self.user.role.roledetail_set.filter(permission__code=MENU_STORE).delete()
        self.assertFalse(self.act('cancel', invoice)['result'])
        self.assertFalse(Invoice.objects.filter(kind='CANCELLATION').exists())

    def test_bulk_pdf_keeps_the_original_files(self):
        issued, draft = self.free([('1', '10', 'STANDARD')]), self.free([('1', '20', 'STANDARD')])
        services.issue(issued.pk, self.store_a)
        issued.refresh_from_db()
        url, ids = reverse('invoices:bulk-pdf'), [issued.pk, draft.pk]
        single = self.client.post(url, {'ids': [issued.pk], 'mode': 'download'})
        self.assertEqual(single.content, bytes(issued.pdf))
        archive = zipfile.ZipFile(io.BytesIO(self.client.post(url, {'ids': ids, 'mode': 'download'}).content))
        self.assertEqual(archive.read(f'{issued.number}.pdf'), bytes(issued.pdf))
        self.assertEqual(len(archive.namelist()), 2)
        printed = PdfReader(io.BytesIO(self.client.post(url, {'ids': ids, 'mode': 'print'}).content))
        self.assertEqual(len(printed.pages), 2)

    def test_correction_returns_part_of_an_issued_invoice(self):
        invoice = services.issue(self.free([(3, '33.35', 'STANDARD'), (1, '500', 'MARGIN')], paid_amount=D('100')).pk,
                                 self.store_a)
        url = reverse('invoices:correct', args=[invoice.pk])
        page = reverse('invoices:detail', args=[invoice.pk])
        menu = self.user.role.roledetail_set.filter(permission__code=MENU_STORE)
        menu.update(status=False)
        self.assertNotContains(self.client.get(page), 'invReturnModal')
        self.client.post(url, {'quantity_1': '1', 'reason': 'Rückgabe'})
        self.assertFalse(invoice.corrections.exists())  # mağaza yönetimi yetkisi yok
        menu.update(status=True)
        self.assertContains(self.client.get(page), 'invReturnModal')
        for data in ({'quantity_1': '4', 'reason': 'x'}, {'quantity_1': '-1', 'reason': 'x'}, {'reason': 'x'},
                     {'quantity_1': '1', 'reason': ' '}):
            self.client.post(url, data)
        self.assertFalse(invoice.corrections.exists())
        self.client.post(url, {'quantity_1': '1', 'reason': 'Rückgabe'})
        first = invoice.corrections.get()
        self.assertEqual((first.total, first.note, first.number), (D('-33.35'), 'Rückgabe', f'RE-{self.year}-00002'))
        self.assertEqual(self.xml(first, 'ram:IssuerAssignedID'), [invoice.number])
        text = PdfReader(io.BytesIO(bytes(first.pdf))).pages[0].extract_text()
        self.assertIn('Rechnungskorrektur', text)
        self.assertIn(invoice.number, text)
        with self.assertRaises(ValidationError):
            services.cancel(invoice.pk, self.store_a, self.user)
        services.correct(invoice.pk, self.store_a, self.user, {1: D('2'), 2: D('1')}, 'Rest')
        with self.assertRaises(ValidationError):
            services.correct(invoice.pk, self.store_a, self.user, {1: D('1')}, 'x')
        invoice = Invoice.objects.get(pk=invoice.pk)
        self.assertEqual((invoice.status, invoice.open_amount), ('ISSUED', 0))
        self.assertEqual(sum(c.total for c in invoice.corrections.all()), -invoice.total)
        self.assertContains(self.client.get(page), first.number)
        self.assertEqual(self.client.get(reverse('invoices:index'), {'tab': 'issued'}).status_code, 200)

    def test_exports_follow_the_filter_and_net_off_cancellations(self):
        for name in ('Anna', 'Berta'):
            invoice = self.free([('2', '100', 'STANDARD')], buyer_name=name)
            services.issue(invoice.pk, self.store_a)
        services.cancel(invoice.pk, self.store_a, self.user)

        def sheet(what, **params):
            response = self.client.get(reverse('invoices:export', args=[what, 'xlsx']), {'tab': 'issued', **params})
            return [row for row in load_workbook(io.BytesIO(response.content)).worksheets[-1].values]
        rows = sheet('invoices', q='Anna')
        self.assertEqual((len(rows), rows[1][2]), (3, 'Anna'))
        self.assertEqual(sheet('invoices')[-1][-2], 200)
        products = sheet('products')
        self.assertEqual((products[1][0], products[1][1]), ('X', 2))
        self.assertEqual(len(sheet('lines')), 5)
        pdf = self.client.get(reverse('invoices:export', args=['invoices', 'pdf']), {'tab': 'issued'})
        self.assertEqual(pdf.content[:5], b'%PDF-')
        for args, params, status in ((['lines', 'xlsx'], {'tab': 'draft'}, 400), (['x', 'xlsx'], {}, 404),
                                     (['invoices', 'csv'], {}, 404)):
            self.assertEqual(self.client.get(reverse('invoices:export', args=args), params).status_code, status)

    def test_branch_is_view_only(self):
        self.sale(store=self.store_b, no='B1')
        foreign = services.draft_from_sale(self.store_b, 'B1', self.admin)
        url = reverse('invoices:detail', args=[foreign.pk])
        UserStoreAccess.objects.create(user=self.user, store=self.store_b, is_active=True)
        # Başka firmanın mağazası erişim kaydı olsa bile görünmez
        self.assertEqual((self.data()['count'], self.client.get(url).status_code), (0, 404))
        Stores.objects.filter(pk=self.store_b.pk).update(company=self.store_a.company)
        self.assertEqual(self.data()['count'], 1)
        self.assertContains(self.client.get(reverse('invoices:index')), 'data-filter="store"')
        self.assertNotContains(self.client.get(url), 'id="invForm"')
        self.assertEqual(self.client.get(reverse('invoices:pdf', args=[foreign.pk])).content[:5], b'%PDF-')
        for name in ('issue', 'delete', 'cancel'):
            self.assertFalse(self.act(name, foreign)['result'])
        self.assertEqual(self.client.post(url, {'payment_method': 'CASH'}).status_code, 404)
        foreign.refresh_from_db()
        self.assertEqual(foreign.status, 'DRAFT')

    # ── Hazırlama ekranı ──

    def form(self, **extra):
        return {**BUYER, 'buyer_country': 'DE', 'delivery_date': '2026-12-01', 'payment_method': 'TRANSFER',
                'paid_amount': '0', 'prices_include_vat': '1', 'description': ['Gravur'], 'quantity': ['1'],
                'unit': ['C62'], 'unit_price': ['119'], 'treatment': ['STANDARD'], **extra}

    def test_preview_saves_nothing(self):
        response = self.client.post(reverse('invoices:preview-new'), self.form())
        text = PdfReader(io.BytesIO(response.content)).pages[0].extract_text()
        self.assertIn('ENTWURF', text)
        self.assertIn('Gravur', text)
        self.assertFalse(Invoice.objects.exists())
        self.assertFalse(InvoiceCounter.objects.exists())
        invoice = self.free([('1', '10', 'STANDARD')])
        self.client.post(reverse('invoices:preview', args=[invoice.pk]), self.form(buyer_name='Anders'))
        invoice.refresh_from_db()
        self.assertEqual((invoice.buyer_name, invoice.lines.get().description), (BUYER['buyer_name'], 'X'))

    def test_new_form_saves_or_reports_without_leftovers(self):
        ajax = {'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'}
        url = reverse('invoices:new')
        response = self.client.post(url, self.form(unit_price=['abc']), **ajax)
        self.assertEqual((response.status_code, Invoice.objects.count()), (400, 0))
        response = self.client.post(url, self.form(issue='1'), **ajax)
        invoice = Invoice.objects.get()
        self.assertEqual(response.json()['url'], reverse('invoices:detail', args=[invoice.pk]))
        self.assertEqual((invoice.status, invoice.total, invoice.total_net), ('ISSUED', D('119'), D('100')))

    def test_buyer_link_must_belong_to_the_store(self):
        mine, other = (Customers.objects.create(first_name=name, last_name='Kunde', address='Weg 2')
                       for name in ('Mein', 'Fremd'))
        mine.store.add(self.store_a)
        other.store.add(self.store_b)
        found = self.client.get(reverse('invoices:buyers'), {'q': 'kunde'}).json()['rows']
        self.assertEqual([(row['ref'], row['buyer_street']) for row in found], [(f'c:{mine.pk}', 'Weg 2')])
        url = reverse('invoices:new')
        for reference in (f'c:{other.pk}', f's:{mine.pk}', 'c:x', 'x'):
            self.client.post(url, self.form(buyer_ref=reference))
            self.assertFalse(Invoice.objects.exists(), reference)
        self.client.post(url, self.form(buyer_ref=f'c:{mine.pk}'))
        invoice = Invoice.objects.get()
        self.assertEqual(invoice.customer, mine)
        # Alan hiç gönderilmezse bağ korunur
        self.client.post(reverse('invoices:detail', args=[invoice.pk]), self.form())
        invoice.refresh_from_db()
        self.assertEqual(invoice.customer, mine)

    def test_invoiced_sale_leaves_the_pending_list(self):
        self.sale()
        url = reverse('invoices:sales')
        self.assertContains(self.client.get(url, {'q': 'p1'}), 'P1')
        self.draft()
        self.assertNotContains(self.client.get(url), 'P1')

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


class DesignTests(InvoiceBase):
    """Logo, renk ve yazılar yalnız bundan sonra kesilecek faturayı değiştirir."""
    def form(self, **extra):
        config = InvoiceSettings.objects.get(store=self.store_a)
        return {**{name: getattr(config, name) or '' for name in (
            'legal_name', 'street', 'postal_code', 'city', 'tax_number', 'vat_id', 'register_info', 'contact_name',
            'phone', 'email', 'bank_name', 'iban', 'bic', 'number_prefix', 'first_number', 'payment_days', 'logo_side',
            'accent_color', 'intro_text', 'closing_text')}, 'show_name': 'on', **extra}

    def picture(self, mode='RGBA'):
        output = io.BytesIO()
        Image.new(mode, (1400, 300), (200, 30, 30, 90)[:len(mode)]).save(output, 'PNG')
        return SimpleUploadedFile('logo.png', output.getvalue(), 'image/png')

    def save(self, **extra):
        return self.client.post(reverse('invoices:settings'), self.form(**extra))

    def test_design_reaches_new_invoices_only(self):
        self.sale()
        old = services.issue(self.draft().pk, self.store_a)
        before = bytes(old.pdf)
        self.assertEqual(self.save(logo_file=self.picture(), accent_color='#AA2200', intro_text='Guten Tag',
                                   closing_text='Vielen Dank').status_code, 302)
        config = InvoiceSettings.objects.get(store=self.store_a)
        with Image.open(io.BytesIO(bytes(config.logo))) as logo:
            self.assertEqual((logo.mode, logo.width), ('RGB', 900))
        self.sale(no='P2')
        draft = services.draft_from_sale(self.store_a, 'P2', self.user)
        Invoice.objects.filter(pk=draft.pk).update(**BUYER)
        draft.refresh_from_db()
        new = services.issue(draft.pk, self.store_a)
        page = PdfReader(io.BytesIO(bytes(new.pdf))).pages[0]
        text = page.extract_text()
        self.assertIn('Guten Tag', text)
        self.assertIn('Vielen Dank', text)
        self.assertEqual(len(page.images), 1)
        # PDF/A: saydamlık maskesi olmamalı
        self.assertNotIn(b'/SMask', bytes(new.pdf))
        old.refresh_from_db()
        self.assertEqual(bytes(old.pdf), before)
        self.assertEqual(self.save(remove_logo='on').status_code, 302)
        self.assertIsNone(InvoiceSettings.objects.get(store=self.store_a).logo)

    def test_sample_uses_unsaved_values_and_writes_nothing(self):
        response = self.client.post(reverse('invoices:settings-sample'), self.form(intro_text='Probe', logo_file=self.picture('RGB')))
        self.assertEqual(response['Content-Type'], 'application/pdf')
        self.assertIn('Probe', PdfReader(io.BytesIO(response.content)).pages[0].extract_text())
        self.assertFalse(Invoice.objects.exists())
        self.assertIsNone(InvoiceSettings.objects.get(store=self.store_a).logo)

    def test_bad_files_and_colors_are_refused(self):
        self.assertEqual(self.save(logo_file=SimpleUploadedFile('x.png', b'<svg/>', 'image/png')).status_code, 200)
        self.assertEqual(self.save(accent_color='red').status_code, 200)
        self.assertIsNone(InvoiceSettings.objects.get(store=self.store_a).logo)
