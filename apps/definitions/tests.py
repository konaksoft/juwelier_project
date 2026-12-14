"""SMS ve e-posta profil sayfaları açılır; SMS profilleri yalnız platform yönetimine açıktır."""
from django.urls import reverse

from apps.definitions.sms_profiles.models import SmsProfiles
from apps.stores.testing import TwoStoreTestCase


class ProfilePagesTests(TwoStoreTestCase):
    def test_pages_open(self):
        self.client.force_login(self.admin)
        for name in ('sms-profiles', 'email-profiles'):
            with self.subTest(name=name):
                self.assertEqual(self.client.get(reverse(f'{name}:index')).status_code, 200)

    def test_store_user_cannot_reach_sms_profiles(self):
        profile = SmsProfiles.objects.create(name='P', password='gizli')
        for name in ('index', 'get-all'):
            self.assertEqual(self.client.get(reverse(f'sms-profiles:{name}')).status_code, 403)
        for name, data in (('add', {'record_id': profile.id, 'name': 'X'}),
                           ('delete', {'ids[]': profile.id}), ('change-status', {'ids[]': profile.id})):
            self.assertEqual(self.client.post(reverse(f'sms-profiles:{name}'), data).status_code, 403)
        profile.refresh_from_db()
        self.assertEqual((profile.name, profile.is_active, profile.is_deleted), ('P', True, False))
