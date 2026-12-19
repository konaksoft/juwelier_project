"""Personel yalnız rolünde menüsü açık bölümde işlem yapar; silme, iptal ve rapor Mağaza Yönetimi menüsüne bağlıdır."""
import uuid

from django.urls import NoReverseMatch, reverse

from apps.accounts.models import Users
from apps.process.models import Process
from apps.roles.decorators import has_menu
from apps.roles.models import Permission, RoleDetail, Roles
from apps.roles.sections import GUARDED_READS, MANAGER_VIEWS, VIEW_MENUS, section_allows
from apps.stores.testing import TwoStoreTestCase


def url(name):
    for args in ([], [uuid.uuid4()], [1]):
        try:
            return reverse(name, args=args)
        except NoReverseMatch:
            continue
    raise NoReverseMatch(name)


class SectionTests(TwoStoreTestCase):
    menu_codes = ()

    def staff(self, *menus, store=None):
        role = Roles.objects.create(name='R', category='STORE')
        for code in menus:
            permission, _ = Permission.objects.get_or_create(code=code, defaults={'name': code})
            RoleDetail.objects.create(role=role, permission=permission, status=True)
        user = Users.objects.create_user(username=f'u{uuid.uuid4().hex[:8]}', store=store or self.store_a, role=role)
        self.client.force_login(user)
        return user

    def refused(self, name, method='post'):
        response = getattr(self.client, method)(url(name), headers={'x-requested-with': 'XMLHttpRequest'})
        return response.status_code == 403 and b'rol' in response.content

    def test_names_exist(self):
        for name in {*VIEW_MENUS, *MANAGER_VIEWS, *GUARDED_READS}:
            url(name)

    def test_empty_role_can_do_nothing(self):
        self.staff()
        for name in ('products:add', 'products:delete', 'suppliers:add', 'suppliers:delete', 'customers:add',
                     'customers:cari-collect', 'custody:add', 'bracelets:add', 'scraps:add', 'repairs:add',
                     'workshops:add', 'counts:close-session', 'gold-purchases:template_save', 'process:delete',
                     'process:add-process', 'process:add-wholesale-process', 'process:supplier-cash-payment',
                     'settings:update_config', 'settings:update_label_settings', 'whatsapp:api_send_text',
                     'live_board:live_board_settings_api', 'supports:add'):
            with self.subTest(name=name):
                self.assertTrue(self.refused(name))
        for name in GUARDED_READS:
            with self.subTest(name=name):
                self.assertTrue(self.refused(name, 'get'))

    def test_sales_staff(self):
        user = self.staff('ABC1310D')
        allowed = ('process:add-process', 'process:complete-process', 'process:delete', 'customers:add',
                   'customers:save_debt_collection', 'customers:cari-collect')
        denied = ('process:add-wholesale-process', 'process:supplier-cash-payment', 'process:cancel_group',
                  'customers:delete', 'customers:cari-reverse', 'suppliers:add', 'products:add',
                  'whatsapp:api_send_text', 'custody:add')
        for names, expected in ((allowed, True), (denied, False)):
            for name in names:
                with self.subTest(name=name):
                    self.assertEqual(section_allows(user, name, 'POST'), expected)
        self.assertEqual(self.client.post('/process/goods-entry/', {
            'entry_type': 'SCRAP', 'channel': 'WHOLESALE'}).status_code, 403)

    def test_deleting_needs_both_menus(self):
        for menus, expected in ((('ABC1011D',), False), (('ABC1016D',), False), (('ABC1011D', 'ABC1016D'), True)):
            with self.subTest(menus=menus):
                self.assertEqual(section_allows(self.staff(*menus), 'suppliers:delete', 'POST'), expected)

    def test_only_own_draft_is_deleted(self):
        user = self.staff('ABC1310D')

        def draft(**fields):
            return Process.objects.create(**{
                'store': self.store_a, 'employee': user, 'process_no': uuid.uuid4().hex[:10],
                'transaction_type': 'SALE', 'amount': 1, 'is_status': 'IN_PROGRESS', **fields})

        def delete(process):
            self.client.post(reverse('process:delete'), {'ids[]': [str(process.pk)]})
            process.refresh_from_db()
            return process.is_deleted

        self.assertTrue(delete(draft()))
        self.assertFalse(delete(draft(is_status='COMPLETED')))
        self.assertFalse(delete(draft(employee=self.user)))
        self.staff('ABC1310D', 'ABC1016D')
        self.assertTrue(delete(draft(is_status='COMPLETED')))

    def test_disabled_role_gives_nothing(self):
        user = self.staff('ABC1011D')
        for field, value in (('is_active', False), ('is_deleted', True)):
            Roles.objects.filter(pk=user.role_id).update(is_active=True, is_deleted=False)
            self.assertTrue(has_menu(user, 'ABC1011D'))
            Roles.objects.filter(pk=user.role_id).update(**{field: value})
            self.assertFalse(has_menu(user, 'ABC1011D'))
            self.assertTrue(self.refused('suppliers:add'))

    def test_suspended_store_cannot_read_customers(self):
        self.staff('ABC1015D')
        self.store_a.status = 'SUSPENDED'
        self.store_a.save()
        self.assertEqual(self.client.get(reverse('supports:get-customers')).status_code, 403)

    def test_superuser_is_not_limited(self):
        self.assertTrue(section_allows(self.admin, 'suppliers:delete', 'POST'))
        self.client.force_login(self.admin)
        self.assertFalse(self.refused('suppliers:delete'))
