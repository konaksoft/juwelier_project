"""Sayım oturumları yalnız kendi mağazasında açılır ve kapatılır."""
import json

from django.urls import reverse

from apps.counts.models import InventoryCountSession
from apps.products.models import Products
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
