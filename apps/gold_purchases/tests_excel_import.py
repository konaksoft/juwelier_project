"""Excel'den toplu ürün yükleme: denetim kaydetmez, hatalı satır atlanır, kayıtlı ürün değişmez."""
import io
from decimal import Decimal as D

from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from openpyxl import Workbook, load_workbook

from apps.definitions.categories.models import Categories
from apps.gold_purchases.models import GoldPurchases
from apps.products.models import Products
from apps.stock_management.models import StockLedger, StockSnapshot
from apps.stores.testing import TwoStoreTestCase
from apps.suppliers.models import Suppliers

HEAD = ['Strichcode', 'Schmuckart', 'Feingehalt', 'Gramm', 'İşçilik Milyemi', 'Maliyet (Has)', 'Lieferant']


class ExcelImportTests(TwoStoreTestCase):
    def setUp(self):
        super().setUp()
        Categories.objects.create(name='Barkodlu Ürünler', is_active=True, is_deleted=False)
        self.old = Products.objects.create(name='Alt', barcode='YZ0001', gram=D('9'), store=self.store_a)
        Products.objects.create(name='Fremd', barcode='B7', store=self.store_b)
        self.supplier = Suppliers.objects.create(company_name='Gold GmbH', store=self.store_a)

    def send(self, *rows, head=HEAD, save=False):
        book = Workbook()
        for row in ([['Meine Liste'], head, *rows]):
            book.active.append(row)
        stream = io.BytesIO()
        book.save(stream)
        data = {'excel_file': SimpleUploadedFile('liste.xlsx', stream.getvalue()), **({'save': '1'} if save else {})}
        return self.client.post(reverse('gold-purchases:import_excel'), data)

    def test_check_saves_nothing_and_save_books_opening_stock(self):
        rows = [['B7', 'Ring', 585, 10, 15, None, 'gold gmbh'], [None, 'Kette', '14', '2,5', None, '1,9', 'Neu AG'],
                ['YZ0001', 'Ring', 585, 1], ['X', 'Ring', 585, 1], ['x', 'Ring', 585, 1], ['Y', '', 50, 'abc']]
        answer = self.send(*rows).json()
        self.assertEqual((answer['good'], answer['bad'], answer['new_suppliers'], D(answer['gram'])), (2, 4, ['Neu AG'], D('12.5')))
        self.assertEqual({row['row'] for row in answer['rows'] if row['errors']}, {5, 6, 7, 8})
        self.assertEqual(Products.objects.filter(store=self.store_a).count(), 1)
        answer = self.send(*rows, save=True).json()
        self.assertEqual((answer['created'], answer['skipped'], answer['suppliers']), (2, 4, 1))
        ring = Products.objects.get(barcode='B7', store=self.store_a)
        self.assertEqual((ring.gram, ring.buy_price_hs, ring.is_gram_bullion), (D('10'), D('6'), False))
        snapshot = StockSnapshot.objects.get(product=ring)
        self.assertEqual((snapshot.stock_pieces, snapshot.stock_gram, snapshot.weighted_avg_cost_hs), (1, D('10'), D('0.6')))
        self.assertEqual(StockLedger.objects.get(product=ring).reason, 'INITIAL')
        self.assertEqual(GoldPurchases.objects.get(product=ring).supplier, self.supplier)
        chain = Products.objects.get(name='Kette')
        self.assertEqual((chain.product_mileage, chain.gram, chain.buy_price_hs), (D('585'), D('2.5'), D('1.9')))
        self.assertTrue(chain.barcode and chain.rfid_code)
        self.old.refresh_from_db()
        self.assertEqual((self.old.name, self.old.gram), ('Alt', D('9')))
        self.assertEqual(self.send(rows[0], save=True).status_code, 400)  # ikinci yükleme hiçbir şey eklemez

    def test_unusable_files_are_refused(self):
        self.assertEqual(self.send(['Ring', 1], head=['Schmuckart', 'Gramm']).status_code, 400)
        self.assertEqual(self.send(['Ring'], head=['A']).status_code, 400)
        self.assertEqual(self.send().status_code, 400)
        broken = SimpleUploadedFile('a.xlsx', b'nein')
        self.assertEqual(self.client.post(reverse('gold-purchases:import_excel'), {'excel_file': broken}).status_code, 400)

    def test_template_can_be_loaded_back(self):
        content = self.client.get(reverse('gold-purchases:import_template')).content
        self.assertEqual(load_workbook(io.BytesIO(content)).active.max_row, 2)
        file = {'excel_file': SimpleUploadedFile('a.xlsx', content)}
        answer = self.client.post(reverse('gold-purchases:import_excel'), file).json()
        self.assertEqual((answer['good'], answer['bad']), (1, 0))
