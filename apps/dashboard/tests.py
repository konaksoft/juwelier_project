"""Rapor uçları regresyon testleri."""
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from apps.stores.models import Company, Stores
from apps.stores.testing import TwoStoreTestCase
from apps.suppliers.models import Suppliers


class BankBalanceReportTests(TestCase):
    def test_report_opens_for_store_user(self):
        store = Stores.objects.create(store_id='10000000003', company=Company.objects.create(), title='A')
        user = get_user_model().objects.create_superuser(
            username='rep', password='pw12345', email='rep@test.local')
        user.store = store
        user.save()
        self.client.force_login(user)
        for period in ('daily', 'weekly', 'monthly'):
            with self.subTest(period=period):
                response = self.client.get(reverse('dashboard:generate_bank_balance_report'), {'period': period})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response['Content-Type'], 'application/pdf')


class NoStoreUserTests(TwoStoreTestCase):
    """Mağazası olmayan platform kullanıcısında uçlar 500 yerine sıfır değer döner."""

    def test_dashboard_endpoints_open_without_store(self):
        self.client.force_login(self.admin)
        for name in ('summary_data', 'api_dashboard_kpi', 'api_inventory_value'):
            with self.subTest(name=name):
                self.assertEqual(self.client.get(reverse(f'dashboard:{name}')).status_code, 200)
        self.assertEqual(self.client.get(reverse('products:get-product-details')).status_code, 200)

    def test_inventory_value_opens_for_store_user(self):
        self.assertEqual(self.client.get(reverse('dashboard:api_inventory_value')).status_code, 200)

    def test_chamber_panel_redirects_without_chamber(self):
        self.client.force_login(self.admin)
        self.assertRedirects(self.client.get(reverse('chambers:dashboard')), reverse('chambers:index'),
                             fetch_redirect_response=False)


class DirectAddressTests(TwoStoreTestCase):
    """Yalnız form gönderimi bekleyen adresler doğrudan açılınca hata vermez, kayıt da açmaz."""

    def test_form_addresses_refuse_get(self):
        self.client.force_login(self.admin)
        before = Suppliers.objects.count()
        for name in ('suppliers:add', 'workshops:add', 'process:convert-debt', 'process:open-binding'):
            with self.subTest(name=name):
                self.assertEqual(self.client.get(reverse(name)).status_code, 405)
        self.assertEqual(Suppliers.objects.count(), before)

    def test_pages_without_template_redirect(self):
        self.client.force_login(self.admin)
        for name in ('supports:add', 'roles:add', 'transactions-board:fast-index'):
            with self.subTest(name=name):
                self.assertEqual(self.client.get(reverse(name)).status_code, 302)
