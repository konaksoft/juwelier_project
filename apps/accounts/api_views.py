"""API anahtarı veren giriş: web girişiyle aynı deneme sınırı ve hesap kilidi uygulanır."""
from datetime import timedelta

from django.core.cache import cache
from django.utils import timezone
from rest_framework import status
from rest_framework.authtoken.views import ObtainAuthToken
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from apps.accounts.models import Users
from apps.accounts.views import (
    LOGIN_IP_LIMIT, LOGIN_LOCK_SECONDS, LOGIN_USER_LIMIT, _client_ip, login_ip_key,
)


class LimitedObtainAuthToken(ObtainAuthToken):
    def post(self, request, *args, **kwargs):
        ip_key = login_ip_key(_client_ip(request))
        username = str(request.data.get('username') or '')
        user = Users.objects.filter(username=username).first()
        now = timezone.now()
        if cache.get(ip_key, 0) >= LOGIN_IP_LIMIT or (user and user.blocked_until and user.blocked_until > now):
            return Response({'detail': 'Çok fazla hatalı giriş. Lütfen daha sonra tekrar deneyin.'},
                            status=status.HTTP_429_TOO_MANY_REQUESTS)

        serializer = self.get_serializer(data=request.data)
        try:
            serializer.is_valid(raise_exception=True)
        except ValidationError:
            cache.set(ip_key, cache.get(ip_key, 0) + 1, LOGIN_LOCK_SECONDS)
            if user:
                user.failed_login_attempts += 1
                if user.failed_login_attempts >= LOGIN_USER_LIMIT:
                    user.blocked_until = now + timedelta(seconds=LOGIN_LOCK_SECONDS)
                user.save(update_fields=['failed_login_attempts', 'blocked_until'])
            raise

        user = serializer.validated_data['user']
        if user.is_deleted or user.activate_2fa:
            return Response({'detail': 'Bu hesap için API anahtarı verilemez.'}, status=status.HTTP_403_FORBIDDEN)
        user.failed_login_attempts = 0
        user.blocked_until = None
        user.save(update_fields=['failed_login_attempts', 'blocked_until'])
        return super().post(request, *args, **kwargs)
