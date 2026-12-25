"""Son güvenlik taramasında kapatılan açıklar."""
import json

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone

from apps.activity_logs.models import ActivityLogs
from apps.live_board.models import LiveBoardSettings
from apps.stores.testing import TwoStoreTestCase


class SecurityRoundTests(TwoStoreTestCase):
    def storeless(self):
        return get_user_model().objects.create_user(username='dernek', password='x', email='dernek@test.local')

    def test_operations_board_does_not_fall_back_to_another_store(self):
        self.client.force_login(self.storeless())
        response = self.client.get(reverse('process:ops_detail'), {'scope': 'RANGE', 'date_from': '2000-01-01'})
        self.assertEqual(response.status_code, 400)

    def test_live_board_settings_do_not_fall_back_to_another_store(self):
        self.client.force_login(self.storeless())
        response = self.client.post(reverse('live_board:live_board_settings_api'),
                                    json.dumps({'custom_board_name': 'Ele geçti'}), content_type='application/json')
        self.assertEqual(response.status_code, 404)
        self.assertFalse(LiveBoardSettings.objects.filter(custom_board_name='Ele geçti').exists())

    def test_live_board_logo_must_be_an_image(self):
        html = SimpleUploadedFile('logo.html', b'<script>alert(1)</script>', content_type='text/html')
        response = self.client.post(reverse('live_board:live_board_settings_api'), {'custom_board_logo': html})
        self.assertEqual(response.status_code, 400)

    def test_store_user_cannot_delete_activity_logs(self):
        log = ActivityLogs.objects.create(created_by=self.user, title='t', description='d', ip_address='127.0.0.1',
                                          created_on=timezone.now())
        response = self.client.post(reverse('activity-logs:delete'), {'ids[]': [str(log.pk)]})
        self.assertNotEqual(response.status_code, 200)
        log.refresh_from_db()
        self.assertFalse(log.is_deleted)

    def test_role_of_protected_owner_cannot_be_removed(self):
        owner = get_user_model().objects.create_user(
            username='sahip', password='x', email='sahip@test.local', store=self.store_a,
            role=self.user.role, is_protected=True)
        response = self.client.post(reverse('stores:store-personnel-change-role'), {'user_id': str(owner.pk)})
        owner.refresh_from_db()
        self.assertEqual(owner.role, self.user.role)
        self.assertFalse(response.json().get('result'))

    def test_staff_avatar_must_be_an_image(self):
        svg = SimpleUploadedFile('a.svg', b'<svg onload="alert(1)"/>', content_type='image/svg+xml')
        response = self.client.post(reverse('accounts:add'), {
            'username': 'yeni', 'email': 'yeni@test.local', 'password': 'Gizli12345!', 'avatar': svg})
        self.assertTrue(response.json().get('error'))
        self.assertFalse(get_user_model().objects.filter(username='yeni').exists())
