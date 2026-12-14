"""SMS ve e-posta profil sayfaları açılır."""
from django.urls import reverse

from apps.stores.testing import TwoStoreTestCase


class ProfilePagesTests(TwoStoreTestCase):
    def test_pages_open(self):
        self.client.force_login(self.admin)
        for name in ('sms-profiles', 'email-profiles'):
            with self.subTest(name=name):
                self.assertEqual(self.client.get(reverse(f'{name}:index')).status_code, 200)
