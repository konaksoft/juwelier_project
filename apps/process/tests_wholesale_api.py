"""Toptan işlem ekranının uçları: uçtan uca akış, mağaza izolasyonu ve yetki."""
import json
import tempfile
from unittest.mock import patch

from django.test import override_settings
from django.urls import reverse

from apps.backups.services import BackupService
from apps.crm.packages.models import PackagePermissionMatrix
from apps.process import wholesale_api, wholesale_engine as eng
from apps.process.models import WholesaleReceipt
from apps.process.tests_wholesale_engine import WholesaleTestCase
from apps.roles.models import Permission, RoleDetail
from apps.stores import reset_service
from apps.suppliers.models import SupplierLedger


class ApiTests(WholesaleTestCase):
    permission_codes = ('SUPPLIERS_ADJUSTMENT_CREATE', 'SUPPLIERS_SUPPLIERS_DETAIL')

    def _do(self, action, status=200, **data):
        response = self.client.post(reverse('process:ws-action', args=[action]), json.dumps(data, default=str),
                                    content_type='application/json')
        self.assertEqual(response.status_code, status, response.content[:400])
        return response.json()

    def _get(self, name, *args, **query):
        response = self.client.get(reverse(f'process:ws-{name}', args=args), query)
        self.assertEqual(response.status_code, 200, response.content[:400])
        return response.json()

    def _receipt(self):
        rid = self._do('open', supplier_id=self.sup.pk)['receipt']['id']
        self._do('goods', receipt_id=rid, product_id=self.gram.pk, direction='IN', gram='100', mileage='750')
        self._do('pool', receipt_id=rid, pool='SCRAP', name='14 Ayar', gram='10.5', mileage='585', labor_hs='0.1')
        self._do('pool', receipt_id=rid, pool='BRACELET', name='Reif', gram='20', mileage='916',
                 price_currency='EUR', price='1800', note='n')
        return rid

    def test_flow(self):
        rid = self._receipt()
        draft = self._get('receipt', rid)['receipt']
        self.assertEqual(draft['after'], {'EUR': '-1800', 'HS': '-81.243'})
        self.assertEqual(len(self._get('state')['drafts']), 1)
        done = self._do('complete', receipt_id=rid)
        self.assertEqual(done['receipt']['status'], 'COMPLETED')
        supplier = next(s for s in done['state']['suppliers'] if s['id'] == str(self.sup.pk))
        self.assertEqual(supplier['nets'], {'EUR': '-1800', 'HS': '-81.243'})
        listed = self._get('receipts', supplier=self.sup.pk, q='Reif')
        self.assertEqual((len(listed['data']), listed['summary']['received']), (1, {'EUR': '1800', 'HS': '81.243'}))
        self.assertEqual(self._get('receipts', kind='VIRMAN')['data'], [])
        left = self._get('returnable', supplier=self.sup.pk)['data']
        self.assertEqual({r['left'] for r in left}, {'100', '10.5', '20'})
        self._do('settle', supplier_id=self.sup.pk, axis='EUR', currency='EUR', amount='1800', account_id=self.eur.pk)
        self._do('virman', supplier_id=self.sup.pk, target_id=self.other.pk, items=[{'currency': 'HS', 'amount': '1'}])
        self._do('exchange', supplier_id=self.sup.pk, limited=True, rate='100', amount='1', **{'from': 'HS', 'to': 'EUR'})
        self._do('adjust', supplier_id=self.sup.pk, currency='USD', target='5', side='PAYABLE', note='Abgleich')
        self.assertEqual(self.client.get(reverse('process:ws-export')).status_code, 200)
        for receipt in WholesaleReceipt.objects.all():
            detail = self._get('receipt', receipt.pk)['receipt']
            self.assertContains(self.client.get(reverse('process:ws-print', args=[receipt.pk])), receipt.process_no)
        self.client.logout()
        self.assertContains(self.client.get(detail['share']), detail['no'])
        self.assertEqual(self.client.get(detail['share'][:-2]).status_code, 404)

    def test_profit_code_and_narrow_slip(self):
        buy = self._do('open', supplier_id=self.sup.pk)['receipt']['id']
        self._do('goods', receipt_id=buy, product_id=self.gram.pk, direction='IN', gram='100', mileage='750')
        self._do('complete', receipt_id=buy)
        rid = self._do('open', supplier_id=self.sup.pk)['receipt']['id']
        line = self._do('goods', receipt_id=rid, product_id=self.gram.pk, direction='OUT', gram='10', mileage='760')['receipt']['lines'][0]
        self.assertEqual(line['profit'], {'amount': '0.1', 'unit': 'HS', 'estimate': True})
        done = self._do('complete', receipt_id=rid)['receipt']
        self.assertEqual(done['lines'][0]['profit'], {'amount': '0.1', 'unit': 'HS', 'estimate': False})
        self.assertNotIn('profit', wholesale_api._detail(WholesaleReceipt.objects.get(pk=rid))['lines'][0])
        self.assertRegex(done['code'], r'^A\d{3}$')
        slip = reverse('process:ws-print', args=[rid])
        self.assertContains(self.client.get(slip, {'w': '80'}), 'size: 80mm')
        self.assertNotContains(self.client.get(slip), 'size: 80mm')
        self.assertContains(self.client.get(slip), done['code'])

    def test_invoice_tab(self):
        def deal(*prices, direction='OUT'):
            rid = self._do('open', supplier_id=self.sup.pk)['receipt']['id']
            for price in prices:
                self._do('goods', receipt_id=rid, product_id=self.gram.pk, direction=direction, gram='10', mileage='750',
                         **({'price_currency': 'EUR', 'price': price} if price else {}))
            return self._do('complete', receipt_id=rid)['receipt']['id']

        def tab(rid):
            return self._get('receipt', rid)['receipt']['invoice']

        self.assertEqual(tab(deal(None, None, None, None, direction='IN')), {'state': 'NONE'})
        # Has fiyatlı satırın para tutarı yok: eksik tutarlı taslak önerilmez.
        for prices in ((None,), ('900', None)):
            self.assertEqual({k: v for k, v in tab(deal(*prices)).items() if k != 'state'},
                             {'documents': [], 'can_draft': False, 'unpriced': True})
        rid = deal('900')
        self.assertTrue(tab(rid)['can_draft'])
        receipt = WholesaleReceipt.objects.get(pk=rid)
        self.client.post(reverse('invoices:from-sale'), {'process_no': receipt.process_no})
        shown = tab(rid)
        self.assertNotIn('can_draft', shown)
        self.assertEqual([d['total'] for d in shown['documents']], ['900'])
        self.assertEqual(self.client.get(shown['documents'][0]['url']).status_code, 200)
        with patch('apps.process.wholesale_api.has_menu', return_value=False):
            self.assertEqual(wholesale_api._invoice(self.user, receipt, [{'type': 'SALE', 'cash': False}]), {'state': 'DENIED'})

    def test_pools_groups_and_filters(self):
        rid = self._do('open', supplier_id=self.sup.pk, date='2020-02-03')['receipt']['id']
        good = {'pool': 'SCRAP', 'name': '14 Ayar', 'gram': '10', 'mileage': '585'}
        self._do('pools', 400, receipt_id=rid, items=[good, {**good, 'gram': '0'}])
        self._do('pools', 400, receipt_id=rid, items=[])
        self.assertEqual(self._get('receipt', rid)['receipt']['lines'], [])
        lines = self._do('pools', receipt_id=rid, items=[
            good, {'pool': 'BRACELET', 'name': 'Reif', 'gram': '20', 'mileage': '916', 'labor_hs': '0.5'}])['receipt']['lines']
        self.assertEqual([(x['hs'], x['labor_hs']) for x in lines], [('5.85', '0'), ('18.82', '0.5')])
        # Adetli hurda: adet başı 4 gr × 3 adet, toplam işçilik 0,3 has.
        by_piece = self._do('pool', receipt_id=rid, pool='SCRAP', name='18 Ayar', entry_mode='PIECE', piece=3, gram='4',
                            mileage='750', labor_hs='0.3')['receipt']['lines'][-1]
        self.assertEqual((by_piece['gram'], by_piece['hs']), ('12', '9.3'))
        self._do('pool', 400, receipt_id=rid, pool='SCRAP', name='18 Ayar', entry_mode='PIECE', piece=0, gram='4', mileage='750')
        self._do('remove', line_id=by_piece['id'])
        done = self._do('complete', receipt_id=rid)['receipt']
        self.assertEqual((done['slip_date'], done['group']), ('03.02.2020', 'alis'))
        self._do('goods', 400, receipt_id=rid, product_id=self.gram.pk, direction='OUT', gram='1')
        pay = self._do('settle', supplier_id=self.sup.pk, axis='HS', currency='EUR', rate='100', amount='1',
                       account_id=self.eur.pk)['receipt']
        rows = {g: [r['no'] for r in self._get('receipts', supplier=self.sup.pk, group=g)['data']]
                for g in ('alis', 'satis', 'iade', 'cari', 'bagla', 'wm', '')}
        self.assertEqual(rows, {'alis': [done['no']], 'satis': [], 'iade': [], 'cari': [pay['no']], 'bagla': [],
                                'wm': [done['no']], '': [pay['no'], done['no']]})
        row = self._get('receipts', supplier=self.sup.pk, group='cari')['data'][0]
        self.assertEqual((row['balances'], row['lines'][0]['cash_amount']), ({'HS': ['-24.67', '-23.67']}, '100'))

        def names(**query):
            return {p['name'] for p in self._get('products', **query)['data']}
        self.assertEqual(names(group='BRACELET'), {'Reif'})
        self.assertEqual(len(names(group='SCRAP', stock='1')), 1)
        self.assertEqual(names(group='PLAIN'), {'Gram', 'Coin', 'Uhr'})
        self.assertEqual(names(group='PLAIN', stock='1'), set())

    def test_opening_needs_right(self):
        body = {'supplier_id': self.sup.pk, 'currency': 'EUR', 'amount': '5', 'side': 'PAYABLE'}
        self._do('opening', 400, **body)
        self.assertFalse(self._get('state')['can']['opening'])

    def test_table_permission_code_opens_opening(self):
        """Yetki ekranında verilen kod (SUPPLIERS_SUPPLIER_...) ekranda da geçerlidir."""
        permission = Permission.objects.create(code='SUPPLIERS_SUPPLIER_OPENING_BALANCE_CREATE', name='x', group='suppliers')
        PackagePermissionMatrix.objects.create(package=self.store_a.package, permission=permission, available=True)
        self.assertTrue(self._get('state')['can']['opening'])

    def test_cancel_everything(self):
        rid = self._receipt()
        self._do('cash', receipt_id=rid, settle=True, axis='EUR', currency='EUR', amount='1800', account_id=self.eur.pk)
        self._do('complete', receipt_id=rid)
        self.assertEqual(eng.account_balance(self.eur, 'EUR'), 8200)
        body = self._do('cancel', receipt_id=rid, reason='x')
        self.assertEqual(body['receipt']['status'], 'CANCELED')
        self.assertFalse(SupplierLedger.objects.filter(is_active=True).exists())
        self.assertEqual(eng.account_balance(self.eur, 'EUR'), 10000)

    def test_cancel_one_line_keeps_payment(self):
        rid = self._receipt()
        self._do('cash', receipt_id=rid, settle=True, axis='EUR', currency='EUR', amount='1800', account_id=self.eur.pk)
        lines = self._do('complete', receipt_id=rid)['receipt']['lines']
        self.client.post(reverse('process:cancel_row'), {'row_id': lines[0]['id'], 'row_type': 'PROC'})
        self.assertEqual(eng.account_balance(self.eur, 'EUR'), 8200)
        self.assertEqual(self._get('receipt', rid)['receipt']['status'], 'PARTIAL')
        cash = next(line for line in lines if line['cash'])
        self.client.post(reverse('process:cancel_row'), {'row_id': cash['id'], 'row_type': 'PROC'})
        self.assertEqual(eng.account_balance(self.eur, 'EUR'), 10000)
        self.assertEqual({c: v for c, v in eng.nets(self.sup).items() if v}, {'EUR': -1800, 'HS': eng.dec('0') - eng.dec('6.243')})

    def test_isolation(self):
        self._do('open', 400, supplier_id=self.foreign.pk)
        self._do('settle', 400, supplier_id=self.foreign.pk, axis='EUR', currency='EUR', amount='1', account_id=self.eur.pk)
        self._do('virman', 400, supplier_id=self.sup.pk, target_id=self.foreign.pk, items=[{'currency': 'HS', 'amount': '1'}])
        other = WholesaleReceipt.objects.create(store=self.store_b, process_no='X1', supplier=self.foreign)
        for name in ('goods', 'cash', 'pool', 'complete', 'discard', 'set'):
            self._do(name, 400, receipt_id=other.pk, product_id=self.gram.pk)
        self._do('cancel', 404, receipt_id=other.pk)
        self.assertEqual(self.client.get(reverse('process:ws-receipt', args=[other.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse('process:ws-print', args=[other.pk])).status_code, 404)
        self.assertEqual(self._get('receipts')['data'], [])

    def test_rights(self):
        rid = self._receipt()
        self._do('complete', receipt_id=rid)
        details = RoleDetail.objects.filter(role=self.user.role)
        details.filter(permission__code='ABC1016D').update(status=False)
        self._do('cancel', 400, receipt_id=rid)
        details.filter(permission__code='ABC1017D').update(status=False)
        self._do('settle', 400, supplier_id=self.sup.pk, axis='EUR', currency='EUR', amount='1', account_id=self.eur.pk)
        details.filter(permission__code='ABC1030D').update(status=False)
        self._do('open', 403)
        self.assertEqual(self.client.get(reverse('process:ws-state')).status_code, 403)
        self.client.logout()
        self.assertEqual(self.client.get(reverse('process:ws-state')).status_code, 302)

    def test_other_screens_show_the_receipt(self):
        rid = self._receipt()
        self._do('cash', receipt_id=rid, direction='IN', currency='USD', amount='500', account_id=self.usd.pk)
        done = self._do('complete', receipt_id=rid)['receipt']
        origin = next(r for r in self._get('returnable', supplier=self.sup.pk)['data'] if r['name'] == 'Gram')
        back = self._do('open', supplier_id=self.sup.pk)['receipt']['id']
        self._do('return', receipt_id=back, origin_id=origin['id'], quantity='10')
        returned = self._do('complete', receipt_id=back)['receipt']['no']

        def history(**query):
            rows = self.client.get(reverse('suppliers:get-supplier-process-history'),
                                   {'supplier_id': self.sup.pk, 'length': 50, **query}).json()['data']
            return sorted((r['direction'], r['amount_paid_hs'] or r['amount_paid_tl'],
                           'HS' if r['amount_paid_hs'] else r['amount_unit']) for r in rows)
        self.assertEqual(history(transaction_type='EXIT'), [('EXIT', 7.5, 'HS')])
        self.assertEqual(history(currency='USD'), [('ENTRY', 500, 'USD')])
        self.assertEqual(history(currency='EUR'), [('ENTRY', 1800, 'EUR')])
        self.assertEqual(len(history(currency='HS')), 3)
        balances = self.client.get(reverse('suppliers:get-balances-all'), {'supplier_id': self.sup.pk}).json()['data']
        self.assertEqual({b['currency']: b['net'] for b in balances if b['net']}, {'HS': -73.743, 'EUR': -1800, 'USD': -500})
        for name, query in (('fis-data', {'supplier_id': self.sup.pk}),
                            ('process-detail', {'supplier_id': self.sup.pk, 'process_no': returned})):
            self.assertEqual(self.client.get(reverse(f'suppliers:{name}'), query).status_code, 200, name)
        for no in (done['no'], returned):
            self.assertContains(self.client.get(f'/process/detail/{no}/'), no)
        self.assertEqual(self.client.get(reverse('suppliers:detail', args=[self.sup.pk])).status_code, 200)
        self.assertEqual(self.client.get(reverse('suppliers:download-report', args=[self.sup.pk])).status_code, 200)

    def test_cantaci_uses_store_currency(self):
        self.sup.account_type = 'CANTACI'
        self.sup.save(update_fields=['account_type'])
        self._do('complete', receipt_id=self._receipt())
        rows = self.client.get(reverse('suppliers:cantaci-hareketler'), {'supplier_id': self.sup.pk}).json()['data']
        self.assertEqual(sorted(r['amount_eur'] for r in rows)[-1], 1800)
        self.assertEqual(self.client.get(reverse('suppliers:cantaci-detail', args=[self.sup.pk])).context['net_bakiye_tl'], 1800)
        for kind in ('pdf', 'excel'):
            self.assertEqual(self.client.get(reverse('suppliers:cantaci-export', args=[self.sup.pk]),
                                             {'format': kind}).status_code, 200)

    def test_backup_and_reset_cover_receipts(self):
        rid = self._receipt()
        self._do('complete', receipt_id=rid)
        with tempfile.TemporaryDirectory() as folder, override_settings(MEDIA_ROOT=folder):
            backup = BackupService(self.store_a.company_id).create_backup_zip(include_media=False)
            backup.backup_file.close()
            ok, message = BackupService(self.store_a.company_id).restore_backup(backup.pk, self.admin)
        self.assertTrue(ok, message)
        restored = WholesaleReceipt.objects.get(pk=rid)
        self.assertEqual((restored.status, restored.supplier_id), ('COMPLETED', self.sup.pk))
        self.assertEqual({c: v for c, v in eng.nets(self.sup).items() if v}, {'EUR': -1800, 'HS': -eng.dec('81.243')})
        reset_service.delete_bucket_a(self.store_a)
        self.assertFalse(WholesaleReceipt.objects.exists())
