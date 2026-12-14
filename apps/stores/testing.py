"""Mağaza izolasyonu testleri için ortak kurulum (A mağazası: kullanıcının, B: başkasının)."""
from django.contrib.auth import get_user_model
from django.test import TestCase

from apps.crm.packages.models import PackagePermissionMatrix, Packages
from apps.roles.models import Permission
from apps.stores.models import Company, Stores


class TwoStoreTestCase(TestCase):
    permission_codes = ()

    @classmethod
    def setUpTestData(cls):
        package = Packages.objects.create(name='Test')
        for code in cls.permission_codes:
            permission = Permission.objects.create(code=code, name=code)
            PackagePermissionMatrix.objects.create(package=package, permission=permission, available=True)
        cls.store_a, cls.store_b = (
            Stores.objects.create(store_id=f'1000000005{n}', company=Company.objects.create(),
                                  title=str(n), package=package) for n in (1, 2))
        users = get_user_model().objects
        cls.user = users.create_user(
            username='magaza', password='pw12345', email='magaza@test.local', store=cls.store_a)
        cls.admin = users.create_superuser(username='super', password='pw12345', email='super@test.local')

    def setUp(self):
        self.client.force_login(self.user)
