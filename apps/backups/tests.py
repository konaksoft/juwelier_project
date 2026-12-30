"""Yedek dosyası yalnız ait olduğu firmaya yazar; yetki veremez, başka dosyayı gösteremez."""
import io
import json
import tempfile
import zipfile
from pathlib import Path

from django.core.files.base import ContentFile
from django.test import override_settings
from PIL import Image

from apps.accounts.models import Users
from apps.backups.models import CompanyBackup
from apps.backups.services import BackupService
from apps.backups.smart_export import SmartExportService
from apps.backups.smart_restore import SmartRestoreService
from apps.customers.models import Customers
from apps.gold_purchases.models import GoldPurchases
from apps.products.models import Products, StoreProductSetting
from apps.stock_management.models import CostAdjustment, StockSnapshot
from apps.stores.testing import TwoStoreTestCase
from apps.suppliers.models import Suppliers


def picture():
    buffer = io.BytesIO()
    Image.new('RGB', (2, 2)).save(buffer, 'PNG')
    return buffer.getvalue()


class BackupTests(TwoStoreTestCase):
    def setUp(self):
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.media = Path(folder.name) / 'media'
        self.media.mkdir()
        settings = override_settings(MEDIA_ROOT=str(self.media))
        settings.enable()
        self.addCleanup(settings.disable)

    def write(self, rel, data=b'x'):
        path = self.media / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    # ── Tam yedek ──
    def full(self, change=None, media=None):
        backup = BackupService(self.store_a.company_id).create_backup_zip(include_media=True)
        with zipfile.ZipFile(backup.backup_file.path) as source:
            files = {name: source.read(name) for name in source.namelist()}
        backup.backup_file.close()
        for section in [n for n in files if n.startswith('db/')]:
            rows = json.loads(files[section])
            if change:
                change(section, rows)
            files[section] = json.dumps(rows).encode()
        files.update({f'media/{k}': v for k, v in (media or {}).items()})
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, 'w') as target:
            for name, data in files.items():
                target.writestr(name, data)
        copy = CompanyBackup(company=self.store_a.company, status='COMPLETED')
        copy.backup_file.save('kopya.zip', ContentFile(buffer.getvalue()))
        return BackupService(self.store_a.company_id).restore_backup(copy.pk, self.admin)

    def test_untouched_backup_is_restored(self):
        product = Products.objects.create(name='Yüzük', store=self.store_a, gram=1)
        customer = Customers.objects.create(first_name='A', last_name='B')
        customer.store.add(self.store_a)
        ok, message = self.full()
        self.assertTrue(ok, message)
        self.assertTrue(Products.objects.filter(pk=product.pk, store=self.store_a).exists())
        self.assertTrue(Customers.objects.filter(pk=customer.pk, store=self.store_a).exists())
        self.assertTrue(Users.objects.get(pk=self.user.pk).check_password('pw12345'))

    def test_shared_product_stock_and_settings_survive_restore(self):
        coin = Products.objects.create(name='Ortak sikke', gram=2, is_gram_bullion=False)
        StockSnapshot.objects.create(store=self.store_a, product=coin, stock_pieces=3, stock_gram=6)
        StoreProductSetting.objects.create(store=self.store_a, product=coin, is_hidden=True)
        first = CostAdjustment.objects.create(store=self.store_a, product=coin, quantity=3, old_unit_cost=1,
                                              new_unit_cost=2, reason='OPENING')
        CostAdjustment.objects.create(store=self.store_a, product=coin, quantity=3, old_unit_cost=2,
                                      new_unit_cost=1, reason='OPENING', reversal_of=first)
        ok, message = self.full()
        self.assertTrue(ok, message)
        self.assertEqual(StockSnapshot.objects.get(store=self.store_a, product=coin).stock_pieces, 3)
        self.assertTrue(StoreProductSetting.objects.get(store=self.store_a, product=coin).is_hidden)
        self.assertEqual(CostAdjustment.objects.filter(store=self.store_a, product=coin).count(), 2)

    def test_backup_cannot_give_rights(self):
        def change(section, rows):
            for row in rows:
                if row['model'] == 'accounts.users':
                    row['fields'].update(is_superuser=True, is_staff=True)

        ok, message = self.full(change)
        self.assertTrue(ok, message)
        user = Users.objects.get(pk=self.user.pk)
        self.assertEqual((user.is_superuser, user.is_staff), (False, False))

    def test_foreign_rows_are_refused_and_nothing_changes(self):
        foreign = Suppliers.objects.create(store=self.store_b, company_name='Yabancı')
        own = Suppliers.objects.create(store=self.store_a, company_name='Kendi')

        def to_other_store(section, rows):
            for row in rows:
                if row['model'] == 'suppliers.suppliers':
                    row['fields']['store'] = str(self.store_b.pk)

        def overwrite(section, rows):
            for row in rows:
                if row['model'] == 'suppliers.suppliers':
                    row['pk'] = str(foreign.pk)

        def take_store(section, rows):
            for row in rows:
                if row['model'] == 'stores.stores':
                    row['pk'] = str(self.store_b.pk)

        def other_model(section, rows):
            if section.endswith('foundation.json'):
                rows.append({'model': 'roles.permission', 'pk': str(foreign.pk), 'fields': {'code': 'X', 'name': 'X'}})

        for change in (to_other_store, overwrite, take_store, other_model):
            with self.subTest(change=change.__name__):
                self.assertFalse(self.full(change)[0])
                foreign.refresh_from_db()
                self.assertEqual(foreign.company_name, 'Yabancı')
                self.assertTrue(Suppliers.objects.filter(pk=own.pk, store=self.store_a).exists())

    def test_media_of_other_stores_is_not_overwritten(self):
        self.write('Products/baska.png', b'eski')
        self.write('Products/kendi.png', b'eski')
        Products.objects.create(name='K', store=self.store_a, image='Products/kendi.png')
        ok, message = self.full(media={
            'Products/baska.png': b'yeni', 'Products/kendi.png': b'yeni', 'x.py': b'yeni', '../kacak.png': b'yeni'})
        self.assertTrue(ok, message)
        self.assertEqual((self.media / 'Products/baska.png').read_bytes(), b'eski')
        self.assertEqual((self.media / 'Products/kendi.png').read_bytes(), b'yeni')
        self.assertFalse((self.media / 'x.py').exists() or (self.media.parent / 'kacak.png').exists())

    # ── Akıllı paket ──
    def restore_customer(self, path, media=None):
        payload = {'export_type': 'customers_smart', 'items': [{
            'customer': {'first_name': 'Y', 'last_name': path, 'customer_number': str(abs(hash(path)))[:8]},
            'identity_images': {'front': path}}]}
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, 'w') as target:
            target.writestr('payload.json', json.dumps(payload))
            for name, data in (media or {}).items():
                target.writestr(f'media/{name}', data)
        report = SmartRestoreService(self.store_a.pk).restore_from_payload(buffer.getvalue(), self.user)
        self.assertTrue(report['success'], report)
        return Customers.objects.get(last_name=path).identification_front_image.name

    def test_smart_package_cannot_point_at_server_files(self):
        self.write('customers/identity/baska.png', picture())
        self.write('../gizli.png', picture())
        for path in ('customers/identity/baska.png', '../gizli.png', str(self.media.parent / 'gizli.png')):
            with self.subTest(path=path):
                self.assertFalse(self.restore_customer(path))

    def test_smart_package_image_gets_a_new_name(self):
        self.write('customers/identity/baska.png', b'eski')
        name = self.restore_customer('customers/identity/baska.png', {'customers/identity/baska.png': picture()})
        self.assertNotEqual(name, 'customers/identity/baska.png')
        self.assertEqual((self.media / name).read_bytes(), picture())
        self.assertEqual((self.media / 'customers/identity/baska.png').read_bytes(), b'eski')

    def test_product_package_round_trip(self):
        self.write('Products/y.png', picture())
        product = Products.objects.create(
            name='Yüzük', barcode='YZK1', store=self.store_a, gram=2, image='Products/y.png')
        GoldPurchases.objects.create(store=self.store_a, product=product, created_by=self.user)
        export = SmartExportService(self.store_a.pk)
        data, _ = export.export_as_zip(export.export_gold_purchases(), 'gold_purchases', optimize_media=False)
        report = SmartRestoreService(self.store_b.pk).restore_from_payload(data, self.admin)
        self.assertTrue(report['success'], report)
        copy = Products.objects.get(store=self.store_b, name='Yüzük')
        self.assertNotEqual(copy.image.name, product.image.name)
        self.assertEqual((self.media / copy.image.name).read_bytes(), picture())

    def test_export_reads_only_pictures_in_media(self):
        self.write('../gizli.png', picture())
        self.write('ayar.txt', b'gizli')
        self.write('urun.png', picture())
        payload = {'export_type': 'gold_purchases_smart',
                   'items': [{'product': {'image_path': p}} for p in ('../gizli.png', 'ayar.txt', 'urun.png')]}
        data, _ = SmartExportService(self.store_a.pk).export_as_zip(payload, 'gold_purchases', optimize_media=False)
        names = [n for n in zipfile.ZipFile(io.BytesIO(data)).namelist() if n.startswith('media/')]
        self.assertEqual(names, ['media/urun.png'])

    def test_package_cannot_create_shared_currency_product(self):
        report = SmartRestoreService(self.store_a.pk).restore_from_payload({
            'export_type': 'gold_purchases_smart',
            'items': [{'product': {'name': 'USDEUR', 'barcode': 'K1', 'gram': '1', 'is_currency': True}}]}, self.user)
        self.assertTrue(report['success'], report)
        # Hazır listedeki ortak USDEUR'dan ayrı, mağazanın kendi ürünü olarak gelir
        self.assertFalse(Products.objects.get(name='USDEUR', store=self.store_a).is_currency)
