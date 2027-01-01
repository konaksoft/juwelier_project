import uuid
from django.contrib.auth.models import AbstractUser
from django.db import models
from django.utils import timezone

from apps.definitions.locations.models import *
from apps.roles.models import *
from apps.stores.models import *
from apps.stores.models import Stores
from django.utils.translation import gettext_lazy as _lazy


class Users(AbstractUser):
    personal_type = models.CharField(max_length=120, blank=True, null=True)
    job_title = models.CharField(max_length=120, blank=True, null=True)
    mobile_phone = models.CharField(max_length=30, blank=True, null=True)
    avatar = models.ImageField(default="default/user.png", upload_to='accounts/', null=True, blank=True)
    identification_number = models.CharField(max_length=11, null=True, blank=True)
    role = models.ForeignKey(Roles, related_name='roles', on_delete=models.CASCADE, null=True, blank=True)
    store = models.ForeignKey(Stores, on_delete=models.CASCADE, null=True, blank=True)
    is_email_verified = models.BooleanField(default=False, null=True, blank=True)
    is_phone_verified = models.BooleanField(default=False, null=True, blank=True)

    activate_2fa = models.BooleanField(default=False, null=True, blank=True)
    is_blocked = models.BooleanField(default=False, null=True, blank=True)
    is_active = models.BooleanField(default=True, null=True, blank=True)
    is_deleted = models.BooleanField(default=False, null=True, blank=True)
    is_protected = models.BooleanField(default=False, null=True, blank=True)
    failed_login_attempts = models.IntegerField(default=0, verbose_name=_lazy("Hatalı Giriş Sayısı"))
    blocked_until = models.DateTimeField(null=True, blank=True, verbose_name=_lazy("Engel Bitiş Tarihi"))

    _home = None  # Şubeye geçildiyse asıl (mağaza, rol); yalnız o istekte, bkz. store_context

    def __str__(self):
        return self.username

    @property
    def home_store(self):
        return self._home[0] if self._home else self.store

    @property
    def home_store_id(self):
        return self._home[0].pk if self._home else self.store_id

    def enter_store(self, store, role=None):
        self._home = (self.store, self.role)
        self.store, self.role = store, role or self.role
        self.__dict__.pop('_eff_codes', None)

    def save(self, *args, **kwargs):
        if not self._home:
            return super().save(*args, **kwargs)
        # Kayda geçici şube değil asıl mağaza ve rol yazılır
        entered, (self.store, self.role) = (self.store, self.role), self._home
        try:
            return super().save(*args, **kwargs)
        finally:
            self.store, self.role = entered

    class Meta:
        db_table = 'Users'
        ordering = ['username']


class ContactConsent(models.Model):
    CHANNELS = (('phone', 'phone'), ('email', 'email'))
    OWNERS = (('user', 'user'), ('customer', 'customer'), ('store', 'store'))
    IYS_STATUSES = (('pending', 'pending'), ('synced', 'synced'), ('rejected', 'rejected'))

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    # ⬇️ DEĞİŞTİ: user FK yerine generic sahiplik
    owner_type = models.CharField(max_length=12, choices=OWNERS)
    owner_id = models.CharField(max_length=64)  # Users.id (int) / Customers.id (uuid) / Stores.id (uuid) metin

    channel = models.CharField(max_length=10, choices=CHANNELS)
    is_consented = models.BooleanField(default=False)
    consented_at = models.DateTimeField(default=timezone.now)
    source = models.CharField(max_length=50, default='otp_verify')
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    iys_status = models.CharField(max_length=10, choices=IYS_STATUSES, default='pending')
    iys_ref = models.CharField(max_length=64, null=True, blank=True)

    class Meta:
        unique_together = ('owner_type', 'owner_id', 'channel')
        indexes = [
            models.Index(fields=['owner_type', 'owner_id', 'channel']),
        ]


# ============================================================================
# FAZ 45 — Multi-Branch: Kullanıcı-Şube Çoklu Erişim Tablosu
# ============================================================================
#
# Mevcut Users.store FK'si tek-şube bağlamında doğrudur ve kaldırılmaz —
# sistemdeki 200+ view bu alanı okumaktadır. Bu tablo onun ÜZERİNE bir
# katman eklenir: çoklu şube erişimi olan kullanıcılar (patron, genel
# müdür, denetçi) için ek erişim hakları tanımlar.
#
# DAVRANIŞ KURALI:
#   - is_primary=True olan kayıt, daima Users.store FK'si ile senkron
#     tutulur. (Veri migration'ı bunu kuracak — FAZ 45.3 backfill.)
#   - Sıradan personel için tek satır olur (kendi şubesi, is_primary=True).
#   - Patron için birden fazla satır olabilir; biri is_primary=True.
#   - Kullanıcı erişimi olan bir şubeye geçince o istekte Users.store o şubedir.
#
# Şube değiştirme bu tabloyu okur; bkz. apps/accounts/store_context.py.
# ============================================================================

class UserStoreAccess(models.Model):
    """Bir kullanıcının erişebileceği şubeleri ve her şubedeki rolünü tutar.

    Çoklu şube modelinin temelidir. Tek-şube davranışında her kullanıcı için
    is_primary=True olan TEK kayıt vardır ve Users.store ile senkron çalışır.
    Çok-şube aktivasyonunda (FAZ 48) ek satırlar oluşturulur.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    user = models.ForeignKey(
        'accounts.Users',
        on_delete=models.CASCADE,
        related_name='store_accesses',
        verbose_name=_lazy('Kullanıcı'),
    )
    store = models.ForeignKey(
        Stores,
        on_delete=models.CASCADE,
        related_name='user_accesses',
        verbose_name=_lazy('Şube'),
    )
    role = models.ForeignKey(
        Roles,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='store_accesses',
        verbose_name=_lazy('Bu Şubedeki Rol'),
        help_text=_lazy('Kullanıcının bu özel şubedeki rolü. NULL ise Users.role kullanılır.'),
    )

    is_primary = models.BooleanField(
        default=True,
        verbose_name=_lazy('Birincil Şube mi?'),
        help_text=_lazy('Kullanıcının varsayılan şubesi. Users.store FK ile senkron tutulur. Her kullanıcı için tam olarak 1 satır True olmalıdır.'),
    )
    is_active = models.BooleanField(
        default=True,
        verbose_name=_lazy('Erişim Aktif mi?'),
        help_text=_lazy('Geçici erişim kapatma için. Pasif erişimler get_active_store tarafından kabul edilmez.'),
    )

    granted_at = models.DateTimeField(default=timezone.now, verbose_name=_lazy('Erişim Verildi'))
    granted_by = models.ForeignKey(
        'accounts.Users',
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='+',
        verbose_name=_lazy('Erişimi Veren'),
        help_text=_lazy('Bu çoklu erişimi atayan üst yönetici (audit için).'),
    )
    notes = models.CharField(max_length=255, blank=True, default='', verbose_name=_lazy('Not'))

    class Meta:
        db_table = 'UserStoreAccesses'
        verbose_name = _lazy('Kullanıcı-Şube Erişimi')
        verbose_name_plural = _lazy('Kullanıcı-Şube Erişimleri')
        unique_together = (('user', 'store'),)
        indexes = [
            models.Index(fields=['user', 'is_active'], name='usa_user_active_idx'),
            models.Index(fields=['store', 'is_active'], name='usa_store_active_idx'),
            models.Index(fields=['user', 'is_primary'], name='usa_user_primary_idx'),
        ]

    def __str__(self):
        primary = ' (Birincil)' if self.is_primary else ''
        return f"{self.user.username} → {self.store}{primary}"


class OtpCode(models.Model):
    PURPOSE_CHOICES = (
        ('verify_email', 'verify_email'),
        ('verify_phone', 'verify_phone'),
        ('twofa_login', 'twofa_login'),
    )
    OWNER_CHOICES = (('user', 'user'), ('store', 'store'), ('customer', 'customer'))

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    owner_type = models.CharField(max_length=10, choices=OWNER_CHOICES)
    owner_id = models.CharField(max_length=64)  # user.id (int) veya store.id (uuid) string saklıyoruz
    channel = models.CharField(max_length=10, choices=(('email', 'email'), ('phone', 'phone')))
    code = models.CharField(max_length=10)
    purpose = models.CharField(max_length=20, choices=PURPOSE_CHOICES)
    expires_at = models.DateTimeField()
    used = models.BooleanField(default=False)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        indexes = [
            models.Index(fields=['owner_type', 'owner_id', 'purpose', 'channel']),
        ]
