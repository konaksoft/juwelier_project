"""İptalde kasa hareketinin geri alınması ve Toptan'da alış tamamlama."""
from decimal import Decimal

from django.urls import reverse

from apps.banking.models import BankAccount, CashboxLedger
from apps.definitions.categories.models import Categories
from apps.process.models import Process
from apps.products.models import Products
from apps.stores.testing import TwoStoreTestCase
from apps.suppliers.models import SupplierLedger, Suppliers


class WholesaleTests(TwoStoreTestCase):
    def setUp(self):
        super().setUp()
        self.register = BankAccount.objects.create(
            store=self.store_a, name='Kasa', account_type='CASH', currency='EUR')
        self.supplier = Suppliers.objects.create(store=self.store_a, company_name='T')
        self.product = Products.objects.create(
            name='Çeyrek', store=self.store_a, category=Categories.objects.create(name='Ziynet'), gram=2)

    def process(self, number, **data):
        return Process.objects.create(**{
            'process_no': number, 'store': self.store_a, 'employee': self.user, 'product': self.product,
            'process_type': 'WHOLESALE', 'transaction_type': 'PURCHASE', 'is_status': 'IN_PROGRESS',
            'piece': 1, 'gram': 0, 'amount': 200, 'price_hs': 2, **data})

    def move(self, number, kind, amount):
        CashboxLedger.objects.create(
            cashbox=self.register, store=self.store_a, process_no=number, movement_type=kind,
            amount=Decimal(amount), currency='EUR', amount_eur_equivalent=Decimal(amount))

    def test_cancel_returns_both_directions_once(self):
        for number, name, data in (('P1', 'cancel_group', {'process_no': 'P1'}), ('P2', 'cancel_row', None)):
            with self.subTest(name=name):
                row = self.process(number, is_status='COMPLETED', product=None, bank_account=self.register)
                self.move(number, 'EXPENSE', 70)
                self.move(number, 'INCOME', 30)
                self.assertEqual(self.register.get_balance(), -40)
                data = data or {'row_id': row.pk}
                for _ in range(2):
                    self.client.post(reverse(f'process:{name}'), data)
                    self.assertEqual(self.register.get_balance(), 0)
                counters = CashboxLedger.objects.filter(process_no=number, parent__isnull=False)
                self.assertEqual(sorted(counters.values_list('movement_type', flat=True)), ['INCOME', 'REVERSAL'])
                self.assertIn(0, counters.values_list('balance_snapshot', flat=True))

    def test_purchase_completes_without_claiming_a_voucher(self):
        row = self.process('T1')
        response = self.client.post(reverse('process:complete-process-wholesale'), {
            'wholesale_process_no': 'T1', 'supplier_id': self.supplier.pk})
        self.assertEqual(response.json(), {
            'result': True, 'message': 'İşlem tamamlandı ve cariye işlendi.', 'invoice_id': None,
            'has_invoice': False})
        row.refresh_from_db()
        self.assertEqual((row.is_status, row.invoice_no), ('COMPLETED', None))
        self.assertTrue(SupplierLedger.objects.filter(supplier=self.supplier, process_no='T1').exists())
