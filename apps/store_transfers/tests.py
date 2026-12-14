"""Şubeler arası para transferi: ret ve kabulde kasa defteri."""
import json
from decimal import Decimal

from django.urls import reverse

from apps.banking.models import BankAccount, CashboxLedger
from apps.roles.models import Permission, RoleDetail, Roles
from apps.store_transfers.models import StoreTransfer
from apps.store_transfers.services import (
    InvalidTransferStateError, StoreTransferService, TransferError, get_transit_account)
from apps.stores.models import Company, Stores
from apps.stores.testing import TwoStoreTestCase


class CashTransferTests(TwoStoreTestCase):
    permission_codes = (
        'STORE_TRANSFERS_TRANSFER_REJECT_ACTION', 'STORE_TRANSFERS_TRANSFER_ACCEPT_ACTION')

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.store_b.company = cls.store_a.company
        cls.store_b.save()

    def _transfer(self, currency='EUR'):
        # self.user store_a'dadır; hedef şube odur.
        self.source, self.target = (
            BankAccount.objects.create(
                store=store, name=f'{currency} {n}', account_type='CASH', currency=currency)
            for n, store in enumerate((self.store_b, self.store_a)))
        CashboxLedger.objects.create(
            cashbox=self.source, store=self.store_b, movement_type='INCOME', amount=Decimal('500'),
            currency=currency, amount_eur_equivalent=Decimal('500'))
        transfer = StoreTransferService.create_draft(
            source_store=self.store_b, destination_store=self.store_a, items_payload=[{
                'currency': currency, 'amount': '200', 'amount_eur': '200',
                'source_bank_account_id': self.source.id}])
        StoreTransferService.dispatch_transfer(transfer)
        self.assertEqual(self._balances(currency), [300, 200, 0])
        return transfer

    def _balances(self, currency='EUR'):
        transit = get_transit_account(self.store_b, currency)
        return [a.get_balance() for a in (self.source, transit, self.target)]

    def _post(self, action, transfer, **body):
        return self.client.post(
            reverse(f'store_transfers:{action}', args=[transfer.id]), json.dumps(body),
            content_type='application/json').json()

    def test_rejected_money_returns_once(self):
        for currency in ('EUR', 'USD'):
            with self.subTest(currency=currency):
                transfer = self._transfer(currency)
                self.assertTrue(self._post('reject', transfer, reason='test')['result'])
                self.assertEqual(self._balances(currency), [500, 0, 0])
                row = CashboxLedger.objects.get(parent__cashbox=self.source)
                self.assertEqual(row.balance_snapshot, 500)
                self.assertFalse(self._post('reject', transfer, reason='test')['result'])
                self.assertEqual(self._balances(currency), [500, 0, 0])

    def test_stale_second_reject_is_refused(self):
        transfer = self._transfer()
        stale = StoreTransfer.objects.get(pk=transfer.pk)
        StoreTransferService.reject_transfer(transfer, reason='test')
        with self.assertRaises(InvalidTransferStateError):
            StoreTransferService.reject_transfer(stale, reason='test')
        self.assertEqual(self._balances(), [500, 0, 0])

    def test_item_rejected_on_accept_returns(self):
        transfer = self._transfer()
        item = transfer.items.get()
        self.assertTrue(self._post('accept', transfer, partial_decisions={
            str(item.id): {'accept': False, 'reason': 'test'}})['result'])
        self.assertEqual(self._balances(), [500, 0, 0])

    def test_accepted_money_reaches_the_target(self):
        self.assertTrue(self._post('accept', self._transfer())['result'])
        self.assertEqual(self._balances(), [300, 0, 200])


class TransferPermissionTests(TwoStoreTestCase):
    """Sayfa rolden, alt işlemler mağaza paketinden; hepsi kayıtlı yetki adlarıyla."""
    permission_codes = tuple(f'STORE_TRANSFERS_{name}' for name in (
        'TRANSFER_GET_ALL', 'TRANSFER_DESTINATION_STORES', 'TRANSFER_SOURCE_ACCOUNTS',
        'TRANSFER_SOURCE_PRODUCTS', 'TRANSFER_DETAIL', 'TRANSFER_CREATE_ACTION'))

    def test_page_follows_the_role(self):
        page = Permission.objects.create(code='STORE_TRANSFERS_TRANSFER_INDEX', name='x')
        self.user.role = Roles.objects.create(name='Test')
        self.user.save()
        url = reverse('store_transfers:index')
        self.assertEqual(self.client.get(url).status_code, 302)
        detail = RoleDetail.objects.create(role=self.user.role, permission=page, status=True)
        self.assertEqual(self.client.get(url).status_code, 200)
        detail.status = False
        detail.save()
        self.assertEqual(self.client.get(url).status_code, 302)

    def test_actions_follow_the_package_and_the_store(self):
        for name in ('get_all', 'destination_stores', 'source_accounts', 'source_products'):
            with self.subTest(name=name):
                self.assertEqual(self.client.get(reverse(f'store_transfers:{name}')).status_code, 200)
        third = Stores.objects.create(store_id='10000000053', company=Company.objects.create(), title='3')
        other = StoreTransfer.objects.create(
            source_store=self.store_b, destination_store=third, transfer_type='CASH')
        self.assertEqual(
            self.client.get(reverse('store_transfers:detail', args=[other.id])).status_code, 403)
        # Pakette olmayan işlem kapalı kalır.
        self.assertEqual(
            self.client.post(reverse('store_transfers:cancel', args=[other.id])).status_code, 302)


class TransferCompanyTests(TwoStoreTestCase):
    """store_a ve store_b ayrı şirketlerdedir; transfer yalnız aynı şirket içinde yapılır."""
    permission_codes = (
        'STORE_TRANSFERS_TRANSFER_DESTINATION_STORES', 'STORE_TRANSFERS_TRANSFER_CREATE_ACTION')

    def setUp(self):
        super().setUp()
        self.sibling = Stores.objects.create(
            store_id='10000000053', company=self.store_a.company, title='3')
        self.register = BankAccount.objects.create(
            store=self.store_a, name='EUR', account_type='CASH', currency='EUR')
        CashboxLedger.objects.create(
            cashbox=self.register, store=self.store_a, movement_type='INCOME', amount=Decimal('500'),
            currency='EUR', amount_eur_equivalent=Decimal('500'))
        self.item = {'currency': 'EUR', 'amount': '200', 'amount_eur': '200',
                     'source_bank_account_id': str(self.register.id)}

    def _create(self, store, items=None):
        return self.client.post(reverse('store_transfers:create'), json.dumps({
            'destination_store_id': str(store.id), 'dispatch_now': True, 'items': items or [self.item],
        }), content_type='application/json').json()

    def test_list_shows_only_the_same_company(self):
        url = reverse('store_transfers:destination_stores')
        self.assertEqual(
            [s['id'] for s in self.client.get(url).json()['stores']], [str(self.sibling.id)])

    def test_stores_without_company_do_not_match(self):
        Stores.objects.update(company=None)
        self.assertEqual(
            self.client.get(reverse('store_transfers:destination_stores')).json()['stores'], [])
        self.assertFalse(self._create(self.sibling)['result'])

    def test_create_is_limited_to_the_same_company(self):
        self.assertIn('aynı şirketin', self._create(self.store_b)['error_msg'])
        self.assertFalse(StoreTransfer.objects.exists())
        self.assertEqual(self.register.get_balance(), 500)
        self.assertTrue(self._create(self.sibling)['result'])
        self.assertEqual(self.register.get_balance(), 300)

    def test_product_transfer_is_refused_too(self):
        with self.assertRaisesMessage(TransferError, 'aynı şirketin'):
            StoreTransferService.create_draft(
                source_store=self.store_a, destination_store=self.store_b,
                items_payload=[{'item_type': 'STOCK', 'product_id': None, 'quantity_pieces': 1}])

    def test_older_foreign_transfers_can_only_be_rejected(self):
        transfer = StoreTransferService.create_draft(
            source_store=self.store_a, destination_store=self.sibling, items_payload=[self.item])
        StoreTransfer.objects.filter(pk=transfer.pk).update(destination_store=self.store_b)
        transfer = StoreTransfer.objects.get(pk=transfer.pk)
        with self.assertRaisesMessage(TransferError, 'aynı şirketin'):
            StoreTransferService.dispatch_transfer(transfer)
        StoreTransfer.objects.filter(pk=transfer.pk).update(destination_store=self.sibling)
        StoreTransferService.dispatch_transfer(StoreTransfer.objects.get(pk=transfer.pk))
        StoreTransfer.objects.filter(pk=transfer.pk).update(destination_store=self.store_b)
        transfer = StoreTransfer.objects.get(pk=transfer.pk)
        with self.assertRaisesMessage(TransferError, 'aynı şirketin'):
            StoreTransferService.accept_transfer(transfer)
        StoreTransferService.reject_transfer(transfer, reason='test')
        self.assertEqual(self.register.get_balance(), 500)
