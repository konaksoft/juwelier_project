"""Kullanıcıya dönen metinler: teknik hata, sağlayıcı şifresi ve Excel formülü dışarı çıkmaz."""
import io
from unittest import mock

import openpyxl
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import IntegrityError
from django.test import SimpleTestCase
from django.urls import reverse

from apps.definitions.contracts.models import ContractProcess
from apps.definitions.sms_profiles.models import SmsProfiles
from apps.gold_purchases.models import BarcodeTemplate
from apps.helpers.errors import UNEXPECTED, error_text
from apps.helpers.spreadsheets import csv_text, plain_cells
from apps.stores.testing import TwoStoreTestCase


class OutputTests(SimpleTestCase):
    def test_error_text(self):
        self.assertEqual(error_text(ValueError('Tutar geçersiz.')), 'Tutar geçersiz.')
        self.assertIn('Stok yok', error_text(ValidationError('Stok yok')))
        for exc in (IntegrityError('relation "Users"'), KeyError('x'), FileNotFoundError('C:/gizli')):
            self.assertEqual(error_text(exc), UNEXPECTED)

    def test_formula_is_written_as_text(self):
        workbook = openpyxl.Workbook()
        workbook.active.append(['=1+1', 5, 'Ad'])
        buffer = io.BytesIO()
        plain_cells(workbook).save(buffer)
        cells = openpyxl.load_workbook(buffer).active[1]
        self.assertEqual([(c.value, c.data_type) for c in cells], [('=1+1', 's'), (5, 'n'), ('Ad', 's')])
        self.assertEqual([csv_text(v) for v in ('=A1', '@x', '-5,20', '-', 'Ad', 3)],
                         ["'=A1", "'@x", '-5,20', '-', 'Ad', 3])


class ScreenTests(TwoStoreTestCase):
    permission_codes = ('GOLD_PURCHASES_GOLD_PURCHASES_INDEX',)

    def test_print_page_does_not_echo_the_request(self):
        response = self.client.get(reverse('gold-purchases:print-barcode-normal'), {'ids': '<script>alert(1)</script>'})
        self.assertEqual(response.status_code, 400)
        self.assertNotIn(b'script', response.content)

    def test_template_data_stays_inside_the_attribute(self):
        template = BarcodeTemplate(extra_data={'a': "x' onclick='alert(1)"})
        from django.template import Context, Template
        html = Template('<b data-extra-data="{{ t.extra_json }}">').render(Context({'t': template}))
        self.assertNotIn("'", html)
        self.assertEqual(html.count('"'), 2)

    def test_sms_password_is_never_sent_and_survives_an_edit(self):
        self.client.force_login(self.admin)
        profile = SmsProfiles.objects.create(name='P', username='u', password='cokGizli')
        page = self.client.get(reverse('sms-profiles:get-all'), {
            'draw': 1, 'start': 0, 'length': 10, 'search[value]': '', 'order[0][column]': 0,
            'order[0][dir]': 'asc', 'columns[0][data]': 'name'})
        self.assertContains(page, '"name": "P"')
        self.assertNotContains(page, 'cokGizli')
        self.client.post(reverse('sms-profiles:add'), {'record_id': profile.pk, 'name': 'Yeni', 'password': ''})
        profile.refresh_from_db()
        self.assertEqual((profile.name, profile.password), ('Yeni', 'cokGizli'))

    def test_contract_code_requests_are_limited(self):
        cache.clear()
        process = ContractProcess.objects.create(company=self.store_a.company, store=self.store_a)
        data = {'token': process.token, 'signature_data': ''}
        with mock.patch('apps.definitions.contracts.views.NetgsmService'):
            codes = [self.client.post(reverse('contracts:public_send_sms'), data).status_code for _ in range(6)]
        self.assertEqual(codes, [200] * 5 + [429])
