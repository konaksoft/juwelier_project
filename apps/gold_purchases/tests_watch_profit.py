"""Saat: maliyet, satış ve kâr kaydedilir ve barkodlu ürün listesinde görünür."""
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import Client, TestCase

from apps.products.models import Products, WatchDetail
from apps.stores.models import Company, Stores

User = get_user_model()


class WatchProfitTests(TestCase):

    def setUp(self):
        self.store = Stores.objects.create(store_id='TESTWP01', company=Company.objects.create(),
                                           title='Test Mağaza')
        self.user = User.objects.create_superuser(username='wp_admin', password='pw12345', email='a@b.c')
        self.user.store = self.store
        self.user.save()
        self.client = Client()
        self.client.force_login(self.user)

    def _add_watch(self):
        resp = self.client.post('/gold-purchases/multi-material-add', {
            'material_type': 'WATCH', 'jewelry_type': 'Saat', 'brand': 'Rolex',
            'condition': 'NEW', 'stock_pieces': '1',
            'buy_price_eur': '200,00', 'profit': '25', 'sale_price_eur': '250.00',
            'sale_currency': 'EUR', 'sale_price': '250,00',
        }, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(resp.status_code, 200, resp.content[:400])
        body = resp.json()
        self.assertTrue(body.get('result'), body)
        return Products.objects.get(barcode=body['barcode'])

    def test_add_saves_cost_sale_and_profit(self):
        p = self._add_watch()
        self.assertEqual(p.buy_price_eur, Decimal('200.00'))
        self.assertEqual(p.sale_price_eur, Decimal('250.00'))
        self.assertEqual(p.profit, Decimal('25.000'))
        self.assertEqual(WatchDetail.objects.get(product=p).sale_price, Decimal('250.00'))

    def test_list_returns_watch_cost_and_sale(self):
        p = self._add_watch()
        rows = self.client.get('/gold-purchases/get-all', {
            'draw': 1, 'start': 0, 'length': 10, 'material_type': 'WATCH'}).json()['data']
        row = next(r for r in rows if r['product__barcode'] == p.barcode)
        self.assertEqual(Decimal(str(row['product__buy_price_eur'])), Decimal('200.00'))
        self.assertEqual(Decimal(str(row['product__watch_detail__sale_price'])), Decimal('250.00'))
        self.assertEqual(row['product__watch_detail__sale_currency'], 'EUR')
        self.assertEqual(Decimal(str(row['product__profit'])), Decimal('25.000'))
