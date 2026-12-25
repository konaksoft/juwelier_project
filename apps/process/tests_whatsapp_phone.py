"""İşlem detayı WhatsApp paylaşımı: ülke kodu olmayan numara Almanya (49) sayılır."""
from django.test import SimpleTestCase

from apps.process.views import whatsapp_phone


class WhatsappPhoneTests(SimpleTestCase):
    def test_country_code(self):
        cases = {
            '0152 12345678': '4915212345678',
            '15212345678': '4915212345678',
            '+49 152 12345678': '4915212345678',
            '0049 152 12345678': '4915212345678',
            '4915212345678': '4915212345678',
            '+90 532 111 22 33': '905321112233',
            '905321112233': '905321112233',
            '': '',
            None: '',
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(whatsapp_phone(raw), expected)
