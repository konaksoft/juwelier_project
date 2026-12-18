"""Paket, modül ve platform tanım ekranları yalnız platform yönetimine açıktır."""
import uuid

from django.urls import reverse

from apps.crm.packages.models import PackagePermissionMatrix
from apps.roles.models import Permission
from apps.stores.testing import TwoStoreTestCase


class PackageAccessTests(TwoStoreTestCase):
    def test_store_user_cannot_extend_own_package(self):
        permission = Permission.objects.create(code='YENI_YETKI', name='Yeni')
        package = self.store_a.package
        url = reverse('packages:detail', args=[package.pk])
        data = {'name': 'Ele geçirildi', 'permission_ids[]': [str(permission.pk)]}
        self.assertEqual(self.client.post(url, data).status_code, 403)
        package.refresh_from_db()
        self.assertEqual(package.name, 'Test')
        self.assertFalse(PackagePermissionMatrix.objects.filter(package=package, permission=permission).exists())

    def test_platform_screens(self):
        pages = ('packages:index', 'packages:module-index', 'packages:module-create', 'proposals:index',
                 'leads:index', 'leads:applications', 'contact-forms:index', 'categories:index', 'brands:index',
                 'currencies:index', 'rates:index', 'testimonials:index', 'contracts:index')
        for name in pages:
            with self.subTest(name=name):
                self.client.force_login(self.user)
                self.assertEqual(self.client.get(reverse(name)).status_code, 403)
                self.client.force_login(self.admin)
                self.assertEqual(self.client.get(reverse(name)).status_code, 200)

    def test_every_platform_address_is_closed_to_stores(self):
        """Bu uygulamalara eklenecek yeni bir adres de kapalı olmalıdır."""
        from importlib import import_module
        public = {'contact-page', 'get-categories', 'get-categories-wholesale', 'public_view', 'public_send_sms',
                  'public_confirm', 'download_pdf'}
        for app in ('crm.packages', 'crm.proposals', 'crm.leads', 'contact_forms', 'definitions.categories',
                    'definitions.brands', 'definitions.currencies', 'definitions.rates', 'definitions.contracts',
                    'testimonials'):
            urls = import_module(f'apps.{app}.urls')
            for pattern in urls.urlpatterns:
                if pattern.name in public or pattern.callback.__name__ == 'contact_page':
                    continue
                kwargs = {key: uuid.uuid4() for key in pattern.pattern.converters}
                url = reverse(f'{urls.app_name}:{pattern.name}', kwargs=kwargs)
                with self.subTest(url=url):
                    self.assertEqual(self.client.post(url).status_code, 403)

    def test_transaction_screen_categories_stay_open(self):
        for name in ('categories:get-categories', 'categories:get-categories-wholesale'):
            self.assertEqual(self.client.get(reverse(name)).status_code, 200)


class PackageCodeTests(TwoStoreTestCase):
    def test_name_without_letters_gets_generated_code(self):
        from apps.crm.packages.models import Packages
        self.client.force_login(self.admin)
        response = self.client.post(reverse('packages:add'), {'name': '★★★'})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json().get('error'))
        self.assertTrue(Packages.objects.get(name='★★★').code.startswith('pkg-'))
