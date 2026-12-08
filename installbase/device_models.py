"""외부 접속 기기(전용 프로그램) — docs/lab/installbase-external-access-plan.md 2·3장.

외부(WARP) 요청은 cloudflared 컨테이너 IP(settings.EXTERNAL_TUNNEL_IPS)로만 들어온다. 그 요청은 관리자가 승인한 기기의
토큰 쿠키(ib_device)가 있어야 한다. 토큰 원문은 저장하지 않고 SHA-256만 둔다. 사내 요청은 확인하지 않는다.
"""
import hashlib
import logging
import secrets

from django.conf import settings
from django.core.cache import cache
from django.db import models
from django.utils import timezone

COOKIE = 'ib_device'
MAX_DEVICES_PER_USER = 2  # 사용자 결정(2026-11-30): 상태와 상관없이 2개까지. 더 등록하려면 기존 기기를 OTP 인증 후 지운다
# 기기 토큰 없이도 외부에서 열리는 경로: 로그인·OTP 화면, 기기 등록, 그 화면들이 쓰는 정적 파일
EXEMPT_PREFIXES = ('/account/login/', '/account/two_factor/', '/accounts/login/', '/accounts/logout/', '/device/enroll/',
                   '/static/', '/media/ui/', '/media/873186.png', '/favicon.ico')
log = logging.getLogger('installbase.device')


def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


class TrustedDevice(models.Model):
    PENDING, ACTIVE, REVOKED = 'pending', 'active', 'revoked'
    STATUS_CHOICES = ((PENDING, '승인 대기'), (ACTIVE, '승인됨'), (REVOKED, '차단됨'))

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='trusted_devices', verbose_name='사용자')
    name = models.CharField('기기 이름', max_length=60)
    hostname = models.CharField('PC 호스트명', max_length=64, blank=True)
    token_hash = models.CharField(max_length=64, unique=True, editable=False)
    status = models.CharField('상태', max_length=10, choices=STATUS_CHOICES, default=PENDING)
    created_at = models.DateTimeField('등록일', auto_now_add=True)
    last_used_at = models.DateTimeField('마지막 사용', null=True, blank=True)

    class Meta:
        ordering = ('user__username', '-created_at')
        verbose_name = verbose_name_plural = '외부 접속 기기'

    def __str__(self):
        return f'{self.user.username} · {self.name}'

    @classmethod
    def issue(cls, user, name, hostname=''):
        """새 기기(승인 대기)와 토큰 원문. 원문은 이때 한 번만 있다."""
        token = secrets.token_hex(32)
        return cls.objects.create(user=user, name=name, hostname=hostname, token_hash=token_hash(token)), token


def client_ip(request):
    # nginx가 $remote_addr로 덮어쓴 값. 클라이언트가 보낸 X-Forwarded-For는 보지 않는다
    return request.META.get('HTTP_X_REAL_IP') or request.META.get('REMOTE_ADDR')


def is_external(request):
    return client_ip(request) in settings.EXTERNAL_TUNNEL_IPS


def device_of(request):
    token = request.COOKIES.get(COOKIE, '')
    if len(token) != 64:
        return None
    return TrustedDevice.objects.filter(token_hash=token_hash(token)).select_related('user').first()


def check_device(request, path):
    """이 요청을 들여보낼지. 사내는 늘 True. 외부는 승인된 기기만. 기록 모드(EXTERNAL_DEVICE_ENFORCE=False)는 막지 않고 기록만 한다."""
    if not is_external(request) or path.startswith(EXEMPT_PREFIXES):
        return True
    device = device_of(request)
    if device and device.status == TrustedDevice.ACTIVE:
        now = timezone.now()
        if not device.last_used_at or (now - device.last_used_at).total_seconds() > 300:  # 5분에 한 번만 쓴다
            TrustedDevice.objects.filter(pk=device.pk).update(last_used_at=now)
        return True
    reason = '기기 토큰 없음' if device is None else f'{device.get_status_display()} 기기 {device.pk}'
    enforce = settings.EXTERNAL_DEVICE_ENFORCE
    # 같은 사유·사용자는 10분에 한 번만 남긴다(화면 하나에 요청이 수십 개라)
    user = getattr(request, 'user', None)
    who = user.username if getattr(user, 'is_authenticated', False) else '-'
    if cache.add(f'ib-device-log:{reason}:{who}', 1, 600):
        log.warning('외부 접속 기기 확인 실패%s · %s · 사용자 %s · %s', '' if enforce else '(기록 모드, 통과)', reason, who, path[:200])
    return not enforce
