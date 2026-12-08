import json
import re

from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import UserCreationForm
from django.core.exceptions import ValidationError
from django.db.models import Q
from .models import InstallBase, InstallBaseShelf, ShelfDisk, InternalDisk, Product, ClusterSwitch, SwitchModel, Issue, RMA, RMAShippingAddress, Part, IDCLocation, Customer, StorageSwitchConnection, FabricPoolSwitchConnection, StorageNetworkConnection, UserProfile, UserRank
from .switch_topology import controller_cluster_ports, controller_storage_ports, storage_switch_platform, switch_isl_ports, switch_platform, switch_port_count


class CommaSeparatedIntegerField(forms.CharField):
    def to_python(self, value):
        if isinstance(value, list):
            return value
        values = [item.strip() for item in (value or '').split(',') if item.strip()]
        try:
            return [int(item) for item in values]
        except ValueError as error:
            raise ValidationError('숫자를 쉼표로 구분해 입력하세요.') from error

    def prepare_value(self, value):
        return ', '.join(str(item) for item in value) if isinstance(value, (list, tuple)) else value


class CommaSeparatedTextField(forms.CharField):
    def to_python(self, value):
        if isinstance(value, list):
            return value
        return [item.strip() for item in (value or '').split(',') if item.strip()]

    def prepare_value(self, value):
        return ', '.join(value) if isinstance(value, (list, tuple)) else value


class ProductHardwareRuleForm(forms.ModelForm):
    cluster_ports = CommaSeparatedTextField(required=False, label='노드당 클러스터 포트', help_text='예: e3a, e3b')
    max_disk_count = forms.IntegerField(
        min_value=0, max_value=200, label='내장 디스크 최대 수량',
        help_text='컨트롤러 섀시의 내장 디스크 슬롯 수입니다. 내장 디스크가 없으면 0을 입력하세요.',
        widget=forms.NumberInput(attrs={'min': 0, 'max': 200, 'step': 1}),
    )

    class Meta:
        model = Product
        fields = ('max_disk_count', 'controller_node_count', 'cluster_ports', 'fabric_pool_ports_per_node', 'storage_ports_per_node')


class ProductHardwareRuleCreateForm(ProductHardwareRuleForm):
    class Meta(ProductHardwareRuleForm.Meta):
        fields = (
            'lineup', 'model_name', 'unit_height', 'max_disk_count',
            'controller_node_count', 'cluster_ports',
            'fabric_pool_ports_per_node', 'storage_ports_per_node',
        )

    def clean_model_name(self):
        model_name = self.cleaned_data['model_name'].strip()
        lineup = self.data.get('lineup', '').strip()
        if Product.objects.filter(
            device_type='controller', lineup=lineup, model_name__iexact=model_name,
        ).exists():
            raise ValidationError('같은 라인업에 동일한 컨트롤러 모델이 이미 등록되어 있습니다.')
        return model_name

    def save(self, commit=True):
        product = super().save(commit=False)
        product.device_type = 'controller'
        if commit:
            product.save()
        return product


class ShelfHardwareRuleForm(forms.ModelForm):
    max_disk_count = forms.IntegerField(
        min_value=1, max_value=200, label='디스크 슬롯 수',
        help_text='Shelf에 꽂을 수 있는 디스크 수입니다. 장비 등록 때 Shelf 디스크 수량이 이 값을 넘지 않는지 확인합니다.',
        widget=forms.NumberInput(attrs={'min': 1, 'max': 200, 'step': 1}),
    )

    class Meta:
        model = Product
        fields = ('model_name', 'unit_height', 'max_disk_count')

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # 모델 검사(clean)가 Shelf 규칙(라인업 없음)으로 돌도록 저장 전에 구분을 정해 둔다
        self.instance.device_type = 'shelf'
        self.instance.lineup = ''

    def clean_model_name(self):
        model_name = self.cleaned_data['model_name'].strip()
        if Product.objects.filter(device_type='shelf', model_name__iexact=model_name).exclude(pk=self.instance.pk).exists():
            raise ValidationError('같은 Shelf 모델이 이미 등록되어 있습니다.')
        return model_name

    def save(self, commit=True):
        product = super().save(commit=False)
        product.device_type = 'shelf'
        product.lineup = ''
        if commit:
            product.save()
        return product


class SwitchHardwareRuleForm(forms.ModelForm):
    isl_ports = CommaSeparatedIntegerField(required=False, label='ISL 포트', help_text='예: 35, 36')

    class Meta:
        model = SwitchModel
        fields = ('port_count', 'isl_ports', 'supports_cluster', 'supports_fabric_pool', 'supports_storage')


class SwitchHardwareRuleCreateForm(SwitchHardwareRuleForm):
    class Meta(SwitchHardwareRuleForm.Meta):
        fields = (
            'model_name', 'rack_mount_mode', 'unit_height', 'port_count', 'isl_ports',
            'supports_cluster', 'supports_fabric_pool', 'supports_storage',
        )

    def clean_model_name(self):
        model_name = self.cleaned_data['model_name'].strip()
        if SwitchModel.objects.filter(model_name__iexact=model_name).exists():
            raise ValidationError('동일한 스위치 모델이 이미 등록되어 있습니다.')
        return model_name


class SelfProfileForm(forms.Form):
    last_name = forms.CharField(max_length=150, required=False, label='성')
    first_name = forms.CharField(max_length=150, required=False, label='이름')
    email = forms.EmailField(required=False, label='이메일')
    avatar_seed = forms.CharField(max_length=100, required=False, label='아바타 시드')

    def __init__(self, *args, user, **kwargs):
        super().__init__(*args, **kwargs)
        profile, _ = UserProfile.objects.get_or_create(user=user)
        self.user = user
        self.profile = profile
        if not self.is_bound:
            self.initial.update({
                'last_name': user.last_name, 'first_name': user.first_name,
                'email': user.email, 'avatar_seed': profile.avatar_seed,
            })

    def save(self):
        self.user.last_name = self.cleaned_data['last_name']
        self.user.first_name = self.cleaned_data['first_name']
        self.user.email = self.cleaned_data['email']
        self.user.save(update_fields=['last_name', 'first_name', 'email'])
        self.profile.avatar_seed = self.cleaned_data['avatar_seed']
        self.profile.save(update_fields=['avatar_seed', 'updated_at'])
        return self.user


class UserRankForm(forms.ModelForm):
    class Meta:
        model = UserRank
        fields = ('name', 'sort_order')
        labels = {'name': '직급명', 'sort_order': '정렬 순서'}


def _configure_rank_choices(form, current_code=None):
    choices = list(UserRank.objects.values_list('code', 'name'))
    if current_code and current_code not in {code for code, _ in choices}:
        choices.append((current_code, current_code))
    form.fields['user_rank'].choices = choices


class ManagedUserCreationForm(UserCreationForm):
    first_name = forms.CharField(max_length=150, required=False, label='이름')
    last_name = forms.CharField(max_length=150, required=False, label='성')
    email = forms.EmailField(required=False, label='이메일')
    user_rank = forms.ChoiceField(choices=(), label='직급')
    is_active = forms.BooleanField(required=False, initial=True, label='활성 계정')
    is_staff = forms.BooleanField(required=False, label='시스템 관리자')

    class Meta(UserCreationForm.Meta):
        model = get_user_model()
        fields = ('username', 'last_name', 'first_name', 'email', 'user_rank', 'is_active', 'is_staff')

    def __init__(self, *args, actor, **kwargs):
        super().__init__(*args, **kwargs)
        self.actor = actor
        _configure_rank_choices(self)
        if not actor.is_superuser:
            self.fields.pop('is_staff')

    def save(self, commit=True):
        user = super().save(commit=False)
        user.first_name = self.cleaned_data['first_name']
        user.last_name = self.cleaned_data['last_name']
        user.email = self.cleaned_data['email']
        user.is_active = self.cleaned_data['is_active']
        user.is_staff = self.cleaned_data.get('is_staff', False)
        if commit:
            user.save()
            profile, _ = UserProfile.objects.get_or_create(user=user)
            profile.user_rank = self.cleaned_data['user_rank']
            profile.save(update_fields=['user_rank', 'updated_at'])
        return user


class ManagedUserUpdateForm(forms.ModelForm):
    user_rank = forms.ChoiceField(choices=(), label='직급')
    is_resigned = forms.BooleanField(required=False, label='퇴사 처리')
    resigned_date = forms.DateField(required=False, widget=forms.DateInput(attrs={'type': 'date'}), label='퇴사일')

    class Meta:
        model = get_user_model()
        fields = ('username', 'last_name', 'first_name', 'email', 'is_active', 'is_staff')

    def __init__(self, *args, actor, **kwargs):
        super().__init__(*args, **kwargs)
        self.actor = actor
        profile, _ = UserProfile.objects.get_or_create(user=self.instance)
        self.profile = profile
        _configure_rank_choices(self, profile.user_rank)
        self.fields['user_rank'].initial = profile.user_rank
        self.fields['is_resigned'].initial = profile.is_resigned
        self.fields['resigned_date'].initial = profile.resigned_date
        if not actor.is_superuser:
            self.fields.pop('is_staff')

    def clean(self):
        cleaned = super().clean()
        if self.instance == self.actor and not cleaned.get('is_active', True):
            self.add_error('is_active', '본인 계정은 비활성화할 수 없습니다.')
        if cleaned.get('is_resigned') and not cleaned.get('resigned_date'):
            self.add_error('resigned_date', '퇴사 처리 시 퇴사일을 입력하세요.')
        return cleaned

    def save(self, commit=True):
        user = super().save(commit=commit)
        self.profile.user_rank = self.cleaned_data['user_rank']
        self.profile.is_resigned = self.cleaned_data['is_resigned']
        self.profile.resigned_date = self.cleaned_data.get('resigned_date')
        if commit:
            self.profile.save(update_fields=['user_rank', 'is_resigned', 'resigned_date', 'updated_at'])
        return user


class IDCLocationSelect(forms.Select):
    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        option = super().create_option(name, value, label, selected, index, subindex, attrs)
        if getattr(value, 'instance', None):
            option['attrs']['data-address'] = value.instance.address or ''
            option['attrs']['data-detail'] = value.instance.detail or ''
        return option


def _configure_idc_choices(form):
    instance = form.instance
    customer_id = form.data.get('customer') if form.is_bound else form.initial.get('customer')
    try:
        customer_id = int(customer_id) if customer_id else None
    except (TypeError, ValueError):
        customer_id = None
    country = None
    if 'country' in form.fields:
        country = form.data.get('country') if form.is_bound else (getattr(instance, 'country', None) or form.initial.get('country'))
    choices = Q(customer_id=customer_id, is_active=True) if customer_id else Q(pk__in=[])
    if country:
        choices &= Q(country=country)
    # Keep historical links by primary key, even if their IDC belongs to another customer.
    if instance.pk and customer_id == instance.customer_id and instance.idc_location_id:
        choices |= Q(pk=instance.idc_location_id)
    form.fields['idc_location'].queryset = IDCLocation.objects.filter(choices).select_related('customer').order_by('customer__name', 'name', 'pk')


def _valid_idc_customer(form, customer, idc):
    return customer and (idc.customer_id == customer.pk or (
        form.instance.pk and customer.pk == form.instance.customer_id
        and idc.pk == form.instance.idc_location_id
    ))


def _valid_installbase_idc(form, customer, country, idc):
    if (
        form.instance.pk
        and customer
        and customer.pk == form.instance.customer_id
        and country == form.instance.country
        and idc.pk == form.instance.idc_location_id
    ):
        return True
    if not customer or idc.customer_id != customer.pk:
        return False
    if idc.country == country:
        return True
    return False


class InstallBaseForm(forms.ModelForm):
    shelves_payload = forms.CharField(required=False, widget=forms.HiddenInput)
    internal_disks_payload = forms.CharField(required=False, widget=forms.HiddenInput, label='내장 디스크 구성')
    cluster_connections_payload = forms.CharField(required=False, widget=forms.HiddenInput, label='클러스터 포트 연결')
    fabric_pool_connections_payload = forms.CharField(required=False, widget=forms.HiddenInput, label='FabricPool 포트 연결')
    storage_network_connections_payload = forms.CharField(required=False, widget=forms.HiddenInput, label='스토리지 스위치 포트 연결')

    idc_location = forms.ModelChoiceField(
        queryset=IDCLocation.objects.none(), required=False, label='설치 위치(IDC)',
        empty_label='IDC를 선택하세요', widget=IDCLocationSelect
    )

    class Meta:
        model = InstallBase
        # 담당 엔지니어는 '담당 엔지니어' 메뉴에서만 바꾼다(engineer 앱이 이 필드를 클러스터 배정에 맞춰 둔다)
        exclude = ('location', 'shelf_models', 'disk_info', 'internal_disk_count', 'assigned_engineers')
        widgets = {
            'install_date': forms.DateInput(attrs={'type': 'date'}),
            'contract_end_date': forms.DateInput(attrs={'type': 'date'}),
            'maintenance_start': forms.DateInput(attrs={'type': 'date'}),
            'maintenance_end': forms.DateInput(attrs={'type': 'date'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['maintenance_start'].required = False
        self.fields['maintenance_end'].required = False
        for index in (1, 2):
            field_name = f'node_name_{index}'
            self.fields[field_name].widget.attrs.update({
                'autocomplete': 'off',
                'autocapitalize': 'none',
                'spellcheck': 'false',
                'data-node-name-index': str(index),
                'data-initial-node-value': (
                    getattr(self.instance, field_name, '') or ''
                    if self.instance.pk else ''
                ),
            })
        product_choices = Q(device_type='controller', is_active=True)
        if self.instance.pk and self.instance.product_id:
            product_choices |= Q(pk=self.instance.product_id)
        self.fields['product'].queryset = Product.objects.filter(product_choices).order_by('lineup', 'model_name')
        _configure_idc_choices(self)
        if self.instance.pk and not self.is_bound:
            self.initial['cluster_connections_payload'] = json.dumps([
                {
                    'node_index': row.node_index,
                    'controller_port': row.controller_port,
                    'switch_member': row.switch_member,
                    'switch_port': row.switch_port,
                }
                for row in self.instance.cluster_port_connections.all()
            ])
            self.initial['fabric_pool_connections_payload'] = json.dumps([
                {
                    'node_index': row.node_index,
                    'controller_port': row.controller_port,
                    'switch_member': row.switch_member,
                    'switch_port': row.switch_port,
                }
                for row in self.instance.fabric_pool_port_connections.all()
            ])
            self.initial['storage_network_connections_payload'] = json.dumps([
                {'node_index': row.node_index, 'shelf_id': row.shelf_id, 'port': row.port,
                 'switch_member': row.switch_member, 'switch_port': row.switch_port}
                for row in self.instance.storage_network_connections.all()
            ])

    def save(self, commit=True):
        instance = super().save(commit=False)
        instance.internal_disk_count = sum(disk['quantity'] for disk in self.cleaned_data['internal_disks_payload'])
        idc = self.cleaned_data.get('idc_location')
        instance.idc_location = idc
        if idc:
            instance.location = idc.name
        elif not instance.location:
            instance.location = '미지정'
        if commit:
            instance.save()
            self.save_m2m()
        return instance

    def clean(self):
        cleaned = super().clean()
        customer, country, idc = cleaned.get('customer'), cleaned.get('country'), cleaned.get('idc_location')
        if idc and not _valid_installbase_idc(self, customer, country, idc):
            self.add_error('idc_location', '선택한 IDC는 장비의 고객사와 국가에 속하지 않습니다.')
        product = cleaned.get('product')
        internal_disk_count = sum(disk['quantity'] for disk in cleaned.get('internal_disks_payload', []))
        if product and internal_disk_count > product.max_disk_count:
            self.add_error('internal_disks_payload', f'이 모델의 내장 디스크 최대 수는 {product.max_disk_count}장입니다.')
        if product and product.controller_node_count == 1:
            for field_name in ('serial_number_2', 'node_name_2', 'node_number_2', 'node2_mgmt_ip', 'node2_bmc_ip'):
                cleaned[field_name] = None
        elif self.instance.pk:
            node_name_1 = (cleaned.get('node_name_1') or '').strip()
            node_name_2 = (cleaned.get('node_name_2') or '').strip()
            node_2_edited = self.data.get('node_name_2_edited') == '1'
            existing_node_2 = self.instance.node_name_2 or ''
            if (
                not node_2_edited
                and existing_node_2
                and node_name_1
                and node_name_2 == node_name_1
                and node_name_2 != existing_node_2
            ):
                cleaned['node_name_2'] = existing_node_2
        if self.instance.pk:
            protected_node_fields = ['node_number_1']
            if not product or product.controller_node_count != 1:
                protected_node_fields.append('node_number_2')
            for field_name in protected_node_fields:
                existing_value = getattr(self.instance, field_name)
                if existing_value is not None and cleaned.get(field_name) is None:
                    self.add_error(field_name, '기존 노드 번호가 비어 저장되지 않도록 보호했습니다. 번호를 다시 선택하세요.')
        if self.instance.pk and (
            self.instance.rack_placements.exists()
            or self.instance.shelves.filter(rack_placements__isnull=False).exists()
        ):
            customer = cleaned.get('customer')
            idc = cleaned.get('idc_location')
            if customer and customer.pk != self.instance.customer_id:
                self.add_error('customer', 'Rack 배치를 먼저 제거한 뒤 고객사를 변경하세요.')
            if 'idc_location' in cleaned and getattr(idc, 'pk', None) != self.instance.idc_location_id:
                self.add_error('idc_location', 'Rack 배치를 먼저 제거한 뒤 IDC를 변경하세요.')
        connection_mode = self.data.get('switch_type') or self.data.get('switch_type_toggle')
        switched = connection_mode == 'switched' or (
            connection_mode is None and str(self.data.get('is_switch_connected', '')).lower() in {'true', '1', 'on'}
        )
        cluster_switch = cleaned.get('cluster_switch')
        if switched and not cluster_switch:
            self.add_error('cluster_switch', 'Switched Cluster는 연결할 클러스터 스위치를 선택하세요.')
        if not switched:
            cleaned['cluster_connections_payload'] = []
        fabric_pool_connected = self.data.get('fabric_pool_type') == 'connected' or str(
            self.data.get('is_fabric_pool_connected', '')
        ).lower() in {'true', '1', 'on'}
        if fabric_pool_connected and not cleaned.get('fabric_pool_switch'):
            self.add_error('fabric_pool_switch', 'FabricPool 연동은 연결할 스위치를 선택하세요.')
        if not fabric_pool_connected:
            cleaned['fabric_pool_connections_payload'] = []
        storage_connected = self._storage_switch_connected()
        cleaned['is_storage_switch_connected'] = storage_connected
        if storage_connected and not cleaned.get('storage_switch'):
            self.add_error('storage_switch', '스토리지 스위치 연동은 연결할 스위치를 선택하세요.')
        elif storage_connected:
            need = storage_switch_platform(cleaned.get('product'))
            if not need:
                self.add_error('storage_switch', '이 컨트롤러는 스토리지 스위치를 연결할 수 없습니다. (AFX, NS224 지원 AFF만)')
            elif switch_platform(cleaned['storage_switch']) != need:
                self.add_error('storage_switch', f'이 컨트롤러는 Nexus {need} 스토리지 스위치만 연결할 수 있습니다.')
        if not storage_connected:
            cleaned['storage_switch'] = None
            cleaned['storage_network_connections_payload'] = []
        return cleaned

    def _storage_switch_connected(self):
        mode = self.data.get('storage_switch_mode')
        if mode is not None:
            return mode == 'connected'
        return str(self.data.get('is_storage_switch_connected', '')).lower() in {'true', '1', 'on'}

    def clean_storage_network_connections_payload(self):
        raw = self.cleaned_data.get('storage_network_connections_payload') or '[]'
        try:
            rows = json.loads(raw)
        except (TypeError, ValueError):
            raise ValidationError('스토리지 스위치 포트 연결 정보 형식이 올바르지 않습니다.')
        if not isinstance(rows, list) or len(rows) > 200:
            raise ValidationError('스토리지 스위치 포트 연결 정보가 올바르지 않습니다.')
        if not self._storage_switch_connected() or not rows:
            return []
        try:
            storage_switch = ClusterSwitch.objects.select_related('switch_model_1', 'switch_model_2').get(
                pk=self.data.get('storage_switch'), switch_type='storage', deleted_at__isnull=True
            )
        except (ClusterSwitch.DoesNotExist, TypeError, ValueError):
            raise ValidationError('스토리지 스위치를 확인하세요.')
        product = Product.objects.filter(pk=self.data.get('product') or self.instance.product_id).first()
        node_count = 1 if (product and product.controller_node_count == 1) or not (
            self.data.get('node_name_2') or self.data.get('serial_number_2')
        ) else 2
        shelf_ids = {row['shelf_id'] for row in self.cleaned_data.get('shelves_payload') or []}

        cleaned, endpoint_ports, physical_ports = [], set(), set()
        for row in rows:
            try:
                node_index = row.get('node_index')
                node_index = int(node_index) if node_index not in (None, '') else None
                shelf_id = str(row.get('shelf_id') or '').strip()
                port = str(row.get('port', '')).strip()
                switch_member = str(row.get('switch_member', '')).strip()
                switch_port = int(row.get('switch_port'))
            except (AttributeError, TypeError, ValueError):
                raise ValidationError('장비, 포트, 스위치 및 스위치 포트를 모두 입력하세요.')
            if bool(shelf_id) == bool(node_index):
                raise ValidationError('연결할 장비(노드 또는 Shelf)를 하나 선택하세요.')
            if node_index and not 1 <= node_index <= node_count:
                raise ValidationError(f'Node {node_index}는 이 장비에 없습니다.')
            if shelf_id and shelf_id not in shelf_ids:
                raise ValidationError(f'Shelf {shelf_id}는 등록된 Shelf가 아닙니다. Shelf 구성을 먼저 입력하세요.')
            if not port or len(port) > 20 or not re.fullmatch(r'[A-Za-z0-9._:/-]+', port):
                raise ValidationError('장비 포트는 20자 이내의 영문, 숫자, . _ : / -로 입력하세요. (예: e2a, A-e0a)')
            if switch_member not in {'1', '2'}:
                raise ValidationError('스위치 #1 또는 #2를 선택하세요.')
            if product and product.lineup == 'AFX' and port[-1:] in ('a', 'b') and switch_member != {'a': '1', 'b': '2'}[port[-1]]:
                raise ValidationError(f'AFX는 a 포트를 Switch #1, b 포트를 Switch #2에 연결합니다. ({port})')
            fixed_ports = dict(controller_storage_ports(product)) if product and node_index else {}
            if fixed_ports and port not in fixed_ports:
                raise ValidationError(f'{product.model_name}의 NVMe Storage 포트는 {" / ".join(fixed_ports)}입니다. ({port})')
            if not 1 <= switch_port <= switch_port_count(storage_switch) or switch_port in switch_isl_ports(storage_switch):
                raise ValidationError(f'{switch_port}번은 이 스토리지 스위치에서 쓸 수 없는 포트입니다.')
            endpoint_key = (node_index, shelf_id, port.lower())
            physical_key = (switch_member, switch_port)
            if endpoint_key in endpoint_ports or physical_key in physical_ports:
                raise ValidationError('같은 장비 포트 또는 스위치 포트를 중복 사용할 수 없습니다.')
            endpoint_ports.add(endpoint_key)
            physical_ports.add(physical_key)
            cleaned.append({'node_index': node_index, 'shelf_id': shelf_id, 'port': port,
                            'switch_member': switch_member, 'switch_port': switch_port})

        occupied = StorageNetworkConnection.objects.filter(switch=storage_switch)
        if self.instance.pk:
            occupied = occupied.exclude(install_base=self.instance)
        collision = physical_ports & set(occupied.values_list('switch_member', 'switch_port'))
        if collision:
            member, port = sorted(collision)[0]
            raise ValidationError(f'스토리지 Switch #{member}의 {port}번 포트는 다른 장비에서 사용 중입니다.')
        return cleaned

    def save_storage_network_connections(self, install_base):
        install_base.storage_network_connections.all().delete()
        if not install_base.is_storage_switch_connected or not install_base.storage_switch_id:
            return
        StorageNetworkConnection.objects.bulk_create([
            StorageNetworkConnection(install_base=install_base, switch=install_base.storage_switch, **row)
            for row in self.cleaned_data.get('storage_network_connections_payload', [])
        ])

    def clean_cluster_connections_payload(self):
        raw = self.cleaned_data.get('cluster_connections_payload') or '[]'
        try:
            rows = json.loads(raw)
        except (TypeError, ValueError):
            raise ValidationError('클러스터 포트 연결 정보 형식이 올바르지 않습니다.')
        if not isinstance(rows, list) or len(rows) > 80:
            raise ValidationError('클러스터 포트 연결 정보가 올바르지 않습니다.')

        product_id = self.data.get('product') or self.instance.product_id
        switch_id = self.data.get('cluster_switch') or self.instance.cluster_switch_id
        try:
            product = Product.objects.get(pk=product_id, device_type='controller')
            cluster_switch = ClusterSwitch.objects.select_related('switch_model_1', 'switch_model_2').get(
                pk=switch_id, deleted_at__isnull=True
            )
        except (Product.DoesNotExist, ClusterSwitch.DoesNotExist, TypeError, ValueError):
            return [] if not rows else self._invalid_connections('선택한 모델 또는 클러스터 스위치를 확인하세요.')

        allowed_ports = controller_cluster_ports(product)
        connection_mode = self.data.get('switch_type') or self.data.get('switch_type_toggle')
        switched = connection_mode == 'switched' or (
            connection_mode is None and str(self.data.get('is_switch_connected', '')).lower() in {'true', '1', 'on'}
        )
        if switched and allowed_ports and not rows and (
            not self.instance.pk or self.instance.cluster_port_connections.exists()
        ):
            raise ValidationError('각 스토리지 노드의 클러스터 포트 연결을 모두 선택하세요.')
        node_ports, physical_ports = set(), set()
        cleaned = []
        for row in rows:
            try:
                node_index = int(row.get('node_index'))
                controller_port = str(row.get('controller_port', '')).strip()
                switch_member = str(row.get('switch_member', '')).strip()
                switch_port = int(row.get('switch_port'))
            except (AttributeError, TypeError, ValueError):
                raise ValidationError('노드, 컨트롤러 포트, 스위치 및 스위치 포트를 모두 선택하세요.')
            if node_index not in (1, 2) or switch_member not in ('1', '2'):
                raise ValidationError('노드와 스위치 멤버를 올바르게 선택하세요.')
            if product.controller_node_count == 1 and node_index != 1:
                raise ValidationError('단일 노드 장비는 Node 1의 포트만 연결할 수 있습니다.')
            if allowed_ports and controller_port not in allowed_ports:
                raise ValidationError(f'{product.model_name}의 클러스터 포트는 {" / ".join(allowed_ports)}입니다.')
            if product.lineup == 'AFX' and controller_port[-1:] in ('a', 'b') and switch_member != {'a': '1', 'b': '2'}[controller_port[-1]]:
                raise ValidationError(f'AFX는 a 포트를 Switch #1, b 포트를 Switch #2에 연결합니다. ({controller_port})')
            if not 1 <= switch_port <= switch_port_count(cluster_switch):
                raise ValidationError('선택한 스위치의 포트 범위를 벗어났습니다.')
            if switch_port in switch_isl_ports(cluster_switch):
                raise ValidationError(f'{switch_port}번 포트는 ISL 전용 포트입니다.')
            node_key = (node_index, controller_port)
            physical_key = (switch_member, switch_port)
            if node_key in node_ports or physical_key in physical_ports:
                raise ValidationError('같은 컨트롤러 포트 또는 스위치 포트를 중복 사용할 수 없습니다.')
            node_ports.add(node_key)
            physical_ports.add(physical_key)
            cleaned.append({
                'node_index': node_index, 'controller_port': controller_port,
                'switch_member': switch_member, 'switch_port': switch_port,
            })

        if rows and allowed_ports:
            node_count = 1 if product.controller_node_count == 1 else (
                2 if (self.data.get('node_name_2') or self.data.get('serial_number_2')) else 1
            )
            expected = {(node, port) for node in range(1, node_count + 1) for port in allowed_ports}
            if node_ports != expected:
                raise ValidationError(f'각 스토리지 노드의 클러스터 포트({" / ".join(allowed_ports)})를 모두 연결하세요.')

        occupied = StorageSwitchConnection.objects.filter(switch=cluster_switch)
        if self.instance.pk:
            occupied = occupied.exclude(install_base=self.instance)
        used = set(occupied.values_list('switch_member', 'switch_port'))
        collision = physical_ports & used
        if collision:
            member, port = sorted(collision)[0]
            raise ValidationError(f'Switch #{member}의 {port}번 포트는 다른 스토리지에서 사용 중입니다.')
        return cleaned

    @staticmethod
    def _invalid_connections(message):
        raise ValidationError(message)

    def save_cluster_connections(self, install_base):
        install_base.cluster_port_connections.all().delete()
        rows = self.cleaned_data.get('cluster_connections_payload', [])
        if not install_base.is_switch_connected or not install_base.cluster_switch_id:
            return
        StorageSwitchConnection.objects.bulk_create([
            StorageSwitchConnection(
                install_base=install_base, switch=install_base.cluster_switch,
                node_index=row['node_index'], controller_port=row['controller_port'],
                switch_member=row['switch_member'], switch_port=row['switch_port'],
            )
            for row in rows
        ])

    def clean_fabric_pool_connections_payload(self):
        raw = self.cleaned_data.get('fabric_pool_connections_payload') or '[]'
        try:
            rows = json.loads(raw)
        except (TypeError, ValueError):
            raise ValidationError('FabricPool 포트 연결 정보 형식이 올바르지 않습니다.')
        if not isinstance(rows, list) or len(rows) > 80:
            raise ValidationError('FabricPool 포트 연결 정보가 올바르지 않습니다.')

        connected = self.data.get('fabric_pool_type') == 'connected' or str(
            self.data.get('is_fabric_pool_connected', '')
        ).lower() in {'true', '1', 'on'}
        if not connected:
            return []
        switch_id = self.data.get('fabric_pool_switch') or self.instance.fabric_pool_switch_id
        try:
            fabric_switch = ClusterSwitch.objects.select_related('switch_model_1', 'switch_model_2').get(
                pk=switch_id, switch_type='fabric_pool', deleted_at__isnull=True
            )
        except (ClusterSwitch.DoesNotExist, TypeError, ValueError):
            return [] if not rows else self._invalid_connections('FabricPool 스위치를 확인하세요.')

        product_id = self.data.get('product') or self.instance.product_id
        configured_node_count = Product.objects.filter(pk=product_id, device_type='controller').values_list(
            'controller_node_count', flat=True
        ).first()
        node_count = 1 if configured_node_count == 1 else (
            2 if (self.data.get('node_name_2') or self.data.get('serial_number_2')) else 1
        )
        configured_port_count = Product.objects.filter(pk=product_id).values_list(
            'fabric_pool_ports_per_node', flat=True
        ).first() or 0
        if configured_port_count < 1:
            raise ValidationError('선택한 장비 모델에 FabricPool 포트 수가 등록되어 있지 않습니다.')
        if len(rows) != node_count * configured_port_count:
            raise ValidationError(f'각 스토리지 노드의 FabricPool 포트 {configured_port_count}개를 모두 입력하세요.')

        cleaned, controller_ports, physical_ports = [], set(), set()
        members_by_node = {node: set() for node in range(1, node_count + 1)}
        for row in rows:
            try:
                node_index = int(row.get('node_index'))
                controller_port = str(row.get('controller_port', '')).strip()
                switch_member = str(row.get('switch_member', '')).strip()
                switch_port = int(row.get('switch_port'))
            except (AttributeError, TypeError, ValueError):
                raise ValidationError('노드, 컨트롤러 포트, 스위치 및 스위치 포트를 모두 입력하세요.')
            if node_index not in members_by_node or switch_member not in {'1', '2'}:
                raise ValidationError('노드와 스위치 멤버를 올바르게 선택하세요.')
            if not controller_port or len(controller_port) > 20 or not re.fullmatch(r'[A-Za-z0-9._:/-]+', controller_port):
                raise ValidationError('컨트롤러 포트는 20자 이내의 영문, 숫자, . _ : / -로 입력하세요.')
            if not 1 <= switch_port <= switch_port_count(fabric_switch):
                raise ValidationError('선택한 FabricPool 스위치의 포트 범위를 벗어났습니다.')
            if switch_port in switch_isl_ports(fabric_switch):
                raise ValidationError(f'{switch_port}번 포트는 ISL 전용 포트입니다.')
            controller_key = (node_index, controller_port.lower())
            physical_key = (switch_member, switch_port)
            if controller_key in controller_ports or physical_key in physical_ports:
                raise ValidationError('같은 컨트롤러 포트 또는 스위치 포트를 중복 사용할 수 없습니다.')
            controller_ports.add(controller_key)
            physical_ports.add(physical_key)
            members_by_node[node_index].add(switch_member)
            cleaned.append({
                'node_index': node_index, 'controller_port': controller_port,
                'switch_member': switch_member, 'switch_port': switch_port,
            })
        required_members = {'1'} if configured_port_count == 1 else {'1', '2'}
        if any(not required_members.issubset(members) for members in members_by_node.values()):
            raise ValidationError('각 노드의 FabricPool 포트를 두 스위치에 분산해 연결하세요.')

        occupied = FabricPoolSwitchConnection.objects.filter(switch=fabric_switch)
        if self.instance.pk:
            occupied = occupied.exclude(install_base=self.instance)
        collision = physical_ports & set(occupied.values_list('switch_member', 'switch_port'))
        if collision:
            member, port = sorted(collision)[0]
            raise ValidationError(f'FabricPool Switch #{member}의 {port}번 포트는 다른 스토리지에서 사용 중입니다.')
        return cleaned

    def save_fabric_pool_connections(self, install_base):
        install_base.fabric_pool_port_connections.all().delete()
        rows = self.cleaned_data.get('fabric_pool_connections_payload', [])
        if not install_base.is_fabric_pool_connected or not install_base.fabric_pool_switch_id:
            return
        FabricPoolSwitchConnection.objects.bulk_create([
            FabricPoolSwitchConnection(
                install_base=install_base, switch=install_base.fabric_pool_switch,
                node_index=row['node_index'], controller_port=row['controller_port'],
                switch_member=row['switch_member'], switch_port=row['switch_port'],
            )
            for row in rows
        ])

    def _clean_disks(self, disks, label):
        if not isinstance(disks, list) or len(disks) > 200:
            raise ValidationError(f'{label}의 디스크 정보가 올바르지 않습니다.')
        cleaned, part_ids = [], set()
        for disk in disks:
            try:
                if not isinstance(disk, dict) or not re.fullmatch(r'[0-9]+', str(disk.get('quantity', ''))):
                    raise ValueError
                if not re.fullmatch(r'[0-9]+', str(disk.get('part_id', ''))):
                    raise ValueError
                part = Part.objects.get(pk=int(disk['part_id']), category='disk')
                quantity = int(disk['quantity'])
            except (Part.DoesNotExist, TypeError, ValueError):
                raise ValidationError(f'{label}의 디스크 모델과 수량을 확인하세요.')
            if not 1 <= quantity <= 200 or part.pk in part_ids:
                raise ValidationError(f'{label}의 디스크 모델은 중복 없이 1~200장으로 입력하세요.')
            part_ids.add(part.pk)
            cleaned.append({'part': part, 'quantity': quantity})
        return cleaned

    def clean_internal_disks_payload(self):
        try:
            rows = json.loads(self.cleaned_data.get('internal_disks_payload') or '[]')
        except (TypeError, ValueError):
            raise ValidationError('내장 디스크 정보 형식이 올바르지 않습니다.')
        return self._clean_disks(rows, '내장 디스크')

    def save_internal_disks(self, install_base):
        install_base.internal_disks.all().delete()
        InternalDisk.objects.bulk_create([
            InternalDisk(install_base=install_base, part=disk['part'], quantity=disk['quantity'])
            for disk in self.cleaned_data['internal_disks_payload']
        ])

    def clean_shelves_payload(self):
        raw = self.cleaned_data.get('shelves_payload') or '[]'
        try:
            rows = json.loads(raw)
        except (TypeError, ValueError):
            raise ValidationError('Shelf 정보 형식이 올바르지 않습니다.')
        if not isinstance(rows, list) or len(rows) > 100:
            raise ValidationError('Shelf 정보는 100개 이하로 입력하세요.')

        cleaned_rows = []
        shelf_ids = set()
        for row in rows:
            if not isinstance(row, dict):
                raise ValidationError('Shelf 정보 형식이 올바르지 않습니다.')
            shelf_id = str(row.get('shelf_id', '')).strip()
            if not re.fullmatch(r'[0-9]{2}', shelf_id) or shelf_id in shelf_ids:
                raise ValidationError('Shelf ID는 중복 없이 숫자 두 자리로 입력하세요.')
            shelf_ids.add(shelf_id)
            try:
                shelf_product = Product.objects.get(pk=int(row.get('product_id')), device_type='shelf')
            except (Product.DoesNotExist, TypeError, ValueError):
                raise ValidationError('유효한 Shelf 모델을 선택하세요.')

            cleaned_disks = self._clean_disks(row.get('disks', []), f'Shelf {shelf_id}')
            disk_total = sum(disk['quantity'] for disk in cleaned_disks)
            if disk_total > shelf_product.max_disk_count:
                raise ValidationError(f'Shelf {shelf_id}의 최대 디스크 수는 {shelf_product.max_disk_count}장입니다.')
            cleaned_rows.append({'product': shelf_product, 'shelf_id': shelf_id, 'disks': cleaned_disks})
        if self.instance and self.instance.pk:
            submitted_ids = {row['shelf_id'] for row in cleaned_rows}
            protected_shelves = self.instance.shelves.filter(rack_placements__isnull=False).distinct()
            if any(shelf.shelf_id not in submitted_ids for shelf in protected_shelves):
                raise ValidationError('Rack에 배치된 Shelf는 Rack 배치를 먼저 제거한 뒤 삭제하거나 ID를 변경하세요.')
            products_by_id = {row['shelf_id']: row['product'] for row in cleaned_rows}
            for shelf in protected_shelves.select_related('product'):
                if products_by_id[shelf.shelf_id].unit_height != shelf.product.unit_height:
                    raise ValidationError('Rack에 배치된 Shelf는 Rack 배치를 먼저 제거한 뒤 높이가 다른 모델로 변경하세요.')
        return cleaned_rows

    def save_shelves(self, install_base):
        rows = self.cleaned_data.get('shelves_payload', [])
        existing = {shelf.shelf_id: shelf for shelf in install_base.shelves.all()}
        submitted_ids = {row['shelf_id'] for row in rows}
        for old_id, old_shelf in existing.items():
            if old_id not in submitted_ids:
                old_shelf.delete()
        for row in rows:
            shelf = existing.get(row['shelf_id'])
            if shelf:
                shelf.product = row['product']
                shelf.save(update_fields=['product'])
                shelf.disks.all().delete()
            else:
                shelf = InstallBaseShelf.objects.create(
                    install_base=install_base,
                    product=row['product'],
                    shelf_id=row['shelf_id'],
                )
            ShelfDisk.objects.bulk_create([
                ShelfDisk(shelf=shelf, part=disk['part'], quantity=disk['quantity'])
                for disk in row['disks']
            ])

class ClusterSwitchForm(forms.ModelForm):
    customer = forms.ModelChoiceField(
        queryset=Customer.objects.order_by('name'), required=False, label='고객사',
        empty_label='고객사를 선택하세요'
    )
    idc_location = forms.ModelChoiceField(
        queryset=IDCLocation.objects.none(), required=False, label='Location (IDC)',
        empty_label='IDC를 선택하세요', widget=IDCLocationSelect
    )

    class Meta:
        model = ClusterSwitch
        exclude = ('rack_space',)  # 상면 번호는 Rack 구성도에서만 갱신

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        _configure_idc_choices(self)
        for field_name in ('switch_model_1', 'switch_model_2'):
            model_id = getattr(self.instance, f'{field_name}_id', None)
            choices = Q(is_active=True)
            if model_id:
                choices |= Q(pk=model_id)
            self.fields[field_name].queryset = SwitchModel.objects.filter(choices).order_by('model_name')

    def clean(self):
        cleaned = super().clean()
        customer = cleaned.get('customer')
        idc = cleaned.get('idc_location')
        if idc and not customer:
            self.add_error('customer', 'IDC를 선택하려면 고객사를 먼저 선택하세요.')
        elif idc and not _valid_idc_customer(self, customer, idc):
            self.add_error('idc_location', '선택한 IDC는 해당 고객사에 속하지 않습니다.')
        if cleaned.get('configuration_type') and not (cleaned.get('rcf_file_name') or '').strip():
            self.add_error('rcf_file_name', '선택한 구성에 적용한 RCF 파일명을 입력하세요.')
        switch_type = cleaned.get('switch_type')
        support_field, support_label = {
            'fabric_pool': ('supports_fabric_pool', 'FabricPool'), 'storage': ('supports_storage', 'Storage'),
        }.get(switch_type, ('supports_cluster', 'Cluster'))
        for field_name in ('switch_model_1', 'switch_model_2'):
            switch_model = cleaned.get(field_name)
            if switch_model and not getattr(switch_model, support_field):
                self.add_error(field_name, f'{switch_model.model_name}은 {support_label} 연결을 지원하지 않는 모델입니다.')
        return cleaned

class SwitchModelForm(forms.ModelForm):
    class Meta:
        model = SwitchModel
        exclude = ('is_active', 'deleted_at')

class IssueForm(forms.ModelForm):
    def __init__(self, *args, **kwargs):
        target_node_id = kwargs.pop('target_node_id', None)
        target_cluster_id = kwargs.pop('target_cluster_id', None)
        super().__init__(*args, **kwargs)
        if target_node_id:
            self.fields['target_node'].initial = target_node_id
        if target_cluster_id:
            self.fields['target_cluster'].initial = target_cluster_id
    
    class Meta:
        model = Issue
        fields = '__all__'

class RMAForm(forms.ModelForm):
    delivery_destination = forms.ChoiceField(label='배송 지역', choices=())
    return_destination = forms.ChoiceField(label='반납 지역', choices=(), required=False)

    def __init__(self, *args, **kwargs):
        case_number_id = kwargs.pop('case_number_id', None)
        super().__init__(*args, **kwargs)
        if case_number_id:
            self.fields['case_number'].initial = case_number_id
        # return_required를 optional로 설정
        self.fields['return_required'].required = False
        # return_status도 optional로 설정 (return_required가 not_required일 때 자동 설정)
        self.fields['return_status'].required = False
        choices = delivery_destination_choices()
        if self.instance.pk and not (self.instance.shipping_address_id or self.instance.delivery_idc_location_id):
            legacy_value = f'legacy:{self.instance.pk}'
            legacy_label = self.instance.delivery_region
            if self.instance.delivery_address:
                legacy_label += f' · {self.instance.delivery_address}'
            choices.append(('기존 배송 기록', [(legacy_value, legacy_label)]))
            self.fields['delivery_destination'].initial = legacy_value
        elif self.instance.shipping_address_id:
            self.fields['delivery_destination'].initial = f'rma:{self.instance.shipping_address_id}'
        elif self.instance.delivery_idc_location_id:
            self.fields['delivery_destination'].initial = f'idc:{self.instance.delivery_idc_location_id}'
        self.fields['delivery_destination'].choices = choices
        self.fields['delivery_destination'].widget.attrs.update({
            'id': 'id_delivery_destination',
            'class': 'w-full p-4 rounded-2xl border-gray-100 bg-gray-50 focus:ring-2 focus:ring-[#0067B3] focus:bg-white transition-all text-sm',
        })
        return_choices = return_destination_choices()
        if self.instance.pk and not (self.instance.return_shipping_address_id or self.instance.return_idc_location_id):
            if self.instance.return_region or self.instance.return_address:
                legacy_value = f'legacy:{self.instance.pk}'
                legacy_label = self.instance.return_region or '기존 반납 기록'
                if self.instance.return_address:
                    legacy_label += f' · {self.instance.return_address}'
                return_choices.append(('기존 반납 기록', [(legacy_value, legacy_label)]))
                self.fields['return_destination'].initial = legacy_value
        elif self.instance.return_shipping_address_id:
            self.fields['return_destination'].initial = f'rma:{self.instance.return_shipping_address_id}'
        elif self.instance.return_idc_location_id:
            self.fields['return_destination'].initial = f'idc:{self.instance.return_idc_location_id}'
        self.fields['return_destination'].choices = return_choices
        self.fields['return_destination'].widget.attrs.update({
            'id': 'id_return_destination',
            'class': 'w-full p-4 rounded-2xl border-gray-100 bg-gray-50 focus:ring-2 focus:ring-[#0067B3] focus:bg-white transition-all text-sm',
        })
    
    def clean(self):
        cleaned_data = super().clean()
        # return_required가 'not_required'이면 return_status도 'not_required'로 설정
        return_required = cleaned_data.get('return_required')
        if return_required == 'not_required':
            cleaned_data['return_status'] = 'not_required'
        try:
            cleaned_data['resolved_destination'] = resolve_delivery_destination(
                cleaned_data.get('delivery_destination'), self.instance
            )
        except ValidationError as error:
            self.add_error('delivery_destination', error)
        return_value = cleaned_data.get('return_destination')
        # 반납 지역은 실제로 반납했을 때(반납 일자가 있을 때)만 필수. 비워 두면 기존 반납지를 그대로 둔다
        if (return_required == 'required' and cleaned_data.get('return_date')) or return_value:
            try:
                cleaned_data['resolved_return_destination'] = resolve_return_destination(
                    return_value, self.instance
                )
            except ValidationError as error:
                self.add_error('return_destination', error)
        else:
            cleaned_data['resolved_return_destination'] = None
        return cleaned_data

    def save(self, commit=True):
        instance = super().save(commit=False)
        apply_delivery_destination(instance, self.cleaned_data['resolved_destination'])
        if self.cleaned_data.get('resolved_return_destination'):
            apply_return_destination(instance, self.cleaned_data['resolved_return_destination'])
        if commit:
            instance.save()
            self.save_m2m()
        return instance
    
    class Meta:
        model = RMA
        exclude = (
            'delivery_region', 'delivery_address', 'shipping_address', 'delivery_idc_location',
            'return_region', 'return_address', 'return_shipping_address', 'return_idc_location',
            'deleted_at',
        )


class RMAShippingAddressForm(forms.ModelForm):
    class Meta:
        model = RMAShippingAddress
        fields = ('name', 'address')


def delivery_destination_choices():
    rma_choices = [
        (f'rma:{item.pk}', f'{item.name} · {item.address}')
        for item in RMAShippingAddress.objects.all()
    ]
    idc_choices = [
        (f'idc:{item.pk}', f'{item.customer.name} / {item.name} · {item.address}{(" · " + item.detail) if item.detail else ""}')
        for item in IDCLocation.objects.filter(is_active=True).exclude(address='').select_related('customer')
    ]
    choices = [('', '배송지를 선택하세요')]
    if rma_choices:
        choices.append(('RMA 배송 주소', rma_choices))
    if idc_choices:
        choices.append(('IDC 주소', idc_choices))
    return choices


def return_destination_choices():
    choices = delivery_destination_choices()
    choices[0] = ('', '반납지를 선택하세요')
    return choices


def resolve_delivery_destination(value, instance=None):
    if not value:
        raise ValidationError('배송지를 선택하세요.')
    kind, separator, raw_id = value.partition(':')
    if not separator or not raw_id.isdigit():
        raise ValidationError('올바른 배송지를 선택하세요.')
    if kind == 'rma':
        item = RMAShippingAddress.objects.filter(pk=raw_id).first()
        if item:
            return {'kind': kind, 'item': item, 'region': item.name, 'address': item.address}
    elif kind == 'idc':
        item = IDCLocation.objects.filter(pk=raw_id, is_active=True).select_related('customer').first()
        if item:
            address = item.address + (f' · {item.detail}' if item.detail else '')
            return {'kind': kind, 'item': item, 'region': f'{item.customer.name} / {item.name}', 'address': address}
    elif kind == 'legacy' and instance and instance.pk == int(raw_id):
        return {'kind': kind, 'item': None, 'region': instance.delivery_region, 'address': instance.delivery_address}
    raise ValidationError('선택한 배송지를 찾을 수 없습니다.')


def apply_delivery_destination(instance, destination):
    instance.delivery_region = destination['region']
    instance.delivery_address = destination['address']
    instance.shipping_address = destination['item'] if destination['kind'] == 'rma' else None
    instance.delivery_idc_location = destination['item'] if destination['kind'] == 'idc' else None


def resolve_return_destination(value, instance=None):
    if value and value.startswith('legacy:'):
        raw_id = value.partition(':')[2]
        if raw_id.isdigit() and instance and instance.pk == int(raw_id):
            return {
                'kind': 'legacy', 'item': None,
                'region': instance.return_region or '',
                'address': instance.return_address or '',
            }
        raise ValidationError('올바른 반납지를 선택하세요.')
    try:
        return resolve_delivery_destination(value)
    except ValidationError:
        raise ValidationError('반납지를 선택하세요.')


def apply_return_destination(instance, destination):
    instance.return_region = destination['region']
    instance.return_address = destination['address']
    instance.return_shipping_address = destination['item'] if destination['kind'] == 'rma' else None
    instance.return_idc_location = destination['item'] if destination['kind'] == 'idc' else None

class PartForm(forms.ModelForm):
    # RMA 화면이 쓰는 종류 값(Controller, shelf, disk)에 맞춘다. node는 예전 데이터에만 남아 있어 수정할 때만 보인다
    CATEGORY_CHOICES = [('Controller', 'Controller'), ('shelf', 'Shelf'), ('disk', 'Disk')]
    category = forms.ChoiceField(choices=CATEGORY_CHOICES, label='파트 종류')

    class Meta:
        model = Part
        fields = ('part_number', 'category', 'part_type', 'description')
        widgets = {'description': forms.Textarea(attrs={'rows': 3})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        current = self.instance.category if self.instance.pk else ''
        if current and current not in dict(self.CATEGORY_CHOICES):
            self.fields['category'].choices = self.CATEGORY_CHOICES + [(current, f'{current} (예전 값)')]
        self.fields['part_type'].help_text = '예: PSU, SFP, NVMe, SAS. RMA 화면의 종류별 목록에서 이 값으로 묶입니다.'

    def _get_validation_exclusions(self):
        # 모델의 종류 선택지(node/shelf/disk)에는 RMA 화면이 쓰는 'Controller'가 없다. 종류는 위 폼 선택지로만 검사한다
        excluded = super()._get_validation_exclusions()
        excluded.add('category')
        return excluded

    def clean_part_number(self):
        number = self.cleaned_data['part_number'].strip()
        if Part.objects.filter(part_number__iexact=number).exclude(pk=self.instance.pk).exists():
            raise ValidationError('같은 파트 넘버가 이미 있습니다.')
        return number

    def clean_part_type(self):
        return self.cleaned_data['part_type'].strip()
