"""Barkodlu ürün silme, durum değiştirme ve etiket yazdırma yalnız kendi mağazasında çalışır."""
from django.urls import reverse

from apps.gold_purchases.models import GoldPurchases
from apps.products.models import Products
from apps.stores.testing import TwoStoreTestCase
from apps.suppliers.models import Suppliers


class GoldPurchaseIsolationTests(TwoStoreTestCase):
    permission_codes = ('GOLD_PURCHASES_DELETE', 'GOLD_PURCHASES_CHANGE_STATUS', 'GOLD_PURCHASES_GOLD_PURCHASE_ADD')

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

    def test_labels_show_only_own_products(self):
        ids = f'{self.own.pk},{self.foreign.pk}'
        def text(response):
            return response.content.decode() + str(response.context and response.context.get('zpl_list'))

        for name in ('print-barcode', 'print-barcode-normal', 'get_print_data'):
            Products.objects.filter(pk=self.own.product_id).update(name='BIZIMKI', barcode='KENDI1', gram=1)
            Products.objects.filter(pk=self.foreign.product_id).update(name='YABANCI', barcode='BASKA1', gram=1)
            with self.subTest(name=name):
                url = reverse(f'gold-purchases:{name}')
                html = text(self.client.get(url, {'ids': ids}))
                self.assertIn('KENDI1', html)
                self.assertNotIn('BASKA1', html)
                self.client.force_login(self.admin)
                self.assertIn('BASKA1', text(self.client.get(url, {'ids': ids})))
                self.client.logout()
                self.assertEqual(self.client.get(url, {'ids': ids}).status_code, 302)
                self.client.force_login(self.user)

    def test_foreign_supplier_is_rejected(self):
        supplier = Suppliers.objects.create(store=self.store_b, company_name='S')
        before = self._state()
        for name in ('add', 'multi_material_add', 'multi_material_update', 'template_save'):
            with self.subTest(name=name):
                response = self.client.post(reverse(f'gold-purchases:{name}'), {
                    'supplier_id': supplier.pk, 'gold_purchase_id': self.own.product_id, 'material_type': 'WATCH'})
                self.assertEqual(response.status_code, 404)
                self.assertEqual(self._state(), before)

    def test_new_product_needs_a_karat(self):
        url, before = reverse('gold-purchases:add'), Products.objects.count()
        form = {'jewelry_type': 'Yüzük', 'gram': '1', 'product_mileage': '585'}
        for karat in ('', '0'):
            self.assertIn('ayar', self.client.post(url, {**form, 'gold_rate': karat}).json()['error_msg'])
        self.assertEqual(Products.objects.count(), before)
