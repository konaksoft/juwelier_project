"""İşlem kayıtları yalnız kendi mağazasının kullanıcılarına ait olanları gösterir."""
from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import timezone

from apps.activity_logs.models import ActivityLogs
from apps.stores.testing import TwoStoreTestCase


class ActivityLogIsolationTests(TwoStoreTestCase):
    permission_codes = ('ACTIVITY_LOGS_GET_ALL', 'ACTIVITY_LOGS_DELETE', 'ACTIVITY_LOGS_CHANGE_STATUS')

    def test_list_and_delete(self):
        other = get_user_model().objects.create_user(
            username='diger', password='pw12345', email='diger@test.local', store=self.store_b)
        own, foreign = (ActivityLogs.objects.create(
            title=u.username, description='d', ip_address='127.0.0.1', created_by=u, created_on=timezone.now())
            for u in (self.user, other))
        url = reverse('activity-logs:get-all')
        self.assertEqual([r['title'] for r in self.client.get(url).json()['data']], ['magaza'])
        delete = reverse('activity-logs:delete')
        self.assertEqual(self.client.post(delete, {'ids[]': [own.pk, foreign.pk]}).status_code, 404)
        self.assertEqual(
            self.client.post(reverse('activity-logs:change-status'), {'ids[]': [foreign.pk]}).status_code, 404)
        self.assertFalse(ActivityLogs.objects.filter(is_deleted=True).exists())
        self.assertTrue(self.client.post(delete, {'ids[]': [own.pk]}).json()['result'])
        self.client.force_login(self.admin)
        self.assertEqual([r['title'] for r in self.client.get(url).json()['data']], ['diger'])
