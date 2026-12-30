"""Müşteri siparişleri.

Para kuralı: fiyat, toplam ve kalan siparişin para biriminde (Euro ya da Dolar) tutulur; kasa ve cari kayıtları
mağazanın ana para birimi karşılığıyla yazılır. Kapora stok ve cari oluşturmaz, yalnız kasaya girer. Stoktan
çıkış ve satış kaydı ürün teslim edildiğinde oluşur.
"""
import secrets
import uuid
from decimal import Decimal

from django.conf import settings
from django.db import models
from django.db.models import Q
from django.utils.formats import number_format
from django.utils.translation import gettext as _, gettext_lazy as _lazy

ZERO = Decimal('0')
# Ayar → milyem
KARATS = {8: 333, 9: 375, 10: 417, 14: 585, 18: 750, 20: 833, 21: 875, 22: 916, 24: 999}


def _public_token():
    return secrets.token_urlsafe(16)


def _plain(value):
    return number_format(f'{value.normalize():f}', force_grouping=True)


class CustomerOrder(models.Model):
    class Status(models.TextChoices):
        CREATED = 'CREATED', _lazy('Sipariş Alındı')
        PREPARING = 'PREPARING', _lazy('Hazırlanıyor')
        READY = 'READY', _lazy('Teslime Hazır')
        PARTIALLY_DELIVERED = 'PARTIALLY_DELIVERED', _lazy('Kısmen Teslim Edildi')
        DELIVERED = 'DELIVERED', _lazy('Teslim Edildi')
        CANCELED = 'CANCELED', _lazy('İptal Edildi')

    # Elle seçilebilen durumlar; diğerleri teslim ve iptal işlemlerinden gelir
    MANUAL_STATUSES = (Status.CREATED, Status.PREPARING, Status.READY)
    OPEN_STATUSES = (Status.CREATED, Status.PREPARING, Status.READY, Status.PARTIALLY_DELIVERED)

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    order_no = models.CharField(max_length=20)
    store = models.ForeignKey('stores.Stores', on_delete=models.CASCADE, related_name='customer_orders')
    customer = models.ForeignKey('customers.Customers', on_delete=models.CASCADE, related_name='customer_orders')
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.CREATED)

    currency = models.CharField(max_length=3, default='EUR')
    # 1 sipariş para birimi = fx_rate ana para birimi (sipariş günündeki kur)
    fx_rate = models.DecimalField(max_digits=12, decimal_places=6, default=Decimal('1'))
    total = models.DecimalField(max_digits=14, decimal_places=2, default=ZERO)
    collected = models.DecimalField(max_digits=14, decimal_places=2, default=ZERO)
    transferred = models.DecimalField(max_digits=14, decimal_places=2, default=ZERO)  # müşteri carisine aktarılan

    notes = models.TextField(blank=True, default='')
    estimated_delivery = models.DateField(null=True, blank=True)
    public_token = models.CharField(max_length=64, unique=True, default=_public_token, editable=False)
    request_key = models.CharField(max_length=64, null=True, blank=True)

    created_by = models.ForeignKey('accounts.Users', on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name='customer_orders_created')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'CustomerOrders'
        ordering = ['-created_at']
        constraints = [
            models.UniqueConstraint(fields=['store', 'order_no'], name='cust_order_store_no_uniq'),
            models.UniqueConstraint(fields=['store', 'request_key'], condition=Q(request_key__isnull=False),
                                    name='cust_order_store_reqkey_uniq'),
        ]
        indexes = [
            models.Index(fields=['store', 'status'], name='cust_order_store_status_idx'),
            models.Index(fields=['store', '-created_at'], name='cust_order_store_date_idx'),
        ]

    def __str__(self):
        return self.order_no

    @property
    def remaining(self):
        if self.status == self.Status.CANCELED:
            return ZERO
        return max(self.total - self.collected - self.transferred, ZERO)

    @property
    def refundable(self):
        """Müşteriye geri verilmesi gereken fazla tahsilat."""
        if self.status == self.Status.CANCELED:
            return max(self.collected, ZERO)
        return max(min(self.collected + self.transferred - self.total, self.collected), ZERO)

    @property
    def ledger_ref(self):
        """Kasa ve cari satırlarındaki numara. SP0001 her mağazada olabilir; ek, numarayı tekil yapar."""
        return f'{self.order_no}-{self.pk.hex[:6]}'


class CustomerOrderItem(models.Model):
    class OrderType(models.TextChoices):
        BULLION = 'BULLION', _lazy('Ziynet')
        GRAM = 'GRAM', _lazy('Gram Altın')
        BRACELET = 'BRACELET', _lazy('Bilezik')
        JEWELRY = 'JEWELRY', _lazy('Takı')
        CUSTOM = 'CUSTOM', _lazy('Özel Yapım')

    class Unit(models.TextChoices):
        PIECE = 'PIECE', _lazy('Adet')
        GRAM = 'GRAM', _lazy('Gram')

    class Status(models.TextChoices):
        WAITING_SUPPLY = 'WAITING_SUPPLY', _lazy('Tedarik Bekliyor')
        READY = 'READY', _lazy('Hazır')
        PARTIALLY_DELIVERED = 'PARTIALLY_DELIVERED', _lazy('Kısmen Teslim Edildi')
        DELIVERED = 'DELIVERED', _lazy('Teslim Edildi')
        CANCELED = 'CANCELED', _lazy('İptal Edildi')

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    order = models.ForeignKey(CustomerOrder, on_delete=models.CASCADE, related_name='items')
    position = models.PositiveSmallIntegerField(default=0)
    product = models.ForeignKey('products.Products', on_delete=models.SET_NULL, null=True, blank=True,
                                related_name='customer_order_items')
    supplier = models.ForeignKey('suppliers.Suppliers', on_delete=models.SET_NULL, null=True, blank=True,
                                 related_name='customer_order_items')
    name = models.CharField(max_length=255)
    description = models.CharField(max_length=500, blank=True, default='')
    order_type = models.CharField(max_length=10, choices=OrderType.choices, default=OrderType.JEWELRY)
    unit = models.CharField(max_length=5, choices=Unit.choices, default=Unit.PIECE)
    quantity = models.DecimalField(max_digits=10, decimal_places=3)
    gram = models.DecimalField(max_digits=10, decimal_places=3, null=True, blank=True)  # adetli üründe yaklaşık ağırlık
    karat = models.PositiveSmallIntegerField(null=True, blank=True)
    # Yalnız gramla sipariş edilen üründe: anlaşılan milyem ve gram başına işçilik (sipariş para birimi, KDV hariç)
    fineness = models.DecimalField(max_digits=6, decimal_places=2, null=True, blank=True)
    labor_per_gram = models.DecimalField(max_digits=10, decimal_places=2, default=ZERO)
    image = models.ImageField(upload_to='customer_orders/%Y/%m/', null=True, blank=True)

    unit_price = models.DecimalField(max_digits=12, decimal_places=2)  # KDV hariç
    vat_rate = models.DecimalField(max_digits=5, decimal_places=4, default=ZERO)
    vat_amount = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    ordered_total = models.DecimalField(max_digits=14, decimal_places=2)  # KDV dahil, sipariş anındaki
    total = models.DecimalField(max_digits=14, decimal_places=2)  # KDV dahil, geçerli tutar

    status = models.CharField(max_length=20, choices=Status.choices, default=Status.WAITING_SUPPLY)
    delivered_quantity = models.DecimalField(max_digits=10, decimal_places=3, default=ZERO)
    remainder_canceled = models.BooleanField(default=False)

    class Meta:
        db_table = 'CustomerOrderItems'
        ordering = ['position', 'id']
        indexes = [models.Index(fields=['order', 'status'], name='cust_order_item_status_idx')]

    def __str__(self):
        return self.name

    @property
    def quantity_text(self):
        return _plain(self.quantity)

    @property
    def unit_short(self):
        return _('gr') if self.unit == self.Unit.GRAM else self.get_unit_display()

    @property
    def delivered_text(self):
        return f'{_plain(self.delivered_quantity)} {self.unit_short}'

    @property
    def open_text(self):
        return f'{_plain(self.open_quantity)} {self.unit_short}'

    @property
    def is_open(self):
        return self.status not in (self.Status.DELIVERED, self.Status.CANCELED)

    @property
    def open_quantity(self):
        return max(self.quantity - self.delivered_quantity, ZERO) if self.is_open else ZERO

    @property
    def active_supply(self):
        """Geçerli tedarikçi kaydı."""
        return next((row for row in self.procurements.all() if row.status != 'CANCELED'), None)

    @property
    def right_has(self):
        """Müşterinin sipariş ettiği has (gram)."""
        return has_of(self.quantity, self.fineness) if self.unit == self.Unit.GRAM and self.fineness else None

    def price_for(self, quantity, extra_net=ZERO):
        """Miktarın (KDV dahil tutar, KDV) karşılığı; satış ekranıyla aynı yuvarlama."""
        cent = Decimal('0.01')
        net = (self.unit_price * quantity).quantize(cent, 'ROUND_HALF_UP') + extra_net
        vat = (net * self.vat_rate).quantize(cent, 'ROUND_HALF_UP')
        return net + vat, vat


def has_of(gram, fineness):
    return (gram * fineness / 1000).quantize(Decimal('0.001'), 'ROUND_HALF_UP')


def default_vat_rate():
    return Decimal(settings.VAT_RATE)


class CustomerOrderDelivery(models.Model):
    """Ürün teslimi. Satır silinmez; satış iptal edilirse is_reversed olur."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    item = models.ForeignKey(CustomerOrderItem, on_delete=models.CASCADE, related_name='deliveries')
    quantity = models.DecimalField(max_digits=10, decimal_places=3)
    amount = models.DecimalField(max_digits=14, decimal_places=2)  # sipariş para birimi, KDV dahil
    vat_amount = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    amount_base = models.DecimalField(max_digits=14, decimal_places=2)  # ana para birimi
    is_final = models.BooleanField(default=False)
    price_adjusted = models.BooleanField(default=False)
    fineness = models.DecimalField(max_digits=6, decimal_places=2, null=True, blank=True)  # teslim edilen milyem
    metal_has = models.DecimalField(max_digits=10, decimal_places=3, null=True, blank=True)
    # Has farkıyla hesaplaşılan son teslimde: fazla teslim artı, eksik teslim eksi (kur ve tutarlar sipariş parası)
    has_diff = models.DecimalField(max_digits=10, decimal_places=3, null=True, blank=True)
    has_rate = models.DecimalField(max_digits=12, decimal_places=4, null=True, blank=True)
    metal_diff_amount = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    labor_diff_amount = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    process = models.ForeignKey('process.Process', on_delete=models.SET_NULL, null=True, blank=True,
                                related_name='customer_order_deliveries')
    is_reversed = models.BooleanField(default=False)
    delivered_by = models.ForeignKey('accounts.Users', on_delete=models.SET_NULL, null=True, blank=True,
                                     related_name='customer_order_deliveries')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'CustomerOrderDeliveries'
        ordering = ['created_at']


class CustomerOrderProcurement(models.Model):
    """Sipariş ürününün tedarikçiden alınması.

    BOUND yalnız anlaşmayı saklar. RECEIVED olduğunda ürün stoğa girer (stok kartı varsa) ve tutar tedarikçi
    carisine borç yazılır; bu kayıtlar process üzerinden bulunur. Satır silinmez.
    """
    class Status(models.TextChoices):
        BOUND = 'BOUND', _lazy('Tedarikçiden bekleniyor')
        RECEIVED = 'RECEIVED', _lazy('Tedarikçiden teslim alındı')
        CANCELED = 'CANCELED', _lazy('İptal Edildi')

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    item = models.ForeignKey(CustomerOrderItem, on_delete=models.CASCADE, related_name='procurements')
    supplier = models.ForeignKey('suppliers.Suppliers', on_delete=models.SET_NULL, null=True,
                                 related_name='customer_order_procurements')
    product = models.ForeignKey('products.Products', on_delete=models.SET_NULL, null=True, blank=True,
                                related_name='customer_order_procurements')
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.BOUND)
    quantity = models.DecimalField(max_digits=10, decimal_places=3)
    amount = models.DecimalField(max_digits=14, decimal_places=3)  # toplam alış; birimi currency
    currency = models.CharField(max_length=3)  # HS (has gram), EUR, USD
    note = models.CharField(max_length=255, blank=True, default='')
    process = models.ForeignKey('process.Process', on_delete=models.SET_NULL, null=True, blank=True,
                                related_name='customer_order_procurements')
    created_by = models.ForeignKey('accounts.Users', on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name='customer_order_procurements')
    created_at = models.DateTimeField(auto_now_add=True)
    received_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = 'CustomerOrderProcurements'
        ordering = ['-created_at']
        constraints = [
            models.UniqueConstraint(fields=['item'], condition=~Q(status='CANCELED'), name='cust_order_proc_active_uniq'),
        ]


class CustomerOrderPayment(models.Model):
    """Siparişin para hareketleri. Satır değişmez; düzeltme parent'lı karşı satırla yapılır."""
    class Kind(models.TextChoices):
        COLLECTION = 'COLLECTION', _lazy('Tahsilat')
        REFUND = 'REFUND', _lazy('İade')
        LEDGER = 'LEDGER', _lazy('Cariye Aktarım')
        LEDGER_REVERSAL = 'LEDGER_REVERSAL', _lazy('Cari Aktarım İptali')

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    order = models.ForeignKey(CustomerOrder, on_delete=models.CASCADE, related_name='payments')
    kind = models.CharField(max_length=15, choices=Kind.choices)
    payment_type = models.CharField(max_length=20, blank=True, default='')
    amount = models.DecimalField(max_digits=14, decimal_places=2)  # kasanın para birimi
    currency = models.CharField(max_length=3)
    amount_order = models.DecimalField(max_digits=14, decimal_places=2)
    amount_base = models.DecimalField(max_digits=14, decimal_places=2)
    exchange_rate = models.DecimalField(max_digits=12, decimal_places=6, null=True, blank=True)
    cashbox = models.ForeignKey('banking.BankAccount', on_delete=models.SET_NULL, null=True, blank=True,
                                related_name='customer_order_payments')
    cashbox_entry = models.ForeignKey('banking.CashboxLedger', on_delete=models.SET_NULL, null=True, blank=True,
                                      related_name='customer_order_payments')
    ledger_entry = models.ForeignKey('customers.CustomerLedger', on_delete=models.SET_NULL, null=True, blank=True,
                                     related_name='customer_order_payments')
    parent = models.OneToOneField('self', on_delete=models.CASCADE, null=True, blank=True, related_name='counter')
    is_deposit = models.BooleanField(default=False)
    created_by = models.ForeignKey('accounts.Users', on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name='customer_order_payments')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'CustomerOrderPayments'
        ordering = ['created_at']


class CustomerOrderEvent(models.Model):
    """Sipariş geçmişi; aynı isteğin iki kez işlenmesini request_key engeller."""
    class Action(models.TextChoices):
        CREATED = 'CREATED', _lazy('Sipariş alındı')
        UPDATED = 'UPDATED', _lazy('Sipariş güncellendi')
        STATUS = 'STATUS', _lazy('Durum değişti')
        ITEM_STATUS = 'ITEM_STATUS', _lazy('Ürün tedarik durumu değişti')
        COLLECTED = 'COLLECTED', _lazy('Tahsilat alındı')
        REFUNDED = 'REFUNDED', _lazy('Müşteriye iade yapıldı')
        PAYMENT_REVERSED = 'PAYMENT_REVERSED', _lazy('Tahsilat iptal edildi')
        LEDGER = 'LEDGER', _lazy('Kalan tutar cariye aktarıldı')
        DELIVERED = 'DELIVERED', _lazy('Teslim edildi')
        DELIVERY_REVERSED = 'DELIVERY_REVERSED', _lazy('Teslim geri alındı')
        ITEM_CANCELED = 'ITEM_CANCELED', _lazy('Ürün iptal edildi')
        CANCELED = 'CANCELED', _lazy('Sipariş iptal edildi')
        SUPPLY_BOUND = 'SUPPLY_BOUND', _lazy('Tedarikçiye bağlandı')
        SUPPLY_RECEIVED = 'SUPPLY_RECEIVED', _lazy('Tedarikçiden teslim alındı')
        SUPPLY_CANCELED = 'SUPPLY_CANCELED', _lazy('Tedarikçi kaydı iptal edildi')

    id = models.BigAutoField(primary_key=True)
    order = models.ForeignKey(CustomerOrder, on_delete=models.CASCADE, related_name='events')
    action = models.CharField(max_length=20, choices=Action.choices)
    status = models.CharField(max_length=20, choices=CustomerOrder.Status.choices, blank=True, default='')
    detail = models.CharField(max_length=500, blank=True, default='')
    request_key = models.CharField(max_length=64, null=True, blank=True)
    user = models.ForeignKey('accounts.Users', on_delete=models.SET_NULL, null=True, blank=True,
                             related_name='customer_order_events')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'CustomerOrderEvents'
        ordering = ['-id']
        constraints = [
            models.UniqueConstraint(fields=['order', 'request_key'], condition=Q(request_key__isnull=False),
                                    name='cust_order_event_reqkey_uniq'),
        ]
