"""LAB: 사무실 vCenter의 ESXi·VM 인벤토리(5분마다 동기화한 사본)와 LAB 감사 로그."""
from django.conf import settings
from django.db import models


class LabHost(models.Model):
    moid = models.CharField(max_length=64, unique=True)
    name = models.CharField(max_length=255, verbose_name='ESXi')
    datacenter = models.CharField(max_length=255, blank=True)
    cluster = models.CharField(max_length=255, blank=True)
    cpu_pct = models.PositiveSmallIntegerField(null=True, blank=True)
    mem_pct = models.PositiveSmallIntegerField(null=True, blank=True)
    cpu_used_mhz = models.PositiveIntegerField(null=True, blank=True)
    cpu_total_mhz = models.PositiveIntegerField(default=0)
    cpu_threads = models.PositiveSmallIntegerField(default=0)
    mem_used_mb = models.PositiveIntegerField(null=True, blank=True)
    mem_total_mb = models.PositiveIntegerField(default=0)
    state = models.CharField(max_length=20, blank=True)  # connected / disconnected / notResponding / maintenance
    boot_time = models.DateTimeField(null=True, blank=True)
    info = models.JSONField(default=list, blank=True)  # [[항목, 값], ...] 하드웨어 표
    storage = models.JSONField(default=list, blank=True)  # [{name, cap_gb, free_gb, pct}, ...]
    synced_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ('name',)
        verbose_name = verbose_name_plural = 'LAB ESXi'

    STATE_LABELS = {'connected': '연결됨', 'disconnected': '연결 끊김', 'notResponding': '응답 없음', 'maintenance': '유지 보수 모드'}

    @property
    def state_label(self):
        return self.STATE_LABELS.get(self.state, self.state or '—')

    def __str__(self):
        return self.name


class LabVM(models.Model):
    POWER_CHOICES = [('on', '전원 켜짐'), ('off', '전원 꺼짐'), ('suspended', '일시중지')]
    TOOLS_CHOICES = [('running', '실행 중'), ('stopped', '실행 안 됨'), ('missing', '설치 안 됨')]

    moid = models.CharField(max_length=64, unique=True)
    name = models.CharField(max_length=255, db_index=True, verbose_name='이름')
    host = models.ForeignKey(LabHost, on_delete=models.SET_NULL, null=True, blank=True, related_name='vms')
    is_template = models.BooleanField(default=False)
    power = models.CharField(max_length=10, choices=POWER_CHOICES, default='off')
    guest_os = models.CharField(max_length=255, blank=True)
    guest_family = models.CharField(max_length=40, blank=True)  # linuxGuest / windowsGuest / ...
    tools = models.CharField(max_length=10, choices=TOOLS_CHOICES, default='missing')
    ip = models.CharField(max_length=64, blank=True)
    cpu = models.PositiveSmallIntegerField(default=0)
    memory_mb = models.PositiveIntegerField(default=0)
    disk_gb = models.PositiveIntegerField(default=0)
    datastores = models.CharField(max_length=255, blank=True)
    cpu_pct = models.PositiveSmallIntegerField(null=True, blank=True)
    mem_pct = models.PositiveSmallIntegerField(null=True, blank=True)
    annotation = models.TextField(blank=True)
    pool = models.CharField(max_length=255, blank=True)  # 리소스 풀 경로(클러스터 기본 풀은 '')
    hardware = models.JSONField(default=list, blank=True)  # [[항목, 값], ...] 상세 화면 하드웨어 표
    # 이름이 보호 목록에 한 번이라도 걸린 VM은 vSphere에서 이름을 바꿔도 보호를 유지한다(moid 기준)
    is_protected = models.BooleanField(default=False)
    synced_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ('name',)
        verbose_name = verbose_name_plural = 'LAB VM'

    def __str__(self):
        return self.name

    @property
    def is_windows(self):
        return self.guest_family == 'windowsGuest' or 'windows' in self.guest_os.lower()

    @property
    def memory_gb(self):
        return round(self.memory_mb / 1024, 1) if self.memory_mb % 1024 else self.memory_mb // 1024


class LabSyncState(models.Model):
    """한 줄만 쓴다(pk=1). 마지막 동기화 결과."""
    synced_at = models.DateTimeField(null=True, blank=True)
    ok = models.BooleanField(default=False)
    error = models.TextField(blank=True)

    class Meta:
        verbose_name = verbose_name_plural = 'LAB 동기화 상태'

    @classmethod
    def current(cls):
        return cls.objects.get_or_create(pk=1)[0]


class LabTask(models.Model):
    """화면에서 시작한 vCenter 작업. 화면이 상태를 반복 조회한다(Task ID 폴링)."""
    STATE_CHOICES = [('running', '진행 중'), ('success', '완료'), ('error', '실패')]

    task_moid = models.CharField(max_length=64, blank=True)  # Guest 종료·재부팅은 vCenter Task가 없어 빈 칸
    action = models.CharField(max_length=40)
    label = models.CharField(max_length=80)
    vm_moid = models.CharField(max_length=64, db_index=True)
    vm_name = models.CharField(max_length=255)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                              related_name='lab_tasks')
    state = models.CharField(max_length=10, choices=STATE_CHOICES, default='running')
    progress = models.PositiveSmallIntegerField(default=0)
    error = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ('-created_at', '-pk')
        verbose_name = verbose_name_plural = 'LAB 작업'

    def __str__(self):
        return f'{self.label} · {self.vm_name}'

    @property
    def done(self):
        return self.state != 'running'


class LabAuditLog(models.Model):
    RESULT_CHOICES = [('ok', '성공'), ('fail', '실패'), ('blocked', '차단')]

    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                              related_name='lab_audit_logs', verbose_name='사용자')
    action = models.CharField(max_length=80, verbose_name='작업')
    target = models.CharField(max_length=255, blank=True, verbose_name='대상')
    target_moid = models.CharField(max_length=64, blank=True, db_index=True)
    result = models.CharField(max_length=10, choices=RESULT_CHOICES, default='ok', verbose_name='결과')
    detail = models.JSONField(default=dict, blank=True)
    client_ip = models.GenericIPAddressField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ('-created_at', '-pk')
        verbose_name = verbose_name_plural = 'LAB 감사 로그'

    def __str__(self):
        return f'{self.action} · {self.target}'


class LabDevice(models.Model):
    """LAB 물리 장비(사무실 실습 장비). Installbase(고객사 장비)와 별개로 사용자가 화면에서 직접 등록한다."""
    name = models.CharField(max_length=100, unique=True, verbose_name='이름')
    model = models.CharField(max_length=100, blank=True, verbose_name='모델')
    version = models.CharField(max_length=100, blank=True, verbose_name='버전')
    note = models.TextField(blank=True, verbose_name='메모')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ('name',)
        verbose_name = verbose_name_plural = 'LAB 물리 장비'

    def __str__(self):
        return self.name


class LabDeviceIP(models.Model):
    """장비의 접속 IP. 웹을 쓰면 전용 HTTPS 포트(LAB_WEB_PORTS)를 하나 받는다."""
    device = models.ForeignKey(LabDevice, on_delete=models.CASCADE, related_name='ips', verbose_name='장비')
    label = models.CharField(max_length=60, verbose_name='역할')
    ip = models.GenericIPAddressField(protocol='IPv4', unique=True, verbose_name='IP')
    ssh = models.BooleanField(default=True, verbose_name='SSH 사용')
    web = models.BooleanField(default=True, verbose_name='웹(HTTPS) 사용')
    web_port = models.PositiveIntegerField(null=True, blank=True, unique=True, verbose_name='웹 중계 포트')
    order = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ('device', 'order', 'pk')
        verbose_name = verbose_name_plural = 'LAB 장비 접속 IP'

    def __str__(self):
        return f'{self.device.name} · {self.label} ({self.ip})'


def lab_audit(request, action, target='', target_moid='', result='ok', **detail):
    user = getattr(request, 'user', None)
    return LabAuditLog.objects.create(
        actor=user if getattr(user, 'is_authenticated', False) else None,
        action=action, target=target, target_moid=target_moid, result=result, detail=detail,
        client_ip=(request.META.get('HTTP_X_REAL_IP') or request.META.get('REMOTE_ADDR')) if request else None,
    )
