"""Mağaza izolasyonu: işlem detayı ve detay penceresi yalnız kendi mağazasında açılır."""
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from apps.process.models import Process
from apps.roles.models import Roles
from apps.stores.models import Company, Stores


class ProcessDetailIsolationTests(TestCase):
    NAMES = ('process:detail', 'process:process_detail', 'process:detail-modal-json')

    @classmethod
    def setUpTestData(cls):
        cls.roles = {c: Roles.objects.create(name=c, category=c) for c in ('STORE', 'SYSTEM', 'CHAMBER')}
        cls.stores = []
        for n in (1, 2):
            store = Stores.objects.create(store_id=f'1000000002{n}', company=Company.objects.create(), title=f'M{n}')
            Process.objects.create(store=store, process_no=f'P{n}', transaction_type='SALE',
                                   process_type='RETAIL', amount=Decimal('10'))
            cls.stores.append(store)

    def _login(self, username, category, **fields):
        user = get_user_model().objects.create_user(
            username=username, password='pw12345', email=f'{username}@test.local')
        user.role = self.roles[category]
        for key, value in fields.items():
            setattr(user, key, value)
        user.save()
        self.client.force_login(user)

    def _assert_status(self, process_no, status):
        for name in self.NAMES:
            with self.subTest(name=name, process_no=process_no):
                self.assertEqual(self.client.get(reverse(name, args=[process_no])).status_code, status)

    def test_store_user_sees_only_own(self):
        self._login('magaza', 'STORE', store=self.stores[0])
        self._assert_status('P1', 200)
        self._assert_status('P2', 404)
        self._assert_status('YOK', 404)

    def test_platform_sees_all(self):
        for username, fields in (('personel', {'is_staff': True}), ('super', {'is_superuser': True})):
            self._login(username, 'SYSTEM', **fields)
            self._assert_status('P1', 200)
            self._assert_status('P2', 200)

    def test_users_without_store_see_nothing(self):
        self._login('baskan', 'CHAMBER', is_staff=True)
        self._assert_status('P1', 404)
