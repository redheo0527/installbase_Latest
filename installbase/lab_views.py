"""LAB 화면. vCenter 호출은 lab_vcenter에만 둔다."""
import time

from django.conf import settings
from django.db.models import Count, Q
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.clickjacking import xframe_options_sameorigin
from django.views.decorators.http import require_GET, require_POST

from .lab_models import LabAuditLog, LabHost, LabSyncState, LabTask, LabVM, lab_audit
from . import lab_provision as prov
from .lab_vcenter import POWER_ACTIONS, VCenterError, acquire_console, refresh_vm, run_sync, start_power, task_state

STATE_LABELS = {'on': '전원 켜짐', 'off': '전원 꺼짐', 'suspended': '일시중지', 'tpl': '템플릿'}


def _pool_rows(items, depth):
    """[(남은 풀 경로 조각, VM)] → 풀(이름순) 다음 VM 순서의 줄. vCenter 호스트 및 클러스터 보기와 같은 순서."""
    rows, sub = [], {}
    for parts, vm in items:
        if parts:
            sub.setdefault(parts[0], []).append((parts[1:], vm))
    for name in sorted(sub, key=str.lower):
        rows.append({'kind': 'pool', 'name': name, 'depth': depth, 'count': len(sub[name])})
        rows += _pool_rows(sub[name], depth + 1)
    rows += [{'kind': 'vm', 'obj': vm, 'depth': depth} for parts, vm in items if not parts]
    return rows


def _tree():
    """데이터센터 → 클러스터 → ESXi(눌러서 리소스 보기) · 리소스 풀 → VM. 클러스터 밖 ESXi는 그 아래에 VM을 둔다."""
    groups = {}
    for host in LabHost.objects.all():
        groups.setdefault((host.datacenter or 'Datacenter', host.cluster), {'hosts': [], 'vms': []})['hosts'].append(host)
    for vm in LabVM.objects.filter(is_template=False).select_related('host'):
        key = (vm.host.datacenter or 'Datacenter', vm.host.cluster) if vm.host else ('Datacenter', '')
        groups.setdefault(key, {'hosts': [], 'vms': []})['vms'].append(vm)
    tree = []
    for (dc, cluster), g in sorted(groups.items()):
        rows = []
        if cluster:
            rows += [{'kind': 'host', 'obj': h, 'depth': 0} for h in g['hosts']]
            rows += _pool_rows([(tuple(p for p in vm.pool.split('/') if p), vm) for vm in g['vms']], 0)
        else:
            for h in g['hosts']:
                rows.append({'kind': 'host', 'obj': h, 'depth': 0})
                rows += [{'kind': 'vm', 'obj': vm, 'depth': 1} for vm in g['vms'] if vm.host_id == h.pk]
            rows += [{'kind': 'vm', 'obj': vm, 'depth': 0} for vm in g['vms'] if vm.host_id is None]
        tree.append({'datacenter': dc, 'cluster': cluster, 'count': len(g['vms']), 'rows': rows})
    return tree


def _hint(vm):
    if vm.is_template:
        return '템플릿은 전원을 켤 수 없습니다'
    if vm.is_protected:
        return '보호 VM: 접속만 가능'
    if vm.power != 'on':
        return '전원을 켜면 접속할 수 있습니다'
    if vm.tools != 'running' or not vm.ip:
        return 'VMware Tools·IP가 없어 원격 접속 불가 · 콘솔은 가능'
    return '접속할 때마다 OTP 인증'


def power_refusal(vm, action):
    """서버에서 막는 전원 조작이면 (결과, 이유). 보호 VM은 'blocked'로 감사 로그에 남긴다."""
    if vm.is_protected:
        return 'blocked', '보호 VM은 전원을 조작할 수 없습니다.'
    if vm.is_template:
        return 'fail', '템플릿은 전원을 조작할 수 없습니다.'
    if action == 'on' and vm.power == 'on':
        return 'fail', '이미 전원이 켜져 있습니다.'
    if action in ('off', 'reset', 'suspend') and vm.power != 'on':
        return 'fail', '전원이 켜져 있을 때만 할 수 있습니다.'
    if action.startswith('guest_') and (vm.power != 'on' or vm.tools != 'running'):
        return 'fail', 'VMware Tools가 실행 중일 때만 할 수 있습니다.'
    return None


def _task_json(task, **extra):
    return JsonResponse({'id': task.pk, 'label': task.label, 'state': task.state, 'progress': task.progress,
                         'error': task.error, 'done': task.done, 'vm_moid': task.vm_moid, **extra})


@login_required
def lab_vm(request, moid=None):
    if moid:
        selected = get_object_or_404(LabVM.objects.select_related('host'), moid=moid)
    else:
        selected = LabVM.objects.filter(is_template=False).select_related('host').first() or LabVM.objects.first()
    logs = LabAuditLog.objects.select_related('actor')
    state = ''
    if selected:
        logs = logs.filter(target_moid=selected.moid)
        state = 'tpl' if selected.is_template else selected.power
    # 트리에서 VM을 누르면 lab.js가 오른쪽 상세만 받아 바꾼다(페이지 이동 없음)
    partial = request.headers.get('X-Lab-Partial') == '1'
    return render(request, 'lab/_vm_detail.html' if partial else 'lab/vm.html', {
        'tree': [] if partial else _tree(),
        'templates': [] if partial else LabVM.objects.filter(is_template=True),
        'sel': selected,
        'sel_state': state,
        'sel_state_label': STATE_LABELS.get(state, ''),
        'sel_hint': _hint(selected) if selected else '',
        'logs': logs[:8],
        'sync': LabSyncState.current(),
    })


@login_required
def lab_host(request, moid):
    """ESXi 리소스 사용률. VM 화면 오른쪽 자리에 보인다(트리에서 누르면 부분 교체)."""
    host = get_object_or_404(LabHost, moid=moid)
    vms = sorted(LabVM.objects.filter(host=host, is_template=False), key=lambda vm: (vm.power != 'on', vm.name.lower()))
    on = [vm for vm in vms if vm.power == 'on']
    alloc_mem = sum(vm.memory_mb for vm in on)
    partial = request.headers.get('X-Lab-Partial') == '1'
    return render(request, 'lab/_host_detail.html' if partial else 'lab/vm.html', {
        'tree': [] if partial else _tree(),
        'templates': [] if partial else LabVM.objects.filter(is_template=True),
        'host_sel': host,
        'host_vms': vms,
        'host_on': len(on),
        'alloc_cpu': sum(vm.cpu for vm in on),
        'alloc_mem_gb': round(alloc_mem / 1024),
        'alloc_mem_pct': round(alloc_mem * 100 / host.mem_total_mb) if host.mem_total_mb else None,
        'cpu_ghz': (round((host.cpu_used_mhz or 0) / 1000, 1), round(host.cpu_total_mhz / 1000, 1)),
        'mem_gb': (round((host.mem_used_mb or 0) / 1024), round(host.mem_total_mb / 1024)),
        'sync': LabSyncState.current(),
    })


@login_required
@require_POST
def lab_vm_sync(request):
    try:
        data = run_sync()
    except VCenterError as exc:
        lab_audit(request, '인벤토리 동기화', 'vCenter', result='fail', error=str(exc))
        messages.error(request, str(exc))
    else:
        lab_audit(request, '인벤토리 동기화', 'vCenter', hosts=len(data['hosts']), vms=len(data['vms']))
        messages.success(request, f"동기화 완료 · ESXi {len(data['hosts'])}대, VM·템플릿 {len(data['vms'])}개")
    back = request.POST.get('moid')
    if back and LabHost.objects.filter(moid=back).exists():
        return redirect('lab_host', moid=back)
    return redirect('lab_vm_detail', moid=back) if back and LabVM.objects.filter(moid=back).exists() else redirect('lab_vm')


@login_required
@require_POST
def lab_vm_power(request, moid):
    vm = get_object_or_404(LabVM, moid=moid)
    action = request.POST.get('action', '')
    if action not in POWER_ACTIONS:
        return JsonResponse({'error': '알 수 없는 전원 작업입니다.'}, status=400)
    label = POWER_ACTIONS[action][0]
    refusal = power_refusal(vm, action)
    if refusal:
        result, reason = refusal
        lab_audit(request, f'{label} 차단' if result == 'blocked' else f'{label} 거부', vm.name, vm.moid, result, reason=reason)
        return JsonResponse({'error': reason}, status=403 if result == 'blocked' else 409)
    try:
        task_moid = start_power(vm.moid, action)
    except VCenterError as exc:
        lab_audit(request, label, vm.name, vm.moid, 'fail', error=str(exc))
        return JsonResponse({'error': str(exc)}, status=502)
    task = LabTask.objects.create(task_moid=task_moid or '', action=action, label=label, vm_moid=vm.moid, vm_name=vm.name,
                                  actor=request.user if request.user.is_authenticated else None)
    if not task_moid:  # Guest 종료·재부팅: 요청만 보내고 끝난다. 실제 상태는 잠시 뒤 동기화로 반영된다
        task.state, task.progress, task.finished_at = 'success', 100, timezone.now()
        task.save()
    lab_audit(request, label, vm.name, vm.moid, task=task.pk)
    return _task_json(task)


@login_required
@require_GET
def lab_task(request, pk):
    task = get_object_or_404(LabTask, pk=pk)
    if task.done:
        return _task_json(task)
    try:
        info = task_state(task.task_moid)
    except VCenterError as exc:
        return _task_json(task, warning=str(exc))  # 일시적 통신 오류는 다음 조회 때 다시 본다
    task.progress = info['progress'] if info['state'] != 'success' else 100
    if info['state'] in ('success', 'error'):
        task.state, task.error, task.finished_at = info['state'], info['error'], timezone.now()
    if task.state == 'success' and task.action in CREATE_ACTIONS and info.get('result'):
        task.vm_moid = info['result']  # 이제부터 새로 만든 VM·템플릿을 가리킨다
        if task.action == 'create_power_on':  # CreateVM에는 전원 켜기 옵션이 없어 이어서 켠다
            try:
                task.task_moid = start_power(task.vm_moid, 'on')
                task.action, task.state, task.progress, task.finished_at = 'create', 'running', 99, None
            except VCenterError as exc:
                task.action, task.error = 'create', f'VM은 만들었지만 전원을 켜지 못했습니다: {exc}'
    task.save()
    if task.state == 'error':
        lab_audit(request, f'{task.label} 실패', task.vm_name, task.vm_moid, 'fail', error=task.error, task=task.pk)
    elif task.state == 'success':
        if task.action in CREATE_ACTIONS:
            lab_audit(request, f'{task.label} 완료', task.vm_name, task.vm_moid, task=task.pk)
        try:
            refresh_vm(task.vm_moid)
        except VCenterError:
            pass  # 작업은 끝났다. 화면 값은 다음 5분 동기화 때 맞춰진다
    return _task_json(task)


# ── 생성 · 템플릿 (4단계) ────────────────────────────────────────────────
# 성공하면 Task가 가리키는 VM을 새로 만든 것으로 바꾸고 인벤토리에 넣는다
CREATE_LABELS = {'clone': 'VM 생성 (템플릿 복제)', 'create': 'VM 생성 (ISO)', 'create_power_on': 'VM 생성 (ISO)',
                 'clone_tpl': '템플릿 만들기 (복제)'}
CREATE_ACTIONS = set(CREATE_LABELS)
TEMPLATE_ACTIONS = {'to_template': '템플릿으로 변환', 'to_vm': 'VM으로 되돌리기', 'clone_tpl': '템플릿 만들기 (복제)'}


@login_required
def lab_create(request):
    if request.method == 'POST':
        return _create_submit(request)
    try:
        opts, error = prov.get_options(refresh=request.GET.get('refresh') == '1'), ''
    except VCenterError as exc:
        opts, error = None, str(exc)
    templates = LabVM.objects.filter(is_template=True, is_protected=False)
    pick = request.GET.get('tpl', '')
    return render(request, 'lab/create.html', {
        'opts': opts, 'error': error, 'templates': templates,
        'hosts': LabHost.objects.annotate(vm_count=Count('vms', filter=Q(vms__is_template=False))),
        'mode': 'iso' if request.GET.get('mode') == 'iso' or (not templates and not pick) else 'tpl',
        'pick': pick if templates.filter(moid=pick).exists() else (templates[0].moid if templates else ''),
        'guest_os': prov.GUEST_OS, 'scsi': prov.SCSI, 'nic': prov.NIC, 'provisioning': prov.PROVISIONING,
        'cpu_choices': prov.CPU_CHOICES, 'mem_choices': prov.MEM_CHOICES,
        'max_cpu': prov.MAX_CPU, 'max_mem': prov.MAX_MEM_GB, 'min_disk': prov.MIN_DISK_GB, 'max_disk': prov.MAX_DISK_GB,
    })


def _create_submit(request):
    try:
        opts = prov.get_options()
    except VCenterError as exc:
        return JsonResponse({'error': str(exc)}, status=502)
    clean, errors = prov.validate(request.POST, opts)
    if errors:
        lab_audit(request, 'VM 생성 거부', clean['name'] or '(이름 없음)', result='fail', errors=errors)
        return JsonResponse({'errors': errors}, status=400)
    from_tpl = clean['mode'] == 'tpl'
    action = 'clone' if from_tpl else ('create_power_on' if clean['power_on'] else 'create')
    label = CREATE_LABELS[action]
    detail = {'host': clean['host_name'], 'datastore': clean['datastore'], 'cpu': clean['cpu'], 'mem_gb': clean['mem'],
              'disk_gb': clean['disk'], 'network': clean['network_name'], 'power_on': clean['power_on'],
              'source': clean['source_name'] if from_tpl else clean['iso']}
    try:
        task_moid = prov.start_clone(clean) if from_tpl else prov.start_create_iso(clean)
    except VCenterError as exc:
        lab_audit(request, label, clean['name'], result='fail', error=str(exc), **detail)
        return JsonResponse({'error': str(exc)}, status=502)
    task = LabTask.objects.create(task_moid=task_moid, action=action, label=label, vm_moid=clean.get('source', ''),
                                  vm_name=clean['name'], actor=request.user)
    lab_audit(request, f'{label} 시작', clean['name'], task=task.pk, **detail)
    return _task_json(task)


def template_refusal(vm, action):
    if vm.is_protected:
        return 'blocked', '보호 VM은 템플릿 작업을 할 수 없습니다.'
    if action == 'to_vm':
        if not vm.is_template:
            return 'fail', '템플릿만 VM으로 되돌릴 수 있습니다.'
        if not vm.host_id:
            return 'fail', '템플릿이 있는 ESXi를 알 수 없습니다. 동기화한 뒤 다시 시도하세요.'
        return None
    if vm.is_template:
        return 'fail', '이미 템플릿입니다.'
    if action == 'to_template' and vm.power != 'off':
        return 'fail', '전원을 끈 뒤 템플릿으로 변환할 수 있습니다.'
    return None


def _start_template_action(vm, action, name):
    """vCenter Task moid. 변환(MarkAs…)은 바로 끝나서 빈 값."""
    if action == 'clone_tpl':
        return prov.start_clone_template(vm.moid, name)
    if action == 'to_template':
        prov.mark_template(vm.moid)
    else:
        prov.mark_vm(vm.moid, vm.host.moid)
    return ''


@login_required
@require_POST
def lab_vm_template(request, moid):
    vm = get_object_or_404(LabVM.objects.select_related('host'), moid=moid)
    action = request.POST.get('action', '')
    if action not in TEMPLATE_ACTIONS:
        return JsonResponse({'error': '알 수 없는 템플릿 작업입니다.'}, status=400)
    label = TEMPLATE_ACTIONS[action]
    refusal = template_refusal(vm, action)
    name = (request.POST.get('name') or '').strip() if action == 'clone_tpl' else ''
    if not refusal and action == 'clone_tpl' and (msg := prov.check_name(name)):
        refusal = 'fail', msg
    if refusal:
        result, reason = refusal
        lab_audit(request, f'{label} 차단' if result == 'blocked' else f'{label} 거부', vm.name, vm.moid, result, reason=reason)
        return JsonResponse({'error': reason}, status=403 if result == 'blocked' else 409)
    try:
        task_moid = _start_template_action(vm, action, name)
    except VCenterError as exc:
        lab_audit(request, label, vm.name, vm.moid, 'fail', error=str(exc))
        return JsonResponse({'error': str(exc)}, status=502)
    task = LabTask.objects.create(task_moid=task_moid, action=action, label=label, vm_moid=vm.moid,
                                  vm_name=name or vm.name, actor=request.user)
    if not task_moid:
        task.state, task.progress, task.finished_at = 'success', 100, timezone.now()
        task.save()
        try:
            refresh_vm(vm.moid)
        except VCenterError:
            pass  # 변환은 끝났다. 화면 값은 다음 동기화 때 맞춰진다
    lab_audit(request, label, vm.name, vm.moid, task=task.pk, **({'new_name': name} if name else {}))
    return _task_json(task)


# ── 설정 수정 (5단계) ─────────────────────────────────────────────────────
def edit_refusal(vm):
    if vm.is_protected:
        return 'blocked', '보호 VM은 설정을 바꿀 수 없습니다.'
    if vm.is_template:
        return 'fail', '템플릿은 설정을 바꿀 수 없습니다. VM으로 되돌린 뒤 바꾸세요.'
    return None


def _edit_detail(ch):
    """감사 로그에 남길 바뀐 값(사람이 읽는 형태)."""
    out = {k: ch[k] for k in ('name', 'cpu', 'new_disk', 'cdrom') if k in ch}
    if 'mem_mb' in ch:
        out['mem_gb'] = ch['mem_mb'] / 1024
    if 'annotation' in ch:
        out['annotation'] = '변경'
    if 'disks' in ch:
        out['disks_gb'] = {str(k): v for k, v in ch['disks'].items()}
    if 'nics' in ch:
        out['networks'] = [name for _, name in ch['nics'].values()]
    return out


@login_required
def lab_vm_edit(request, moid):
    vm = get_object_or_404(LabVM, moid=moid)
    refusal = edit_refusal(vm)
    if request.method == 'POST':
        return _edit_submit(request, vm, refusal)
    ctx = {'vm': vm, 'error': refusal[1] if refusal else ''}
    if not refusal:
        try:
            ctx.update(cur=prov.load_config(vm.moid), opts=prov.get_options(), max_cpu=prov.MAX_CPU,
                       max_mem=prov.MAX_MEM_GB, max_disk=prov.MAX_DISK_GB)
            ctx['cur']['mem_gb'] = ctx['cur']['mem_mb'] / 1024
        except VCenterError as exc:
            ctx['error'] = str(exc)
    return render(request, 'lab/_edit.html', ctx)


def _edit_submit(request, vm, refusal):
    action = request.POST.get('action', 'apply')
    label = 'VMware Tools 설치 이미지 마운트' if action == 'tools' else '설정 수정'
    if not refusal and action == 'tools' and (vm.power != 'on'):
        refusal = 'fail', '전원이 켜진 VM에만 마운트할 수 있습니다.'
    if refusal:
        result, reason = refusal
        lab_audit(request, f'{label} 차단' if result == 'blocked' else f'{label} 거부', vm.name, vm.moid, result, reason=reason)
        return JsonResponse({'error': reason}, status=403 if result == 'blocked' else 409)
    if action == 'tools':
        try:
            prov.mount_tools(vm.moid)
        except VCenterError as exc:
            lab_audit(request, label, vm.name, vm.moid, 'fail', error=str(exc))
            return JsonResponse({'error': str(exc)}, status=502)
        lab_audit(request, label, vm.name, vm.moid)
        return JsonResponse({'message': 'VMware Tools 설치 이미지를 CD/DVD에 넣었습니다. 게스트 OS에서 설치하세요.'})
    try:
        task_moid, ch = prov.start_edit(vm.moid, request.POST, prov.get_options())
    except prov.EditInvalid as exc:
        lab_audit(request, f'{label} 거부', vm.name, vm.moid, 'fail', errors=exc.args[0])
        return JsonResponse({'errors': exc.args[0]}, status=400)
    except VCenterError as exc:
        lab_audit(request, label, vm.name, vm.moid, 'fail', error=str(exc))
        return JsonResponse({'error': str(exc)}, status=502)
    task = LabTask.objects.create(task_moid=task_moid, action='reconfig', label=label, vm_moid=vm.moid,
                                  vm_name=ch.get('name', vm.name), actor=request.user)
    lab_audit(request, label, vm.name, vm.moid, task=task.pk, **_edit_detail(ch))
    return _task_json(task)


# ── 웹 콘솔 (6단계) ──────────────────────────────────────────────────────
MKS_KEY = 'lab_mks'  # 세션에 {티켓: {'host': ESXi IP, 'exp': epoch, 'moid': VM}}


def console_refusal(vm):
    # 전원은 동기화 사본이 늦을 수 있어 vCenter 응답(InvalidState)으로 판단한다
    return '템플릿은 콘솔에 접속할 수 없습니다.' if vm.is_template else None


@login_required
@xframe_options_sameorigin  # LAB 화면의 콘솔 탭(iframe)에서 연다
def lab_console(request, moid):
    vm = get_object_or_404(LabVM.objects.select_related('host'), moid=moid)
    return render(request, 'lab/console.html', {'vm': vm, 'refusal': console_refusal(vm)})


@login_required
@require_POST
def lab_console_ticket(request, moid):
    """접속(재연결 포함)마다 OTP를 받고 vCenter에서 새 일회용 티켓을 받는다."""
    vm = get_object_or_404(LabVM, moid=moid)
    if not check_otp(request.user, request.POST.get('token')):
        lab_audit(request, 'OTP 실패 · 콘솔', vm.name, vm.moid, 'fail')
        return JsonResponse({'error': 'OTP 코드가 맞지 않습니다. 여러 번 틀리면 잠시 동안 입력이 막힙니다.'}, status=403)
    refusal = console_refusal(vm)
    if refusal:
        lab_audit(request, '콘솔 접속 거부', vm.name, vm.moid, 'fail', reason=refusal)
        return JsonResponse({'error': refusal}, status=409)
    try:
        t = acquire_console(vm.moid)
    except VCenterError as exc:
        lab_audit(request, '콘솔 접속', vm.name, vm.moid, 'fail', error=str(exc))
        return JsonResponse({'error': str(exc)}, status=502)
    now = time.time()
    tickets = {k: v for k, v in request.session.get(MKS_KEY, {}).items() if v['exp'] > now}
    tickets[t['ticket']] = {'host': t['host'], 'exp': now + settings.LAB_MKS_TICKET_SECONDS, 'moid': vm.moid}
    request.session[MKS_KEY] = tickets
    lab_audit(request, '콘솔 접속 (OTP 인증)', vm.name, vm.moid)
    origin = settings.LAB_MKS_ORIGIN or f'wss://{request.get_host()}'
    return JsonResponse({'url': f"{origin}/lab/mks/{t['ticket']}"})


def lab_mks_auth(request):
    """nginx auth_request 전용. 이 세션이 받은 티켓이면 한 번만 204 + ESXi 주소 헤더, 아니면 401."""
    from .device_models import check_device

    user = request.user
    if not user.is_authenticated or not user.is_verified():
        return HttpResponse(status=401)
    if not check_device(request, request.headers.get('X-Original-URI', '')):  # 외부는 승인된 기기만(이 위치는 서버 전체 확인이 안 걸린다)
        return HttpResponse(status=403)
    ticket = request.headers.get('X-Original-URI', '').rsplit('/', 1)[-1]
    tickets = request.session.get(MKS_KEY, {})
    info = tickets.pop(ticket, None)
    if not info or info['exp'] < time.time():
        return HttpResponse(status=401)
    request.session[MKS_KEY] = tickets
    response = HttpResponse(status=204)
    response['X-Lab-Mks-Host'] = info['host']
    return response


# ── 원격 접속(SSH·RDP) · 임시 포트 중계 ──────────────────────────────────────
def remote_refusal(vm):
    if vm.is_template:
        return '템플릿은 원격 접속할 수 없습니다.'
    if vm.power != 'on':
        return '전원이 켜진 VM만 원격 접속할 수 있습니다.'
    if vm.tools != 'running' or not vm.ip:
        return 'VMware Tools가 실행 중이고 IP가 보이는 VM만 원격 접속할 수 있습니다. 콘솔을 쓰세요.'
    return None


def relay_target_refusal(ip):
    """중계 대상 IP 검사. IP는 게스트가 VMware Tools로 알려 주는 값이라 믿지 않는다."""
    import ipaddress

    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return '대상 IP를 알 수 없습니다.'
    if ip in settings.LAB_RELAY_DENY or not any(addr in ipaddress.ip_network(n) for n in settings.LAB_RELAY_NETWORKS):
        return f'{ip}는 원격 접속을 중계할 수 없는 주소입니다.'
    return None


@login_required
@require_POST
def lab_vm_remote(request, moid):
    """OTP → vCenter에서 IP 다시 확인 → 임시 포트를 열어 VM의 22(Linux)·3389(Windows)로 중계."""
    from .lab_relay import RelayError, open_relay

    vm = get_object_or_404(LabVM, moid=moid)
    if not check_otp(request.user, request.POST.get('token')):
        lab_audit(request, 'OTP 실패 · 원격 접속', vm.name, vm.moid, 'fail')
        return JsonResponse({'error': 'OTP 코드가 맞지 않습니다. 여러 번 틀리면 잠시 동안 입력이 막힙니다.'}, status=403)
    try:
        vm = refresh_vm(vm.moid)  # 동기화 사본(5분)은 IP·전원이 늦을 수 있다
    except VCenterError as exc:
        lab_audit(request, '원격 접속', vm.name, vm.moid, 'fail', error=str(exc))
        return JsonResponse({'error': str(exc)}, status=502)
    refusal = remote_refusal(vm) or relay_target_refusal(vm.ip)
    if refusal:
        lab_audit(request, '원격 접속 거부', vm.name, vm.moid, 'fail', reason=refusal, ip=vm.ip)
        return JsonResponse({'error': refusal}, status=409)
    rdp = vm.is_windows
    target_port = 3389 if rdp else 22
    client_ip = request.META.get('HTTP_X_REAL_IP') or request.META.get('REMOTE_ADDR')
    try:
        port = open_relay(client_ip, vm.ip, target_port, settings.LAB_RELAY_PORTS, settings.LAB_RELAY_WAIT_SECONDS)
    except (RelayError, ValueError, OSError) as exc:
        lab_audit(request, '원격 접속', vm.name, vm.moid, 'fail', error=str(exc))
        return JsonResponse({'error': str(exc) if isinstance(exc, RelayError) else '중계를 시작하지 못했습니다.'}, status=503)
    proto = 'RDP' if rdp else 'SSH'
    lab_audit(request, f'원격 접속 (OTP 인증) · {proto}', vm.name, vm.moid, port=port, relay_to=f'{vm.ip}:{target_port}')
    host = request.get_host().split(':')[0]
    # 포트가 매번 달라 known_hosts가 꼬이지 않게 호스트 키는 VM IP 이름으로 기억시킨다
    command = f'mstsc /v:{host}:{port}' if rdp else f'ssh -p {port} -o HostKeyAlias={vm.ip} root@{host}'
    return JsonResponse({'proto': proto, 'addr': f'{host}:{port} → {vm.ip}:{target_port}',
                         'url': f'installbase-rdp://{host}:{port}/' if rdp else f'installbase-ssh://root@{host}:{port}/?alias={vm.ip}',
                         'command': command,
                         'wait': settings.LAB_RELAY_WAIT_SECONDS})


# ── OTP (물리 장비 화면 lab_device_views도 쓴다) ──────────────────────────────


def check_otp(user, token):
    """접속 버튼마다 받는 Google OTP 6자리. 백업 코드(StaticDevice)는 받지 않는다. 연속 실패 제한은 django-otp가 기기별로 한다."""
    from django_otp.plugins.otp_totp.models import TOTPDevice

    token = (token or '').strip()
    if len(token) != 6 or not token.isdigit():
        return False
    return any(device.verify_token(token) for device in TOTPDevice.objects.devices_for_user(user, confirmed=True))
