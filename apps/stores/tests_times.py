"""Saatler UTC tutulur, kullanıcıya Almanya saatiyle gösterilir."""
from datetime import datetime, timezone as dt_timezone
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.urls import reverse

from apps.banking.models import EsurecTenantCredential
from apps.roles.models import Roles
from apps.stores.testing import TwoStoreTestCase

SUMMER_NIGHT = datetime(2026, 7, 10, 22, 30, tzinfo=dt_timezone.utc)


class LocalTimeTests(TwoStoreTestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.client.force_login(self.admin)

    def test_integration_last_check(self):
        self.store_a.company.tax_number = '123'
        self.store_a.company.save()
        EsurecTenantCredential.objects.create(
            store=self.store_a, tenant_token_enc='x', is_active=True, last_health_check_at=SUMMER_NIGHT)
        self.client.cookies['kp_lang'] = 'tr'  # metin Türkçe arayüzde doğrulanır
        response = self.client.get(reverse('stores:detail', args=[self.store_a.company_id]))
        self.assertContains(response, 'Son kontrol: 11.07.2026 00:30')

    def test_detailed_report_pdf_date(self):
        self.admin.store = self.store_a
        self.admin.save()
        with mock.patch('django.utils.timezone.now', return_value=SUMMER_NIGHT), \
                mock.patch('django.template.loader.render_to_string', return_value='<p>x</p>') as render:
            response = self.client.get('/gold-purchases/export-detailed-report-pdf')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(render.call_args[0][1]['report_date'], '11/07/2026 00:30')

    def test_staff_login_mail(self):
        users = get_user_model().objects
        for username, role in (('yonetici', 'Admin'), ('calisan', 'Personel')):
            users.create_user(username=username, password='dogruSifre1', email=f'{username}@test.local',
                              store=self.store_a, activate_2fa=False,
                              role=Roles.objects.create(name=role, category='STORE'))
        self.client.logout()
        with mock.patch('django.utils.timezone.now', return_value=SUMMER_NIGHT), \
                mock.patch('apps.accounts.views.EmailService') as mail:
            self.client.post(reverse('login'), {'username': 'calisan', 'password': 'dogruSifre1'})
        self.assertEqual(mail.send.call_count, 1)
        self.assertEqual(mail.send.call_args.kwargs['context']['login_time'], '2026-07-11 00:30:00')
