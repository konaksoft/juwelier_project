"""İşlem iptali yalnız kendi mağazasının işleminde çalışır."""
from decimal import Decimal

from django.urls import reverse

from apps.process.models import Process
from apps.stores.testing import TwoStoreTestCase
from apps.suppliers.models import SupplierLedger, Suppliers


class CancelIsolationTests(TwoStoreTestCase):
    permission_codes = ('PROCESS_DELETE',)

    def _make(self, store, no):
        process = Process.objects.create(store=store, process_no=f'P{no}', transaction_type='SALE',
                                         process_type='RETAIL', amount=Decimal('10'), is_status='PENDING')
        supplier = Suppliers.objects.create(store=store, company_name='S')
        ledger = SupplierLedger.objects.create(supplier=supplier, transaction_type='ENTRY', currency='HS',
                                               amount_value=1, process_no=f'OB{no}')
        return process, ledger

    def _state(self, process, ledger):
        process.refresh_from_db()
        ledger.refresh_from_db()
        return process.is_status, process.is_deleted, ledger.is_active

    def _requests(self, process, ledger):
        row, group = reverse('process:cancel_row'), reverse('process:cancel_group')
        return [
            (row, {'row_id': process.pk, 'row_type': 'PROC'}),
            (row, {'row_id': ledger.pk, 'row_type': 'BIND'}),
            (row, {'row_id': ledger.process_no, 'row_type': 'BIND'}),
            (group, {'process_no': process.process_no}),
            (group, {'process_no': ledger.process_no}),
            (reverse('process:delete'), {'ids[]': [process.pk]}),
        ]

    def test_other_store_is_404_and_unchanged(self):
        process, ledger = self._make(self.store_b, 1)
        before = self._state(process, ledger)
        for url, data in self._requests(process, ledger):
            with self.subTest(url=url, data=data):
                self.assertEqual(self.client.post(url, data).status_code, 404)
                self.assertEqual(self._state(process, ledger), before)

    def test_own_store_and_admin_can_cancel(self):
        for user, store in ((self.user, self.store_a), (self.admin, self.store_b)):
            self.client.force_login(user)
            for index in range(6):
                process, ledger = self._make(store, f'{user.pk}{index}')
                before = self._state(process, ledger)
                url, data = self._requests(process, ledger)[index]
                with self.subTest(user=user.username, url=url, index=index):
                    response = self.client.post(url, data)
                    self.assertEqual(response.status_code, 200, response.content[:200])
                    self.assertNotEqual(self._state(process, ledger), before)
