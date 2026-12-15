"""Kod ve parola denemelerini önbellekte sayan ortak sınır."""
from django.core.cache import cache

WINDOW = 15 * 60  # saniye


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
