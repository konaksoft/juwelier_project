"""Mağaza kullanıcısı yalnız kendi mağazasının rollerini değiştirir."""
from django.urls import reverse

from apps.roles.models import Permission, RoleDetail, Roles
from apps.stores.testing import TwoStoreTestCase


class RoleIsolationTests(TwoStoreTestCase):
    menu_codes = ()
    permission_codes = ('ROLE_MANAGE_VIEW', 'ROLE_MANAGE_ADD', 'ROLES_DETAIL_ROLE', 'ROLES_DELETE',
                        'ROLES_CHANGE_STATUS')

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.own = Roles.objects.create(name='Kendi', category='STORE', store=cls.store_a)
        cls.foreign = Roles.objects.create(name='Yabancı', category='STORE', store=cls.store_b)
        cls.common = Roles.objects.create(name='Genel', category='STORE')
        cls.system = Roles.objects.create(name='Sistem', category='SYSTEM')
        cls.system_permission = Permission.objects.create(code='SISTEM', name='Sistem', is_system_only=True)

    def test_edit(self):
        for role in (self.foreign, self.common, self.system):
            with self.subTest(role=role.name):
                data = {'record_id': role.pk, 'name': 'X'}
                self.assertEqual(self.client.post(reverse('roles:add'), data).status_code, 404)
                self.assertIn(self.client.post(reverse('roles:detail', args=[role.pk]), {'name': 'X'}).status_code,
                              (403, 404))
                for name in ('roles:delete', 'roles:change-status'):
                    response = self.client.post(reverse(name), {'ids[]': [self.own.pk, role.pk]})
                    self.assertEqual(response.status_code, 404)
                before = (role.name, role.is_active, role.is_deleted)
                role.refresh_from_db()
                self.assertEqual((role.name, role.is_active, role.is_deleted), before)

    def test_own_role(self):
        self.client.post(reverse('roles:add'), {'record_id': self.own.pk, 'name': 'Yeni', 'category': 'SYSTEM'})
        self.own.refresh_from_db()
        self.assertEqual((self.own.name, self.own.category, self.own.store), ('Yeni', 'STORE', self.store_a))
        url = reverse('roles:detail', args=[self.own.pk])
        self.assertContains(self.client.get(url), 'Değişiklikleri Kaydet')
        self.assertEqual(self.client.post(url, {
            'name': 'Yeni', 'permission_ids[]': [str(self.system_permission.pk)]}).status_code, 302)
        self.assertFalse(RoleDetail.objects.filter(role=self.own).exists())

    def test_view(self):
        common = self.client.get(reverse('roles:detail', args=[self.common.pk]))
        self.assertEqual(common.status_code, 200)
        self.assertNotContains(common, 'Değişiklikleri Kaydet')
        for role in (self.foreign, self.system):
            self.assertEqual(self.client.get(reverse('roles:detail', args=[role.pk])).status_code, 404)
        rows = self.client.get(reverse('roles:get-all')).json()['data']
        self.assertEqual({r['name']: r['can_edit'] for r in rows}, {'Kendi': True, 'Genel': False})

    def test_role_users_only_own_store(self):
        self.admin.role = self.common
        self.admin.save()
        self.assertEqual(
            self.client.get(reverse('roles:get-users-role', args=[self.common.pk])).json()['data'], [])

    def test_platform_edits_every_role(self):
        self.client.force_login(self.admin)
        for role in (self.foreign, self.common, self.system):
            self.assertEqual(self.client.post(
                reverse('roles:detail', args=[role.pk]), {'name': 'Platform'}).status_code, 302)
            role.refresh_from_db()
            self.assertEqual(role.name, 'Platform')
