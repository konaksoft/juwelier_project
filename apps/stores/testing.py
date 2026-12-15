"""Mağaza izolasyonu testleri için ortak kurulum (A mağazası: kullanıcının, B: başkasının)."""
from django.contrib.auth import get_user_model
from django.test import TestCase

from apps.crm.packages.models import PackagePermissionMatrix, Packages
from apps.roles.models import Permission, RoleDetail, Roles
from apps.stores.models import Company, Stores


class TwoStoreTestCase(TestCase):
    permission_codes = ()
    # Mağaza Admin rolündeki menüler: Ana Sayfa, Ürün, Barkod, Kasa, Toptan, İşlemler, Banka
    # Mağaza Admin rolündeki menüler
    menu_codes = (
        'ABC1001D', 'ABC1002D', 'ABC1003D', 'ABC1006D', 'ABC1007D', 'ABC1008D', 'ABC1009D', 'ABC1011D', 'ABC1012D',
        'ABC1015D', 'ABC1016D', 'ABC1017D', 'ABC1030D', 'ABC1062D', 'ABC1310D', 'ABC1544D', 'ABC1706D', 'ABC1908D',
        'ABC9008D', 'ABCD005D', 'STORE_TRANSFERS_TRANSFER_INDEX')

    @classmethod
    def setUpTestData(cls):
        package = Packages.objects.create(name='Test')
        for code in cls.permission_codes:
            permission = Permission.objects.create(code=code, name=code)
            PackagePermissionMatrix.objects.create(package=package, permission=permission, available=True)
        cls.store_a, cls.store_b = (
            Stores.objects.create(store_id=f'1000000005{n}', company=Company.objects.create(),
                                  title=str(n), package=package) for n in (1, 2))
        role = Roles.objects.create(name='Test Admin', category='STORE') if cls.menu_codes else None
        for code in cls.menu_codes:
            menu = Permission.objects.create(code=code, name=code)
            RoleDetail.objects.create(role=role, permission=menu, status=True)
        users = get_user_model().objects
        cls.user = users.create_user(
            username='magaza', password='pw12345', email='magaza@test.local', store=cls.store_a,
            role=role)
        cls.admin = users.create_superuser(username='super', password='pw12345', email='super@test.local')

    def setUp(self):
        self.client.force_login(self.user)
