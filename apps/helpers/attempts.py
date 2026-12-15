"""Kod ve parola denemelerini önbellekte sayan ortak sınır."""
from django.core.cache import cache

WINDOW = 15 * 60  # saniye
VERIFY_LIMIT = 5
FORM_LIMIT = 30  # aynı adresten; vekil sunucu arkasında ziyaretçiler ortak adres görünebilir
FORM_LIMIT_MESSAGE = 'Kısa sürede çok fazla form gönderildi. Lütfen biraz sonra tekrar deneyin.'
VERIFY_LIMIT_MESSAGE = 'Çok fazla hatalı kod girildi. Lütfen 15 dakika sonra tekrar deneyin.'


def try_attempt(key, limit, window=WINDOW):
    """Denemeyi sayar; süre içinde sınır aşıldıysa False döner. Sayım denemeden önce yapılır."""
    if cache.add(key, 1, window):
        return True
    try:
        return cache.incr(key) <= limit
    except ValueError:  # sayaç tam bu sırada doldu
        cache.set(key, 1, window)
        return True


def clear_attempts(key):
    cache.delete(key)
