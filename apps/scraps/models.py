from django.db import models
from apps.accounts.models import *
from apps.products.models import *
from apps.suppliers.models import Suppliers
from django.utils import timezone
from django.utils.translation import gettext_lazy as _lazy

class Scraps(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    product = models.ForeignKey(Products, on_delete=models.CASCADE, null=True, blank=True,related_name='products')
    store = models.ForeignKey(Stores, on_delete=models.CASCADE, null=True, blank=True)
    created_by = models.ForeignKey(Users, on_delete=models.CASCADE, related_name='scraps', null=True, blank=True)
    created_on = models.DateTimeField(auto_now_add=True)
    is_status = models.BooleanField(default=True, null=True, blank=True)
    is_active = models.BooleanField(default=True, null=True, blank=True)
    is_deleted = models.BooleanField(default=False, null=True, blank=True)

    class Meta:
        db_table = 'Scraps'


class WorkshopBatch(models.Model):
    """Atölyeye gönderilen hurda fişi (apps/scraps/workshop.py). Hurda stoktan çıkar, mağazanın varlığı olarak kalır."""

    class Status(models.TextChoices):
        OPEN = 'OPEN', _lazy('Atölyede')
        PARTIAL = 'PARTIAL', _lazy('Kısmen döndü')
        DONE = 'DONE', _lazy('Tamamlandı')
        CANCELED = 'CANCELED', _lazy('İptal')

    class Work(models.TextChoices):
        MELT = 'MELT', _lazy('Eritme')
        REPAIR = 'REPAIR', _lazy('Tamir')
        CONVERT = 'CONVERT', _lazy('Dönüştürme')
        ADJUST = 'ADJUST', _lazy('Ayar Düzeltme')

    ACTIVE = ('OPEN', 'PARTIAL')

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    store = models.ForeignKey(Stores, on_delete=models.CASCADE, related_name='+')
    workshop = models.ForeignKey('workshops.Workshops', on_delete=models.PROTECT, related_name='scrap_batches')
    number = models.CharField(max_length=20)
    material = models.CharField(max_length=10, default='GOLD')
    work = models.CharField(max_length=10, choices=Work.choices, default=Work.MELT)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.OPEN)
    expected_on = models.DateField(null=True, blank=True)
    expected_loss = models.DecimalField(max_digits=12, decimal_places=3, null=True, blank=True)
    note = models.CharField(max_length=500, blank=True, default='')
    request_key = models.CharField(max_length=64, null=True, blank=True)
    created_by = models.ForeignKey(Users, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_on = models.DateTimeField(auto_now_add=True)
    closed_on = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = 'ScrapWorkshopBatch'
        ordering = ['-created_on']
        constraints = [models.UniqueConstraint(fields=['store', 'number'], name='uq_scrap_batch_number'),
                       models.UniqueConstraint(fields=['store', 'request_key'], name='uq_scrap_batch_request')]
        indexes = [models.Index(fields=['store', 'status'], name='scrap_batch_status_idx')]

    def __str__(self):
        return self.number


class WorkshopBatchItem(models.Model):
    """Gönderilen havuz; milyem ve gram maliyeti gönderim anındaki değerdir."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    batch = models.ForeignKey(WorkshopBatch, on_delete=models.CASCADE, related_name='items')
    product = models.ForeignKey(Products, on_delete=models.PROTECT, related_name='+')
    gram = models.DecimalField(max_digits=12, decimal_places=3)
    mileage = models.DecimalField(max_digits=7, decimal_places=3)
    cost_hs = models.DecimalField(max_digits=18, decimal_places=4, default=0)
    cost_eur = models.DecimalField(max_digits=18, decimal_places=2, default=0)

    class Meta:
        db_table = 'ScrapWorkshopItem'

    @property
    def has(self):
        return (self.gram * self.mileage / 1000).quantize(Decimal('0.001'))


class WorkshopBatchReturn(models.Model):
    """Atölyeden dönen metal. Geri alınan satır silinmez, işaretlenir."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    batch = models.ForeignKey(WorkshopBatch, on_delete=models.CASCADE, related_name='returns')
    product = models.ForeignKey(Products, on_delete=models.PROTECT, related_name='+')
    gram = models.DecimalField(max_digits=12, decimal_places=3)
    mileage = models.DecimalField(max_digits=7, decimal_places=3)
    cost_eur = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    labor_entry = models.ForeignKey('banking.IncomeExpenseLedger', on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name='+')
    note = models.CharField(max_length=500, blank=True, default='')
    request_key = models.CharField(max_length=64, null=True, blank=True)
    created_by = models.ForeignKey(Users, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_on = models.DateTimeField(auto_now_add=True)
    undone_by = models.ForeignKey(Users, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    undone_on = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = 'ScrapWorkshopReturn'
        ordering = ['created_on']
        constraints = [models.UniqueConstraint(fields=['batch', 'request_key'], name='uq_scrap_return_request')]

    @property
    def has(self):
        return (self.gram * self.mileage / 1000).quantize(Decimal('0.001'))
