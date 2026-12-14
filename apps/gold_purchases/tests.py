"""Barkodlu ürün silme ve durum değiştirme yalnız kendi mağazasında çalışır."""
from django.urls import reverse

from apps.gold_purchases.models import GoldPurchases
from apps.products.models import Products
from apps.stores.testing import TwoStoreTestCase


class GoldPurchaseIsolationTests(TwoStoreTestCase):
    permission_codes = ('GOLD_PURCHASES_DELETE', 'GOLD_PURCHASES_CHANGE_STATUS')

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.own, cls.foreign = (
            GoldPurchases.objects.create(store=store, created_by=cls.user,
                                         product=Products.objects.create(name=f'U{n}', store=store))
            for n, store in enumerate((cls.store_a, cls.store_b)))

    def _state(self):
        return (list(GoldPurchases.objects.order_by('pk').values()), list(Products.objects.order_by('pk').values()))

    def test_delete_and_status(self):
        status, delete = reverse('gold-purchases:change-status'), reverse('gold-purchases:delete')
        before = self._state()
        both = [self.own, self.foreign]
        for url, ids in ((status, [g.product_id for g in both]), (delete, [g.pk for g in both])):
            with self.subTest(url=url):
                self.assertEqual(self.client.post(url, {'ids[]': ids}).status_code, 404)
                self.assertEqual(self._state(), before)
        self.assertTrue(self.client.post(status, {'ids[]': [self.own.product_id]}).json()['result'])
        self.assertTrue(self.client.post(delete, {'ids[]': [self.own.pk]}).json()['result'])
        self.own.refresh_from_db()
        self.assertTrue(self.own.is_deleted)
