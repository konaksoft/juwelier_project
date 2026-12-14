"""Rapor uçları regresyon testleri."""
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from apps.stores.models import Company, Stores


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
