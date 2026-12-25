"""Hata yanıtlarında teknik ayrıntı (tablo adı, dosya yolu, kod satırı) gösterilmez; ayrıntı günlüğe yazılır."""
import logging

from django.core.exceptions import ObjectDoesNotExist
from django.db import Error as DatabaseError

logger = logging.getLogger(__name__)

UNEXPECTED = 'Beklenmeyen bir hata oluştu. Lütfen tekrar deneyin.'
# Bu türleri kod kullanıcıya mesaj vermek için üretmez; metinleri iç yapıyı anlatır
TECHNICAL = (
    DatabaseError, ObjectDoesNotExist, LookupError, AttributeError, TypeError, NameError, ImportError, OSError,
    ArithmeticError, AssertionError, MemoryError,
)


def error_text(exc):
    """Kullanıcıya gösterilecek metin: kuralın kendi mesajı ya da genel uyarı."""
    if isinstance(exc, TECHNICAL):
        logger.error('Beklenmeyen hata', exc_info=exc)
        return UNEXPECTED
    return str(exc)
