from urllib.parse import quote
from django.db import models
from django.conf import settings
from django.utils import timezone
from django.core.validators import MaxValueValidator, MinValueValidator
from django.core.validators import RegexValidator
from django.core.exceptions import ValidationError
import re
import uuid

from .switch_topology import SWITCH_CONFIGURATION_CHOICES

COUNTRY_CHOICES = [
    ('KR', '대한민국'),
    ('US', '미국'),
    ('CN', '중국'),
    ('DE', '독일'),
    ('SK', '슬로바키아'),
    ('IN', '인도'),
    ('SG', '싱가포르'),
    ('PH', '필리핀'),
]

class Customer(models.Model):
    name = models.CharField(max_length=100, unique=True, verbose_name='고객사명')
    logo = models.ImageField(blank=True, null=True, upload_to='customer_logos/', verbose_name='고객사 로고')

    class Meta:
        verbose_name_plural = "고객사 관리"

    def __str__(self):
        return self.name

class IDCLocation(models.Model):
    """고객사별 IDC 설치 위치와 주소"""
    customer = models.ForeignKey(Customer, on_delete=models.CASCADE, related_name='idc_locations', verbose_name='고객사')
    name = models.CharField(max_length=150, verbose_name='IDC명')
    country = models.CharField(max_length=2, choices=COUNTRY_CHOICES, blank=True, default='', verbose_name='국가')
    address = models.CharField(max_length=300, blank=True, verbose_name='주소')
    detail = models.CharField(max_length=200, blank=True, verbose_name='상세 위치')
    notes = models.TextField(blank=True, verbose_name='메모')
    is_active = models.BooleanField(default=True, verbose_name='활성 여부')
    deleted_at = models.DateTimeField(null=True, blank=True, verbose_name='비활성 일시')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['customer__name', 'name']
        constraints = [models.UniqueConstraint(fields=['customer', 'name'], name='uniq_customer_idc_name')]
        verbose_name = 'IDC 설치 위치'
        verbose_name_plural = 'IDC 설치 위치'

    def __str__(self):
        return f'{self.customer.name} / {self.name}'


class Product(models.Model):
    DEVICE_TYPE_CHOICES = [
        ('controller', 'Controller'),
        ('shelf', 'Shelf'),
    ]
    LINEUP_CHOICES = [
        ('AFF', 'AFF'),
        ('FAS', 'FAS'),
        ('AFX', 'AFX'),
    ]
    device_type = models.CharField(choices=DEVICE_TYPE_CHOICES, max_length=20, default='controller', verbose_name='장비 구분')
    lineup = models.CharField(choices=LINEUP_CHOICES, max_length=10, blank=True, default='', verbose_name='라인업')
    model_name = models.CharField(max_length=100, verbose_name='모델명')
    unit_height = models.PositiveSmallIntegerField(default=1, validators=[MinValueValidator(1), MaxValueValidator(100)], verbose_name='장비 Unit')
    max_disk_count = models.PositiveSmallIntegerField(default=0, validators=[MaxValueValidator(200)], verbose_name='최대 장착 디스크 수')
    controller_node_count = models.PositiveSmallIntegerField(
        choices=[(1, '단일 노드'), (2, '2노드 HA')], default=2, verbose_name='컨트롤러 노드 구성'
    )
    cluster_ports = models.JSONField(default=list, blank=True, verbose_name='노드당 클러스터 포트')
    fabric_pool_ports_per_node = models.PositiveSmallIntegerField(
        default=2, validators=[MaxValueValidator(16)], verbose_name='노드당 FabricPool 포트 수'
    )
    storage_ports_per_node = models.PositiveSmallIntegerField(
        default=0, validators=[MaxValueValidator(32)], verbose_name='노드당 스토리지 포트 수'
    )
    image = models.ImageField(blank=True, null=True, upload_to='product_images/', verbose_name='모델 이미지')
    is_active = models.BooleanField(default=True, verbose_name='활성 여부')
    deleted_at = models.DateTimeField(null=True, blank=True, verbose_name='비활성 일시')

    class Meta:
        verbose_name_plural = "장비 모델 관리"

    def clean(self):
        if self.device_type == 'controller' and not self.lineup:
            raise ValidationError({'lineup': 'Controller에는 AFF, FAS 또는 AFX 라인업이 필요합니다.'})
        if self.device_type == 'shelf' and self.lineup:
            raise ValidationError({'lineup': 'Shelf 모델에는 라인업을 지정하지 않습니다.'})
        if self.device_type == 'controller':
            if self.controller_node_count not in (1, 2):
                raise ValidationError({'controller_node_count': '노드 구성은 1노드 또는 2노드여야 합니다.'})
            ports = self.cluster_ports or []
            if not isinstance(ports, list) or len(ports) > 16 or any(
                not isinstance(port, str) or not re.fullmatch(r'[A-Za-z0-9._:/-]{1,20}', port)
                for port in ports
            ) or len({port.lower() for port in ports}) != len(ports):
                raise ValidationError({'cluster_ports': '클러스터 포트는 중복 없는 20자 이내 문자열 목록으로 입력하세요.'})

    def __str__(self):
        prefix = self.lineup or self.get_device_type_display()
        return f"{prefix} - {self.model_name}"

class SwitchModel(models.Model):
    RACK_MOUNT_CHOICES = [('individual', '개별 배치'), ('twin_1u', '트윈레일 · 2대 / 1U')]
    model_name = models.CharField(max_length=100, unique=True, verbose_name='스위치 모델명')
    rack_mount_mode = models.CharField(max_length=20, choices=RACK_MOUNT_CHOICES, default='individual', verbose_name='랙 배치 방식')
    unit_height = models.PositiveSmallIntegerField(default=1, validators=[MinValueValidator(1), MaxValueValidator(100)], verbose_name='장비 Unit')
    port_count = models.PositiveSmallIntegerField(
        default=36, validators=[MinValueValidator(1), MaxValueValidator(256)], verbose_name='전체 물리 포트 수'
    )
    isl_ports = models.JSONField(default=list, blank=True, verbose_name='ISL 포트')
    supports_cluster = models.BooleanField(default=True, verbose_name='Cluster 연결 지원')
    supports_fabric_pool = models.BooleanField(default=True, verbose_name='FabricPool 연결 지원')
    supports_storage = models.BooleanField(default=False, verbose_name='Storage 연결 지원')
    front_image = models.ImageField(blank=True, null=True, upload_to='switch_images/', verbose_name='전면 이미지')
    back_image = models.ImageField(blank=True, null=True, upload_to='switch_images/', verbose_name='후면 이미지')
    is_active = models.BooleanField(default=True, verbose_name='활성 여부')
    deleted_at = models.DateTimeField(null=True, blank=True, verbose_name='비활성 일시')

    class Meta:
        verbose_name_plural = "스위치 모델 관리"

    def _normalize_rack_mount(self):
        if re.search(r'(?<![A-Z0-9])SN2100(?![A-Z0-9])', self.model_name.upper()):
            self.rack_mount_mode = 'twin_1u'
        if self.rack_mount_mode == 'twin_1u':
            self.unit_height = 1

    def clean(self):
        self._normalize_rack_mount()
        ports = self.isl_ports or []
        if not isinstance(ports, list) or any(not isinstance(port, int) for port in ports):
            raise ValidationError({'isl_ports': 'ISL 포트는 숫자 목록으로 입력하세요.'})
        if len(set(ports)) != len(ports) or any(port < 1 or port > self.port_count for port in ports):
            raise ValidationError({'isl_ports': 'ISL 포트는 중복 없이 전체 포트 범위 안에서 입력하세요.'})
        if self.pk:
            old = SwitchModel.objects.filter(pk=self.pk).first()
            if old and (old.rack_mount_mode, old.unit_height) != (self.rack_mount_mode, self.unit_height):
                if self.switches_1.filter(rack_placements__isnull=False).exists() or self.switches_2.filter(rack_placements__isnull=False).exists():
                    raise ValidationError('Rack에 배치된 모델은 배치를 먼저 제거한 뒤 배치 방식이나 Unit 높이를 변경하세요.')

    def save(self, *args, **kwargs):
        self._normalize_rack_mount()
        if kwargs.get('update_fields') is not None:
            kwargs['update_fields'] = set(kwargs['update_fields']) | {'rack_mount_mode', 'unit_height'}
        return super().save(*args, **kwargs)

    def __str__(self):
        return self.model_name

class ClusterSwitch(models.Model):
    SWITCH_TYPE_CHOICES = [
        ('cluster', 'Cluster Switch'),
        ('fabric_pool', 'Fabric Pool Switch'),
        ('storage', 'Storage Switch'),
    ]
    
    switch_type = models.CharField(max_length=20, choices=SWITCH_TYPE_CHOICES, default='cluster', verbose_name='스위치 타입')
    configuration_type = models.CharField(
        max_length=40, choices=SWITCH_CONFIGURATION_CHOICES, blank=True, default='', verbose_name='스위치 구성 종류'
    )
    rcf_file_name = models.CharField(max_length=255, blank=True, default='', verbose_name='적용 RCF 파일')
    switch_name_1 = models.CharField(max_length=100, null=True, blank=True, verbose_name='스위치 이름 #1')
    switch_name_2 = models.CharField(max_length=100, null=True, blank=True, verbose_name='스위치 이름 #2')
    switch_version_1 = models.CharField(max_length=100, null=True, blank=True, verbose_name='스위치 버전 #1')
    switch_version_2 = models.CharField(max_length=100, null=True, blank=True, verbose_name='스위치 버전 #2')
    ip_address_1 = models.GenericIPAddressField(null=True, blank=True, verbose_name='관리 IP #1')
    ip_address_2 = models.GenericIPAddressField(null=True, blank=True, verbose_name='관리 IP #2')
    switch_model_1 = models.ForeignKey(SwitchModel, on_delete=models.PROTECT, related_name='switches_1', null=True, blank=True, verbose_name='스위치 모델 #1')
    switch_model_2 = models.ForeignKey(SwitchModel, on_delete=models.PROTECT, related_name='switches_2', null=True, blank=True, verbose_name='스위치 모델 #2')
    serial_number_1 = models.CharField(max_length=100, null=True, blank=True, verbose_name='시리얼 번호 #1')
    serial_number_2 = models.CharField(max_length=100, null=True, blank=True, verbose_name='시리얼 번호 #2')
    install_date = models.DateField(null=True, blank=True, verbose_name='설치일')
    maintenance_start = models.DateField(null=True, blank=True, verbose_name='유지보수 시작일')
    maintenance_end = models.DateField(null=True, blank=True, verbose_name='유지보수 종료일')
    contract_end_date = models.DateField(null=True, blank=True, verbose_name='백계약 종료일')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    deleted_at = models.DateTimeField(null=True, blank=True, verbose_name='삭제일시')
    customer = models.ForeignKey(Customer, on_delete=models.PROTECT, null=True, blank=True, related_name='switches', verbose_name='고객사')
    idc_location = models.ForeignKey('IDCLocation', on_delete=models.SET_NULL, null=True, blank=True, related_name='cluster_switches', verbose_name='Location (IDC)')
    rack_space = models.CharField(max_length=100, blank=True, verbose_name='상면 번호')

    class Meta:
        verbose_name_plural = "클러스터 스위치 관리"

    def __str__(self):
        return f"{self.switch_name_1 or ''} / {self.switch_name_2 or ''}"

    @property
    def is_twin_rack_pair(self):
        return bool(self.switch_model_1_id and self.switch_model_2_id
                    and self.switch_model_1.rack_mount_mode == 'twin_1u'
                    and self.switch_model_2.rack_mount_mode == 'twin_1u')

    def clean(self):
        models_in_set = [self.switch_model_1 if self.switch_model_1_id else None,
                         self.switch_model_2 if self.switch_model_2_id else None]
        if any(model and model.rack_mount_mode == 'twin_1u' for model in models_in_set) and not self.is_twin_rack_pair:
            raise ValidationError({'switch_model_2': '트윈레일 세트는 #1과 #2 모두 트윈레일 모델로 선택하세요.'})
        if self.pk and self.rack_placements.exists():
            old = ClusterSwitch.objects.get(pk=self.pk)
            fields = ('customer_id', 'idc_location_id', 'switch_model_1_id', 'switch_model_2_id')
            if any(getattr(old, field) != getattr(self, field) for field in fields):
                raise ValidationError('Rack 배치를 먼저 제거한 뒤 고객사, IDC 또는 스위치 모델을 변경하세요.')

    @property
    def rack_positions(self):
        placements = list(self.rack_placements.all())
        result = []
        for member in ('1', '2'):
            placement = next((row for row in placements if row.switch_member in (member, 'pair', 'legacy')), None)
            entry = {'member': member, 'label': f'#{member}', 'rack_id': None, 'position': '미배치', 'legacy': False}
            if placement:
                end = placement.start_u + placement.height_u - 1
                units = f'U{placement.start_u}' if placement.height_u == 1 else f'U{placement.start_u}–U{end}'
                entry.update(rack_id=placement.rack_id, position=f'{placement.rack.space_number or placement.rack.name} {units}',
                             legacy=placement.switch_member == 'legacy')
            result.append(entry)
        return result

class InstallBase(models.Model):
    PERIODIC_CHOICES = [
        ('none', '정기점검 비대상'),
        ('monthly', '월 점검'),
        ('quarter', '분기 점검'),
        ('half', '반기 점검'),
    ]
    
    SERVICE_LEVELS = [
        ('4HR_NRD', '4HR_NRD'),
        ('4HR', '4HR'),
        ('Next Business Day', 'Next Business Day'),
        ('no_Contract', '미계약'),
    ]
    
    COUNTRY_CHOICES = COUNTRY_CHOICES

    customer = models.ForeignKey(Customer, on_delete=models.CASCADE, related_name='storages', verbose_name='고객사')
    product = models.ForeignKey(Product, on_delete=models.PROTECT, verbose_name='모델명')
    internal_disk_count = models.PositiveSmallIntegerField(default=0, validators=[MaxValueValidator(200)], verbose_name='내장 디스크 수')
    location = models.CharField(max_length=200, verbose_name='설치 위치')  # legacy text; retained for backward compatibility
    idc_location = models.ForeignKey(IDCLocation, on_delete=models.SET_NULL, null=True, blank=True, related_name='installbase_devices', verbose_name='IDC 설치 위치')
    rack_space = models.CharField(max_length=100, blank=True, verbose_name='상면 번호')
    service_name = models.CharField(max_length=100, verbose_name='서비스명')
    project = models.CharField(max_length=255, verbose_name='프로젝트명')
    country = models.CharField(max_length=2, choices=COUNTRY_CHOICES, default='KR', verbose_name='설치 국가')
    
    is_switch_connected = models.BooleanField(default=False, verbose_name='클러스터 스위치 연동 여부')
    cluster_switch = models.ForeignKey(ClusterSwitch, on_delete=models.SET_NULL, null=True, blank=True, related_name='cluster_storages', verbose_name='클러스터 스위치', limit_choices_to={'switch_type': 'cluster', 'deleted_at__isnull': True})
    
    is_fabric_pool_connected = models.BooleanField(default=False, verbose_name='Fabric Pool 연동 여부')
    fabric_pool_switch = models.ForeignKey(ClusterSwitch, on_delete=models.SET_NULL, null=True, blank=True, related_name='fabric_pool_storages', verbose_name='Fabric Pool 스위치', limit_choices_to={'switch_type': 'fabric_pool', 'deleted_at__isnull': True})
    # 컨트롤러와 Shelf 사이에 두는 스토리지 스위치(AFX, 스위치 연결형 NS224 등)
    is_storage_switch_connected = models.BooleanField(default=False, verbose_name='스토리지 스위치 연동 여부')
    storage_switch = models.ForeignKey(ClusterSwitch, on_delete=models.SET_NULL, null=True, blank=True, related_name='storage_network_storages', verbose_name='스토리지 스위치', limit_choices_to={'switch_type': 'storage', 'deleted_at__isnull': True})
    assigned_engineers = models.ManyToManyField(settings.AUTH_USER_MODEL, verbose_name='담당 엔지니어')

    serial_number_1 = models.CharField(max_length=100, verbose_name='시리얼 번호(Node 1)')
    serial_number_2 = models.CharField(max_length=100, null=True, blank=True, verbose_name='시리얼 번호(Node 2)')
    node_name_1 = models.CharField(max_length=100, null=True, blank=True, verbose_name='노드1 이름(Node 1)')
    node_name_2 = models.CharField(max_length=100, null=True, blank=True, verbose_name='노드2 이름(Node 2)')
    node_number_1 = models.IntegerField(null=True, blank=True, verbose_name='클러스터 내 노드 번호(Node 1)', help_text='1-40')
    node_number_2 = models.IntegerField(null=True, blank=True, verbose_name='클러스터 내 노드 번호(Node 2)', help_text='1-40')
    cluster_name = models.CharField(max_length=100, verbose_name='Cluster Name')
    ontap_version = models.CharField(max_length=50, verbose_name='ONTAP Version')
    bmc_version_1 = models.CharField(max_length=50, blank=True, default='', verbose_name='BMC Version(Node 1)')
    bmc_version_2 = models.CharField(max_length=50, blank=True, default='', verbose_name='BMC Version(Node 2)')
    
    periodic_inspection = models.CharField(max_length=20, choices=PERIODIC_CHOICES, default='none', verbose_name='정기점검 주기')
    license_type = models.CharField(max_length=10, choices=[('base', 'Base'), ('one', 'ONTAP ONE')], default='base', verbose_name='라이선스 타입')
    controller_slots = models.TextField(null=True, blank=True, verbose_name='컨트롤러 슬롯')

    install_date = models.DateField(verbose_name='설치일')
    contract_end_date = models.DateField(null=True, blank=True, verbose_name='백계약 종료일')
    maintenance_start = models.DateField(null=True, blank=True, verbose_name='유지보수 시작일')
    maintenance_end = models.DateField(null=True, blank=True, verbose_name='유지보수 종료일')
    service_level = models.CharField(max_length=20, choices=SERVICE_LEVELS, verbose_name='서비스 레벨')
    
    license_info = models.TextField(blank=True, verbose_name='라이센스 정보')
    ip_lists = models.TextField(blank=True, verbose_name='IP Lists (관리/데이터)')
    shelf_models = models.CharField(max_length=200, blank=True, verbose_name='Shelf 모델명')
    disk_info = models.TextField(blank=True, verbose_name='Disk/Shelf 정보 (타입 및 개수)')
    
    cluster_mgmt_ip = models.CharField(max_length=200, null=True, blank=True, verbose_name='Cluster Management IP')
    node1_mgmt_ip = models.CharField(max_length=200, null=True, blank=True, verbose_name='첫번째 노드 Management IP')
    node2_mgmt_ip = models.CharField(max_length=200, null=True, blank=True, verbose_name='두번째 노드 Management IP')
    node1_bmc_ip = models.CharField(max_length=200, null=True, blank=True, verbose_name='첫번째 노드 BMC IP')
    node2_bmc_ip = models.CharField(max_length=200, null=True, blank=True, verbose_name='두번째 노드 BMC IP')
    other_ips = models.TextField(blank=True, null=True, verbose_name='그 외 IP')
    
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    deleted_at = models.DateTimeField(null=True, blank=True, verbose_name='삭제일시')
    active_iq_enabled = models.BooleanField(
        default=False,
        verbose_name='Active IQ 연동',
        help_text='활성화 시 장비 상세에서 Active IQ Cluster View 및 동기화를 사용할 수 있습니다.',
    )

    class Meta:
        verbose_name_plural = "Install Base 관리"

    def __str__(self):
        return f"{self.cluster_name} - {self.customer.name}"

    @property
    def places_per_node(self):
        """노드마다 섀시가 따로라 Rack에 노드별로 놓는 모델인지. 지금은 AFX만 해당한다."""
        return bool(self.product_id and self.product.lineup == 'AFX')


class StorageSwitchConnection(models.Model):
    """One controller cluster port connected to one physical switch port."""
    NODE_CHOICES = [(1, 'Node 1'), (2, 'Node 2')]
    MEMBER_CHOICES = [('1', 'Switch #1'), ('2', 'Switch #2')]

    install_base = models.ForeignKey(
        InstallBase, on_delete=models.CASCADE, related_name='cluster_port_connections', verbose_name='스토리지'
    )
    switch = models.ForeignKey(
        ClusterSwitch, on_delete=models.CASCADE, related_name='port_connections', verbose_name='클러스터 스위치'
    )
    node_index = models.PositiveSmallIntegerField(choices=NODE_CHOICES, verbose_name='노드')
    controller_port = models.CharField(max_length=20, verbose_name='컨트롤러 포트')
    switch_member = models.CharField(max_length=1, choices=MEMBER_CHOICES, verbose_name='스위치 멤버')
    switch_port = models.PositiveSmallIntegerField(verbose_name='스위치 포트')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['install_base_id', 'node_index', 'controller_port']
        constraints = [
            models.UniqueConstraint(
                fields=['install_base', 'node_index', 'controller_port'], name='uniq_storage_controller_port'
            ),
            models.UniqueConstraint(
                fields=['switch', 'switch_member', 'switch_port'], name='uniq_cluster_switch_physical_port'
            ),
        ]
        verbose_name = '스토리지 스위치 포트 연결'
        verbose_name_plural = '스토리지 스위치 포트 연결'

    def clean(self):
        from .switch_topology import controller_cluster_ports, switch_isl_ports, switch_port_count

        errors = {}
        if self.install_base_id and self.switch_id:
            if self.install_base.cluster_switch_id != self.switch_id:
                errors['switch'] = '스토리지에 선택된 클러스터 스위치와 일치해야 합니다.'
            expected_ports = controller_cluster_ports(self.install_base.product)
            if expected_ports and self.controller_port not in expected_ports:
                errors['controller_port'] = '해당 컨트롤러 모델의 클러스터 포트가 아닙니다.'
            if self.install_base.product.controller_node_count == 1 and self.node_index != 1:
                errors['node_index'] = '단일 노드 장비는 Node 1로만 연결할 수 있습니다.'
            if self.node_index == 2 and not (self.install_base.node_name_2 or self.install_base.serial_number_2):
                errors['node_index'] = 'Node 2 정보가 없는 장비에는 Node 2 연결을 등록할 수 없습니다.'
            if not 1 <= self.switch_port <= switch_port_count(self.switch):
                errors['switch_port'] = '스위치 포트 범위를 벗어났습니다.'
            elif self.switch_port in switch_isl_ports(self.switch):
                errors['switch_port'] = 'ISL 전용 포트에는 스토리지 노드를 연결할 수 없습니다.'
        if self.switch_member not in {'1', '2'}:
            errors['switch_member'] = '스위치 #1 또는 #2를 선택하세요.'
        if errors:
            raise ValidationError(errors)

    def __str__(self):
        return f'{self.install_base} Node {self.node_index} {self.controller_port} → #{self.switch_member}/{self.switch_port}'


class FabricPoolSwitchConnection(models.Model):
    """One manually assigned FabricPool controller port connected to a physical switch port."""
    NODE_CHOICES = [(1, 'Node 1'), (2, 'Node 2')]
    MEMBER_CHOICES = [('1', 'Switch #1'), ('2', 'Switch #2')]

    install_base = models.ForeignKey(
        InstallBase, on_delete=models.CASCADE, related_name='fabric_pool_port_connections', verbose_name='스토리지'
    )
    switch = models.ForeignKey(
        ClusterSwitch, on_delete=models.CASCADE, related_name='fabric_pool_port_connections',
        verbose_name='FabricPool 스위치'
    )
    node_index = models.PositiveSmallIntegerField(choices=NODE_CHOICES, verbose_name='노드')
    controller_port = models.CharField(max_length=20, verbose_name='컨트롤러 포트')
    switch_member = models.CharField(max_length=1, choices=MEMBER_CHOICES, verbose_name='스위치 멤버')
    switch_port = models.PositiveSmallIntegerField(verbose_name='스위치 포트')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['install_base_id', 'node_index', 'switch_member']
        constraints = [
            models.UniqueConstraint(
                fields=['install_base', 'node_index', 'controller_port'],
                name='uniq_fabric_pool_controller_port',
            ),
            models.UniqueConstraint(
                fields=['switch', 'switch_member', 'switch_port'],
                name='uniq_fabric_pool_switch_physical_port',
            ),
        ]
        verbose_name = 'FabricPool 포트 연결'
        verbose_name_plural = 'FabricPool 포트 연결'

    def clean(self):
        from .switch_topology import switch_isl_ports, switch_port_count

        errors = {}
        if self.install_base_id and self.switch_id:
            if self.install_base.fabric_pool_switch_id != self.switch_id:
                errors['switch'] = '스토리지에 선택된 FabricPool 스위치와 일치해야 합니다.'
            if self.switch.switch_type != 'fabric_pool':
                errors['switch'] = 'FabricPool 스위치만 선택할 수 있습니다.'
            if self.install_base.product.controller_node_count == 1 and self.node_index != 1:
                errors['node_index'] = '단일 노드 장비는 Node 1로만 연결할 수 있습니다.'
            if self.node_index == 2 and not (self.install_base.node_name_2 or self.install_base.serial_number_2):
                errors['node_index'] = 'Node 2 정보가 없는 장비에는 Node 2 연결을 등록할 수 없습니다.'
        if not self.controller_port.strip():
            errors['controller_port'] = '컨트롤러 포트를 입력하세요.'
        if self.switch_member not in {'1', '2'}:
            errors['switch_member'] = '스위치 #1 또는 #2를 선택하세요.'
        if self.switch_id:
            if not 1 <= self.switch_port <= switch_port_count(self.switch):
                errors['switch_port'] = '선택한 FabricPool 스위치의 포트 범위를 벗어났습니다.'
            elif self.switch_port in switch_isl_ports(self.switch):
                errors['switch_port'] = 'ISL 전용 포트에는 스토리지 노드를 연결할 수 없습니다.'
        if errors:
            raise ValidationError(errors)

    def __str__(self):
        return f'{self.install_base} Node {self.node_index} {self.controller_port} → FabricPool #{self.switch_member}/{self.switch_port}'

class StorageNetworkConnection(models.Model):
    """컨트롤러 노드 또는 Shelf 모듈 포트 하나가 스토리지 스위치 물리 포트 하나에 연결된 기록.

    Shelf는 저장할 때마다 다시 만들어지므로 FK 대신 Shelf ID로 가리킨다.
    """
    MEMBER_CHOICES = [('1', 'Switch #1'), ('2', 'Switch #2')]

    install_base = models.ForeignKey(
        InstallBase, on_delete=models.CASCADE, related_name='storage_network_connections', verbose_name='스토리지'
    )
    switch = models.ForeignKey(
        ClusterSwitch, on_delete=models.CASCADE, related_name='storage_network_connections', verbose_name='스토리지 스위치'
    )
    node_index = models.PositiveSmallIntegerField(null=True, blank=True, verbose_name='노드')
    shelf_id = models.CharField(max_length=2, blank=True, default='', verbose_name='Shelf ID')
    port = models.CharField(max_length=20, verbose_name='장비 포트')
    switch_member = models.CharField(max_length=1, choices=MEMBER_CHOICES, verbose_name='스위치 멤버')
    switch_port = models.PositiveSmallIntegerField(verbose_name='스위치 포트')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['install_base_id', 'shelf_id', 'node_index', 'port']
        constraints = [
            models.UniqueConstraint(fields=['switch', 'switch_member', 'switch_port'], name='uniq_storage_switch_physical_port'),
        ]
        verbose_name = '스토리지 스위치 포트 연결 (Shelf)'
        verbose_name_plural = '스토리지 스위치 포트 연결 (Shelf)'

    @property
    def controller_port(self):
        return self.port

    @property
    def endpoint_label(self):
        return f'Shelf {self.shelf_id}' if self.shelf_id else f'Node {self.node_index}'

    def __str__(self):
        return f'{self.install_base} {self.endpoint_label} {self.port} → #{self.switch_member}/{self.switch_port}'


class ExpansionHistory(models.Model):
    install_base = models.ForeignKey(InstallBase, on_delete=models.CASCADE, related_name='expansions', verbose_name='해당 장비')
    expansion_date = models.DateField(verbose_name='증설 날짜')
    description = models.TextField(verbose_name='증설 내용')

    class Meta:
        verbose_name_plural = "증설 이력 관리"

    def __str__(self):
        return f"{self.install_base.cluster_name} - {self.expansion_date}"

class Issue(models.Model):
    ISSUE_TYPE_CHOICES = [
        ('part_replacement', '단순 파트 교체'),
        ('service_outage', '서비스 장애'),
        ('issue', '이슈'),
    ]
    
    STATUS_CHOICES = [
        ('진행중', '진행중'),
        ('종료', '종료'),
    ]

    issue_type = models.CharField(max_length=20, choices=ISSUE_TYPE_CHOICES, verbose_name='이슈 타입')
    issue_date = models.DateField(verbose_name='이슈 발생 일자')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='진행중', verbose_name='진행 상태')
    title = models.CharField(max_length=200, verbose_name='이슈 제목')
    content = models.TextField(verbose_name='이슈 내용')
    end_date = models.DateField(null=True, blank=True, verbose_name='이슈 종료일')
    case_number = models.CharField(max_length=100, null=True, blank=True, verbose_name='케이스 번호')
    target_cluster = models.ForeignKey(InstallBase, on_delete=models.CASCADE, related_name='issues', null=True, blank=True, verbose_name='대상 클러스터')
    target_node = models.ForeignKey(InstallBase, on_delete=models.CASCADE, related_name='node_issues', null=True, blank=True, verbose_name='대상 노드')
    target_node_number = models.IntegerField(null=True, blank=True, help_text='1 또는 2 (node_name_1 또는 node_name_2)', verbose_name='대상 노드 번호')
    assigned_engineer = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, verbose_name='이슈 진행자')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    deleted_at = models.DateTimeField(null=True, blank=True, verbose_name='삭제일시')

    class Meta:
        verbose_name_plural = "이슈 관리"

    def __str__(self):
        return f"{self.case_number or self.title} - {self.issue_date}"

class Part(models.Model):
    CATEGORY_CHOICES = [
        ('node', 'Node'),
        ('shelf', 'Shelf'),
        ('disk', 'Disk'),
    ]
    
    part_number = models.CharField(max_length=100, unique=True, verbose_name='파트 넘버')
    category = models.CharField(max_length=20, choices=CATEGORY_CHOICES, verbose_name='파트 종류')
    part_type = models.CharField(max_length=50, verbose_name='파트 타입')
    description = models.TextField(blank=True, verbose_name='파트 설명')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name_plural = "파트 관리"

    def __str__(self):
        return f"{self.part_number} - {self.get_category_display()}"


class InternalDisk(models.Model):
    install_base = models.ForeignKey(InstallBase, on_delete=models.CASCADE, related_name='internal_disks', verbose_name='컨트롤러')
    part = models.ForeignKey(Part, on_delete=models.PROTECT, limit_choices_to={'category': 'disk'}, verbose_name='디스크 모델')
    quantity = models.PositiveSmallIntegerField(validators=[MinValueValidator(1), MaxValueValidator(200)], verbose_name='장착 수량')

    class Meta:
        constraints = [models.UniqueConstraint(fields=['install_base', 'part'], name='uniq_installbase_internal_disk_model')]
        verbose_name = '내장 디스크'
        verbose_name_plural = '내장 디스크'

    def __str__(self):
        return f'{self.install_base} / {self.part.part_number} x {self.quantity}'


class InstallBaseShelf(models.Model):
    install_base = models.ForeignKey(InstallBase, on_delete=models.CASCADE, related_name='shelves', verbose_name='컨트롤러')
    product = models.ForeignKey(Product, on_delete=models.PROTECT, related_name='installed_shelves', limit_choices_to={'device_type': 'shelf'}, verbose_name='Shelf 모델')
    shelf_id = models.CharField(max_length=2, validators=[RegexValidator(r'^\d{2}$', 'Shelf ID는 숫자 두 자리여야 합니다.')], verbose_name='Shelf ID')
    serial_number = models.CharField(max_length=50, blank=True, default='', verbose_name='Shelf 시리얼')

    class Meta:
        ordering = ['shelf_id']
        constraints = [models.UniqueConstraint(fields=['install_base', 'shelf_id'], name='uniq_installbase_shelf_id')]
        verbose_name = '장비 Shelf'
        verbose_name_plural = '장비 Shelf'

    def __str__(self):
        return f'{self.install_base.cluster_name} / Shelf {self.shelf_id} ({self.product.model_name})'


class ShelfDisk(models.Model):
    shelf = models.ForeignKey(InstallBaseShelf, on_delete=models.CASCADE, related_name='disks', verbose_name='Shelf')
    part = models.ForeignKey('Part', on_delete=models.PROTECT, limit_choices_to={'category': 'disk'}, verbose_name='디스크 모델')
    quantity = models.PositiveSmallIntegerField(validators=[MinValueValidator(1), MaxValueValidator(200)], verbose_name='장착 수량')

    class Meta:
        constraints = [models.UniqueConstraint(fields=['shelf', 'part'], name='uniq_shelf_disk_model')]
        verbose_name = 'Shelf 장착 디스크'
        verbose_name_plural = 'Shelf 장착 디스크'

    def __str__(self):
        return f'{self.shelf} / {self.part.part_number} x {self.quantity}'

class RMAShippingAddress(models.Model):
    name = models.CharField(max_length=150, verbose_name='배송지 이름')
    address = models.CharField(max_length=500, verbose_name='배송 주소')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name', 'address']
        constraints = [models.UniqueConstraint(fields=['name', 'address'], name='uniq_rma_shipping_name_address')]
        verbose_name = 'RMA 배송 주소'
        verbose_name_plural = 'RMA 배송 주소'

    def __str__(self):
        return f'{self.name} / {self.address}'


class RMA(models.Model):
    RETURN_REQUIRED_CHOICES = [
        ('required', '반납 필요'),
        ('not_required', '반납 불필요'),
    ]
    
    RETURN_STATUS_CHOICES = [
        ('returned', '반납'),
        ('not_returned', '미반납'),
        ('not_required', '반납 불필요'),
    ]
    
    IS_DELAYED_CHOICES = [
        ('not_delivered', '배송 미완료'),
        ('delayed', '지연배송'),
        ('normal', '정상배송'),
    ]

    case_number = models.ForeignKey(Issue, on_delete=models.CASCADE, related_name='rmas', null=True, blank=True, verbose_name='케이스 번호')
    rma_number = models.CharField(max_length=100, verbose_name='RMA 번호')
    return_required = models.CharField(max_length=20, choices=RETURN_REQUIRED_CHOICES, default='required', verbose_name='반납 필요 여부')
    part = models.ForeignKey(Part, on_delete=models.PROTECT, verbose_name='파트 넘버')
    part_quantity = models.IntegerField(default=1, verbose_name='파트 수량')
    delivery_region = models.CharField(max_length=200, verbose_name='배송 지역')
    delivery_address = models.CharField(max_length=500, blank=True, verbose_name='배송 주소')
    shipping_address = models.ForeignKey(
        RMAShippingAddress, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='rmas', verbose_name='RMA 배송지 원본'
    )
    delivery_idc_location = models.ForeignKey(
        IDCLocation, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='rmas', verbose_name='IDC 배송지 원본'
    )
    delivery_date = models.DateField(null=True, blank=True, verbose_name='배송 일자')
    return_region = models.CharField(max_length=200, null=True, blank=True, verbose_name='반납 지역')
    return_address = models.CharField(max_length=500, blank=True, verbose_name='반납 주소')
    return_shipping_address = models.ForeignKey(
        RMAShippingAddress, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='return_rmas', verbose_name='RMA 반납지 원본'
    )
    return_idc_location = models.ForeignKey(
        IDCLocation, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='return_rmas', verbose_name='IDC 반납지 원본'
    )
    return_date = models.DateField(null=True, blank=True, verbose_name='반납 일자')
    is_delayed = models.CharField(max_length=20, choices=IS_DELAYED_CHOICES, default='not_delivered', verbose_name='지연 배송 여부')
    return_status = models.CharField(max_length=20, choices=RETURN_STATUS_CHOICES, default='not_returned', verbose_name='반납 여부')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    deleted_at = models.DateTimeField(null=True, blank=True, verbose_name='삭제일시')

    class Meta:
        verbose_name_plural = "RMA 관리"

    def __str__(self):
        return f"{self.rma_number} - {self.part.part_number}"

class NetAppAPIConfig(models.Model):
    """NetApp API 설정을 저장하는 모델 (싱글톤)"""
    ntap_uid = models.CharField(max_length=100, verbose_name="NTAP UID", blank=True)
    client_id = models.CharField(max_length=200, verbose_name="CLIENT ID", blank=True)
    client_secret = models.CharField(max_length=500, verbose_name="CLIENT SECRET", blank=True)
    credential_expires = models.DateField(null=True, blank=True, verbose_name="Credential 만료일")
    last_test_serial = models.CharField(max_length=100, null=True, blank=True, verbose_name="마지막 테스트 시리얼 번호")
    last_test_date = models.DateTimeField(null=True, blank=True, verbose_name="마지막 테스트 일시")
    last_test_result = models.TextField(null=True, blank=True, verbose_name="마지막 테스트 결과")
    updated_at = models.DateTimeField(auto_now=True)
    created_at = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        verbose_name = "NetApp API 설정"
        verbose_name_plural = "NetApp API 설정"
    
    def __str__(self):
        return f"NetApp API Config (Updated: {self.updated_at})"
    
    CREDENTIAL_WARN_DAYS = 30

    def credential_days_left(self, today):
        """만료일까지 남은 일수(지났으면 음수). 만료일이 없으면 None."""
        return (self.credential_expires - today).days if self.credential_expires else None

    @classmethod
    def get_config(cls):
        """싱글톤 패턴으로 설정 가져오기"""
        config, created = cls.objects.get_or_create(pk=1)
        return config

def generate_user_rank_code():
    return f'rank_{uuid.uuid4().hex}'


class UserRank(models.Model):
    """사용자 프로필에서 선택할 수 있는 직급."""
    code = models.CharField(max_length=50, unique=True, default=generate_user_rank_code, editable=False, verbose_name='직급 코드')
    name = models.CharField(max_length=50, unique=True, verbose_name='직급명')
    sort_order = models.PositiveSmallIntegerField(default=0, verbose_name='정렬 순서')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ('sort_order', 'name', 'pk')
        verbose_name = '사용자 직급'
        verbose_name_plural = '사용자 직급'

    def __str__(self):
        return self.name


class UserProfile(models.Model):
    """사용자 프로필 모델"""
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='profile', verbose_name='사용자')
    avatar_seed = models.CharField(max_length=100, default='', blank=True, verbose_name='아바타 시드', help_text='DiceBear API에서 사용할 시드 값')
    user_rank = models.CharField(max_length=50, default='researcher', verbose_name='직급')
    is_resigned = models.BooleanField(default=False, verbose_name='퇴사 여부')
    resigned_date = models.DateField(null=True, blank=True, verbose_name='퇴사일')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "사용자 프로필"
        verbose_name_plural = "사용자 프로필"

    def __str__(self):
        return f"{self.user.username} - Profile"
    
    def get_avatar_url(self):
        """아바타 그림 주소. 서버가 DiceBear에서 한 번 받아 저장해 둔 것을 내보낸다(views.avatar_image)."""
        seed = self.avatar_seed or self.user.username
        return f"/avatar/?seed={quote(seed)}"

    def get_user_rank_display(self):
        if hasattr(self, '_rank_display'):
            return self._rank_display
        rank_name = UserRank.objects.filter(code=self.user_rank).values_list('name', flat=True).first()
        return rank_name or self.user_rank
    
    def get_rank_data(self):
        """직급별로 서로 다른 후광(Glow), 테두리(Border), 배지(Badge) 데이터를 반환합니다."""
        rank_map = {
            'researcher': {
                'level': 1, 
                'label': '연구원',
                'badge': '', 
                'glow_color': 'bg-slate-400',
                'border_color': '#e2e8f0',
                'glow_opacity': '0',
                'animation': ''
            },
            'senior_researcher': {
                'level': 2, 
                'label': '선임연구원',
                'badge': '🔹', 
                'glow_color': 'bg-sky-400',
                'border_color': '#38bdf8',
                'glow_opacity': '40',
                'animation': ''
            },
            'chief_researcher': {
                'level': 3, 
                'label': '책임연구원',
                'badge': '💠', 
                'glow_color': 'bg-indigo-500',
                'border_color': '#6366f1',
                'glow_opacity': '50',
                'animation': ''
            },
            'lead_researcher': {
                'level': 4, 
                'label': '수석연구원',
                'badge': '🔮', 
                'glow_color': 'bg-purple-600',
                'border_color': '#a855f7',
                'glow_opacity': '60',
                'animation': ''
            },
            'team_leader': {
                'level': 5, 
                'label': '팀장',
                'badge': '🔱', 
                'glow_color': 'bg-emerald-500',
                'border_color': 'transparent',
                'glow_opacity': '60',
                'animation': 'rank-glow-5'
            },
            'division_head': {
                'level': 6, 
                'label': '사업부장',
                'badge': '👑', 
                'glow_color': 'bg-amber-500',
                'border_color': 'transparent',
                'glow_opacity': '80',
                'animation': 'rank-glow-6'
            }
        }
        rank_data = dict(rank_map.get(self.user_rank, rank_map['researcher']))
        rank_data['label'] = self.get_user_rank_display()
        return rank_data


class ChangeLog(models.Model):
    ACTION_CHOICES = [('create', '등록'), ('update', '수정'), ('delete', '삭제')]
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='installbase_change_logs', verbose_name='작업자',
    )
    action = models.CharField(max_length=10, choices=ACTION_CHOICES, verbose_name='작업')
    model_name = models.CharField(max_length=80, db_index=True, verbose_name='대상 종류')
    object_id = models.CharField(max_length=80, db_index=True, verbose_name='대상 ID')
    object_label = models.CharField(max_length=255, blank=True, verbose_name='대상')
    changes = models.JSONField(default=dict, blank=True, verbose_name='변경 내용')
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ('-created_at', '-pk')
        verbose_name = '변경 이력'
        verbose_name_plural = '변경 이력'

    def __str__(self):
        return f'{self.get_action_display()} · {self.model_name} · {self.object_label}'


class ActiveIQCluster(models.Model):
    """Active IQ GraphQL 동기화 결과(클러스터 단위)."""

    cluster_name = models.CharField(
        max_length=255,
        unique=True,
        db_index=True,
        help_text='InstallBase.cluster_name과 동일한 조회 키',
    )
    install_base = models.ForeignKey(
        InstallBase,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='active_iq_cluster_records',
    )
    external_id = models.TextField(blank=True)
    display_name = models.TextField(blank=True)
    os_version = models.TextField(blank=True)
    management_ip_address = models.TextField(blank=True)
    cursor_value = models.TextField(blank=True)
    synced_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Active IQ 클러스터'
        verbose_name_plural = 'Active IQ 클러스터'

    def __str__(self):
        return self.cluster_name


class ActiveIQSystem(models.Model):
    cluster = models.ForeignKey(ActiveIQCluster, related_name='systems', on_delete=models.CASCADE)
    host_name = models.TextField(blank=True)
    system_id = models.TextField(blank=True)
    platform_type = models.TextField(blank=True)
    serial_number = models.TextField(blank=True)
    os_version = models.TextField(blank=True)
    partner_serial = models.TextField(blank=True)
    contract_expiry = models.TextField(blank=True)
    asup_status = models.CharField(max_length=20, blank=True, verbose_name='AutoSupport 상태')
    asup_generated_at = models.DateTimeField(null=True, blank=True, verbose_name='마지막 AutoSupport')
    asup_subject = models.TextField(blank=True, verbose_name='마지막 AutoSupport 제목')
    asup_type = models.CharField(max_length=50, blank=True, verbose_name='마지막 AutoSupport 종류')
    health_synced_at = models.DateTimeField(null=True, blank=True, verbose_name='AutoSupport·위험 동기화 시각')
    recommended_os_version = models.CharField(max_length=50, blank=True, verbose_name='권장 ONTAP 버전')
    last_reboot_at = models.DateTimeField(null=True, blank=True, verbose_name='마지막 재부팅')
    bmc_version = models.CharField(max_length=50, blank=True, verbose_name='BMC 버전')
    adapter_slots = models.JSONField(default=list, blank=True, verbose_name='확장 슬롯')  # [{'slot': '1', 'part': 'X1148A', 'names': [...]}]

    class Meta:
        verbose_name = 'Active IQ 시스템(노드)'
        verbose_name_plural = 'Active IQ 시스템(노드)'
        ordering = ['id']


class ActiveIQSwitch(models.Model):
    """Active IQ가 보고한 클러스터 네트워크 스위치. 등록 스위치의 빈 칸 채우기와 불일치 점검에 쓴다."""
    cluster = models.ForeignKey(ActiveIQCluster, related_name='switches', on_delete=models.CASCADE)
    device_name = models.CharField(max_length=255, blank=True, verbose_name='스위치 이름')
    serial_number = models.CharField(max_length=100, blank=True, verbose_name='시리얼')
    model = models.CharField(max_length=100, blank=True, verbose_name='모델')
    role = models.CharField(max_length=50, blank=True, verbose_name='역할')
    ip_address = models.CharField(max_length=100, blank=True, verbose_name='관리 IP')
    fw_version = models.TextField(blank=True, verbose_name='펌웨어')
    rcf_version = models.CharField(max_length=255, blank=True, verbose_name='RCF')

    class Meta:
        verbose_name = 'Active IQ 스위치'
        verbose_name_plural = 'Active IQ 스위치'
        ordering = ['device_name']

    def __str__(self):
        return self.device_name or self.serial_number


class ActiveIQRisk(models.Model):
    SEVERITY_ORDER = ('CRITICAL', 'HIGH', 'MEDIUM', 'LOW', 'BEST_PRACTICE')
    SEVERITY_LABELS = {'CRITICAL': '심각', 'HIGH': '높음', 'MEDIUM': '중간', 'LOW': '낮음', 'BEST_PRACTICE': '권장 사항'}

    system = models.ForeignKey(ActiveIQSystem, related_name='risks', on_delete=models.CASCADE)
    risk_id = models.CharField(max_length=50, blank=True)
    severity = models.CharField(max_length=20, blank=True)
    severity_rank = models.PositiveSmallIntegerField(default=9)
    impact_area = models.CharField(max_length=30, blank=True)
    category = models.TextField(blank=True)
    short_name = models.TextField(blank=True)
    detail = models.TextField(blank=True)
    potential_impact = models.TextField(blank=True)
    mitigation_action = models.CharField(max_length=30, blank=True)
    corrective_name = models.TextField(blank=True)
    corrective_url = models.TextField(blank=True)

    class Meta:
        verbose_name = 'Active IQ 위험'
        verbose_name_plural = 'Active IQ 위험'
        ordering = ['severity_rank', 'risk_id']


class ActiveIQAggregate(models.Model):
    system = models.ForeignKey(ActiveIQSystem, related_name='aggregates', on_delete=models.CASCADE)
    external_aggregate_id = models.TextField(blank=True)
    name = models.TextField(blank=True)
    max_raid_size = models.TextField(blank=True)
    allocated_kb = models.TextField(blank=True)
    used_aggregate_kib = models.TextField(blank=True)
    used_capacity_percentage = models.TextField(blank=True)

    class Meta:
        verbose_name = 'Active IQ Aggregate'
        verbose_name_plural = 'Active IQ Aggregates'
        ordering = ['id']


class ActiveIQVolume(models.Model):
    system = models.ForeignKey(ActiveIQSystem, related_name='volumes', on_delete=models.CASCADE)
    name = models.TextField(blank=True)
    size_kb = models.TextField(blank=True)
    available_kb = models.TextField(blank=True)
    used_capacity_percentage = models.TextField(blank=True)
    aggregate_name = models.TextField(blank=True)

    class Meta:
        verbose_name = 'Active IQ Volume'
        verbose_name_plural = 'Active IQ Volumes'
        ordering = ['id']


class ActiveIQShelf(models.Model):
    system = models.ForeignKey(ActiveIQSystem, related_name='shelves', on_delete=models.CASCADE)
    shelf_type = models.TextField(blank=True)
    shelf_module_name = models.TextField(blank=True)
    firmware_version = models.TextField(blank=True)
    shelf_count = models.PositiveIntegerField(null=True, blank=True)

    class Meta:
        verbose_name = 'Active IQ Shelf'
        verbose_name_plural = 'Active IQ Shelves'
        ordering = ['id']


class ActiveIQShelfDetail(models.Model):
    """HA 쌍 하나에 붙은 Shelf 한 대의 Active IQ 실제값. 디스크는 모델(X+숫자)·종류·용량별 수량으로 묶어 둔다."""
    system = models.ForeignKey(ActiveIQSystem, related_name='shelf_details', on_delete=models.CASCADE)
    shelf_id = models.CharField(max_length=4)
    serial_number = models.CharField(max_length=50, blank=True)
    model = models.CharField(max_length=50, blank=True)
    bays_total = models.PositiveSmallIntegerField(null=True, blank=True)
    bays_empty = models.PositiveSmallIntegerField(null=True, blank=True)
    drives = models.JSONField(default=list, blank=True)  # [{'model': 'X357', 'type': 'SSD', 'capacity_kib': 3750000000, 'count': 20}]
    complete = models.BooleanField(default=True)  # 디스크 목록이 장착 슬롯 수보다 적게 오면 False

    class Meta:
        verbose_name = 'Active IQ Shelf 상세'
        verbose_name_plural = 'Active IQ Shelf 상세'
        ordering = ['shelf_id']


class ActiveIQDrive(models.Model):
    system = models.ForeignKey(ActiveIQSystem, related_name='drives', on_delete=models.CASCADE)
    drive_model = models.TextField(blank=True)
    drive_type = models.TextField(blank=True)
    count = models.TextField(blank=True)
    firmware_version = models.TextField(blank=True)

    class Meta:
        verbose_name = 'Active IQ Drive'
        verbose_name_plural = 'Active IQ Drives'
        ordering = ['id']


class ActiveIQPortInterface(models.Model):
    system = models.ForeignKey(ActiveIQSystem, related_name='port_interfaces', on_delete=models.CASCADE)
    slot_number = models.TextField(blank=True)
    adapter_name = models.TextField(blank=True)
    port_address = models.TextField(blank=True)
    port_status = models.TextField(blank=True)
    operational_speed_gbps = models.TextField(blank=True)
    port_role = models.TextField(blank=True)
    protocol = models.TextField(blank=True)  # ETHERNET · SAS · FC 등. 메인보드 포트는 slot_number가 '0'

    class Meta:
        verbose_name = 'Active IQ Port'
        verbose_name_plural = 'Active IQ Ports'
        ordering = ['id']


class ActiveIQSyncRun(models.Model):
    """sync_active_iq_clusters 한 번 실행한 기록. 대시보드가 마지막 실행과 실패 클러스터를 보여 준다."""
    started_at = models.DateTimeField(auto_now_add=True, db_index=True, verbose_name='시작')
    finished_at = models.DateTimeField(null=True, blank=True, verbose_name='종료')
    total = models.PositiveIntegerField(default=0, verbose_name='대상 클러스터')
    ok_count = models.PositiveIntegerField(default=0, verbose_name='성공')
    fail_count = models.PositiveIntegerField(default=0, verbose_name='실패')
    failures = models.JSONField(default=list, blank=True, verbose_name='실패 목록')  # [{'cluster': .., 'error': ..}]

    class Meta:
        verbose_name = 'Active IQ 동기화 실행'
        verbose_name_plural = 'Active IQ 동기화 실행'
        ordering = ['-started_at']


class ActiveIQChange(models.Model):
    """동기화 때 이전 값과 달라진 포트 연결·슬롯 카드."""
    KIND_LABELS = {'port_down': '포트 끊김', 'port_up': '포트 연결', 'slot_changed': '슬롯 카드 변경',
                   'slot_added': '슬롯 카드 추가', 'slot_removed': '슬롯 카드 제거'}
    cluster_name = models.CharField(max_length=100, db_index=True, verbose_name='클러스터')
    host_name = models.CharField(max_length=100, blank=True, verbose_name='노드')
    serial_number = models.CharField(max_length=100, blank=True, verbose_name='노드 시리얼')
    kind = models.CharField(max_length=20, choices=list(KIND_LABELS.items()), verbose_name='종류')
    target = models.CharField(max_length=50, verbose_name='포트·슬롯')
    before = models.CharField(max_length=200, blank=True, verbose_name='이전')
    after = models.CharField(max_length=200, blank=True, verbose_name='이후')
    detected_at = models.DateTimeField(auto_now_add=True, db_index=True, verbose_name='감지 시각')

    class Meta:
        verbose_name = 'Active IQ 변화'
        verbose_name_plural = 'Active IQ 변화'
        ordering = ['-detected_at', 'cluster_name', 'host_name', 'target']


class ActiveIQNetworkPort(models.Model):
    """ONTAP 네트워크 포트(물리·ifgrp·VLAN). 물리 포트의 interface_group이 소속 ifgrp 이름이다."""
    system = models.ForeignKey(ActiveIQSystem, related_name='network_ports', on_delete=models.CASCADE)
    port = models.TextField(blank=True)
    port_type = models.TextField(blank=True)
    role = models.TextField(blank=True)
    link = models.TextField(blank=True)
    interface_group = models.TextField(blank=True)
    broadcast_domain = models.TextField(blank=True)
    ipspace = models.TextField(blank=True)
    speed_mbps = models.TextField(blank=True)
    mtu = models.TextField(blank=True)

    class Meta:
        verbose_name = 'Active IQ Network Port'
        verbose_name_plural = 'Active IQ Network Ports'
        ordering = ['id']


class ActiveIQLogicalInterface(models.Model):
    system = models.ForeignKey(ActiveIQSystem, related_name='logical_interfaces', on_delete=models.CASCADE)
    vserver_index = models.IntegerField(default=0)
    vserver_name = models.TextField(blank=True)
    name = models.TextField(blank=True)
    ip_address = models.TextField(blank=True)
    admin_status = models.TextField(blank=True)
    operation_status = models.TextField(blank=True)
    data_protocols = models.TextField(blank=True)
    home_port = models.TextField(blank=True)
    home_node = models.TextField(blank=True)
    current_node = models.TextField(blank=True)
    current_port = models.TextField(blank=True)
    failover_policy = models.TextField(blank=True)
    auto_revert_to_home = models.TextField(blank=True)

    class Meta:
        verbose_name = 'Active IQ LIF'
        verbose_name_plural = 'Active IQ LIFs'
        ordering = ['vserver_index', 'id']

class RackLayout(models.Model):
    service_name = models.CharField(max_length=200, blank=True, default='', verbose_name='서비스명')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = '멀티 Rack 구성도'
        verbose_name_plural = '멀티 Rack 구성도'

    def __str__(self):
        return self.service_name or f'Rack 구성도 #{self.pk}'


class Rack(models.Model):
    """고객사별 랙 구성도. 기존 InstallBase 데이터는 수정하지 않습니다."""
    RACK_TYPE_SERVER = 'server'
    RACK_TYPE_NETAPP = 'netapp_storage'
    RACK_TYPE_CHOICES = [
        (RACK_TYPE_SERVER, '서버 랙'),
        (RACK_TYPE_NETAPP, 'NetApp 스토리지 랙'),
    ]

    customer = models.ForeignKey(Customer, on_delete=models.CASCADE, related_name='racks', verbose_name='고객사')
    layout = models.ForeignKey(RackLayout, on_delete=models.SET_NULL, null=True, blank=True, related_name='racks', verbose_name='Rack 구성도')
    # 내부 식별용 이름. 등록 화면에서는 상면 번호와 랙 종류로 자동 생성합니다.
    name = models.CharField(max_length=100, verbose_name='Rack 이름')
    rack_type = models.CharField(max_length=30, choices=RACK_TYPE_CHOICES, default=RACK_TYPE_NETAPP, verbose_name='랙 종류')
    location = models.CharField(max_length=200, verbose_name='설치 위치')  # legacy text; retained for backward compatibility
    idc_location = models.ForeignKey(IDCLocation, on_delete=models.SET_NULL, null=True, blank=True, related_name='racks', verbose_name='IDC 설치 위치')
    floor = models.CharField(max_length=50, blank=True, default='', verbose_name='층수')
    space_number = models.CharField(max_length=100, blank=True, default='', verbose_name='상면 번호')
    total_u = models.PositiveSmallIntegerField(default=42, verbose_name='랙 높이(U)')
    width_mm = models.PositiveSmallIntegerField(default=600, verbose_name='폭(mm)')
    depth_mm = models.PositiveSmallIntegerField(default=1000, verbose_name='깊이(mm)')
    layout_order = models.PositiveSmallIntegerField(default=0, db_index=True, verbose_name='구성도 표시 순서')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    deleted_at = models.DateTimeField(null=True, blank=True, verbose_name='삭제일시')
    archived_placements = models.JSONField(default=list, blank=True, verbose_name='보관된 배치 정보')

    class Meta:
        ordering = ['customer__name', 'location', 'name']
        constraints = [models.UniqueConstraint(fields=['customer', 'location', 'name'], name='uniq_customer_location_rack')]
        verbose_name = 'Rack 구성도'
        verbose_name_plural = 'Rack 구성도'

    def __str__(self):
        return f'{self.customer} / {self.location} / {self.name}'


class RackPlacement(models.Model):
    """기존 InstallBase 장비를 랙의 U 위치에 배치합니다."""
    rack = models.ForeignKey(Rack, on_delete=models.CASCADE, related_name='placements', verbose_name='Rack')
    asset = models.ForeignKey(InstallBase, on_delete=models.PROTECT, related_name='rack_placements', null=True, blank=True, verbose_name='스토리지 장비')
    switch = models.ForeignKey(ClusterSwitch, on_delete=models.PROTECT, related_name='rack_placements', null=True, blank=True, verbose_name='스위치')
    switch_member = models.CharField(max_length=10, blank=True, default='', verbose_name='스위치 배치 단위',
                                    choices=[('1', '#1'), ('2', '#2'), ('pair', '트윈레일 세트'), ('legacy', '기존 세트 · 전환 필요')])
    # 노드마다 섀시가 따로인 모델(AFX)은 노드별로 배치한다. 빈값은 HA 한 덩어리 배치
    asset_node = models.CharField(max_length=1, blank=True, default='', verbose_name='컨트롤러 배치 노드', choices=[('1', 'Node 1'), ('2', 'Node 2')])
    shelf = models.ForeignKey(InstallBaseShelf, on_delete=models.PROTECT, related_name='rack_placements', null=True, blank=True, verbose_name='Shelf')
    blank_note = models.CharField(max_length=200, blank=True, verbose_name='Blank 메모')
    start_u = models.PositiveSmallIntegerField(verbose_name='시작 U')
    height_u = models.PositiveSmallIntegerField(default=2, verbose_name='장비 높이(U)')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-start_u']
        constraints = [
            models.UniqueConstraint(fields=['rack', 'asset', 'asset_node'], name='uniq_asset_node_per_rack'),
            models.CheckConstraint(condition=models.Q(asset_node='') | models.Q(asset__isnull=False, asset_node__in=['1', '2']), name='valid_asset_placement_node'),
            models.UniqueConstraint(fields=['rack', 'switch', 'switch_member'], name='uniq_switch_member_per_rack'),
            models.UniqueConstraint(fields=['switch', 'switch_member'], condition=models.Q(switch_member__in=['1', '2', 'pair']), name='uniq_switch_member_global'),
            models.CheckConstraint(condition=(models.Q(switch__isnull=True, switch_member='') | models.Q(switch__isnull=False, switch_member__in=['1', '2', 'pair', 'legacy'])), name='valid_switch_placement_member'),
            models.UniqueConstraint(fields=['rack', 'shelf'], name='uniq_shelf_per_rack'),
        ]
        verbose_name = 'Rack 장비 배치'
        verbose_name_plural = 'Rack 장비 배치'

    def clean(self):
        from django.core.exceptions import ValidationError
        has_blank_note = bool(self.blank_note.strip())
        if sum((bool(self.asset_id), bool(self.switch_id), bool(self.shelf_id), has_blank_note)) != 1:
            raise ValidationError('스토리지, 스위치, Shelf 또는 메모가 있는 Blank 중 하나만 지정해야 합니다.')
        if self.asset_id and self.asset.customer_id != self.rack.customer_id:
            raise ValidationError('장비와 Rack의 고객사가 일치하지 않습니다.')
        if self.asset_node and not (self.asset_id and self.asset.places_per_node and self.asset_node in ('1', '2')):
            raise ValidationError('노드별 배치는 노드마다 섀시가 따로인 컨트롤러(AFX)만 할 수 있습니다.')
        if self.asset_id and self.asset.places_per_node:
            # 같은 노드를 두 번, 또는 HA 한 덩어리 배치와 노드 배치를 함께 둘 수 없다
            taken = self.asset.rack_placements.exclude(pk=self.pk)
            if self.asset_node:
                taken = taken.filter(asset_node__in=['', self.asset_node])
            if taken.exists():
                raise ValidationError('같은 컨트롤러 노드가 이미 배치되어 있습니다.')
        if self.switch_id and self.switch.customer_id and self.switch.customer_id != self.rack.customer_id:
            raise ValidationError('스위치와 Rack의 고객사가 일치하지 않습니다.')
        if self.switch_id:
            if self.switch.idc_location_id != self.rack.idc_location_id:
                raise ValidationError('스위치와 Rack의 IDC가 일치하지 않습니다.')
            if self.switch_member == 'legacy':
                if not self.pk or not RackPlacement.objects.filter(pk=self.pk, switch=self.switch, switch_member='legacy').exists():
                    raise ValidationError('새 스위치 배치는 #1, #2 또는 트윈레일 세트로 지정하세요.')
            elif self.switch_member == 'pair':
                if not self.switch.is_twin_rack_pair or self.height_u != 1:
                    raise ValidationError('트윈레일 스위치 두 대는 한 세트로 1U에 배치하세요.')
            elif self.switch_member in ('1', '2'):
                if self.switch.is_twin_rack_pair:
                    raise ValidationError('트윈레일 스위치는 두 대를 함께 배치하세요.')
                model = getattr(self.switch, f'switch_model_{self.switch_member}')
                if model and self.height_u != model.unit_height:
                    raise ValidationError('스위치 모델의 Unit 높이와 일치해야 합니다.')
            else:
                raise ValidationError('스위치 #1, #2 또는 세트를 선택하세요.')
            conflicts = self.switch.rack_placements.exclude(pk=self.pk)
            if self.switch_member in ('1', '2'):
                conflicts = conflicts.filter(switch_member__in=[self.switch_member, 'pair', 'legacy'])
            if conflicts.exists():
                raise ValidationError('같은 스위치 장비가 이미 배치되어 있습니다.')
        elif self.switch_member:
            raise ValidationError('스위치 외 장비에는 스위치 배치 단위를 지정할 수 없습니다.')
        if self.shelf_id and (
            self.shelf.install_base.customer_id != self.rack.customer_id
            or self.shelf.install_base.idc_location_id != self.rack.idc_location_id
        ):
            raise ValidationError('Shelf와 Rack의 고객사 및 IDC가 일치하지 않습니다.')
        if self.start_u < 1 or self.height_u < 1 or self.start_u + self.height_u - 1 > self.rack.total_u:
            raise ValidationError('장비의 U 위치가 랙 범위를 벗어납니다.')
        overlaps = RackPlacement.objects.filter(rack=self.rack).exclude(pk=self.pk)
        new_bottom, new_top = self.start_u, self.start_u + self.height_u - 1
        for item in overlaps:
            old_bottom, old_top = item.start_u, item.start_u + item.height_u - 1
            if new_bottom <= old_top and old_bottom <= new_top:
                raise ValidationError(f'U{item.start_u}~U{old_top} 장비와 위치가 겹칩니다.')


from .kb_models import KBAttachment, KBNotebook, KBPage, KBSection  # noqa: E402,F401
from .lab_models import LabAuditLog, LabDevice, LabDeviceIP, LabHost, LabSyncState, LabTask, LabVM  # noqa: E402,F401
from .device_models import TrustedDevice  # noqa: E402,F401
