"""Depo ve gişe: malın dağılımı, geçişler, yetki, sayım, yedek."""
import json
from decimal import Decimal as D

from django.contrib.auth import get_user_model
from django.urls import reverse

from apps.backups.services import BackupService
from apps.banking.models import BankAccount
from apps.counts.models import InventoryCountSession
from apps.process.models import Payment
from apps.process.tests_profit_engine import ProfitTestCase
from apps.roles.models import Permission, RoleDetail, Roles
from apps.stock_management.models import StockLedger
from apps.stock_management.services.stock_service import StockService
from apps.warehouses import stock, transfers
from apps.warehouses.models import Warehouse, WarehouseStock, WarehouseTransfer

NO_STORE_MENU = ('ABC1001D', 'ABC1002D', 'ABC1003D', 'ABC1006D', 'ABC1007D', 'ABC1008D', 'ABC1009D')


class WarehouseCase(ProfitTestCase):
    def setUp(self):
        super().setUp()
        StockService.record_entry(
            product=self.coin, store=self.store_a, quantity_gram=D(20), quantity_pieces=10, reason='PURCHASE',
            ref_type='t', ref_id='C1', unit_cost_hs=D('1.6'), unit_cost_eur=D(160))
        self.save(name='Gişe 1', kind='COUNTER', own_cash='1')
        self.main = Warehouse.objects.get(is_main=True)
        self.counter = Warehouse.objects.get(name='Gişe 1')
        self.till = BankAccount.objects.get(warehouse=self.counter)
        role = Roles.objects.create(name='Verkauf', category='STORE')
        for code in NO_STORE_MENU:
            RoleDetail.objects.create(role=role, permission=Permission.objects.get(code=code), status=True)
        self.clerk = get_user_model().objects.create_user(
            username='gise', password='pw12345', email='gise@test.local', store=self.store_a, role=role)

    def save(self, warehouse=None, **data):
        url = reverse('warehouses:save', args=[warehouse.pk]) if warehouse else reverse('warehouses:create')
        return self.client.post(url, data)

    def move(self, source, target, products=(), cash=()):
        return self.client.post(reverse('warehouses:transfer_create'), {
            'source': source.pk, 'target': target.pk, 'lines': json.dumps({'products': list(products), 'cash': list(cash)})})

    def coins(self, count, source=None, target=None):
        return self.move(source or self.main, target or self.counter, [{'product': str(self.coin.pk), 'pieces': count}])

    def held(self, warehouse, product=None):
        product = product or self.coin
        return stock.quantities(self.store_a, warehouse, [product.pk]).get(product.pk, (D(0), 0))

    def work_in(self, warehouse):
        return self.client.post(reverse('warehouses:choose'), {'warehouse': warehouse.pk})

    def assign(self, *people):
        transfers.set_staff(self.counter, [p.pk for p in people])


class DistributionTests(WarehouseCase):
    def test_goods_start_in_the_main_depot_and_move_without_changing_the_total(self):
        self.assertEqual(self.held(self.main), (D(20), 10))
        ledger = StockLedger.objects.count()
        self.assertTrue(self.coins(4).json()['result'])
        self.assertEqual((self.held(self.main), self.held(self.counter)), ((D(12), 6), (D(8), 4)))
        self.assertEqual((self.stock(self.coin).stock_pieces, StockLedger.objects.count()), (10, ledger))
        answer = self.coins(7)
        self.assertEqual(answer.status_code, 400)
        self.assertIn('Ana Depo', answer.json()['error_msg'])
        self.assertEqual(WarehouseTransfer.objects.count(), 1)

    def test_sale_and_cancel_use_the_working_depot(self):
        self.coins(4)
        self.work_in(self.counter)
        sale = self.deal(self.coin, 'SALE', '170', piece=3, has='1.7')
        self.assertEqual((self.held(self.counter)[1], self.held(self.main)[1]), (1, 6))
        self.assertEqual(StockLedger.objects.get(ref_id=str(sale.pk), direction='OUT').warehouse, self.counter)
        self.work_in(self.main)
        self.cancel(sale)
        self.assertEqual((self.held(self.counter)[1], self.held(self.main)[1]), (4, 6))

    def test_missing_goods_are_named_with_their_place(self):
        self.work_in(self.counter)
        answer = self.client.post(reverse('process:fast-checkout'), {
            'product_id': self.coin.pk, 'operationType': 'SALE', 'piece': 1, 'unit_price': '170', 'sale_price_hs': '1.7',
            'paymentType': 'CASH', 'channel': 'cash', 'bank_account_cash': self.till.pk, 'cash_status': '1'}).json()
        self.assertFalse(answer.get('result'), answer)
        self.assertIn('Ana Depo', json.dumps(answer, ensure_ascii=False))
        self.assertEqual(self.stock(self.coin).stock_pieces, 10)

    def test_barcoded_piece_leaves_from_where_it_lies(self):
        self.move(self.main, self.counter, [{'product': str(self.ring.pk), 'pieces': 1}])
        self.assertEqual(self.held(self.counter, self.ring), (D(10), 1))
        self.deal(self.ring, 'SALE', '700', has='7')
        self.assertFalse(WarehouseStock.objects.filter(product=self.ring).exists())

    def test_purchase_enters_the_working_depot(self):
        self.work_in(self.counter)
        self.deal(self.coin, 'PURCHASE', '150', piece=2, has='1.5')
        self.assertEqual((self.held(self.counter)[1], self.held(self.main)[1]), (2, 10))

    def test_store_without_depots_is_untouched(self):
        self.assertTrue(self.client.post(reverse('warehouses:close', args=[self.counter.pk])).json()['result'])
        self.deal(self.coin, 'SALE', '170', piece=3, has='1.7')
        self.assertFalse(WarehouseStock.objects.exists())
        self.assertNotContains(self.client.get(reverse('warehouses:index')), 'whMoveForm')


class TransferTests(WarehouseCase):
    def test_other_side_accepts_or_rejects(self):
        self.assign(self.clerk)
        self.client.force_login(self.clerk)
        self.assertTrue(self.coins(3).json()['result'])  # talep
        request = WarehouseTransfer.objects.get()
        self.assertEqual((request.status, self.held(self.counter)[1]), ('REQUESTED', 0))
        url = reverse('warehouses:transfer_accept', args=[request.pk])
        self.assertEqual(self.client.post(url).status_code, 400)
        self.client.force_login(self.user)
        self.assertTrue(self.client.post(url).json()['result'])
        self.assertEqual(self.client.post(url).status_code, 400)
        self.assertEqual(self.held(self.counter)[1], 3)
        self.client.force_login(self.clerk)
        self.coins(1, self.counter, self.main)
        sent = WarehouseTransfer.objects.latest('number')
        self.assertEqual((sent.status, self.held(self.counter)[1]), ('SENT', 3))
        self.assertTrue(self.client.post(reverse('warehouses:transfer_close', args=[sent.pk])).json()['result'])
        sent.refresh_from_db()
        self.assertEqual(sent.status, 'CANCELLED')

    def test_cash_moves_as_a_pair_and_comes_back(self):
        Payment.objects.create(process_no='X1', payment_type='CASH', amount=500, is_output=False, bank_account=self.cash)
        line = {'source_account': str(self.cash.pk), 'target_account': str(self.till.pk), 'amount': '120,50'}
        self.assertTrue(self.move(self.main, self.counter, cash=[line]).json()['result'])

        def money():
            found = transfers.balances(self.store_a)
            return found[self.cash.pk]['EUR'], found[self.till.pk]['EUR']

        self.assertEqual(money(), (D('379.50'), D('120.50')))
        self.assertEqual(self.move(self.main, self.counter, cash=[{**line, 'amount': '400'}]).status_code, 400)
        url = reverse('warehouses:transfer_reverse', args=[WarehouseTransfer.objects.get().pk])
        self.assertTrue(self.client.post(url).json()['result'])
        self.assertEqual(self.client.post(url).status_code, 400)
        self.assertEqual(money(), (D(500), D(0)))

    def test_closing_returns_everything_to_the_main_depot(self):
        self.coins(4)
        self.assertTrue(self.client.post(reverse('warehouses:close', args=[self.counter.pk])).json()['result'])
        self.assertEqual(self.held(self.main), (D(20), 10))
        self.till.refresh_from_db()
        self.assertFalse(self.till.is_active)
        self.assertEqual(self.client.post(reverse('warehouses:close', args=[self.main.pk])).status_code, 404)

    def test_broken_input_is_refused(self):
        for lines in ('x', '[]', '{"products": 5}', '{"products": [{"product": "x", "pieces": 1}]}', '{}',
                      json.dumps({'products': [{'product': str(self.coin.pk), 'pieces': '-1'}]})):
            answer = self.client.post(reverse('warehouses:transfer_create'), {
                'source': self.main.pk, 'target': self.counter.pk, 'lines': lines})
            self.assertEqual(answer.status_code, 400, lines)
        self.assertEqual(self.save(name='gişe 1', kind='COUNTER').status_code, 400)
        self.assertEqual(self.save(name='', kind='COUNTER').status_code, 400)


class AccessTests(WarehouseCase):
    def test_staff_sees_only_assigned_depots(self):
        self.client.force_login(self.clerk)
        self.assertEqual(self.client.get(reverse('warehouses:index')).status_code, 403)
        self.assertEqual(self.work_in(self.counter).status_code, 403)
        self.assign(self.clerk)
        page = self.client.get(reverse('warehouses:index'))
        self.assertEqual([c['warehouse'] for c in page.context['cards']], [self.counter])
        self.assertEqual(self.client.get(reverse('warehouses:detail', args=[self.main.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse('warehouses:detail', args=[self.counter.pk])).status_code, 200)
        self.assertEqual(self.save(name='Neu', kind='OTHER').status_code, 403)
        self.assertEqual(self.client.post(reverse('warehouses:close', args=[self.counter.pk])).status_code, 403)

    def test_foreign_depots_are_hidden(self):
        foreign = Warehouse.objects.create(store=self.store_b, name='Fremd', kind='MAIN', is_main=True)
        other = Warehouse.objects.create(store=self.store_b, name='Fremd 2', kind='OTHER')
        self.assertEqual(self.client.get(reverse('warehouses:detail', args=[foreign.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse('warehouses:products'), {'warehouse': foreign.pk}).status_code, 404)
        self.assertEqual(self.move(foreign, other).status_code, 400)
        self.assertEqual(self.work_in(other).status_code, 403)
        transfer = WarehouseTransfer.objects.create(store=self.store_b, number=1, source=foreign, target=other)
        for name in ('transfer_accept', 'transfer_close', 'transfer_reverse'):
            self.assertEqual(self.client.post(reverse(f'warehouses:{name}', args=[transfer.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse('warehouses:transfer_print', args=[transfer.pk])).status_code, 404)

    def test_pages_and_payment_accounts(self):
        self.coins(2)
        for url in (reverse('warehouses:index'), reverse('warehouses:detail', args=[self.main.pk]),
                    reverse('warehouses:detail', args=[self.counter.pk]) + '?day=2020-01-01',
                    reverse('warehouses:transfer_print', args=[WarehouseTransfer.objects.get().pk])):
            self.assertEqual(self.client.get(url).status_code, 200, url)
        found = self.client.get(reverse('warehouses:products'), {'warehouse': self.counter.pk, 'q': 'coi'}).json()
        self.assertEqual([(p['name'], p['pieces']) for p in found['products']], [('Coin', 2)])
        accounts = lambda: [a['name'] for a in self.client.get(  # noqa: E731
            reverse('banking:bank_accounts')).json()['data']]
        self.assertNotIn(self.till.name, accounts())
        self.work_in(self.counter)
        self.assertEqual(accounts()[0], self.till.name)


class CountAndBackupTests(WarehouseCase):
    def test_count_of_one_depot_corrects_that_depot(self):
        self.coins(4)
        start = reverse('counts:start_or_continue_session')
        both = {'scope_type': 'WAREHOUSE', 'scope_filter': json.dumps({'warehouse_ids': [str(self.main.pk), str(self.counter.pk)]})}
        self.assertTrue(self.client.post(start, both).json().get('error'))
        answer = self.client.post(start, {'scope_type': 'WAREHOUSE',
                                          'scope_filter': json.dumps({'warehouse_ids': [str(self.counter.pk)]})}).json()
        session = InventoryCountSession.objects.get(pk=answer['session_id'])
        self.client.post(reverse('counts:quantities'), {f'q_{self.coin.pk}': '3', f'n_{self.coin.pk}': 'fehlt'})
        self.assertEqual(session.items.get().expected, 4)
        self.client.post(reverse('counts:close-session'), {'session_id': session.pk})
        self.client.post(reverse('counts:apply_differences', args=[session.pk]))
        self.assertEqual((self.held(self.counter)[1], self.held(self.main)[1]), (3, 6))
        self.assertEqual(self.stock(self.coin).stock_pieces, 9)

    def test_backup_brings_the_depots_back(self):
        self.assign(self.clerk)
        self.coins(4)
        transfers.reverse(WarehouseTransfer.objects.get(), self.user)
        self.coins(2)
        backup = BackupService(self.store_a.company_id).create_backup_zip(include_media=False)
        ok, message = BackupService(self.store_a.company_id).restore_backup(backup.pk, self.admin)
        self.assertTrue(ok, message)
        self.assertEqual((self.held(self.counter)[1], self.held(self.main)[1]), (2, 8))
        self.assertEqual(WarehouseTransfer.objects.filter(store=self.store_a).count(), 3)
        self.assertEqual(WarehouseTransfer.objects.exclude(reversal_of=None).count(), 1)
        self.assertEqual(BankAccount.objects.get(pk=self.till.pk).warehouse_id, self.counter.pk)
        self.assertEqual(self.counter.staff.count(), 1)
