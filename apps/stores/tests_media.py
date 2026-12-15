"""Yüklenen dosyaların denetimi ve /media/ adreslerinin kime açık olduğu."""
import shutil
import tempfile
from pathlib import Path

from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, override_settings

from apps.customers.models import Customers
from apps.dashboard.models import GeneratedReports
from apps.helpers.media_access import remember_report_owner
from apps.helpers.uploads import InvalidUpload, clean_attachment
from apps.stores.testing import TwoStoreTestCase


class AttachmentTests(SimpleTestCase):
    def test_only_documents_with_unguessable_names(self):
        for name in ('sayfa.html', 'resim.svg', 'betik.js', 'program.exe', 'uzantisiz'):
            with self.subTest(name=name), self.assertRaises(InvalidUpload):
                clean_attachment(SimpleUploadedFile(name, b'x'))
        names = {clean_attachment(SimpleUploadedFile('Fatura.PDF', b'x')).name for _ in range(2)}
        self.assertEqual(len(names), 2)
        self.assertIsNone(clean_attachment(None))


class MediaAccessTests(TwoStoreTestCase):
    def setUp(self):
        super().setUp()
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        self.addCleanup(cache.clear)
        settings = override_settings(MEDIA_ROOT=root, DEBUG=True)
        settings.enable()
        self.addCleanup(settings.disable)
        for path in ('customers/identity/a.png', 'customers/identity/b.png', 'reports/2026/12/r.pdf',
                     'CompanyBackups/y.json', 'Products/u.png'):
            file = Path(root, path)
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(b'x')
        for store, name in ((self.store_a, 'a'), (self.store_b, 'b')):
            customer = Customers.objects.create(
                first_name=name, last_name='x', phone=f'500{name}',
                identification_front_image=f'customers/identity/{name}.png')
            customer.store.add(store)
        GeneratedReports.objects.create(task_id='t1', report_type='x', file='reports/2026/12/r.pdf')
        remember_report_owner('t1', self.user)

    def _status(self, path):
        response = self.client.get('/media/' + path)
        if response.streaming:
            b''.join(response.streaming_content)
        return response.status_code

    def test_store_user_opens_only_own_files(self):
        expected = {
            'customers/identity/a.png': 200, 'customers/identity/b.png': 404, 'reports/2026/12/r.pdf': 200,
            'CompanyBackups/y.json': 404, 'Products/u.png': 200, 'Products/../CompanyBackups/y.json': 404,
            'Products/%2e%2e/customers/identity/b.png': 404, 'customers//identity/b.png': 404,
            'CUSTOMERS/identity/b.png': 404,
        }
        for path, status in expected.items():
            with self.subTest(path=path):
                self.assertEqual(self._status(path), status)

    def test_anonymous_and_admin(self):
        self.client.logout()
        self.assertEqual(self._status('customers/identity/a.png'), 404)
        self.assertEqual(self._status('reports/2026/12/r.pdf'), 404)
        self.assertEqual(self._status('Products/u.png'), 200)
        self.client.force_login(self.admin)
        for path in ('customers/identity/a.png', 'customers/identity/b.png', 'CompanyBackups/y.json'):
            self.assertEqual(self._status(path), 200)
