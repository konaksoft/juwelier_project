"""Arayüz dili: kullanıcının üst çubuktan seçtiği dil > mağaza dili > sistem varsayılanı (Almanca).

Kullanıcının seçimi tarayıcıda `kp_lang` çerezinde tutulur (veritabanına yazılmaz,
migration gerekmez). Seçim yoksa mağazanın `StoreConfiguration.language_code`
değeri, o da yoksa `settings.LANGUAGE_CODE` kullanılır.
"""
from django.conf import settings
from django.http import HttpResponseRedirect, JsonResponse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

LANG_COOKIE = 'kp_lang'
LANG_COOKIE_AGE = 365 * 24 * 60 * 60
SUPPORTED = ('tr', 'de', 'en')

# JS tarafı için yerel ayar kodları (sayı/tarih biçimi)
JS_LOCALES = {'tr': 'tr-TR', 'de': 'de-DE', 'en': 'en-GB'}


def chosen_language(request):
    """Kullanıcının üst çubuktan seçtiği dil (yoksa None)."""
    v = (request.COOKIES.get(LANG_COOKIE) or '').strip().lower()
    return v if v in SUPPORTED else None


def default_language():
    v = (getattr(settings, 'LANGUAGE_CODE', 'de') or 'de').split('-')[0].lower()
    return v if v in SUPPORTED else 'de'


@require_POST
def set_language(request):
    """Dil seçimi: çerezi yazar ve kullanıcıyı geldiği sayfaya döndürür."""
    lang = (request.POST.get('language') or '').strip().lower()
    if lang not in SUPPORTED:
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            return JsonResponse({'result': False, 'error_msg': 'Geçersiz dil.'}, status=400)
        lang = None
    nxt = request.POST.get('next') or request.META.get('HTTP_REFERER') or '/'
    if not url_has_allowed_host_and_scheme(nxt, allowed_hosts={request.get_host()},
                                           require_https=request.is_secure()):
        nxt = '/'
    if request.headers.get('x-requested-with') == 'XMLHttpRequest':
        response = JsonResponse({'result': True, 'language': lang})
    else:
        response = HttpResponseRedirect(nxt)
    if lang:
        response.set_cookie(LANG_COOKIE, lang, max_age=LANG_COOKIE_AGE, path='/',
                            samesite='Lax', secure=request.is_secure(), httponly=False)
    return response


def store_language(obj):
    """Fiş, PDF ve e-posta gibi çıktıların dili: mağazanın dili (kullanıcının seçimi değil).

    `obj` bir mağaza, mağazası olan bir kayıt (kullanıcı, müşteri, tamir…) ya da
    mağaza kimliği olabilir. Bulunamazsa sistem varsayılanı döner.
    """
    from apps.stores.models import Stores
    store_id = None
    if isinstance(obj, Stores):
        store_id = obj.pk
    elif obj is not None and not hasattr(obj, '_meta'):
        store_id = obj
    elif obj is not None:
        store_id = getattr(obj, 'store_id', None)
    if not store_id:
        return default_language()
    from django.core.cache import cache
    from apps.settings.middleware import STORE_LANG_CACHE_KEY, STORE_LANG_CACHE_TTL
    key = STORE_LANG_CACHE_KEY.format(store_id=store_id)
    lang = None
    try:
        lang = cache.get(key)
    except Exception:
        lang = None
    if lang is None:
        try:
            from apps.settings.models import StoreConfiguration
            lang = StoreConfiguration.objects.only('language_code').get(store_id=store_id).language_code
        except Exception:
            lang = settings.LANGUAGE_CODE
        try:
            cache.set(key, lang, STORE_LANG_CACHE_TTL)
        except Exception:
            pass
    lang = (lang or '').split('-')[0].lower()
    return lang if lang in SUPPORTED else default_language()


def in_store_language(view):
    """Görünüm dekoratörü: fiş/PDF gibi çıktıyı kullanıcının mağaza dilinde üretir."""
    from functools import wraps
    from django.utils import translation

    @wraps(view)
    def _wrapped(request, *args, **kwargs):
        with translation.override(store_language(getattr(request, 'user', None))):
            return view(request, *args, **kwargs)
    return _wrapped
