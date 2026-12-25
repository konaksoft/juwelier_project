from django.utils import translation, timezone
from django.conf import settings
from django.core.cache import cache


STORE_LANG_CACHE_KEY = "store_lang_{store_id}"
STORE_LANG_CACHE_TTL = 60 * 60  # 1 saat

STORE_TZ_CACHE_KEY = "store_tz_{store_id}"
STORE_TZ_CACHE_TTL = 60 * 60  # 1 saat


class StoreLanguageMiddleware:
    """
    Mağaza bazlı dil zorlama middleware'i.

    KONUM (MIDDLEWARE sırası kritik):
        AuthenticationMiddleware    <- request.user BURADA set edilir
        >>> StoreLanguageMiddleware <<<  <- DB'den gelen dil ile override
        MessageMiddleware

    Davranış:
      - Giriş yapmış kullanıcının mağazasına ait StoreConfiguration.language_code'u okur.
      - translation.activate() ile Django'nun çeviri sistemini bu dile ayarlar.
      - Dil cookie'sini yanıta yazar; LocaleMiddleware / tarayıcı cookie'yi gelecek
        isteklerde gönderir → sunucu-taraflı aktivasyonla tutarlı davranış.
      - Anonim kullanıcılar bypass edilir (settings.LANGUAGE_CODE devreye girer).
      - Cache: Redis'te 1 saat tutulur; dil değişince signal cache'i temizler.

    NOT: Bu proje i18n URL pattern kullanmıyor. Bu nedenle URL prefix yönlendirme
    mantığı YOKTUR — sadece translation.activate + cookie yazma yapılır.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        request_lang = None
        tz_activated = False

        # Dil sırası: kullanıcının üst çubuktan seçtiği dil (kp_lang çerezi)
        # > mağaza dili > sistem varsayılanı (settings.LANGUAGE_CODE).
        from apps.settings.language import SUPPORTED, chosen_language, default_language
        authed = hasattr(request, 'user') and request.user.is_authenticated
        request_lang = chosen_language(request)
        if not request_lang and authed:
            store_lang = (self._get_store_language(request.user) or '').split('-')[0].lower()
            request_lang = store_lang if store_lang in SUPPORTED else None
        if not request_lang:
            request_lang = default_language()
        translation.activate(request_lang)
        request.LANGUAGE_CODE = request_lang

        if authed:

            store_tz = self._get_store_timezone(request.user)
            if store_tz:
                try:
                    import zoneinfo
                    timezone.activate(zoneinfo.ZoneInfo(store_tz))
                    tz_activated = True
                except Exception:
                    timezone.deactivate()

        try:
            response = self.get_response(request)
        finally:
            if tz_activated:
                timezone.deactivate()

        # Response aşamasında dili tekrar oku (dil güncelleme isteği sonrası
        # signal cache'i temizlemiş olabilir; yeni dili cookie'ye yaz).
        if authed:
            cookie_lang = request_lang
            if cookie_lang:
                response['Content-Language'] = cookie_lang
                response.set_cookie(
                    settings.LANGUAGE_COOKIE_NAME,
                    cookie_lang,
                    max_age=settings.LANGUAGE_COOKIE_AGE,
                    path=settings.LANGUAGE_COOKIE_PATH,
                    domain=settings.LANGUAGE_COOKIE_DOMAIN,
                    secure=settings.LANGUAGE_COOKIE_SECURE,
                    httponly=settings.LANGUAGE_COOKIE_HTTPONLY,
                    samesite=settings.LANGUAGE_COOKIE_SAMESITE,
                )

        return response

    def _get_store_language(self, user):
        """
        Kullanıcının mağazasına ait dil kodunu döner.
        Önce Redis cache; miss durumunda DB sorgusu + cache'e yaz.
        """
        store_id = getattr(user, 'store_id', None)
        if not store_id:
            return None

        cache_key = STORE_LANG_CACHE_KEY.format(store_id=store_id)
        lang = cache.get(cache_key)
        if lang is not None:
            return lang

        try:
            from apps.settings.models import StoreConfiguration
            config = StoreConfiguration.objects.only('language_code').get(store_id=store_id)
            lang = config.language_code
        except Exception:
            lang = settings.LANGUAGE_CODE

        cache.set(cache_key, lang, STORE_LANG_CACHE_TTL)
        return lang

    def _get_store_timezone(self, user):
        """
        Kullanıcının mağazasına ait timezone_code'u döner.
        Önce Redis cache; miss durumunda DB sorgusu + cache'e yaz.
        Hata/eksik durumda settings.TIME_ZONE fallback.
        """
        store_id = getattr(user, 'store_id', None)
        if not store_id:
            return None

        cache_key = STORE_TZ_CACHE_KEY.format(store_id=store_id)
        tz = cache.get(cache_key)
        if tz is not None:
            return tz

        try:
            from apps.settings.models import StoreConfiguration
            config = StoreConfiguration.objects.only('timezone_code').get(store_id=store_id)
            tz = config.timezone_code or settings.TIME_ZONE
        except Exception:
            tz = settings.TIME_ZONE

        cache.set(cache_key, tz, STORE_TZ_CACHE_TTL)
        return tz
