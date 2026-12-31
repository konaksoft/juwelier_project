"""Mağaza içindeki depolar, vitrinler ve gişeler.

Mağazanın toplam stoğu yine StockSnapshot'tadır; buradaki tablolar yalnız o toplamın yerini gösterir. Ana deponun
stoğu ayrıca yazılmaz: toplam eksi diğer depolar. Bu yüzden depo açılmamış mağazada hiçbir şey değişmez.
Mağazanın ana depodan başka deposu yoksa depo ekranları ve depo seçimi görünmez.
"""
import uuid
from decimal import Decimal

from django.db import models
from django.db.models import F, Q
from django.utils.translation import gettext_lazy as _


class Warehouse(models.Model):
    class Kind(models.TextChoices):
        MAIN = 'MAIN', _('Ana Depo')
        SHOWCASE = 'SHOWCASE', _('Vitrin')
        COUNTER = 'COUNTER', _('Gişe')
        SCRAP = 'SCRAP', _('Hurda Deposu')
        WHOLESALE = 'WHOLESALE', _('Toptan Deposu')
        WORKSHOP = 'WORKSHOP', _('Atölye Bekleme Deposu')
        OTHER = 'OTHER', _('Diğer')

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    store = models.ForeignKey('stores.Stores', on_delete=models.CASCADE, related_name='warehouses')
    name = models.CharField(_('Depo adı'), max_length=120)
    code = models.CharField(_('Kısa kod'), max_length=20, blank=True, default='')
    kind = models.CharField(_('Tür'), max_length=12, choices=Kind.choices, default=Kind.OTHER)
    note = models.CharField(_('Not'), max_length=255, blank=True, default='')
    is_main = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)
    created_on = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'KP_Warehouse'
        ordering = ['-is_main', 'name']
        constraints = [
            models.UniqueConstraint(fields=['store', 'name'], condition=Q(is_active=True), name='kp_wh_store_name'),
            models.UniqueConstraint(fields=['store'], condition=Q(is_main=True), name='kp_wh_one_main'),
        ]

    def __str__(self):
        return self.name


class WarehouseStock(models.Model):
    """Ana depo dışındaki bir depoda duran miktar."""
    warehouse = models.ForeignKey(Warehouse, on_delete=models.CASCADE, related_name='stocks')
    product = models.ForeignKey('products.Products', on_delete=models.CASCADE, related_name='warehouse_stocks')
    gram = models.DecimalField(max_digits=14, decimal_places=4, default=Decimal('0'))
    pieces = models.IntegerField(default=0)

    class Meta:
        db_table = 'KP_WarehouseStock'
        constraints = [
            models.UniqueConstraint(fields=['warehouse', 'product'], name='kp_whs_unique'),
            models.CheckConstraint(condition=Q(gram__gte=0, pieces__gte=0), name='kp_whs_not_negative'),
        ]


class WarehouseStaff(models.Model):
    """Personelin çalıştığı depo. Mağaza yöneticisi bütün depoları kullanır, burada kaydı gerekmez."""
    warehouse = models.ForeignKey(Warehouse, on_delete=models.CASCADE, related_name='staff')
    user = models.ForeignKey('accounts.Users', on_delete=models.CASCADE, related_name='warehouse_assignments')

    class Meta:
        db_table = 'KP_WarehouseStaff'
        constraints = [models.UniqueConstraint(fields=['warehouse', 'user'], name='kp_whstaff_unique')]


class WarehouseTransfer(models.Model):
    """Depolar arası mal ve para geçişi. Karşı taraf onaylayana kadar mal çıktığı depoda sayılır."""

    class Status(models.TextChoices):
        SENT = 'SENT', _('Teslim alınması bekleniyor')
        REQUESTED = 'REQUESTED', _('Talep edildi')
        DONE = 'DONE', _('Tamamlandı')
        REJECTED = 'REJECTED', _('Reddedildi')
        CANCELLED = 'CANCELLED', _('İptal edildi')

    PENDING = (Status.SENT, Status.REQUESTED)

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    store = models.ForeignKey('stores.Stores', on_delete=models.CASCADE, related_name='warehouse_transfers')
    number = models.PositiveIntegerField()
    source = models.ForeignKey(Warehouse, on_delete=models.CASCADE, related_name='outgoing')
    target = models.ForeignKey(Warehouse, on_delete=models.CASCADE, related_name='incoming')
    status = models.CharField(max_length=10, choices=Status.choices)
    note = models.CharField(max_length=255, blank=True, default='')
    decision_note = models.CharField(max_length=255, blank=True, default='')
    created_by = models.ForeignKey('accounts.Users', on_delete=models.SET_NULL, null=True, related_name='+')
    decided_by = models.ForeignKey('accounts.Users', on_delete=models.SET_NULL, null=True, related_name='+')
    created_on = models.DateTimeField(auto_now_add=True)
    decided_on = models.DateTimeField(null=True, blank=True)
    # Geri alma ters yönde yeni bir geçiştir; bir geçiş yalnız bir kez geri alınır
    reversal_of = models.OneToOneField('self', on_delete=models.CASCADE, null=True, blank=True, related_name='reversal')

    class Meta:
        db_table = 'KP_WarehouseTransfer'
        ordering = ['-created_on']
        constraints = [
            models.UniqueConstraint(fields=['store', 'number'], name='kp_wht_number'),
            models.CheckConstraint(condition=~Q(source=F('target')), name='kp_wht_two_places'),
        ]

    @property
    def is_pending(self):
        return self.status in self.PENDING

    @property
    def label(self):
        return f'DT-{self.number:05d}'


class WarehouseTransferItem(models.Model):
    """Ürün satırında ürün ve miktar, para satırında iki kasa ve tutar doludur."""
    transfer = models.ForeignKey(WarehouseTransfer, on_delete=models.CASCADE, related_name='items')
    product = models.ForeignKey('products.Products', on_delete=models.CASCADE, null=True, blank=True, related_name='+')
    gram = models.DecimalField(max_digits=14, decimal_places=4, default=Decimal('0'))
    pieces = models.PositiveIntegerField(default=0)
    source_account = models.ForeignKey(
        'banking.BankAccount', on_delete=models.CASCADE, null=True, blank=True, related_name='+')
    target_account = models.ForeignKey(
        'banking.BankAccount', on_delete=models.CASCADE, null=True, blank=True, related_name='+')
    currency = models.CharField(max_length=10, blank=True, default='')
    amount = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0'))
    process_no = models.CharField(max_length=15, blank=True, default='')

    class Meta:
        db_table = 'KP_WarehouseTransferItem'
        ordering = ['pk']
