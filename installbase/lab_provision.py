"""LAB 4단계: VM 생성(템플릿 복제 · ISO)과 템플릿 변환. 입력 검증도 여기서 한다(화면 막힘은 편의일 뿐)."""
import re
import time

from django.conf import settings
from django.core.cache import cache

from .lab_models import LabHost, LabVM
from .lab_vcenter import VCenterError, _collect, _fault_message, vcenter

NAME_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_-]{0,79}$')
MAX_CPU, MAX_MEM_GB, MIN_DISK_GB, MAX_DISK_GB = 16, 64, 10, 2048
CPU_CHOICES = (1, 2, 4, 8, 12, 16)
MEM_CHOICES = (2, 4, 8, 16, 32, 64)
# ESXi 6.7(vmx-14)이 지원하는 Guest OS 중 실제로 쓰는 것만. Rocky 9용 항목이 없어 RHEL 8로 둔다
GUEST_OS = (
    ('rhel8_64Guest', 'Red Hat Enterprise Linux 8 이상 (64-bit) · Rocky 8·9'),
    ('centos8_64Guest', 'CentOS 8 (64-bit)'),
    ('rhel7_64Guest', 'Red Hat Enterprise Linux 7 (64-bit)'),
    ('ubuntu64Guest', 'Ubuntu Linux (64-bit)'),
    ('windows9Server64Guest', 'Windows Server 2016 이상 (64-bit)'),
    ('windows9_64Guest', 'Windows 10 (64-bit)'),
    ('otherLinux64Guest', '기타 Linux (64-bit)'),
)
SCSI = {'pvscsi': ('VMware Paravirtual', 'ParaVirtualSCSIController'), 'lsisas': ('LSI Logic SAS', 'VirtualLsiLogicSASController')}
NIC = {'vmxnet3': ('VMXNET3', 'VirtualVmxnet3'), 'e1000e': ('E1000E', 'VirtualE1000e')}
PROVISIONING = {'thin': 'Thin', 'thick': 'Thick (Lazy Zeroed)'}
GB = 1024 ** 3
KB_PER_GB = 1024 * 1024
OPTIONS_CACHE_KEY = 'lab_create_options'
OPTIONS_SECONDS = 300  # 생성 화면을 열 때 읽은 vCenter 목록을 제출 검증에도 쓴다
ISO_SEARCH_SECONDS = 30


def _wait(task, timeout):
    deadline = time.monotonic() + timeout
    while str(task.info.state) in ('queued', 'running'):
        if time.monotonic() > deadline:
            raise VCenterError('vCenter 응답이 늦습니다. 잠시 뒤 다시 시도하세요.')
        time.sleep(0.5)
    if str(task.info.state) == 'error':
        raise VCenterError(task.info.error.localizedMessage or 'vCenter 작업이 실패했습니다.')
    return task.info.result


def _folder_paths(content, vim):
    folders = {o._moId: (p['name'], p['parent']) for o, p in _collect(content, vim.Folder, ['name', 'parent', 'childType'])
               if 'VirtualMachine' in p['childType']}

    def path(moid):
        name, parent = folders[moid]
        if parent._moId not in folders:  # 데이터센터 바로 아래 기본 'vm' 폴더
            return '/'
        return path(parent._moId).rstrip('/') + '/' + name

    return sorted(({'moid': m, 'name': path(m)} for m in folders), key=lambda f: f['name'])


def _isos(content, stores, vim):
    """settings.LAB_ISO_PATH('[데이터스토어] 폴더') 안의 .iso 파일 전체 경로."""
    ds_name = settings.LAB_ISO_PATH[1:settings.LAB_ISO_PATH.index(']')]
    ds = stores.get(ds_name)
    if ds is None:
        return []
    spec = vim.host.DatastoreBrowser.SearchSpec(matchPattern=['*.iso', '*.ISO'])
    result = _wait(ds.browser.SearchDatastore_Task(settings.LAB_ISO_PATH, spec), ISO_SEARCH_SECONDS)
    folder = result.folderPath.rstrip('/')
    return sorted(f'{folder}/{f.path}' for f in result.file or [])


def fetch_options(si):
    from pyVmomi import vim

    content = si.RetrieveContent()
    stores, ds_objs = [], {}
    for obj, p in _collect(content, vim.Datastore, ['name', 'summary.freeSpace', 'summary.capacity', 'summary.accessible']):
        if not p.get('summary.accessible'):
            continue
        ds_objs[p['name']] = obj
        cap, free = p.get('summary.capacity') or 0, p.get('summary.freeSpace') or 0
        stores.append({'moid': obj._moId, 'name': p['name'], 'free_gb': free // GB, 'cap_gb': cap // GB,
                       'used_pct': round((cap - free) * 100 / cap) if cap else 0})
    # 표준 스위치 포트그룹만 쓴다(분산 스위치는 없음, 생기면 백킹 종류를 나눠야 한다)
    networks = sorted(({'moid': o._moId, 'name': p['name']} for o, p in _collect(content, vim.Network, ['name'])
                       if type(o) is vim.Network), key=lambda n: n['name'])
    pools = []
    for obj, p in _collect(content, vim.ResourcePool, ['name', 'parent']):
        parent = p['parent']
        root = isinstance(parent, vim.ComputeResource)
        pools.append({'moid': obj._moId, 'name': f'{parent.name} (기본)' if root else p['name'], 'root': root})
    pools.sort(key=lambda x: (not x['root'], x['name']))
    return {'datastores': sorted(stores, key=lambda d: d['name']), 'networks': networks, 'pools': pools,
            'folders': _folder_paths(content, vim), 'isos': _isos(content, ds_objs, vim)}


def get_options(refresh=False):
    opts = None if refresh else cache.get(OPTIONS_CACHE_KEY)
    if opts is None:
        try:
            with vcenter() as si:
                opts = fetch_options(si)
        except VCenterError:
            raise
        except Exception as exc:  # pyVmomi 오류 종류가 많아 한곳에서 받는다
            raise VCenterError(f'vCenter 목록을 읽지 못했습니다: {getattr(exc, "msg", None) or exc}') from exc
        cache.set(OPTIONS_CACHE_KEY, opts, OPTIONS_SECONDS)
    return opts


# ── 입력 검증 ─────────────────────────────────────────────────────────────
def _int(post, key, lo, hi, label, errors):
    try:
        value = int(post.get(key, ''))
    except (TypeError, ValueError):
        errors[key] = f'{label}: 숫자로 입력하세요.'
        return None
    if not lo <= value <= hi:
        errors[key] = f'{label}: {lo}~{hi} 사이로 입력하세요.'
        return None
    return value


def _pick(items, moid):
    return next((x for x in items if x['moid'] == moid), None)


def check_name(name, exclude_moid=None):
    """새 VM·템플릿 이름(또는 이름 바꾸기)이 쓸 수 없으면 이유, 쓸 수 있으면 None."""
    if not NAME_RE.match(name):
        return 'VM 이름은 영문 · 숫자 · - · _ 만, 80자 이하로 쓸 수 있습니다(첫 글자는 영문·숫자).'
    if LabVM.objects.filter(name__iexact=name).exclude(moid=exclude_moid or '').exists():
        return '같은 이름의 VM·템플릿이 이미 있습니다.'
    return None


def _check_mode(post, opts, clean, errors):
    """방식별 항목. 디스크 최소 크기(템플릿 디스크보다 작게 줄일 수 없음)를 돌려준다."""
    if clean['mode'] == 'tpl':
        src = LabVM.objects.filter(moid=post.get('template'), is_template=True, is_protected=False).first()
        if not src:
            errors['template'] = '템플릿을 고르세요.'
            return MIN_DISK_GB
        clean.update(source=src.moid, source_name=src.name)
        return max(MIN_DISK_GB, src.disk_gb)
    clean.update(guest_id=post.get('guest_id'), iso=post.get('iso'), scsi=post.get('scsi'),
                 nic=post.get('nic'), provisioning=post.get('provisioning'))
    for key, allowed, msg in (('guest_id', dict(GUEST_OS), 'Guest OS를 고르세요.'), ('iso', opts['isos'], 'ISO 이미지를 고르세요.'),
                              ('scsi', SCSI, 'SCSI 컨트롤러를 고르세요.'), ('nic', NIC, '네트워크 어댑터를 고르세요.'),
                              ('provisioning', PROVISIONING, '디스크 프로비저닝을 고르세요.')):
        if clean[key] not in allowed:
            errors[key] = msg
    return MIN_DISK_GB


def validate(post, opts):
    """(정리된 값, {필드: 오류}) — 오류가 없을 때만 vCenter로 보낸다."""
    errors = {}
    clean = {'mode': post.get('mode'), 'name': (post.get('name') or '').strip(), 'power_on': post.get('power_on') == '1'}
    if clean['mode'] not in ('tpl', 'iso'):
        return clean, {'mode': '생성 방식을 고르세요.'}
    if (msg := check_name(clean['name'])):
        errors['name'] = msg
    min_disk = _check_mode(post, opts, clean, errors)

    host = LabHost.objects.filter(moid=post.get('host')).first()
    ds = _pick(opts['datastores'], post.get('datastore'))
    folder, pool, net = (_pick(opts[k], post.get(f)) for k, f in (('folders', 'folder'), ('pools', 'pool'), ('networks', 'network')))
    for key, val, msg in (('host', host, 'ESXi 호스트를 고르세요.'), ('datastore', ds, '데이터스토어를 고르세요.'),
                          ('folder', folder, '폴더를 고르세요.'), ('pool', pool, '리소스 풀을 고르세요.'), ('network', net, '포트그룹을 고르세요.')):
        if val is None:
            errors[key] = msg
    cpu = _int(post, 'cpu', 1, MAX_CPU, 'vCPU', errors)
    mem = _int(post, 'mem', 1, MAX_MEM_GB, '메모리(GB)', errors)
    disk = _int(post, 'disk', min_disk, MAX_DISK_GB, '디스크(GB)', errors)
    # Thin이어도 다 채워질 수 있으니 요청 크기만큼 여유가 있어야 만든다
    if ds and disk and disk >= ds['free_gb']:
        errors['datastore'] = f"데이터스토어 여유 공간({ds['free_gb']} GB)이 디스크 {disk} GB보다 작습니다."
    if errors:
        return clean, errors
    clean.update(host=host.moid, host_name=host.name, datastore=ds['name'], ds_moid=ds['moid'], folder=folder['moid'],
                 folder_name=folder['name'], pool=pool['moid'], network=net['moid'], network_name=net['name'],
                 cpu=cpu, mem=mem, disk=disk)
    return clean, {}


# ── vCenter 작업 시작 (Task moid를 돌려준다) ─────────────────────────────────
def _nic_backing(vim, si, c):
    return vim.vm.device.VirtualEthernetCard.NetworkBackingInfo(deviceName=c['network_name'], network=vim.Network(c['network'], si._stub))


def _clone_changes(devices, c, si, vim):
    """복제하면서 첫 디스크를 늘리고 첫 네트워크 어댑터의 포트그룹을 바꾼다."""
    changes, disk_done, nic_done = [], False, False
    for dev in devices:
        if not disk_done and isinstance(dev, vim.vm.device.VirtualDisk):
            disk_done = True
            if c['disk'] * KB_PER_GB > dev.capacityInKB:
                dev.capacityInKB, dev.capacityInBytes = c['disk'] * KB_PER_GB, c['disk'] * GB
                changes.append(vim.vm.device.VirtualDeviceSpec(operation='edit', device=dev))
        elif not nic_done and isinstance(dev, vim.vm.device.VirtualEthernetCard):
            nic_done = True
            dev.backing = _nic_backing(vim, si, c)
            dev.connectable = vim.vm.device.VirtualDevice.ConnectInfo(startConnected=True, allowGuestControl=True, connected=True)
            changes.append(vim.vm.device.VirtualDeviceSpec(operation='edit', device=dev))
    return changes


def start_clone(c):
    from pyVmomi import vim, vmodl

    with vcenter() as si:
        try:
            src = vim.VirtualMachine(c['source'], si._stub)
            location = vim.vm.RelocateSpec(host=vim.HostSystem(c['host'], si._stub), datastore=vim.Datastore(c['ds_moid'], si._stub),
                                           pool=vim.ResourcePool(c['pool'], si._stub))
            config = vim.vm.ConfigSpec(numCPUs=c['cpu'], memoryMB=c['mem'] * 1024,
                                       deviceChange=_clone_changes(src.config.hardware.device, c, si, vim))
            spec = vim.vm.CloneSpec(location=location, config=config, powerOn=c['power_on'], template=False)
            task = src.CloneVM_Task(folder=vim.Folder(c['folder'], si._stub), name=c['name'], spec=spec)
        except vmodl.MethodFault as exc:
            raise VCenterError(_fault_message(exc)) from None
    return task._moId


def _iso_devices(c, si, vim):
    dev = vim.vm.device
    connect = dev.VirtualDevice.ConnectInfo(startConnected=True, allowGuestControl=True, connected=True)
    scsi = getattr(dev, SCSI[c['scsi']][1])(key=-101, busNumber=0, sharedBus='noSharing')
    disk = dev.VirtualDisk(key=-102, controllerKey=-101, unitNumber=0, capacityInKB=c['disk'] * KB_PER_GB,
                           backing=dev.VirtualDisk.FlatVer2BackingInfo(diskMode='persistent', fileName='',
                                                                       thinProvisioned=c['provisioning'] == 'thin'))
    nic = getattr(dev, NIC[c['nic']][1])(key=-103, backing=_nic_backing(vim, si, c), connectable=connect)
    # 새 VM에는 IDE 컨트롤러(키 200)가 기본으로 생긴다
    cdrom = dev.VirtualCdrom(key=-104, controllerKey=200, unitNumber=0, connectable=connect,
                             backing=dev.VirtualCdrom.IsoBackingInfo(fileName=c['iso']))
    spec = dev.VirtualDeviceSpec
    return [spec(operation='add', device=scsi), spec(operation='add', fileOperation='create', device=disk),
            spec(operation='add', device=nic), spec(operation='add', device=cdrom)]


def start_create_iso(c):
    from pyVmomi import vim, vmodl

    with vcenter() as si:
        try:
            config = vim.vm.ConfigSpec(name=c['name'], guestId=c['guest_id'], numCPUs=c['cpu'], memoryMB=c['mem'] * 1024,
                                       files=vim.vm.FileInfo(vmPathName=f"[{c['datastore']}]"),
                                       deviceChange=_iso_devices(c, si, vim))
            task = vim.Folder(c['folder'], si._stub).CreateVM_Task(
                config=config, pool=vim.ResourcePool(c['pool'], si._stub), host=vim.HostSystem(c['host'], si._stub))
        except vmodl.MethodFault as exc:
            raise VCenterError(_fault_message(exc)) from None
    return task._moId


def start_clone_template(moid, name):
    """VM을 그대로 두고 같은 폴더·데이터스토어에 템플릿 사본을 만든다."""
    from pyVmomi import vim, vmodl

    with vcenter() as si:
        try:
            src = vim.VirtualMachine(moid, si._stub)
            spec = vim.vm.CloneSpec(location=vim.vm.RelocateSpec(), powerOn=False, template=True)
            task = src.CloneVM_Task(folder=src.parent, name=name, spec=spec)
        except vmodl.MethodFault as exc:
            raise VCenterError(_fault_message(exc)) from None
    return task._moId


def mark_template(moid):
    from pyVmomi import vim, vmodl

    with vcenter() as si:
        try:
            vim.VirtualMachine(moid, si._stub).MarkAsTemplate()
        except vmodl.MethodFault as exc:
            raise VCenterError(_fault_message(exc)) from None


def mark_vm(moid, host_moid):
    """템플릿을 VM으로 되돌린다. 템플릿이 있던 ESXi와 그 클러스터의 기본 리소스 풀에 둔다."""
    from pyVmomi import vim, vmodl

    with vcenter() as si:
        try:
            host = vim.HostSystem(host_moid, si._stub)
            vim.VirtualMachine(moid, si._stub).MarkAsVirtualMachine(pool=host.parent.resourcePool, host=host)
        except vmodl.MethodFault as exc:
            raise VCenterError(_fault_message(exc)) from None


# ── 설정 수정 (5단계) ─────────────────────────────────────────────────────
MAX_ANNOTATION = 4000


class EditInvalid(Exception):
    """입력 오류. args[0]은 {필드: 문구}."""


def read_config(vm, vim):
    """수정 화면에 보여 줄 현재 값. vCenter에서 바로 읽는다(동기화 사본은 몇 분 늦을 수 있다)."""
    cfg = vm.config
    disks, nics, cdrom = [], [], None
    for dev in cfg.hardware.device:
        if isinstance(dev, vim.vm.device.VirtualDisk):
            path = getattr(dev.backing, 'fileName', '') or ''
            disks.append({'key': dev.key, 'label': dev.deviceInfo.label, 'gb': -(-dev.capacityInKB // KB_PER_GB),
                          'thin': bool(getattr(dev.backing, 'thinProvisioned', False)),
                          'datastore': path[1:path.index(']')] if path.startswith('[') else '',
                          'controller': dev.controllerKey})
        elif isinstance(dev, vim.vm.device.VirtualEthernetCard):
            net = getattr(dev.backing, 'network', None)
            nics.append({'key': dev.key, 'label': dev.deviceInfo.label, 'network': net._moId if net else '',
                         'adapter': type(dev).__name__.rsplit('.', 1)[-1].replace('Virtual', '')})
        elif isinstance(dev, vim.vm.device.VirtualCdrom) and cdrom is None:
            iso = getattr(dev.backing, 'fileName', '') if isinstance(dev.backing, vim.vm.device.VirtualCdrom.IsoBackingInfo) else ''
            cdrom = {'key': dev.key, 'label': dev.deviceInfo.label, 'iso': iso or ''}
    return {'name': vm.name, 'annotation': cfg.annotation or '', 'template': cfg.template,
            'power': {'poweredOn': 'on', 'suspended': 'suspended'}.get(str(vm.runtime.powerState), 'off'),
            'cpu': cfg.hardware.numCPU, 'mem_mb': cfg.hardware.memoryMB,
            'cpu_hot': bool(cfg.cpuHotAddEnabled), 'mem_hot': bool(cfg.memoryHotAddEnabled),
            'disks': disks, 'nics': nics, 'cdrom': cdrom}


def _hot(cur, key, new, old, label, errors):
    """켜진 VM의 CPU·메모리는 Hot-Add가 켜져 있고 늘릴 때만 바꿀 수 있다."""
    if cur['power'] == 'off' or new == old:
        return
    if cur['power'] != 'on' or not cur[f'{key}_hot'] or new < old:
        errors[key] = f'{label}: 전원이 켜져 있으면 Hot-Add가 설정된 VM에서 늘리기만 할 수 있습니다. 전원을 끈 뒤 바꾸세요.'


def _edit_basic(cur, post, moid, ch, errors):
    name = (post.get('name') or '').strip()
    if name != cur['name']:
        msg = check_name(name, exclude_moid=moid)
        if msg:
            errors['name'] = msg
        else:
            ch['name'] = name
    note = (post.get('annotation') or '').replace('\r\n', '\n')
    if len(note) > MAX_ANNOTATION:
        errors['annotation'] = f'메모는 {MAX_ANNOTATION}자까지 쓸 수 있습니다.'
    elif note != cur['annotation']:
        ch['annotation'] = note
    cpu = _int(post, 'cpu', 1, MAX_CPU, 'vCPU', errors)
    if cpu is not None and cpu != cur['cpu']:
        _hot(cur, 'cpu', cpu, cur['cpu'], 'vCPU', errors)
        ch['cpu'] = cpu
    try:
        mem_mb = round(float(post.get('mem', '')) * 4) * 256  # 0.25 GB 단위
    except ValueError:
        mem_mb = None
    if mem_mb is None or not 1024 <= mem_mb <= MAX_MEM_GB * 1024:
        errors['mem'] = f'메모리(GB): 1~{MAX_MEM_GB} 사이로 입력하세요.'
    elif mem_mb != cur['mem_mb']:
        _hot(cur, 'mem', mem_mb, cur['mem_mb'], '메모리', errors)
        ch['mem_mb'] = mem_mb


def _edit_disks(cur, post, opts, ch, errors):
    grow = {}  # 데이터스토어별로 더 쓰게 될 GB
    for d in cur['disks']:
        key = f"disk_{d['key']}"
        gb = _int(post, key, 1, MAX_DISK_GB, d['label'], errors)
        if gb is None or gb == d['gb']:
            continue
        if gb < d['gb']:
            errors[key] = f"{d['label']}: 디스크는 줄일 수 없습니다(현재 {d['gb']} GB)."
            continue
        ch.setdefault('disks', {})[d['key']] = gb
        grow[d['datastore']] = grow.get(d['datastore'], 0) + gb - d['gb']
    if (post.get('new_disk') or '').strip():
        gb = _int(post, 'new_disk', 1, MAX_DISK_GB, '새 디스크(GB)', errors)
        if gb is not None and not cur['disks']:
            errors['new_disk'] = '디스크 컨트롤러가 없는 VM에는 디스크를 추가할 수 없습니다.'
        elif gb is not None:
            ch['new_disk'] = gb
            ds = cur['disks'][0]['datastore']
            grow[ds] = grow.get(ds, 0) + gb
    free = {d['name']: d['free_gb'] for d in opts['datastores']}
    for ds, gb in grow.items():
        if ds in free and gb >= free[ds]:
            errors['new_disk' if 'new_disk' in ch else 'disks'] = f'데이터스토어 {ds} 여유 공간({free[ds]} GB)이 부족합니다.'


def _edit_devices(cur, post, opts, ch, errors):
    nets = {n['moid']: n['name'] for n in opts['networks']}
    for n in cur['nics']:
        key = f"net_{n['key']}"
        moid = post.get(key, n['network'])
        if moid == n['network']:
            continue
        if moid not in nets:
            errors[key] = f"{n['label']}: 포트그룹을 고르세요."
        else:
            ch.setdefault('nics', {})[n['key']] = (moid, nets[moid])
    if cur['cdrom'] is not None:
        iso = post.get('cdrom', cur['cdrom']['iso'])
        if iso != cur['cdrom']['iso']:
            if iso and iso not in opts['isos']:
                errors['cdrom'] = 'ISO 이미지를 고르세요.'
            else:
                ch['cdrom'] = iso


def edit_changes(cur, post, opts, moid):
    """(바뀐 값, {필드: 오류}). 바꾸지 않은 칸은 vCenter로 보내지 않는다."""
    ch, errors = {}, {}
    if cur['template']:
        return ch, {'form': '템플릿은 설정을 바꿀 수 없습니다. VM으로 되돌린 뒤 바꾸세요.'}
    _edit_basic(cur, post, moid, ch, errors)
    _edit_disks(cur, post, opts, ch, errors)
    _edit_devices(cur, post, opts, ch, errors)
    return ch, errors


def _free_unit(devices, controller_key):
    used = {d.unitNumber for d in devices if d.controllerKey == controller_key}
    return next((u for u in range(16) if u != 7 and u not in used), None)  # 7번은 SCSI 컨트롤러 자리


def _edit_spec(devices, cur, ch, si, vim):
    dev, by_key = vim.vm.device, {d.key: d for d in devices}
    spec = vim.vm.ConfigSpec(name=ch.get('name'), annotation=ch.get('annotation'), numCPUs=ch.get('cpu'), memoryMB=ch.get('mem_mb'))
    edits = []
    for key, gb in ch.get('disks', {}).items():
        d = by_key[key]
        d.capacityInKB, d.capacityInBytes = gb * KB_PER_GB, gb * GB
        edits.append(dev.VirtualDeviceSpec(operation='edit', device=d))
    for key, (moid, name) in ch.get('nics', {}).items():
        d = by_key[key]
        d.backing = dev.VirtualEthernetCard.NetworkBackingInfo(deviceName=name, network=vim.Network(moid, si._stub))
        edits.append(dev.VirtualDeviceSpec(operation='edit', device=d))
    if 'cdrom' in ch:
        d, iso = by_key[cur['cdrom']['key']], ch['cdrom']
        d.backing = (dev.VirtualCdrom.IsoBackingInfo(fileName=iso) if iso
                     else dev.VirtualCdrom.RemotePassthroughBackingInfo(deviceName='', exclusive=False))
        d.connectable = dev.VirtualDevice.ConnectInfo(startConnected=bool(iso), connected=bool(iso), allowGuestControl=True)
        edits.append(dev.VirtualDeviceSpec(operation='edit', device=d))
    if 'new_disk' in ch:
        ctrl = cur['disks'][0]['controller']
        unit = _free_unit(devices, ctrl)
        if unit is None:
            raise EditInvalid({'new_disk': '디스크 컨트롤러에 빈 자리가 없습니다.'})
        disk = dev.VirtualDisk(key=-1, controllerKey=ctrl, unitNumber=unit, capacityInKB=ch['new_disk'] * KB_PER_GB,
                               backing=dev.VirtualDisk.FlatVer2BackingInfo(diskMode='persistent', fileName='', thinProvisioned=True))
        edits.append(dev.VirtualDeviceSpec(operation='add', fileOperation='create', device=disk))
    spec.deviceChange = edits
    return spec


def load_config(moid):
    from pyVmomi import vim, vmodl

    with vcenter() as si:
        try:
            return read_config(vim.VirtualMachine(moid, si._stub), vim)
        except vmodl.MethodFault as exc:
            raise VCenterError(_fault_message(exc)) from None


def start_edit(moid, post, opts):
    """현재 값을 vCenter에서 다시 읽어 비교한 뒤 바뀐 것만 ReconfigVM_Task로 보낸다. (Task moid, 바뀐 값)"""
    from pyVmomi import vim, vmodl

    with vcenter() as si:
        try:
            vm = vim.VirtualMachine(moid, si._stub)
            cur = read_config(vm, vim)
            ch, errors = edit_changes(cur, post, opts, moid)
            if errors:
                raise EditInvalid(errors)
            if not ch:
                raise EditInvalid({'form': '바뀐 값이 없습니다.'})
            task = vm.ReconfigVM_Task(spec=_edit_spec(vm.config.hardware.device, cur, ch, si, vim))
        except vmodl.MethodFault as exc:
            raise VCenterError(_fault_message(exc)) from None
    return task._moId, ch


def mount_tools(moid):
    from pyVmomi import vim, vmodl

    with vcenter() as si:
        try:
            vim.VirtualMachine(moid, si._stub).MountToolsInstaller()
        except vmodl.MethodFault as exc:
            raise VCenterError(_fault_message(exc)) from None
