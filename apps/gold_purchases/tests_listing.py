"""Barkodlu ürün listesi süzgeçleri, Excel raporu, en düşük satış fiyatı ve fotoğraf galerisi."""
from decimal import Decimal as D
from io import BytesIO

from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from openpyxl import load_workbook
from PIL import Image

from apps.gold_purchases.models import GoldPurchases
from apps.process.tests_profit_engine import ProfitTestCase
from apps.products.models import Products
from apps.suppliers.models import Suppliers


def picture(color):
    stream = BytesIO()
    Image.new('RGB', (20, 20), color).save(stream, 'PNG')
    return SimpleUploadedFile(f'{color}.png', stream.getvalue(), 'image/png')


class BarcodedListTests(ProfitTestCase):
    permission_codes = (*ProfitTestCase.permission_codes, 'GOLD_PURCHASES_GOLD_PURCHASES_INDEX', 'GOLD_PURCHASES_GOLD_PURCHASE_ADD')

    def setUp(self):
        super().setUp()
        GoldPurchases.objects.all().update(is_deleted=True)
        self.supplier = Suppliers.objects.create(store=self.store_a, company_name='Goldwerk')
        self.one = self.add('Yüzük', 'B1', supplier=self.supplier, model_name='Luna', ring_size='54')
        self.two = self.add('Kolye', 'B2')

    def add(self, kind, barcode, supplier=None, **fields):
        product = Products.objects.create(store=self.store_a, name=kind, jewelry_type=kind, barcode=barcode, gram=D(2),
                                          product_mileage=585, gold_rate=585, buy_price_hs=D('1.3'), sale_price_hs=D('1.6'),
                                          is_gram_bullion=False, category=self.ring.category, **fields)
        GoldPurchases.objects.create(store=self.store_a, created_by=self.user, product=product, supplier=supplier)
        return product

    def codes(self, **params):
        data = self.client.get(reverse('gold-purchases:get_all'), {'length': 25, 'order_by': 'product__barcode',
                                                                  'order[0][dir]': 'asc', **params}).json()
        return [row['product__barcode'] for row in data['data']]

    def test_filters(self):
        self.assertEqual(self.codes(), ['B1', 'B2'])
        self.assertEqual(self.codes(jewelry_type='Kolye'), ['B2'])
        self.assertEqual(self.codes(supplier=self.supplier.pk), ['B1'])
        self.assertEqual(self.codes(supplier='none'), ['B2'])
        self.assertEqual(self.codes(supplier='bozuk'), [])
        self.assertEqual(self.codes(model='lun'), ['B1'])
        self.assertEqual(self.codes(size='54'), ['B1'])

    def test_excel_has_the_filtered_products(self):
        response = self.client.get(reverse('gold-purchases:report_excel'), {'supplier': self.supplier.pk})
        book = load_workbook(BytesIO(response.content))
        rows = list(book.worksheets[0].values)
        self.assertEqual([row[0] for row in rows[1:]], ['B1'])
        self.assertEqual(rows[1][8], 1.17)
        self.assertEqual(list(book.worksheets[1].values)[1][:4], ('Goldwerk', 1, 0, 2))

    def test_minimum_price_stops_the_sale(self):
        Products.objects.filter(pk=self.one.pk).update(min_sale_price_hs=D('1.5'))
        sale = {'product_id': self.one.pk, 'operationType': 'SALE', 'unit_price': '100', 'piece': 1}
        low = self.client.post(reverse('process:add-process'), {**sale, 'sale_price_hs': '1.499'})
        self.assertEqual((low.status_code, low.json()['error_code']), (400, 'MIN_SALE_PRICE'))
        self.assertTrue(self.client.post(reverse('process:add-process'), {**sale, 'sale_price_hs': '1.5'}).json()['result'])

    def test_minimum_above_sale_price_is_refused(self):
        form = {'jewelry_type': 'Yüzük', 'gram': '1', 'product_mileage': '585', 'gold_rate': '585', 'buy_price_hs': '0.6',
                'sale_price_hs': '0.8', 'model_name': 'Sol'}
        url = reverse('gold-purchases:add')
        self.assertTrue(self.client.post(url, {**form, 'min_sale_price_hs': '0.9'}).json()['error'])
        self.assertFalse(Products.objects.filter(model_name='Sol').exists())
        self.assertTrue(self.client.post(url, {**form, 'min_sale_price_hs': '0.7'}).json()['result'])
        self.assertEqual(Products.objects.get(model_name='Sol').min_sale_price_hs, D('0.7'))

    def test_gallery(self):
        def call(name, *args, **data):
            return self.client.post(reverse(f'products:{name}', args=[self.one.pk, *args]), data)
        photos = call('photos_add', photos=[picture('red'), picture('blue')]).json()['photos']
        self.assertEqual([photo['main'] for photo in photos], [True, False])
        first, second = photos
        photos = call('photo_main', second['id']).json()['photos']
        self.assertEqual(photos[0]['id'], second['id'])
        photos = call('photo_delete', second['id']).json()['photos']
        self.assertEqual([(photo['id'], photo['main']) for photo in photos], [(first['id'], True)])
        call('photo_delete', first['id'])
        self.one.refresh_from_db()
        self.assertTrue(self.one.image.name.startswith('default/'))
        self.assertEqual(call('photos_add', photos=[SimpleUploadedFile('a.png', b'x')]).status_code, 400)
        Products.objects.filter(pk=self.one.pk).update(store=self.store_b)
        self.assertEqual(self.client.get(reverse('products:photos', args=[self.one.pk])).status_code, 404)
