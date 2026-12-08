"""vCenter 6.7 통신(pyVmomi). 화면 코드는 이 모듈만 부르고 pyVmomi를 직접 쓰지 않는다."""
import re
import ssl
from contextlib import contextmanager

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .lab_models import LabHost, LabSyncState, LabVM


class VCenterError(Exception):
    """사용자에게 그대로 보여 줘도 되는 vCenter 오류."""


class _TLSNameContext(ssl.SSLContext):
    # vCenter 인증서에는 이름(settings.LAB_VCENTER_TLS_NAME)만 있고 IP가 없다. IP로 접속하되 그 이름으로 검증한다(검증은 끄지 않음)
    tls_name = None

    def wrap_socket(self, sock, *args, **kwargs):
        kwargs['server_hostname'] = self.tls_name
        return super().wrap_socket(sock, *args, **kwargs)


def _ssl_context():
    ctx = _TLSNameContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.load_verify_locations(cafile=settings.LAB_VCENTER_CA_FILE)
    ctx.tls_name = settings.LAB_VCENTER_TLS_NAME
    return ctx


@contextmanager
def vcenter():
    from pyVim.connect import Disconnect, SmartConnect
    from pyVmomi import vim

    if not settings.LAB_VCENTER_USER:
        raise VCenterError('vCenter 계정이 설정되지 않았습니다 (local_settings.LAB_VCENTER_USER).')
    try:
        si = SmartConnect(host=settings.LAB_VCENTER_ADDRESS, user=settings.LAB_VCENTER_USER,
                          pwd=settings.LAB_VCENTER_PASSWORD, sslContext=_ssl_context(), connectionPoolTimeout=30)
    except vim.fault.InvalidLogin:
        raise VCenterError('vCenter 로그인 실패: 계정 또는 비밀번호를 확인하세요.') from None
    except ssl.SSLError as exc:
        raise VCenterError(f'vCenter 인증서 검증 실패: {exc.reason or exc}') from None
    except OSError as exc:
        raise VCenterError(f'vCenter에 연결할 수 없습니다: {exc}') from None
    try:
        yield si
    finally:
        Disconnect(si)


def _collect(content, vimtype, props):
    from pyVmomi import vmodl

    pc = vmodl.query.PropertyCollector
    view = content.viewManager.CreateContainerView(content.rootFolder, [vimtype], True)
    try:
        spec = pc.FilterSpec(
            objectSet=[pc.ObjectSpec(obj=view, skip=True, selectSet=[
                pc.TraversalSpec(name='view', path='view', skip=False, type=type(view))])],
            propSet=[pc.PropertySpec(type=vimtype, pathSet=props)],
        )
        return [(o.obj, {p.name: p.val for p in o.propSet}) for o in content.propertyCollector.RetrieveContents([spec])]
    finally:
        view.Destroy()


def _pct(used, total):
    return min(100, round(used * 100 / total)) if used is not None and total else None


def _ancestor(obj, vimtype):
    while obj is not None and not isinstance(obj, vimtype):
        obj = getattr(obj, 'parent', None)
    return obj


POWER = {'poweredOn': 'on', 'poweredOff': 'off', 'suspended': 'suspended'}
HW_VERSION = {'vmx-14': 'ESXi 6.7', 'vmx-13': 'ESXi 6.5', 'vmx-11': 'ESXi 6.0', 'vmx-10': 'ESXi 5.5'}
DS_IN_PATH = re.compile(r'^\[([^\]]+)\]')


def tools_state(running_status, tools_status):
    if running_status == 'guestToolsRunning':
        return 'running'
    return 'missing' if tools_status == 'toolsNotInstalled' else 'stopped'


def _devices(devices, vim):
    """디스크 합계, 데이터스토어, 하드웨어 표 줄."""
    rows, disk_kb, stores = [], 0, []
    for dev in devices or []:
        label = dev.deviceInfo.label if dev.deviceInfo else type(dev).__name__
        if isinstance(dev, vim.vm.device.VirtualDisk):
            disk_kb += dev.capacityInKB
            path = getattr(dev.backing, 'fileName', '') or ''
            ds = (DS_IN_PATH.match(path) or [None, ''])[1]
            if ds and ds not in stores:
                stores.append(ds)
            thin = 'Thin' if getattr(dev.backing, 'thinProvisioned', False) else 'Thick'
            rows.append([label, f'{dev.capacityInKB // (1024 * 1024)} GB · {thin} · {ds}'])
        elif isinstance(dev, vim.vm.device.VirtualEthernetCard):
            net = getattr(dev.backing, 'deviceName', None) or (dev.deviceInfo.summary if dev.deviceInfo else '')
            adapter = type(dev).__name__.rsplit('.', 1)[-1].replace('Virtual', '')  # vim.vm.device.VirtualVmxnet3 → Vmxnet3
            rows.append([label, f'{net} · {adapter}'])
        elif isinstance(dev, vim.vm.device.VirtualCdrom):
            # 꺼진 VM은 connected가 늘 False라 '켤 때 연결'(startConnected)도 본다
            connected = dev.connectable and (dev.connectable.connected or dev.connectable.startConnected)
            iso = getattr(dev.backing, 'fileName', '')
            rows.append([label, iso if connected and iso else '연결 안 함'])
    return rows, round(disk_kb / (1024 * 1024)), stores


HOST_PROPS = [
    'name', 'parent', 'datastore', 'summary.quickStats.overallCpuUsage', 'summary.quickStats.overallMemoryUsage',
    'summary.hardware.cpuMhz', 'summary.hardware.numCpuCores', 'summary.hardware.numCpuPkgs', 'summary.hardware.numCpuThreads',
    'summary.hardware.memorySize', 'summary.hardware.vendor', 'summary.hardware.model', 'summary.hardware.cpuModel',
    'summary.config.product.fullName', 'runtime.connectionState', 'runtime.inMaintenanceMode', 'runtime.bootTime']


def _host_record(obj, p, stores, vim):
    mhz = p.get('summary.hardware.cpuMhz') or 0
    cores = p.get('summary.hardware.numCpuCores') or 0
    mem_mb = (p.get('summary.hardware.memorySize') or 0) // (1024 * 1024)
    cpu_used, mem_used = p.get('summary.quickStats.overallCpuUsage'), p.get('summary.quickStats.overallMemoryUsage')
    parent = p.get('parent')
    dc = _ancestor(parent, vim.Datacenter)
    state = 'maintenance' if p.get('runtime.inMaintenanceMode') else str(p.get('runtime.connectionState') or '')
    return {
        'moid': obj._moId, 'name': p['name'],
        'cluster': parent.name if isinstance(parent, vim.ClusterComputeResource) else '',
        'datacenter': dc.name if dc else '',
        'cpu_pct': _pct(cpu_used, mhz * cores), 'mem_pct': _pct(mem_used, mem_mb),
        'cpu_used_mhz': cpu_used, 'cpu_total_mhz': mhz * cores, 'mem_used_mb': mem_used, 'mem_total_mb': mem_mb,
        'cpu_threads': p.get('summary.hardware.numCpuThreads') or cores, 'state': state, 'boot_time': p.get('runtime.bootTime'),
        'info': [['제조사 · 모델', f"{p.get('summary.hardware.vendor') or ''} {p.get('summary.hardware.model') or ''}".strip()],
                 ['CPU', p.get('summary.hardware.cpuModel') or ''],
                 ['소켓 · 코어 · 스레드', f"{p.get('summary.hardware.numCpuPkgs') or 0} · {cores} · {p.get('summary.hardware.numCpuThreads') or 0}"],
                 ['버전', p.get('summary.config.product.fullName') or '']],
        'storage': sorted((stores[d._moId] for d in p.get('datastore') or [] if d._moId in stores), key=lambda x: x['name']),
    }


def _pool_paths(content, vim):
    """리소스 풀 moid → 클러스터(호스트) 기준 경로. 클러스터 바로 아래 기본 풀은 ''."""
    pools = {o._moId: (p['name'], p['parent']) for o, p in _collect(content, vim.ResourcePool, ['name', 'parent'])}

    def path(moid):
        name, parent = pools[moid]
        if parent is None or parent._moId not in pools:
            return ''
        head = path(parent._moId)
        return f'{head}/{name}' if head else name

    return {m: path(m) for m in pools}


def _pool_path(rp, vim):
    """VM 하나만 읽을 때(refresh_vm)의 리소스 풀 경로."""
    names = []
    while isinstance(rp, vim.ResourcePool) and isinstance(rp.parent, vim.ResourcePool):
        names.insert(0, rp.name)
        rp = rp.parent
    return '/'.join(names)


def fetch_inventory(si):
    from pyVmomi import vim

    content = si.RetrieveContent()
    stores = {}
    for obj, p in _collect(content, vim.Datastore, ['name', 'summary.capacity', 'summary.freeSpace']):
        cap, free = p.get('summary.capacity') or 0, p.get('summary.freeSpace') or 0
        stores[obj._moId] = {'name': p['name'], 'cap_gb': round(cap / 1024 ** 3), 'free_gb': round(free / 1024 ** 3),
                             'pct': _pct(cap - free, cap) or 0}
    raw_hosts = _collect(content, vim.HostSystem, HOST_PROPS)
    hosts = [_host_record(obj, p, stores, vim) for obj, p in raw_hosts]
    host_mhz = {obj._moId: p.get('summary.hardware.cpuMhz') or 0 for obj, p in raw_hosts}
    pools = _pool_paths(content, vim)
    vms = [_vm_record(obj, p, host_mhz, vim, pools) for obj, p in _collect(content, vim.VirtualMachine, VM_PROPS)]
    return {'hosts': hosts, 'vms': vms}


VM_PROPS = [
    'name', 'config.template', 'config.guestFullName', 'config.hardware.numCPU', 'config.hardware.memoryMB',
    'config.hardware.device', 'config.annotation', 'config.version', 'runtime.powerState', 'runtime.host',
    'guest.toolsRunningStatus', 'guest.toolsStatus', 'guest.ipAddress', 'guest.guestFamily',
    'summary.quickStats.overallCpuUsage', 'summary.quickStats.guestMemoryUsage', 'resourcePool']


def _vm_record(obj, p, host_mhz, vim, pools=None):
    host = p.get('runtime.host')
    cpu = p.get('config.hardware.numCPU') or 0
    mem = p.get('config.hardware.memoryMB') or 0
    on = p.get('runtime.powerState') == 'poweredOn'
    rows, disk_gb, stores = _devices(p.get('config.hardware.device'), vim)
    version = p.get('config.version') or ''
    guest_os = p.get('config.guestFullName') or ''
    return {
        'moid': obj._moId, 'name': p['name'], 'host_moid': host._moId if host else None,
        'is_template': bool(p.get('config.template')), 'power': POWER.get(p.get('runtime.powerState'), 'off'),
        'guest_os': guest_os, 'guest_family': p.get('guest.guestFamily') or '',
        'tools': tools_state(p.get('guest.toolsRunningStatus'), p.get('guest.toolsStatus')),
        'ip': p.get('guest.ipAddress') or '', 'cpu': cpu, 'memory_mb': mem, 'disk_gb': disk_gb,
        'datastores': ', '.join(stores),
        'cpu_pct': _pct(p.get('summary.quickStats.overallCpuUsage'), cpu * host_mhz.get(host._moId if host else '', 0)) if on else None,
        'mem_pct': _pct(p.get('summary.quickStats.guestMemoryUsage'), mem) if on else None,
        'annotation': p.get('config.annotation') or '',
        'pool': (pools.get(rp._moId, '') if pools is not None else _pool_path(rp, vim)) if (rp := p.get('resourcePool')) else '',
        'hardware': [['Guest OS', guest_os], ['vCPU', str(cpu)], ['메모리', f'{mem // 1024} GB' if mem % 1024 == 0 else f'{mem} MB'],
                     *rows, ['호환성', f'{HW_VERSION.get(version, version)} ({version})' if version in HW_VERSION else version]],
    }


def _save_vm(v, hosts_by_moid, already_protected):
    fields = {k: val for k, val in v.items() if k not in ('moid', 'host_moid')}
    fields['host'] = hosts_by_moid.get(v['host_moid'])
    fields['is_protected'] = v['name'] in settings.LAB_PROTECTED_VM_NAMES or v['moid'] in already_protected
    return LabVM.objects.update_or_create(moid=v['moid'], defaults=fields)[0]


@transaction.atomic
def save_inventory(data):
    hosts = {}
    for h in data['hosts']:
        hosts[h['moid']], _ = LabHost.objects.update_or_create(moid=h['moid'], defaults={k: v for k, v in h.items() if k != 'moid'})
    LabHost.objects.exclude(moid__in=hosts).delete()

    already_protected = set(LabVM.objects.filter(is_protected=True).values_list('moid', flat=True))
    for v in data['vms']:
        _save_vm(v, hosts, already_protected)
    # vSphere에서 지운 VM은 사본에서도 지운다(LAB에는 삭제 기능이 없다)
    LabVM.objects.exclude(moid__in=[v['moid'] for v in data['vms']]).delete()


def run_sync():
    """vCenter에서 읽어 DB에 저장한다. 실패하면 상태에 오류를 남기고 VCenterError를 올린다."""
    state = LabSyncState.current()
    try:
        with vcenter() as si:
            data = fetch_inventory(si)
        save_inventory(data)
    except VCenterError as exc:
        state.ok, state.error = False, str(exc)
        state.save()
        raise
    except Exception as exc:  # pyVmomi 오류 종류가 많아 한곳에서 받아 기록한다
        state.ok, state.error = False, f'{type(exc).__name__}: {exc}'
        state.save()
        raise VCenterError(f'동기화 실패: {state.error}') from exc
    state.synced_at, state.ok, state.error = timezone.now(), True, ''
    state.save()
    return data


# 키: (화면 이름, VirtualMachine 메서드). Guest 종료·재부팅은 vCenter Task 없이 요청만 보낸다
POWER_ACTIONS = {
    'on': ('전원 켜기', 'PowerOnVM_Task'),
    'off': ('전원 끄기', 'PowerOffVM_Task'),
    'reset': ('재시작', 'ResetVM_Task'),
    'suspend': ('일시중지', 'SuspendVM_Task'),
    'guest_shutdown': ('Guest 종료', 'ShutdownGuest'),
    'guest_reboot': ('Guest 재부팅', 'RebootGuest'),
}


def _fault_message(exc):
    from pyVmomi import vim, vmodl

    if isinstance(exc, vim.fault.InvalidPowerState):
        return '현재 전원 상태에서는 할 수 없습니다. 동기화한 뒤 다시 시도하세요.'
    if isinstance(exc, vim.fault.ToolsUnavailable):
        return 'VMware Tools가 응답하지 않습니다.'
    if isinstance(exc, vim.fault.DuplicateName):
        return '같은 이름의 VM·템플릿이 이미 있습니다.'
    if isinstance(exc, vim.fault.FileAlreadyExists):
        return '데이터스토어에 같은 이름의 폴더가 이미 있습니다. 다른 이름을 쓰세요.'
    if isinstance(exc, vim.fault.NoPermission):
        return 'vCenter 계정에 이 작업 권한이 없습니다.'
    if isinstance(exc, vmodl.fault.ManagedObjectNotFound):
        return 'vCenter에서 대상을 찾을 수 없습니다. 동기화하세요.'
    return getattr(exc, 'msg', None) or str(exc)


def start_power(moid, action):
    """전원 작업을 시작하고 vCenter Task moid를 돌려준다. Task가 없는 Guest 작업은 None."""
    from pyVmomi import vim, vmodl

    with vcenter() as si:
        try:
            task = getattr(vim.VirtualMachine(moid, si._stub), POWER_ACTIONS[action][1])()
        except vmodl.MethodFault as exc:
            raise VCenterError(_fault_message(exc)) from None
    return task._moId if task is not None else None


def task_state(task_moid):
    """{'state': queued|running|success|error, 'progress': 0-100, 'error': 문구, 'result': 새 VM moid(생성 작업)}"""
    from pyVmomi import vim, vmodl

    with vcenter() as si:
        try:
            info = vim.Task(task_moid, si._stub).info
        except vmodl.MethodFault as exc:
            raise VCenterError(_fault_message(exc)) from None
        return {'state': str(info.state), 'progress': info.progress or 0,
                'error': info.error.localizedMessage if info.error else '', 'result': getattr(info.result, '_moId', '')}


def refresh_vm(moid):
    """VM 하나만 vCenter에서 다시 읽어 DB에 저장한다(전원 작업 직후 화면 갱신용)."""
    from pyVmomi import vim, vmodl

    pc = vmodl.query.PropertyCollector
    with vcenter() as si:
        vm = vim.VirtualMachine(moid, si._stub)
        spec = pc.FilterSpec(objectSet=[pc.ObjectSpec(obj=vm, skip=False)],
                             propSet=[pc.PropertySpec(type=vim.VirtualMachine, pathSet=VM_PROPS)])
        try:
            result = si.RetrieveContent().propertyCollector.RetrieveContents([spec])
        except vmodl.MethodFault as exc:
            raise VCenterError(_fault_message(exc)) from None
        props = {x.name: x.val for x in result[0].propSet}
        host = props.get('runtime.host')
        host_mhz = {host._moId: host.summary.hardware.cpuMhz} if host else {}
        record = _vm_record(vm, props, host_mhz, vim)
    hosts = {h.moid: h for h in LabHost.objects.all()}
    protected = set(LabVM.objects.filter(moid=moid, is_protected=True).values_list('moid', flat=True))
    return _save_vm(record, hosts, protected)


def acquire_console(moid):
    """WebMKS 일회용 티켓. {'host': ESXi IP, 'ticket': 티켓}. 브라우저에는 ESXi IP를 주지 않고 nginx가 중계한다."""
    import ipaddress

    from pyVmomi import vim, vmodl

    with vcenter() as si:
        try:
            t = vim.VirtualMachine(moid, si._stub).AcquireTicket('webmks')
        except vim.fault.InvalidState:
            raise VCenterError('전원이 켜진 VM만 콘솔에 접속할 수 있습니다.') from None
        except vmodl.MethodFault as exc:
            raise VCenterError(_fault_message(exc)) from None
    host = t.host or (t.url or '').split('//')[-1].split(':')[0].split('/')[0]
    try:
        ipaddress.IPv4Address(host)  # nginx가 이 값으로 바로 접속한다. IP가 아니면 받지 않는다
    except ValueError:
        raise VCenterError(f'ESXi 주소를 알 수 없습니다: {host}') from None
    if not re.fullmatch(r'[A-Za-z0-9._-]{8,128}', t.ticket or ''):
        raise VCenterError('vCenter가 준 콘솔 티켓 형식이 예상과 다릅니다.')
    return {'host': host, 'ticket': t.ticket}
