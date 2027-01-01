"""Sol menü: gruplar ve sıra Türkiye sürümüyle aynı, satırlar role göre, tek satır seçili."""
import re

from django.test import RequestFactory
from django.urls import resolve, reverse

from apps.roles.models import Permission, RoleDetail, Roles
from apps.roles.sidebar_menu import SIDEBAR, build_sidebar
from apps.stores.testing import TwoStoreTestCase


class SidebarMenuTests(TwoStoreTestCase):
    permission_codes = ('CHAMBERS_INDEX_VIEW',)

    def _menu(self, user, path='/accounts/profile'):
        request = RequestFactory().get(path)
        request.user, request.resolver_match = type(user).objects.get(pk=user.pk), resolve(path)
        return build_sidebar(request)

    def _keys(self, user):
        return {group.key: [leaf.key for leaf in group.leaves] for group in self._menu(user)}

    def _active(self, user, path):
        return [leaf.key for group in self._menu(user, path) for leaf in group.leaves if leaf.active]

    def _role(self, *codes):
        role = Roles.objects.create(name='Deneme', category='STORE')
        for code in codes:
            RoleDetail.objects.create(role=role, permission=Permission.objects.get(code=code), status=True)
        type(self.user).objects.filter(pk=self.user.pk).update(role=role)

    def test_store_admin_menu(self):
        menu = self._keys(self.user)
        self.assertEqual(list(menu), ['home', 'islemler', 'urun', 'cari', 'magaza', 'finans', 'ayarlar', 'oturum'])
        self.assertEqual(menu['islemler'], ['fast', 'retail', 'wholesale', 'operations'])
        self.assertEqual(menu['urun'], ['products', 'barcoded', 'unbarcoded', 'repairs', 'counts'])
        self.assertEqual(menu['cari'], ['customers', 'suppliers', 'customer_orders', 'custody'])
        self.assertEqual(menu['finans'], ['cashbox', 'income_expense', 'invoices'])
        self.assertEqual(menu['magaza'], ['store_settings', 'store_transfers', 'warehouses', 'workshops'])
        self.assertEqual(menu['ayarlar'], ['supports'])

    def test_platform_groups_are_hidden_from_stores(self):
        self.assertTrue({'admin', 'crm'} <= set(self._keys(self.admin)))
        self.assertFalse({'admin', 'crm'} & set(self._keys(self.user)))

    def test_role_limits_rows_and_empty_groups_disappear(self):
        self._role('ABC1908D')
        self.assertEqual(self._keys(self.user), {'home': ['home'], 'urun': ['unbarcoded'], 'oturum': ['logout']})
        self.assertEqual(self._menu(self.user)[1].leaves[0].url, reverse('bracelets:index'))

    def test_every_visible_row_opens(self):
        for user in (self.user, self.admin):
            self.client.force_login(user)
            for group in self._menu(user):
                for leaf in group.leaves:
                    # İşlem ekranları mağazası olmayan süper yöneticiye kapalıdır
                    if leaf.key == 'logout' or (user == self.admin and group.key == 'islemler'):
                        continue
                    with self.subTest(user=user.username, row=leaf.key):
                        self.assertEqual(self.client.get(leaf.url).status_code, 200)

    def test_one_active_row(self):
        store = self.store_a.pk
        for path, key in (('/accounts/profile', 'home'), ('/process/index', 'operations'),
                          ('/bracelets/index', 'unbarcoded'), (f'/stores/manage/{store}', 'store_settings')):
            with self.subTest(path=path):
                self.assertEqual(self._active(self.user, path), [key])
        for path, key in ((f'/stores/detail/{store}', 'stores'), ('/packages/modules/', 'saas_modules'),
                          ('/leads/applications/', 'lead_applications'), ('/supports/index', 'supports')):
            with self.subTest(path=path):
                self.assertEqual(self._active(self.admin, path), [key])

    def test_same_menu_on_store_and_pos_pages(self):
        links = []
        for name, css in (('customers:index', 'menu-link'), ('transactions-board:retail-index', 'fi-rail-item')):
            html = self.client.get(reverse(name)).content.decode()
            if css == 'menu-link':
                html = html[html.index('id="kt_app_sidebar_menu"'):html.index('<script>', html.index('id="kt_app_sidebar_menu"'))]
            links.append(re.findall(rf'<a[^>]*href="([^"]+)"[^>]*class="{css}|<a class="{css}[^>]*href="([^"]+)"', html))
        self.assertEqual(*([a or b for a, b in found] for found in links))
        self.assertTrue(links[0])

    def test_keys_are_unique(self):
        keys = [leaf.key for group in SIDEBAR for leaf in group.leaves]
        self.assertEqual(len(keys), len(set(keys)))
