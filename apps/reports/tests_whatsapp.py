"""Günlük WhatsApp raporu: ayar, yetki, günde bir gönderim, hata metni ve bağlantı. Meta'ya istek gitmez."""
from datetime import time
from unittest.mock import Mock, patch

import requests
from django.core import signing
from django.core.cache import cache
from django.urls import reverse
from django.utils import translation

from apps.accounts.models import Users
from apps.roles.models import RoleDetail
from apps.whatsapp.models import WhatsAppMessageLog

from . import whatsapp
from .models import WhatsAppReportLog, WhatsAppReportSchedule
from .tests import berlin
from .tests_staff_activity import ScreenCase

META = 'apps.whatsapp.services.send_meta_template_api'


@patch('apps.whatsapp.services._fetch_template_schema', return_value={})
class WhatsAppReportTests(ScreenCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.sale(date=berlin(10))
        self.day = berlin(10).date()

    def plan(self, **fields):
        return WhatsAppReportSchedule.objects.create(**{
            'store': self.store_a, 'report': 'profit_all', 'send_at': time(21, 0), 'phone': '4915212345678',
            'is_active': True, 'user': self.user, **fields})

    def post(self, name='whatsapp', **fields):
        with translation.override('tr'):
            url = reverse(f'reports:{name}')
        response = self.client.post(url, {'report': 'profit_all', 'send_at': '21:00', 'phone': '0152 12345678',
                                          'is_active': '1', 'with_summary': '1', **fields})
        return response.status_code, response.json()

    def page(self, token, **params):
        return self.client_class().get(reverse('whatsapp-report', args=[token]), params)

    def test_save_and_refuse(self, _schema):
        self.assertEqual(self.post(recipient=' Frau  Muster ')[0], 200)
        plan = WhatsAppReportSchedule.objects.get()
        self.assertEqual((plan.phone, plan.recipient, plan.user), ('4915212345678', 'Frau Muster', self.user))
        for wrong in ({'report': 'customer_statement'}, {'report': 'yok'}, {'send_at': '25:00'}, {'phone': '12'}):
            self.assertEqual(self.post(**wrong)[0], 400, wrong)
        WhatsAppReportSchedule.objects.update(sent_day=self.day)
        self.post(recipient='Herr Muster')
        self.assertEqual(WhatsAppReportSchedule.objects.get().sent_day, self.day)
        self.post(send_at='22:00')
        self.assertIsNone(WhatsAppReportSchedule.objects.get().sent_day)

    def test_only_the_manager_of_the_store(self, _schema):
        with translation.override('tr'):
            url = reverse('reports:whatsapp')
        self.assertTrue(self.client.get(url).json()['types'])
        self.client.force_login(self.anna)
        self.assertNotEqual(self.client.get(url).status_code, 200)
        self.assertFalse(WhatsAppReportSchedule.objects.exists())

    def test_sent_once_a_day_inside_the_window(self, _schema):
        self.plan()
        with patch(META, return_value={'messages': [{'id': 'x'}]}) as meta:
            for hour, minute, sent in ((20, 59, 0), (21, 30, 0), (21, 5, 1), (21, 10, 0)):
                self.assertEqual(whatsapp.send_due(berlin(10, hour, minute))['sent'], sent, (hour, minute))
        self.assertEqual(meta.call_count, 1)
        sent = meta.call_args.kwargs
        self.assertEqual((sent['to'], sent['template'], len(sent['body_params'])), ('+4915212345678', 'tagesbericht_v1', 5))
        self.assertFalse([value for value in sent['body_params'] if not value or '\n' in value])
        self.assertIn('10.05.2026', sent['body_params'])
        self.assertEqual(whatsapp.read_token(sent['button_params'][0])[1:], ('profit_all', self.day))
        entry = WhatsAppReportLog.objects.get()
        self.assertEqual((entry.is_sent, entry.phone), (True, '4915***678'))

    def test_failure_is_shown_and_tried_again(self, _schema):
        self.plan()
        answer = Mock(json=lambda: {'error': {'code': 132018, 'message': 'Param text cannot have new-line'}})
        with patch(META, side_effect=requests.HTTPError('400', response=answer)):
            self.assertEqual(whatsapp.send_due(berlin(10, 21, 0))['failed'], 1)
        plan = WhatsAppReportSchedule.objects.get()
        self.assertIn('Meta 132018', plan.error)
        self.assertIsNone(plan.sent_day)
        self.assertIn('Meta 132018', WhatsAppMessageLog.objects.latest('created_at').error_message)
        with patch(META, return_value={}):
            self.assertEqual(whatsapp.send_due(berlin(10, 21, 5))['sent'], 1)
        self.assertEqual(WhatsAppReportSchedule.objects.get().error, '')

    def test_stops_when_the_owner_loses_the_right(self, _schema):
        self.plan()
        RoleDetail.objects.filter(role=self.user.role).delete()
        Users.objects.filter(pk=self.user.pk).update(is_superuser=False)
        with patch(META) as meta:
            self.assertEqual(whatsapp.send_due(berlin(10, 21, 0))['failed'], 1)
        meta.assert_not_called()

    def test_every_type_can_be_sent(self, _schema):
        for key in whatsapp.TYPES:
            with self.subTest(key), translation.override('de'):
                values, token, _preview = whatsapp.message(self.plan(report=key), self.day)
                self.assertTrue(all(values))
                self.assertEqual(self.page(token).status_code, 200)
                WhatsAppReportSchedule.objects.all().delete()

    def test_test_message_saves_nothing(self, _schema):
        with patch(META, return_value={}):
            status, data = self.post('whatsapp_test')
        self.assertEqual((status, data['result']), (200, True))
        self.assertIn('[TEST]', data['preview'])
        self.assertFalse(WhatsAppReportSchedule.objects.exists())
        self.assertEqual(self.post('whatsapp_test')[0], 429)

    def test_link(self, _schema):
        token = whatsapp.make_token(self.store_a, 'profit_all', self.day)
        page = self.page(token)
        self.assertEqual((page.status_code, page['X-Robots-Tag'], page['Cache-Control']),
                         (200, 'noindex, nofollow', 'private, no-store'))
        self.assertEqual(self.page(token, pdf='1')['Content-Type'], 'application/pdf')
        self.assertEqual(self.page(token[:-2] + 'xx').status_code, 404)
        self.assertEqual(self.page(signing.dumps(['1', 'data_quality', '2026-05-10'], salt=whatsapp.SALT).replace(':', '~'))
                         .status_code, 404)
        with patch.object(whatsapp, 'LINK_SECONDS', -1):
            self.assertEqual(self.page(token).status_code, 410)
        self.store_a.is_deleted = True
        self.store_a.save()
        self.assertEqual(self.page(token).status_code, 404)
