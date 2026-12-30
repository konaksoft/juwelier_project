"""Bilezik toplu durum değiştirme yalnız kendi mağazasında çalışır."""
from django.urls import reverse

from apps.bracelets.models import Bracelets
from apps.products.models import Products
from apps.stores.testing import TwoStoreTestCase


class BraceletsIsolationTests(TwoStoreTestCase):
    permission_codes = ('BRACELETS_CHANGE_STATUS',)

    def test_change_status(self):
        own, foreign = (
            Bracelets.objects.create(store=s, created_by=self.user, product=Products.objects.create(name='U', store=s))
            for s in (self.store_a, self.store_b))
        url = reverse('bracelets:change-status')
        self.assertEqual(self.client.post(url, {'ids[]': [own.pk, foreign.pk]}).status_code, 404)
        self.assertEqual(Bracelets.objects.filter(is_active=True).count(), 2)
        self.assertEqual(Products.objects.filter(name='U', is_active=True).count(), 2)
        self.assertTrue(self.client.post(url, {'ids[]': [own.pk]}).json()['result'])
        own.refresh_from_db()
        self.assertFalse(own.is_active)
        self.client.force_login(self.admin)
        self.assertTrue(self.client.post(url, {'ids[]': [foreign.pk]}).json()['result'])
