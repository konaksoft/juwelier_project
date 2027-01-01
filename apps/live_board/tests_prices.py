"""Canlı ekranın mağaza fiyatları ve herkese açık bağlantısı."""
import json
from decimal import Decimal as D
from unittest.mock import patch

from django.core.cache import cache
from django.urls import reverse

from apps.definitions.categories.models import Categories
from apps.live_board.models import LiveBoardSettings
from apps.products.models import Products
from apps.stores.testing import TwoStoreTestCase


class BoardPriceTests(TwoStoreTestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        patcher = patch('apps.live_board.prices.compute_store_has_tl', return_value=(D('90'), D('100')))
        patcher.start()
        self.addCleanup(patcher.stop)
        category, _new = Categories.objects.get_or_create(name='Ziynet')
        def product(name, store=self.store_a, **fields):
            return Products.objects.create(name=name, store=store, category=category, **{
                'buy_price_hs': D('1'), 'sale_price_hs': D('2'), **fields})
        self.coin, self.second = product('Testmünze'), product('Zweite Münze')
        product('Barkodlu', barcode='B-1')
        product('Hurda parça', is_scrap=True)
        self.foreign = product('Fremd', store=self.store_b)

    def save(self, **body):
        return self.client.post(reverse('live_board:save_board'), json.dumps(body), content_type='application/json')

    def coins(self):
        return self.client.get(reverse('live_board:prices')).json()['sections'].get('coin', [])

    def test_nothing_is_shown_until_the_store_opens_a_section(self):
        self.assertEqual(self.coins(), [])
        self.save(show_coins=True)
        rows = {row['name']: row for row in self.coins()}
        self.assertEqual((rows['Testmünze']['buy'], rows['Testmünze']['sale']), ('90.00', '200.00'))
        for name in ('Barkodlu', 'Hurda parça', 'Fremd'):
            self.assertNotIn(name, rows)

    def test_order_hidden_and_difference_change_only_the_board(self):
        self.save(show_coins=True, items=[
            {'id': str(self.second.pk), 'buy': '', 'sale': '1,50'}, {'id': str(self.coin.pk), 'hidden': True},
            {'id': str(self.foreign.pk)}])
        rows = self.coins()
        self.assertEqual((rows[0]['name'], rows[0]['sale']), ('Zweite Münze', '201.50'))
        self.assertNotIn('Testmünze', [row['name'] for row in rows])
        self.assertEqual(len(LiveBoardSettings.objects.get(store=self.store_a).items), 2)
        self.second.refresh_from_db()
        self.assertEqual(self.second.sale_price_hs, D('2'))

    def test_bad_input_changes_nothing(self):
        for value in ('abc', 'NaN', '1e9'):
            self.assertEqual(self.save(show_coins=True, items=[{'id': str(self.coin.pk), 'sale': value}]).status_code, 400)
        for raw in ('[]', '{', '{"items": [1]}'):
            self.assertEqual(self.client.post(reverse('live_board:save_board'), raw, content_type='application/json').status_code, 400)
        self.assertFalse(LiveBoardSettings.objects.filter(show_coins=True).exists())

    def test_public_link_works_without_login_and_stops_when_closed(self):
        link = self.save(show_coins=True, public='on').json()['public']
        token = LiveBoardSettings.objects.get(store=self.store_a).public_token
        data = reverse('live_board:public_data', args=[token])
        self.client.logout()
        page = self.client.get(link)
        self.assertEqual(page.status_code, 200)
        self.assertNotContains(page, reverse('live_board:board_settings'))
        self.assertTrue(self.client.get(data).json()['sections']['coin'])
        self.assertEqual(self.client.get(reverse('live_board:prices')).status_code, 302)
        self.client.force_login(self.user)
        self.save(public='new')
        self.assertEqual(self.client.get(data).status_code, 404)
        self.assertTrue(self.save(public='on').json()['public'])
        self.save(public='off')
        self.assertIsNone(LiveBoardSettings.objects.get(store=self.store_a).public_token)
        self.assertEqual(self.client.get(link).status_code, 404)

    def test_pages_open(self):
        self.save(show_coins=True, show_gold=True, show_fx=True)
        for name in ('index', 'board_settings'):
            self.assertEqual(self.client.get(reverse(f'live_board:{name}')).status_code, 200)
