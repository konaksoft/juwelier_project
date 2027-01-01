"""Mağaza izolasyonu: tedarikçi, çantacı ve atölye detayları yalnız kendi mağazasında açılır."""
import json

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


class WriteStoreIsolationTests(TestCase):
    """Başka mağazanın tedarikçi ve atölye kaydı değiştirilemez."""

    @classmethod
    def setUpTestData(cls):
        DetailStoreIsolationTests.setUpTestData.__func__(cls)

    def setUp(self):
        self.client.force_login(self.user)

    def _post(self, name, data, status):
        response = self.client.post(reverse(name), data)
        self.assertEqual(response.status_code, status, response.content[:300])

    def _state(self, box):
        s, c, w = box['supplier'], box['cantaci'], box['workshop']
        return (
            list(Suppliers.objects.filter(pk__in=[s.pk, c.pk]).order_by('pk').values()),
            list(Workshops.objects.filter(pk=w.pk).values()),
            list(SupplierLedger.objects.filter(supplier__in=[s, c]).order_by('pk').values()),
        )

    def _writes(self, box):
        s, c, w = box['supplier'].pk, box['cantaci'].pk, box['workshop'].pk
        entries = json.dumps([{'currency': 'EUR', 'direction': 'RECEIVABLE', 'amount': '10.00',
                               'exchange_rate_eur': '1'}])
        return [
            ('suppliers:add', {'supplier_id': s, 'company_name': 'YENI'}),
            ('suppliers:add', {'supplier_id': c, 'company_name': 'YENI'}),
            ('suppliers:change-status', {'ids[]': [s]}),
            ('suppliers:adjustment-create', {'supplier_id': c, 'mode': 'ALL', 'description': 'test'}),
            ('suppliers:opening-balance-create', {'supplier_id': s, 'entries': entries, 'description': 'test'}),
            ('workshops:add', {'workshop_id': w, 'company_name': 'YENI', 'person_name': 'A', 'person_surname': 'B',
                               'email': 'a@test.local', 'phone': '1', 'company_address': 'X'}),
            ('workshops:change-status', {'ids[]': [w]}),
            ('workshops:delete', {'ids[]': [w]}),
        ]

    def test_own_records_are_written(self):
        for name, data in self._writes(self.own):
            with self.subTest(name=name):
                before = self._state(self.own)
                self._post(name, data, 200)
                self.assertNotEqual(self._state(self.own), before)

    def test_other_store_records_are_404_and_unchanged(self):
        before = self._state(self.foreign)
        for name, data in self._writes(self.foreign):
            with self.subTest(name=name):
                self._post(name, data, 404)
                self.assertEqual(self._state(self.foreign), before)

    def test_mixed_selection_changes_nothing(self):
        before = self._state(self.own), self._state(self.foreign)
        for name, key in (('suppliers:change-status', 'supplier'),
                          ('workshops:change-status', 'workshop'), ('workshops:delete', 'workshop')):
            with self.subTest(name=name):
                self._post(name, {'ids[]': [self.own[key].pk, self.foreign[key].pk]}, 404)
                self.assertEqual((self._state(self.own), self._state(self.foreign)), before)


class SupplierListFilterTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        DetailStoreIsolationTests.setUpTestData.__func__(cls)
        Suppliers.objects.filter(store=cls.store_a).delete()
        make = lambda name, **kw: Suppliers.objects.create(store=cls.store_a, company_name=name, **kw)
        debt, credit = make('Borc', person_name='Ayla'), make('Alacak', account_type='CANTACI')
        make('Sifir', is_active=False, tax_number='DE999')
        for supplier, kind in ((debt, 'ENTRY'), (credit, 'EXIT')):
            SupplierLedger.objects.create(supplier=supplier, transaction_type=kind, currency='HS', amount_value=5)

    def _names(self, **params):
        self.client.force_login(self.user)
        data = self.client.get(reverse('suppliers:get-all'), params).json()
        self.assertEqual((data['recordsTotal'], data['recordsFiltered']), (3, len(data['data'])))
        return {row['company_name'] for row in data['data']}

    def test_filters(self):
        for params, names in (
                ({}, {'Borc', 'Alacak', 'Sifir'}), ({'balance': 'debt'}, {'Borc'}), ({'balance': 'credit'}, {'Alacak'}),
                ({'balance': 'zero'}, {'Sifir'}), ({'account_type': 'CANTACI'}, {'Alacak'}),
                ({'account_type': 'SUPPLIER'}, {'Borc', 'Sifir'}), ({'is_active': 'false'}, {'Sifir'}),
                ({'search[value]': 'ayla'}, {'Borc'}), ({'search[value]': 'DE999'}, {'Sifir'}), ({'city': 'x'}, set())):
            with self.subTest(params):
                self.assertEqual(self._names(**params), names)
        self.assertContains(self.client.get(reverse('suppliers:index')), 'spFilterBar')

    def test_note_and_last_slip(self):
        from django.utils import timezone
        from apps.process.wholesale_receipt import WholesaleReceipt
        self.client.force_login(self.user)
        supplier = Suppliers.objects.get(company_name='Borc')
        self.client.post(reverse('suppliers:note', args=[supplier.pk]), {'note': ' Cuma gelir '})
        self.assertContains(self.client.get(reverse('suppliers:detail', args=[supplier.pk])), '>Cuma gelir</textarea>')
        slip = reverse('suppliers:last-slip', args=[supplier.pk])
        self.assertRedirects(self.client.get(slip), reverse('suppliers:detail', args=[supplier.pk]))
        for number, status in (('T1', 'COMPLETED'), ('T2', 'DRAFT')):
            receipt = WholesaleReceipt.objects.create(store=self.store_a, supplier=supplier, process_no=number, status=status,
                                                      created_at=timezone.now())
            first = receipt if number == 'T1' else first
        self.assertRedirects(self.client.get(slip), reverse('process:ws-print', args=[first.pk]) + '?w=80')
        Suppliers.objects.filter(pk=supplier.pk).update(store=self.store_b)
        self.assertEqual(self.client.post(reverse('suppliers:note', args=[supplier.pk]), {'note': 'x'}).status_code, 404)
