from decimal import Decimal as D

from django.urls import reverse

from apps.accounts.models import Users
from apps.customer_orders.models import CustomerOrder
from apps.customers.models import CustomerLedger, Customers
from apps.invoices.services import customer_buyer
from apps.process.tests_profit_engine import ProfitTestCase


class CustomerListTests(ProfitTestCase):
    permission_codes = (*ProfitTestCase.permission_codes, 'CUSTOMERS_GET_ALL', 'CUSTOMERS_DELETE',
                        'CUSTOMERS_ADD_CUSTOMER', 'CUSTOMERS_CUSTOMERS_VIEW')

    def add(self, first, last='', **fields):
        customer = Customers.objects.create(first_name=first, last_name=last, **fields)
        customer.store.add(self.store_a)
        return customer

    def names(self, **params):
        data = self.client.get(reverse('customers:get-all'), {
            'draw': 1, 'start': 0, 'length': 50, 'search[value]': params.pop('q', ''), **params}).json()
        return [row['first_name'] for row in data['data']], data['counts']

    def post(self, name, *customers):
        return self.client.post(reverse(f'customers:{name}'), {'ids[]': [c.pk for c in customers]})

    def test_tabs_filters_and_search(self):
        clerk = Users.objects.create_user(username='clerk', password='x', store=self.store_a)
        Customers.objects.all().update(is_deleted=True)
        self.add('Anna', 'Schmidt', representative=clerk)
        self.add('Gold GmbH', customer_type='COMPANY', is_active=False)
        order = self.add('Carl', 'Braun')
        CustomerOrder.objects.create(order_no='SP1', store=self.store_a, customer=order)
        self.assertEqual(self.names(filter_type='orders')[0], ['Carl'])
        self.assertEqual(self.names(type='COMPANY')[0], ['Gold GmbH'])
        self.assertEqual(self.names(status='passive')[0], ['Gold GmbH'])
        self.assertEqual(self.names(representative=clerk.pk)[0], ['Anna'])
        self.assertEqual(self.names(representative='none')[0], ['Carl', 'Gold GmbH'])
        self.assertEqual(self.names(q='schmidt anna')[0], ['Anna'])
        self.assertEqual(self.names()[1]['all'], 3)

    def test_archive_and_restore(self):
        customer = self.add('Dora', 'Weiss', phone='+491511111111')
        self.assertTrue(self.post('delete', customer).json()['result'])
        self.assertIn('Dora', self.names(filter_type='archive')[0])
        twin = self.add('Emil', 'Weiss', phone='+491511111111')
        self.assertEqual(self.post('restore', customer).status_code, 409)
        twin.delete()
        self.assertTrue(self.post('restore', customer).json()['result'])
        self.assertIn('Dora', self.names()[0])

    def test_open_balance_blocks_archiving(self):
        CustomerLedger.objects.create(customer=self.customer, store=self.store_a, amount_eur=D(10), amount_hs=D('0.1'),
                                      transaction_type='DEBT', exchange_rate_eur=100, is_approved=True)
        response = self.post('delete', self.customer)
        self.assertEqual(response.status_code, 409)
        self.assertIn('açık bakiye', response.json()['error_msg'])

    def test_other_store_is_out_of_reach(self):
        foreign = Customers.objects.create(first_name='Fremd', last_name='Kunde')
        foreign.store.add(self.store_b)
        self.assertEqual(self.post('delete', foreign).status_code, 404)
        self.assertNotIn('Fremd', self.names()[0])

    def test_company_goes_to_the_invoice(self):
        data = {'first_name': 'Gold GmbH', 'customer_type': 'COMPANY', 'contact_name': 'Eva Klein', 'vat_id': 'de 123456789',
                'postal_code': '50667', 'phone': '+4915112345678'}
        result = self.client.post(reverse('customers:add'), data).json()
        self.assertTrue(result.get('result'), result)
        customer = Customers.objects.get(pk=result['customer_id'])
        buyer = customer_buyer(customer)
        self.assertEqual((buyer['buyer_name'], buyer['buyer_vat_id'], buyer['buyer_is_business'], buyer['buyer_postal_code']),
                         ('Gold GmbH', 'DE123456789', True, '50667'))
        self.assertTrue(self.client.post(reverse('customers:add'), {**data, 'customer_type': 'PERSON'}).json()['error'])
