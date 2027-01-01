from datetime import date, timedelta
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Users
from apps.customers.models import Customers
from apps.customers.share import bank_details, giro_code
from apps.dashboard.notices import notices
from apps.invoices.models import InvoiceSettings
from apps.process.models import Process
from apps.repairs.models import Repairs
from apps.reports.models import DayEndClosing
from apps.store_transfers.models import StoreTransfer
from apps.stores.models import Stores

IBAN = 'DE89370400440532013000'


class Base(TestCase):
    def setUp(self):
        self.store = Stores.objects.create(title='Köln')
        self.user = Users.objects.create_superuser(username='chef', password='x', email='chef@example.com')
        self.user.store = self.store
        self.user.save()
        self.client.force_login(self.user)


class NoticeTests(Base):
    def titles(self):
        return {row['title']: row['count'] for row in notices(self.user)}

    def test_empty_store_has_no_notice(self):
        self.assertEqual(self.client.get(reverse('dashboard:notices')).json(), {'items': [], 'total': 0})

    def test_only_transfers_sent_to_this_store(self):
        other = Stores.objects.create(title='Bonn')
        late = timezone.localdate() - timedelta(days=1)
        make = lambda source, target: StoreTransfer.objects.create(
            source_store=source, destination_store=target, status='IN_TRANSIT', expected_arrival_date=late)
        make(other, self.store), make(self.store, other)
        row, = notices(self.user)
        self.assertEqual((row['count'], row['tone']), (1, 'danger'))

    def test_repair_waiting_too_long(self):
        customer = Customers.objects.create(first_name='Eva', last_name='Klein')
        customer.store.add(self.store)
        for days in (20, 3):
            Repairs.objects.create(customer=customer, store=self.store, price=Decimal('10'), status='ready_for_pickup',
                                   ready_for_pickup_at=timezone.now() - timedelta(days=days))
        self.assertEqual(self.titles(), {'Teslim alınmayan tamir': 1})

    def test_unclosed_day_only_for_stores_that_close_days(self):
        yesterday = timezone.now() - timedelta(days=1)
        process = Process.objects.create(store=self.store, transaction_type='SALE', is_status='COMPLETED', piece=1, amount=1)
        Process.objects.filter(pk=process.pk).update(date=yesterday)
        self.assertEqual(self.titles(), {})
        DayEndClosing.objects.create(store=self.store, date=date(2020, 1, 1))
        self.assertEqual(self.titles(), {'Kapatılmamış gün': 1})
        DayEndClosing.objects.create(store=self.store, date=timezone.localtime(yesterday).date())
        self.assertEqual(self.titles(), {})


class ShareTests(Base):
    def test_giro_code_lines(self):
        self.assertEqual(giro_code('Juwelier Köln GmbH', IBAN, 'COBADEFFXXX', Decimal('12.3'), 'RE 1\nTeil 2').split('\n'),
                         ['BCD', '002', '1', 'SCT', 'COBADEFFXXX', 'Juwelier Köln GmbH', IBAN, 'EUR12.30', '', '', 'RE 1 Teil 2'])

    def test_accounts_and_amount(self):
        InvoiceSettings.objects.create(store=self.store, legal_name='Juwelier Köln GmbH', iban=IBAN, bank_name='Commerzbank')
        account, = self.client.post(reverse('customers:share'), {'amount': '50'}).json()['accounts']
        self.assertEqual(account['iban_text'], 'DE89 3704 0044 0532 0130 00')
        self.assertIn('<svg', account['qr'])
        for amount in ('0', '-5', 'abc', 'NaN', '1e30'):
            self.assertEqual(self.client.post(reverse('customers:share'), {'amount': amount}).status_code, 400)

    def test_wrong_iban_is_not_shown(self):
        InvoiceSettings.objects.create(store=self.store, iban='DE00370400440532013000')
        self.assertEqual(bank_details(self.store), [])
