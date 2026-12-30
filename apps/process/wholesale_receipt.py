"""Toptan fişi: tedarikçiyle yapılan her hareketin (mal, ödeme, tahsilat, çevirme, virman…) üst kaydı.

Satırlar, ödemeler ve cari kayıtları `process_no` ile bağlanır; tutarlar burada tutulmaz.
"""
import uuid

from django.conf import settings
from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _lazy


class WholesaleReceipt(models.Model):
    class Kind(models.TextChoices):
        GOODS = 'GOODS', _lazy('Mal Alış / Veriş')
        PAYMENT = 'PAYMENT', _lazy('Ödeme')
        COLLECTION = 'COLLECTION', _lazy('Tahsilat')
        CONVERT = 'CONVERT', _lazy('Borç / Alacak Çevirme')
        BINDING = 'BINDING', _lazy('Açıkta Bağlama')
        VIRMAN = 'VIRMAN', _lazy('Virman')
        ADJUST = 'ADJUST', _lazy('Cari Düzeltme')
        OPENING = 'OPENING', _lazy('Cari Açılış')
        OTHER = 'OTHER', _lazy('Diğer Cari İşlem')

    class Status(models.TextChoices):
        DRAFT = 'DRAFT', _lazy('Taslak')
        COMPLETED = 'COMPLETED', _lazy('Tamamlandı')
        PARTIAL = 'PARTIAL', _lazy('Kısmi İptal')
        CANCELED = 'CANCELED', _lazy('İptal Edildi')

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    process_no = models.CharField(max_length=50)
    store = models.ForeignKey('stores.Stores', on_delete=models.CASCADE, related_name='wholesale_receipts')
    supplier = models.ForeignKey('suppliers.Suppliers', on_delete=models.SET_NULL, null=True, blank=True,
                                 related_name='wholesale_receipts')
    target_supplier = models.ForeignKey('suppliers.Suppliers', on_delete=models.SET_NULL, null=True, blank=True,
                                        related_name='incoming_virmans')
    employee = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                 related_name='wholesale_receipts')
    kind = models.CharField(max_length=12, choices=Kind.choices, default=Kind.GOODS)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.DRAFT)
    note = models.CharField(max_length=255, blank=True, default='')
    # Tamamlanma anındaki kur ve önce/sonra bakiyesi; yalnız gösterim içindir.
    meta = models.JSONField(default=dict, blank=True)
    # Çift tıklama koruması: aynı anahtarla ikinci işlem oluşmaz.
    request_key = models.CharField(max_length=64, null=True, blank=True)
    is_legacy = models.BooleanField(default=False)
    created_at = models.DateTimeField(default=timezone.now)
    canceled_at = models.DateTimeField(null=True, blank=True)
    canceled_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name='+')
    cancel_reason = models.CharField(max_length=255, blank=True, default='')

    class Meta:
        app_label = 'process'
        db_table = 'WholesaleReceipts'
        ordering = ['-created_at']
        indexes = [models.Index(fields=['store', 'supplier', '-created_at'], name='wr_store_sup_date_idx')]
        constraints = [
            models.UniqueConstraint(fields=['store', 'process_no'], name='uq_wr_store_process_no'),
            models.UniqueConstraint(fields=['store', 'request_key'], name='uq_wr_store_request_key',
                                    condition=models.Q(request_key__isnull=False)),
        ]

    def __str__(self):
        return self.process_no


def kind_from_process_no(process_no):
    """Fiş kaydı olmadan yazılmış cari hareketinin türü, numara önekinden."""
    no = (process_no or '').upper()
    for prefix, kind in (('OB-', 'OPENING'), ('OB', 'BINDING'), ('ADJ-', 'ADJUST'), ('REV-', 'OTHER'),
                         ('P', 'PAYMENT'), ('C2', 'CONVERT')):
        if no.startswith(prefix):
            return kind
    return 'OTHER'
