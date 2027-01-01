"""Silinen personel, kapalı mağaza, iki adımlı doğrulama ve parola sıfırlama denetimleri."""
from django.contrib.messages import get_messages
from django.core import mail
from django.core.cache import cache
from django.test import override_settings
from django.urls import reverse

from apps.accounts.models import Users
from apps.stores.testing import TwoStoreTestCase


class ClosedAccountTests(TwoStoreTestCase):
    def _page(self):
        return self.client.get(reverse('accounts:profile'), headers={'accept': 'text/html'})

    def test_deleted_user_loses_open_session(self):
        self.assertEqual(self._page().status_code, 200)
        Users.objects.filter(pk=self.user.pk).update(is_deleted=True)
        self.assertRedirects(self._page(), reverse('login'), fetch_redirect_response=False)
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_closed_store_is_refused_until_reopened(self):
        company = self.store_a.company
        cases = (
            (self.store_a, {'status': 'SUSPENDED'}), (self.store_a, {'status': 'EXPIRED'}),
            (self.store_a, {'is_deleted': True}), (company, {'is_active': False}), (company, {'is_deleted': True}))
        for record, change in cases:
            with self.subTest(change=change):
                rows = type(record).objects.filter(pk=record.pk)
                before = rows.values(*change).get()
                rows.update(**change)
                page = self._page()
                self.assertContains(page, 'Çıkış Yap', status_code=403)
                response = self.client.post(reverse('accounts:change-two-factor', args=[self.user.pk]))
                self.assertEqual(response.status_code, 403)
                self.assertFalse(response.json()['result'])
                rows.update(**before)
                self.assertEqual(self._page().status_code, 200)

    def test_unsigned_contract_and_admin_stay_open(self):
        type(self.store_a).objects.filter(pk=self.store_a.pk).update(is_active=False)
        self.assertEqual(self._page().status_code, 200)
        type(self.store_a).objects.filter(pk=self.store_a.pk).update(status='SUSPENDED')
        Users.objects.filter(pk=self.admin.pk).update(store=self.store_a)
        self.client.force_login(self.admin)
        self.assertEqual(self._page().status_code, 200)

    def test_two_factor_cannot_be_changed_by_a_link(self):
        Users.objects.filter(pk=self.user.pk).update(activate_2fa=True)
        url = reverse('accounts:change-two-factor', args=[self.user.pk])
        self.assertEqual(self.client.get(url).status_code, 405)
        self.user.refresh_from_db()
        self.assertTrue(self.user.activate_2fa)
        self.client.post(url)
        self.user.refresh_from_db()
        self.assertFalse(self.user.activate_2fa)


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class AnonymousAnswerTests(TwoStoreTestCase):
    """Giriş ve şifre sıfırlama ekranları hangi hesabın var olduğunu söylemez."""

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    def _messages(self, response):
        return [str(m) for m in get_messages(response.wsgi_request)]

    def test_login_says_the_same_for_unknown_user(self):
        answers = [self._messages(self.client.post(reverse('login'), {'username': name, 'password': 'yanlis'}))[-1]
                   for name in ('magaza', 'olmayan')]
        self.assertEqual(answers[0], answers[1])

    def test_reset_says_the_same_for_unknown_address(self):
        answers = [self._messages(self.client.post(reverse('accounts:reset-password'), {'forgot_email': email}))[-1]
                   for email in ('magaza@test.local', 'olmayan@test.local')]
        self.assertEqual(answers[0], answers[1])
        self.assertTrue(all('magaza@test.local' in m.to for m in mail.outbox))


class DuplicateIdentityTests(TwoStoreTestCase):
    """Başka hesabın aynı e-postayı kullanması kimsenin girişini engelleyemez."""

    def setUp(self):
        cache.clear()

    def test_login_with_shared_email(self):
        other = Users.objects.create_user(
            username='MAGAZA', password='baskaSifre1', email='MAGAZA@test.local', store=self.store_b)
        for name in ('magaza', 'magaza@test.local'):
            for password, user in (('pw12345', self.user), ('baskaSifre1', other)):
                with self.subTest(name=name, user=user.username):
                    self.client.logout()
                    self.client.post(reverse('login'), {'username': name, 'password': password})
                    self.assertEqual(self.client.session.get('_auth_user_id'), str(user.pk))

    def test_taken_identity_is_refused(self):
        self.client.force_login(self.admin)
        for data in ({'username': 'MAGAZA', 'email': 'yeni@test.local'}, {'username': 'yeni', 'email': 'Magaza@Test.local'},
                     {'username': 'magaza@test.local', 'email': 'yeni@test.local'}):
            with self.subTest(data=data):
                response = self.client.post(reverse('accounts:add'), {**data, 'store_id': self.store_b.pk}).json()
                self.assertIn('zaten kullanılıyor', response['error_msg'])


class OwnPasswordTests(TwoStoreTestCase):
    def setUp(self):
        super().setUp()
        self.old, self.new = 'Eski-Kasa-4711', 'Yeni-Kasa-4712'
        self.user.set_password(self.old)
        self.user.save()
        self.client.force_login(self.user)

    def change(self, current=None, new=None, again=None, expected=200, **extra):
        new = new or self.new
        response = self.client.post(reverse('accounts:change-own-password'), {
            'current': current or self.old, 'new': new, 'again': again or new, **extra})
        self.assertEqual(response.status_code, expected, response.content[:200])
        self.user.refresh_from_db()

    def test_change_keeps_this_session_and_only_this_account(self):
        other = Users.objects.create_user(username='zweite', password=self.old)
        self.change(record_id=other.pk, user_id=other.pk)
        self.assertTrue(self.user.check_password(self.new))
        other.refresh_from_db()
        self.assertTrue(other.check_password(self.old))
        self.assertContains(self.client.get(reverse('accounts:profile'), headers={'accept': 'text/html'}), 'ownPassword')

    def test_refusals_leave_the_password(self):
        for data in ({'again': 'Baska-Sifre-1'}, {'new': '12345678'}, {'new': 'Ab1-x'}, {'new': self.old}):
            with self.subTest(data=data):
                self.change(expected=400, **data)
        for _round in range(5):
            self.change(current='falsch', expected=400)
        self.change(expected=429)
        self.assertTrue(self.user.check_password(self.old))
