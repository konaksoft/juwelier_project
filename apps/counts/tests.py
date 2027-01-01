"""Sayım oturumları yalnız kendi mağazasında açılır ve kapatılır."""
import json
from decimal import Decimal as D

from django.urls import reverse

from apps.counts.models import InventoryCountSession
from apps.gold_purchases.models import GoldPurchases
from apps.products.models import Products
from apps.stock_management.models import StockLedger, StockSnapshot
from apps.stores.testing import TwoStoreTestCase


class CountIsolationTests(TwoStoreTestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.own, cls.foreign = (InventoryCountSession.objects.create(store=s) for s in (cls.store_a, cls.store_b))
        cls.products = [Products.objects.create(name=f'U{n}', barcode=f'B{n}', store=s)
                        for n, s in enumerate((cls.store_a, cls.store_b, None))]

    def _scan(self, session, barcode):
        single = self.client.post(reverse('counts:scan-barcode-for-count'),
                                  {'session_id': session.pk, 'barcode': barcode})
        bulk = self.client.post(reverse('counts:bulk-scan'),
                                json.dumps({'session_id': str(session.pk), 'codes': [barcode]}),
                                content_type='application/json')
        return single, bulk

    def test_scan(self):
        single, bulk = self._scan(self.foreign, 'B1')
        self.assertEqual(single.status_code, 404)
        self.assertTrue(bulk.json()['error'])
        single, bulk = self._scan(self.own, 'B0')
        self.assertEqual(single.status_code, 200)
        self.assertTrue(bulk.json()['result'])

    def test_reports(self):
        for name in ('counts:preview_report', 'counts:download_inventory_pdf'):
            with self.subTest(name=name):
                self.assertEqual(self.client.get(reverse(name, args=[self.own.pk])).status_code, 200)
                self.assertEqual(self.client.get(reverse(name, args=[self.foreign.pk])).status_code, 404)

    def test_close(self):
        url = reverse('counts:close-session')
        self.assertEqual(self.client.post(url, {'session_id': self.foreign.pk}).status_code, 404)
        self.foreign.refresh_from_db()
        self.assertFalse(self.foreign.is_closed)
        self.assertTrue(self.client.post(url, {'session_id': self.own.pk}).json()['result'])
        self.client.force_login(self.admin)
        self.assertTrue(self.client.post(url, {'session_id': self.foreign.pk}).json()['result'])

    def test_product_image(self):
        url = reverse('counts:get_product_image')
        for product, visible in zip(self.products, (True, False, True)):
            with self.subTest(product=product.name):
                data = self.client.get(url, {'product_id': product.pk}).json()
                self.assertEqual(data.get('result', False), visible)


class CountHistoryTests(TwoStoreTestCase):
    def setUp(self):
        super().setUp()
        self.ring = Products.objects.create(name='Ring', barcode='R1', gram=D('4'), store=self.store_a)
        self.piece = GoldPurchases.objects.create(product=self.ring, store=self.store_a, count_is_status=1,
                                                  created_by=self.user)
        self.coin = Products.objects.create(name='Münze', gram=D('1.75'), is_gram_bullion=False, store=self.store_a)
        self.bar = Products.objects.create(name='Granulat', is_gram_bullion=True, store=self.store_a)
        for product, gram, pieces in ((self.coin, '17.5', 10), (self.bar, '50', 0)):
            StockSnapshot.objects.create(product=product, store=self.store_a, stock_gram=D(gram), stock_pieces=pieces,
                                         weighted_avg_cost_hs=D('0.9'))
        self.start()

    def start(self):
        answer = self.client.post(reverse('counts:start_or_continue_session')).json()
        self.session = InventoryCountSession.objects.get(pk=answer['session_id'])

    def close(self):
        self.assertTrue(self.client.post(reverse('counts:close-session'), {'session_id': self.session.pk}).json()['result'])
        self.session.refresh_from_db()

    def type(self, **values):
        data = {}
        for name, (amount, note) in values.items():
            product = getattr(self, name)
            data |= {f'q_{product.pk}': amount, f'n_{product.pk}': note}
        return self.client.post(reverse('counts:quantities'), data)

    def stock(self, product):
        snapshot = StockSnapshot.objects.get(product=product, store=self.store_a)
        return snapshot.stock_gram, snapshot.stock_pieces, snapshot.weighted_avg_cost_hs

    def test_new_count_starts_empty_and_closed_report_stays(self):
        self.piece.refresh_from_db()
        self.assertEqual(self.piece.count_is_status, 0)
        self.client.post(reverse('counts:scan-barcode-for-count'), {'session_id': self.session.pk, 'barcode': 'R1'})
        self.close()
        self.assertEqual((self.session.summary['found_qty'], self.session.closed_by), (1, self.user))
        self.start()
        Products.objects.filter(pk=self.ring.pk).update(name='Anders', jewelry_type='Anders')
        old = InventoryCountSession.objects.get(is_closed=True)
        page = self.client.get(reverse('counts:report', args=[old.pk]))
        self.assertContains(page, 'R1')
        self.assertNotContains(page, 'Anders')
        self.assertEqual(self.client.get(reverse('counts:history')).context['page'].paginator.count, 2)
        self.assertEqual(self.client.get(reverse('counts:report_excel', args=[old.pk])).content[:2], b'PK')
        self.client.post(reverse('counts:reset-session'))
        self.assertTrue(InventoryCountSession.objects.latest('start_time').was_reset)

    def test_differences_are_applied_once_and_keep_later_sales(self):
        self.type(coin=('8', ''))
        self.assertFalse(self.session.items.exists())  # açıklamasız fark
        for amount in ('8.5', '-1', 'x'):
            self.type(coin=(amount, 'fehlt'))
        self.assertFalse(self.session.items.exists())
        self.type(coin=('8', 'fehlt'), bar=('50.5', 'gewogen'))
        self.assertEqual(self.session.items.count(), 2)
        # Sayımdan sonra 1 adet satıldı
        StockSnapshot.objects.filter(product=self.coin).update(stock_pieces=9, stock_gram=D('15.75'))
        url = reverse('counts:apply_differences', args=[self.session.pk])
        self.client.post(url)
        self.assertEqual(self.stock(self.coin)[1], 9)  # açık sayım uygulanmaz
        self.close()
        self.client.post(url)
        self.client.post(url)
        self.assertEqual(self.stock(self.coin), (D('12.25'), 7, D('0.9')))
        self.assertEqual(self.stock(self.bar), (D('50.5'), 0, D('0.9')))
        self.assertEqual(StockLedger.objects.filter(ref_type='count', ref_id=str(self.session.pk)).count(), 2)
        self.assertContains(self.client.get(reverse('counts:report', args=[self.session.pk])), 'fehlt')

    def test_typed_amount_can_be_removed_and_closed_count_is_locked(self):
        self.type(coin=('10', ''))
        self.assertEqual(self.session.items.get().counted, 10)
        self.type(coin=('', ''))
        self.assertFalse(self.session.items.exists())
        self.close()
        self.assertRedirects(self.type(coin=('10', '')), reverse('counts:index'), fetch_redirect_response=False)

    def test_other_company_is_hidden(self):
        foreign = InventoryCountSession.objects.create(store=self.store_b, is_closed=True)
        for name in ('counts:report', 'counts:report_excel'):
            self.assertEqual(self.client.get(reverse(name, args=[foreign.pk])).status_code, 404)
        self.assertEqual(self.client.post(reverse('counts:apply_differences', args=[foreign.pk])).status_code, 404)
