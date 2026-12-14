"""Mağaza izolasyonu: tedarikçi, çantacı ve atölye detayları yalnız kendi mağazasında açılır."""
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from apps.stores.models import Company, Stores
from apps.suppliers.models import SupplierLedger, Suppliers
from apps.workshops.models import Workshops


class DetailStoreIsolationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.store_a = Stores.objects.create(store_id='10000000001', company=Company.objects.create(), title='A')
        cls.store_b = Stores.objects.create(store_id='10000000002', company=Company.objects.create(), title='B')
        cls.user = get_user_model().objects.create_superuser(
            username='iso', password='pw12345', email='iso@test.local')
        cls.user.store = cls.store_a
        cls.user.save()
        cls.own, cls.foreign = {}, {}
        for store, box in ((cls.store_a, cls.own), (cls.store_b, cls.foreign)):
            box['supplier'] = Suppliers.objects.create(store=store, company_name='S')
            box['cantaci'] = Suppliers.objects.create(store=store, company_name='C', account_type='CANTACI')
            box['workshop'] = Workshops.objects.create(store=store, company_name='W')
            SupplierLedger.objects.create(
                supplier=box['cantaci'], transaction_type='ENTRY', currency='HS',
                amount_value=1, process_no='OB-1')

    def setUp(self):
        self.client.force_login(self.user)

    def _urls(self, box):
        s, c, w = box['supplier'].pk, box['cantaci'].pk, box['workshop'].pk
        q = f'?supplier_id={s}'
        return [
            reverse('suppliers:detail', args=[s]),
            reverse('suppliers:cantaci-detail', args=[c]),
            reverse('suppliers:cantaci-export', args=[c]),
            reverse('suppliers:download-report', args=[s]),
            reverse('suppliers:get-balances') + q,
            reverse('suppliers:get-balances-all') + q,
            reverse('suppliers:get-supplier-process-history') + q,
            reverse('suppliers:fis-data') + q,
            reverse('suppliers:process-detail') + q + '&process_no=X',
            reverse('workshops:detail', args=[w]),
        ]

    def test_own_records_open(self):
        for url in self._urls(self.own):
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 200)

    def test_other_store_records_are_404(self):
        for url in self._urls(self.foreign):
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 404)

    def test_list_endpoints_hide_other_store(self):
        moves, status = reverse('suppliers:cantaci-hareketler'), reverse('suppliers:opening-balance-status')
        for box, count, exists in ((self.own, 1, True), (self.foreign, 0, False)):
            params = {'supplier_id': box['cantaci'].pk}
            self.assertEqual(self.client.get(moves, params).json()['recordsTotal'], count)
            self.assertEqual(self.client.get(status, params).json()['exists'], exists)
