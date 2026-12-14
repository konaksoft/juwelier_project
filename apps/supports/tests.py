"""Destek modülündeki müşteri silme ve durum değiştirme yalnız kendi mağazasında çalışır."""
from django.urls import reverse

from apps.customers.models import Customers
from apps.stores.testing import TwoStoreTestCase


class SupportCustomerIsolationTests(TwoStoreTestCase):
    permission_codes = ('CUSTOMERS_DELETE', 'CUSTOMERS_CHANGE_STATUS')

    def test_delete_and_status(self):
        customers = []
        for store in (self.store_a, self.store_b):
            customer = Customers.objects.create(first_name='A', last_name='B')
            customer.store.add(store)
            customers.append(customer)
        for name, field in (('supports:change-status', 'is_active'), ('supports:delete', 'is_deleted')):
            with self.subTest(name=name):
                before = list(Customers.objects.order_by('pk').values())
                response = self.client.post(reverse(name), {'ids[]': [c.pk for c in customers]})
                self.assertEqual(response.status_code, 404)
                self.assertEqual(list(Customers.objects.order_by('pk').values()), before)
                old = getattr(customers[0], field)
                self.assertEqual(self.client.post(reverse(name), {'ids[]': [customers[0].pk]}).status_code, 200)
                customers[0].refresh_from_db()
                self.assertNotEqual(getattr(customers[0], field), old)
