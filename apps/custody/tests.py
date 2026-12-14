"""Emanet yalnız kendi mağazasının müşterisi ve ürünüyle açılır."""
from django.urls import reverse

from apps.custody.models import CustomerCustodyLedger
from apps.customers.models import Customers
from apps.products.models import Products
from apps.stores.testing import TwoStoreTestCase


class CustodyIsolationTests(TwoStoreTestCase):
    permission_codes = ('CUSTODY_ADD_CUSTODY',)

    def test_add(self):
        customers = []
        for store in (self.store_a, self.store_b):
            customer = Customers.objects.create(first_name='A', last_name='B')
            customer.store.add(store)
            customers.append(customer)
        own, foreign, shared = (Products.objects.create(name=f'U{n}', store=s)
                                for n, s in enumerate((self.store_a, self.store_b, None)))
        cases = ((customers[1], own, False), (customers[0], foreign, False),
                 (customers[0], own, True), (customers[0], shared, True))
        for customer, product, ok in cases:
            with self.subTest(product=product.name, ok=ok):
                before = CustomerCustodyLedger.objects.count()
                data = self.client.post(reverse('custody:add'), {
                    'customer_id': customer.pk, 'product_id': product.pk, 'emanet_turu': 'ziynet',
                    'quantity_piece': '1', 'unit_hs': '1.6', 'amount_hs': '1.6'}).json()
                self.assertEqual(data['result'], ok, data)
                self.assertEqual(CustomerCustodyLedger.objects.count() > before, ok)
