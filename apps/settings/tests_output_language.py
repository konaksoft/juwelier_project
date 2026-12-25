"""Fiş, PDF ve e-posta çıktıları kullanıcının seçtiği dilde değil mağaza dilinde üretilir."""
from unittest import mock

from django.core.cache import cache
from django.template import Context, Template
from django.test import TestCase
from django.utils import translation

from apps.settings.language import store_language
from apps.settings.models import StoreConfiguration
from apps.settings.send_mail import EmailService
from apps.stores.models import Company, Stores


class _Recipient:
    def __init__(self, store):
        self.store = store
        self.store_id = store.pk
        self.email = 'alici@example.com'
        self.id = 1


class _SyncThread:
    def __init__(self, target, daemon=True):
        self.target = target

    def start(self):
        self.target()


class OutputLanguageTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    def _store(self, sid, lang):
        store = Stores.objects.create(store_id=sid, company=Company.objects.create(), title='S' + sid[-1])
        StoreConfiguration.objects.update_or_create(store=store, defaults={'language_code': lang})
        return store

    def test_store_language_follows_store_setting(self):
        self.assertEqual(store_language(self._store('10000000071', 'en')), 'en')
        self.assertEqual(store_language(self._store('10000000072', 'tr')), 'tr')
        self.assertEqual(store_language(None), 'de')

    def test_mail_is_rendered_in_store_language(self):
        store = self._store('10000000073', 'de')
        sent = {}

        def fake_send_mail(subject, plain, from_email, to, html_message=None, fail_silently=False):
            sent['subject'] = subject
            sent['html'] = html_message

        from django.utils.translation import gettext_lazy
        with mock.patch('apps.settings.send_mail.threading.Thread', _SyncThread), \
                mock.patch('apps.settings.send_mail.send_mail', fake_send_mail), \
                translation.override('tr'):
            EmailService.send(_Recipient(store), gettext_lazy('Giriş Kodu'),
                              'management/mail_templates/mail_template_2fa.html',
                              {'subject': gettext_lazy('Giriş Kodu'), 'user': {'username': 'x'}, 'code': '123456'})
        with translation.override('de'):
            expected = str(gettext_lazy('Giriş Kodu'))
        self.assertEqual(sent['subject'], expected)
        self.assertNotEqual(expected, 'Giriş Kodu')

    def test_number_filter_only_changes_english(self):
        tpl = Template('{% load kp_i18n %}{{ v|kp_num }}')
        for lang, want in (('tr', '1.234,56'), ('de', '1.234,56'), ('en', '1,234.56')):
            with translation.override(lang):
                self.assertEqual(tpl.render(Context({'v': '1.234,56'})), want)
        with translation.override('en'):
            self.assertEqual(tpl.render(Context({'v': '11.07.2026'})), '11.07.2026')
