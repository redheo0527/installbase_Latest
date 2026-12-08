from django.conf import settings
from django.contrib.auth import logout
from django.contrib.auth.signals import user_logged_in
from django.dispatch import receiver
from django.shortcuts import redirect
from django.utils import timezone
from two_factor.utils import default_device

from .audit import reset_audit_actor, set_audit_actor


class AuditActorMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        token = set_audit_actor(getattr(request, 'user', None))
        try:
            return self.get_response(request)
        finally:
            reset_audit_actor(token)


class RequireOTPMiddleware:
    """로그인은 했지만 OTP 검증을 마치지 않은 사용자를 OTP 등록·입력 화면으로만 보낸다."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)

    def process_view(self, request, view_func, view_args, view_kwargs):
        user = request.user
        if not user.is_authenticated or user.is_verified():
            return None
        match = request.resolver_match
        if match.namespace == 'two_factor' or match.url_name == 'logout':
            return None
        if match.url_name in ('lab_web_auth', 'lab_mks_auth', 'device_check'):  # nginx auth_request 전용: 리다이렉트 대신 401을 돌려줘야 한다
            return None
        # 정적·미디어 파일은 운영에서 nginx가 직접 내보내 Django를 거치지 않는다. 작업본(DEBUG)에서만 여기로 온다
        if request.path.startswith((settings.STATIC_URL, settings.MEDIA_URL)):
            return None
        # 로그인 화면은 기본 기기(name='default')만 OTP 단계로 묻는다. 백업 코드만 있는 사용자를 login으로 보내면 무한 반복된다
        return redirect('two_factor:login' if default_device(user) else 'two_factor:setup')


LOGIN_DAY_KEY = 'login_day'


@receiver(user_logged_in)
def _remember_login_day(sender, request, user, **kwargs):
    if request is not None and hasattr(request, 'session'):
        request.session[LOGIN_DAY_KEY] = timezone.localdate().isoformat()


class DailyReloginMiddleware:
    """날짜(서울 기준)가 바뀌면 전날 이전에 로그인한 세션을 로그아웃시켜 하루 한 번은 다시 로그인하게 한다."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.user.is_authenticated and request.session.get(LOGIN_DAY_KEY) != timezone.localdate().isoformat():
            logout(request)
        return self.get_response(request)
