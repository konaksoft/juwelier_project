"""Kasa ve banka ekranları rolündeki menüye göre açılır."""
import uuid

from django.urls import reverse

from apps.backups.models import CompanyBackup
from apps.banking.models import BankAccount
from apps.roles.models import Permission, RoleDetail, Roles
from apps.stores.testing import TwoStoreTestCase

CASH, BANK = 'ABC1017D', 'ABC1706D'


class MenuAccessTests(TwoStoreTestCase):
    def _role(self, *codes):
        role = Roles.objects.create(name='Deneme', category='STORE')
        for code in codes:
            RoleDetail.objects.create(role=role, permission=Permission.objects.get(code=code), status=True)
        type(self.user).objects.filter(pk=self.user.pk).update(role=role)

    def _status(self, name, *args, **data):
        url = reverse(name, args=args)
        return (self.client.post(url, data) if data else self.client.get(url)).status_code

    def test_cash_and_bank_menus_are_separate(self):
        account = BankAccount.objects.create(store=self.store_a, name='Kasa', account_type='CASH', currency='EUR')
        cash = (('bank-management:index',), ('bank-management:get_all',), ('bank-management:detail', account.pk))
        bank = (('banking:index',), ('banking:settings',))
        for codes, cash_open, bank_open in (((), False, False), ((CASH,), True, False), ((BANK,), False, True),
                                            ((CASH, BANK), True, True)):
            self._role(*codes)
            for urls, is_open in ((cash, cash_open), (bank, bank_open)):
                for url in urls:
                    with self.subTest(codes=codes, url=url):
                        (self.assertNotEqual if is_open else self.assertEqual)(self._status(*url), 403)

    def test_staff_without_menu_cannot_move_money(self):
        self._role()
        for name in ('approve_payment', 'reject_payment', 'transfer', 'adjustment', 'manual_expense', 'quick_create',
                     'save', 'delete', 'expense_reverse'):
            with self.subTest(name=name):
                self.assertEqual(self._status(f'bank-management:{name}', payment_id=str(uuid.uuid4())), 403)
        self.assertEqual(self._status('process:cancel_row', row_id='1', row_type='PROC'), 403)

    def test_disabled_permission_row_does_not_count(self):
        self._role(CASH)
        RoleDetail.objects.filter(role__name='Deneme').update(status=False)
        self.assertEqual(self._status('bank-management:get_all'), 403)

    def test_admin_without_role(self):
        self.client.force_login(self.admin)
        self.assertEqual(self._status('bank-management:index'), 200)

    def test_chambers_are_platform_only(self):
        self.assertEqual(self._status('chambers:get-all'), 403)
        self.client.force_login(self.admin)
        self.assertEqual(self._status('chambers:index'), 200)


class BackupCompanyTests(TwoStoreTestCase):
    menu_codes = (*TwoStoreTestCase.menu_codes, 'BACKUPS_CREATE')

    def test_other_company_is_hidden(self):
        own, other = (CompanyBackup.objects.create(company=s.company) for s in (self.store_a, self.store_b))
        list_url, status_url = reverse('backups:get-all'), reverse('backups:check_status')
        for store, backup, code in ((self.store_a, own, 200), (self.store_b, other, 404)):
            with self.subTest(code=code):
                self.assertEqual(
                    self.client.get(list_url, {'company_id': store.company_id}).status_code, code)
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(list_url, {'company_id': self.store_b.company_id}).status_code, 200)
        self.client.force_login(self.user)
        self.client.post(reverse('backups:delete'), {'backup_id': other.pk})
        self.assertTrue(CompanyBackup.objects.filter(pk=other.pk).exists())
        self.assertNotIn('COMPLETED', self.client.get(status_url, {'backup_id': other.pk}).content.decode())
