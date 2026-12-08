"""LAB · 물리 장비: 장비·접속 IP 등록, IP별 웹(HTTPS) 포트 중계와 SSH 임시 포트 중계."""
import json
import logging
import os
import time

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import IntegrityError, transaction
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.clickjacking import xframe_options_sameorigin
from django.views.decorators.http import require_POST

from .lab_models import LabAuditLog, LabDevice, LabDeviceIP, lab_audit
from .lab_views import check_otp, relay_target_refusal

WEB_GRANTS_KEY = 'lab_web_grants'  # 세션에 {IP: 허용 만료 시각(epoch)}
# 역할 입력칸 추천 목록(직접 써도 된다)
IP_ROLES = ('클러스터 관리', '노드 1 관리', '노드 2 관리', '노드 1 SP/BMC', '노드 2 SP/BMC', '데이터 LIF', '스위치 관리', 'iDRAC/iLO')


# ── 웹 중계 포트 · nginx 목록 ───────────────────────────────────────────────
def free_port():
    used = set(LabDeviceIP.objects.exclude(web_port=None).values_list('web_port', flat=True))
    lo, hi = settings.LAB_WEB_PORTS
    return next((p for p in range(lo, hi + 1) if p not in used), None)


def write_web_targets():
    """nginx 생성기(root)가 읽는 "IP ↔ 포트" 목록. 바뀔 때만 쓰고 생성기 유닛을 시작한다."""
    targets = [{'ip': ip, 'port': port} for ip, port in
               LabDeviceIP.objects.filter(web=True).exclude(web_port=None).order_by('web_port').values_list('ip', 'web_port')]
    path = settings.LAB_WEB_TARGETS_FILE
    data = json.dumps(targets, indent=1)
    try:
        with open(path, encoding='utf-8') as f:
            if f.read() == data:
                return
    except FileNotFoundError:
        pass
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w', encoding='utf-8') as f:
        f.write(data)
    if settings.LAB_WEB_APPLY_CMD:  # root 생성기 유닛 시작(sudoers에 이 명령 하나만 허용). 결과는 status.json
        import subprocess
        try:
            subprocess.run(list(settings.LAB_WEB_APPLY_CMD), stdin=subprocess.DEVNULL, capture_output=True, timeout=10, check=False)
        except (OSError, subprocess.TimeoutExpired):  # 저장은 끝났으니 화면은 살리고, 반영 실패는 기록·status로 보인다
            logging.getLogger(__name__).exception('LAB 웹 중계 반영 명령 실패')


def web_status():
    try:
        with open(settings.LAB_WEB_STATUS_FILE, encoding='utf-8') as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return None


def _page(request, template, ctx):
    """LAB 화면의 물리 장비 탭(iframe) 안이면 사이드바 없는 틀로 그린다. 브라우저가 Sec-Fetch-Dest로 알려 준다."""
    embedded = request.headers.get('Sec-Fetch-Dest') == 'iframe'
    response = render(request, template, {**ctx, 'embedded': embedded, 'base_template': 'lab/bare.html' if embedded else 'base.html'})
    response['Vary'] = 'Sec-Fetch-Dest'
    return response


def _web_grants(request):
    now = time.time()
    return {ip: exp for ip, exp in request.session.get(WEB_GRANTS_KEY, {}).items() if exp > now}


def _web_url(request, port):
    return f"https://{request.get_host().split(':')[0]}:{port}/"


# ── 화면 ────────────────────────────────────────────────────────────────────
@login_required
@xframe_options_sameorigin  # LAB 화면의 물리 장비 탭
def lab_device(request, pk=None):
    devices = list(LabDevice.objects.prefetch_related('ips'))
    otp_ip = request.GET.get('otp', '')
    sel = None
    if pk:
        sel = get_object_or_404(LabDevice, pk=pk)
        sel = next(d for d in devices if d.pk == sel.pk)
    elif otp_ip:  # 허용 시간이 끝나 nginx가 돌려보낸 경우: 그 IP의 장비를 열고 OTP 창을 띄운다
        sel = next((d for d in devices if any(i.ip == otp_ip for i in d.ips.all())), None)
    sel = sel or (devices[0] if devices else None)
    grants = _web_grants(request)
    ips = []
    if sel:
        for i in sel.ips.all():
            ips.append({'obj': i, 'url': _web_url(request, i.web_port) if i.web and i.web_port else '',
                        'left_min': int((grants[i.ip] - time.time()) // 60) if i.ip in grants else None})
    return _page(request, 'lab/device.html', {
        'devices': devices, 'sel': sel, 'ips': ips,
        'web_count': sum(1 for i in ips if i['left_min'] is not None),
        'otp_ip': otp_ip if sel and any(i['obj'].ip == otp_ip and i['url'] for i in ips) else '',
        'logs': LabAuditLog.objects.select_related('actor').filter(target_moid__in=[i['obj'].ip for i in ips])[:8] if sel else [],
        'web_status': web_status(),
    })


class DeviceForm(forms.ModelForm):
    class Meta:
        model = LabDevice
        fields = ('name', 'model', 'version', 'note')
        widgets = {'note': forms.Textarea(attrs={'rows': 3})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        _style(self)


def _style(form):
    for f in form.fields.values():
        if not isinstance(f.widget, forms.CheckboxInput):
            f.widget.attrs.setdefault('class', 'lb-input')


@login_required
@xframe_options_sameorigin  # LAB 화면의 물리 장비 탭
def lab_device_form(request, pk=None):
    device = get_object_or_404(LabDevice, pk=pk) if pk else None
    form = DeviceForm(request.POST or None, instance=device)
    # 새 장비는 등록 화면에서 접속 IP 여러 줄을 함께 받는다(수정은 IP별 화면에서)
    ips = None if pk else NewIPFormSet(request.POST or None, prefix='ip', queryset=LabDeviceIP.objects.none())
    if request.method == 'POST' and form.is_valid() and (ips is None or ips.is_valid()):
        rows = [f for f in ips.forms if f.has_changed()] if ips else []
        try:
            with transaction.atomic():
                device = form.save()
                for order, f in enumerate(rows):
                    ip = f.save(commit=False)
                    ip.device, ip.order = device, order
                    if not _save_ip(ip):
                        raise _NoPort
        except _NoPort:
            device = None
            ips.non_form_errors().append('남은 웹 중계 포트가 없습니다. 웹을 끄거나 다른 IP를 지운 뒤 다시 시도하세요.')
        else:
            write_web_targets()
            lab_audit(request, '장비 수정' if pk else '장비 등록', device.name, f'dev-{device.pk}', ips=len(rows))
            if pk or rows:
                messages.success(request, f'{device.name} 저장' + (f' · 접속 IP {len(rows)}개' if rows else ''))
                return redirect('lab_device_detail', pk=device.pk)
            messages.success(request, f'{device.name} 등록 · 이어서 접속 IP를 추가하세요')
            return redirect('lab_device_ip_new', device_pk=device.pk)
    return _page(request, 'lab/device_form.html', {'form': form, 'ips': ips, 'device': device if pk else None, 'roles': IP_ROLES,
                                                     'title': '장비 정보 수정' if pk else '장비 등록'})


@login_required
@require_POST
def lab_device_delete(request, pk):
    device = get_object_or_404(LabDevice, pk=pk)
    name = device.name
    device.delete()
    write_web_targets()
    lab_audit(request, '장비 삭제', name, f'dev-{pk}')
    messages.success(request, f'{name} 삭제 · 웹 중계 포트 반납')
    return redirect('lab_device')


class DeviceIPForm(forms.ModelForm):
    class Meta:
        model = LabDeviceIP
        fields = ('label', 'ip', 'ssh', 'web', 'order')
        labels = {'order': '표시 순서'}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        _style(self)
        self.fields['label'].widget.attrs.update(list='ldRoles', placeholder='예: 클러스터 관리, 노드 1 SP/BMC')

    def clean_ip(self):
        ip = self.cleaned_data['ip']
        if relay_target_refusal(ip):
            raise forms.ValidationError(f'{ip}는 LAB에서 중계할 수 없는 주소입니다. 사내 실습 대역의 장비 IP만 등록할 수 있습니다.')
        return ip

    def clean(self):
        data = super().clean()
        if not data.get('ssh') and not data.get('web'):
            raise forms.ValidationError('SSH나 웹 중 하나는 써야 합니다.')
        return data


class _NewIPForm(DeviceIPForm):
    """장비 등록 화면의 IP 한 줄. 역할·IP를 둘 다 비우면 빈 줄로 보고 건너뛴다."""
    def has_changed(self):
        return any((self.data.get(self.add_prefix(k)) or '').strip() for k in ('label', 'ip'))


NewIPFormSet = forms.modelformset_factory(LabDeviceIP, form=_NewIPForm, fields=('label', 'ip', 'ssh', 'web'), extra=1)


class _NoPort(Exception):
    pass


def _save_ip(ip):
    """웹을 쓰면 빈 중계 포트를 붙여 저장한다. 남은 포트가 없으면 False."""
    if not ip.web:
        ip.web_port = None
    for _ in range(3):  # 동시에 두 명이 같은 포트를 잡으면 unique 제약에 걸린다 → 다시 고른다
        if ip.web and not ip.web_port:
            ip.web_port = free_port()
            if ip.web_port is None:
                return False
        try:
            with transaction.atomic():
                ip.save()
            return True
        except IntegrityError:
            ip.web_port = None
    return False


@login_required
@xframe_options_sameorigin  # LAB 화면의 물리 장비 탭
def lab_device_ip_form(request, device_pk, pk=None):
    device = get_object_or_404(LabDevice, pk=device_pk)
    item = get_object_or_404(LabDeviceIP, pk=pk, device=device) if pk else None
    form = DeviceIPForm(request.POST or None, instance=item, initial=None if item else {'order': device.ips.count()})
    if request.method == 'POST' and form.is_valid():
        ip = form.save(commit=False)
        ip.device = device
        if not _save_ip(ip):
            form.add_error('web', '남은 웹 중계 포트가 없습니다.')
        if not form.errors:
            write_web_targets()
            lab_audit(request, '접속 IP 수정' if pk else '접속 IP 추가', f'{device.name} · {ip.label} ({ip.ip})', ip.ip,
                      ssh=ip.ssh, web=ip.web, port=ip.web_port)
            messages.success(request, f'{ip.label} ({ip.ip}) 저장' + (f' · 웹 포트 {ip.web_port}' if ip.web_port else ''))
            return redirect('lab_device_detail', pk=device.pk)
    return _page(request, 'lab/device_form.html', {'form': form, 'device': device, 'item': item, 'roles': IP_ROLES,
                                                     'title': '접속 IP 수정' if pk else '접속 IP 추가'})


@login_required
@require_POST
def lab_device_ip_delete(request, pk):
    ip = get_object_or_404(LabDeviceIP.objects.select_related('device'), pk=pk)
    device = ip.device
    ip.delete()
    write_web_targets()
    lab_audit(request, '접속 IP 삭제', f'{device.name} · {ip.label} ({ip.ip})', ip.ip)
    messages.success(request, f'{ip.label} ({ip.ip}) 삭제' + (f' · 포트 {ip.web_port} 반납' if ip.web_port else ''))
    return redirect('lab_device_detail', pk=device.pk)


# ── 접속 ────────────────────────────────────────────────────────────────────
def _target_name(ip):
    return f'{ip.device.name} · {ip.label} ({ip.ip})'


@login_required
@require_POST
def lab_otp_web(request):
    ip = LabDeviceIP.objects.select_related('device').filter(ip=request.POST.get('target', ''), web=True).exclude(web_port=None).first()
    if not ip:
        return JsonResponse({'error': '웹 접속이 등록되지 않은 IP입니다.'}, status=404)
    if not check_otp(request.user, request.POST.get('token')):
        lab_audit(request, f'OTP 실패 · 웹 접속', _target_name(ip), ip.ip, 'fail')
        return JsonResponse({'error': 'OTP 코드가 맞지 않습니다. 여러 번 틀리면 잠시 동안 입력이 막힙니다.'}, status=403)
    grants = _web_grants(request)
    grants[ip.ip] = time.time() + settings.LAB_WEB_GRANT_SECONDS
    request.session[WEB_GRANTS_KEY] = grants
    lab_audit(request, '웹 접속 허용 (OTP 인증)', _target_name(ip), ip.ip, minutes=settings.LAB_WEB_GRANT_SECONDS // 60, port=ip.web_port)
    return JsonResponse({'url': _web_url(request, ip.web_port), 'minutes': settings.LAB_WEB_GRANT_SECONDS // 60})


def lab_web_auth(request, ip):
    """nginx auth_request 전용. 204면 중계, 401이면 nginx가 OTP 화면으로 보낸다. 로그인 화면으로 리다이렉트하지 않는다."""
    from .device_models import check_device

    user = request.user
    if not user.is_authenticated or not user.is_verified():
        return HttpResponse(status=401)
    if not check_device(request, request.path):  # 외부는 승인된 기기만(9443~ 포트는 서버 전체 확인이 안 걸린다)
        return HttpResponse(status=403)
    return HttpResponse(status=204 if ip in _web_grants(request) else 401)


@login_required
@require_POST
def lab_device_ssh(request, pk):
    """OTP → 임시 포트를 열어 장비 IP의 22로 중계(7단계 원격 접속과 같은 중계)."""
    from .lab_relay import RelayError, open_relay

    ip = get_object_or_404(LabDeviceIP.objects.select_related('device'), pk=pk)
    if not check_otp(request.user, request.POST.get('token')):
        lab_audit(request, 'OTP 실패 · SSH', _target_name(ip), ip.ip, 'fail')
        return JsonResponse({'error': 'OTP 코드가 맞지 않습니다. 여러 번 틀리면 잠시 동안 입력이 막힙니다.'}, status=403)
    refusal = None if ip.ssh else '이 IP는 SSH를 쓰지 않도록 등록되어 있습니다.'
    refusal = refusal or relay_target_refusal(ip.ip)
    if refusal:
        lab_audit(request, 'SSH 거부', _target_name(ip), ip.ip, 'fail', reason=refusal)
        return JsonResponse({'error': refusal}, status=409)
    client_ip = request.META.get('HTTP_X_REAL_IP') or request.META.get('REMOTE_ADDR')
    try:
        port = open_relay(client_ip, ip.ip, 22, settings.LAB_RELAY_PORTS, settings.LAB_RELAY_WAIT_SECONDS)
    except (RelayError, ValueError, OSError) as exc:
        lab_audit(request, 'SSH', _target_name(ip), ip.ip, 'fail', error=str(exc))
        return JsonResponse({'error': str(exc) if isinstance(exc, RelayError) else '중계를 시작하지 못했습니다.'}, status=503)
    lab_audit(request, f'SSH (OTP 인증) · {ip.label}', ip.device.name, ip.ip, port=port, relay_to=f'{ip.ip}:22')
    host = request.get_host().split(':')[0]
    return JsonResponse({'proto': 'SSH', 'addr': f'{host}:{port} → {ip.ip}:22',
                         'url': f'installbase-ssh://admin@{host}:{port}/?alias={ip.ip}',  # 설치 프로그램의 InstallbaseLink.vbs가 받는다
                         'command': f'ssh -p {port} -o HostKeyAlias={ip.ip} admin@{host}',
                         'wait': settings.LAB_RELAY_WAIT_SECONDS})
