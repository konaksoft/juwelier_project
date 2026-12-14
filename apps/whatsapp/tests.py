"""WhatsApp konuşmaları ve kontör bilgisi yalnız kendi mağazasında görünür."""
import json
from unittest.mock import patch

from django.urls import reverse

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
