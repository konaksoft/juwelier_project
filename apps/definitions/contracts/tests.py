"""Sözleşme yalnız SMS ile giden kodla imzalanır; imzalı PDF'i yalnız ilgili firma ve platform indirir."""
import base64
from unittest.mock import patch

from django.core.cache import cache
from django.urls import reverse

from apps.definitions.contracts.models import ContractProcess, Contracts
from apps.stores.testing import TwoStoreTestCase

SMS = 'apps.definitions.contracts.views.NetgsmService'
PNG = 'data:image/png;base64,' + base64.b64encode(b'imza').decode()


class ContractSigningTests(TwoStoreTestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        pdf = patch('apps.definitions.contracts.views.pisa.CreatePDF')  # yazı tipi dosyası Windows'ta açılamıyor
        pdf.start().return_value.err = 0
        self.addCleanup(pdf.stop)
        self.process = ContractProcess.objects.create(
            company=self.store_a.company, store=self.store_a, signer_phone='5550000000',
            contract=Contracts.objects.create(name='Sözleşme', description='Metin'))

    def _confirm(self, code=None):
        data = {'token': self.process.token}
        if code is not None:
            data['code'] = code
        with patch('apps.definitions.contracts.views.default_storage.save'), \
                patch('apps.definitions.contracts.views.EmailMessage'):
            response = self.client.post(reverse('contracts:public_confirm'), data).json()
        self.process.refresh_from_db()
        return response

    def _send(self, result, signature=PNG):
        with patch(SMS) as service, patch.object(ContractProcess._meta.get_field('signature_image').storage,
                                                 'save', return_value='imza.png'):
            service.return_value.send_otp.return_value = result
            response = self.client.post(reverse('contracts:public_send_sms'),
                                        {'token': self.process.token, 'signature_data': signature}).json()
        self.process.refresh_from_db()
        return response

    def test_no_code_sent(self):
        for code in (None, '', 'None'):
            with self.subTest(code=code):
                self.assertTrue(self._confirm(code).get('error'))
                self.assertEqual(self.process.status, 'PENDING')

    def test_failed_sms_leaves_no_code(self):
        self._send({'result': False, 'msg': 'hata'})
        self.assertIsNone(self.process.verification_code)

    def test_sign_with_code(self):
        self.assertTrue(self._send({'result': True, 'job_id': '1'}).get('result'))
        self.assertTrue(self._confirm('000000').get('error'))
        self.assertEqual(self._confirm(self.process.verification_code), {'result': True})
        self.assertEqual(self.process.status, 'SIGNED')

    def test_guessing_is_limited(self):
        ContractProcess.objects.update(verification_code='123456')
        for _ in range(5):
            self._confirm('000000')
        self.assertTrue(self._confirm('123456').get('error'))
        self.assertEqual(self.process.status, 'PENDING')

    def test_signature_must_be_an_image(self):
        bad = 'data:text/html;base64,' + base64.b64encode(b'<script>').decode()
        self.assertTrue(self._send({'result': True}, bad).get('error'))
        self.assertFalse(self.process.signature_image)

    def test_download(self):
        ContractProcess.objects.update(status='SIGNED')
        url = reverse('contracts:download_pdf', args=[self.process.token])
        for user, status in ((self.user, 200), (self.admin, 200)):
            self.client.force_login(user)
            self.assertEqual(self.client.get(url).status_code, status)
        self.user.store = self.store_b
        self.user.save()
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(url).status_code, 404)
