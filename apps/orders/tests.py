import json

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from apps.orders.models import Order
from apps.stores.models import Company, Stores


class SetPaidLoginTest(TestCase):
    """'Ödeme Alındı' isteği giriş yapmadan çalışmaz; giriş yapan kullanıcı için akış aynıdır."""

    def setUp(self):
        store = Stores.objects.create(store_id='10000000077', company=Company.objects.create(), title='A')
        self.order = Order.objects.create(order_no='S-1', store=store, order_type=Order.Type.PACKAGE, grand_total=10)
        self.user = get_user_model().objects.create_user(
            username='siparis', password='x', email='siparis@test.local', store=store)

    def post(self, paid=True):
        response = self.client.post(reverse('orders:api_set_paid'),
                                    json.dumps({'id': str(self.order.id), 'paid': paid}),
                                    content_type='application/json')
        self.order.refresh_from_db()
        return response

    def test_anonymous_request_is_sent_to_login_and_changes_nothing(self):
        response = self.post()
        self.assertEqual(response.status_code, 302)
        self.assertIn('login', response.url)
        self.assertEqual(self.order.payment_status, Order.PaymentStatus.UNPAID)
        self.assertEqual(self.order.paid_total, 0)

    def test_store_user_cannot_mark_paid(self):
        self.client.force_login(self.user)
        self.assertNotEqual(self.post().status_code, 200)
        self.assertEqual(self.order.payment_status, Order.PaymentStatus.UNPAID)

    def test_platform_admin_can_mark_and_undo(self):
        self.client.force_login(get_user_model().objects.create_superuser(
            username='yonetici', password='x', email='yonetici@test.local'))
        self.assertEqual(self.post().json(), {'result': True})
        self.assertEqual(self.order.payment_status, Order.PaymentStatus.PAID)
        self.assertEqual(self.post(paid=False).json(), {'result': True})
        self.assertEqual(self.order.payment_status, Order.PaymentStatus.UNPAID)
