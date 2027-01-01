"""Tamir kayıtları yalnız kendi mağazasında açılır ve değiştirilir."""
from django.urls import reverse

from apps.customers.models import Customers
from apps.repairs.models import Repairs
from apps.roles.models import Permission, RoleDetail, Roles
from apps.stores.testing import TwoStoreTestCase
from apps.workshops.models import Workshops


class RepairIsolationTests(TwoStoreTestCase):
    permission_codes = ('REPAIRS_DELETE_REPAIRS',)

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.user.role = Roles.objects.create(name='r', category='STORE')
        cls.user.save()
        from apps.roles.decorators import MAIN_PAGE_TO_ABC_MAP
        for code in (MAIN_PAGE_TO_ABC_MAP['REPAIRS_REPAIR_INDEX'], 'ABC1016D'):
            RoleDetail.objects.create(role=cls.user.role, permission=Permission.objects.get(code=code), status=True)
        customer = Customers.objects.create(first_name='A', last_name='B')
        cls.own, cls.foreign = (
            Repairs.objects.create(store=store, customer=customer, price=1) for store in (cls.store_a, cls.store_b))

    def _writes(self, pks):
        return [
            (reverse('repairs:change-status'), {'ids[]': pks}),
            (reverse('repairs:change-status-product'), {'repair_id': pks[-1], 'status': 'workshop'}),
            (reverse('repairs:change-status-bulk'), {'ids[]': pks, 'status': 'ready_for_pickup'}),
            (reverse('repairs:delete'), {'ids[]': pks}),
        ]

    def test_read(self):
        for name in ('repairs:get-repair-details', 'repairs:repair-receipt'):
            with self.subTest(name=name):
                self.assertEqual(self.client.get(reverse(name, args=[self.own.pk])).status_code, 200)
                self.assertEqual(self.client.get(reverse(name, args=[self.foreign.pk])).status_code, 404)

    def test_write(self):
        before = list(Repairs.objects.order_by('pk').values())
        for url, data in self._writes([self.own.pk, self.foreign.pk]):
            with self.subTest(url=url):
                self.assertEqual(self.client.post(url, data).status_code, 404)
                self.assertEqual(list(Repairs.objects.order_by('pk').values()), before)
        for url, data in self._writes([self.own.pk]):
            with self.subTest(url=url):
                self.assertTrue(self.client.post(url, data).json()['result'])
        self.assertFalse(Repairs.objects.filter(pk=self.own.pk).exists())
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(
            reverse('repairs:get-repair-details', args=[self.foreign.pk])).status_code, 200)

    def test_new_repair(self):
        customers, workshops = [], []
        for store in (self.store_a, self.store_b):
            customer = Customers.objects.create(first_name='A', last_name='B')
            customer.store.add(store)
            customers.append(customer)
            workshops.append(Workshops.objects.create(
                store=store, company_name='A', person_name='B', person_surname='C'))
        before = Repairs.objects.count()
        for customer, workshop, ok in ((1, 0, False), (0, 1, False), (0, 0, True)):
            with self.subTest(customer=customer, workshop=workshop):
                response = self.client.post(reverse('repairs:add'), {
                    'customer_id': customers[customer].pk, 'workshop_id': workshops[workshop].pk,
                    'product_type': 'Yüzük', 'price': '1', 'gram': '1'})
                self.assertEqual(response.status_code, 200 if ok else 404)
                self.assertEqual(Repairs.objects.count() - before, 1 if ok else 0)

    def test_gram_and_workshop_reports(self):
        customer = Customers.objects.create(first_name='Eva', last_name='Koch')
        customer.store.add(self.store_a)
        workshop = Workshops.objects.create(store=self.store_a, company_name='Gold Werk', person_name='B', person_surname='C')
        data = {'customer_id': customer.pk, 'workshop_id': workshop.pk, 'product_type': 'ring', 'price': '1',
                'gram': '5,500', 'incoming_gram': '5,250', 'status': 'workshop'}
        self.assertTrue(self.client.post(reverse('repairs:add'), data).json()['result'])
        self.assertTrue(self.client.post(reverse('repairs:add'), {**data, 'incoming_gram': ''}).json()['result'])
        self.assertTrue(self.client.post(reverse('repairs:add'), {**data, 'incoming_gram': '-1'}).json()['error'])
        page = self.client.get(reverse('repairs:gram-report'), {'q': 'koch'})
        totals = page.context['totals']
        self.assertEqual([float(totals[key]) for key in ('count', 'weighed', 'sent', 'net', 'more')], [2, 1, 5.5, -0.25, 0])
        for diff, count in (('less', 1), ('any', 1), ('missing', 1), ('more', 0)):
            self.assertEqual(self.client.get(reverse('repairs:gram-report'), {'q': 'koch', 'diff': diff}).context['totals']['count'], count)
        self.assertEqual(self.client.get(reverse('repairs:gram-report'), {'staff': 'x', 'start': '2026-99-99'}).status_code, 200)
        self.assertEqual(self.client.get(reverse('repairs:gram-report-excel')).status_code, 200)
        Repairs.objects.filter(pk=self.foreign.pk).update(status='workshop')
        RoleDetail.objects.create(role=self.user.role, permission=Permission.objects.get(code='ABC1012D'), status=True)
        report = self.client.get(reverse('workshops:report'))
        self.assertEqual((report.context['count'], float(report.context['gram'])), (2, 11))
        self.assertContains(report, 'Gold Werk')
