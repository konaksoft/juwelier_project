"""Toptan işlem kuralları: her işlem cari, kasa ve stoğu birlikte yazar; iptal hepsini geri alır."""
from decimal import Decimal as D

from django.core.exceptions import ValidationError
from django.test import RequestFactory

from apps.banking.models import BankAccount
from apps.definitions.categories.models import Categories
from apps.process import wholesale_engine as eng
from apps.process.models import Payment, Process, WholesaleReceipt
from apps.process.wholesale_api import _bindings
from apps.products.models import Products
from apps.stock_management.models import StockSnapshot
from apps.stores.testing import TwoStoreTestCase
from apps.suppliers.models import SupplierLedger, Suppliers


class WholesaleTestCase(TwoStoreTestCase):
    """Kendi mağazasında ürün, iki tedarikçi, euro ve döviz kasası; bir de yabancı tedarikçi."""
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        gold = Categories.objects.create(name='Altın')
        cls.gram = Products.objects.create(name='Gram', store=cls.store_a, category=gold, currency='HS',
                                           is_gram_bullion=True, product_mileage=D('750'))
        cls.coin = Products.objects.create(name='Coin', store=cls.store_a, category=gold, currency='HS', gram=D('7'),
                                           is_gram_bullion=False)
        cls.watch = Products.objects.create(name='Uhr', store=cls.store_a, category=gold, material_type='WATCH',
                                            is_gram_bullion=False)
        cls.sup, cls.other = (Suppliers.objects.create(store=cls.store_a, company_name=n) for n in 'AB')
        cls.foreign = Suppliers.objects.create(store=cls.store_b, company_name='X')
        cls.eur, cls.usd = (BankAccount.objects.create(store=cls.store_a, name=c, account_type='CASH', currency=c)
                            for c in ('EUR', 'FX'))
        cls._fund(cls.eur, 10000)

    @classmethod
    def _fund(cls, account, amount):
        Payment.objects.create(process_no='FUND', payment_type='CASH', amount=amount, is_output=False,
                               bank_account=account, is_approved=True)


class EngineTests(WholesaleTestCase):
    def _draft(self, supplier=None):
        return eng.new_receipt(store=self.store_a, user=self.user, supplier=supplier or self.sup,
                               kind=WholesaleReceipt.Kind.GOODS)

    def _buy(self, **data):
        receipt = self._draft()
        eng.add_goods(receipt.pk, user=self.user, data={
            'product_id': self.gram.pk, 'direction': 'IN', 'gram': '100', 'mileage': '750', **data})
        return eng.complete(receipt.pk, user=self.user)

    def _nets(self, supplier=None):
        return {c: v for c, v in eng.nets(supplier or self.sup).items() if v}

    def _stock(self, product=None):
        snap = StockSnapshot.objects.filter(product=product or self.gram, store=self.store_a).first()
        return (snap.stock_gram, snap.stock_pieces) if snap else (D(0), 0)

    def _cash(self, account=None, currency='EUR'):
        return eng.account_balance(account or self.eur, currency)

    def _cancel(self, receipt):
        request = RequestFactory().post('/')
        request.user = self.user
        receipt.refresh_from_db()
        return eng.cancel(receipt, request=request, reason='test')

    def _fails(self, call, *args, **kwargs):
        before = (SupplierLedger.objects.count(), Payment.objects.count(), Process.objects.count())
        with self.assertRaises(ValidationError):
            call(*args, **kwargs)
        self.assertEqual(before, (SupplierLedger.objects.count(), Payment.objects.count(), Process.objects.count()))

    def test_purchase_and_cancel(self):
        receipt = self._buy(labor_mileage='20')
        self.assertEqual(self._nets(), {'HS': D('-77')})
        self.assertEqual(self._stock()[0], D('100'))
        self.assertEqual(receipt.status, 'COMPLETED')
        canceled = self._cancel(receipt)
        self.assertEqual((self._nets(), self._stock()[0], canceled.status), ({}, D('0'), 'CANCELED'))
        with self.assertRaises(ValidationError):
            self._cancel(receipt)

    def test_barcoded_piece_without_stock_gram(self):
        """Perakende iadesi parçayı 0 gramla geri koyar; parça yine de tedarikçiye verilebilir."""
        ring = Products.objects.create(name='Ring', store=self.store_a, category=self.gram.category, currency='HS',
                                       gram=D('13'), product_mileage=D('585'), barcode='R1', is_gram_bullion=False)
        goods = {'product_id': ring.pk, 'direction': 'OUT', 'piece': 1, 'unit_hs': '7.605'}
        StockSnapshot.objects.create(product=ring, store=self.store_a, stock_gram=0, stock_pieces=1)
        receipt = self._draft()
        eng.add_goods(receipt.pk, user=self.user, data=goods)
        eng.complete(receipt.pk, user=self.user)
        self.assertEqual((self._stock(ring), self._nets()['HS'] > 0), ((D('0'), 0), True))
        self._cancel(receipt)
        self.assertEqual((self._stock(ring), self._nets()), ((D('0'), 1), {}))

    def test_sale_seals_profit(self):
        self._buy()
        receipt = self._draft()
        eng.add_goods(receipt.pk, user=self.user, data={
            'product_id': self.gram.pk, 'direction': 'OUT', 'gram': '40', 'mileage': '760'})
        eng.complete(receipt.pk, user=self.user)
        self.assertEqual(self._nets(), {'HS': D('-44.6')})
        self.assertEqual(self._stock()[0], D('60'))
        self.assertEqual(Process.objects.get(process_no=receipt.process_no).cost_amount_hs, D('30'))
        self._cancel(receipt)
        self.assertEqual((self._nets(), self._stock()[0]), ({'HS': D('-75')}, D('100')))

    def test_coin_cost_is_per_piece(self):
        for direction, piece, unit in (('IN', '3', '6.45'), ('OUT', '1', '7')):
            receipt = self._draft()
            eng.add_goods(receipt.pk, user=self.user, data={
                'product_id': self.coin.pk, 'direction': direction, 'piece': piece, 'unit_hs': unit})
            eng.complete(receipt.pk, user=self.user)
        self.assertEqual(Process.objects.get(process_no=receipt.process_no).cost_amount_hs, D('6.45'))

    def test_priced_goods_seal_profit(self):
        def trade(direction, piece, price):
            receipt = self._draft()
            eng.add_goods(receipt.pk, user=self.user, data={
                'product_id': self.watch.pk, 'direction': direction, 'piece': piece,
                'price_currency': 'EUR', 'price': price})
            eng.complete(receipt.pk, user=self.user)
            return Process.objects.get(process_no=receipt.process_no)
        trade('IN', '2', '3000')
        trade('IN', '1', '1800')
        sold = trade('OUT', '1', '2000')
        self.assertEqual((sold.cost_amount_eur, sold.gross_profit, sold.net_profit), (D('1600'), D('400'), D('400')))

    def test_priced_in_currency(self):
        receipt = self._draft()
        eng.add_goods(receipt.pk, user=self.user, data={
            'product_id': self.watch.pk, 'direction': 'IN', 'piece': '2', 'price_currency': 'EUR', 'price': '3000'})
        eng.add_goods(receipt.pk, user=self.user, data={
            'product_id': self.coin.pk, 'direction': 'IN', 'piece': '3', 'unit_hs': '6.45'})
        eng.complete(receipt.pk, user=self.user)
        self.assertEqual(self._nets(), {'EUR': D('-3000'), 'HS': D('-19.35')})
        self.assertEqual((self._stock(self.watch)[1], self._stock(self.coin)[1]), (2, 3))
        draft = self._draft()
        self._fails(eng.add_goods, draft.pk, user=self.user,
                    data={'product_id': self.watch.pk, 'direction': 'IN', 'piece': '1'})

    def test_return_keeps_original_rate(self):
        bought = self._buy()
        origin = Process.objects.get(process_no=bought.process_no)
        receipt = self._draft()
        eng.add_return(receipt.pk, user=self.user, data={'origin_id': origin.pk, 'quantity': '30'})
        self._fails(eng.add_return, receipt.pk, user=self.user, data={'origin_id': origin.pk, 'quantity': '71'})
        eng.complete(receipt.pk, user=self.user)
        self.assertEqual((self._nets(), self._stock()[0]), ({'HS': D('-52.5')}, D('70')))
        with self.assertRaises(ValidationError):
            self._cancel(bought)
        self._cancel(receipt)
        self.assertEqual((self._nets(), self._stock()[0]), ({'HS': D('-75')}, D('100')))
        self._cancel(bought)
        self.assertEqual(self._nets(), {})

    def test_settle(self):
        self._buy()
        pay = {'axis': 'HS', 'currency': 'EUR', 'rate': '100', 'amount': '25', 'account_id': self.eur.pk, 'key': 'k1'}
        receipt = eng.settle(user=self.user, supplier=self.sup, data=pay)
        self.assertEqual(eng.settle(user=self.user, supplier=self.sup, data=pay).pk, receipt.pk)
        self.assertEqual((self._nets(), self._cash()), ({'HS': D('-50')}, D('7500')))
        for bad in ({'amount': '51'}, {'direction': 'IN'}, {'rate': '0'}, {'amount': 'NaN'}, {'rate': '900', 'amount': '49'},
                    {'account_id': 'x'}, {'axis': 'USD'}):
            with self.subTest(bad):
                self._fails(eng.settle, user=self.user, supplier=self.sup, data={**pay, 'key': 'k2', **bad})
        self._cancel(receipt)
        self.assertEqual((self._nets(), self._cash()), ({'HS': D('-75')}, D('10000')))

    def test_foreign_currency_cash(self):
        receipt = self._draft()
        eng.add_cash(receipt.pk, user=self.user, data={
            'direction': 'IN', 'currency': 'USD', 'amount': '1000', 'account_id': self.usd.pk})
        eng.complete(receipt.pk, user=self.user)
        self.assertEqual((self._nets(), self._cash(self.usd, 'USD')), ({'USD': D('-1000')}, D('1000')))
        paid = eng.settle(user=self.user, supplier=self.sup, data={
            'axis': 'USD', 'currency': 'USD', 'amount': '400', 'account_id': self.usd.pk})
        self.assertEqual((self._nets(), self._cash(self.usd, 'USD')), ({'USD': D('-600')}, D('600')))
        self._cancel(paid)
        self._cancel(receipt)
        self.assertEqual((self._nets(), self._cash(self.usd, 'USD')), ({}, D('0')))

    def test_collect_now(self):
        receipt = self._draft()
        eng.add_cash(receipt.pk, user=self.user, data={
            'direction': 'OUT', 'currency': 'EUR', 'amount': '900', 'account_id': self.eur.pk,
            'collect': {'currency': 'USD', 'rate': '1.1', 'account_id': self.usd.pk}})
        eng.complete(receipt.pk, user=self.user)
        self.assertEqual(self._nets(), {})
        self.assertEqual((self._cash(), self._cash(self.usd, 'USD')), (D('9100'), D('990')))

    def test_pay_inside_receipt(self):
        receipt = self._draft()
        eng.add_goods(receipt.pk, user=self.user, data={
            'product_id': self.gram.pk, 'direction': 'IN', 'gram': '100', 'mileage': '750'})
        cash = {'settle': True, 'axis': 'HS', 'currency': 'EUR', 'rate': '100', 'amount': '75', 'account_id': self.eur.pk}
        self._fails(eng.add_cash, receipt.pk, user=self.user, data={**cash, 'amount': '76'})
        eng.add_cash(receipt.pk, user=self.user, data=cash)
        eng.complete(receipt.pk, user=self.user)
        self.assertEqual((self._nets(), self._cash()), ({}, D('2500')))
        self._cancel(receipt)
        self.assertEqual((self._nets(), self._cash(), self._stock()[0]), ({}, D('10000'), D('0')))

    def test_convert_and_binding(self):
        self._buy()
        data = {'from': 'HS', 'to': 'EUR', 'rate': '100', 'amount': '75', 'limited': True}
        self._fails(eng.exchange, user=self.user, supplier=self.sup, data={**data, 'amount': '80'})
        receipt = eng.exchange(user=self.user, supplier=self.sup, data=data)
        self.assertEqual(self._nets(), {'EUR': D('-7500')})
        self._cancel(receipt)
        self.assertEqual(self._nets(), {'HS': D('-75')})
        bound = eng.exchange(user=self.user, supplier=self.other, data={
            'from': 'EUR', 'to': 'HS', 'fixed': 'to', 'amount': '995', 'rate': '100000', 'unit': 'kg',
            'factor': '0.995', 'side': 'RECEIVABLE'})
        self.assertEqual(self._nets(self.other), {'EUR': D('-100000'), 'HS': D('995')})
        self._cancel(bound)
        self.assertEqual(self._nets(self.other), {})

    def test_virman(self):
        self._buy()
        items = [{'currency': 'HS', 'amount': '30'}]
        receipt = eng.virman(user=self.user, source=self.sup, target=self.other, data={'items': items})
        self.assertEqual((self._nets(), self._nets(self.other)), ({'HS': D('-45')}, {'HS': D('-30')}))
        for bad in ([{'currency': 'HS', 'amount': '46'}], items * 2, []):
            self._fails(eng.virman, user=self.user, source=self.sup, target=self.other, data={'items': bad})
        self._fails(eng.virman, user=self.user, source=self.sup, target=self.sup, data={'items': items})
        self._cancel(receipt)
        self.assertEqual((self._nets(), self._nets(self.other)), ({'HS': D('-75')}, {}))

    def test_adjust(self):
        self._buy()
        eng.adjust(user=self.user, supplier=self.sup, data={
            'currency': 'HS', 'target': '10', 'side': 'RECEIVABLE', 'note': 'Sayım'})
        self.assertEqual(self._nets(), {'HS': D('10')})
        self._fails(eng.adjust, user=self.user, supplier=self.sup, data={'currency': 'HS', 'target': '5'})
        eng.adjust(user=self.user, supplier=self.sup, data={
            'currency': 'HS', 'mode': 'effect', 'amount': '4', 'side': 'PAYABLE', 'note': 'Fark'})
        self.assertEqual(self._nets(), {'HS': D('6')})
        zero = eng.adjust(user=self.user, supplier=self.sup, data={'currency': 'HS', 'mode': 'zero', 'note': 'Kapat'})
        self.assertEqual(self._nets(), {})
        self._cancel(zero)
        self.assertEqual(self._nets(), {'HS': D('6')})

    def test_opening_once_per_currency(self):
        data = {'currency': 'HS', 'amount': '12', 'side': 'PAYABLE'}
        receipt = eng.opening(user=self.user, supplier=self.sup, data=data)
        self.assertEqual((receipt.kind, self._nets()), ('OPENING', {'HS': D('-12')}))
        self._fails(eng.opening, user=self.user, supplier=self.sup, data=data)
        self._fails(eng.opening, user=self.user, supplier=self.sup, data={**data, 'currency': 'EUR', 'amount': '0'})
        eng.opening(user=self.user, supplier=self.sup, data={**data, 'currency': 'EUR', 'side': 'RECEIVABLE'})
        eng.opening(user=self.user, supplier=self.other, data=data)
        self._cancel(receipt)
        self.assertEqual(self._nets(), {'EUR': D('12')})
        eng.opening(user=self.user, supplier=self.sup, data=data)
        self.assertEqual(self._nets(), {'HS': D('-12'), 'EUR': D('12')})

    def test_slip_date_is_only_the_document_date(self):
        receipt = self._draft()
        for bad in ('2999-01-01', '31.12.2020'):
            with self.assertRaises(ValidationError):
                eng.set_slip_date(receipt, bad)
        eng.set_slip_date(receipt, '2020-02-03')
        receipt.save()
        eng.add_goods(receipt.pk, user=self.user, data={'product_id': self.gram.pk, 'direction': 'IN', 'gram': '5'})
        done = eng.complete(receipt.pk, user=self.user)
        self.assertEqual((done.meta['slip_date'], done.created_at.date() == eng.timezone.now().date()), ('2020-02-03', True))
        self.assertEqual(Process.objects.get(process_no=done.process_no).date.date(), done.created_at.date())

    def test_labor_and_binding(self):
        receipt = self._draft()
        line = eng.add_goods(receipt.pk, user=self.user, data={
            'product_id': self.gram.pk, 'direction': 'IN', 'gram': '100', 'mileage': '750', 'labor_hs': '2'})
        self.assertEqual(eng.labor_of(line), D('2'))
        for bad in ({'hs': '78'}, {'currency': 'HS'}):
            with self.assertRaises(ValidationError):
                eng.bind_line(line.pk, user=self.user, data={'currency': 'EUR', 'rate': '100', **bad})
        self.assertEqual(eng.bind_line(line.pk, user=self.user, data={
            'currency': 'EUR', 'rate': '100', 'hs': '10'}).bound_amount, D('1000'))
        self.assertTrue(eng.complete(receipt.pk, user=self.user).meta['labor'])
        eng.bind_receipt(receipt.pk, user=self.user, data={'currency': 'EUR', 'rate': '100'})
        line.refresh_from_db()
        self.assertEqual(line.bound_amount, D('7700'))
        eng.bind_receipt(receipt.pk, user=self.user, data={'clear': True})
        line.refresh_from_db()
        self.assertIsNone(line.bound_currency)
        eng.bind_receipt(receipt.pk, user=self.user, data={'clear': True})  # değişmeyen bağlama yazılmaz
        receipt.refresh_from_db()
        self.assertEqual([(b['number'], b['state'], b.get('amount')) for b in _bindings(receipt)],
                         [(1, 'replaced', '1000.00'), (2, 'replaced', '7700.00'), (3, 'cleared', None)])
        with self.assertRaises(ValidationError):
            eng.bind_receipt(receipt.pk, user=self.admin, data={'clear': True})

    def test_draft_rules(self):
        receipt = self._draft()
        with self.assertRaises(ValidationError):
            eng.complete(receipt.pk, user=self.user)
        line = eng.add_goods(receipt.pk, user=self.user, data={
            'product_id': self.gram.pk, 'direction': 'IN', 'gram': '5'})
        with self.assertRaises(ValidationError):
            eng.remove_line(line.pk, user=self.admin)
        with self.assertRaises(ValidationError):
            eng.complete(receipt.pk, user=self.user, supplier=self.foreign)
        eng.remove_line(line.pk, user=self.user)
        eng.cancel_draft(receipt.pk, user=self.user)
        self.assertEqual((self._nets(), self._stock()), ({}, (D(0), 0)))
