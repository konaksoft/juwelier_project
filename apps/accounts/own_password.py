"""Kullanıcının kendi şifresini değiştirmesi. Hesap daima oturum sahibidir; istekteki kimlik okunmaz."""
from datetime import timedelta

from django.contrib.auth import update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import JsonResponse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_POST

from apps.accounts.models import Users
from apps.accounts.views import LOGIN_USER_LIMIT, _password_error
from apps.activity_logs.views import write_log


def _refuse(text, status=400):
    return JsonResponse({'result': False, 'error_msg': text}, status=status)


@sensitive_post_parameters()
@login_required(login_url='login')
@require_POST
def change_own_password(request):
    # Giriş ekranı boşlukları kırpar; burada da kırpılmazsa yeni şifreyle girilemez.
    current, new, again = ((request.POST.get(name) or '').strip() for name in ('current', 'new', 'again'))
    with transaction.atomic():
        user = Users.objects.select_for_update().get(pk=request.user.pk)
        if user.blocked_until and user.blocked_until > timezone.now():
            return _refuse(_('Çok fazla hatalı deneme yapıldı. Daha sonra tekrar deneyin.'), 429)
        if not user.check_password(current):
            # Açık unutulmuş oturumda deneme yanılmayı giriş ekranının sayacı durdurur.
            user.failed_login_attempts += 1
            if user.failed_login_attempts >= LOGIN_USER_LIMIT:
                user.blocked_until = timezone.now() + timedelta(minutes=15)
            user.save(update_fields=['failed_login_attempts', 'blocked_until'])
            return _refuse(_('Mevcut şifreniz hatalı.'))
        if new != again:
            return _refuse(_('Yeni şifreler birbiriyle aynı değil.'))
        if new == current:
            return _refuse(_('Yeni şifre mevcut şifreden farklı olmalı.'))
        problem = _password_error(new, user)
        if problem:
            return _refuse(problem)
        user.set_password(new)
        user.failed_login_attempts, user.blocked_until = 0, None
        user.save(update_fields=['password', 'failed_login_attempts', 'blocked_until'])
    update_session_auth_hash(request, user)  # bu oturum açık kalır, diğerleri kapanır
    write_log(request, 'Kullanıcılar', 'Kullanıcı kendi şifresini değiştirdi.')
    return JsonResponse({'result': True})
