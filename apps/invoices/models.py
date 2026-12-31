"""Almanya faturaları (Rechnung).

Kurallar UStG'den gelir: zorunlu içerik §14 (4), fark vergilendirmesi §25a, yatırım altını §25c,
alıcının vergi sorumluluğu §13b, küçük işletme §19. Kesilmiş fatura değiştirilmez ve silinmez;
hata iptal faturası (Stornorechnung), kalemlerin bir kısmının iadesi iade faturası (Rechnungskorrektur) ile düzeltilir.
"""
import uuid
from collections import OrderedDict
from decimal import ROUND_HALF_UP, Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy as _lazy

CENT = Decimal('0.01')


def money(value):
    # + 0: iptal faturasında -0.00 oluşmasını önler (EN 16931 BR-E-09 reddeder)
    return Decimal(value).quantize(CENT, rounding=ROUND_HALF_UP) + 0


class TaxTreatment(models.TextChoices):
    STANDARD = 'STANDARD', _lazy('Normal KDV (%19)')
    MARGIN = 'MARGIN', _lazy('Fark vergilendirmesi (§25a, ikinci el)')
    INVESTMENT_GOLD = 'INVESTMENT_GOLD', _lazy('Yatırım altını (§25c, KDV yok)')
    REVERSE_CHARGE = 'REVERSE_CHARGE', _lazy('KDV alıcıda (§13b, işlenmemiş altın)')
    SMALL_BUSINESS = 'SMALL_BUSINESS', _lazy('Küçük işletme (§19, KDV yok)')


# Faturada yazması gereken metinler: belge dili Almancadır, çevrilmez.
TAX_NOTES = {
    TaxTreatment.MARGIN: 'Gebrauchtgegenstände/Sonderregelung (Differenzbesteuerung nach § 25a UStG)',
    TaxTreatment.INVESTMENT_GOLD: 'Steuerfreie Lieferung von Anlagegold nach § 25c UStG',
    TaxTreatment.REVERSE_CHARGE: 'Steuerschuldnerschaft des Leistungsempfängers (§ 13b UStG)',
    TaxTreatment.SMALL_BUSINESS: 'Steuerbefreiung für Kleinunternehmer nach § 19 UStG',
}
# EN 16931 KDV kategorisi (BT-118 / BT-151)
TAX_CATEGORIES = {TaxTreatment.STANDARD: 'S', TaxTreatment.REVERSE_CHARGE: 'AE'}


class InvoiceSettings(models.Model):
    """Mağazanın faturada görünen bilgileri."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    store = models.OneToOneField('stores.Stores', on_delete=models.CASCADE, related_name='invoice_settings')
    legal_name = models.CharField(_lazy('Firma unvanı'), max_length=255, blank=True)
    street = models.CharField(_lazy('Sokak ve numara'), max_length=255, blank=True)
    postal_code = models.CharField(_lazy('Posta kodu'), max_length=10, blank=True)
    city = models.CharField(_lazy('Şehir'), max_length=100, blank=True)
    tax_number = models.CharField(_lazy('Vergi numarası (Steuernummer)'), max_length=30, blank=True)
    vat_id = models.CharField(_lazy('KDV numarası (USt-IdNr.)'), max_length=20, blank=True)
    register_info = models.CharField(
        _lazy('Sicil ve yetkili bilgisi'), max_length=255, blank=True,
        help_text=_lazy('Faturanın altına yazılır. Örnek: HRB 12345, Amtsgericht Köln, Geschäftsführer: …'))
    contact_name = models.CharField(_lazy('İletişim kişisi'), max_length=100, blank=True)
    phone = models.CharField(_lazy('Telefon'), max_length=30, blank=True)
    email = models.EmailField(_lazy('E-posta'), blank=True)
    bank_name = models.CharField(_lazy('Banka'), max_length=100, blank=True)
    iban = models.CharField('IBAN', max_length=34, blank=True)
    bic = models.CharField('BIC', max_length=11, blank=True)
    small_business = models.BooleanField(
        _lazy('Küçük işletme (§19 UStG): faturada KDV gösterilmez'), default=False)
    number_prefix = models.CharField(_lazy('Fatura numarası ön eki'), max_length=10, default='RE')
    first_number = models.PositiveIntegerField(
        _lazy('Yılın ilk numarası'), default=1,
        help_text=_lazy(
            'Başka programdan geçiyorsanız kaldığınız numaranın bir fazlası. Yalnız yılın ilk faturasında kullanılır.'))
    payment_days = models.PositiveSmallIntegerField(_lazy('Ödeme süresi (gün)'), default=14)

    # Görünüm: yalnız bundan sonra kesilecek faturaları etkiler, kesilmişlerin PDF'i saklıdır
    class LogoSide(models.TextChoices):
        LEFT = 'LEFT', _lazy('Solda')
        RIGHT = 'RIGHT', _lazy('Sağda')

    logo = models.BinaryField(null=True, blank=True)  # saydamsız PNG; yedeğe satırla birlikte girer
    logo_side = models.CharField(_lazy('Logonun yeri'), max_length=5, choices=LogoSide.choices, default=LogoSide.LEFT)
    show_name = models.BooleanField(_lazy('Logonun yanında firma unvanını da yaz'), default=True)
    accent_color = models.CharField(_lazy('Vurgu rengi'), max_length=7, default='#333333')
    intro_text = models.TextField(_lazy('Üst yazı'), max_length=1000, blank=True,
                                  help_text=_lazy('Ürün tablosundan önce yazılır.'))
    closing_text = models.TextField(_lazy('Alt yazı'), max_length=1000, blank=True,
                                    help_text=_lazy('Ödeme bilgisinden sonra yazılır. Örnek: Vielen Dank für Ihren Einkauf.'))

    class Meta:
        db_table = 'InvoiceSettings'

    def seller_snapshot(self):
        fields = ('legal_name', 'street', 'postal_code', 'city', 'tax_number', 'vat_id', 'register_info',
                  'contact_name', 'phone', 'email', 'bank_name', 'iban', 'bic')
        return {name: getattr(self, name) for name in fields}


class InvoiceCounter(models.Model):
    """Mağaza ve yıl başına son verilen numara; satır kilidiyle artar, böylece numara atlamaz."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    store = models.ForeignKey('stores.Stores', on_delete=models.CASCADE, related_name='invoice_counters')
    year = models.PositiveSmallIntegerField()
    last_number = models.PositiveIntegerField(default=0)

    class Meta:
        db_table = 'InvoiceCounter'
        constraints = [models.UniqueConstraint(fields=['store', 'year'], name='invoice_counter_store_year')]


class Invoice(models.Model):
    class Kind(models.TextChoices):
        INVOICE = 'INVOICE', _lazy('Fatura')
        CANCELLATION = 'CANCELLATION', _lazy('İptal faturası')
        CORRECTION = 'CORRECTION', _lazy('İade faturası')

    class Status(models.TextChoices):
        DRAFT = 'DRAFT', _lazy('Taslak')
        ISSUED = 'ISSUED', _lazy('Kesildi')
        CANCELLED = 'CANCELLED', _lazy('İptal edildi')

    class PaymentMethod(models.TextChoices):
        CASH = 'CASH', _lazy('Nakit')
        CARD = 'CARD', _lazy('Kart')
        TRANSFER = 'TRANSFER', _lazy('Havale')

    # Kesildikten sonra yalnız bunlar değişebilir
    MUTABLE_AFTER_ISSUE = {'status', 'customer', 'supplier', 'created_by'}

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    store = models.ForeignKey('stores.Stores', on_delete=models.CASCADE, related_name='invoices')
    kind = models.CharField(max_length=15, choices=Kind.choices, default=Kind.INVOICE)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.DRAFT)
    number = models.CharField(max_length=40, null=True, blank=True)
    original = models.OneToOneField('self', on_delete=models.RESTRICT, null=True, blank=True,
                                    related_name='cancellation')
    # İade faturasının düzelttiği fatura; bir faturanın birden çok iadesi olabilir
    corrects = models.ForeignKey('self', on_delete=models.RESTRICT, null=True, blank=True, related_name='corrections')
    process_no = models.CharField(max_length=20, blank=True)

    issue_date = models.DateField(null=True, blank=True)
    delivery_date = models.DateField(null=True, blank=True)
    due_date = models.DateField(null=True, blank=True)

    customer = models.ForeignKey('customers.Customers', on_delete=models.SET_NULL, null=True, blank=True)
    supplier = models.ForeignKey('suppliers.Suppliers', on_delete=models.SET_NULL, null=True, blank=True)
    buyer_is_business = models.BooleanField(default=False)
    buyer_name = models.CharField(max_length=255, blank=True)
    buyer_street = models.CharField(max_length=255, blank=True)
    buyer_postal_code = models.CharField(max_length=10, blank=True)
    buyer_city = models.CharField(max_length=100, blank=True)
    buyer_country = models.CharField(max_length=2, default='DE')
    buyer_vat_id = models.CharField(max_length=20, blank=True)
    buyer_email = models.EmailField(blank=True)
    buyer_reference = models.CharField(max_length=100, blank=True)

    seller = models.JSONField(default=dict, blank=True)
    note = models.TextField(blank=True)
    prices_include_vat = models.BooleanField(default=True)
    payment_method = models.CharField(max_length=10, choices=PaymentMethod.choices, default=PaymentMethod.CASH)
    paid_amount = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))

    total_net = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    total_vat = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    rounding = models.DecimalField(max_digits=6, decimal_places=2, default=Decimal('0.00'))
    total = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))

    # Kesim anında üretilir ve bir daha yazılmaz
    xml = models.TextField(blank=True)
    pdf = models.BinaryField(null=True, blank=True)

    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name='+')
    created_at = models.DateTimeField(default=timezone.now)
    issued_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = 'Invoice'
        indexes = [models.Index(fields=['store', '-created_at'], name='invoice_store_created_idx')]
        constraints = [
            models.UniqueConstraint(fields=['store', 'number'], name='invoice_store_number'),
            # Bir satışın aynı anda tek geçerli faturası (ya da taslağı) olur
            models.UniqueConstraint(
                fields=['store', 'process_no'], name='invoice_one_active_per_sale',
                condition=Q(kind='INVOICE', status__in=['DRAFT', 'ISSUED']) & ~Q(process_no='')),
        ]

    def __str__(self):
        return self.number or 'Entwurf'

    @property
    def is_draft(self):
        return self.status == self.Status.DRAFT

    @property
    def reference(self):
        """Bu belgenin atıf yaptığı fatura."""
        return self.original or self.corrects

    @property
    def open_amount(self):
        amount = self.total - self.paid_amount
        if self.kind == self.Kind.INVOICE and self.status == self.Status.ISSUED and self.number:
            returned = sum((c.total for c in self.corrections.all()), Decimal('0'))
            if returned:  # iade edilen kısım artık istenmez; fazla ödenen alacak sayılmaz
                return max(amount + returned, Decimal('0.00'))
        return amount

    def save(self, *args, **kwargs):
        if not self._state.adding:
            stored = Invoice.objects.filter(pk=self.pk).first()
            if stored and not stored.is_draft:
                changed = {f.name for f in self._meta.concrete_fields
                           if f.name != 'pdf' and getattr(self, f.attname) != getattr(stored, f.attname)}
                if changed - self.MUTABLE_AFTER_ISSUE:
                    raise ValidationError(_('Kesilmiş fatura değiştirilemez.'))
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        if not self.is_draft:
            raise ValidationError(_('Kesilmiş fatura silinemez, yalnız iptal edilebilir.'))
        return super().delete(*args, **kwargs)

    def tax_breakdown(self):
        """KDV dökümü: her kategori ve oran için bir satır (EN 16931 BG-23)."""
        groups = OrderedDict()
        for line in self.lines.all():
            group = groups.setdefault((line.category, line.vat_rate), {
                'category': line.category, 'rate': line.vat_rate, 'net': Decimal('0'), 'treatments': []})
            group['net'] += line.net
            if line.tax_treatment not in group['treatments']:
                group['treatments'].append(line.tax_treatment)
        for group in groups.values():
            group['vat'] = money(group['net'] * group['rate'] / 100)
            group['notes'] = [TAX_NOTES[t] for t in group['treatments'] if t in TAX_NOTES]
        return list(groups.values())

    def recalculate(self):
        lines = list(self.lines.all())
        breakdown = self.tax_breakdown()
        self.total_net = sum((g['net'] for g in breakdown), Decimal('0'))
        self.total_vat = sum((g['vat'] for g in breakdown), Decimal('0'))
        self.rounding = Decimal('0.00')
        if self.prices_include_vat:
            # Müşterinin ödediği tutar esastır; netten geri hesaplamanın kuruş farkı ayrı gösterilir
            self.rounding = sum((l.amount for l in lines), Decimal('0')) - self.total_net - self.total_vat
        self.total = self.total_net + self.total_vat + self.rounding


class InvoiceLine(models.Model):
    class Unit(models.TextChoices):
        PIECE = 'C62', _lazy('Adet')
        GRAM = 'GRM', _lazy('Gram')

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, related_name='lines')
    position = models.PositiveSmallIntegerField()
    process = models.ForeignKey('process.Process', on_delete=models.SET_NULL, null=True, blank=True,
                                related_name='+')
    from_sale = models.BooleanField(default=False)
    sale_vat = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    description = models.CharField(max_length=255)
    quantity = models.DecimalField(max_digits=12, decimal_places=3)
    unit = models.CharField(max_length=3, choices=Unit.choices, default=Unit.PIECE)
    unit_price = models.DecimalField(max_digits=15, decimal_places=4)
    # Girilen fiyat tabanında satır tutarı; satıştan gelen satırda müşterinin ödediği tutar
    amount = models.DecimalField(max_digits=15, decimal_places=2)
    tax_treatment = models.CharField(max_length=20, choices=TaxTreatment.choices, default=TaxTreatment.STANDARD)
    vat_rate = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('0.00'))
    net = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))

    class Meta:
        db_table = 'InvoiceLine'
        ordering = ['position']

    @property
    def category(self):
        return TAX_CATEGORIES.get(self.tax_treatment, 'E')

    @property
    def tax_note(self):
        return TAX_NOTES.get(self.tax_treatment, '')

    @property
    def net_unit_price(self):
        return (abs(self.net) / abs(self.quantity)).quantize(Decimal('0.0001'), rounding=ROUND_HALF_UP)

    def calculate(self):
        if not self.from_sale:
            self.amount = money(self.quantity * self.unit_price)
        self.vat_rate, self.net = Decimal('0.00'), self.amount
        if self.tax_treatment == TaxTreatment.STANDARD:
            self.vat_rate = (settings.VAT_RATE * 100).quantize(CENT)
            if self.invoice.prices_include_vat:
                self.net = money(self.amount / (1 + settings.VAT_RATE))

    def save(self, *args, **kwargs):
        if not self.invoice.is_draft:
            raise ValidationError(_('Kesilmiş fatura değiştirilemez.'))
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        if not self.invoice.is_draft:
            raise ValidationError(_('Kesilmiş fatura değiştirilemez.'))
        return super().delete(*args, **kwargs)
