"""Şube yönetimi ve şube değiştirme."""
from django.urls import reverse

from apps.accounts.models import Users, UserStoreAccess
from apps.accounts.store_context import COOKIE
from apps.banking.models import BankAccount
from apps.roles.models import Roles
from apps.stores.models import Stores
from apps.stores.testing import TwoStoreTestCase


class BranchTests(TwoStoreTestCase):
    def setUp(self):
        super().setUp()
        self.branch = Stores.objects.create(store_id='20000000001', company=self.store_a.company, title='Filiale Mitte',
                                            package=self.store_a.package, parent_store=self.store_a, branch_type='BRANCH')

    def allow(self, store=None, role=None):
        UserStoreAccess.objects.create(user=self.user, store=store or self.branch, role=role, is_primary=False)

    def switch(self, store):
        return self.client.post(reverse('stores:branch-switch'), {'store': str(store.pk)})

    def here(self):
        return self.client.get(reverse('accounts:profile')).wsgi_request.user

    def test_switching_needs_access_and_never_changes_the_stored_user(self):
        self.assertEqual(self.switch(self.branch).status_code, 403)
        weak = Roles.objects.create(name='Schwach', category='STORE')
        self.allow(role=weak)
        self.assertEqual(self.switch(self.branch).status_code, 200)
        user = self.here()
        self.assertEqual((user.store_id, user.role_id, user.home_store_id), (self.branch.pk, weak.pk, self.store_a.pk))
        user.first_name = 'Neu'
        user.save()
        self.assertEqual(user.store_id, self.branch.pk)
        self.user.refresh_from_db()
        self.assertEqual((self.user.first_name, self.user.store_id), ('Neu', self.store_a.pk))
        self.assertNotEqual(self.user.role_id, weak.pk)
        self.assertEqual(self.switch(self.store_a).status_code, 200)
        self.assertEqual(self.here().store_id, self.store_a.pk)

    def test_access_is_checked_on_every_request(self):
        self.allow()
        self.switch(self.branch)
        UserStoreAccess.objects.update(is_active=False)
        self.assertEqual(self.here().store_id, self.store_a.pk)
        UserStoreAccess.objects.update(is_active=True)
        Stores.objects.filter(pk=self.branch.pk).update(status='SUSPENDED')
        self.assertEqual(self.here().store_id, self.store_a.pk)
        self.client.cookies[COOKIE] = f'{self.user.pk}:{self.store_b.pk}'  # imzasız çerez
        self.assertEqual(self.here().store_id, self.store_a.pk)

    def test_other_company_is_never_entered(self):
        self.allow(self.store_b)
        self.assertEqual(self.switch(self.store_b).status_code, 403)

    def test_choice_belongs_to_one_user_and_ends_with_logout(self):
        self.allow()
        self.switch(self.branch)
        other = Users.objects.create_user('zwei', password='x', store=self.store_a, role=self.user.role)
        UserStoreAccess.objects.create(user=other, store=self.branch)
        cookie = self.client.cookies[COOKIE].value
        self.client.force_login(other)
        self.client.cookies[COOKIE] = cookie
        self.assertEqual(self.here().store_id, self.store_a.pk)
        self.client.get(reverse('accounts:logout'))
        self.assertEqual(self.client.cookies[COOKIE].value, '')

    def test_manager_sees_and_edits_own_branches_only(self):
        self.assertContains(self.client.get(reverse('stores:branches')), 'Filiale Mitte')
        self.assertContains(self.client.get(reverse('stores:branch', args=[self.branch.pk])), 'Filiale Mitte')
        url = reverse('stores:branch-edit', args=[self.branch.pk])
        self.assertEqual(self.client.post(url, {'title': 'Nord', 'branch_code': 'N1'}).status_code, 200)
        self.assertEqual(self.client.post(url, {'title': ''}).status_code, 400)
        self.client.post(reverse('stores:branch-toggle', args=[self.branch.pk]), {'active': '0'})
        self.branch.refresh_from_db()
        self.assertEqual((self.branch.title, self.branch.branch_code, self.branch.is_branch_active,
                          self.branch.allows_inbound_transfer), ('Nord', 'N1', False, False))
        foreign = Stores.objects.create(store_id='20000000002', company=self.store_b.company, title='Fremd',
                                        parent_store=self.store_b, branch_type='BRANCH')
        self.assertEqual(self.client.get(reverse('stores:branch', args=[foreign.pk])).status_code, 404)
        self.assertEqual(self.client.post(reverse('stores:branch-edit', args=[foreign.pk]), {'title': 'X'}).status_code, 404)
        self.assertEqual(self.client.get(reverse('stores:branches-of', args=[self.store_b.pk])).status_code, 404)
        self.user.role.roledetail_set.filter(permission__code='ABC1016D').delete()
        self.assertEqual(self.client.get(reverse('stores:branches')).status_code, 403)

    def test_only_the_platform_changes_the_network(self):
        for name, pk in (('add', self.store_a.pk), ('attach', self.store_a.pk), ('detach', self.branch.pk), ('access', self.branch.pk)):
            self.assertEqual(self.client.post(reverse(f'stores:branch-{name}', args=[pk])).status_code, 403, name)

    def test_platform_opens_attaches_and_detaches(self):
        self.client.force_login(self.admin)
        page = self.client.get(reverse('stores:branches-of', args=[self.store_a.pk]))
        self.assertContains(page, 'Filiale Mitte')
        add = reverse('stores:branch-add', args=[self.store_a.pk])
        self.assertEqual(self.client.post(add, {'title': 'Süd', 'branch_type': 'MAIN'}).status_code, 400)
        self.assertFalse(Stores.objects.filter(title='Süd').exists())
        self.assertEqual(self.client.post(add, {'title': 'Süd', 'branch_type': 'BRANCH'}).status_code, 200)
        south = Stores.objects.get(title='Süd')
        self.assertEqual((south.parent_store, south.company, south.package), (self.store_a, self.store_a.company, self.store_a.package))
        self.assertTrue(BankAccount.objects.filter(store=south).exists())
        self.assertTrue(UserStoreAccess.objects.filter(user=self.user, store=south, is_active=True).exists())
        attach = reverse('stores:branch-attach', args=[self.store_a.pk])
        self.assertEqual(self.client.post(attach, {'store': self.store_b.pk, 'branch_type': 'BRANCH'}).status_code, 400)
        self.assertEqual(self.client.post(reverse('stores:branch-detach', args=[south.pk])).status_code, 200)
        self.assertFalse(UserStoreAccess.objects.filter(user=self.user, store=south, is_active=True).exists())
        self.assertEqual(self.client.post(attach, {'store': south.pk, 'branch_type': 'MOBILE'}).status_code, 200)
        south.refresh_from_db()
        self.assertEqual((south.parent_store, south.branch_type), (self.store_a, 'MOBILE'))
        access = reverse('stores:branch-access', args=[south.pk])
        self.assertEqual(self.client.post(access, {'user': self.user.pk, 'active': '0'}).status_code, 200)
        self.assertFalse(UserStoreAccess.objects.filter(user=self.user, store=south, is_active=True).exists())

    def test_records_go_to_the_entered_branch(self):
        self.allow()
        self.switch(self.branch)
        self.assertContains(self.client.get(reverse('stores:branches')), 'data-kp-store="%s"' % self.store_a.pk)
        page = self.client.get(reverse('stores:store-detail', args=[self.branch.pk]))
        self.assertEqual(page.status_code, 200)
