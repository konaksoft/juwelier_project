"""Yedek dosyasının içeriği güvenilir değildir: yalnız yedeğin ait olduğu firmaya yazabilir."""
from pathlib import Path

from django.conf import settings
from django.db.models import ForeignKey

from apps.accounts.models import ContactConsent, OtpCode, Users
from apps.roles.models import Roles
from apps.stores.models import Company, Stores

IMAGE_EXTENSIONS = {'.jpg', '.jpeg', '.png', '.gif', '.webp'}


class ForeignBackupError(ValueError):
    """Yedekte başka firmaya ait ya da izin verilmeyen kayıt var."""


def media_file(rel):
    """Yedeğe girebilecek görselin diskteki yolu; media klasörünün dışı ve görsel olmayan dosya için None."""
    root = Path(settings.MEDIA_ROOT).resolve()
    try:
        path = (root / str(rel)).resolve()
        path.relative_to(root)
        if path.suffix.lower() in IMAGE_EXTENSIONS and path.is_file():
            return path
    except (ValueError, OSError):
        pass
    return None


class RestoreGuard:
    """Firma verisi silinmeden önce kurulur; check() yüklenecek her kaydı kaydetmeden denetler."""

    def __init__(self, company, allowed_models):
        self.company = company
        self.allowed = set(allowed_models)
        self.store_ids = set(Stores.objects.filter(company=company).values_list('pk', flat=True))
        self.users = {u.pk: u for u in Users.objects.filter(store__in=self.store_ids)}

    def check(self, objects):
        for obj in objects:
            if isinstance(obj, Stores):
                if obj.company_id != self.company.pk or Stores.objects.filter(
                        pk=obj.pk, company__isnull=False).exclude(company=self.company).exists():
                    raise ForeignBackupError('Yedekte başka firmanın mağazası var.')
                self.store_ids.add(obj.pk)
        for obj in objects:
            self._check_one(obj)

    def _check_one(self, obj):
        model = type(obj)
        label = model._meta.label
        if model not in self.allowed:
            raise ForeignBackupError(f'Yedekte izin verilmeyen kayıt türü var: {label}')
        if model is Company:
            if obj.pk != self.company.pk:
                raise ForeignBackupError('Yedek başka bir firmaya ait.')
            return
        if model is Stores:
            return
        for field in model._meta.concrete_fields:
            if not isinstance(field, ForeignKey):
                continue
            value = getattr(obj, field.attname)
            if field.related_model is Stores and value is not None and value not in self.store_ids:
                raise ForeignBackupError(f'Yedekte başka firmaya ait kayıt var: {label}')
            if field.related_model is Company and value not in (None, self.company.pk):
                raise ForeignBackupError(f'Yedekte başka firmaya ait kayıt var: {label}')
        if model is Users:
            self._check_user(obj)
        elif model is Roles:
            if obj.store_id is None or obj.category != 'STORE':
                raise ForeignBackupError('Yedekte mağazaya ait olmayan rol var.')
        elif model not in (ContactConsent, OtpCode) and model._base_manager.filter(pk=obj.pk).exists():
            # Firmanın kendi kayıtları yüklemeden önce silindi; kalan kayıt başkasınındır
            raise ForeignBackupError(f'Yedekteki kayıt başka firmada kullanılıyor: {label}')

    def _check_user(self, user):
        """Yedek yetki veremez: yönetici işaretleri yalnız hesabın bugünkü halinden alınır."""
        current = self.users.get(user.pk)
        if user.store_id is None or (current is None and Users.objects.filter(pk=user.pk).exists()):
            raise ForeignBackupError('Yedekteki kullanıcı başka firmaya ait.')
        user.is_superuser = bool(current and current.is_superuser)
        user.is_staff = bool(current and current.is_staff)
        role = Roles.objects.filter(pk=user.role_id).first() if user.role_id else None
        if role and role.category != 'STORE' and not (current and current.role_id == role.pk):
            raise ForeignBackupError('Yedekteki kullanıcıya mağaza dışı rol verilmiş.')
