from django.db import models
from django.utils import timezone
import uuid

from apps.accounts.models import *
from apps.crm.packages.models import Packages, SaaSModule
from django.utils.translation import gettext_lazy as _lazy

# Not: Decimal ve Validators importlarına artık bu dosyada ihtiyaç kalmadı
# çünkü price_margin_percent alanını settings uygulamasına taşıdık.

class Company(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    title = models.CharField(max_length=255, null=True, blank=True, verbose_name=_lazy('Ticari Unvan / Ad Soyad'))

    email = models.CharField(max_length=150, blank=True, null=True)
    phone = models.CharField(max_length=30, blank=True, null=True)
    address = models.TextField(verbose_name=_lazy('Adres'), null=True, blank=True)
    city = models.CharField(max_length=100, null=True, blank=True, verbose_name=_lazy('İl'))
    district = models.CharField(max_length=100, null=True, blank=True, verbose_name=_lazy('İlçe'))
    postal_code = models.CharField(max_length=10, null=True, blank=True, verbose_name=_lazy('Posta Kodu'))
    country = models.CharField(max_length=50, default='Türkiye')

    tax_office = models.CharField(max_length=100, null=True, blank=True, verbose_name=_lazy('Vergi Dairesi'))
    tax_office_code = models.CharField(max_length=10, null=True, blank=True, verbose_name=_lazy('Vergi Dairesi Kodu'))
    tax_number = models.CharField(max_length=45, null=True, blank=True, unique=True, verbose_name=_lazy('VKN / TCKN'))
    mersis_no = models.CharField(max_length=20, null=True, blank=True, verbose_name=_lazy('MERSİS No'))
    trade_registry_no = models.CharField(max_length=30, null=True, blank=True, verbose_name=_lazy('Ticaret Sicil No'))

    iban = models.CharField(max_length=34, null=True, blank=True, verbose_name='IBAN')
    e_invoice_type = models.CharField(
        max_length=10,
        choices=[('TEMEL', 'Temel Fatura'), ('TICARI', 'Ticari Fatura')],
        default='TEMEL',
        verbose_name=_lazy('E-Fatura Senaryo Tipi')
    )

    avatar = models.ImageField(upload_to='Companies/', null=True, blank=True)
    description = models.TextField(null=True, blank=True)

    is_active = models.BooleanField(default=True)
    is_deleted = models.BooleanField(default=False)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'Companies'
        indexes = [
            models.Index(fields=['is_active']),
            models.Index(fields=['tax_number']),
            models.Index(fields=['tax_office_code']),
        ]

    def __str__(self):
        return self.title or "Firma"


class Stores(models.Model):
    # ------------------------------------------------------------------
    # FAZ 19 — Mağaza Yaşam Döngüsü (Hızlı Onboarding / Fast-Track)
    #   Mevcut is_active boolean'ı KORUNUR; status alanı onun üstüne
    #   anlamsal bir katman ekler. İki alan birlikte okunur.
    #
    #   DEMO            → Hızlı Kayıt ile açılmış, süreli demo mağaza
    #   PENDING_PAYMENT → Teklif onaylandı, ödeme/sözleşme bekleniyor
    #   ACTIVE          → Gerçek müşteri, aktif abonelik
    #   EXPIRED         → Demo süresi doldu veya abonelik bitti
    #   SUSPENDED       → Konasoft tarafından manuel askıya alındı
    # ------------------------------------------------------------------
    STATUS_CHOICES = [
        ('DEMO',            _lazy('Demo')),
        ('PENDING_PAYMENT', _lazy('Ödeme Bekleniyor')),
        ('ACTIVE',          _lazy('Aktif')),
        ('EXPIRED',         _lazy('Süresi Doldu')),
        ('SUSPENDED',       _lazy('Askıya Alındı')),
    ]

    ONBOARDING_SOURCE_CHOICES = [
        ('corporate',  _lazy('Kurumsal (Teklif)')),
        ('fast_track', _lazy('Hızlı Kayıt (Demo)')),
        ('manual',     _lazy('Manuel (Admin)')),
    ]

    # ------------------------------------------------------------------
    # FAZ 45 — Çoklu Şube (Multi-Branch) Hiyerarşi Alanları
    #   Mevcut tek-şube davranışı KORUNUR: var olan tüm satırlar
    #   branch_type='MAIN', parent_store=NULL olarak başlar.
    #   Bu alanlar yalnızca FAZ 46+ aktivasyonunda anlam kazanır.
    #
    #   MAIN   → Ana merkez şubesi (parent_store=NULL)
    #   BRANCH → Fiziksel alt şube
    #   MOBILE → Plasiyer / çantacı / mobil şube
    # ------------------------------------------------------------------
    BRANCH_TYPE_CHOICES = [
        ('MAIN',   _lazy('Ana Merkez')),
        ('BRANCH', _lazy('Şube')),
        ('MOBILE', _lazy('Mobil / Plasiyer')),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    store_id = models.CharField(max_length=25, unique=True, editable=False, blank=True, null=True,
                                verbose_name=_lazy('Mağaza Kimlik No'))
    masak_public_token = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    company = models.ForeignKey(Company, on_delete=models.CASCADE, related_name='stores', null=True, blank=True)
    package = models.ForeignKey(Packages, on_delete=models.SET_NULL, null=True, blank=True)

    # İletişim Doğrulama Durumları (Statü olduğu için burada kalabilir)
    is_email_verified = models.BooleanField(default=False)
    is_phone_verified = models.BooleanField(default=False)

    # --- SİLİNEN ALANLAR (Settings Uygulamasına Taşındı) ---
    # use_average_labor -> apps/settings/models.py
    # apply_masak_rules -> apps/settings/models.py
    # price_margin_percent -> apps/settings/models.py
    # -------------------------------------------------------

    email = models.CharField(max_length=150, blank=True, null=True)
    phone = models.CharField(max_length=30, blank=True, null=True)
    address = models.TextField(verbose_name=_lazy('Adres'), null=True, blank=True)
    city = models.CharField(max_length=100, null=True, blank=True, verbose_name=_lazy('İl'))
    district = models.CharField(max_length=100, null=True, blank=True, verbose_name=_lazy('İlçe'))
    postal_code = models.CharField(max_length=10, null=True, blank=True, verbose_name=_lazy('Posta Kodu'))
    country = models.CharField(max_length=50, default='Türkiye')

    title = models.CharField(max_length=255, null=True, blank=True, verbose_name=_lazy('Mağaza Adı / Ekran Adı'))
    barcode_title = models.CharField(max_length=255, null=True, blank=True, verbose_name=_lazy('Barkod Adı'))

    avatar = models.ImageField(default='default/store.png', upload_to='Stores/', null=True, blank=True)
    description = models.TextField(null=True, blank=True)

    subscription_start = models.DateField(null=True, blank=True)

    is_active = models.BooleanField(default=True)
    is_deleted = models.BooleanField(default=False)

    # --- FAZ 19: Mağaza Yaşam Döngüsü Alanları ---
    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default='ACTIVE',
        db_index=True,
        verbose_name=_lazy('Mağaza Statüsü'),
        help_text=_lazy('Mağazanın yaşam döngüsündeki güncel durumu. is_active boolean\'ı ile birlikte okunur.')
    )
    demo_expires_at = models.DateTimeField(
        null=True, blank=True,
        verbose_name=_lazy('Demo Bitiş Zamanı'),
        help_text=_lazy('Yalnızca status=DEMO için doludur. Süre dolduğunda otomatik EXPIRED olur.')
    )
    demo_converted_at = models.DateTimeField(
        null=True, blank=True,
        verbose_name=_lazy('Demo→Aktif Dönüşüm Zamanı'),
        help_text=_lazy('Demo mağazanın ücretli pakete geçtiği an damgalanır.')
    )
    onboarding_source = models.CharField(
        max_length=20,
        choices=ONBOARDING_SOURCE_CHOICES,
        default='manual',
        verbose_name=_lazy('Kayıt Kaynağı'),
        help_text=_lazy('Bu mağaza hangi akışla sisteme dahil oldu?')
    )

    # ------------------------------------------------------------------
    # FAZ 45 — Multi-Branch Altyapısı (DORMANT — sadece şema, davranış yok)
    #   Bu alanlar henüz hiçbir view/sorgu/akış tarafından kullanılmaz.
    #   Aktivasyon FAZ 46+ kapsamındadır. Mevcut tüm satırlar otomatik
    #   olarak branch_type='MAIN', parent_store=NULL alır (tek-şube
    #   davranışı korunur).
    # ------------------------------------------------------------------
    parent_store = models.ForeignKey(
        'self',
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='child_branches',
        verbose_name=_lazy('Ana Şube (Merkez)'),
        help_text=_lazy('Bu kayıt bir alt şube ise bağlı olduğu ana merkez. MAIN tipindeki şubelerde NULL kalır.')
    )
    branch_type = models.CharField(
        max_length=10,
        choices=BRANCH_TYPE_CHOICES,
        default='MAIN',
        db_index=True,
        verbose_name=_lazy('Şube Tipi'),
        help_text=_lazy('Şubenin sistemsel rolü. MAIN: ana merkez, BRANCH: fiziksel şube, MOBILE: plasiyer/çantacı.')
    )
    branch_code = models.CharField(
        max_length=20,
        null=True, blank=True,
        unique=True,
        verbose_name=_lazy('Şube Kısa Kodu'),
        help_text=_lazy('İnsan-okunabilir benzersiz kod (örn: MRK, ŞB1, PLY1). Transfer fişlerinde gösterilir.')
    )
    is_branch_active = models.BooleanField(
        default=True,
        db_index=True,
        verbose_name=_lazy('Şube Operasyonel mi?'),
        help_text=_lazy('Geçici kapatma için kullanılır. Kapalı şubeye transfer başlatılamaz. is_active ile birlikte okunur.')
    )
    allows_inbound_transfer = models.BooleanField(
        default=True,
        verbose_name=_lazy('Gelen Transferi Kabul Eder'),
        help_text=_lazy('Bu şubeye başka şubelerden transfer gönderilebilir mi? Bazı plasiyer şubeler sadece çıkış-yönlü çalışabilir.')
    )
    transfer_auto_approve = models.BooleanField(
        default=False,
        verbose_name=_lazy('Transferi Otomatik Onayla'),
        help_text=_lazy('Tek kişi çalışan küçük şubelerde gelen transferi otomatik kabul eder. Varsayılan kapalıdır; insan onayı zorunludur.')
    )

    class Meta:
        db_table = 'Stores'
        indexes = [
            models.Index(fields=['company', 'is_active']),
            models.Index(fields=['status']),
            models.Index(fields=['status', 'demo_expires_at']),
            # FAZ 45 — şube hiyerarşi sorguları
            models.Index(fields=['parent_store', 'branch_type'], name='stores_parent_type_idx'),
            models.Index(fields=['branch_type', 'is_branch_active'], name='stores_btype_active_idx'),
        ]

    def __str__(self):
        return self.title or self.store_id or "Mağaza"

    # ------------------------------------------------------------------
    # FAZ 19 — Yardımcı Property'ler
    # ------------------------------------------------------------------
    @property
    def is_demo(self) -> bool:
        """Mağaza demo modunda mı?"""
        return self.status == 'DEMO'

    @property
    def demo_days_remaining(self):
        """Demo bitişine kalan gün sayısı (negatifse süre dolmuş)."""
        if not self.demo_expires_at:
            return None
        delta = self.demo_expires_at - timezone.now()
        return delta.days

    @property
    def is_demo_expired(self) -> bool:
        """Demo süresi dolmuş mu? (Cron henüz EXPIRED'e çevirmemiş olabilir.)"""
        if self.status != 'DEMO' or not self.demo_expires_at:
            return False
        return self.demo_expires_at < timezone.now()


class StoreModule(models.Model):
    """
    Store ↔ SaaSModule köprü tablosu.

    Bir mağazaya paket dışı ek modüller atanabilir. Mağazanın efektif
    yetki havuzu şu şekilde hesaplanır:

        Efektif Yetkiler = Paket Yetkileri (PackagePermissionMatrix)
                           ∪ Store Modül Yetkileri (StoreModule → permission'lar)

    Bu model Faz 12.3 kapsamında oluşturulmuştur.

    Kullanım örneği:
        - Mağaza "Silver" paketindedir ama ek olarak "Perakende" modülünü
          satın almıştır → StoreModule(store=mağaza, module=perakende)
        - get_store_effective_permission_ids(store) çağrıldığında hem paketin
          hem de ek modüllerin yetkileri birleşik döner.
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    store = models.ForeignKey(
        Stores, on_delete=models.CASCADE, related_name='store_modules',
        verbose_name=_lazy("Mağaza")
    )
    module = models.ForeignKey(
        SaaSModule, on_delete=models.CASCADE, related_name='in_stores',
        verbose_name=_lazy("Modül")
    )
    activated_at = models.DateTimeField(auto_now_add=True, verbose_name=_lazy("Aktivasyon Tarihi"))
    note = models.CharField(max_length=200, blank=True, verbose_name=_lazy("Not"),
                            help_text=_lazy("Ek modül atamasına dair açıklama."))

    class Meta:
        db_table = 'StoreModules'
        unique_together = ('store', 'module')
        verbose_name = _lazy('Mağaza Modülü')
        verbose_name_plural = _lazy('Mağaza Modülleri')

    def __str__(self):
        store_label = self.store.title or self.store.store_id or str(self.store.id)
        return f"{store_label} → {self.module.name}"


# Fiyat Cache (Değişmedi)
from decimal import Decimal  # Sadece burası için gerekiyorsa tekrar eklenebilir veya yukarıda tutulabilir
class StorePriceCache(models.Model):
    store = models.OneToOneField('Stores', on_delete=models.CASCADE, related_name='price_cache')
    has_buy_eur = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('0.00'))
    has_sale_eur = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('0.00'))
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'StorePriceCache'


# ─────────────────────────────────────────────────────────────────────────────
#  DEMO MAĞAZA ERİŞİM BİLGİSİ
#  Demo mağaza açılırken üretilen tek personel kullanıcısının giriş bilgisi.
#  Users.password her zaman hash'lidir; buradaki kopya yalnız demo mağazalar
#  içindir ve SECRET_KEY'den türetilen Fernet anahtarıyla ŞİFRELİ tutulur, böylece
#  platform yöneticisi bilgileri tekrar paylaşabilir. Gerçek mağazalarda kullanılmaz.
# ─────────────────────────────────────────────────────────────────────────────
class DemoStoreAccess(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    store = models.OneToOneField(
        Stores, on_delete=models.CASCADE, related_name='demo_access',
        verbose_name=_lazy('Demo Mağaza'),
    )
    user = models.ForeignKey(
        'accounts.Users', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='demo_access_records', verbose_name=_lazy('Demo Personeli'),
    )
    username = models.CharField(_lazy('Kullanıcı Adı'), max_length=150, blank=True, default='')
    password_enc = models.TextField(_lazy('Şifreli Parola'), blank=True, default='')
    email_sent = models.BooleanField(_lazy('E-posta Gönderildi'), default=False)
    email_sent_at = models.DateTimeField(_lazy('E-posta Zamanı'), null=True, blank=True)
    email_error = models.CharField(_lazy('E-posta Hatası'), max_length=255, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'DemoStoreAccess'
        verbose_name = _lazy('Demo Mağaza Erişimi')
        verbose_name_plural = _lazy('Demo Mağaza Erişimleri')

    def __str__(self):
        return f"{self.store_id} — {self.username or '-'}"

    @staticmethod
    def _fernet():
        import base64
        import hashlib
        from cryptography.fernet import Fernet
        from django.conf import settings as _s
        secret = getattr(_s, 'SECRET_KEY', '') or ''
        if not secret:
            raise ValueError('SECRET_KEY tanımlı değil.')
        key = base64.urlsafe_b64encode(hashlib.sha256(('demo-access:' + secret).encode()).digest())
        return Fernet(key)

    @property
    def password(self) -> str:
        """Çözülmüş parola; çözülemezse boş döner."""
        if not self.password_enc:
            return ''
        try:
            return self._fernet().decrypt(self.password_enc.encode()).decode()
        except Exception:
            return ''

    @password.setter
    def password(self, raw: str):
        self.password_enc = self._fernet().encrypt(raw.encode()).decode() if raw else ''


# ─────────────────────────────────────────────────────────────────────────────
#  DEMO SÜRE KAYDI — demo bitiş tarihini değiştiren her işlem bir satır bırakır.
#  Yalnız eklenir; güncellenmez, silinmez.
# ─────────────────────────────────────────────────────────────────────────────
class DemoStoreExtension(models.Model):
    ACTION_EXTEND = 'EXTEND'
    ACTION_REACTIVATE = 'REACTIVATE'
    ACTION_CHOICES = [
        (ACTION_EXTEND, _lazy('Süre Uzatma')),
        (ACTION_REACTIVATE, _lazy('Yeniden Açma')),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    store = models.ForeignKey(
        Stores, on_delete=models.CASCADE, related_name='demo_extensions',
        verbose_name=_lazy('Demo Mağaza'),
    )
    action = models.CharField(max_length=12, choices=ACTION_CHOICES, default=ACTION_EXTEND)
    days = models.PositiveIntegerField(_lazy('Eklenen Gün'))
    old_expires_at = models.DateTimeField(_lazy('Eski Bitiş'), null=True, blank=True)
    new_expires_at = models.DateTimeField(_lazy('Yeni Bitiş'))
    old_status = models.CharField(max_length=20, blank=True, default='')
    new_status = models.CharField(max_length=20, blank=True, default='')
    performed_by = models.ForeignKey(
        'accounts.Users', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='demo_extensions_performed', verbose_name=_lazy('İşlemi Yapan'),
    )
    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        db_table = 'DemoStoreExtension'
        verbose_name = _lazy('Demo Süre Kaydı')
        verbose_name_plural = _lazy('Demo Süre Kayıtları')
        ordering = ['-created_at']
