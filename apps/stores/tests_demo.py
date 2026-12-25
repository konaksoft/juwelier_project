"""Demo mağaza: açma, giriş bilgisi, liste, süre uzatma, süre bitimi ve yetki kapısı."""
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.crm.packages.models import PackagePermissionMatrix, Packages
from apps.roles.models import Permission, RoleDetail, Roles
from apps.stores.models import Company, DemoStoreAccess, DemoStoreExtension, Stores

SEND = 'apps.stores.views.EmailService.send'


class DemoBase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.package = Packages.objects.create(name='Platin', code='platin-test', is_active=True)
        cls.perm = Permission.objects.create(code='PRODUCTS_INDEX_VIEW_T', name='x')
        PackagePermissionMatrix.objects.create(package=cls.package, permission=cls.perm, available=True)
        cls.role = Roles.objects.create(name='Mağaza Admin', category='STORE', is_active=True)
        RoleDetail.objects.create(role=cls.role, permission=Permission.objects.create(code='ABC1001D', name='m'),
                                  status=True)
        users = get_user_model().objects
        cls.admin = users.create_superuser(username='super', password='pw12345', email='super@test.local')
        cls.real_store = Stores.objects.create(store_id='1000000099', company=Company.objects.create(phone='+49301111'),
                                               title='Gerçek', package=cls.package, status='ACTIVE')
        cls.store_user = users.create_user(username='magaza', password='pw12345', email='m@test.local',
                                           store=cls.real_store, role=cls.role)

    def create_demo(self, **extra):
        data = {'first_name': 'Max', 'last_name': 'Mustermann', 'phone': '0151 23456789',
                'business_name': 'Juwelier Test', 'city': 'Berlin', 'duration_days': '14',
                'package_id': str(self.package.pk)}
        data.update(extra)
        self.client.force_login(self.admin)
        with mock.patch(SEND, return_value=True) as send:
            response = self.client.post(reverse('stores:create-demo'), data)
        return response.json(), send


class CreateDemoTests(DemoBase):
    def test_creates_store_user_and_encrypted_credentials(self):
        body, send = self.create_demo(email='max@example.de', username='juwelier.max')
        self.assertTrue(body.get('result'), body)
        store = Stores.objects.get(store_id=body['store_id'])
        self.assertEqual(store.status, 'DEMO')
        self.assertEqual(store.package, self.package)
        self.assertEqual(store.company.country, 'Deutschland')
        user = get_user_model().objects.get(username='juwelier.max')
        self.assertEqual(user.store, store)
        self.assertEqual(user.role, self.role)
        self.assertFalse(user.is_staff or user.is_superuser)
        self.assertTrue(user.check_password(body['password']))
        access = DemoStoreAccess.objects.get(store=store)
        self.assertNotIn(body['password'], access.password_enc)
        self.assertEqual(access.password, body['password'])
        self.assertTrue(access.email_sent)
        send.assert_called_once()
        self.assertEqual(send.call_args.kwargs['context']['password'], body['password'])
        self.assertIn('wa.me/49151', body['whatsapp_url'])

    def test_without_email_no_mail_is_sent_and_username_is_generated(self):
        body, send = self.create_demo()
        self.assertTrue(body.get('result'), body)
        self.assertTrue(body['username'])
        self.assertFalse(body['email_given'])
        send.assert_not_called()

    def test_invalid_username_creates_nothing(self):
        body, _ = self.create_demo(username='Max@Mail')
        self.assertEqual(body.get('field'), 'username')
        self.assertFalse(Stores.objects.filter(status='DEMO').exists())

    def test_taken_username_creates_nothing(self):
        body, _ = self.create_demo(username='magaza')
        self.assertEqual(body.get('field'), 'username')
        self.assertFalse(Stores.objects.filter(status='DEMO').exists())

    def test_same_phone_with_open_demo_is_refused(self):
        self.create_demo()
        body, _ = self.create_demo(business_name='Zweiter')
        self.assertTrue(body.get('error'))
        self.assertEqual(Stores.objects.filter(status='DEMO').count(), 1)

    def test_expired_demo_is_reopened_and_logged(self):
        first, _ = self.create_demo(username='alt.kullanici')
        store = Stores.objects.get(store_id=first['store_id'])
        Stores.objects.filter(pk=store.pk).update(status='EXPIRED', is_active=False,
                                                  demo_expires_at=timezone.now() - timedelta(days=1))
        body, _ = self.create_demo(username='yeni.kullanici')
        self.assertTrue(body.get('result'), body)
        self.assertFalse(body['is_new'])
        self.assertTrue(body['username_ignored'])
        self.assertEqual(body['username'], 'alt.kullanici')
        store.refresh_from_db()
        self.assertEqual(store.status, 'DEMO')
        self.assertTrue(DemoStoreExtension.objects.filter(store=store, action='REACTIVATE').exists())

    def test_store_user_cannot_open_demo(self):
        self.client.force_login(self.store_user)
        with mock.patch(SEND, return_value=True):
            response = self.client.post(reverse('stores:create-demo'), {'phone': '1', 'business_name': 'x'})
        self.assertEqual(response.status_code, 403)
        self.assertFalse(Stores.objects.filter(status='DEMO').exists())


class DemoManagementTests(DemoBase):
    def setUp(self):
        body, _ = self.create_demo(email='max@example.de')
        self.body = body
        self.store = Stores.objects.get(store_id=body['store_id'])

    def test_list_shows_only_demo_stores(self):
        response = self.client.get(reverse('stores:demo-list'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.store.store_id)
        self.assertNotContains(response, self.real_store.store_id)

    def test_store_user_cannot_list_or_read_credentials_or_extend(self):
        self.client.force_login(self.store_user)
        self.assertEqual(self.client.get(reverse('stores:demo-list')).status_code, 403)
        url = reverse('stores:demo-credentials', args=[self.store.pk])
        self.assertEqual(self.client.post(url, {'action': 'show'}).status_code, 403)
        url = reverse('stores:demo-extend', args=[self.store.pk])
        self.assertEqual(self.client.post(url, {'extra_days': '30'}).status_code, 403)

    def test_rotate_changes_password(self):
        url = reverse('stores:demo-credentials', args=[self.store.pk])
        body = self.client.post(url, {'action': 'rotate'}).json()
        self.assertNotEqual(body['password'], self.body['password'])
        user = get_user_model().objects.get(username=self.body['username'])
        self.assertTrue(user.check_password(body['password']))
        self.assertEqual(self.client.post(url, {'action': 'show'}).json()['password'], body['password'])

    def test_resend_mails_again(self):
        url = reverse('stores:demo-credentials', args=[self.store.pk])
        with mock.patch(SEND, return_value=True) as send:
            body = self.client.post(url, {'action': 'resend'}).json()
        self.assertTrue(body['email_sent'])
        send.assert_called_once()

    def test_credentials_refused_for_real_store(self):
        url = reverse('stores:demo-credentials', args=[self.real_store.pk])
        self.assertEqual(self.client.post(url, {'action': 'show'}).status_code, 400)

    def test_extend_open_demo_adds_to_end_date(self):
        old = self.store.demo_expires_at
        body = self.client.post(reverse('stores:demo-extend', args=[self.store.pk]), {'extra_days': '30'}).json()
        self.assertTrue(body.get('result'), body)
        self.store.refresh_from_db()
        self.assertEqual(self.store.demo_expires_at, old + timedelta(days=30))
        self.assertEqual(DemoStoreExtension.objects.filter(store=self.store, action='EXTEND').count(), 1)

    def test_extend_expired_demo_restarts_from_now(self):
        Stores.objects.filter(pk=self.store.pk).update(status='EXPIRED', is_active=False,
                                                       demo_expires_at=timezone.now() - timedelta(days=5))
        body = self.client.post(reverse('stores:demo-extend', args=[self.store.pk]), {'extra_days': '7'}).json()
        self.assertTrue(body.get('result'), body)
        self.store.refresh_from_db()
        self.assertEqual(self.store.status, 'DEMO')
        self.assertTrue(self.store.is_active)
        self.assertGreater(self.store.demo_expires_at, timezone.now() + timedelta(days=6))

    def test_extend_refuses_suspended_and_real_stores(self):
        Stores.objects.filter(pk=self.store.pk).update(status='SUSPENDED')
        url = reverse('stores:demo-extend', args=[self.store.pk])
        self.assertEqual(self.client.post(url, {'extra_days': '7'}).status_code, 400)
        url = reverse('stores:demo-extend', args=[self.real_store.pk])
        self.assertEqual(self.client.post(url, {'extra_days': '7'}).status_code, 400)
        self.assertFalse(DemoStoreExtension.objects.exists())

    def test_extend_rejects_out_of_range_days(self):
        url = reverse('stores:demo-extend', args=[self.store.pk])
        self.assertEqual(self.client.post(url, {'extra_days': '0'}).status_code, 400)
        self.assertEqual(self.client.post(url, {'extra_days': '366'}).status_code, 400)

    def test_menu_item_only_for_platform_admin(self):
        link = reverse('stores:demo-list')
        self.assertContains(self.client.get(reverse('stores:create-demo')), link)
        self.client.force_login(self.store_user)
        from apps.roles.templatetags.role_tags import can_manage_demos
        self.assertFalse(can_manage_demos(self.store_user))
        self.assertTrue(can_manage_demos(self.admin))


class DemoAccessGateTests(DemoBase):
    def setUp(self):
        body, _ = self.create_demo()
        self.store = Stores.objects.get(store_id=body['store_id'])
        self.demo_user = get_user_model().objects.get(username=body['username'])

    def perms(self):
        from apps.roles.decorators import _get_effective_perm_codes
        user = get_user_model().objects.get(pk=self.demo_user.pk)
        return _get_effective_perm_codes(user)

    def test_open_demo_gets_package_permissions(self):
        self.assertIn(self.perm.code, self.perms())

    def test_time_over_demo_gets_no_permissions_and_is_closed(self):
        Stores.objects.filter(pk=self.store.pk).update(demo_expires_at=timezone.now() - timedelta(minutes=1))
        self.assertEqual(self.perms(), set())
        from apps.accounts.middleware import is_store_closed
        self.assertTrue(is_store_closed(get_user_model().objects.get(pk=self.demo_user.pk)))

    def test_login_message_for_expired_demo(self):
        from apps.accounts.views import demo_login_block_reason
        self.assertEqual(demo_login_block_reason(self.demo_user), '')
        Stores.objects.filter(pk=self.store.pk).update(status='EXPIRED')
        self.assertIn('Demo', demo_login_block_reason(get_user_model().objects.get(pk=self.demo_user.pk)))
        self.assertEqual(demo_login_block_reason(self.store_user), '')

    def test_expire_task_marks_time_over_demos(self):
        from apps.stores.tasks import expire_demo_stores_task
        Stores.objects.filter(pk=self.store.pk).update(demo_expires_at=timezone.now() - timedelta(minutes=1))
        result = expire_demo_stores_task()
        self.assertEqual(result['expired_count'], 1)
        self.store.refresh_from_db()
        self.assertEqual(self.store.status, 'EXPIRED')
        self.real_store.refresh_from_db()
        self.assertEqual(self.real_store.status, 'ACTIVE')

    def test_demo_store_sends_no_real_whatsapp(self):
        from apps.whatsapp import services
        with mock.patch.object(services, 'send_meta_template_api') as api:
            ok, code = services.send_whatsapp_template_guarded(
                store=self.store, to='+4915123456789', template='hello_world', return_reason=True)
            self.assertEqual((ok, code), (False, 'DEMO'))
            ok, code = services.send_whatsapp_text_guarded(
                store=self.store, user=None, customer=None, to='+4915123456789', text='hi', return_reason=True)
            self.assertEqual((ok, code), (False, 'DEMO'))
        api.assert_not_called()
