"""Müşteri detayı Cari Detay akışı: tek akış, cari bakiyeyle birebir yürüyen bakiye."""
from decimal import Decimal

from django.urls import reverse

from apps.customers.models import CustomerLedger, Customers
from apps.process.models import Payment, Process
from apps.stores.testing import TwoStoreTestCase


class CariFlowTests(TwoStoreTestCase):
    permission_codes = ('CUSTOMERS_CUSTOMER_DETAIL_VIEW',)

    def setUp(self):
        super().setUp()
        self.customer = Customers.objects.create(first_name='A', last_name='B')
        self.customer.store.add(self.store_a)

    def _url(self, customer=None):
        return reverse('customers:cari-flow', args=[(customer or self.customer).id])

    def _ledger(self, tx, hs, eur, pno='', **kw):
        return CustomerLedger.objects.create(
            customer=self.customer, store=self.store_a, transaction_type=tx,
            amount_hs=Decimal(hs), amount_eur=Decimal(eur), exchange_rate_eur=Decimal('100'),
            process_no=pno, is_approved=True, **kw)

    def _fis(self, pno, tx, amount, hs, paid, is_output=False):
        Process.objects.create(store=self.store_a, customer=self.customer, process_no=pno,
                               transaction_type=tx, amount=Decimal(amount), price_hs=Decimal(hs))
        if paid:
            Payment.objects.create(process_no=pno, payment_type='CASH', amount=Decimal(paid),
                                   is_output=is_output)

    def _get(self):
        r = self.client.get(self._url())
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()

    def test_sales_purchases_payments_in_one_flow_and_balance_matches_cari(self):
        # Peşin satış (cari etkisi yok)
        self._fis('P100', 'SALE', '500.00', '5.000', '500.00')
        # Veresiye satış: 1000 €, 300 € peşin → 700 € cariye borç (fişe katılır)
        self._fis('P101', 'SALE', '1000.00', '10.000', '300.00')
        self._ledger(CustomerLedger.DEBT, '7.000', '700.00', 'P101')
        # Müşteriden alış, peşin ödendi
        self._fis('P102', 'PURCHASE', '200.00', '2.000', '200.00', is_output=True)
        # Sonradan tahsilat 250 €
        self._ledger(CustomerLedger.COLLECTION_TL, '2.500', '250.00', 'C1')
        # İskonto ve iptal edilen iskonto
        disc = self._ledger(CustomerLedger.DISCOUNT, '0.500', '50.00', 'C2')
        self._ledger(CustomerLedger.REVERSAL, '0.500', '50.00', 'C2', parent=disc,
                     reversal_target_type=CustomerLedger.DISCOUNT)
        # Onay bekleyen satır bakiyeye girmez
        self._ledger(CustomerLedger.CREDIT, '1.000', '100.00', 'C3').__class__.objects.filter(
            process_no='C3').update(is_approved=False)

        j = self._get()
        rows, t = j['rows'], j['totals']
        cats = [r['cat'] for r in rows]
        self.assertEqual(cats.count('fis'), 3)
        # Fişe katılan DEBT ayrı satır olarak görünmez
        self.assertFalse(any(r.get('kind') == 'DEBT' for r in rows if r['cat'] != 'fis'))
        p101 = next(r for r in rows if r.get('process_no') == 'P101')
        self.assertEqual(Decimal(p101['eff_eur']), Decimal('700.00'))
        self.assertEqual(Decimal(p101['paid_in']), Decimal('300.00'))
        self.assertEqual(Decimal(t['sale_eur']), Decimal('1500.00'))
        self.assertEqual(Decimal(t['buy_eur']), Decimal('200.00'))
        # 700 - 250 - 50 + 50 = 450 €, 7 - 2.5 = 4.5 HS
        self.assertEqual(Decimal(t['balance_eur']), Decimal('450.00'))
        self.assertEqual(Decimal(t['balance_hs']), Decimal('4.500'))
        self.assertEqual(Decimal(t['balance_eur']), self.customer.balance_eur)
        self.assertEqual(Decimal(t['balance_hs']), self.customer.balance_hs)
        self.assertTrue(t['consistent'])
        self.assertEqual(Decimal(rows[-1]['bal_eur']), Decimal('450.00'))
        self.assertNotIn('C3', [r.get('process_no') for r in rows])

    def test_cancelled_sale_not_counted(self):
        Process.objects.create(store=self.store_a, customer=self.customer, process_no='P200',
                               transaction_type='SALE', amount=Decimal('90'), price_hs=Decimal('1'),
                               is_status='CANCELED', is_deleted=True)
        j = self._get()
        self.assertTrue(j['rows'][0]['cancelled'])
        self.assertEqual(Decimal(j['rows'][0]['cancel_eur']), Decimal('90'))
        self.assertEqual(Decimal(j['totals']['sale_eur']), Decimal('0'))

    def test_other_store_customer_is_404(self):
        other = Customers.objects.create(first_name='X', last_name='Y')
        other.store.add(self.store_b)
        self.assertEqual(self.client.get(self._url(other)).status_code, 404)

    def test_other_store_process_not_listed(self):
        Process.objects.create(store=self.store_b, customer=self.customer, process_no='PB1',
                               transaction_type='SALE', amount=Decimal('10'), price_hs=Decimal('0.1'))
        self.assertEqual(self._get()['rows'], [])

    def test_login_and_get_only(self):
        self.assertEqual(self.client.post(self._url()).status_code, 405)
        self.client.logout()
        self.assertEqual(self.client.get(self._url()).status_code, 302)

    def test_collection_receipt_prints_existing_rows_only(self):
        row = self._ledger(CustomerLedger.COLLECTION_TL, '2.500', '250.00', 'T1')
        url = reverse('customers:collection-receipt', args=[self.customer.pk])
        before = CustomerLedger.objects.count()
        self.assertContains(self.client.get(url, {'process_no': 'T1'}), '250,00')
        self.assertEqual(CustomerLedger.objects.count(), before)
        for number in ('', 'yok'):
            self.assertEqual(self.client.get(url, {'process_no': number}).status_code, 404)
        self._ledger(CustomerLedger.REVERSAL, '2.500', '250.00', 'T1', parent=row,
                     reversal_target_type=CustomerLedger.COLLECTION_TL)
        self.assertTrue(self.client.get(url, {'process_no': 'T1'}).context['canceled'])
        CustomerLedger.objects.filter(pk=row.pk).update(store=self.store_b)
        self.assertEqual(self.client.get(url, {'process_no': 'T1'}).status_code, 404)

    def test_orders_tab_lists_only_this_customer(self):
        from apps.customer_orders.models import CustomerOrder
        other = Customers.objects.create(first_name='C', last_name='D')
        for number, customer in (('S1', self.customer), ('S2', other)):
            CustomerOrder.objects.create(order_no=number, store=self.store_a, customer=customer)
        url = reverse('customer_orders:list')
        answer = self.client.get(url, {'customer': self.customer.pk}).json()
        self.assertEqual([row['order_no'] for row in answer['data']], ['S1'])
        self.assertEqual(self.client.get(url, {'customer': 'x'}).json()['data'], [])
