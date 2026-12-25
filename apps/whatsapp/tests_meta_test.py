"""Şablon deneme adresi gerçek mesaj gönderir: yalnız platform yöneticisine açıktır."""
from unittest import mock

from django.test import override_settings
from django.urls import reverse

from apps.stores.testing import TwoStoreTestCase


@override_settings(DEBUG=True)
class MetaTemplateTestEndpointTests(TwoStoreTestCase):
    def test_store_user_cannot_send(self):
        self.client.force_login(self.user)
        with mock.patch('apps.whatsapp.views.send_whatsapp_template_guarded') as send:
            response = self.client.get(reverse('whatsapp:send_meta_template_test'), {'to': '+49123'})
        self.assertEqual(response.status_code, 403)
        send.assert_not_called()

    def test_admin_call_uses_service_signature(self):
        self.admin.store = self.store_a
        self.admin.save()
        self.client.force_login(self.admin)
        with mock.patch('apps.whatsapp.views.send_whatsapp_template_guarded', return_value=(False, 'DISABLED')) as send:
            response = self.client.get(reverse('whatsapp:send_meta_template_test'), {'to': '+49123', 'tpl': 'x'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['reason'], 'DISABLED')
        self.assertNotIn('message_type', send.call_args.kwargs)
