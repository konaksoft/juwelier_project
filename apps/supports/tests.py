"""Destek modülündeki müşteri silme ve durum değiştirme yalnız kendi mağazasında çalışır."""
from django.urls import reverse

from apps.customers.models import Customers
from apps.stores.testing import TwoStoreTestCase
from apps.supports.models import PersonelSupport, RequestMessage, SupportStatus
from apps.supports.templatetags.support_tags import support_log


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


class SupportTicketTests(TwoStoreTestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.own, cls.foreign = (
            PersonelSupport.objects.create(personel_request=user, title='Konu', status=SupportStatus.PENDING)
            for user in (cls.user, cls.admin))

    def test_only_own_tickets(self):
        for ticket, status in ((self.own, 200), (self.foreign, 404)):
            with self.subTest(status=status):
                self.assertEqual(self.client.get(
                    reverse('supports:index-detail', args=[ticket.pk])).status_code, status)
                self.assertEqual(self.client.get(
                    reverse('supports:get-message-detail'), {'request_id': ticket.pk}).status_code, status)
                self.assertEqual(self.client.post(
                    reverse('supports:send-message'), {'request_id': ticket.pk, 'message': 'x'}).status_code, status)
        self.assertEqual(list(RequestMessage.objects.values_list('request', flat=True)), [self.own.pk])
        rows = self.client.get(reverse('supports:get-all')).json()['data']
        self.assertEqual([r['id'] for r in rows], [str(self.own.pk)])

    def test_store_user_can_open_ticket(self):
        data = {'category': 'error', 'title': 'Yeni', 'message': 'Merhaba'}
        self.assertEqual(self.client.post(reverse('supports:add'), data).json(), {'result': True})

    def test_platform_actions(self):
        for name in ('get-all-admin', 'index-admin', 'get-personels', 'set_personel', 'suppoert_end',
                     'toggle-status', 'reactivate'):
            with self.subTest(name=name):
                data = {'request_id': self.own.pk, 'action': 'stop', 'reason': 'OTHER', 'description': 'x'}
                self.assertEqual(self.client.post(reverse(f'supports:{name}'), data).status_code, 403)
        self.own.refresh_from_db()
        self.assertEqual(self.own.status, SupportStatus.PENDING)
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(reverse('supports:get-all-admin')).json()['recordsTotal'], 2)
        self.assertEqual(self.client.get(reverse('supports:index-detail', args=[self.own.pk])).status_code, 200)

    def test_log_keeps_format_but_not_user_html(self):
        text = support_log("<i class='fas fa-x me-1'></i> <strong>KAPATILDI</strong><br>"
                           "<img src=x onerror=alert(1)><i class='a' onclick='x'>")
        self.assertIn("<i class='fas fa-x me-1'></i> <strong>KAPATILDI</strong><br>", text)
        self.assertNotIn('<img', text)
        self.assertNotIn("<i class='a' onclick", text)
