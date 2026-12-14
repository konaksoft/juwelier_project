"""Mağaza izolasyonu: mağaza ve firma detayı yalnız kendi mağazasında açılır."""
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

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
