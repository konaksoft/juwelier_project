"""WhatsApp konuşmaları ve kontör bilgisi yalnız kendi mağazasında görünür."""
import hashlib
import hmac
import json
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings
from django.urls import reverse, reverse_lazy

from apps.stores.testing import TwoStoreTestCase
from apps.whatsapp.models import StoreWhatsAppSettings, WhatsAppConversation


class WhatsAppIsolationTests(TwoStoreTestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.own, cls.foreign = (
            WhatsAppConversation.objects.create(store=store, phone_number=f'+49152000000{n}')
            for n, store in enumerate((cls.store_a, cls.store_b)))

    def _post(self, name, data, query=''):
        return self.client.post(reverse(name) + query, json.dumps(data), content_type='application/json')

    def test_read_conversation(self):
        for name in ('whatsapp:api_messages', 'whatsapp:conversation_detail'):
            with self.subTest(name=name):
                self.assertEqual(self.client.get(reverse(name, args=[self.own.pk])).status_code, 200)
                self.assertEqual(self.client.get(reverse(name, args=[self.foreign.pk])).status_code, 404)

    def test_reply(self):
        with patch('apps.whatsapp.api_views.send_whatsapp_text_guarded', return_value=(True, None)) as send:
            data = {'conversation_id': self.foreign.pk, 'text': 'x'}
            self.assertEqual(self._post('whatsapp:api_send_text', data).status_code, 404)
            start = {'phone': '+4915211111111', 'text': 'x'}
            query = f'?store_id={self.store_b.pk}'
            self.assertEqual(self._post('whatsapp:api_start_chat', start, query).status_code, 404)
            send.assert_not_called()
            data['conversation_id'] = self.own.pk
            self.assertEqual(self._post('whatsapp:api_send_text', data).status_code, 200)
            send.assert_called_once()

    def test_lists(self):
        url = reverse('whatsapp:api_conversations')
        self.assertEqual([c['id'] for c in self.client.get(url).json()['data']], [self.own.pk])
        self.assertEqual(self.client.get(url, {'store_id': self.store_b.pk}).status_code, 404)
        items = self.client.get(reverse('whatsapp:api_store_quotas')).json()['items']
        self.assertEqual([i['store_id'] for i in items], [str(self.store_a.pk)])

    def test_only_platform_sets_credit(self):
        data = {'items': [{'store_id': str(self.store_a.pk), 'credit_balance': 999}]}
        self.assertEqual(self._post('whatsapp:api_store_quotas_save', data).status_code, 403)
        self.client.force_login(self.admin)
        self.assertEqual(self._post('whatsapp:api_store_quotas_save', data).status_code, 200)
        self.assertEqual(StoreWhatsAppSettings.objects.get(store=self.store_a).credit_balance, 999)
        self.assertEqual(self.client.get(
            reverse('whatsapp:api_messages', args=[self.foreign.pk])).status_code, 200)


class WebhookTests(SimpleTestCase):
    url = reverse_lazy('whatsapp:meta_whatsapp_webhook')

    def _verify(self, token):
        return self.client.get(self.url, {'hub.mode': 'subscribe', 'hub.verify_token': token, 'hub.challenge': '42'})

    def test_verify_token(self):
        with override_settings(META_VERIFY_TOKEN=''):
            self.assertEqual(self._verify('').status_code, 403)
        with override_settings(META_VERIFY_TOKEN='gizli'):
            self.assertEqual(self._verify('').status_code, 403)
            self.assertEqual(self._verify('gizli').content, b'42')

    @override_settings(META_APP_SECRET='')
    def test_unsigned_message_is_refused_without_secret(self):
        self.assertEqual(self.client.post(self.url, b'{}', content_type='application/json').status_code, 403)

    @override_settings(META_APP_SECRET='anahtar')
    def test_signature(self):
        body = b'{"object": "x"'  # imza geçerse bozuk JSON 400 döner
        good = 'sha256=' + hmac.new(b'anahtar', body, hashlib.sha256).hexdigest()
        for signature, status in (('', 403), ('sha256=x', 403), (good, 400)):
            response = self.client.post(self.url, body, content_type='application/json',
                                        headers={'X-Hub-Signature-256': signature})
            self.assertEqual(response.status_code, status)
