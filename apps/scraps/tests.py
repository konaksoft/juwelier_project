"""Hurda: mağaza izolasyonu, atölyeye gönderme, dönüş ve fire."""
from decimal import Decimal as D

from django.urls import reverse

from apps.banking.models import BankAccount
from apps.definitions.categories.models import Categories
from apps.process.models import Process
from apps.reports.position import StorePosition
from apps.scraps.models import Scraps, WorkshopBatch
from apps.scraps.workshop import at_workshop, figures
from apps.stock_management.models import StockSnapshot
from apps.stock_management.services.stock_service import StockService
from apps.workshops.models import Workshops
from apps.products.models import Products
from apps.stores.testing import TwoStoreTestCase


class ScrapsIsolationTests(TwoStoreTestCase):
    permission_codes = ('SCRAPS_CHANGE_STATUS',)

    def test_change_status(self):
        own, foreign = (
            Scraps.objects.create(store=s, created_by=self.user, product=Products.objects.create(name='U', store=s))
            for s in (self.store_a, self.store_b))
        url = reverse('scraps:change-status')
        self.assertEqual(self.client.post(url, {'ids[]': [own.pk, foreign.pk]}).status_code, 404)
        self.assertEqual(Scraps.objects.filter(is_active=True).count(), 2)
        self.assertEqual(Products.objects.filter(name='U', is_active=True).count(), 2)
        self.assertTrue(self.client.post(url, {'ids[]': [own.pk]}).json()['result'])
        own.refresh_from_db()
        self.assertFalse(own.is_active)
        self.client.force_login(self.admin)
        self.assertTrue(self.client.post(url, {'ids[]': [foreign.pk]}).json()['result'])


class WorkshopTests(TwoStoreTestCase):
    def setUp(self):
        super().setUp()
        self.category, _created = Categories.objects.get_or_create(name='Hurda')
        self.pool = Products.objects.create(name='14 Ayar', store=self.store_a, category=self.category, is_scrap=True,
                                            product_mileage=585, material_type='GOLD')
        Scraps.objects.create(product=self.pool, store=self.store_a)
        StockService.record_entry(product=self.pool, store=self.store_a, quantity_gram=D('100'), reason='PURCHASE',
                                  ref_type='scrap_add', ref_id='x', unit_cost_hs=D('0.585'), unit_cost_eur=D('50'))
        self.workshop = Workshops.objects.create(store=self.store_a, company_name='Gold Werk', person_name='A', person_surname='B')
        self.cash = BankAccount.objects.create(store=self.store_a, name='Kasse', currency='EUR', account_type='CASH')

    def call(self, name, *args, status=200, **data):
        response = self.client.post(reverse(f'scraps:{name}', args=args), data)
        self.assertEqual(response.status_code, status, response.content)
        return response.json() if status != 404 else None

    def stock(self, product):
        row = StockSnapshot.objects.filter(product=product, store=self.store_a).first()
        return (row.stock_gram, row.weighted_avg_cost_hs, row.weighted_avg_cost_eur) if row else None

    def send(self, gram='80', status=200, **data):
        self.call('workshop-send', workshop=self.workshop.pk, product=self.pool.pk, gram=gram, status=status, **data)
        return WorkshopBatch.objects.order_by('-number').first()

    def test_melt_with_loss(self):
        self.send('100,001', 400)
        self.assertEqual((WorkshopBatch.objects.count(), self.stock(self.pool)[0]), (0, D('100')))
        batch = self.send(key='k')
        self.send(key='k')
        self.assertEqual((WorkshopBatch.objects.count(), self.stock(self.pool)[0]), (1, D('20')))
        self.assertEqual([row['has'] for row in at_workshop(self.store_a)], [D('46.800')])
        lines = {line.key: line.has for line in StorePosition(self.store_a, self.user).stock_lines()}
        self.assertEqual((lines['workshop'], lines['scrap']), (D('46.800'), D('11.7')))
        # Kısmi dönüş: fire yazılmaz
        self.call('workshop-receive', batch.pk, gram='20', mileage='995')
        batch.refresh_from_db()
        self.assertEqual((batch.status, figures(batch)['open_has']), ('PARTIAL', D('26.900')))
        self.call('workshop-cancel', batch.pk, status=400)
        self.call('workshop-receive', batch.pk, gram='30', mileage='995', status=400)
        self.call('workshop-receive', batch.pk, gram='26', mileage='995', finish='1', labor='75,50', status=400)
        self.call('workshop-receive', batch.pk, gram='26', mileage='995', finish='1', labor='75,50', account=self.cash.pk)
        batch.refresh_from_db()
        self.assertEqual((batch.status, figures(batch)['difference']), ('DONE', D('-1.030')))
        fine = Products.objects.get(name='24 Ayar', store=self.store_a)
        gram, cost_hs, cost_eur = self.stock(fine)
        self.assertEqual((gram, cost_hs, fine.product_mileage), (D('46'), D('0.995'), 995))
        self.assertAlmostEqual(gram * cost_eur, D('4000'), delta=D('0.5'))  # alış maliyeti korunur
        self.assertEqual(self.cash.get_balance('EUR'), D('-75.50'))
        self.call('workshop-receive', batch.pk, gram='1', mileage='995', status=400)
        last = batch.returns.last()
        self.call('workshop-undo', last.pk)
        self.call('workshop-undo', last.pk, status=400)
        batch.refresh_from_db()
        self.assertEqual((batch.status, self.stock(fine)[0], self.cash.get_balance('EUR')), ('PARTIAL', D('20'), 0))
        self.call('workshop-close', batch.pk)
        self.assertEqual(list(at_workshop(self.store_a)), [])
        for name, args in (('workshop', ()), ('workshop-detail', (batch.pk,)), ('records', ()), ('records-excel', ()), ('index', ())):
            self.assertEqual(self.client.get(reverse(f'scraps:{name}', args=args), {'tab': 'all'} if name == 'workshop' else {}).status_code, 200, name)

    def test_return_finds_the_pool_in_another_scrap_category(self):
        """Dönen metal, havuz hangi hurda kategorisindeyse oraya girer; ikinci havuz açılmaz."""
        for name in ('Alt Hurda', 'Hurda Z'):
            category = Categories.objects.create(name=name)
            Products.objects.filter(pk=self.pool.pk).update(category=category)
            batch = self.send('10')
            self.call('workshop-receive', batch.pk, gram='10', mileage='585', pool='14 Ayar', finish='1')
            self.assertEqual(self.stock(self.pool)[0], D('100'), name)
        self.assertEqual(Products.objects.filter(store=self.store_a, name='14 Ayar').count(), 1)

    def test_undo_restores_the_average(self):
        batch = self.send('50')
        self.call('workshop-receive', batch.pk, gram='40', mileage='600', pool='14 Ayar')
        self.assertEqual(self.stock(self.pool)[0], D('90'))
        self.call('workshop-undo', batch.returns.get().pk)
        gram, cost_hs, cost_eur = self.stock(self.pool)
        self.pool.refresh_from_db()
        self.assertEqual((gram, self.pool.product_mileage), (D('50'), 585))
        self.assertAlmostEqual(cost_hs, D('0.585'), delta=D('0.0002'))
        self.assertAlmostEqual(cost_eur, D('50'), delta=D('0.02'))
        self.call('workshop-cancel', batch.pk)
        self.assertEqual(self.stock(self.pool)[0], D('100'))
        self.call('workshop-cancel', batch.pk, status=400)

    def test_other_store_is_404(self):
        batch = self.send()
        WorkshopBatch.objects.update(store=self.store_b)
        for name in ('workshop-receive', 'workshop-close', 'workshop-cancel'):
            self.call(name, batch.pk, status=404)
        self.assertEqual(self.client.get(reverse('scraps:workshop-detail', args=[batch.pk])).status_code, 404)
        self.workshop.store = self.store_b
        self.workshop.save()
        self.send('1', 400)

    def test_records(self):
        Process.objects.create(store=self.store_a, process_no='P1', transaction_type='PURCHASE', product=self.pool, gram=10,
                               price_hs=D('5.85'), amount=500, is_status='COMPLETED')
        Process.objects.create(store=self.store_b, process_no='P2', transaction_type='PURCHASE', product=self.pool, gram=10,
                               price_hs=5, amount=1, is_status='COMPLETED')
        page = self.client.get(reverse('scraps:records'))
        self.assertEqual([(row.process_no, row.mileage) for row in page.context['page'].object_list], [('P1', 585)])
        self.assertEqual(self.client.get(reverse('scraps:records'), {'party': 'customer', 'start': '2026-99-99'}).context['totals']['count'], 0)
