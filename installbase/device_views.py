"""외부 접속 기기 화면: 등록(전용 프로그램), 내 기기, 관리자 승인·차단·삭제, nginx auth_request 확인."""
from django.contrib import messages
from django.contrib.auth.decorators import login_required, user_passes_test
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from .device_models import MAX_DEVICES_PER_USER, TrustedDevice, check_device, device_of
from .lab_views import check_otp
from .views import is_admin


@never_cache
def device_check(request):
    """nginx auth_request 전용(외부 출발지만 온다). 204 통과, 401 차단 → nginx가 "전용 프로그램으로 접속" 안내.
    403이 아니라 401인 것은 nginx가 스스로 내는 다른 403(파일 권한 등)까지 안내 화면으로 바뀌지 않게 하려는 것."""
    return HttpResponse(status=204 if check_device(request, request.headers.get('X-Original-URI', '')) else 401)


def _delete_with_otp(request, device):
    """본인 기기 삭제. OTP가 맞아야 지운다. 지웠으면 True."""
    if not check_otp(request.user, request.POST.get('token')):
        messages.error(request, 'OTP 코드가 맞지 않아 기기를 지우지 않았습니다.')
        return False
    name = device.name
    device.delete()  # 변경 이력에 남는다(audit.TRACKED_MODELS)
    messages.success(request, f'기기 "{name}"을(를) 지웠습니다. 이 기기에서는 다음 요청부터 외부 접속이 끊깁니다.')
    return True


@never_cache
@login_required
def device_enroll(request):
    """전용 프로그램 첫 실행 화면. 토큰은 화면에 보이지 않고 WebView2 통로(postMessage)로만 프로그램에 넘긴다."""
    mine = TrustedDevice.objects.filter(user=request.user).order_by('created_at')
    if request.method == 'POST' and request.POST.get('action') == 'remove':
        _delete_with_otp(request, get_object_or_404(TrustedDevice, pk=request.POST.get('device'), user=request.user))
        return redirect(request.get_full_path())
    full = mine.count() >= MAX_DEVICES_PER_USER
    error = ''
    if request.method == 'POST' and not full:
        name = (request.POST.get('name') or '').strip()[:60]
        hostname = (request.POST.get('hostname') or '').strip()[:64]
        if not name:
            error = '기기 이름을 입력하세요.'
        else:
            device, token = TrustedDevice.issue(request.user, name, hostname)
            return render(request, 'device/enroll_done.html', {'device': device, 'token': token})
    return render(request, 'device/enroll.html', {
        'mine': mine, 'full': full, 'limit': MAX_DEVICES_PER_USER, 'error': error,
        'hostname': (request.GET.get('host') or '')[:64],
    })


@never_cache
@login_required
def my_devices(request):
    current = device_of(request)
    if request.method == 'POST':
        _delete_with_otp(request, get_object_or_404(TrustedDevice, pk=request.POST.get('device'), user=request.user))
        return redirect('my_devices')
    return render(request, 'device/my_devices.html', {
        'devices': TrustedDevice.objects.filter(user=request.user).order_by('created_at'),
        'current_id': current.pk if current and current.user_id == request.user.pk else None,
        'limit': MAX_DEVICES_PER_USER,
    })


@user_passes_test(is_admin, login_url='/')
def device_manage(request):
    devices = TrustedDevice.objects.select_related('user').order_by('status', 'user__username', '-created_at')
    pending = [d for d in devices if d.status == TrustedDevice.PENDING]
    return render(request, 'device/manage.html', {'devices': devices, 'pending': pending})


@require_POST
@user_passes_test(is_admin, login_url='/')
def device_action(request, pk, action):
    device = get_object_or_404(TrustedDevice, pk=pk)
    if action == 'delete':
        device.delete()
        messages.success(request, f'{device} 기기를 지웠습니다.')
    elif action in ('approve', 'revoke'):
        device.status = TrustedDevice.ACTIVE if action == 'approve' else TrustedDevice.REVOKED
        device.save(update_fields=['status'])
        messages.success(request, f'{device} 기기를 {"승인" if action == "approve" else "차단"}했습니다.')
    return redirect('device_manage')
