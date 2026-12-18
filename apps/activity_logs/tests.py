"""İşlem kayıtları yalnız kendi mağazasının kullanıcılarına ait olanları gösterir."""
from datetime import datetime, timezone as dt_timezone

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
        # İşlem kayıtları mağaza tarafında silinemez / pasifleştirilemez (iz silinmesin).
        delete = reverse('activity-logs:delete')
        self.assertEqual(self.client.post(delete, {'ids[]': [own.pk]}).status_code, 403)
        self.assertEqual(
            self.client.post(reverse('activity-logs:change-status'), {'ids[]': [own.pk]}).status_code, 403)
        self.assertFalse(ActivityLogs.objects.filter(is_deleted=True).exists())
        self.client.force_login(self.admin)
        self.assertEqual(sorted(r['title'] for r in self.client.get(url).json()['data']), ['diger', 'magaza'])

    def test_time_is_shown_in_store_time_zone(self):
        """Kayıt UTC tutulur, ekranda Almanya saati görünür (kışın +1, yazın +2)."""
        for month in (1, 7):
            ActivityLogs.objects.create(
                title=f'ay{month}', description='d', ip_address='127.0.0.1', created_by=self.user,
                created_on=datetime(2026, month, 10, 23, 30, tzinfo=dt_timezone.utc))
        rows = self.client.get(reverse('activity-logs:get-all')).json()['data']
        self.assertEqual({r['title']: r['created_on'] for r in rows},
                         {'ay1': '11/01/2026 00:30', 'ay7': '11/07/2026 01:30'})
