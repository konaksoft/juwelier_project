"""Arayüz dili: seçim çerezi > mağaza dili > Almanca; dil seçme ucu ve çeviri kataloğu."""
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import translation
from django.template import Context, Template

from apps.settings.language import LANG_COOKIE, chosen_language, default_language


class ChosenLanguageTests(SimpleTestCase):
    def setUp(self):
        self.rf = RequestFactory()

    def test_cookie_values(self):
        for v, exp in (('tr', 'tr'), ('DE', 'de'), ('en', 'en'), ('xx', None), ('', None)):
            r = self.rf.get('/')
            if v:
                r.COOKIES[LANG_COOKIE] = v
            self.assertEqual(chosen_language(r), exp)

    @override_settings(LANGUAGE_CODE='de')
    def test_default_is_german(self):
        self.assertEqual(default_language(), 'de')


class SetLanguageViewTests(TestCase):
    def test_anonymous_can_switch_and_redirects_back(self):
        r = self.client.post(reverse('kp-set-language'), {'language': 'en', 'next': '/login/'})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(r['Location'], '/login/')
        self.assertEqual(r.cookies[LANG_COOKIE].value, 'en')

    def test_unsafe_next_goes_home(self):
        r = self.client.post(reverse('kp-set-language'), {'language': 'tr', 'next': 'https://evil.example/x'})
        self.assertEqual(r['Location'], '/')

    def test_invalid_language_sets_no_cookie(self):
        r = self.client.post(reverse('kp-set-language'), {'language': 'xx', 'next': '/login/'})
        self.assertEqual(r.status_code, 302)
        self.assertNotIn(LANG_COOKIE, r.cookies)
        r = self.client.post(reverse('kp-set-language'), {'language': 'xx'}, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(r.status_code, 400)

    def test_get_not_allowed(self):
        self.assertEqual(self.client.get(reverse('kp-set-language')).status_code, 405)

    def test_login_page_follows_cookie_then_german_default(self):
        r = self.client.get('/login/')
        self.assertContains(r, '<html lang="de"')
        self.assertContains(r, 'Willkommen')
        self.client.cookies[LANG_COOKIE] = 'tr'
        r = self.client.get('/login/')
        self.assertContains(r, '<html lang="tr"')
        self.assertContains(r, 'Hoşgeldiniz')
        self.client.cookies[LANG_COOKIE] = 'en'
        self.assertContains(self.client.get('/login/'), 'Welcome')


class CatalogTests(SimpleTestCase):
    def test_turkish_is_identical_and_others_translate(self):
        tpl = Template('{% load i18n kp_i18n %}{% trans "Müşteriler" %}|{% tjs "Kasa Yönetimi" %}|{% kp_js_locale %}')
        out = {}
        for lang in ('tr', 'de', 'en'):
            with translation.override(lang):
                out[lang] = tpl.render(Context())
        self.assertEqual(out['tr'], 'Müşteriler|Kasa Yönetimi|tr-TR')
        self.assertEqual(out['de'], 'Kunden|Kassenverwaltung|de-DE')
        self.assertEqual(out['en'], 'Customers|Cash Management|en-GB')
