"""Mağaza izolasyonu: mağaza ve firma detayı yalnız kendi mağazasında açılır."""
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from apps.crm.packages.models import PackagePermissionMatrix, Packages
from apps.roles.models import Permission, RoleDetail, Roles
from apps.settings.models import StoreLabelSettings
from apps.stores.models import Company, Stores


class StoreDetailIsolationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.own = Stores.objects.create(store_id='10000000011', company=Company.objects.create(), title='A')
        cls.sibling = Stores.objects.create(store_id='10000000012', company=cls.own.company, title='A2')
        cls.foreign = Stores.objects.create(store_id='10000000013', company=Company.objects.create(), title='B')
        permission = Permission.objects.create(code='ABC1016D', name='Mağaza Yönetimi')
        cls.roles = {}
        for category in ('STORE', 'SYSTEM', 'CHAMBER'):
            cls.roles[category] = Roles.objects.create(name=category, category=category)
            RoleDetail.objects.create(role=cls.roles[category], permission=permission, status=True)

    def _status(self, name, pk):
        return self.client.get(reverse(name, args=[pk])).status_code

    def _login(self, username, category, **fields):
        user = get_user_model().objects.create_user(
            username=username, password='pw12345', email=f'{username}@test.local')
        user.role = self.roles[category]
        for key, value in fields.items():
            setattr(user, key, value)
        user.save()
        self.client.force_login(user)

    def test_store_user_sees_only_own(self):
        self._login('magaza', 'STORE', store=self.own)
        StoreLabelSettings.objects.filter(store=self.foreign).delete()
        self.assertEqual(self._status('stores:store-detail', self.own.pk), 200)
        self.assertEqual(self._status('stores:detail', self.own.company_id), 200)
        self.assertEqual(self._status('stores:store-detail', self.sibling.pk), 404)
        self.assertEqual(self._status('stores:store-detail', self.foreign.pk), 404)
        self.assertEqual(self._status('stores:detail', self.foreign.company_id), 404)
        self.assertFalse(StoreLabelSettings.objects.filter(store=self.foreign).exists())

    def test_platform_staff_sees_all(self):
        self._login('personel', 'SYSTEM', is_staff=True)
        self.assertEqual(self._status('stores:store-detail', self.foreign.pk), 200)
        self.assertEqual(self._status('stores:detail', self.foreign.company_id), 200)

    def test_chamber_president_is_not_platform_staff(self):
        self._login('baskan', 'CHAMBER', is_staff=True)
        self.assertEqual(self._status('stores:store-detail', self.foreign.pk), 404)
        self.assertEqual(self._status('stores:detail', self.foreign.company_id), 404)

    def _list(self, **params):
        response = self.client.get(reverse('stores:get-all'), params)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['recordsTotal'], len(data['data']))
        return {row['id'] for row in data['data']}

    def _allow_list(self):
        permission = Permission.objects.create(code='STORES_GET_ALL', name='Firma listesi')
        package = Packages.objects.create(name='Test')
        PackagePermissionMatrix.objects.create(package=package, permission=permission, available=True)
        Stores.objects.filter(pk=self.own.pk).update(package=package)
        self.own.refresh_from_db()
        RoleDetail.objects.create(role=self.roles['SYSTEM'], permission=permission, status=True)

    def test_list_shows_store_user_only_own_company(self):
        self._allow_list()
        self._login('liste', 'STORE', store=self.own)
        self.assertEqual(self._list(), {str(self.own.company_id)})
        self.assertEqual(self._list(company_id=self.own.company_id), {str(self.own.pk), str(self.sibling.pk)})
        self.assertEqual(self._list(company_id=self.foreign.company_id), set())

    def test_list_shows_platform_all_companies(self):
        self._allow_list()
        everyone = {str(self.own.company_id), str(self.foreign.company_id)}
        for username, fields in (('personel2', {'is_staff': True}), ('super', {'is_superuser': True})):
            with self.subTest(username=username):
                self._login(username, 'SYSTEM', **fields)
                self.assertEqual(self._list(), everyone)
                self.assertEqual(self._list(company_id=self.foreign.company_id), {str(self.foreign.pk)})
