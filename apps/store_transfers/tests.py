"""Şubeler arası para transferi: ret ve kabulde kasa defteri."""
import json
from decimal import Decimal

from django.urls import reverse

from apps.banking.models import BankAccount, CashboxLedger
from apps.store_transfers.models import StoreTransfer
from apps.store_transfers.services import (
    InvalidTransferStateError, StoreTransferService, get_transit_account)
from apps.stores.testing import TwoStoreTestCase


class CashTransferTests(TwoStoreTestCase):
    permission_codes = ('TRANSFER_REJECT', 'TRANSFER_ACCEPT')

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
