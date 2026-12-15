"""Kullanıcı düzenleme yetkileri: kendi hesabı, mağaza yöneticisi ve platform yönetimi."""
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse

from apps.crm.packages.models import PackagePermissionMatrix, Packages
from apps.roles.models import Permission, RoleDetail, Roles
from apps.stores.models import Company, Stores

Users = get_user_model()


class UserManagementTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        package = Packages.objects.create(name='Test')
        for code in ('ACCOUNTS_DELETE', 'ACCOUNTS_CHANGE_STATUS', 'ACCOUNTS_EMPLOYEE_DETAIL_VIEW'):
            permission = Permission.objects.create(code=code, name=code)
            PackagePermissionMatrix.objects.create(package=package, permission=permission, available=True)
        menu = Permission.objects.create(code='ABC1016D', name='Mağaza Yönetimi')
        cls.store, cls.other = (
            Stores.objects.create(store_id=f'1000000004{n}', company=Company.objects.create(),
                                  title=str(n), package=package) for n in (1, 2))
        cls.manager_role = Roles.objects.create(name='Yönetici', category='STORE')
        RoleDetail.objects.create(role=cls.manager_role, permission=menu, status=True)
        cls.staff_role = Roles.objects.create(name='Personel', category='STORE')
        cls.foreign_role = Roles.objects.create(name='Yabancı', category='STORE', store=cls.other)
        cls.system_role = Roles.objects.create(name='Sistem', category='SYSTEM')
        cls.chamber_role = Roles.objects.create(name='Dernek', category='CHAMBER')
        cls.manager = cls._user('yonetici', cls.store, cls.manager_role)
        cls.staff = cls._user('personel', cls.store, cls.staff_role)
        cls.foreign = cls._user('yabanci', cls.other, cls.staff_role)
        cls.platform = cls._user('konasoft', None, cls.system_role, is_staff=True)
        cls.president = cls._user('baskan', None, cls.chamber_role, is_staff=True)
        cls.admin = cls._user('super', None, None, is_staff=True, is_superuser=True)

    @staticmethod
    def _user(username, store, role, **fields):
        return Users.objects.create_user(username=username, password='eskiSifre1', email=f'{username}@test.local',
                                         store=store, role=role, **fields)

    def _save(self, actor, target=None, **data):
        self.client.force_login(Users.objects.get(pk=actor.pk))
        data.setdefault('email', target.email if target else 'yeni@test.local')
        if target:
            data['record_id'] = target.pk
        return self.client.post(reverse('accounts:add'), data)

    def _password_changed(self, user):
        return Users.objects.get(pk=user.pk).check_password('yeniSifre9')

    def test_who_can_edit_whom(self):
        everyone = {self.manager, self.staff, self.foreign, self.platform, self.admin, self.president}
        allowed = {
            self.staff: {self.staff},
            self.president: {self.president},
            self.manager: {self.manager, self.staff},
            self.platform: everyone - {self.admin},
            self.admin: everyone,
        }
        for actor, targets in allowed.items():
            for target in everyone:
                with self.subTest(actor=actor.username, target=target.username):
                    Users.objects.filter(pk=target.pk).update(password='x')
                    response = self._save(actor, target, password='yeniSifre9')
                    self.assertEqual(response.status_code, 200 if target in targets else 404)
                    self.assertEqual(self._password_changed(target), target in targets)

    def test_store_user_cannot_change_own_role_or_store(self):
        for actor in (self.staff, self.manager):
            for data in ({'role_id': self.system_role.pk}, {'role_id': self.foreign_role.pk},
                         {'role_id': (self.manager_role if actor == self.staff else self.staff_role).pk},
                         {'store_id': self.other.pk}):
                with self.subTest(actor=actor.username, data=data):
                    self.assertEqual(self._save(actor, actor, **data).status_code, 403)
                    fresh = Users.objects.get(pk=actor.pk)
                    self.assertEqual((fresh.role_id, fresh.store_id), (actor.role_id, self.store.pk))

    def test_manager_assigns_only_store_roles(self):
        self.assertEqual(self._save(self.manager, self.staff, role_id=self.system_role.pk).status_code, 403)
        self.assertEqual(self._save(self.manager, self.staff, role_id=self.foreign_role.pk).status_code, 403)
        self.assertEqual(self._save(self.manager, self.staff, role_id=self.manager_role.pk).status_code, 200)
        self.assertEqual(Users.objects.get(pk=self.staff.pk).role_id, self.manager_role.pk)

    def test_new_user(self):
        data = {'username': 'yeni', 'first_name': 'A', 'last_name': 'B', 'role_id': self.staff_role.pk}
        self.assertEqual(self._save(self.staff, **data).status_code, 403)
        self.assertEqual(self._save(self.manager, store_id=self.other.pk, **data).status_code, 403)
        self.assertFalse(Users.objects.filter(username='yeni').exists())
        response = self._save(self.manager, store_id=self.store.pk, **data)
        self.assertEqual(response.json(), {'result': True})
        self.assertEqual(Users.objects.get(username='yeni').store_id, self.store.pk)

    def test_delete_status_two_factor(self):
        fields = {'accounts:delete': 'is_deleted', 'accounts:change-status': 'is_active'}
        for actor, target, ok in ((self.staff, self.manager, False), (self.manager, self.foreign, False),
                                  (self.manager, self.admin, False), (self.manager, self.staff, True)):
            self.client.force_login(Users.objects.get(pk=actor.pk))
            for name, field in fields.items():
                with self.subTest(name=name, actor=actor.username, target=target.username):
                    before = getattr(Users.objects.get(pk=target.pk), field)
                    response = self.client.post(reverse(name), {'ids[]': [target.pk]})
                    self.assertEqual(response.status_code, 200 if ok else 404)
                    self.assertEqual(getattr(Users.objects.get(pk=target.pk), field) != before, ok)
            response = self.client.post(reverse('accounts:change-two-factor', args=[target.pk]))
            self.assertEqual(response.status_code, 200 if ok else 404)

    def test_employee_detail_and_list(self):
        self.client.force_login(self.staff)
        self.assertEqual(self.client.get(reverse('accounts:detail', args=[self.manager.pk])).status_code, 200)
        self.assertEqual(self.client.get(reverse('accounts:detail', args=[self.foreign.pk])).status_code, 404)
        url = reverse('accounts:get-all-accounts', args=[self.store.pk])
        self.assertEqual(self.client.get(url).status_code, 403)
        self.client.force_login(self.manager)
        for store, total in ((self.store, 2), (self.other, 0)):
            url = reverse('accounts:get-all-accounts', args=[store.pk])
            self.assertEqual(self.client.get(url).json()['recordsTotal'], total)

    def test_platform_staff_screens(self):
        data = {'username': 'sahte', 'email': 'sahte@test.local', 'role_id': self.system_role.pk, 'password': 'yeniSifre9'}
        for actor, status in ((self.staff, 403), (self.manager, 403), (self.president, 403), (self.platform, 200)):
            with self.subTest(actor=actor.username):
                self.client.force_login(Users.objects.get(pk=actor.pk))
                self.assertEqual(self.client.get(reverse('accounts:staffs-index')).status_code, status)
                self.assertEqual(self.client.post(reverse('accounts:staffs-add'), data).status_code, status)
                self.assertEqual(Users.objects.filter(username='sahte').exists(), status == 200)
        self.client.force_login(self.manager)
        for name in ('accounts:staffs-delete', 'accounts:staffs-change-status'):
            self.assertEqual(self.client.post(reverse(name), {'ids[]': [self.admin.pk]}).status_code, 403)

    def test_only_manager_changes_roles(self):
        data = {'user_id': self.staff.pk, 'role_id': self.manager_role.pk}
        for actor, status in ((self.staff, 403), (self.manager, 200)):
            self.client.force_login(Users.objects.get(pk=actor.pk))
            response = self.client.post(reverse('stores:store-personnel-change-role'), data)
            self.assertEqual(response.status_code, status)
            self.assertEqual(Users.objects.get(pk=self.staff.pk).role_id == self.manager_role.pk, status == 200)

    def test_user_table(self):
        params = {'draw': 1, 'start': 0, 'length': 25, 'search[value]': '',
                  'order[0][column]': 0, 'order[0][dir]': 'asc', 'columns[0][data]': 'username'}

        def names(actor, **extra):
            self.client.force_login(Users.objects.get(pk=actor.pk))
            data = self.client.get(reverse('accounts:get-all'), {**params, **extra}).json()['data']
            return [row['username'] for row in data]

        self.assertEqual(names(self.admin), ['baskan', 'konasoft', 'super'])
        self.assertEqual(names(self.admin, **{'search[value]': 'KONA'}), ['konasoft'])
        self.assertEqual(names(self.staff), [])
        self.assertEqual(names(self.president), ['baskan'])


class LoginLimitTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = Users.objects.create_user(username='kisi', password='dogruSifre1', email='kisi@test.local')

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    def _token(self, password):
        return self.client.post('/api/auth/token/', {'username': 'kisi', 'password': password}).status_code

    def _login(self, code='123456'):
        """Parola adımı; kod e-postası gönderilmiş sayılır."""
        with patch('apps.accounts.views.random_string', return_value=code), \
                patch('apps.accounts.views.EmailService') as mail:
            mail._get_store_config.return_value = None
            return self.client.post(reverse('login'), {'username': 'kisi', 'password': 'dogruSifre1'})

    def _code(self, code):
        self.client.post(reverse('login'), {'token': '1', 'code': code})
        return '_auth_user_id' in self.client.session

    def _enable_two_factor(self):
        self.user.activate_2fa = True
        self.user.save()

    def test_api_token(self):
        self.assertEqual(self._token('dogruSifre1'), 200)
        for _ in range(5):
            self.assertEqual(self._token('yanlis'), 400)
        self.assertEqual(self._token('dogruSifre1'), 429)
        Users.objects.update(blocked_until=None)
        self.assertEqual(self._token('dogruSifre1'), 200)

    def test_api_token_ip_limit(self):
        for n in range(20):
            self.client.post('/api/auth/token/', {'username': f'yok{n}', 'password': 'x'})
        self.assertEqual(self._token('dogruSifre1'), 429)

    def test_api_token_does_not_skip_two_factor(self):
        self._enable_two_factor()
        self.assertEqual(self._token('dogruSifre1'), 403)

    def test_login_without_two_factor(self):
        self._login()
        self.assertIn('_auth_user_id', self.client.session)

    def test_two_factor(self):
        self._enable_two_factor()
        self.assertFalse(self._code('123456'))  # parola adımı olmadan
        response = self._login()
        self.assertContains(response, 'code_1')
        self.assertNotContains(response, '123456')
        self.assertNotIn('_auth_user_id', self.client.session)
        self.assertFalse(self._code('000000'))
        self.assertFalse(self._code('123456'))  # yanlış denemeden sonra kod geçersiz
        self._login()
        self.assertTrue(self._code('123456'))

    def test_two_factor_guessing_is_limited(self):
        self._enable_two_factor()
        for _ in range(5):
            self._login()
            self.assertFalse(self._code('000000'))
        self.assertRedirects(self._login(), reverse('login'))
        self.assertFalse(self._code('123456'))

    def test_two_factor_code_expires(self):
        self._enable_two_factor()
        with patch('apps.accounts.views.TWO_FACTOR_SECONDS', -1):
            self._login()
        self.assertFalse(self._code('123456'))
