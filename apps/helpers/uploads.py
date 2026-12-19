"""Yüklenen dosyaların türünü ve boyutunu denetler."""
import os

from apps.helpers.media_access import with_random_suffix

ATTACHMENT_EXTENSIONS = {
    '.jpg', '.jpeg', '.png', '.webp', '.gif', '.heic', '.pdf', '.txt', '.csv',
    '.doc', '.docx', '.xls', '.xlsx', '.zip', '.mp4', '.mov',
}
ATTACHMENT_MAX_MB = 25
ZIP_MAX_FILES = 20000
ZIP_MAX_MB = 2048


class InvalidUpload(ValueError):
    """Mesajı kullanıcıya gösterilebilir."""


def clean_attachment(upload):
    """Destek ekini denetler ve tahmin edilemez bir ada çevirir."""
    if not upload:
        return None
    ext = os.path.splitext(upload.name)[1].lower()
    if ext not in ATTACHMENT_EXTENSIONS:
        raise InvalidUpload('Bu dosya türü eklenemez. Resim, video, PDF, Word, Excel, metin ya da ZIP yükleyin.')
    if upload.size > ATTACHMENT_MAX_MB * 1024 * 1024:
        raise InvalidUpload(f'Dosya en fazla {ATTACHMENT_MAX_MB} MB olabilir.')
    upload.name = with_random_suffix(upload.name)
    return upload


def check_zip(archive):
    """Açıldığında diski dolduracak arşivi reddeder."""
    entries = archive.infolist()
    if len(entries) > ZIP_MAX_FILES or sum(e.file_size for e in entries) > ZIP_MAX_MB * 1024 * 1024:
        raise InvalidUpload('ZIP dosyası çok büyük.')
