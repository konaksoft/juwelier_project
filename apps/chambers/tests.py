from django.urls import reverse

from apps.accounts.models import Users
from apps.chambers.models import ChamberProductPrice, Chambers
from apps.products.models import Products
from apps.roles.models import Roles
from apps.stores.testing import TwoStoreTestCase


class PresidentProductTests(TwoStoreTestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.role = Roles.objects.create(name='Dernek', category='CHAMBER')
        cls.president = Users.objects.create_user(username='baskan', role=cls.role, is_staff=True)
        cls.chamber = Chambers.objects.create(name='Oda', president_user=cls.president)
        cls.chamber.companies.add(cls.store_a.company)
        cls.member, cls.foreign, cls.shared = (
            Products.objects.create(name=n, store=s, buy_price_hs=5, sale_price_hs=6)
            for n, s in (('Uye', cls.store_a), ('Yabanci', cls.store_b), ('Ortak', None)))

    def setUp(self):
        self.client.force_login(self.president)

    def test_only_member_and_shared_products(self):
        rows = self.client.get(reverse('chambers:dashboard-products'), {'length': -1}).json()['data']
        prices = {r['name']: r['global_buy_hs'] for r in rows}
        self.assertNotIn('Yabanci', prices)
        self.assertEqual((prices['Uye'], prices['Ortak']), (0, 5))

    def test_price_of_foreign_product_is_not_saved(self):
        for product in (self.member, self.foreign):
            self.client.post(reverse('chambers:dashboard-save-prices'), {
                'items': f'[{{"product_id": "{product.pk}", "updated_data": {{"chamber_buy_hs": "4"}}}}]'})
        self.assertEqual([p.product for p in ChamberProductPrice.objects.all()], [self.member])

    def test_disabled_role(self):
        Roles.objects.filter(pk=self.role.pk).update(is_active=False)
        self.assertEqual(self.client.get(reverse('chambers:dashboard-products')).status_code, 403)
