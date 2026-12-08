from django.shortcuts import render, redirect, get_object_or_404
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.contrib.auth.decorators import user_passes_test
from django.contrib import messages
from django.views.decorators.http import require_http_methods
from django.db import transaction
from django.core.exceptions import ValidationError
from django.core.exceptions import PermissionDenied
from inspection import history as inspection_history  # 장비 상세의 정기점검 탭
from .models import (
    InstallBase, Product, Customer, ExpansionHistory, ClusterSwitch, SwitchModel,
    Issue, RMA, RMAShippingAddress, Part, NetAppAPIConfig, UserProfile, UserRank, ChangeLog,
    ActiveIQCluster, ActiveIQSystem, ActiveIQAggregate, ActiveIQVolume,
    ActiveIQShelf, ActiveIQShelfDetail, ActiveIQDrive, ActiveIQChange, ActiveIQSyncRun, ActiveIQPortInterface, ActiveIQNetworkPort, ActiveIQLogicalInterface, ActiveIQRisk, ActiveIQSwitch, IDCLocation, Rack, RackPlacement,
    InternalDisk, ShelfDisk,
    StorageSwitchConnection, FabricPoolSwitchConnection, StorageNetworkConnection,
)
from django.utils import timezone
from datetime import timedelta, datetime
from .forms import (
    InstallBaseForm, ClusterSwitchForm, SwitchModelForm, IssueForm, RMAForm, PartForm,
    ProductHardwareRuleForm, ProductHardwareRuleCreateForm, ShelfHardwareRuleForm,
    SwitchHardwareRuleForm, SwitchHardwareRuleCreateForm, SelfProfileForm,
    ManagedUserCreationForm, ManagedUserUpdateForm, UserRankForm, RMAShippingAddressForm,
    delivery_destination_choices, resolve_delivery_destination, apply_delivery_destination,
    resolve_return_destination, apply_return_destination,
)
from django.contrib.auth.forms import PasswordChangeForm, SetPasswordForm
from django.contrib.auth import update_session_auth_hash
from django.http import JsonResponse, HttpResponse, FileResponse, Http404
from django.db.models import Q, F, Count, Min, Case, When, IntegerField, Prefetch, Exists, OuterRef
from django.db.models import ProtectedError, prefetch_related_objects
from django_otp import devices_for_user
from django.views.generic.edit import UpdateView
from django.urls import reverse_lazy, reverse
from django.contrib.auth import get_user_model
from django.core.paginator import Paginator 
from django.db.models.functions import Concat
import datetime
import requests
import json
import re
from urllib.parse import quote
import hashlib
import os
from collections import Counter, defaultdict
from types import SimpleNamespace
from openpyxl import Workbook
from openpyxl.styles import Font, Alignment, PatternFill
from openpyxl.utils import get_column_letter
from .switch_topology import (
    CONTROLLER_CLUSTER_PORTS, PORT_COLORS, configuration_meta, controller_cluster_ports, controller_port_kinds, controller_storage_ports,
    port_zone, storage_switch_platform, summarize_node_name, switch_isl_ports, switch_platform, switch_port_count,
)
from .health_checks import switch_connection_health
from .aiq_shelves import (RAID_DEVICES_QUERY, SHELVES_FIELDS, afx_shelf_owner, cluster_pairs, compare_with_installbase, detail_rows, disk_mismatch_reasons, disk_prefix, fallback_units, ha_drive_rows, has_internal_bays,
                          pair_shelves, sync_installbase_shelves)

def is_admin(user):
    return user.is_authenticated and (user.is_staff or user.is_superuser)


def shelf_editor_context(installbase=None):
    context = {
        'controller_products': [{**p, 'storage_ports': [list(port) for port in controller_storage_ports(p['model_name'])]}
                                for p in Product.objects.filter(device_type='controller', is_active=True).values(
            'id', 'model_name', 'lineup', 'controller_node_count', 'fabric_pool_ports_per_node', 'max_disk_count')],
        'shelf_products': list(Product.objects.filter(device_type='shelf', is_active=True).order_by('model_name').values('id', 'model_name', 'unit_height', 'max_disk_count')),
        'disk_models': list(Part.objects.filter(category='disk').order_by('part_type', 'part_number').values(
            'id', 'part_number', 'part_type', 'description'
        )),
        'initial_shelves': [],
        'initial_internal_disks': [],
    }
    if installbase and installbase.pk:
        context['initial_internal_disks'] = list(installbase.internal_disks.values('part_id', 'quantity'))
        context['initial_shelves'] = [
            {
                'product_id': shelf.product_id,
                'shelf_id': shelf.shelf_id,
                'disks': [
                    {'part_id': disk.part_id, 'quantity': disk.quantity}
                    for disk in shelf.disks.all()
                ],
            }
            for shelf in installbase.shelves.select_related('product').prefetch_related('disks').all()
        ]
    return context


def installed_disk_model_totals(controllers):
    """Aggregate internal and shelf disks by Part across the displayed controllers."""
    totals = {}

    def add_disk(disk):
        item = totals.setdefault(disk.part_id, {
            'part_number': disk.part.part_number,
            'part_type': disk.part.part_type,
            'description': disk.part.description,
            'quantity': 0,
        })
        item['quantity'] += disk.quantity

    for controller in controllers:
        for disk in controller.internal_disks.all():
            add_disk(disk)
        for shelf in controller.shelves.all():
            for disk in shelf.disks.all():
                add_disk(disk)

    return sorted(totals.values(), key=lambda item: (item['part_number'], item['part_type']))


def cluster_connection_editor_context(installbase=None):
    switches = ClusterSwitch.objects.filter(
        deleted_at__isnull=True, switch_type='cluster'
    ).select_related('switch_model_1', 'switch_model_2').prefetch_related('port_connections').order_by('switch_name_1')
    switch_catalog = {}
    for switch in switches:
        occupied = {'1': [], '2': []}
        for connection in switch.port_connections.all():
            if installbase and connection.install_base_id == installbase.pk:
                continue
            occupied[connection.switch_member].append(connection.switch_port)
        occupied['1'].sort()
        occupied['2'].sort()
        switch_catalog[str(switch.pk)] = {
            'name_1': switch.switch_name_1 or 'Switch #1',
            'name_2': switch.switch_name_2 or 'Switch #2',
            'port_count': switch_port_count(switch),
            'isl_ports': list(switch_isl_ports(switch)),
            'configuration': switch.get_configuration_type_display() if switch.configuration_type else '구성 미지정',
            'occupied_ports': occupied,
        }
    fabric_switches = ClusterSwitch.objects.filter(
        deleted_at__isnull=True, switch_type='fabric_pool'
    ).select_related('switch_model_1', 'switch_model_2').prefetch_related(
        'fabric_pool_port_connections'
    ).order_by('switch_name_1')
    fabric_switch_catalog = {}
    for switch in fabric_switches:
        occupied = {'1': [], '2': []}
        for connection in switch.fabric_pool_port_connections.all():
            if installbase and connection.install_base_id == installbase.pk:
                continue
            occupied[connection.switch_member].append(connection.switch_port)
        occupied['1'].sort()
        occupied['2'].sort()
        fabric_switch_catalog[str(switch.pk)] = {
            'name_1': switch.switch_name_1 or 'Switch #1',
            'name_2': switch.switch_name_2 or 'Switch #2',
            'port_count': switch_port_count(switch),
            'isl_ports': list(switch_isl_ports(switch)),
            'occupied_ports': occupied,
        }
    storage_switch_catalog = {}
    for switch in ClusterSwitch.objects.filter(deleted_at__isnull=True, switch_type='storage').select_related(
        'switch_model_1', 'switch_model_2'
    ).prefetch_related('storage_network_connections').order_by('switch_name_1'):
        occupied = {'1': [], '2': []}
        for connection in switch.storage_network_connections.all():
            if not (installbase and connection.install_base_id == installbase.pk):
                occupied[connection.switch_member].append(connection.switch_port)
        storage_switch_catalog[str(switch.pk)] = {
            'name_1': switch.switch_name_1 or 'Switch #1',
            'name_2': switch.switch_name_2 or 'Switch #2',
            'port_count': switch_port_count(switch),
            'isl_ports': list(switch_isl_ports(switch)),
            'platform': switch_platform(switch),
            'occupied_ports': {member: sorted(ports) for member, ports in occupied.items()},
        }
    return {
        'storage_switch_catalog': storage_switch_catalog,
        'storage_switch_platforms': {str(p.pk): storage_switch_platform(p) for p in Product.objects.filter(device_type='controller', is_active=True)},
        'controller_port_catalog': {
            str(product.pk): list(controller_cluster_ports(product))
            for product in Product.objects.filter(device_type='controller', is_active=True)
        },
        'cluster_switch_catalog': switch_catalog,
        'fabric_pool_switch_catalog': fabric_switch_catalog,
    }

AVATAR_SOURCE = 'https://api.dicebear.com/7.x/avataaars/svg'
AVATAR_MAX_FILES = 5000  # shortcut: 저장본이 이 수를 넘으면 더 저장하지 않고 외부로 넘긴다. 사용자가 수천 명이 되면 정리 작업을 붙인다


@login_required
def avatar_image(request):
    """아바타 그림. DiceBear에서 한 번만 받아 서버에 저장하고 그 뒤로는 저장본을 내보낸다(외부망이 느린 PC에서도 바로 보이게)."""
    seed = request.GET.get('seed', '')[:100]
    folder = os.path.join(settings.MEDIA_ROOT, 'avatars')
    path = os.path.join(folder, hashlib.sha256(seed.encode()).hexdigest() + '.svg')
    if not os.path.exists(path):
        try:
            os.makedirs(folder, exist_ok=True)
            if len(os.listdir(folder)) >= AVATAR_MAX_FILES:
                raise OSError('avatar cache full')
            fetched = requests.get(AVATAR_SOURCE, params={'seed': seed}, timeout=5)
            fetched.raise_for_status()
            if not fetched.content.lstrip().startswith(b'<svg'):
                raise ValueError('not an svg')
            temp = f'{path}.{os.getpid()}.tmp'
            with open(temp, 'wb') as handle:
                handle.write(fetched.content)
            os.replace(temp, path)
        except (requests.RequestException, ValueError, OSError):
            # 받아 오거나 저장하지 못하면 예전처럼 브라우저가 외부에서 직접 받게 한다
            return redirect(f'{AVATAR_SOURCE}?seed={quote(seed)}')
    response = FileResponse(open(path, 'rb'), content_type='image/svg+xml')
    response['Cache-Control'] = 'private, max-age=2592000'
    # 외부에서 받은 SVG라 주소로 직접 열어도 스크립트가 돌지 않게 막는다
    response['Content-Security-Policy'] = "default-src 'none'; style-src 'unsafe-inline'"
    response['X-Content-Type-Options'] = 'nosniff'
    return response


LIST_ROW_ATTRS = ('cluster_node_count', 'ha_pips', 'is_multi_node', 'cluster_model_names', 'cluster_serial_numbers',
                  'health_missing_idc', 'health_unplaced_rack', 'health_incomplete_switch', 'health_missing_disk_configuration', 'health_disk_mismatch')


def _open_first_page(queryset, page_number, group, *fields, mark_divider=False, open_groups=1):
    """묶음 순서대로 나열한 목록의 한 페이지. group(판정용 열 값)이 True면 맨 앞(미완료), False면 뒤, 숫자면 작은 묶음부터.
    묶음 번호가 open_groups보다 작으면 미완료로 보고 그 뒤에 구분선을 긋는다.
    묶음 안은 queryset 순서를 지킨다. 순서는 pk와 판정용 열만 읽어 정하고, 그 페이지의 10건만 객체로 가져온다."""
    def rank(row):
        value = group(*row[1:])
        return (0 if value else 1) if isinstance(value, bool) else value
    keys = sorted(queryset.values_list('pk', *fields), key=rank)
    open_pks = [row[0] for row in keys if rank(row) < open_groups]
    done_pks = [row[0] for row in keys if rank(row) >= open_groups]
    page_obj = Paginator(open_pks + done_pks, 10).get_page(page_number)
    found = {obj.pk: obj for obj in queryset.filter(pk__in=list(page_obj.object_list))}
    page_obj.object_list = [found[pk] for pk in page_obj.object_list if pk in found]
    if mark_divider and open_pks and done_pks:
        for obj in page_obj.object_list:
            if obj.pk == open_pks[-1]:
                obj.show_divider = True
    return page_obj


@login_required
def installbase_list(request):
    query = request.GET.get('q', '')
    # 삭제되지 않은 장비만 필터링 (customer와 product를 미리 로드)
    base_queryset = InstallBase.objects.filter(deleted_at__isnull=True).select_related('customer', 'product')

    if query:
        # annotate를 사용하는 쿼리와 사용하지 않는 쿼리를 분리
        # 1. 일반 필드 검색 (annotate 없이)
        general_query = base_queryset.filter(
            Q(customer__name__icontains=query) |
            Q(cluster_name__icontains=query) |
            Q(serial_number_1__icontains=query) |
            Q(serial_number_2__icontains=query) |
            Q(location__icontains=query) |
            Q(service_name__icontains=query) |
            Q(project__icontains=query) |
            Q(product__model_name__icontains=query) |
            Q(node_name_1__icontains=query) |
            Q(node_name_2__icontains=query) |
            Q(ontap_version__icontains=query) |
            Q(periodic_inspection__icontains=query) |
            Q(license_type__icontains=query) |
            Q(cluster_mgmt_ip__icontains=query) |
            Q(node1_mgmt_ip__icontains=query) |
            Q(node2_mgmt_ip__icontains=query) |
            Q(node1_bmc_ip__icontains=query) |
            Q(node2_bmc_ip__icontains=query) |
            Q(other_ips__icontains=query) |
            Q(disk_info__icontains=query) |
            Q(shelf_models__icontains=query) |
            Q(expansions__description__icontains=query)
        )
        
        # 2. 엔지니어 관련 검색 (ManyToMany 관계, distinct 필요)
        engineer_query = base_queryset.filter(
            Q(assigned_engineers__username__icontains=query) |
            Q(assigned_engineers__first_name__icontains=query) |
            Q(assigned_engineers__last_name__icontains=query)
        ).distinct()
        
        # 3. 성+이름 검색 (annotate 사용, distinct 필요)
        full_name_query = base_queryset.annotate(
            full_name=Concat('assigned_engineers__last_name', 'assigned_engineers__first_name')
        ).filter(full_name__icontains=query).distinct()
        
        # 각 쿼리의 ID를 가져와서 합치기
        general_ids = set(general_query.values_list('id', flat=True))
        engineer_ids = set(engineer_query.values_list('id', flat=True))
        full_name_ids = set(full_name_query.values_list('id', flat=True))
        
        # 4. 입력된 디스크 부품 번호. X4027WCOFB7T6NTE처럼 전체 모델명으로 찾아도 부품 번호(X4027)와 맞춘다.
        disk_query = Q(internal_disks__part__part_number__icontains=query) | Q(shelves__disks__part__part_number__icontains=query)
        prefix = disk_prefix(query.strip().upper())
        if prefix != query.strip().upper():
            # X357 → X357, X357A는 맞고 X3570은 아니다
            part_pattern = rf'^{prefix}([^0-9]|$)'
            disk_query |= Q(internal_disks__part__part_number__iregex=part_pattern) | Q(shelves__disks__part__part_number__iregex=part_pattern)
        disk_ids = set(base_queryset.filter(disk_query).values_list('id', flat=True))

        # 모든 ID 합치기
        all_ids = general_ids | engineer_ids | full_name_ids | disk_ids

        # 목록은 클러스터 한 줄이라 HA 하나만 걸려도 같은 클러스터의 HA 쌍을 모두 넣는다(노드 수·상태가 일부만 보이지 않게)
        cluster_names = set(base_queryset.filter(id__in=all_ids).exclude(cluster_name='').exclude(cluster_name__isnull=True).values_list('cluster_name', flat=True))
        filtered_queryset = base_queryset.filter(Q(id__in=all_ids) | Q(cluster_name__in=cluster_names))
    else:
        filtered_queryset = base_queryset

    # cluster_name별로 그룹화하여 첫 번째 노드만 가져오기
    # 성능 최적화: 한 번의 쿼리로 모든 데이터 가져오기
    
    # cluster_name별로 그룹화하여 첫 번째 노드만 가져오기
    # Python 레벨에서 cluster_name 정규화 후 그룹화
    status_queryset = filtered_queryset.annotate(
        has_rack_placement=Exists(
            RackPlacement.objects.filter(asset_id=OuterRef('pk'))
        ),
        has_cluster_connection=Exists(
            StorageSwitchConnection.objects.filter(install_base_id=OuterRef('pk'))
        ),
        has_fabric_pool_connection=Exists(
            FabricPoolSwitchConnection.objects.filter(install_base_id=OuterRef('pk'))
        ),
        has_storage_network_connection=Exists(
            StorageNetworkConnection.objects.filter(install_base_id=OuterRef('pk'))
        ),
        has_internal_disk=Exists(
            InternalDisk.objects.filter(install_base_id=OuterRef('pk'))
        ),
        has_shelf_disk=Exists(
            ShelfDisk.objects.filter(shelf__install_base_id=OuterRef('pk'))
        ),
    )
    # 집계에는 몇 개 열만 쓴다. 전체 행을 객체로 만들지 않고 값만 읽고, 화면에 나갈 10건만 뒤에서 객체로 가져온다.
    all_nodes = [SimpleNamespace(**row) for row in status_queryset.values(
        'id', 'cluster_name', 'node_name_1', 'serial_number_1', 'serial_number_2', 'idc_location_id', 'contract_end_date',
        'is_switch_connected', 'is_fabric_pool_connected', 'is_storage_switch_connected',
        'customer__name', 'product__model_name', 'product__lineup',
        'has_rack_placement', 'has_cluster_connection', 'has_fabric_pool_connection',
        'has_storage_network_connection', 'has_internal_disk', 'has_shelf_disk',
    ).order_by('id')]

    # cluster_name 정규화 및 그룹화
    cluster_groups = defaultdict(list)
    for node in all_nodes:
        # cluster_name 정규화 (공백 제거, None 처리, 대소문자 통일)
        cluster_name = (node.cluster_name or '').strip() if node.cluster_name else ''
        cluster_groups[cluster_name].append(node)
    
    # 각 클러스터의 첫 번째 노드 선택 및 집계 데이터 계산
    disk_mismatch = disk_mismatch_reasons()
    cluster_data = {}
    first_node_ids = []
    
    for cluster_name, nodes in cluster_groups.items():
        # 첫 번째 노드 선택 (ID가 가장 작은 것)
        first_node = min(nodes, key=lambda x: x.id)
        first_node_ids.append(first_node.id)
        
        # 집계 데이터 계산
        model_names = set()
        serial_numbers = set()
        device_count = len(nodes)
        
        for node in nodes:
            if node.product__model_name:
                model_names.add(node.product__model_name)
            if node.serial_number_1 and node.serial_number_1.strip():
                serial_numbers.add(node.serial_number_1.strip())
            if node.serial_number_2 and node.serial_number_2.strip():
                serial_numbers.add(node.serial_number_2.strip())
        
        cluster_data[cluster_name] = {
            'first_node': first_node,
            'model_names': sorted(list(model_names)),
            'serial_numbers': sorted(list(serial_numbers)),
            'device_count': device_count,
            'missing_idc': any(node.idc_location_id is None for node in nodes),
            'unplaced_rack': any(not node.has_rack_placement for node in nodes),
            'incomplete_switch': any(
                (node.is_switch_connected and not node.has_cluster_connection)
                or (node.is_fabric_pool_connected and not node.has_fabric_pool_connection)
                or (node.is_storage_switch_connected and not node.has_storage_network_connection)
                for node in nodes
            ),
            # AFX는 디스크를 클러스터에 한 번(첫 HA 쌍에) 입력하므로 어느 한 HA에라도 있으면 입력된 것으로 본다
            'missing_disk_configuration': (
                not any(node.has_internal_disk or node.has_shelf_disk for node in nodes)
                if all(node.product__lineup == 'AFX' for node in nodes)
                else any(not node.has_internal_disk and not node.has_shelf_disk for node in nodes)
            ),
            'disk_mismatch': [f"{node.node_name_1 or node.serial_number_1}: {', '.join(disk_mismatch[node.id])}"
                              for node in sorted(nodes, key=lambda n: n.id) if node.id in disk_mismatch],
        }
    
    # 클러스터마다 첫 번째 노드 한 줄에 집계 데이터를 붙인다
    object_list = []
    for data in cluster_data.values():
        node = data['first_node']
        node.cluster_node_count = data['device_count'] * 2
        node.ha_pips = range(data['device_count'])
        node.is_multi_node = node.cluster_node_count >= 4
        node.cluster_model_names = data['model_names']
        node.cluster_serial_numbers = data['serial_numbers']
        node.health_missing_idc = data['missing_idc']
        node.health_unplaced_rack = data['unplaced_rack']
        node.health_incomplete_switch = data['incomplete_switch']
        node.health_missing_disk_configuration = data['missing_disk_configuration']
        node.health_disk_mismatch = ' / '.join(data['disk_mismatch'])
        object_list.append(node)
    object_list.sort(key=lambda x: x.id)

    # 시안의 필터 칩: 전체 클러스터 기준으로 세고 서버에서 거른다
    gap_filters = [
        ('multi', '멀티노드', 'is_multi_node'),
        ('rack', 'Rack 미배치', 'health_unplaced_rack'),
        ('idc', 'IDC 미지정', 'health_missing_idc'),
        ('sw', '스위치 미연결', 'health_incomplete_switch'),
        ('disk', '디스크 미입력', 'health_missing_disk_configuration'),
        ('diskdiff', '디스크 구성 다름', 'health_disk_mismatch'),
    ]
    gap_chips = [
        {'key': key, 'label': label, 'count': sum(1 for node in object_list if getattr(node, attr))}
        for key, label, attr in gap_filters
    ]
    cluster_total = len(object_list)
    gap = request.GET.get('gap', '')
    gap_attr = {key: attr for key, _, attr in gap_filters}.get(gap)
    if gap_attr:
        object_list = [node for node in object_list if getattr(node, gap_attr)]
    else:
        gap = ''

    # 정렬 파라미터 처리
    sort_col = request.GET.get('sort_col')
    sort_order = request.GET.get('sort_order', 'desc')  # 기본값: 내림차순
    
    if sort_col:
        try:
            sort_col = int(sort_col)
            # 정렬 기준에 따라 정렬
            if sort_col == 0:  # Customer
                object_list = sorted(object_list, 
                    key=lambda x: x.customer__name or '', 
                    reverse=(sort_order == 'desc'))
            elif sort_col == 1:  # System Info (cluster_name)
                object_list = sorted(object_list, 
                    key=lambda x: x.cluster_name or '', 
                    reverse=(sort_order == 'desc'))
            elif sort_col == 4:  # Contract End
                object_list = sorted(object_list, 
                    key=lambda x: x.contract_end_date if x.contract_end_date else datetime.date(1900, 1, 1), 
                    reverse=(sort_order == 'desc'))
            else:
                # 기본 정렬 (id)
                object_list = sorted(object_list, key=lambda x: x.id, reverse=True)
        except (ValueError, TypeError):
            # 기본 정렬 (id)
            object_list = sorted(object_list, key=lambda x: x.id, reverse=True)
    else:
        # 기본 정렬 (id)
        object_list = sorted(object_list, key=lambda x: x.id, reverse=True)

    # 페이지네이션 기능 구현 (페이지당 10개)
    paginator = Paginator(object_list, 10)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)
    # 이 페이지의 장비만 객체로 가져와 집계 값을 옮겨 붙인다
    found = {node.pk: node for node in base_queryset.filter(pk__in=[row.id for row in page_obj.object_list])}
    page_nodes = []
    for row in page_obj.object_list:
        node = found.get(row.id)
        if node is None:
            continue
        for attr in LIST_ROW_ATTRS:
            setattr(node, attr, getattr(row, attr))
        page_nodes.append(node)
    page_obj.object_list = page_nodes

    # 템플릿에 전달 (installbases 변수에 page_obj를 할당하여 기존 템플릿 호환 유지)
    return render(request, 'installbase_list.html', {
        'installbases': page_obj,      # 기존 for문 호환
        'page_obj': page_obj,          # 페이지네이션 컨트롤용
        'is_paginated': page_obj.has_other_pages(), # 페이지가 2페이지 이상인지 여부
        'query': query,
        'sort_col': sort_col,
        'sort_order': sort_order,
        'gap': gap,
        'gap_chips': gap_chips,
        'cluster_total': cluster_total,
        'set_total': len(all_nodes),
    })


# 기존 클러스터에 HA 쌍을 추가할 때 클러스터를 그대로 따라가는 항목 (유지보수·서비스 레벨은 HA마다 다를 수 있다)
CLUSTER_SHARED_FIELDS = ('customer', 'country', 'idc_location', 'cluster_name', 'ontap_version', 'cluster_switch', 'fabric_pool_switch')


def disk_configuration_missing(installbases):
    """디스크 미입력 장비 수. AFX는 같은 클러스터의 다른 HA 쌍에 디스크가 있으면 입력된 것으로 본다."""
    has_disk = Q(internal_disks__isnull=False) | Q(shelves__disks__isnull=False)
    afx_done = {(name or '').strip() for name in installbases.filter(has_disk, product__lineup='AFX').values_list('cluster_name', flat=True)}
    missing = installbases.filter(internal_disks__isnull=True, shelves__disks__isnull=True).values_list('pk', 'cluster_name', 'product__lineup').distinct()
    return sum(1 for _, name, lineup in missing if not (lineup == 'AFX' and (name or '').strip() in afx_done))


def join_cluster_choices():
    # 선택지에 쓰는 열만 읽는다(장비 전체를 객체로 만들지 않는다)
    clusters = {}
    rows = InstallBase.objects.filter(deleted_at__isnull=True).exclude(cluster_name='').order_by('customer__name', 'cluster_name', 'pk').values_list(
        'pk', 'customer_id', 'idc_location_id', 'customer__name', 'cluster_name', 'product__model_name')
    for pk, customer_id, idc_id, customer, name, model in rows:
        row = clusters.setdefault((customer_id, name), {'pk': pk, 'customer_id': customer_id, 'idc_id': idc_id or '', 'customer': customer, 'name': name, 'model': model, 'pairs': 0})
        row['pairs'] += 1
    return list(clusters.values())


def join_cluster_source(value):
    try:
        return InstallBase.objects.select_related('product', 'customer').get(pk=int(value), deleted_at__isnull=True)
    except (TypeError, ValueError, InstallBase.DoesNotExist):
        return None


def allow_join_choices(form, source):
    """HA 쌍 추가는 클러스터 값으로 잠기므로, 그 IDC·스위치가 보관/삭제돼 있어도 선택지에 넣는다 (수정 화면과 같은 방식)."""
    for field in ('idc_location', 'cluster_switch', 'fabric_pool_switch'):
        pk = getattr(source, field + '_id')
        if pk:
            choices = form.fields[field]
            choices.queryset = choices.queryset | choices.queryset.model.objects.filter(pk=pk)


def cluster_taken(form, join):
    """신규 클러스터로 이미 있는 클러스터명을 쓰면 공통 항목이 맞춰지지 않고 AFX Shelf가 갈라지므로 막는다."""
    if join:
        return False
    data = form.cleaned_data
    if InstallBase.objects.filter(customer=data.get('customer'), cluster_name=data.get('cluster_name'), deleted_at__isnull=True).exists():
        form.add_error('cluster_name', '이미 있는 클러스터입니다. 등록 유형에서 "기존 클러스터에 HA 쌍 추가"를 고르세요.')
        return True
    return False


def join_cluster_data(post, source, shelves_on_cluster):
    """클러스터 공통 항목은 화면 입력과 관계없이 기존 클러스터 값으로 덮어쓴다."""
    data = post.copy()
    for field in CLUSTER_SHARED_FIELDS:
        value = getattr(source, field + '_id', None) if field in ('customer', 'idc_location', 'cluster_switch', 'fabric_pool_switch') else getattr(source, field)
        data[field] = '' if value is None else str(value)
    data['switch_type'] = 'switched' if source.is_switch_connected else 'switchless'
    data['fabric_pool_type'] = 'connected' if source.is_fabric_pool_connected else 'not_connected'
    data['is_fabric_pool_connected'] = str(source.is_fabric_pool_connected)
    if shelves_on_cluster:
        data['shelves_payload'] = '[]'
    return data


@login_required
def installbase_create(request):
    periodic_choices = [
        ('none', '정기점검 비대상'),
        ('monthly', '월 점검'),
        ('quarter', '분기 점검'),
        ('half', '반기 점검'),
    ]

    join = join_cluster_source(request.POST.get('join_cluster') if request.method == 'POST' else request.GET.get('join'))
    shelf_owner = afx_shelf_owner(join) if join else None
    if request.method == "POST":
        form = InstallBaseForm(join_cluster_data(request.POST, join, shelf_owner) if join else request.POST, request.FILES)
        if join:
            allow_join_choices(form, join)
        if form.is_valid() and not cluster_taken(form, join):
            new_ib = form.save(commit=False)

            # 라디오 버튼 값 매핑
            switch_type = request.POST.get('switch_type')
            new_ib.is_switch_connected = (switch_type == 'switched')

            # 1. 먼저 DB에 본체를 저장 (이때 ID가 생성됨)
            with transaction.atomic():
                new_ib.save()
                form.save_m2m()
                form.save_shelves(new_ib)
                form.save_internal_disks(new_ib)
                form.save_cluster_connections(new_ib)
                form.save_fabric_pool_connections(new_ib)
                form.save_storage_network_connections(new_ib)

            # 3. [수정됨] 생성된 객체의 pk를 사용하여 상세 페이지로 이동
            return redirect('installbase_detail', pk=new_ib.pk)
        else:
            print("❌ Form Validation Errors:", form.errors)
    else:
        initial = {}
        if join:
            initial = {field: getattr(join, field + '_id', None) or getattr(join, field) for field in CLUSTER_SHARED_FIELDS}
            initial.update({field: getattr(join, field) for field in ('product', 'project', 'service_name', 'license_type', 'cluster_mgmt_ip', 'active_iq_enabled')})
        form = InstallBaseForm(initial=initial)
        if join:
            allow_join_choices(form, join)

    context = {
        'form': form,
        'title': '신규 스토리지 등록',
        'periodic_choices': periodic_choices,
        'join': join,
        # 상세 화면 '신규 노드 추가'로 들어오면 클러스터가 정해져 있어 등록 유형 선택을 숨긴다
        'join_locked': bool(join and (request.GET.get('lock') or request.POST.get('join_lock'))),
        'join_choices': join_cluster_choices(),
        'shelf_owner': shelf_owner,
    }
    context.update(shelf_editor_context())
    context.update(cluster_connection_editor_context())
    return render(request, 'installbase_form.html', context)

# --- AJAX 로직 (기존 유지) ---

@login_required
def add_customer_ajax(request):
    if request.method == "POST":
        try:
            name = request.POST.get('name')
            logo = request.FILES.get('logo')
            if name:
                customer = Customer.objects.create(name=name, logo=logo)
                logo_url = customer.logo.url if customer.logo else None
                return JsonResponse({
                    'id': customer.id, 
                    'name': customer.name,
                    'logo_url': logo_url
                })
        except Exception as e:
            return JsonResponse({'error': str(e)}, status=500)
    return JsonResponse({'error': 'Invalid request'}, status=400)

@login_required
def add_product_ajax(request):
    if request.method == "POST":
        try:
            device_type = request.POST.get('device_type', 'controller')
            lineup = request.POST.get('lineup')
            model_name = (request.POST.get('model_name') or '').strip()
            image = request.FILES.get('image')
            try:
                unit_height = int(request.POST.get('unit_height') or 1)
                max_disk_count = int(request.POST.get('max_disk_count') or 0)
                controller_node_count = int(request.POST.get('controller_node_count') or 2)
                fabric_pool_ports_per_node = int(request.POST.get('fabric_pool_ports_per_node') or 2)
                storage_ports_per_node = int(request.POST.get('storage_ports_per_node') or 0)
            except (TypeError, ValueError):
                return JsonResponse({'error': 'Unit, 디스크 및 포트 수를 숫자로 입력하세요.'}, status=400)
            cluster_ports = [port.strip() for port in (request.POST.get('cluster_ports') or '').split(',') if port.strip()]
            valid_types = {choice[0] for choice in Product.DEVICE_TYPE_CHOICES}
            valid_lineups = {choice[0] for choice in Product.LINEUP_CHOICES}
            if device_type not in valid_types:
                return JsonResponse({'error': '장비 구분이 올바르지 않습니다.'}, status=400)
            if device_type == 'controller' and lineup not in valid_lineups:
                return JsonResponse({'error': 'Controller는 AFF, FAS 또는 AFX를 선택해야 합니다.'}, status=400)
            if device_type == 'shelf':
                lineup = ''
                controller_node_count = 2
                cluster_ports = []
                fabric_pool_ports_per_node = 0
                storage_ports_per_node = 0
            if not 1 <= unit_height <= 100 or not 0 <= max_disk_count <= 200:
                return JsonResponse({'error': 'Unit은 1~100, 디스크 수는 0~200 사이여야 합니다.'}, status=400)
            if controller_node_count not in (1, 2) or not 0 <= fabric_pool_ports_per_node <= 16 or not 0 <= storage_ports_per_node <= 32:
                return JsonResponse({'error': '노드 구성과 포트 수를 확인하세요.'}, status=400)

            if model_name:
                product = Product(
                    device_type=device_type,
                    lineup=lineup,
                    model_name=model_name,
                    unit_height=unit_height,
                    max_disk_count=max_disk_count,
                    controller_node_count=controller_node_count,
                    cluster_ports=cluster_ports,
                    fabric_pool_ports_per_node=fabric_pool_ports_per_node,
                    storage_ports_per_node=storage_ports_per_node,
                    image=image
                )
                product.full_clean()
                product.save()
                return JsonResponse({
                    'id': product.id,
                    'name': str(product),
                    'device_type': product.device_type,
                    'lineup': product.lineup,
                    'controller_node_count': product.controller_node_count,
                    'fabric_pool_ports_per_node': product.fabric_pool_ports_per_node,
                    'storage_ports_per_node': product.storage_ports_per_node,
                    'cluster_ports': product.cluster_ports,
                    'model_name': product.model_name,
                    'unit_height': product.unit_height,
                    'max_disk_count': product.max_disk_count,
                })
        except ValidationError as e:
            return JsonResponse({'error': '; '.join(e.messages)}, status=400)
        except Exception as e:
            return JsonResponse({'error': str(e)}, status=500)
    return JsonResponse({'error': 'Invalid request'}, status=400)

@login_required
def get_image_url(request):
    item_type = request.GET.get('type')
    item_id = request.GET.get('id')
    try:
        if item_type == 'customer':
            obj = Customer.objects.get(id=item_id)
            url = obj.logo.url if obj.logo else None
        else:
            obj = Product.objects.get(id=item_id)
            url = obj.image.url if obj.image else None
        return JsonResponse({'url': url})
    except:
        return JsonResponse({'url': None})


@login_required
@require_http_methods(["POST"])
def update_avatar(request):
    """사용자 아바타 시드 업데이트"""
    try:
        data = json.loads(request.body)
        seed = data.get('seed', '').strip()
        
        if not seed:
            return JsonResponse({'success': False, 'error': '시드 값이 필요합니다.'}, status=400)
        
        # UserProfile 가져오기 또는 생성
        profile, created = UserProfile.objects.get_or_create(user=request.user)
        profile.avatar_seed = seed
        profile.save()
        
        return JsonResponse({'success': True, 'avatar_url': profile.get_avatar_url()})
    except (ValueError, AttributeError):  # 잘못된 JSON 본문
        return JsonResponse({'success': False, 'error': '요청 형식이 올바르지 않습니다.'}, status=400)


@login_required
def get_available_node_numbers(request):
    """클러스터 이름으로 사용 가능한 노드 번호 조회"""
    cluster_name = request.GET.get('cluster_name', '').strip()
    installbase_id = request.GET.get('installbase_id', '').strip()
    
    if not cluster_name:
        return JsonResponse({'available_numbers': list(range(1, 41))})
    
    # 해당 클러스터에 등록된 모든 노드 번호 조회 (삭제되지 않은 것만)
    used_numbers = set()
    cluster_devices = InstallBase.objects.filter(
        cluster_name=cluster_name,
        deleted_at__isnull=True
    )
    if installbase_id.isdigit():
        cluster_devices = cluster_devices.exclude(pk=int(installbase_id))
    
    for device in cluster_devices:
        if device.node_number_1:
            used_numbers.add(device.node_number_1)
        if device.node_number_2:
            used_numbers.add(device.node_number_2)
    
    # 사용 가능한 노드 번호 (1-40 중 사용되지 않은 것)
    all_numbers = set(range(1, 41))
    available_numbers = sorted(list(all_numbers - used_numbers))
    
    return JsonResponse({'available_numbers': available_numbers})


def cluster_summary(nodes):
    """상세 화면 상단 지표와 구성 점검 항목을 클러스터 전체 기준으로 계산한다."""
    node_ids = [node.pk for node in nodes]
    set_count = len(nodes)
    models = sorted({node.product.model_name for node in nodes if node.product})
    ontaps = sorted({node.ontap_version for node in nodes if node.ontap_version})
    contracts = sorted(node.contract_end_date for node in nodes if node.contract_end_date)
    mgmt_ip = next((node.cluster_mgmt_ip for node in nodes if node.cluster_mgmt_ip), '')
    mgmt_ip = mgmt_ip.rsplit(':', 1)[-1].strip()  # 'cluster_mgmt : 10.x.x.x' 형식 대응
    # AFX처럼 단일 노드 장비는 장비 1대가 노드 1개
    node_total = sum(1 if node.product and node.product.controller_node_count == 1 else 2 for node in nodes)
    all_single = bool(nodes) and node_total == set_count
    facts = [
        ('클러스터' if all_single else '멀티노드 클러스터' if node_total > 2 else 'HA 클러스터', node_total, '노드'),
        ('컨트롤러', set_count, '대') if all_single else ('HA 페어', set_count, 'Set'),
        ('모델', ' · '.join(models) or '—', ''),
        ('ONTAP', ontaps[0] if ontaps else '—', ''),
        ('가장 빠른 계약 종료', contracts[0].strftime('%Y.%m.%d') if contracts else '—', ''),
        ('Cluster Mgmt', mgmt_ip or '—', ''),
    ]

    def covered(model, field='install_base_id'):
        return set(model.objects.filter(**{f'{field}__in': node_ids}).values_list(field, flat=True))

    def ratio(label, done):
        return ('ok' if done == set_count else 'warn', label, f'{done} / {set_count} Set')

    cluster_port_nodes = [node for node in nodes if node.is_switch_connected]
    fabric_port_nodes = [node for node in nodes if node.is_fabric_pool_connected]
    disk_nodes = covered(InternalDisk) | covered(ShelfDisk, 'shelf__install_base_id')
    open_issues = Issue.objects.filter(
        Q(target_cluster_id__in=node_ids) | Q(target_node_id__in=node_ids),
        deleted_at__isnull=True, status__in=['진행중'],
    ).distinct().count()
    checks = [
        ('bad', '진행 중 이슈', f'{open_issues}건') if open_issues else ('ok', '진행 중 이슈', '없음'),
        ('ok', 'ONTAP 버전', '일치') if len(ontaps) <= 1 else ('warn', 'ONTAP 버전', f'{len(ontaps)}종'),
    ]
    if cluster_port_nodes:
        linked = covered(StorageSwitchConnection)
        checks.append(ratio('Cluster 포트 입력', sum(1 for node in cluster_port_nodes if node.pk in linked) + set_count - len(cluster_port_nodes)))
    if fabric_port_nodes:
        linked = covered(FabricPoolSwitchConnection)
        checks.append(ratio('Fabric Pool 포트 입력', sum(1 for node in fabric_port_nodes if node.pk in linked) + set_count - len(fabric_port_nodes)))
    storage_port_nodes = [node for node in nodes if node.is_storage_switch_connected]
    if storage_port_nodes:
        linked = covered(StorageNetworkConnection)
        checks.append(ratio('스토리지 스위치 포트 입력', sum(1 for node in storage_port_nodes if node.pk in linked) + set_count - len(storage_port_nodes)))
    checks.append(ratio('Rack 배치', len(covered(RackPlacement, 'asset_id'))))
    if nodes and all(node.product.lineup == 'AFX' for node in nodes):
        # AFX Shelf·디스크는 HA 쌍이 아니라 클러스터에 붙으므로 클러스터 하나로 센다
        checks.append(('ok' if disk_nodes else 'warn', '디스크 입력', f'{int(bool(disk_nodes))} / 1 클러스터'))
    else:
        checks.append(ratio('디스크 입력', len(disk_nodes)))
    checks.append(ratio('Active IQ 연동', sum(1 for node in nodes if node.active_iq_enabled)))
    return facts, checks


def _engineer_rank_data(engineer, rank_names):
    """담당 엔지니어 직급 표시값. 직급 이름은 호출하는 쪽이 한 번만 읽어 넘긴다(엔지니어마다 조회하지 않게)."""
    profile = getattr(engineer, 'profile', None)
    if not profile:
        return {'border_color': '#e2e8f0', 'glow_opacity': '0', 'glow_color': '', 'animation': '', 'badge': ''}
    profile._rank_display = rank_names.get(profile.user_rank) or profile.user_rank
    return profile.get_rank_data()


@login_required
def installbase_detail(request, pk):
    from .health_views import health_for_installbase
    rank_names = dict(UserRank.objects.values_list('code', 'name'))
    # 장비 상세 정보 가져오기 (없으면 404 에러) - 최적화: select_related 사용
    installbase = get_object_or_404(
        InstallBase.objects.select_related(
            'customer', 'product', 'cluster_switch', 
            'cluster_switch__switch_model_1', 'cluster_switch__switch_model_2',
            'fabric_pool_switch', 'fabric_pool_switch__switch_model_1', 'fabric_pool_switch__switch_model_2'
        ).prefetch_related('assigned_engineers', 'assigned_engineers__profile', 'shelves__product', 'shelves__disks__part', 'internal_disks__part'),
        pk=pk
    )
    
    # 같은 cluster_name을 가진 모든 노드들 가져오기 (삭제되지 않은 것만)
    # cluster_name이 빈 문자열이거나 None인 경우를 처리
    if installbase.cluster_name:
        # cluster_name 정규화 (공백 제거)
        normalized_cluster_name = installbase.cluster_name.strip()
        
        # 먼저 넓은 범위로 가져온 후 Python 레벨에서 정규화하여 필터링
        # cluster_name이 비슷한 것들을 모두 가져오기 (icontains 사용)
        from django.db.models import Case, When, IntegerField
        candidate_nodes = InstallBase.objects.filter(
            deleted_at__isnull=True,
            cluster_name__icontains=normalized_cluster_name
        ).select_related(
            'product', 'customer', 'cluster_switch', 
            'cluster_switch__switch_model_1', 'cluster_switch__switch_model_2',
            'fabric_pool_switch', 'fabric_pool_switch__switch_model_1', 'fabric_pool_switch__switch_model_2'
        ).prefetch_related('assigned_engineers', 'assigned_engineers__profile', 'shelves__product', 'shelves__disks__part', 'internal_disks__part')
        
        # Python 레벨에서 cluster_name 정규화 후 정확히 일치하는 것만 필터링
        all_cluster_nodes = []
        for node in candidate_nodes:
            node_normalized = (node.cluster_name or '').strip() if node.cluster_name else ''
            if node_normalized == normalized_cluster_name:
                all_cluster_nodes.append(node)
        
        # 정규화된 노드가 없으면 현재 노드만 사용
        if not all_cluster_nodes:
            all_cluster_nodes = [installbase]
        else:
            # node_number로 정렬
            from django.db.models import Case, When, IntegerField
            all_cluster_nodes.sort(key=lambda x: (
                x.node_number_1 if x.node_number_1 is not None else 999,
                x.node_number_2 if x.node_number_2 is not None else 999,
                x.id
            ))
    else:
        # cluster_name이 없는 경우 현재 노드만
        all_cluster_nodes = [installbase]
    
    # 멀티노드 여부 판단 (4노드 이상 = 2개 이상의 InstallBase 레코드)
    # QuerySet인 경우 count() 사용 (더 효율적)
    if isinstance(all_cluster_nodes, list):
        cluster_node_count = len(all_cluster_nodes)
        is_multi_node = cluster_node_count >= 2
    else:
        cluster_node_count = all_cluster_nodes.count()
        is_multi_node = cluster_node_count >= 2
    
    # 증설 이력 가져오기 (최적화: select_related 사용)
    if is_multi_node and installbase.cluster_name:
        # 멀티노드 클러스터일 때: 클러스터 전체 노드의 이력을 가져오기 (날짜 내림차순)
        if isinstance(all_cluster_nodes, list):
            node_ids = [node.pk for node in all_cluster_nodes]
        else:
            node_ids = list(all_cluster_nodes.values_list('pk', flat=True))
        expansions = ExpansionHistory.objects.filter(install_base_id__in=node_ids).select_related('install_base').order_by('-expansion_date')
    else:
        # 일반 클러스터일 때: 현재 노드의 이력만 가져오기
        expansions = installbase.expansions.select_related('install_base').all().order_by('-expansion_date')
    
    # 총 노드 수 계산 (각 InstallBase 레코드는 2개의 노드를 나타냄)
    # 단일 노드 장비(AFX 등)는 1노드로 센다
    total_node_count = sum(1 if node.product and node.product.controller_node_count == 1 else 2 for node in all_cluster_nodes)
    if isinstance(all_cluster_nodes, list):
        cluster_members = [node for node in all_cluster_nodes if node.pk != pk]
    else:
        cluster_members = all_cluster_nodes.exclude(pk=pk)

    node_ids = [node.pk for node in all_cluster_nodes] if isinstance(all_cluster_nodes, list) else list(all_cluster_nodes.values_list('pk', flat=True))
    node_rack_placements = list(RackPlacement.objects.filter(asset_id__in=node_ids).select_related('rack', 'rack__customer'))
    rack_placement_by_asset = {}
    for placement in node_rack_placements:
        rack_placement_by_asset.setdefault(placement.asset_id, placement)
    
    # 멀티노드일 때 노드 정보를 JSON으로 직렬화
    import json
    nodes_data = []
    if all_cluster_nodes:
        for node in all_cluster_nodes:
            node_rack_placement = rack_placement_by_asset.get(node.pk)
            # 노드 번호 계산 (node_number_1이 있으면 사용, 없으면 순서대로)
            node_num = node.node_number_1 if node.node_number_1 is not None else None
            # product 이미지 URL
            product_image_url = ''
            if node.product and node.product.image:
                product_image_url = node.product.image.url
            
            nodes_data.append({
                'pk': node.pk,
                'active_iq_enabled': node.active_iq_enabled,
                'customer_id': node.customer_id,
                'idc_location_id': node.idc_location_id,
                'node_number_1': node.node_number_1,
                'node_number_2': node.node_number_2,
                'node_name_1': node.node_name_1 or '',
                'node_name_2': node.node_name_2 or '',
                'serial_number_1': node.serial_number_1 or '',
                'serial_number_2': node.serial_number_2 or '',
                'product_model_name': node.product.model_name if node.product else '',
                'product_image_url': product_image_url,
                'ontap_version': node.ontap_version or '',
                'bmc_version_1': node.bmc_version_1 or '',
                'bmc_version_2': node.bmc_version_2 or '',
                'license_type': node.license_type or '',
                'service_level': node.service_level or '',
                'service_level_display': node.get_service_level_display(),
                'periodic_inspection': node.periodic_inspection or '',
                'periodic_inspection_display': node.get_periodic_inspection_display(),
                'project': node.project or '',
                'service_name': node.service_name or '',
                'controller_slots': node.controller_slots or '',
                'is_switch_connected': node.is_switch_connected,
                'cluster_switch_name_1': node.cluster_switch.switch_name_1 if node.cluster_switch and node.cluster_switch.switch_name_1 else '',
                'cluster_switch_name_2': node.cluster_switch.switch_name_2 if node.cluster_switch and node.cluster_switch.switch_name_2 else '',
                'cluster_switch_model_1': node.cluster_switch.switch_model_1.model_name if node.cluster_switch and node.cluster_switch.switch_model_1 else '',
                'cluster_switch_model_2': node.cluster_switch.switch_model_2.model_name if node.cluster_switch and node.cluster_switch.switch_model_2 else '',
                'cluster_switch_serial_1': node.cluster_switch.serial_number_1 if node.cluster_switch and node.cluster_switch.serial_number_1 else '',
                'cluster_switch_serial_2': node.cluster_switch.serial_number_2 if node.cluster_switch and node.cluster_switch.serial_number_2 else '',
                'cluster_switch_ip_1': str(node.cluster_switch.ip_address_1) if node.cluster_switch and node.cluster_switch.ip_address_1 else '',
                'cluster_switch_ip_2': str(node.cluster_switch.ip_address_2) if node.cluster_switch and node.cluster_switch.ip_address_2 else '',
                'cluster_switch_front_image_1': node.cluster_switch.switch_model_1.front_image.url if node.cluster_switch and node.cluster_switch.switch_model_1 and node.cluster_switch.switch_model_1.front_image else '',
                'cluster_switch_back_image_1': node.cluster_switch.switch_model_1.back_image.url if node.cluster_switch and node.cluster_switch.switch_model_1 and node.cluster_switch.switch_model_1.back_image else '',
                'cluster_switch_front_image_2': node.cluster_switch.switch_model_2.front_image.url if node.cluster_switch and node.cluster_switch.switch_model_2 and node.cluster_switch.switch_model_2.front_image else '',
                'cluster_switch_back_image_2': node.cluster_switch.switch_model_2.back_image.url if node.cluster_switch and node.cluster_switch.switch_model_2 and node.cluster_switch.switch_model_2.back_image else '',
                'is_fabric_pool_connected': node.is_fabric_pool_connected,
                'fabric_pool_switch_name_1': node.fabric_pool_switch.switch_name_1 if node.fabric_pool_switch and node.fabric_pool_switch.switch_name_1 else '',
                'fabric_pool_switch_name_2': node.fabric_pool_switch.switch_name_2 if node.fabric_pool_switch and node.fabric_pool_switch.switch_name_2 else '',
                'fabric_pool_switch_model_1': node.fabric_pool_switch.switch_model_1.model_name if node.fabric_pool_switch and node.fabric_pool_switch.switch_model_1 else '',
                'fabric_pool_switch_model_2': node.fabric_pool_switch.switch_model_2.model_name if node.fabric_pool_switch and node.fabric_pool_switch.switch_model_2 else '',
                'fabric_pool_switch_serial_1': node.fabric_pool_switch.serial_number_1 if node.fabric_pool_switch and node.fabric_pool_switch.serial_number_1 else '',
                'fabric_pool_switch_serial_2': node.fabric_pool_switch.serial_number_2 if node.fabric_pool_switch and node.fabric_pool_switch.serial_number_2 else '',
                'fabric_pool_switch_ip_1': str(node.fabric_pool_switch.ip_address_1) if node.fabric_pool_switch and node.fabric_pool_switch.ip_address_1 else '',
                'fabric_pool_switch_ip_2': str(node.fabric_pool_switch.ip_address_2) if node.fabric_pool_switch and node.fabric_pool_switch.ip_address_2 else '',
                'fabric_pool_switch_front_image_1': node.fabric_pool_switch.switch_model_1.front_image.url if node.fabric_pool_switch and node.fabric_pool_switch.switch_model_1 and node.fabric_pool_switch.switch_model_1.front_image else '',
                'fabric_pool_switch_back_image_1': node.fabric_pool_switch.switch_model_1.back_image.url if node.fabric_pool_switch and node.fabric_pool_switch.switch_model_1 and node.fabric_pool_switch.switch_model_1.back_image else '',
                'fabric_pool_switch_front_image_2': node.fabric_pool_switch.switch_model_2.front_image.url if node.fabric_pool_switch and node.fabric_pool_switch.switch_model_2 and node.fabric_pool_switch.switch_model_2.front_image else '',
                'fabric_pool_switch_back_image_2': node.fabric_pool_switch.switch_model_2.back_image.url if node.fabric_pool_switch and node.fabric_pool_switch.switch_model_2 and node.fabric_pool_switch.switch_model_2.back_image else '',
                'cluster_mgmt_ip': node.cluster_mgmt_ip or '',
                'country': node.country or '',
                'country_display': node.get_country_display() or '',
                'location': node.location or '',
                'rack_space': node.rack_space or '',
                'rack_detail_url': reverse('rack_detail', args=[node_rack_placement.rack_id]) if node_rack_placement else '',
                'rack_preview_url': (
                    reverse('rack_preview_image', args=[node_rack_placement.rack_id]) + f'?asset={node.pk}'
                    if node_rack_placement else ''
                ),
                'shelf_models': node.shelf_models or '',
                'disk_info': node.disk_info or '',
                'ip_lists': node.ip_lists or '',
                'cluster_mgmt_ip': node.cluster_mgmt_ip or '',
                'node1_mgmt_ip': node.node1_mgmt_ip or '',
                'node2_mgmt_ip': node.node2_mgmt_ip or '',
                'node1_bmc_ip': node.node1_bmc_ip or '',
                'node2_bmc_ip': node.node2_bmc_ip or '',
                'other_ips': node.other_ips or '',
                'install_date': node.install_date.strftime('%Y-%m-%d') if node.install_date else '',
                'contract_end_date': node.contract_end_date.strftime('%Y-%m-%d') if node.contract_end_date else '',
                'maintenance_start': node.maintenance_start.strftime('%Y-%m-%d') if node.maintenance_start else '',
                'maintenance_end': node.maintenance_end.strftime('%Y-%m-%d') if node.maintenance_end else '',
                'assigned_engineers': [
                    {
                        'username': e.username, 
                        'last_name': e.last_name or '', 
                        'first_name': e.first_name or '',
                        'avatar_seed': getattr(e.profile, 'avatar_seed', None) or e.username if hasattr(e, 'profile') and e.profile else e.username,
                        'rank_data': _engineer_rank_data(e, rank_names),
                    } for e in node.assigned_engineers.all()
                ],
            })
    
    rack_placements = [placement for placement in node_rack_placements if placement.asset_id == installbase.pk]
    rack_placement = rack_placements[0] if rack_placements else None
    cluster_facts, cluster_checks = cluster_summary(all_cluster_nodes)
    cluster_issues_data = [
        {
            'pk': issue.pk,
            'set': issue.target_node_id or issue.target_cluster_id,
            'node': issue.target_node_number,
            'title': issue.title,
            'date': issue.issue_date.isoformat(),
            'case': issue.case_number or '',
            'status': issue.status,
            'url': reverse('issue_detail', args=[issue.pk]),
        }
        for issue in Issue.objects.filter(
            Q(target_cluster_id__in=node_ids) | Q(target_node_id__in=node_ids),
            deleted_at__isnull=True,
        ).distinct().order_by('-issue_date', '-pk')
    ]
    disk_configuration_nodes = [node for node in all_cluster_nodes if node.internal_disks.all() or node.shelves.all()]
    # Active IQ 실제값은 shelves.all()에 붙여 두므로 템플릿이 같은 객체를 쓰도록 미리 불러 둔다
    prefetch_related_objects(all_cluster_nodes, 'shelves__product', 'shelves__disks__part')
    for node in all_cluster_nodes:
        node.aiq_only_shelves = compare_with_installbase(node)
        if (node.aiq_only_shelves or getattr(node, 'aiq_internal', None)) and node not in disk_configuration_nodes:
            disk_configuration_nodes.append(node)
    context = {
        'nodes_data': nodes_data,
        'aiq_data': detail_active_iq(installbase, all_cluster_nodes) if installbase.active_iq_enabled else None,
        'aiq_health': health_for_installbase(installbase) if installbase.active_iq_enabled else None,
        'aiq_changes': list(ActiveIQChange.objects.filter(cluster_name=(installbase.cluster_name or '').strip(),
                                                          detected_at__gte=timezone.now() - timedelta(days=30))[:100]),
        'cluster_issues_data': cluster_issues_data,
        'inspection_history': inspection_history.for_device(installbase),  # 정기점검 탭
        'cluster_facts': cluster_facts,
        'cluster_checks': cluster_checks,
        'rack_placements': rack_placements,
        'rack_placement': rack_placement,
        'installbase': installbase,
        'expansions': expansions,
        'cluster_members': cluster_members,  # 다른 노드들 (기존 호환성)
        'all_cluster_nodes': all_cluster_nodes,  # 모든 노드 (현재 노드 포함)
        'disk_configuration_nodes': disk_configuration_nodes,
        'disk_model_totals': installed_disk_model_totals(all_cluster_nodes),
        'is_multi_node': is_multi_node,
        'cluster_node_count': cluster_node_count,  # 클러스터 노드 개수
        'total_node_count': total_node_count,  # 총 노드 수
        'nodes_data_json': json.dumps(nodes_data),  # JSON 데이터
    }
    return render(request, 'installbase_detail.html', context)


@login_required
def add_expansion_ajax(request, pk):
    if request.method == "POST":
        install_base = get_object_or_404(InstallBase, pk=pk)
        date_val = request.POST.get('date')
        desc_val = request.POST.get('description')
        node_id = request.POST.get('node_id')  # 멀티노드 클러스터일 때 선택한 노드 ID

        if date_val and desc_val:
            # 멀티노드 클러스터일 때는 선택한 노드 ID를 사용, 아니면 현재 노드 사용
            target_install_base = install_base
            if node_id:
                # 같은 클러스터 내의 노드인지 확인
                target_install_base = get_object_or_404(InstallBase, pk=node_id, cluster_name=install_base.cluster_name, deleted_at__isnull=True)
            
            # 1. DB에 저장
            expansion = ExpansionHistory.objects.create(
                install_base=target_install_base,
                expansion_date=date_val,
                description=desc_val
            )

            # 2. [수정됨] 에러 방지를 위해 날짜를 문자열 그대로 반환하거나
            # 모델 인스턴스에서 직접 처리하는 대신 입력받은 형식을 활용합니다.
            return JsonResponse({
                'status': 'success',
                'id': expansion.id,
                'date': date_val, # 이미 YYYY-MM-DD 형식이므로 그대로 전달
                'description': expansion.description,
                'node_name_1': target_install_base.node_name_1 or '',
                'node_name_2': target_install_base.node_name_2 or '',
                'serial_number_1': target_install_base.serial_number_1,
                'serial_number_2': target_install_base.serial_number_2 or ''
            })
    return JsonResponse({'status': 'fail'}, status=400)

@login_required
def edit_expansion_ajax(request, pk):
    if request.method == "POST":
        expansion = get_object_or_404(ExpansionHistory, pk=pk)
        date_val = request.POST.get('date')
        desc_val = request.POST.get('description')

        if date_val and desc_val:
            expansion.expansion_date = date_val
            expansion.description = desc_val
            expansion.save()
            return JsonResponse({
                'status': 'success',
                'date': date_val,
                'description': expansion.description,
                'node_name_1': expansion.install_base.node_name_1 or '',
                'node_name_2': expansion.install_base.node_name_2 or '',
                'serial_number_1': expansion.install_base.serial_number_1,
                'serial_number_2': expansion.install_base.serial_number_2 or ''
            })
    return JsonResponse({'status': 'fail'}, status=400)

@login_required
def delete_expansion_ajax(request, pk):
    if request.method == "POST":
        expansion = get_object_or_404(ExpansionHistory, pk=pk)
        expansion.delete()
        return JsonResponse({'status': 'success'})
    return JsonResponse({'status': 'fail'}, status=400)


_DASHBOARD_LOCATION_RULES = {
    'KR': (
        (('가산',), '가산 데이터센터', 37.4744, 126.8836),
        (('광명', '소하'), '경기 광명', 37.4786, 126.8644),
        (('상암', '성암로', '월드컵북로'), '서울 상암', 37.5794, 126.8893),
        (('당진',), '충남 당진', 36.8896, 126.6458),
        (('파주', '파idc'), '경기 파주', 37.7599, 126.7802),
        (('광주',), '광주광역시', 35.1595, 126.8526),
        (('의왕',), '경기 의왕', 37.3447, 126.9683),
        (('온양', '아산', '삼성디스플레이'), '충남 아산', 36.7898, 127.0018),
        (('화성', '동탄'), '경기 화성', 37.1995, 126.8312),
        (('평택',), '경기 평택', 36.9921, 127.1127),
        (('기흥',), '경기 기흥', 37.2750, 127.1150),
        (('분당', '호스트웨이'), '경기 성남·분당', 37.3826, 127.1189),
        (('천안',), '충남 천안', 36.8151, 127.1139),
        (('안성',), '경기 안성', 37.0080, 127.2797),
        (('송파', '오금'), '서울 송파', 37.5048, 127.1147),
        (('역삼',), '서울 역삼', 37.5006, 127.0364),
        (('명동',), '서울 명동', 37.5609, 126.9858),
        (('평촌',), '경기 평촌', 37.3943, 126.9568),
        (('서산', '성연'), '충남 서산', 36.7845, 126.4503),
        (('코엑스',), '서울 삼성동', 37.5125, 127.0590),
        (('울산',), '울산광역시', 35.5384, 129.3114),
        (('송도',), '인천 송도', 37.3824, 126.6434),
        (('청안', '괴산'), '충북 괴산', 36.8154, 127.7867),
        (('케피코',), '경기 군포', 37.3617, 126.9352),
    ),
    'US': (
        (('la4', 'north douglas', 'el segundo'), 'El Segundo · Equinix LA4', 33.9192, -118.4165),
        (('la7', 'francisco street', 'torrance'), 'Torrance · Equinix LA7', 33.8358, -118.3406),
        (('알라바마', 'hmma'), 'Montgomery, Alabama', 32.3668, -86.3000),
        (('kma', '북미법인'), 'Irvine, California', 33.6846, -117.8265),
        (('북미연구소', 'plymouth', 'commerce center'), 'Plymouth, Michigan', 42.3714, -83.4702),
    ),
    'DE': (
        (('fr2', 'friesstraße', 'friesstrasse'), 'Frankfurt · Equinix FR2', 50.1300, 8.7510),
        (('fr7',), 'Frankfurt · Equinix FR7', 50.1109, 8.6821),
        (('질리나', 'zilina'), 'Žilina, Slovakia', 49.2231, 18.7394),
        (('haee', '유럽법인'), 'Offenbach, Germany', 50.0956, 8.7761),
    ),
    'CN': (
        (('시안', "xi'an", 'xian'), "Xi'an, China", 34.3416, 108.9398),
        (('중국법인', '북경', 'beijing', 'xiaoyun'), 'Beijing, China', 39.9042, 116.4074),
    ),
    'IN': (
        (('기아', 'kmi'), 'Anantapur, India', 14.6819, 77.6006),
        (('케피코',), 'Chennai, India', 13.0827, 80.2707),
    ),
    'SG': ((('싱가포르',), 'Singapore', 1.3521, 103.8198),),
    'SK': ((('슬로바키아', '질리나'), 'Žilina, Slovakia', 49.2231, 18.7394),),
}

_DASHBOARD_COUNTRY_DEFAULTS = {
    'KR': ('대한민국 기타', 36.3504, 127.3845),
    'US': ('United States', 39.8283, -98.5795),
    'DE': ('Germany', 51.1657, 10.4515),
    'CN': ('China', 35.8617, 104.1954),
    'IN': ('India', 20.5937, 78.9629),
    'SG': ('Singapore', 1.3521, 103.8198),
    'SK': ('Slovakia', 48.6690, 19.6990),
}


def _dashboard_location(country, text):
    normalized = re.sub(r'\s+', ' ', text or '').strip().lower()
    for keywords, label, latitude, longitude in _DASHBOARD_LOCATION_RULES.get(country, ()):
        if any(keyword.lower() in normalized for keyword in keywords):
            return label, latitude, longitude
    return _DASHBOARD_COUNTRY_DEFAULTS.get(country, (country or '기타 지역', 0.0, 0.0))


def _dashboard_point(item):
    """장비의 IDC를 지도 좌표로 해석한다. 지도에 찍을 수 없으면 None."""
    idc = item.idc_location if item else None
    if not idc or not idc.address.strip():
        return None
    country = (idc.country or item.country or '').strip().upper()
    resolved_label, latitude, longitude = _dashboard_location(country, ' '.join(filter(None, [idc.name, idc.address.strip()])))
    # 같은 지도 좌표로 해석된 IDC는 하나의 점으로 합친다. 주소 표기가 조금
    # 달라도 동일 좌표라면 마커가 완전히 포개져 한쪽을 선택할 수 없기 때문이다.
    key = f'{country}|{round(float(latitude), 4)}|{round(float(longitude), 4)}'
    return key, country, resolved_label, latitude, longitude


def _dashboard_map_points(installbases):
    grouped = {}
    for item in installbases:
        resolved = _dashboard_point(item)
        if not resolved:
            continue
        key, country, resolved_label, latitude, longitude = resolved
        idc = item.idc_location
        address = idc.address.strip()
        point = grouped.setdefault(key, {
            'key': key, 'label': idc.name, 'address': address, 'country': country,
            'lat': latitude, 'lon': longitude, 'count': 0, 'cases': 0,
            '_resolved_label': resolved_label, '_idc_names': [],
        })
        if idc.name not in point['_idc_names']:
            point['_idc_names'].append(idc.name)
        point['count'] += 1
    points = []
    for point in grouped.values():
        idc_names = point.pop('_idc_names')
        resolved_label = point.pop('_resolved_label')
        if len(idc_names) > 1:
            point['label'] = f'{resolved_label} · {len(idc_names)}개 IDC'
            point['address'] = f'{idc_names[0]} 외 {len(idc_names) - 1}개 IDC'
        points.append(point)
    points.sort(key=lambda point: (-point['count'], point['label']))
    return {
        'world': [point for point in points if point['country'] != 'KR'],
        'korea': [point for point in points if point['country'] == 'KR'],
    }

def issue_case(issue, today):
    """이슈 하나를 진행 단계(등록·배송·종료·반납) 표시 값으로 바꾼다."""
    target = issue.target_cluster or issue.target_node
    rmas = [rma for rma in issue.rmas.all() if rma.deleted_at is None]
    closed = issue.status == '종료'
    late = not closed and any(rma.is_delayed == 'delayed' for rma in rmas)
    unreturned = any(rma.return_status in ('not_returned', 'required') for rma in rmas)
    delivered = any(rma.delivery_date for rma in rmas)
    # 막대 순서: 등록 · 배송 · 종료 · 반납. 종료했어도 반납할 RMA가 남았으면 '반납'이 현재 단계다
    step = (3 if unreturned else 4) if closed else 2 if delivered else 1
    flow = [
        ('late' if late and n == step - 1 else 'on') if n < step else 'now' if n == step else ''
        for n in range(4)
    ]
    if closed:
        pill, pill_class = ('종료 · 미반납', 'warn') if unreturned else ('종료', 'pos')
    else:
        # 표시는 이슈 상태 그대로. RMA 진행은 옆의 단계 막대가 보여 준다.
        pill, pill_class = (f'{issue.status} · 지연배송', 'neg') if late else (issue.status, 'warn')
    return {
        'issue': issue,
        'cluster': target.cluster_name if target else '',
        'customer': target.customer if target else None,
        'days': max((today - issue.issue_date).days, 0),
        'closed': closed,
        'flow': flow,
        'pill': pill,
        'pill_class': pill_class,
    }


@login_required
def dashboard(request):
    # 1. 전체 장비 수량 (삭제된 것 포함)
    total_storage_count = InstallBase.objects.count()
    
    # 2. 활성화된 스토리지 수량 (삭제되지 않은 장비만)
    active_installbases = InstallBase.objects.filter(deleted_at__isnull=True)
    active_storage_count = active_installbases.count()
    
    # 3. 진행 중인 이슈 수량
    open_issues_count = Issue.objects.filter(
        deleted_at__isnull=True,
        status__in=['진행중']
    ).count()
    
    # 4. 반납 되지 않은 RMA 수량
    not_returned_rma_count = RMA.objects.filter(
        deleted_at__isnull=True,
        return_status__in=['not_returned', 'required']
    ).count()
    
    # 5. 최근 1주일 내 발생한 이슈
    one_week_ago = timezone.now() - timedelta(days=7)
    recent_issues = Issue.objects.filter(
        deleted_at__isnull=True,
        issue_date__gte=one_week_ago
    ).order_by('-issue_date')
    
    map_points = _dashboard_map_points(active_installbases.select_related('idc_location'))
    today = timezone.localdate()
    from .report_views import contract_rows
    # 카드를 누르면 가는 계약 만료 예정 90일 탭과 같은 기준(유지보수·백계약 중 먼저 오는 날)으로 센다
    contract_due = contract_rows('90', today)
    operations_health = {
        'missing_idc': active_installbases.filter(idc_location__isnull=True).count(),
        'unplaced': active_installbases.filter(rack_placements__isnull=True).count(),
        'maintenance_due': len(contract_due),
        'connection_incomplete': active_installbases.filter(
            Q(is_switch_connected=True, cluster_port_connections__isnull=True)
            | Q(is_fabric_pool_connected=True, fabric_pool_port_connections__isnull=True)
            | Q(is_storage_switch_connected=True, storage_network_connections__isnull=True)
        ).distinct().count(),
        'disk_configuration_missing': disk_configuration_missing(active_installbases),
    }
    open_cases = [
        issue_case(issue, today)
        for issue in Issue.objects.filter(deleted_at__isnull=True, status__in=['진행중'])
        .select_related('target_cluster__customer', 'target_node__customer',
                        'target_cluster__idc_location', 'target_node__idc_location')
        .prefetch_related('rmas').order_by('issue_date', 'pk')
    ]
    points_by_key = {point['key']: point for point in map_points['world'] + map_points['korea']}
    for case in open_cases:
        resolved = _dashboard_point(case['issue'].target_cluster or case['issue'].target_node)
        case['pin'] = resolved[0] if resolved and resolved[0] in points_by_key else ''
        if case['pin']:
            points_by_key[case['pin']]['cases'] += 1
    delayed_rma_count = RMA.objects.filter(
        deleted_at__isnull=True,
        return_status__in=['not_returned', 'required'],
        is_delayed='delayed',
    ).count()
    maintenance_due_last = max((row['due'] for row in contract_due), default=None)
    cluster_total = len({
        (name or '').strip() for name in active_installbases.values_list('cluster_name', flat=True)
    })
    list_url = reverse('installbase_list')
    install_gaps = [
        {'label': label, 'count': count, 'href': href,
         'percent': round(count / active_storage_count * 100) if active_storage_count else 0}
        for label, count, href in [
            ('디스크 구성 미입력', operations_health['disk_configuration_missing'], f'{list_url}?gap=disk'),
            ('Rack 미배치', operations_health['unplaced'], f'{list_url}?gap=rack'),
            ('IDC 미지정', operations_health['missing_idc'], f'{list_url}?gap=idc'),
            ('스위치 연결 미완료', operations_health['connection_incomplete'], f'{list_url}?gap=sw'),
        ]
    ]
    def share(rows, limit, other=True):
        top = rows[:limit]
        rest = sum(n for _, n in rows[limit:])
        if rest and other:
            top.append(('기타', rest))
        return [{'label': label, 'count': n,
                 'percent': round(n / active_storage_count * 100) if active_storage_count else 0}
                for label, n in top]

    model_mix = share([(r['product__model_name'] or '미지정', r['n']) for r in active_installbases
                       .values('product__model_name').annotate(n=Count('id')).order_by('-n', 'product__model_name')], 10, other=False)
    lineup_mix = share([(r['product__lineup'] or '기타', r['n']) for r in active_installbases
                        .values('product__lineup').annotate(n=Count('id')).order_by('-n')], 3)
    trains = Counter()
    for version in active_installbases.values_list('ontap_version', flat=True):
        match = re.match(r'\s*(\d+\.\d+)', version or '')
        trains[match.group(1) if match else '미확인'] += 1
    ontap_mix = share(trains.most_common(), 3, other=False)
    for gap in install_gaps:
        gap['done'] = 100 - gap['percent']
        gap['ring'] = round(131.9 * gap['percent'] / 100, 1)  # 미입력 비율만큼 원을 비운다
    oldest_days = max((case['days'] for case in open_cases), default=0) or 1
    age_bars = [{'height': max(8, round(case['days'] / oldest_days * 100)),
                 'level': 'hi' if case['days'] >= 30 else 'mid' if case['days'] >= 14 else ''}
                for case in open_cases[:12]]
    # shortcut: RMA 칸은 최대 30칸만 그린다. 미반납이 더 많아지면 숫자만 보면 된다.
    rma_cells = (['late'] * delayed_rma_count + [''] * max(0, not_returned_rma_count - delayed_rma_count))[:30]
    world_equipment_count = sum(point['count'] for point in map_points['world'])
    korea_equipment_count = sum(point['count'] for point in map_points['korea'])

    def top_locations(points, total):
        return [
            {**point, 'percentage': round((point['count'] / total) * 100) if total else 0}
            for point in points[:3]
        ]

    from .health_views import broken_asup_systems
    asup_broken = list(broken_asup_systems().values('cluster__cluster_name').annotate(last=Min('asup_generated_at'))
                       .order_by(F('last').asc(nulls_first=True), 'cluster__cluster_name'))
    for row in asup_broken:
        row['days'] = (timezone.now() - row['last']).days if row['last'] else None

    last_sync = ActiveIQSyncRun.objects.first()
    since = timezone.now() - timedelta(days=7)
    recent_changes = list(ActiveIQChange.objects.filter(detected_at__gte=since)[:12])
    cluster_pk = dict(active_installbases.filter(cluster_name__in={c.cluster_name for c in recent_changes})
                      .order_by('-pk').values_list('cluster_name', 'pk'))
    for change in recent_changes:
        change.ib_pk = cluster_pk.get(change.cluster_name)

    context = {
        'last_sync': last_sync,
        'recent_changes': recent_changes,
        'recent_change_count': ActiveIQChange.objects.filter(detected_at__gte=since).count(),
        'recent_port_down': ActiveIQChange.objects.filter(detected_at__gte=since, kind='port_down').count(),
        'asup_broken': asup_broken,
        'total_storage_count': total_storage_count,
        'active_storage_count': active_storage_count,
        'open_issues_count': open_issues_count,
        'not_returned_rma_count': not_returned_rma_count,
        'recent_issues': recent_issues,
        'dashboard_map_data': map_points,
        'world_equipment_count': world_equipment_count,
        'korea_equipment_count': korea_equipment_count,
        'world_top_locations': top_locations(map_points['world'], world_equipment_count),
        'korea_top_locations': top_locations(map_points['korea'], korea_equipment_count),
        'dashboard_updated_at': timezone.localtime(),
        'operations_health': operations_health,
        'open_cases': open_cases,
        'oldest_case': open_cases[0] if open_cases else None,
        'delayed_rma_count': delayed_rma_count,
        'maintenance_due_last': maintenance_due_last,
        'cluster_total': cluster_total,
        'install_gaps': install_gaps,
        'model_mix': model_mix,
        'lineup_mix': lineup_mix,
        'ontap_mix': ontap_mix,
        'age_bars': age_bars,
        'rma_cells': rma_cells,
        'rma_waiting_count': max(0, not_returned_rma_count - delayed_rma_count),
        'active_percent': round(active_storage_count / total_storage_count * 100) if total_storage_count else 0,
        'maintenance_percent': round(operations_health['maintenance_due'] / active_storage_count * 100) if active_storage_count else 0,
        'site_total': world_equipment_count + korea_equipment_count,
    }
    return render(request, 'dashboard.html', context)


@login_required
def global_search(request):
    query = (request.GET.get('q') or '').strip()
    results = {'storages': [], 'switches': [], 'racks': [], 'idcs': [], 'issues': [], 'rmas': []}
    if len(query) >= 2:
        results['storages'] = InstallBase.objects.filter(
            Q(cluster_name__icontains=query) | Q(node_name_1__icontains=query)
            | Q(node_name_2__icontains=query) | Q(serial_number_1__icontains=query)
            | Q(serial_number_2__icontains=query) | Q(customer__name__icontains=query),
            deleted_at__isnull=True,
        ).select_related('customer', 'product')[:20]
        results['switches'] = ClusterSwitch.objects.filter(
            Q(switch_name_1__icontains=query) | Q(switch_name_2__icontains=query)
            | Q(serial_number_1__icontains=query) | Q(serial_number_2__icontains=query)
            | Q(customer__name__icontains=query), deleted_at__isnull=True,
        ).select_related('customer')[:20]
        results['racks'] = Rack.objects.filter(
            Q(name__icontains=query) | Q(space_number__icontains=query)
            | Q(location__icontains=query) | Q(customer__name__icontains=query),
            deleted_at__isnull=True,
        ).select_related('customer', 'idc_location')[:20]
        results['idcs'] = IDCLocation.objects.filter(
            Q(name__icontains=query) | Q(address__icontains=query)
            | Q(customer__name__icontains=query), is_active=True,
        ).select_related('customer')[:20]
        results['issues'] = Issue.objects.filter(
            Q(title__icontains=query) | Q(case_number__icontains=query), deleted_at__isnull=True,
        )[:20]
        results['rmas'] = RMA.objects.filter(
            Q(rma_number__icontains=query) | Q(case_number__case_number__icontains=query), deleted_at__isnull=True,
        )[:20]
    total_results = sum(len(items) for items in results.values())
    return render(request, 'global_search.html', {
        'query': query, 'results': results, 'total_results': total_results,
    })


@user_passes_test(is_admin, login_url='/')
def change_log_list(request):
    query = (request.GET.get('q') or '').strip()
    logs = ChangeLog.objects.select_related('actor')
    if query:
        logs = logs.annotate(actor_name=Concat('actor__last_name', 'actor__first_name')).filter(
            Q(object_label__icontains=query) | Q(model_name__icontains=query)
            | Q(actor__username__icontains=query) | Q(actor_name__icontains=query)
        )
    page = Paginator(logs, 50).get_page(request.GET.get('page'))
    from .change_display import Describer, model_label
    describer = Describer()  # 저장된 JSON(필드명·id·코드)을 한국어 항목명·이름으로 풀어 보여준다
    for log in page:
        log.view = describer.describe(log)
        log.model_ko = model_label(log.model_name)
    return render(request, 'change_log_list.html', {'page': page, 'query': query})


@login_required
def idc_location_list(request):
    from .models import IDCLocation, Customer

    customer_type = (
        request.GET.get('customer_type')
        or request.POST.get('customer_type')
        or 'existing'
    )
    if customer_type not in ('new', 'existing'):
        customer_type = 'existing'
    selected_customer_id = (
        request.GET.get('customer')
        or request.POST.get('customer')
    )
    edit_id = request.GET.get('edit') or request.POST.get('edit_id')

    editing_location = (
        IDCLocation.objects.select_related('customer').filter(pk=edit_id).first()
        if edit_id else None
    )
    active_customer_ids = InstallBase.objects.filter(
        deleted_at__isnull=True
    ).values('customer_id')
    if editing_location:
        customer_type = (
            'existing'
            if InstallBase.objects.filter(
                customer_id=editing_location.customer_id,
                deleted_at__isnull=True,
            ).exists()
            else 'new'
        )
        if not selected_customer_id:
            selected_customer_id = editing_location.customer_id

    customer_filter = (
        Q(pk__in=active_customer_ids)
        if customer_type == 'existing'
        else ~Q(pk__in=active_customer_ids)
    )
    customers = Customer.objects.filter(customer_filter).distinct().order_by('name')
    selected_customer = (
        customers.filter(pk=selected_customer_id).first()
        if selected_customer_id else None
    )

    if editing_location and (
        not selected_customer or editing_location.customer_id != selected_customer.pk
    ):
        editing_location = None
        messages.error(request, '해당 고객사의 IDC가 아닙니다.')

    if request.method == 'POST':
        country = request.POST.get('country', '').strip().upper()
        name = request.POST.get('name', '').strip()
        address = request.POST.get('address', '').strip()
        detail = request.POST.get('detail', '').strip()
        notes = request.POST.get('notes', '').strip()
        edit_id = request.POST.get('edit_id')

        if not selected_customer:
            messages.error(request, '고객사를 선택하세요.')

        elif country not in dict(InstallBase.COUNTRY_CHOICES):
            messages.error(request, '국가를 선택하세요.')

        elif not name:
            messages.error(request, 'IDC명을 입력하세요.')

        else:
            if edit_id:
                location = IDCLocation.objects.filter(
                    pk=edit_id,
                    customer=selected_customer
                ).first()

                if not location:
                    messages.error(request, '수정할 IDC를 찾을 수 없습니다.')
                else:
                    location.name = name
                    location.country = country
                    location.address = address
                    location.detail = detail
                    location.notes = notes

                    try:
                        location.save()
                        messages.success(
                            request, 'IDC 정보를 수정했습니다.'
                        )
                        return redirect(
                            f"{reverse('idc_location_list')}?customer_type={customer_type}&customer={selected_customer.pk}"
                        )
                    except Exception:
                        messages.error(
                            request,
                            '저장하지 못했습니다. IDC명이 중복되는지 확인하세요.'
                        )
                        editing_location = location

            else:
                try:
                    IDCLocation.objects.create(
                        customer=selected_customer,
                        name=name,
                        country=country,
                        address=address,
                        detail=detail,
                        notes=notes,
                    )
                    messages.success(
                        request, 'IDC 설치 위치를 등록했습니다.'
                    )
                    return redirect(
                        f"{reverse('idc_location_list')}?customer_type={customer_type}&customer={selected_customer.pk}"
                    )
                except Exception:
                    messages.error(
                        request,
                        'IDC 등록에 실패했습니다. 같은 고객사에 동일한 IDC명이 있는지 확인하세요.'
                    )

    show_archived = request.GET.get('status') == 'archived'
    locations = IDCLocation.objects.select_related('customer').filter(
        is_active=not show_archived,
    ).annotate(
        device_count=Count('installbase_devices', distinct=True),
        switch_count=Count('cluster_switches', distinct=True),
        rack_count=Count('racks', distinct=True),
    )

    if selected_customer:
        locations = locations.filter(customer=selected_customer)

    return render(request, 'idc_location_list.html', {
        'customers': customers,
        'customer_type': customer_type,
        'selected_customer': selected_customer,
        'locations': locations,
        'editing_location': editing_location,
        'show_archived': show_archived,
        'country_choices': InstallBase.COUNTRY_CHOICES,
    })


@login_required
@require_http_methods(["POST"])
def idc_location_delete(request, pk):
    location = get_object_or_404(IDCLocation.objects.select_related('customer'), pk=pk)
    customer_id = location.customer_id
    location.is_active = False
    location.deleted_at = timezone.now()
    location.save(update_fields=['is_active', 'deleted_at', 'updated_at'])
    messages.success(request, f'“{location.name}” IDC를 보관했습니다. 기존 연결 데이터는 유지됩니다.')

    customer_type = (
        'existing'
        if InstallBase.objects.filter(customer_id=customer_id, deleted_at__isnull=True).exists()
        else 'new'
    )
    return redirect(
        f"{reverse('idc_location_list')}?customer_type={customer_type}&customer={customer_id}"
    )


@login_required
@require_http_methods(['POST'])
def idc_location_restore(request, pk):
    location = get_object_or_404(IDCLocation, pk=pk, is_active=False)
    location.is_active = True
    location.deleted_at = None
    location.save(update_fields=['is_active', 'deleted_at', 'updated_at'])
    messages.success(request, f'“{location.name}” IDC를 복구했습니다.')
    return redirect(f"{reverse('idc_location_list')}?status=archived")


def sync_cluster_ontap_version(installbase):
    """ONTAP은 클러스터 단위로 올리므로 같은 고객사·클러스터의 다른 HA도 같은 버전으로 맞춘다.
    변경 이력이 남도록 update() 대신 한 대씩 save()한다. 바꾼 대수를 돌려준다."""
    name = (installbase.cluster_name or '').strip()
    if not name:
        return 0
    others = InstallBase.objects.filter(customer_id=installbase.customer_id, cluster_name=installbase.cluster_name,
                                        deleted_at__isnull=True).exclude(pk=installbase.pk).exclude(ontap_version=installbase.ontap_version)
    count = 0
    for other in others:
        other.ontap_version = installbase.ontap_version
        other.save(update_fields=['ontap_version', 'updated_at'])
        count += 1
    return count


def rename_cluster(customer_id, old_name, new_name, exclude_pk=None):
    """클러스터명은 클러스터 단위라 같은 클러스터의 HA를 모두 바꾼다. 나중에 복구해도 클러스터에서 떨어지지 않도록 삭제된 HA도 포함한다."""
    count = 0
    for other in InstallBase.objects.filter(customer_id=customer_id, cluster_name=old_name).exclude(pk=exclude_pk):
        other.cluster_name = new_name
        other.save(update_fields=['cluster_name', 'updated_at'])
        count += 1
    return count


@login_required
@require_http_methods(['POST'])
def installbase_move_cluster(request, pk):
    """HA 쌍 하나를 다른 클러스터로 옮긴다. 클러스터 공통 항목은 대상 클러스터 값을 따른다."""
    ib = get_object_or_404(InstallBase.objects.select_related('product'), pk=pk, deleted_at__isnull=True)
    target = join_cluster_source(request.POST.get('target'))
    back = redirect('installbase_update', pk=pk)
    if not target or (target.customer_id, target.cluster_name) == (ib.customer_id, ib.cluster_name):
        messages.error(request, '옮길 클러스터를 선택하세요.')
        return back
    used = set()
    for other in cluster_pairs(target):
        used.update(n for n in (other.node_number_1, other.node_number_2) if n)
    clash = sorted(used & {n for n in (ib.node_number_1, ib.node_number_2) if n})
    if clash:
        messages.error(request, f'{target.cluster_name}에서 이미 쓰는 노드 번호({", ".join(map(str, clash))})입니다. 노드 번호를 먼저 바꾼 뒤 옮기세요.')
        return back
    placed = ib.rack_placements.exists() or ib.shelves.filter(rack_placements__isnull=False).exists()
    if placed and (target.customer_id, target.idc_location_id) != (ib.customer_id, ib.idc_location_id):
        messages.error(request, 'Rack에 배치된 장비는 고객사나 IDC가 다른 클러스터로 옮길 수 없습니다. Rack 배치를 먼저 정리하세요.')
        return back
    with transaction.atomic():
        if ib.product.lineup == 'AFX' and ib.shelves.exists():
            # AFX Shelf는 원래 클러스터 소속이라 남는 HA 쌍에 넘긴다
            heir = cluster_pairs(ib).filter(product__lineup='AFX').exclude(pk=ib.pk).order_by('pk').first()
            target_owner = afx_shelf_owner(target)
            if heir:
                ib.shelves.update(install_base=heir)
                ib.storage_network_connections.exclude(shelf_id='').update(install_base=heir)
            elif target_owner and target_owner.shelves.exists():
                messages.error(request, '원래 클러스터의 Shelf를 가진 마지막 HA 쌍이라 Shelf가 있는 AFX 클러스터로 옮길 수 없습니다.')
                return back
        if ib.cluster_switch_id != target.cluster_switch_id:
            ib.cluster_port_connections.all().delete()
        if ib.fabric_pool_switch_id != target.fabric_pool_switch_id:
            ib.fabric_pool_port_connections.all().delete()
        if ib.storage_switch_id != target.storage_switch_id:
            ib.storage_network_connections.all().delete()
        old_name = ib.cluster_name
        for field in CLUSTER_SHARED_FIELDS + ('is_switch_connected', 'is_fabric_pool_connected', 'storage_switch', 'is_storage_switch_connected'):
            setattr(ib, field, getattr(target, field))
        if target.idc_location_id:
            ib.location = target.location
        ib.save()
    messages.success(request, f'{old_name}에서 {target.customer.name} · {target.cluster_name}(으)로 옮겼습니다. 유지보수와 서비스 레벨은 그대로입니다.')
    return redirect('installbase_detail', pk=pk)


class InstallBaseUpdateView(UpdateView):
    model = InstallBase
    form_class = InstallBaseForm
    template_name = 'installbase_update.html'

    def get_context_data(self, **kwargs):
        """템플릿에서 이미 선택된 엔지니어를 구분할 수 있도록 ID 리스트 전달"""
        context = super().get_context_data(**kwargs)

        context.update(shelf_editor_context(self.object))
        context.update(cluster_connection_editor_context(self.object))
        owner = afx_shelf_owner(self.object)
        context['shelf_owner'] = owner if owner and owner.pk != self.object.pk else None
        context['cluster_pair_total'] = cluster_pairs(self.object).count()
        context['move_choices'] = [c for c in join_cluster_choices() if not (c['customer'] == self.object.customer.name and c['name'] == self.object.cluster_name)]

        return context

    def form_valid(self, form):
        old_customer, old_name = form.initial.get('customer'), form.initial.get('cluster_name') or ''
        new_name = form.cleaned_data.get('cluster_name') or ''
        new_customer = getattr(form.cleaned_data.get('customer'), 'pk', None)
        if new_name != old_name and new_customer != old_customer and InstallBase.objects.filter(
            customer_id=old_customer, cluster_name=old_name, deleted_at__isnull=True).exclude(pk=self.object.pk).exists():
            form.add_error('cluster_name', '고객사와 클러스터명을 한 번에 바꿀 수 없습니다. 클러스터명을 먼저 바꾸거나 "다른 클러스터로 이동"을 쓰세요.')
            return self.form_invalid(form)
        if new_name != old_name and InstallBase.objects.filter(
            customer=form.cleaned_data.get('customer'), cluster_name=new_name, deleted_at__isnull=True,
        ).exclude(customer_id=old_customer, cluster_name=old_name).exists():
            form.add_error('cluster_name', '같은 고객사에 이미 있는 클러스터 이름입니다. 이 HA 쌍만 옮기려면 아래 "다른 클러스터로 이동"을 쓰세요.')
            return self.form_invalid(form)
        with transaction.atomic():
            response = super().form_valid(form)
            if new_name != old_name:
                renamed = rename_cluster(old_customer, old_name, new_name, exclude_pk=self.object.pk)
                if renamed:
                    messages.info(self.request, f'같은 클러스터의 다른 HA {renamed}대도 클러스터명을 {new_name}(으)로 바꿨습니다.')
            owner = afx_shelf_owner(self.object)
            if not owner or owner.pk == self.object.pk:
                form.save_shelves(self.object)
            form.save_internal_disks(self.object)
            form.save_cluster_connections(self.object)
            form.save_fabric_pool_connections(self.object)
            form.save_storage_network_connections(self.object)
            if 'ontap_version' in form.changed_data:
                synced = sync_cluster_ontap_version(self.object)
                if synced:
                    messages.info(self.request, f'같은 클러스터의 다른 HA {synced}대도 ONTAP 버전을 {self.object.ontap_version}(으)로 바꿨습니다.')
        return response
    
    def get_success_url(self):
        """수정 완료 후 상세 페이지로 이동"""
        return reverse_lazy('installbase_detail', kwargs={'pk': self.object.pk})


@login_required
def installbase_delete(request, pk):
    """장비 삭제 처리 (soft delete)"""
    installbase = get_object_or_404(InstallBase, pk=pk)
    
    if request.method == "POST":
        # soft delete: deleted_at 필드에 현재 시간을 설정
        with transaction.atomic():
            installbase.deleted_at = timezone.now()
            installbase.save()
            heir = afx_shelf_owner(installbase)
            if heir and installbase.shelves.exists():
                # AFX Shelf는 클러스터 소속이라 HA 쌍을 지워도 남은 HA 쌍으로 옮긴다
                installbase.shelves.update(install_base=heir)
                installbase.storage_network_connections.exclude(shelf_id='').update(install_base=heir)
        return redirect('installbase_list')
    
    # GET 요청의 경우 상세 페이지로 리다이렉트
    return redirect('installbase_detail', pk=pk)


@login_required
def installbase_restore(request, pk):
    """장비 삭제 취소 처리 (복구)"""
    installbase = get_object_or_404(InstallBase, pk=pk)
    
    if request.method == "POST":
        # 삭제 취소: deleted_at 필드를 None으로 설정
        installbase.deleted_at = None
        installbase.save()
        return redirect('installbase_detail', pk=pk)
    
    # GET 요청의 경우 상세 페이지로 리다이렉트
    return redirect('installbase_detail', pk=pk)


@login_required
def installbase_deleted_list(request):
    """삭제된 장비 목록 조회"""
    query = request.GET.get('q', '')
    # 삭제된 장비만 필터링
    base_queryset = InstallBase.objects.filter(deleted_at__isnull=False).select_related('customer', 'product')

    if query:
        object_list = base_queryset.filter(
            Q(customer__name__icontains=query) |
            Q(cluster_name__icontains=query) |
            Q(serial_number_1__icontains=query)
        ).order_by('-deleted_at')
    else:
        object_list = base_queryset.order_by('-deleted_at')

    return render(request, 'installbase_deleted_list.html', {
        'installbases': object_list,
        'query': query
    })

# 휴지통에서 완전 삭제: 종류별 (모델, 돌아갈 목록, 막는 연결 이름, 막는 연결 개수)
PURGE_KINDS = {
    'installbase': (InstallBase, 'installbase_deleted_list', '이슈', lambda o: o.issues.count() + o.node_issues.count()),
    'clusterswitch': (ClusterSwitch, 'clusterswitch_deleted_list', '', lambda o: 0),
    'issue': (Issue, 'issue_deleted_list', 'RMA', lambda o: o.rmas.count()),
    'rma': (RMA, 'rma_deleted_list', '', lambda o: 0),
}


@login_required
@require_http_methods(['POST'])
def deleted_purge(request, kind, pk):
    """삭제된 항목을 DB에서 지운다. 관리자만, 이미 삭제 처리된 것만."""
    if kind not in PURGE_KINDS:
        raise Http404
    model, list_url, blocker, blocker_count = PURGE_KINDS[kind]
    if not is_admin(request.user):
        raise PermissionDenied
    obj = get_object_or_404(model, pk=pk, deleted_at__isnull=False)
    # 연결된 이슈·RMA는 CASCADE로 함께 사라지므로, 남아 있으면 먼저 따로 지우게 한다
    linked = blocker_count(obj)
    if linked:
        messages.error(request, f'연결된 {blocker} {linked}건이 있어 완전 삭제할 수 없습니다. {blocker}를 먼저 삭제·완전 삭제해 주세요.')
        return redirect(list_url)
    label = str(obj)
    try:
        obj.delete()
    except ProtectedError:
        messages.error(request, f'{label}: Rack 구성도에 배치되어 있어 완전 삭제할 수 없습니다. Rack에서 먼저 빼 주세요.')
        return redirect(list_url)
    messages.success(request, f'{label}을(를) 완전 삭제했습니다.')
    return redirect(list_url)


# ClusterSwitch 관련 뷰
@login_required
def clusterswitch_list(request):
    """클러스터 스위치 목록"""
    query = request.GET.get('q', '')
    base_queryset = ClusterSwitch.objects.filter(deleted_at__isnull=True).select_related(
        'switch_model_1', 'switch_model_2'
    ).prefetch_related(Prefetch('rack_placements', queryset=RackPlacement.objects.select_related('rack')))
    
    # 필터 처리
    filter_0_text = request.GET.get('filter_0_text', '')
    filter_0_op = request.GET.get('filter_0_op', 'contains')
    filter_1_text = request.GET.get('filter_1_text', '')
    filter_1_op = request.GET.get('filter_1_op', 'contains')
    filter_2_text = request.GET.get('filter_2_text', '')
    filter_2_op = request.GET.get('filter_2_op', 'contains')
    
    if filter_0_text:  # Switch #1 필터
        if filter_0_op == 'contains':
            base_queryset = base_queryset.filter(switch_name_1__icontains=filter_0_text)
        elif filter_0_op == 'not_contains':
            base_queryset = base_queryset.exclude(switch_name_1__icontains=filter_0_text)
        elif filter_0_op == 'equals':
            base_queryset = base_queryset.filter(switch_name_1=filter_0_text)
        elif filter_0_op == 'not_equals':
            base_queryset = base_queryset.exclude(switch_name_1=filter_0_text)
        elif filter_0_op == 'starts':
            base_queryset = base_queryset.filter(switch_name_1__istartswith=filter_0_text)
        elif filter_0_op == 'ends':
            base_queryset = base_queryset.filter(switch_name_1__iendswith=filter_0_text)
    
    if filter_1_text:  # Switch #2 필터
        if filter_1_op == 'contains':
            base_queryset = base_queryset.filter(switch_name_2__icontains=filter_1_text)
        elif filter_1_op == 'not_contains':
            base_queryset = base_queryset.exclude(switch_name_2__icontains=filter_1_text)
        elif filter_1_op == 'equals':
            base_queryset = base_queryset.filter(switch_name_2=filter_1_text)
        elif filter_1_op == 'not_equals':
            base_queryset = base_queryset.exclude(switch_name_2=filter_1_text)
        elif filter_1_op == 'starts':
            base_queryset = base_queryset.filter(switch_name_2__istartswith=filter_1_text)
        elif filter_1_op == 'ends':
            base_queryset = base_queryset.filter(switch_name_2__iendswith=filter_1_text)
    
    if filter_2_text:  # Switch Type 필터
        if filter_2_op == 'contains':
            base_queryset = base_queryset.filter(switch_type__icontains=filter_2_text)
        elif filter_2_op == 'not_contains':
            base_queryset = base_queryset.exclude(switch_type__icontains=filter_2_text)
        elif filter_2_op == 'equals':
            base_queryset = base_queryset.filter(switch_type=filter_2_text)
        elif filter_2_op == 'not_equals':
            base_queryset = base_queryset.exclude(switch_type=filter_2_text)
        elif filter_2_op == 'starts':
            base_queryset = base_queryset.filter(switch_type__istartswith=filter_2_text)
        elif filter_2_op == 'ends':
            base_queryset = base_queryset.filter(switch_type__iendswith=filter_2_text)
    
    # 전역 검색
    if query:
        switches = base_queryset.filter(
            Q(switch_name_1__icontains=query) |
            Q(switch_name_2__icontains=query) |
            Q(switch_version_1__icontains=query) |
            Q(switch_version_2__icontains=query) |
            Q(serial_number_1__icontains=query) |
            Q(serial_number_2__icontains=query) |
            Q(switch_model_1__model_name__icontains=query) |
            Q(switch_model_2__model_name__icontains=query)
        )
    else:
        switches = base_queryset
    
    # 정렬 처리
    sort_col = request.GET.get('sort_col')
    sort_order = request.GET.get('sort_order', 'asc')
    
    if sort_col:
        try:
            sort_col = int(sort_col)
            if sort_col == 0:  # Switch #1
                switches = switches.order_by(f"{'-' if sort_order == 'desc' else ''}switch_name_1")
            elif sort_col == 1:  # Switch #2
                switches = switches.order_by(f"{'-' if sort_order == 'desc' else ''}switch_name_2")
            elif sort_col == 2:  # Switch Type
                switches = switches.order_by(f"{'-' if sort_order == 'desc' else ''}switch_type")
            elif sort_col == 3:  # Contract End Date
                switches = switches.order_by(f"{'-' if sort_order == 'desc' else ''}contract_end_date")
            else:
                switches = switches.order_by('-created_at')
        except (ValueError, TypeError):
            switches = switches.order_by('-created_at')
    else:
        switches = switches.order_by('-created_at')
    
    # 각 스위치에 연결된 스토리지 수 계산
    switches = switches.annotate(
        connected_storage_count=Count(
            'cluster_storages',
            filter=Q(cluster_storages__is_switch_connected=True, cluster_storages__deleted_at__isnull=True),
            distinct=True
        ) + Count(
            'fabric_pool_storages',
            filter=Q(fabric_pool_storages__is_fabric_pool_connected=True, fabric_pool_storages__deleted_at__isnull=True),
            distinct=True
        ) + Count(
            'storage_network_storages',
            filter=Q(storage_network_storages__is_storage_switch_connected=True, storage_network_storages__deleted_at__isnull=True),
            distinct=True
        )
    )
    
    # 페이지네이션
    paginator = Paginator(switches, 10)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)
    
    return render(request, 'clusterswitch_list.html', {
        'switches': page_obj,
        'page_obj': page_obj,
        'is_paginated': page_obj.has_other_pages(),
        'query': query,
        'sort_col': sort_col,
        'sort_order': sort_order,
        'filter_0_text': filter_0_text,
        'filter_0_op': filter_0_op,
        'filter_1_text': filter_1_text,
        'filter_1_op': filter_1_op,
        'filter_2_text': filter_2_text,
        'filter_2_op': filter_2_op,
    })

@login_required
def clusterswitch_storages(request, pk):
    """스위치에 연결된 스토리지 목록 조회 (AJAX)"""
    try:
        switch = get_object_or_404(ClusterSwitch, pk=pk)
        
        # Cluster Switch로 연결된 스토리지 (is_switch_connected=True이고 cluster_switch가 해당 스위치인 경우)
        attached = (
            {'storage_switch': switch, 'is_storage_switch_connected': True} if switch.switch_type == 'storage'
            else {'cluster_switch': switch, 'is_switch_connected': True}
        )
        cluster_storages = InstallBase.objects.filter(**attached, deleted_at__isnull=True).select_related('customer', 'product').values(
            'id', 'cluster_name', 'customer__name', 'product__model_name',
            'serial_number_1', 'serial_number_2', 'node_name_1', 'node_name_2'
        )
        
        # Fabric Pool Switch로 연결된 스토리지 (is_fabric_pool_connected=True이고 fabric_pool_switch가 해당 스위치인 경우)
        fabric_pool_storages = InstallBase.objects.filter(
            fabric_pool_switch=switch,
            is_fabric_pool_connected=True,
            deleted_at__isnull=True
        ).select_related('customer', 'product').values(
            'id', 'cluster_name', 'customer__name', 'product__model_name',
            'serial_number_1', 'serial_number_2', 'node_name_1', 'node_name_2'
        )
        
        # 데이터 포맷팅
        cluster_data = []
        for storage in cluster_storages:
            node_names = []
            if storage.get('node_name_1'):
                node_names.append(storage['node_name_1'])
            if storage.get('node_name_2'):
                node_names.append(storage['node_name_2'])
            node_name_display = ' / '.join(node_names) if node_names else '-'
            
            cluster_data.append({
                'id': storage['id'],
                'cluster_name': storage.get('cluster_name', '-'),
                'customer': storage.get('customer__name', '-'),
                'product': storage.get('product__model_name', '-'),
                'serial_number_1': storage.get('serial_number_1', '-'),
                'serial_number_2': storage.get('serial_number_2', ''),
                'node_name': node_name_display,
            })
        
        fabric_pool_data = []
        for storage in fabric_pool_storages:
            node_names = []
            if storage.get('node_name_1'):
                node_names.append(storage['node_name_1'])
            if storage.get('node_name_2'):
                node_names.append(storage['node_name_2'])
            node_name_display = ' / '.join(node_names) if node_names else '-'
            
            fabric_pool_data.append({
                'id': storage['id'],
                'cluster_name': storage.get('cluster_name', '-'),
                'customer': storage.get('customer__name', '-'),
                'product': storage.get('product__model_name', '-'),
                'serial_number_1': storage.get('serial_number_1', '-'),
                'serial_number_2': storage.get('serial_number_2', ''),
                'node_name': node_name_display,
            })
        
        return JsonResponse({
            'cluster_storages': cluster_data,
            'fabric_pool_storages': fabric_pool_data,
        })
    except Exception as e:
        import traceback
        error_detail = traceback.format_exc()
        return JsonResponse({
            'error': str(e),
            'detail': error_detail
        }, status=500)


def storage_switch_context(switch):
    """스토리지 스위치(컨트롤러 ↔ Shelf) 연결 화면: 장비별 포트 표와 스위치 포트 점유도."""
    storages = list(InstallBase.objects.filter(
        storage_switch=switch, is_storage_switch_connected=True, deleted_at__isnull=True
    ).select_related('customer', 'product').prefetch_related('storage_network_connections', 'shelves__product')
        .order_by('cluster_name', 'pk'))
    port_count = switch_port_count(switch)
    isl_ports = set(switch_isl_ports(switch))
    owners = {'1': {}, '2': {}}
    groups, issues = [], []
    for member in ('1', '2'):
        if not getattr(switch, f'switch_model_{member}_id'):
            issues.append({'level': 'error', 'message': f'Switch #{member} 모델이 등록되지 않았습니다.'})
    # AFX처럼 노드마다 장비가 따로 등록돼도 같은 클러스터는 한 묶음(같은 색)으로 보여준다
    by_cluster = {}
    for storage in storages:
        by_cluster.setdefault((storage.cluster_name or '').strip() or f'Cluster {storage.pk}', []).append(storage)
    for index, (cluster_name, members) in enumerate(by_cluster.items()):
        color = PORT_COLORS[index % len(PORT_COLORS)]
        rows, shelf_count, node_total = [], 0, 0
        for storage in members:
            shelf_models = {shelf.shelf_id: shelf.product.model_name for shelf in storage.shelves.all()}
            shelf_count += len(shelf_models)
            single = storage.product.controller_node_count == 1 or not (storage.node_name_2 or storage.serial_number_2)
            node_names = {1: storage.node_name_1 or 'Node 1'} if single else {1: storage.node_name_1 or 'Node 1', 2: storage.node_name_2 or 'Node 2'}
            node_total += len(node_names)
            own = []
            for row in storage.storage_network_connections.all():
                device = (f'Shelf {row.shelf_id}' + (f' · {shelf_models[row.shelf_id]}' if row.shelf_id in shelf_models else ' · 삭제된 Shelf')
                          if row.shelf_id else node_names.get(row.node_index, f'Node {row.node_index}'))
                # 포트 칸에 들어갈 짧은 이름: Shelf는 "S10·A"(Shelf ID·모듈), 노드는 이름 끝부분
                short = f"S{row.shelf_id}·{row.port.split('-')[0]}" if row.shelf_id and '-' in row.port else (
                    f'S{row.shelf_id}' if row.shelf_id else summarize_node_name(device))
                own.append({'device': device, 'name': device.split(' · ')[0], 'model': device.split(' · ')[1] if ' · ' in device else '',
                            'module': row.port.split('-')[0] if row.shelf_id and '-' in row.port else '',
                            'is_shelf': bool(row.shelf_id), 'port': row.port, 'shelf_key': (storage.pk, row.shelf_id),
                            'member': row.switch_member, 'switch_port': row.switch_port, 'storage': storage})
                owners[row.switch_member][row.switch_port] = {'color': color, 'title': f'{cluster_name} · {device} {row.port}', 'short': short}
                if row.switch_port > port_count or row.switch_port in isl_ports:
                    issues.append({'level': 'error', 'message': f'{cluster_name} {device}: {row.switch_port}번은 쓸 수 없는 포트입니다.'})
                if row.shelf_id and row.shelf_id not in shelf_models:
                    issues.append({'level': 'warning', 'message': f'{cluster_name}: Shelf {row.shelf_id} 연결이 남아 있지만 Shelf 구성에는 없습니다.'})
            if not own:
                issues.append({'level': 'warning', 'message': f'{cluster_name} {node_names[1]}: 스토리지 스위치 포트가 입력되지 않았습니다.'})
            for label in node_names.values():
                used = {r['member'] for r in own if not r['is_shelf'] and r['device'] == label}
                if len(used) == 1:
                    issues.append({'level': 'warning', 'message': f'{cluster_name} {label}: 연결이 한 스위치에만 있습니다.'})
            rows += own
        rows.sort(key=lambda r: (r['is_shelf'], r['device'], r['module'], r['member'], r['port']))
        first = members[0]
        groups.append({'name': cluster_name, 'storage': first, 'color': color, 'rows': rows,
                       'node_count': node_total, 'shelf_count': shelf_count,
                       'linked_shelves': len({r['shelf_key'] for r in rows if r['is_shelf']})})
    panels = [{
        'member': member,
        'name': getattr(switch, f'switch_name_{member}') or f'Switch #{member}',
        'model': getattr(switch, f'switch_model_{member}'),
        'used': len(owners[member]),
        'ports': [{'number': n, 'isl': n in isl_ports, 'owner': owners[member].get(n)} for n in range(1, port_count + 1)],
    } for member in ('1', '2')]
    issues += aiq_switch_mismatches(switch)
    return {
        'switch': switch, 'is_storage': True, 'storage_groups': groups, 'storage_panels': panels,
        'port_count': port_count, 'isl_ports': sorted(isl_ports), 'health_issues': issues,
        'health_error_count': sum(i['level'] == 'error' for i in issues),
        'health_warning_count': sum(i['level'] == 'warning' for i in issues),
    }


@login_required
def clusterswitch_connections(request, pk):
    """Visual topology and physical port map for a switch pair."""
    switch = get_object_or_404(
        ClusterSwitch.objects.select_related(
            'customer', 'idc_location', 'switch_model_1', 'switch_model_2'
        ), pk=pk, deleted_at__isnull=True
    )
    if switch.switch_type == 'storage':
        return render(request, 'clusterswitch_connections.html', storage_switch_context(switch))
    is_fabric_pool = switch.switch_type == 'fabric_pool'
    if is_fabric_pool:
        storages = list(InstallBase.objects.filter(
            fabric_pool_switch=switch, is_fabric_pool_connected=True, deleted_at__isnull=True
        ).select_related('customer', 'product').prefetch_related('fabric_pool_port_connections').order_by('cluster_name', 'pk'))
        connection_accessor = 'fabric_pool_port_connections'
    else:
        storages = list(InstallBase.objects.filter(
            cluster_switch=switch, is_switch_connected=True, deleted_at__isnull=True
        ).select_related('customer', 'product').prefetch_related('cluster_port_connections').order_by('cluster_name', 'pk'))
        connection_accessor = 'cluster_port_connections'

    port_count = switch_port_count(switch)
    isl_ports = set(switch_isl_ports(switch))
    connection_lookup = {'1': {}, '2': {}}
    topology_rows = []
    topology_nodes = []
    cluster_meta = {}
    for storage in storages:
        cluster_name = storage.cluster_name or f'Cluster {storage.pk}'
        if cluster_name not in cluster_meta:
            cluster_index = len(cluster_meta)
            cluster_meta[cluster_name] = {
                'key': f'cluster-{cluster_index + 1}',
                'color': PORT_COLORS[cluster_index % len(PORT_COLORS)],
            }
        cluster = cluster_meta[cluster_name]
        color = cluster['color']
        storage.topology_color = color
        storage.topology_cluster_key = cluster['key']
        storage.topology_nodes = [
            {'index': 1, 'name': storage.node_name_1 or 'Node 1', 'serial': storage.serial_number_1},
        ]
        if storage.node_name_2 or storage.serial_number_2:
            storage.topology_nodes.append({
                'index': 2, 'name': storage.node_name_2 or 'Node 2', 'serial': storage.serial_number_2 or '-',
            })
        storage.topology_connections = list(getattr(storage, connection_accessor).all())
        for connection_index, connection in enumerate(storage.topology_connections):
            node_name = storage.node_name_1 if connection.node_index == 1 else storage.node_name_2
            node_name = node_name or f'Node {connection.node_index}'
            connection.diagram_id = f'c-{storage.pk}-{connection_index}'
            connection.node_name = node_name
            connection.color = color
            summarized_name = summarize_node_name(node_name)
            connection_lookup[connection.switch_member][connection.switch_port] = {
                'storage_id': storage.pk,
                'cluster_name': cluster_name,
                'cluster_key': cluster['key'],
                'name': node_name,
                'short_name': summarized_name,
                'port': connection.controller_port,
                'color': color,
                'diagram_id': connection.diagram_id,
            }
            topology_rows.append(connection)
        for node in storage.topology_nodes:
            node['connections'] = [
                connection for connection in storage.topology_connections
                if connection.node_index == node['index']
            ]
            node['color'] = color
            node['storage'] = storage
            topology_nodes.append(node)

    configuration = configuration_meta(switch.configuration_type) if not is_fabric_pool else {}
    port_image_name = configuration.get('image')
    port_image_url = (
        f"{settings.MEDIA_URL.rstrip('/')}/switch_port_images/{quote(port_image_name)}"
        if port_image_name else ''
    )
    port_panels = []
    for member in ('1', '2'):
        ports = []
        for number in range(1, port_count + 1):
            connected = connection_lookup[member].get(number)
            zone = port_zone(switch, number)
            is_isl = number in isl_ports
            bank_port = number if number <= 32 else number - 32
            ports.append({
                'number': number,
                'overlay_col': (bank_port + 1) // 2,
                'overlay_row': 1 if bank_port % 2 else 2,
                'connected': connected,
                'is_isl': is_isl,
                'label': connected['short_name'] if connected else ('ISL' if is_isl else ''),
                'color': connected['color'] if connected else ('#16a34a' if is_isl else PORT_COLORS[(max(zone, 1) - 1) % len(PORT_COLORS)]),
            })
        model = getattr(switch, f'switch_model_{member}')
        port_panels.append({
            'member': member,
            'name': getattr(switch, f'switch_name_{member}') or f'Switch #{member}',
            'peer_name': (
                getattr(switch, 'switch_name_2') or 'Switch #2'
                if member == '1'
                else getattr(switch, 'switch_name_1') or 'Switch #1'
            ),
            'model': model,
            'connections': sorted(
                [row for row in topology_rows if row.switch_member == member],
                key=lambda row: row.switch_port,
            ),
            'ports': ports,
            'top_ports': ports[:32],
            'bottom_ports': ports[32:],
            'platform': configuration.get('platform', ''),
            'image_url': port_image_url,
        })

    diagram_storages = sorted(
        [storage for storage in storages if storage.topology_connections],
        key=lambda storage: min(
            (connection.switch_port for connection in storage.topology_connections), default=999
        ),
    )
    cluster_groups = {}
    for storage in diagram_storages:
        cluster_name = storage.cluster_name or f'Cluster {storage.pk}'
        cluster_groups.setdefault(cluster_name, []).append(storage)
    topology_clusters = [
        {
            'name': cluster_name,
            'key': cluster_meta[cluster_name]['key'],
            'color': cluster_meta[cluster_name]['color'],
            'storages': cluster_storages,
        }
        for cluster_name, cluster_storages in cluster_groups.items()
    ]
    unconfigured_storages = [storage for storage in storages if not storage.topology_connections]
    health_issues = switch_connection_health(switch, storages, connection_accessor) + aiq_switch_mismatches(switch)

    return render(request, 'clusterswitch_connections.html', {
        'switch': switch,
        'storages': storages,
        'fabric_pool_storages': [],
        'is_fabric_pool': is_fabric_pool,
        'connection_usage': 'FabricPool' if is_fabric_pool else 'Cluster',
        'port_panels': port_panels,
        'topology_rows': topology_rows,
        'topology_nodes': topology_nodes,
        'diagram_storages': diagram_storages,
        'topology_clusters': topology_clusters,
        'unconfigured_storages': unconfigured_storages,
        'isl_ports': sorted(isl_ports),
        'port_count': port_count,
        'health_issues': health_issues,
        'health_error_count': sum(issue['level'] == 'error' for issue in health_issues),
        'health_warning_count': sum(issue['level'] == 'warning' for issue in health_issues),
    })

@login_required
def clusterswitch_deleted_list(request):
    """삭제된 스위치 목록 조회"""
    query = request.GET.get('q', '')
    # 삭제된 스위치만 필터링
    base_queryset = ClusterSwitch.objects.filter(deleted_at__isnull=False)
    
    if query:
        switches = base_queryset.filter(
            Q(switch_name_1__icontains=query) |
            Q(switch_name_2__icontains=query) |
            Q(serial_number_1__icontains=query) |
            Q(serial_number_2__icontains=query) |
            Q(switch_model_1__model_name__icontains=query) |
            Q(switch_model_2__model_name__icontains=query)
        ).order_by('-deleted_at')
    else:
        switches = base_queryset.order_by('-deleted_at')
    
    return render(request, 'clusterswitch_deleted_list.html', {
        'switches': switches,
        'query': query
    })

@login_required
def clusterswitch_restore(request, pk):
    """스위치 삭제 취소 처리 (복구)"""
    switch = get_object_or_404(ClusterSwitch, pk=pk)
    
    if request.method == "POST":
        # 삭제 취소: deleted_at 필드를 None으로 설정
        switch.deleted_at = None
        switch.save()
        return redirect('clusterswitch_list')
    
    # GET 요청의 경우 리스트 페이지로 리다이렉트
    return redirect('clusterswitch_list')

@login_required
def clusterswitch_create(request):
    """클러스터 스위치 신규 등록"""
    if request.method == "POST":
        form = ClusterSwitchForm(request.POST)
        if form.is_valid():
            form.save()
            return redirect('clusterswitch_list')
    else:
        form = ClusterSwitchForm()
    
    return render(request, 'clusterswitch_form.html', {
        'form': form,
        'title': '신규 클러스터 스위치 등록'
    })

@login_required
def clusterswitch_update(request, pk):
    """클러스터 스위치 수정"""
    switch = get_object_or_404(ClusterSwitch.objects.select_related('switch_model_1', 'switch_model_2').prefetch_related(
        Prefetch('rack_placements', queryset=RackPlacement.objects.select_related('rack'))), pk=pk)
    
    if request.method == "POST":
        form = ClusterSwitchForm(request.POST, instance=switch)
        if form.is_valid():
            form.save()
            return redirect('clusterswitch_list')
    else:
        form = ClusterSwitchForm(instance=switch)
    
    return render(request, 'clusterswitch_update.html', {
        'form': form,
        'switch': switch,
        'title': '클러스터 스위치 수정'
    })

@login_required
def clusterswitch_delete(request, pk):
    """클러스터 스위치 삭제 (soft delete)"""
    switch = get_object_or_404(ClusterSwitch, pk=pk)
    if request.method == "POST":
        switch.deleted_at = timezone.now()
        switch.save()
    return redirect('clusterswitch_list')

# SwitchModel 관련 AJAX 뷰
@login_required
def add_switch_model_ajax(request):
    """스위치 모델 AJAX 추가"""
    if request.method == "POST":
        try:
            model_name = (request.POST.get('model_name') or '').strip()
            front_image = request.FILES.get('front_image')
            back_image = request.FILES.get('back_image')
            try:
                unit_height = int(request.POST.get('unit_height') or 1)
                port_count = int(request.POST.get('port_count') or 36)
            except (TypeError, ValueError):
                return JsonResponse({'error': '장비 Unit과 포트 수를 숫자로 입력하세요.'}, status=400)
            try:
                isl_ports = [int(value.strip()) for value in (request.POST.get('isl_ports') or '').split(',') if value.strip()]
            except ValueError:
                return JsonResponse({'error': 'ISL 포트를 숫자로 입력하세요.'}, status=400)
            if not 1 <= unit_height <= 100 or not 1 <= port_count <= 256:
                return JsonResponse({'error': '장비 Unit은 1~100, 포트 수는 1~256 사이여야 합니다.'}, status=400)
            if model_name:
                switch_model = SwitchModel(
                    model_name=model_name,
                    unit_height=unit_height,
                    port_count=port_count,
                    isl_ports=isl_ports,
                    supports_cluster=request.POST.get('supports_cluster', '1') == '1',
                    supports_fabric_pool=request.POST.get('supports_fabric_pool', '1') == '1',
                    supports_storage=request.POST.get('supports_storage', '0') == '1',
                    rack_mount_mode=request.POST.get('rack_mount_mode', 'individual'),
                    front_image=front_image,
                    back_image=back_image
                )
                switch_model.full_clean()
                switch_model.save()
                return JsonResponse({'id': switch_model.id, 'name': switch_model.model_name,
                                     'rack_mount_mode': switch_model.rack_mount_mode, 'unit_height': switch_model.unit_height,
                                     'port_count': switch_model.port_count, 'isl_ports': switch_model.isl_ports})
        except ValidationError as e:
            return JsonResponse({'error': '; '.join(e.messages)}, status=400)
        except Exception as e:
            return JsonResponse({'error': str(e)}, status=500)
    return JsonResponse({'error': 'Invalid request'}, status=400)

# Issue 관련 뷰
@login_required
def issue_list(request):
    """이슈 목록"""
    query = request.GET.get('q', '')
    base_queryset = Issue.objects.filter(deleted_at__isnull=True).select_related(
        'target_cluster', 'target_cluster__customer', 'target_node', 'target_node__customer', 'assigned_engineer'
    ).prefetch_related('rmas')
    issue_total = base_queryset.count()
    issue_open = base_queryset.filter(status__in=['진행중']).count()
    
    # 필터 처리
    filter_0_text = request.GET.get('filter_0_text', '')
    filter_0_op = request.GET.get('filter_0_op', 'contains')
    filter_1_text = request.GET.get('filter_1_text', '')
    filter_1_op = request.GET.get('filter_1_op', 'contains')
    filter_2_text = request.GET.get('filter_2_text', '')
    filter_2_op = request.GET.get('filter_2_op', 'contains')
    filter_3_text = request.GET.get('filter_3_text', '')
    filter_3_op = request.GET.get('filter_3_op', 'contains')
    
    if filter_0_text:  # 고객사 필터
        if filter_0_op == 'contains':
            base_queryset = base_queryset.filter(target_cluster__customer__name__icontains=filter_0_text)
        elif filter_0_op == 'not_contains':
            base_queryset = base_queryset.exclude(target_cluster__customer__name__icontains=filter_0_text)
        elif filter_0_op == 'equals':
            base_queryset = base_queryset.filter(target_cluster__customer__name=filter_0_text)
        elif filter_0_op == 'not_equals':
            base_queryset = base_queryset.exclude(target_cluster__customer__name=filter_0_text)
        elif filter_0_op == 'starts':
            base_queryset = base_queryset.filter(target_cluster__customer__name__istartswith=filter_0_text)
        elif filter_0_op == 'ends':
            base_queryset = base_queryset.filter(target_cluster__customer__name__iendswith=filter_0_text)
    
    if filter_1_text:  # 대상 클러스터 필터
        if filter_1_op == 'contains':
            base_queryset = base_queryset.filter(target_cluster__cluster_name__icontains=filter_1_text)
        elif filter_1_op == 'not_contains':
            base_queryset = base_queryset.exclude(target_cluster__cluster_name__icontains=filter_1_text)
        elif filter_1_op == 'equals':
            base_queryset = base_queryset.filter(target_cluster__cluster_name=filter_1_text)
        elif filter_1_op == 'not_equals':
            base_queryset = base_queryset.exclude(target_cluster__cluster_name=filter_1_text)
        elif filter_1_op == 'starts':
            base_queryset = base_queryset.filter(target_cluster__cluster_name__istartswith=filter_1_text)
        elif filter_1_op == 'ends':
            base_queryset = base_queryset.filter(target_cluster__cluster_name__iendswith=filter_1_text)
    
    if filter_2_text:  # 이슈 타입 필터
        if filter_2_op == 'contains':
            base_queryset = base_queryset.filter(issue_type__icontains=filter_2_text)
        elif filter_2_op == 'not_contains':
            base_queryset = base_queryset.exclude(issue_type__icontains=filter_2_text)
        elif filter_2_op == 'equals':
            base_queryset = base_queryset.filter(issue_type=filter_2_text)
        elif filter_2_op == 'not_equals':
            base_queryset = base_queryset.exclude(issue_type=filter_2_text)
        elif filter_2_op == 'starts':
            base_queryset = base_queryset.filter(issue_type__istartswith=filter_2_text)
        elif filter_2_op == 'ends':
            base_queryset = base_queryset.filter(issue_type__iendswith=filter_2_text)
    
    if filter_3_text:  # 상태 필터
        if filter_3_op == 'contains':
            base_queryset = base_queryset.filter(status__icontains=filter_3_text)
        elif filter_3_op == 'not_contains':
            base_queryset = base_queryset.exclude(status__icontains=filter_3_text)
        elif filter_3_op == 'equals':
            base_queryset = base_queryset.filter(status=filter_3_text)
        elif filter_3_op == 'not_equals':
            base_queryset = base_queryset.exclude(status=filter_3_text)
        elif filter_3_op == 'starts':
            base_queryset = base_queryset.filter(status__istartswith=filter_3_text)
        elif filter_3_op == 'ends':
            base_queryset = base_queryset.filter(status__iendswith=filter_3_text)
    
    # 전역 검색
    if query:
        issues = base_queryset.filter(
            Q(title__icontains=query) |
            Q(content__icontains=query) |
            Q(case_number__icontains=query) |
            Q(target_cluster__cluster_name__icontains=query) |
            Q(target_node__cluster_name__icontains=query) |
            Q(target_node__serial_number_1__icontains=query) |
            Q(target_node__serial_number_2__icontains=query) |
            Q(status__icontains=query)
        )
    else:
        issues = base_queryset
    
    # 정렬 처리
    sort_col = request.GET.get('sort_col')
    sort_order = request.GET.get('sort_order', 'asc')
    
    if sort_col:
        try:
            sort_col = int(sort_col)
            if sort_col == 0:  # 고객사
                issues = issues.order_by(f"{'-' if sort_order == 'desc' else ''}target_cluster__customer__name")
            elif sort_col == 1:  # 대상 클러스터
                issues = issues.order_by(f"{'-' if sort_order == 'desc' else ''}target_cluster__cluster_name")
            elif sort_col == 2:  # 이슈 타입/상태
                issues = issues.order_by(f"{'-' if sort_order == 'desc' else ''}issue_type", f"{'-' if sort_order == 'desc' else ''}status")
            elif sort_col == 3:  # 케이스 번호
                issues = issues.order_by(f"{'-' if sort_order == 'desc' else ''}case_number")
            elif sort_col == 4:  # 이슈 제목
                issues = issues.order_by(f"{'-' if sort_order == 'desc' else ''}title")
            elif sort_col == 5:  # 이슈 일자
                issues = issues.order_by(f"{'-' if sort_order == 'desc' else ''}issue_date")
            else:
                issues = issues.order_by('-issue_date')
        except (ValueError, TypeError):
            issues = issues.order_by('-issue_date')
    # 진행중 → 종료·미반납(반납할 RMA가 남음) → 종료 순으로 묶는다. 각 묶음 안에서는 고른 열 순서, 고르지 않았으면 최근 발생일 순
    if not request.GET.get('sort_col'):  # sort_col은 위에서 정수로 바뀌어 0번 열이 거짓이 되므로 원래 값을 본다
        issues = issues.order_by('-issue_date')
    issues = issues.annotate(has_unreturned=Exists(RMA.objects.filter(
        case_number=OuterRef('pk'), deleted_at__isnull=True, return_status__in=['not_returned', 'required'])))
    page_obj = _open_first_page(issues, request.GET.get('page'),
                                lambda status, unreturned: 0 if status != '종료' else 1 if unreturned else 2, 'status', 'has_unreturned')

    today = timezone.localdate()
    for issue in page_obj:
        issue.case = issue_case(issue, today)
    status_filter = filter_3_text if filter_3_op == 'equals' else ''

    return render(request, 'issue_list.html', {
        'issue_total': issue_total,
        'issue_open': issue_open,
        'issue_done': issue_total - issue_open,
        'status_tab': {'진행중': 'open', '종료': 'done'}.get(status_filter, 'all'),
        'issues': page_obj,
        'page_obj': page_obj,
        'is_paginated': page_obj.has_other_pages(),
        'query': query,
        'sort_col': sort_col,
        'sort_order': sort_order,
        'filter_0_text': filter_0_text,
        'filter_0_op': filter_0_op,
        'filter_1_text': filter_1_text,
        'filter_1_op': filter_1_op,
        'filter_2_text': filter_2_text,
        'filter_2_op': filter_2_op,
        'filter_3_text': filter_3_text,
        'filter_3_op': filter_3_op,
    })

@login_required
def issue_deleted_list(request):
    """삭제된 이슈 목록"""
    query = request.GET.get('q', '')
    base_queryset = Issue.objects.filter(deleted_at__isnull=False)
    
    if query:
        issues = base_queryset.filter(
            Q(title__icontains=query) |
            Q(content__icontains=query) |
            Q(case_number__icontains=query) |
            Q(target_cluster__cluster_name__icontains=query) |
            Q(target_node__cluster_name__icontains=query)
        ).order_by('-deleted_at')
    else:
        issues = base_queryset.order_by('-deleted_at')
    
    return render(request, 'issue_deleted_list.html', {
        'issues': issues,
        'query': query
    })

@login_required
def issue_create(request):
    """이슈 신규 등록"""
    target_node_id = request.GET.get('target_node', None)
    target_cluster_id = request.GET.get('target_cluster', None)
    
    if request.method == "POST":
        form = IssueForm(request.POST, target_node_id=target_node_id, target_cluster_id=target_cluster_id)
        if form.is_valid():
            obj = form.save(commit=False)
            # target_node_number 저장
            target_node_number = request.POST.get('target_node_number', '').strip()
            if target_node_number:
                try:
                    obj.target_node_number = int(target_node_number)
                except (ValueError, TypeError):
                    # target_node가 있으면 기본값 설정
                    if obj.target_node:
                        # node_name_1이 있으면 1, node_name_2만 있으면 2
                        if obj.target_node.node_name_1:
                            obj.target_node_number = 1
                        elif obj.target_node.node_name_2:
                            obj.target_node_number = 2
            elif obj.target_node:
                # target_node_number가 없지만 target_node가 있으면 기본값 설정
                if obj.target_node.node_name_1:
                    obj.target_node_number = 1
                elif obj.target_node.node_name_2:
                    obj.target_node_number = 2
            obj.save()
            return redirect('issue_list')
    else:
        form = IssueForm(target_node_id=target_node_id, target_cluster_id=target_cluster_id)
        # 엔지니어 이름을 성+이름으로 표시하도록 수정 (활성화된 유저만)
        User = get_user_model()
        form.fields['assigned_engineer'].choices = [
            (u.id, f"{u.last_name}{u.first_name}") for u in User.objects.filter(is_active=True)
        ]
    
    return render(request, 'issue_form.html', {
        'form': form,
        'title': '신규 이슈 등록'
    })

@login_required
def issue_detail(request, pk):
    """이슈 상세"""
    issue = get_object_or_404(
        Issue.objects.select_related('assigned_engineer', 'assigned_engineer__profile'),
        pk=pk
    )
    rmas = RMA.objects.filter(case_number=issue, deleted_at__isnull=True).order_by('-created_at')
    
    return render(request, 'issue_detail.html', {
        'issue': issue,
        'rmas': rmas
    })

@login_required
def issue_update(request, pk):
    """이슈 수정"""
    issue = get_object_or_404(Issue, pk=pk)
    
    if request.method == "POST":
        form = IssueForm(request.POST, instance=issue)
        if form.is_valid():
            obj = form.save(commit=False)
            # target_cluster와 target_node는 hidden input으로 전달됨
            target_cluster_id = request.POST.get('target_cluster')
            if target_cluster_id:
                try:
                    obj.target_cluster = InstallBase.objects.get(pk=target_cluster_id)
                except InstallBase.DoesNotExist:
                    obj.target_cluster = issue.target_cluster
            else:
                obj.target_cluster = issue.target_cluster
            
            target_node_id = request.POST.get('target_node')
            target_node_number = request.POST.get('target_node_number', '').strip()
            if target_node_id:
                try:
                    obj.target_node = InstallBase.objects.get(pk=target_node_id)
                    if target_node_number:
                        try:
                            obj.target_node_number = int(target_node_number)
                        except (ValueError, TypeError):
                            # 기본값 설정
                            if obj.target_node.node_name_1:
                                obj.target_node_number = 1
                            elif obj.target_node.node_name_2:
                                obj.target_node_number = 2
                            else:
                                obj.target_node_number = issue.target_node_number
                    else:
                        # target_node_number가 없으면 기본값 설정
                        if obj.target_node.node_name_1:
                            obj.target_node_number = 1
                        elif obj.target_node.node_name_2:
                            obj.target_node_number = 2
                        else:
                            obj.target_node_number = issue.target_node_number
                except InstallBase.DoesNotExist:
                    obj.target_node = issue.target_node
                    obj.target_node_number = issue.target_node_number
            else:
                obj.target_node = issue.target_node
                obj.target_node_number = issue.target_node_number
            obj.save()
            return redirect('issue_detail', pk=pk)
    else:
        form = IssueForm(instance=issue)
        # 엔지니어 이름을 성+이름으로 표시하도록 수정 (활성화된 유저만)
        User = get_user_model()
        form.fields['assigned_engineer'].choices = [
            (u.id, f"{u.last_name}{u.first_name}") for u in User.objects.filter(is_active=True)
        ]
    
    return render(request, 'issue_update.html', {
        'form': form,
        'issue': issue,
        'title': '이슈 수정'
    })

@login_required
def issue_delete(request, pk):
    """이슈 삭제 (soft delete)"""
    issue = get_object_or_404(Issue, pk=pk)
    if request.method == "POST":
        issue.deleted_at = timezone.now()
        issue.save()
    return redirect('issue_list')

@login_required
def issue_restore(request, pk):
    """이슈 삭제 취소"""
    issue = get_object_or_404(Issue, pk=pk)
    if request.method == "POST":
        issue.deleted_at = None
        issue.save()
    return redirect('issue_list')

@login_required
def issue_complete(request, pk):
    """이슈 완료 처리"""
    issue = get_object_or_404(Issue, pk=pk)
    if request.method == "POST":
        end_date = request.POST.get('end_date')
        if end_date:
            issue.end_date = end_date
            issue.status = '종료'
        issue.save()
        return redirect('issue_list')

# RMA 관련 뷰
def _delivery_destination_payload():
    payload = []
    for group in delivery_destination_choices():
        if isinstance(group[1], (list, tuple)) and group[1] and isinstance(group[1][0], (list, tuple)):
            payload.extend({'value': value, 'label': label, 'group': group[0]} for value, label in group[1])
    return payload


def _return_destination_metadata(rma):
    if rma.return_shipping_address_id:
        return f'rma:{rma.return_shipping_address_id}', str(rma.return_shipping_address)
    if rma.return_idc_location_id:
        location = rma.return_idc_location
        address = location.address + (f' · {location.detail}' if location.detail else '')
        return f'idc:{location.pk}', f'{location.customer.name} / {location.name} · {address}'
    if rma.return_region or rma.return_address:
        label = rma.return_region or '기존 반납 기록'
        if rma.return_address:
            label += f' · {rma.return_address}'
        return f'legacy:{rma.pk}', label
    return '', ''


RMA_OPEN_STATUSES = ['not_returned', 'required']
# 검색창 왼쪽 버튼: 지연배송만, 미반납만
RMA_ONLY_FILTERS = {'delayed': {'is_delayed': 'delayed'}, 'open': {'return_status__in': RMA_OPEN_STATUSES}}


def rma_list_summary():
    active = RMA.objects.filter(deleted_at__isnull=True)
    return {
        'rma_total': active.count(),
        'rma_open': active.filter(return_status__in=RMA_OPEN_STATUSES).count(),
        'rma_delayed': active.filter(is_delayed='delayed').count(),
    }


@login_required
def rma_list(request):
    """RMA 목록"""
    query = request.GET.get('q', '')
    base_queryset = RMA.objects.filter(deleted_at__isnull=True).select_related(
        'case_number', 'case_number__target_cluster', 'case_number__target_cluster__customer',
        'case_number__target_node', 'part', 'shipping_address',
        'delivery_idc_location', 'delivery_idc_location__customer',
        'return_shipping_address', 'return_idc_location', 'return_idc_location__customer',
    )
    
    # 필터 처리
    filter_0_text = request.GET.get('filter_0_text', '')
    filter_0_op = request.GET.get('filter_0_op', 'contains')
    filter_1_text = request.GET.get('filter_1_text', '')
    filter_1_op = request.GET.get('filter_1_op', 'contains')
    filter_2_text = request.GET.get('filter_2_text', '')
    filter_2_op = request.GET.get('filter_2_op', 'contains')
    filter_3_text = request.GET.get('filter_3_text', '')
    filter_3_op = request.GET.get('filter_3_op', 'contains')
    
    if filter_0_text:  # 고객사 필터
        if filter_0_op == 'contains':
            base_queryset = base_queryset.filter(case_number__target_cluster__customer__name__icontains=filter_0_text)
        elif filter_0_op == 'not_contains':
            base_queryset = base_queryset.exclude(case_number__target_cluster__customer__name__icontains=filter_0_text)
        elif filter_0_op == 'equals':
            base_queryset = base_queryset.filter(case_number__target_cluster__customer__name=filter_0_text)
        elif filter_0_op == 'not_equals':
            base_queryset = base_queryset.exclude(case_number__target_cluster__customer__name=filter_0_text)
        elif filter_0_op == 'starts':
            base_queryset = base_queryset.filter(case_number__target_cluster__customer__name__istartswith=filter_0_text)
        elif filter_0_op == 'ends':
            base_queryset = base_queryset.filter(case_number__target_cluster__customer__name__iendswith=filter_0_text)
    
    if filter_1_text:  # 케이스 번호 필터
        if filter_1_op == 'contains':
            base_queryset = base_queryset.filter(case_number__case_number__icontains=filter_1_text)
        elif filter_1_op == 'not_contains':
            base_queryset = base_queryset.exclude(case_number__case_number__icontains=filter_1_text)
        elif filter_1_op == 'equals':
            base_queryset = base_queryset.filter(case_number__case_number=filter_1_text)
        elif filter_1_op == 'not_equals':
            base_queryset = base_queryset.exclude(case_number__case_number=filter_1_text)
        elif filter_1_op == 'starts':
            base_queryset = base_queryset.filter(case_number__case_number__istartswith=filter_1_text)
        elif filter_1_op == 'ends':
            base_queryset = base_queryset.filter(case_number__case_number__iendswith=filter_1_text)
    
    if filter_2_text:  # RMA 번호 필터
        if filter_2_op == 'contains':
            base_queryset = base_queryset.filter(rma_number__icontains=filter_2_text)
        elif filter_2_op == 'not_contains':
            base_queryset = base_queryset.exclude(rma_number__icontains=filter_2_text)
        elif filter_2_op == 'equals':
            base_queryset = base_queryset.filter(rma_number=filter_2_text)
        elif filter_2_op == 'not_equals':
            base_queryset = base_queryset.exclude(rma_number=filter_2_text)
        elif filter_2_op == 'starts':
            base_queryset = base_queryset.filter(rma_number__istartswith=filter_2_text)
        elif filter_2_op == 'ends':
            base_queryset = base_queryset.filter(rma_number__iendswith=filter_2_text)
    
    if filter_3_text:  # 반납 여부 필터
        if filter_3_op == 'contains':
            base_queryset = base_queryset.filter(return_status__icontains=filter_3_text)
        elif filter_3_op == 'not_contains':
            base_queryset = base_queryset.exclude(return_status__icontains=filter_3_text)
        elif filter_3_op == 'equals':
            base_queryset = base_queryset.filter(return_status=filter_3_text)
        elif filter_3_op == 'not_equals':
            base_queryset = base_queryset.exclude(return_status=filter_3_text)
        elif filter_3_op == 'starts':
            base_queryset = base_queryset.filter(return_status__istartswith=filter_3_text)
        elif filter_3_op == 'ends':
            base_queryset = base_queryset.filter(return_status__iendswith=filter_3_text)
    
    only = request.GET.get('only', '')
    if only in RMA_ONLY_FILTERS:
        base_queryset = base_queryset.filter(**RMA_ONLY_FILTERS[only])
    else:
        only = ''

    # 전역 검색
    if query:
        rmas = base_queryset.filter(
            Q(rma_number__icontains=query) |
            Q(part__part_number__icontains=query) |
            Q(case_number__target_cluster__cluster_name__icontains=query) |
            Q(case_number__case_number__icontains=query) |
            Q(case_number__title__icontains=query)
        )
    else:
        rmas = base_queryset
    
    # 정렬 처리
    sort_col = request.GET.get('sort_col')
    sort_order = request.GET.get('sort_order', 'asc')
    
    if sort_col:
        try:
            sort_col = int(sort_col)
            if sort_col == 0:  # 고객사
                rmas = rmas.order_by(f"{'-' if sort_order == 'desc' else ''}case_number__target_cluster__customer__name")
            elif sort_col == 1:  # 케이스 번호
                rmas = rmas.order_by(f"{'-' if sort_order == 'desc' else ''}case_number__case_number")
            elif sort_col == 2:  # RMA 번호
                rmas = rmas.order_by(f"{'-' if sort_order == 'desc' else ''}rma_number")
            elif sort_col == 3:  # 파트 정보
                rmas = rmas.order_by(f"{'-' if sort_order == 'desc' else ''}part__part_number")
            elif sort_col == 4:  # 반납 / 배송
                rmas = rmas.order_by(f"{'-' if sort_order == 'desc' else ''}return_status", f"{'-' if sort_order == 'desc' else ''}is_delayed", f"{'-' if sort_order == 'desc' else ''}delivery_date")
            else:
                rmas = rmas.order_by('-created_at')
        except (ValueError, TypeError):
            rmas = rmas.order_by('-created_at')
    # 배송 미완료 → 미반납 → 나머지 순으로 묶는다. 묶음 안은 고른 열 순서, 고르지 않았으면 배송일 최신순(배송일 없으면 최근 등록순).
    # 구분선은 미완료(앞의 두 묶음)가 끝나는 곳에, 열을 고르지 않았을 때만 넣는다.
    column_chosen = bool(request.GET.get('sort_col'))  # sort_col은 위에서 정수로 바뀌어 0번 열이 거짓이 되므로 원래 값을 본다
    if not column_chosen:
        rmas = rmas.order_by(F('delivery_date').desc(nulls_last=True), '-created_at')
    page_obj = _open_first_page(
        rmas, request.GET.get('page'),
        lambda status, delayed: 0 if delayed == 'not_delivered' else 1 if status in ('not_returned', 'required') else 2,
        'return_status', 'is_delayed', mark_divider=not column_chosen, open_groups=2,
    )
    for rma in page_obj:
        rma.return_destination_value, rma.return_destination_label = _return_destination_metadata(rma)
    
    summary = rma_list_summary()
    return render(request, 'rma_list.html', {
            **summary,
            'only': only,
            'only_chips': [{'key': 'delayed', 'label': '지연배송', 'count': summary['rma_delayed']},
                           {'key': 'open', 'label': '미반납', 'count': summary['rma_open']}],
            'rmas': page_obj,
            'page_obj': page_obj,
            'is_paginated': page_obj.has_other_pages(),
            'query': query,
            'sort_col': sort_col,
            'sort_order': sort_order,
            'filter_0_text': filter_0_text,
            'filter_0_op': filter_0_op,
            'filter_1_text': filter_1_text,
            'filter_1_op': filter_1_op,
            'filter_2_text': filter_2_text,
            'filter_2_op': filter_2_op,
            'filter_3_text': filter_3_text,
            'filter_3_op': filter_3_op,
            'delivery_destinations': _delivery_destination_payload(),
        })


@login_required
def rma_deleted_list(request):
    """삭제된 RMA 목록"""
    query = request.GET.get('q', '')
    base_queryset = RMA.objects.filter(deleted_at__isnull=False)
    
    if query:
        rmas = base_queryset.filter(
            Q(rma_number__icontains=query) |
            Q(part__part_number__icontains=query) |
            Q(case_number__case_number__icontains=query)
        ).order_by('-deleted_at')
    else:
        rmas = base_queryset.order_by('-deleted_at')
    
    return render(request, 'rma_deleted_list.html', {
        'rmas': rmas,
        'query': query
    })

@login_required
def rma_create(request):
    """RMA 신규 등록 (여러 개 동시 등록 가능)"""
    case_number_id = request.GET.get('case_number', None)
    
    if request.method == "POST":
        try:
            rma_quantity = max(1, min(100, int(request.POST.get('rma_quantity', 1))))
        except (TypeError, ValueError):
            rma_quantity = 1
        case_number_id_from_form = request.POST.get('case_number')
        if case_number_id_from_form:
            try:
                case = Issue.objects.get(pk=case_number_id_from_form)
            except Issue.DoesNotExist:
                case = None
        else:
            case = None
        
        return_required = request.POST.get('return_required', 'required')
        # 모든 행을 먼저 검증하여 일부 RMA만 저장되는 상황을 막는다.
        pending = []
        errors = []
        for i in range(rma_quantity):
            try:
                part = Part.objects.get(pk=request.POST.get(f'part_id_{i}'))
                destination = resolve_delivery_destination(request.POST.get(f'delivery_destination_{i}'))
                # 반납지는 등록 때 선택 사항. 고르면 검증하고, 비우면 반납 처리할 때 정한다
                return_value = request.POST.get(f'return_destination_{i}')
                return_destination = None
                if return_required == 'required' and return_value:
                    return_destination = resolve_return_destination(return_value)
                rma_number = request.POST.get(f'rma_number_{i}', '').strip()
                if not rma_number:
                    raise ValidationError('RMA 번호를 입력하세요.')
                pending.append((i, part, destination, return_destination, rma_number))
            except (Part.DoesNotExist, ValidationError, ValueError) as error:
                errors.append(f'RMA #{i + 1}: {error}')

        created_count = 0
        if not errors:
            with transaction.atomic():
              for i, part, destination, return_destination, rma_number in pending:
                rma = RMA(
                    case_number=case,
                    rma_number=rma_number,
                    return_required=return_required,
                    part=part,
                    part_quantity=int(request.POST.get(f'part_quantity_{i}', 1)),
                    delivery_date=request.POST.get(f'delivery_date_{i}') or None,
                    return_date=request.POST.get(f'return_date_{i}') or None,
                    is_delayed=request.POST.get(f'is_delayed_{i}', 'normal'),
                    return_status='not_required' if return_required == 'not_required' else request.POST.get(f'return_status_{i}', 'not_returned')
                )
                apply_delivery_destination(rma, destination)
                if return_destination:
                    apply_return_destination(rma, return_destination)
                rma.save()
                created_count += 1
        
        if created_count > 0:
            # 케이스 번호가 있으면 이슈 상세로, 없으면 RMA 리스트로
            if case_number_id or case:
                return redirect('issue_detail', pk=(case_number_id or case.pk))
            return redirect('rma_list')
        else:
            # 에러 처리
            form = RMAForm(case_number_id=case_number_id)
            return render(request, 'rma_form.html', {
                'form': form,
                'title': '신규 RMA 등록',
                'error': ' '.join(errors) or 'RMA 등록에 실패했습니다.',
                'delivery_destinations': _delivery_destination_payload(),
                'case_number_id': case_number_id
            })
    else:
        form = RMAForm(case_number_id=case_number_id)
    
    return render(request, 'rma_form.html', {
        'form': form,
        'title': '신규 RMA 등록',
        'delivery_destinations': _delivery_destination_payload(),
        'case_number_id': case_number_id
    })


@login_required
def rma_shipping_address_list(request):
    query = request.GET.get('q', '').strip()
    addresses = RMAShippingAddress.objects.all()
    if query:
        addresses = addresses.filter(Q(name__icontains=query) | Q(address__icontains=query))
    return render(request, 'rma_shipping_address_list.html', {'addresses': addresses, 'query': query})


@login_required
def rma_shipping_address_create(request):
    form = RMAShippingAddressForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        form.save()
        messages.success(request, 'RMA 배송주소를 등록했습니다.')
        return redirect('rma_shipping_address_list')
    return render(request, 'rma_shipping_address_form.html', {'form': form, 'title': 'RMA 배송주소 등록'})


@login_required
def rma_shipping_address_update(request, pk):
    address = get_object_or_404(RMAShippingAddress, pk=pk)
    form = RMAShippingAddressForm(request.POST or None, instance=address)
    if request.method == 'POST' and form.is_valid():
        form.save()
        messages.success(request, 'RMA 배송주소를 수정했습니다.')
        return redirect('rma_shipping_address_list')
    return render(request, 'rma_shipping_address_form.html', {'form': form, 'title': 'RMA 배송주소 수정', 'address': address})


@login_required
@require_http_methods(['POST'])
def rma_shipping_address_delete(request, pk):
    address = get_object_or_404(RMAShippingAddress, pk=pk)
    address.delete()
    messages.success(request, 'RMA 배송주소를 삭제했습니다. 기존 RMA의 배송 기록은 유지됩니다.')
    return redirect('rma_shipping_address_list')


@login_required
@require_http_methods(['POST'])
def add_rma_shipping_address_ajax(request):
    form = RMAShippingAddressForm(request.POST)
    if not form.is_valid():
        return JsonResponse({'success': False, 'errors': form.errors.get_json_data()}, status=400)
    address = form.save()
    return JsonResponse({
        'success': True, 'value': f'rma:{address.pk}', 'name': address.name,
        'address': address.address, 'label': f'{address.name} · {address.address}',
    })

@login_required
def rma_update(request, pk):
    """RMA 수정"""
    rma = get_object_or_404(RMA, pk=pk)
    
    if request.method == "POST":
        form = RMAForm(request.POST, instance=rma)
        if form.is_valid():
            # disabled 필드는 POST에 포함되지 않으므로 원래 값으로 복원
            obj = form.save(commit=False)
            obj.case_number = rma.case_number
            
            # return_required가 'not_required'이면 return_status도 'not_required'로 설정
            if obj.return_required == 'not_required':
                obj.return_status = 'not_required'
            
            obj.save()
            return redirect('rma_list')
        else:
            # 폼 에러 디버깅
            print("Form errors:", form.errors)
            print("Form non_field_errors:", form.non_field_errors())
    else:
        form = RMAForm(instance=rma)
    
    # 서비스 레벨 정보 가져오기
    service_level = None
    if rma.case_number and rma.case_number.target_cluster:
        service_level = rma.case_number.target_cluster.service_level
    
    return render(request, 'rma_update.html', {
        'form': form,
        'rma': rma,
        'service_level': service_level,
        'part_category': rma.part.category if rma.part else None,
        'title': 'RMA 수정'
    })

@login_required
def rma_delete(request, pk):
    """RMA 삭제 (soft delete)"""
    rma = get_object_or_404(RMA, pk=pk)
    if request.method == "POST":
        rma.deleted_at = timezone.now()
        rma.save()
    return redirect('rma_list')

@login_required
def rma_restore(request, pk):
    """RMA 삭제 취소"""
    rma = get_object_or_404(RMA, pk=pk)
    if request.method == "POST":
        rma.deleted_at = None
        rma.save()
    return redirect('rma_list')

@login_required
def rma_delivery(request, pk):
    """RMA 배송 완료 처리"""
    rma = get_object_or_404(RMA, pk=pk)
    if request.method == "POST":
        delivery_date = request.POST.get('delivery_date')
        is_delayed = request.POST.get('is_delayed', 'normal')
        if delivery_date:
            rma.delivery_date = delivery_date
        rma.is_delayed = is_delayed
        rma.save()
        messages.success(request, '배송 완료 처리되었습니다.')
    else:
        messages.error(request, '배송 일자를 입력해주세요.')
    return redirect('rma_list')

@login_required
def rma_return(request, pk):
    """RMA 반납 처리"""
    rma = get_object_or_404(RMA, pk=pk)
    if request.method == "POST":
        return_date = request.POST.get('return_date')
        if return_date:
            try:
                destination = resolve_return_destination(request.POST.get('return_destination'), rma)
                apply_return_destination(rma, destination)
                rma.return_date = return_date
                rma.return_status = 'returned'
                rma.save()
                messages.success(request, '반납 처리되었습니다.')
            except ValidationError as error:
                messages.error(request, str(error))
        else:
            messages.error(request, '반납 일자를 입력해주세요.')
    return redirect('rma_list')

# Part 관련 AJAX 뷰
@login_required
def add_part_ajax(request):
    """파트 AJAX 추가"""
    if request.method == "POST":
        try:
            part_number = request.POST.get('part_number')
            category = request.POST.get('category')
            part_type = request.POST.get('part_type')
            description = request.POST.get('description', '')
            if part_number and category and part_type:
                part = Part.objects.create(
                    part_number=part_number,
                    category=category,
                    part_type=part_type,
                    description=description
                )
                return JsonResponse({
                    'id': part.id,
                    'name': part.part_number,
                    'part_type': part.part_type,
                    'description': part.description,
                })
        except Exception as e:
            return JsonResponse({'error': str(e)}, status=500)
    return JsonResponse({'error': 'Invalid request'}, status=400)

@login_required
def get_parts_by_category_ajax(request):
    """카테고리별 파트 조회 (AJAX)"""
    category = request.GET.get('category')
    part_type = request.GET.get('part_type', '')
    part_id = request.GET.get('part_id')
    search = request.GET.get('q') or request.GET.get('search', '')  # q 또는 search 파라미터 지원
    
    # part_id가 있으면 해당 파트 정보 반환
    if part_id:
        try:
            part = Part.objects.get(pk=part_id)
            return JsonResponse({
                'part': {
                    'id': part.id,
                    'part_number': part.part_number,
                    'category': part.category,
                    'part_type': part.part_type,
                    'description': part.description
                }
            })
        except Part.DoesNotExist:
            return JsonResponse({'error': 'Part not found'}, status=404)
    
    # 검색어가 있으면 전체 검색
    if search:
        parts = Part.objects.filter(
            Q(part_number__icontains=search) |
            Q(description__icontains=search)
        )
        if category:
            parts = parts.filter(category=category)
        if part_type:
            parts = parts.filter(part_type=part_type)
        parts = parts.order_by('part_number')
        
        data = [{'id': p.id, 'part_number': p.part_number, 'category': p.category, 'part_type': p.part_type, 'description': p.description} for p in parts]
        return JsonResponse({'parts': data})
    
    # 카테고리만 있으면 카테고리별 필터링
    if category:
        parts = Part.objects.filter(category=category)
        if part_type:
            parts = parts.filter(part_type=part_type)
        parts = parts.order_by('part_number')
        
        data = [{'id': p.id, 'part_number': p.part_number, 'category': p.category, 'part_type': p.part_type, 'description': p.description} for p in parts]
        return JsonResponse({'parts': data})
    
    return JsonResponse({'parts': []})

@login_required
def get_cluster_nodes_ajax(request):
    """클러스터/노드 검색 (AJAX)"""
    query = request.GET.get('q', '')
    base_queryset = InstallBase.objects.filter(deleted_at__isnull=True)
    
    if query:
        nodes = base_queryset.filter(
            Q(cluster_name__icontains=query) |
            Q(node_name_1__icontains=query) |
            Q(node_name_2__icontains=query) |
            Q(serial_number_1__icontains=query) |
            Q(serial_number_2__icontains=query)
        ).order_by('cluster_name', 'node_name_1')[:50]
    else:
        nodes = base_queryset.order_by('cluster_name', 'node_name_1')[:50]
    
    data = []
    for node in nodes:
        node_name = ''
        if node.node_name_1:
            node_name = node.node_name_1
        if node.node_name_2:
            node_name += ' / ' + node.node_name_2 if node_name else node.node_name_2
        
        serial_number = node.serial_number_1
        if node.serial_number_2:
            serial_number += ' / ' + node.serial_number_2
        
        data.append({
            'id': node.id,
            'cluster_name': node.cluster_name,
            'node_name': node_name,
            'serial_number': serial_number
        })
    
    return JsonResponse({'nodes': data})

@login_required
def get_clusters_ajax(request):
    """클러스터 목록 조회 (AJAX) - 중복 제거, 페이지네이션"""
    query = request.GET.get('q', '').strip()
    page = int(request.GET.get('page', 1))
    per_page = 20  # 페이지당 항목 수
    
    base_queryset = InstallBase.objects.filter(deleted_at__isnull=True)
    
    if query:
        clusters = base_queryset.filter(
            Q(cluster_name__icontains=query)
        ).values('cluster_name').distinct().order_by('cluster_name')
    else:
        clusters = base_queryset.values('cluster_name').distinct().order_by('cluster_name')
    
    # 페이지네이션
    total_count = clusters.count()
    start = (page - 1) * per_page
    end = start + per_page
    paginated_clusters = clusters[start:end]
    
    data = []
    for cluster_name_dict in paginated_clusters:
        cluster_name = cluster_name_dict['cluster_name']
        # 해당 클러스터의 노드들
        cluster_nodes = base_queryset.filter(cluster_name=cluster_name)
        
        # 시리얼번호 개수 계산 (serial_number_1과 serial_number_2 모두 고려)
        serial_count = 0
        for node in cluster_nodes:
            if node.serial_number_1:
                serial_count += 1
            if node.serial_number_2:
                serial_count += 1
        
        # 첫 번째 노드의 ID를 클러스터 ID로 사용
        first_node = cluster_nodes.first()
        
        data.append({
            'id': first_node.id if first_node else None,
            'cluster_name': cluster_name,
            'serial_count': serial_count
        })
    
    return JsonResponse({
        'clusters': data,
        'total_count': total_count,
        'page': page,
        'per_page': per_page,
        'has_next': end < total_count,
        'has_prev': page > 1
    })

@login_required
def get_customers_ajax(request):
    """고객사 목록 조회 (AJAX)"""
    query = request.GET.get('q', '')
    base_queryset = Customer.objects.all()
    
    if query:
        customers = base_queryset.filter(name__icontains=query).order_by('-name')
    else:
        customers = base_queryset.order_by('-name')
    
    data = []
    for customer in customers:
        data.append({
            'id': customer.id,
            'name': customer.name,
            'logo_url': customer.logo.url if customer.logo else None
        })
    
    return JsonResponse({'customers': data})

@login_required
def get_nodes_by_cluster_ajax(request):
    """특정 클러스터의 노드 목록 조회 (AJAX) - 각 노드를 개별적으로 반환"""
    cluster_id = request.GET.get('cluster_id')
    query = request.GET.get('q', '')
    
    if not cluster_id:
        return JsonResponse({'nodes': []})
    
    try:
        cluster_node = InstallBase.objects.get(pk=cluster_id, deleted_at__isnull=True)
        cluster_name = cluster_node.cluster_name
        
        base_queryset = InstallBase.objects.filter(
            cluster_name=cluster_name,
            deleted_at__isnull=True
        )
        
        if query:
            nodes = base_queryset.filter(
                Q(node_name_1__icontains=query) |
                Q(node_name_2__icontains=query) |
                Q(serial_number_1__icontains=query) |
                Q(serial_number_2__icontains=query)
            ).order_by('node_name_1')
        else:
            nodes = base_queryset.order_by('node_name_1')
        
        data = []
        for node in nodes:
            # node_name_1이 있으면 별도 노드로 추가
            if node.node_name_1:
                data.append({
                    'id': node.id,
                    'node_name': node.node_name_1,
                    'serial_number': node.serial_number_1 or '',
                    'node_number': 1
                })
            
            # node_name_2가 있으면 별도 노드로 추가
            if node.node_name_2:
                data.append({
                    'id': node.id,
                    'node_name': node.node_name_2,
                    'serial_number': node.serial_number_2 or '',
                    'node_number': 2
                })
        
        return JsonResponse({'nodes': data})
    except InstallBase.DoesNotExist:
        return JsonResponse({'nodes': []})

@login_required
def get_node_info_ajax(request):
    """노드 정보 조회 (AJAX)"""
    node_id = request.GET.get('node_id')
    
    if not node_id:
        return JsonResponse({'node': None})
    
    try:
        node = InstallBase.objects.get(pk=node_id, deleted_at__isnull=True)
        
        node_number = request.GET.get('node_number')  # 1 또는 2
        
        # node_number가 지정되면 해당 노드만 반환
        if node_number == '1' and node.node_name_1:
            node_name = node.node_name_1
        elif node_number == '2' and node.node_name_2:
            node_name = node.node_name_2
        else:
            # node_number가 없으면 기존 로직 (둘 다 표시)
            node_name = ''
            if node.node_name_1:
                node_name = node.node_name_1
            if node.node_name_2:
                node_name += ' / ' + node.node_name_2 if node_name else node.node_name_2
        
        # 클러스터의 첫 번째 노드 ID 찾기
        cluster_first_node = InstallBase.objects.filter(
            cluster_name=node.cluster_name,
            deleted_at__isnull=True
        ).order_by('id').first()
        
        return JsonResponse({
            'node': {
                'id': node.id,
                'cluster_id': cluster_first_node.id if cluster_first_node else node.id,
                'cluster_name': node.cluster_name,
                'node_name': node_name,
                'node_name_1': node.node_name_1 or '',
                'node_name_2': node.node_name_2 or '',
                'serial_number_1': node.serial_number_1 or '',
                'serial_number_2': node.serial_number_2 or ''
            }
        })
    except (InstallBase.DoesNotExist, ValueError):
        return JsonResponse({'node': None})

@login_required
def get_cluster_info_ajax(request):
    """클러스터 정보 조회 (AJAX)"""
    cluster_id = request.GET.get('cluster_id')
    
    if not cluster_id:
        return JsonResponse({'cluster': None})
    
    try:
        cluster = InstallBase.objects.get(pk=cluster_id, deleted_at__isnull=True)
        
        return JsonResponse({
            'cluster': {
                'id': cluster.id,
                'cluster_name': cluster.cluster_name or ''
            }
        })
    except (InstallBase.DoesNotExist, ValueError):
        return JsonResponse({'cluster': None})

@login_required
def get_cases_ajax(request):
    """케이스 번호 검색 (AJAX) - 진행중인 케이스만, 페이지네이션"""
    query = request.GET.get('q', '').strip()
    case_number_param = request.GET.get('case_number', None)
    page = int(request.GET.get('page', 1))
    per_page = 20  # 페이지당 항목 수
    
    # 진행중인 케이스만 필터링 (종료가 아닌 것들)
    base_queryset = Issue.objects.filter(deleted_at__isnull=True).exclude(status='종료').select_related(
        'target_cluster', 'target_node'
    )
    
    if case_number_param:
        # case_number 파라미터가 숫자면 ID로, 아니면 케이스 번호로 검색
        try:
            case_id = int(case_number_param)
            # 이슈 상세의 RMA 등록 버튼이 넘긴 번호다. 종료된 이슈도 버튼이 있고 RMA 저장도 받으니 상태로 거르지 않는다
            cases = Issue.objects.filter(deleted_at__isnull=True, id=case_id).select_related('target_cluster', 'target_node')
        except (ValueError, TypeError):
            cases = base_queryset.filter(case_number__icontains=case_number_param)
    elif query:
        cases = base_queryset.filter(
            Q(case_number__icontains=query) |
            Q(title__icontains=query) |
            Q(target_cluster__cluster_name__icontains=query)
        ).order_by('-issue_date')
    else:
        cases = base_queryset.order_by('-issue_date')
    
    # 페이지네이션
    total_count = cases.count()
    start = (page - 1) * per_page
    end = start + per_page
    paginated_cases = cases[start:end]
    
    data = []
    for case in paginated_cases:
        # status_display 가져오기
        status_display = ''
        if case.status:
            status_display = case.get_status_display()
        
        # target_cluster 혹은 target_node에서 service_level 가져오기
        ib_info = case.target_cluster or case.target_node
        service_level = "Normal"
        if ib_info and ib_info.service_level:
            service_level = ib_info.service_level
        
        data.append({
            'id': case.id,
            'case_number': case.case_number or f'ISSUE-{case.id}',
            'title': case.title or '',
            'cluster_name': case.target_cluster.cluster_name if case.target_cluster else '-',
            'issue_date': case.issue_date.strftime('%Y-%m-%d') if case.issue_date else '',
            'status_display': status_display,
            'service_level': service_level,
        })
    
    return JsonResponse({
        'cases': data,
        'total_count': total_count,
        'page': page,
        'per_page': per_page,
        'has_next': end < total_count,
        'has_prev': page > 1
    })


@login_required
def get_issues_api(request):
    query = request.GET.get('q', '')
    issue_id = request.GET.get('id', None)
    case_number_param = request.GET.get('case_number', None)

    issues = Issue.objects.filter(deleted_at__isnull=True)

    if issue_id:
        try:
            issues = issues.filter(id=int(issue_id))
        except (ValueError, TypeError):
            issues = issues.none()
    elif case_number_param:
        # case_number 파라미터가 숫자면 ID로, 아니면 케이스 번호로 검색
        try:
            case_id = int(case_number_param)
            issues = issues.filter(id=case_id)
        except (ValueError, TypeError):
            issues = issues.filter(case_number__icontains=case_number_param)
    elif query:
        issues = issues.filter(case_number__icontains=query) | issues.filter(title__icontains=query)

    data = []
    for i in issues:
        # status_display 가져오기 - status 필드가 있으면 get_status_display() 호출
        status_display = ''
        if i.status:
            status_display = i.get_status_display()
        
        # target_cluster 혹은 target_node에서 service_level 가져오기
        ib_info = i.target_cluster or i.target_node
        sl = "Normal"
        if ib_info and ib_info.service_level:
            sl = ib_info.service_level

        data.append({
            'id': i.id,
            'case_number': i.case_number or '',
            'title': i.title or '',
            'status_display': status_display,  # '진행중' 등 출력
            'service_level': sl,  # '4HR_NRD' 등 출력
        })

    return JsonResponse({'cases': data})
# 엑셀 Export 기능
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse
from openpyxl import Workbook
from openpyxl.styles import Font, Alignment, PatternFill
from openpyxl.utils import get_column_letter
from datetime import datetime
from .models import InstallBase, ClusterSwitch, Issue, RMA

@login_required
def export_installbase_excel(request):
    """InstallBase 엑셀 Export"""
    # 삭제되지 않은 장비만 필터링
    queryset = InstallBase.objects.filter(deleted_at__isnull=True).select_related(
        'customer', 'product', 'cluster_switch', 'fabric_pool_switch'
    ).prefetch_related('assigned_engineers').order_by('cluster_name', 'install_date')
    
    wb = Workbook()
    ws = wb.active
    ws.title = "InstallBase"
    
    # 헤더 스타일
    header_fill = PatternFill(start_color="366092", end_color="366092", fill_type="solid")
    header_font = Font(bold=True, color="FFFFFF", size=11)
    
    # 헤더 작성
    headers = [
        '고객사', '클러스터명', '노드명1', '노드명2', '노드번호1', '노드번호2',
        '시리얼번호1', '시리얼번호2', '모델명', '설치위치', '상면번호', 
        '서비스명', '프로젝트', '설치국가', '설치일', 'ONTOP 버전', 
        '점검종류', '서비스레벨', '라이센스타입', '컨트롤러 슬롯',
        '담당엔지니어', '클러스터 스위치 연동', '클러스터 스위치', 
        'Fabric Pool 연동', 'Fabric Pool 스위치',
        'Cluster Mgmt IP', 'Node1 Mgmt IP', 'Node2 Mgmt IP',
        'Node1 BMC IP', 'Node2 BMC IP', 'Other IPs', 'IP Lists',
        'Shelf 모델', 'Disk 정보', '라이센스 정보',
        '계약종료일', '유지보수시작일', '유지보수종료일'
    ]
    
    for col_num, header in enumerate(headers, 1):
        cell = ws.cell(row=1, column=col_num)
        cell.value = header
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal='center', vertical='center')
    
    # 데이터 작성
    for row_num, item in enumerate(queryset, 2):
        engineers = ', '.join([f"{e.last_name}{e.first_name}" if e.last_name or e.first_name else e.username 
                               for e in item.assigned_engineers.all()])
        
        # 클러스터 스위치 정보
        cluster_switch_name = ''
        if item.cluster_switch:
            switch_names = []
            if item.cluster_switch.switch_name_1:
                switch_names.append(item.cluster_switch.switch_name_1)
            if item.cluster_switch.switch_name_2:
                switch_names.append(item.cluster_switch.switch_name_2)
            cluster_switch_name = ' / '.join(switch_names) if switch_names else ''
        
        # Fabric Pool 스위치 정보
        fabric_pool_switch_name = ''
        if item.fabric_pool_switch:
            switch_names = []
            if item.fabric_pool_switch.switch_name_1:
                switch_names.append(item.fabric_pool_switch.switch_name_1)
            if item.fabric_pool_switch.switch_name_2:
                switch_names.append(item.fabric_pool_switch.switch_name_2)
            fabric_pool_switch_name = ' / '.join(switch_names) if switch_names else ''
        
        ws.cell(row=row_num, column=1).value = item.customer.name if item.customer else ''
        ws.cell(row=row_num, column=2).value = item.cluster_name or ''
        ws.cell(row=row_num, column=3).value = item.node_name_1 or ''
        ws.cell(row=row_num, column=4).value = item.node_name_2 or ''
        ws.cell(row=row_num, column=5).value = item.node_number_1 or ''
        ws.cell(row=row_num, column=6).value = item.node_number_2 or ''
        ws.cell(row=row_num, column=7).value = item.serial_number_1 or ''
        ws.cell(row=row_num, column=8).value = item.serial_number_2 or ''
        ws.cell(row=row_num, column=9).value = item.product.model_name if item.product else ''
        ws.cell(row=row_num, column=10).value = item.location or ''
        ws.cell(row=row_num, column=11).value = item.rack_space or ''
        ws.cell(row=row_num, column=12).value = item.service_name or ''
        ws.cell(row=row_num, column=13).value = item.project or ''
        ws.cell(row=row_num, column=14).value = item.get_country_display() if item.country else ''
        ws.cell(row=row_num, column=15).value = item.install_date.strftime('%Y-%m-%d') if item.install_date else ''
        ws.cell(row=row_num, column=16).value = item.ontap_version or ''
        ws.cell(row=row_num, column=17).value = item.get_periodic_inspection_display() if item.periodic_inspection else ''
        ws.cell(row=row_num, column=18).value = item.get_service_level_display() if item.service_level else ''
        ws.cell(row=row_num, column=19).value = item.get_license_type_display() if item.license_type else ''
        ws.cell(row=row_num, column=20).value = item.controller_slots or ''
        ws.cell(row=row_num, column=21).value = engineers
        ws.cell(row=row_num, column=22).value = '예' if item.is_switch_connected else '아니오'
        ws.cell(row=row_num, column=23).value = cluster_switch_name
        ws.cell(row=row_num, column=24).value = '예' if item.is_fabric_pool_connected else '아니오'
        ws.cell(row=row_num, column=25).value = fabric_pool_switch_name
        ws.cell(row=row_num, column=26).value = item.cluster_mgmt_ip or ''
        ws.cell(row=row_num, column=27).value = item.node1_mgmt_ip or ''
        ws.cell(row=row_num, column=28).value = item.node2_mgmt_ip or ''
        ws.cell(row=row_num, column=29).value = item.node1_bmc_ip or ''
        ws.cell(row=row_num, column=30).value = item.node2_bmc_ip or ''
        ws.cell(row=row_num, column=31).value = item.other_ips or ''
        ws.cell(row=row_num, column=32).value = item.ip_lists or ''
        ws.cell(row=row_num, column=33).value = item.shelf_models or ''
        ws.cell(row=row_num, column=34).value = item.disk_info or ''
        ws.cell(row=row_num, column=35).value = item.license_info or ''
        ws.cell(row=row_num, column=36).value = item.contract_end_date.strftime('%Y-%m-%d') if item.contract_end_date else ''
        ws.cell(row=row_num, column=37).value = item.maintenance_start.strftime('%Y-%m-%d') if item.maintenance_start else ''
        ws.cell(row=row_num, column=38).value = item.maintenance_end.strftime('%Y-%m-%d') if item.maintenance_end else ''
    
    # 컬럼 너비 자동 조정
    for col_num in range(1, len(headers) + 1):
        ws.column_dimensions[get_column_letter(col_num)].width = 15
    
    # 파일명 생성
    timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    filename = f'InstallBase_{timestamp}.xlsx'
    
    response = HttpResponse(
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    response['Content-Disposition'] = f'attachment; filename*=UTF-8\'\'{filename}'
    
    wb.save(response)
    return response

@login_required
def export_switches_excel(request):
    """Switches 엑셀 Export"""
    queryset = ClusterSwitch.objects.filter(deleted_at__isnull=True).select_related(
        'switch_model_1', 'switch_model_2'
    ).order_by('switch_name_1')
    
    wb = Workbook()
    ws = wb.active
    ws.title = "Switches"
    
    # 헤더 스타일
    header_fill = PatternFill(start_color="366092", end_color="366092", fill_type="solid")
    header_font = Font(bold=True, color="FFFFFF", size=11)
    
    # 헤더 작성
    headers = [
        '스위치 타입', '스위치명1', '스위치명2', '모델명1', '모델명2',
        '시리얼번호1', '시리얼번호2', '스위치버전1', '스위치버전2' ,  'IP주소1', 'IP주소2',
        '설치일', '유지보수시작일', '유지보수종료일', '계약종료일'
    ]
    
    for col_num, header in enumerate(headers, 1):
        cell = ws.cell(row=1, column=col_num)
        cell.value = header
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal='center', vertical='center')
    
    # 데이터 작성
    for row_num, item in enumerate(queryset, 2):
        ws.cell(row=row_num, column=1).value = item.get_switch_type_display() if item.switch_type else ''
        ws.cell(row=row_num, column=2).value = item.switch_name_1 or ''
        ws.cell(row=row_num, column=3).value = item.switch_name_2 or ''
        ws.cell(row=row_num, column=4).value = item.switch_model_1.model_name if item.switch_model_1 else ''
        ws.cell(row=row_num, column=5).value = item.switch_model_2.model_name if item.switch_model_2 else ''
        ws.cell(row=row_num, column=6).value = item.serial_number_1 or ''
        ws.cell(row=row_num, column=7).value = item.serial_number_2 or ''
        ws.cell(row=row_num, column=8).value = item.switch_version_1 or ''
        ws.cell(row=row_num, column=9).value = item.switch_version_2 or ''
        ws.cell(row=row_num, column=10).value = str(item.ip_address_1) if item.ip_address_1 else ''
        ws.cell(row=row_num, column=11).value = str(item.ip_address_2) if item.ip_address_2 else ''
        ws.cell(row=row_num, column=12).value = item.install_date.strftime('%Y-%m-%d') if item.install_date else ''
        ws.cell(row=row_num, column=13).value = item.maintenance_start.strftime('%Y-%m-%d') if item.maintenance_start else ''
        ws.cell(row=row_num, column=14).value = item.maintenance_end.strftime('%Y-%m-%d') if item.maintenance_end else ''
        ws.cell(row=row_num, column=15).value = item.contract_end_date.strftime('%Y-%m-%d') if item.contract_end_date else ''
    
    # 컬럼 너비 자동 조정
    for col_num in range(1, len(headers) + 1):
        ws.column_dimensions[get_column_letter(col_num)].width = 15
    
    # 파일명 생성
    timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    filename = f'Switches_{timestamp}.xlsx'
    
    response = HttpResponse(
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    response['Content-Disposition'] = f'attachment; filename*=UTF-8\'\'{filename}'
    
    wb.save(response)
    return response

@login_required
def export_issues_excel(request):
    """Issues 엑셀 Export"""
    queryset = Issue.objects.filter(deleted_at__isnull=True).select_related(
        'target_cluster', 'target_cluster__customer', 'target_node', 'assigned_engineer'
    ).order_by('-issue_date')
    
    wb = Workbook()
    ws = wb.active
    ws.title = "Issues"
    
    # 헤더 스타일
    header_fill = PatternFill(start_color="366092", end_color="366092", fill_type="solid")
    header_font = Font(bold=True, color="FFFFFF", size=11)
    
    # 헤더 작성
    headers = [
        '고객사', '대상 클러스터', '대상 노드1', '대상 노드2', '이슈 타입',
        '이슈 발생일', '진행 상태', '이슈 제목', '이슈 내용', '이슈 종료일',
        '케이스 번호', '이슈 진행자'
    ]
    
    for col_num, header in enumerate(headers, 1):
        cell = ws.cell(row=1, column=col_num)
        cell.value = header
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal='center', vertical='center')
    
    # 데이터 작성
    for row_num, issue in enumerate(queryset, 2):
        ws.cell(row=row_num, column=1).value = issue.target_cluster.customer.name if issue.target_cluster and issue.target_cluster.customer else ''
        ws.cell(row=row_num, column=2).value = issue.target_cluster.cluster_name if issue.target_cluster else ''
        ws.cell(row=row_num, column=3).value = issue.target_node.node_name_1 if issue.target_node else ''
        ws.cell(row=row_num, column=4).value = issue.target_node.node_name_2 if issue.target_node else ''
        ws.cell(row=row_num, column=5).value = issue.get_issue_type_display() if issue.issue_type else ''
        ws.cell(row=row_num, column=6).value = issue.issue_date.strftime('%Y-%m-%d') if issue.issue_date else ''
        ws.cell(row=row_num, column=7).value = issue.get_status_display() if issue.status else ''
        ws.cell(row=row_num, column=8).value = issue.title or ''
        ws.cell(row=row_num, column=9).value = issue.content or ''
        ws.cell(row=row_num, column=10).value = issue.end_date.strftime('%Y-%m-%d') if issue.end_date else ''
        ws.cell(row=row_num, column=11).value = issue.case_number or ''
        ws.cell(row=row_num, column=12).value = f"{issue.assigned_engineer.last_name}{issue.assigned_engineer.first_name}" if issue.assigned_engineer and (issue.assigned_engineer.last_name or issue.assigned_engineer.first_name) else (issue.assigned_engineer.username if issue.assigned_engineer else '')
    
    # 컬럼 너비 자동 조정
    for col_num in range(1, len(headers) + 1):
        ws.column_dimensions[get_column_letter(col_num)].width = 15
    
    # 파일명 생성
    timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    filename = f'Issues_{timestamp}.xlsx'
    
    response = HttpResponse(
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    response['Content-Disposition'] = f'attachment; filename*=UTF-8\'\'{filename}'
    
    wb.save(response)
    return response

@login_required
def export_rma_excel(request):
    """RMA 엑셀 Export"""
    queryset = RMA.objects.filter(deleted_at__isnull=True).select_related(
        'case_number', 'case_number__target_cluster', 'case_number__target_cluster__customer',
        'case_number__target_node', 'part'
    ).order_by('-created_at')
    
    wb = Workbook()
    ws = wb.active
    ws.title = "RMA"
    
    # 헤더 스타일
    header_fill = PatternFill(start_color="366092", end_color="366092", fill_type="solid")
    header_font = Font(bold=True, color="FFFFFF", size=11)
    
    # 헤더 작성
    headers = [
        '고객사', '케이스 번호', 'RMA 번호', '파트 넘버', '파트 종류', '파트 타입',
        '파트 수량', '반납 필요 여부', '배송 지역', '배송 일자', '반납 지역',
        '반납 일자', '지연 배송 여부', '반납 여부'
    ]
    
    for col_num, header in enumerate(headers, 1):
        cell = ws.cell(row=1, column=col_num)
        cell.value = header
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal='center', vertical='center')
    
    # 데이터 작성
    for row_num, rma in enumerate(queryset, 2):
        ws.cell(row=row_num, column=1).value = rma.case_number.target_cluster.customer.name if rma.case_number and rma.case_number.target_cluster and rma.case_number.target_cluster.customer else ''
        ws.cell(row=row_num, column=2).value = rma.case_number.case_number if rma.case_number else ''
        ws.cell(row=row_num, column=3).value = rma.rma_number or ''
        ws.cell(row=row_num, column=4).value = rma.part.part_number if rma.part else ''
        ws.cell(row=row_num, column=5).value = rma.part.get_category_display() if rma.part else ''
        ws.cell(row=row_num, column=6).value = rma.part.part_type if rma.part else ''
        ws.cell(row=row_num, column=7).value = rma.part_quantity
        ws.cell(row=row_num, column=8).value = rma.get_return_required_display() if rma.return_required else ''
        ws.cell(row=row_num, column=9).value = rma.delivery_region or ''
        ws.cell(row=row_num, column=10).value = rma.delivery_date.strftime('%Y-%m-%d') if rma.delivery_date else ''
        ws.cell(row=row_num, column=11).value = rma.return_region or ''
        ws.cell(row=row_num, column=12).value = rma.return_date.strftime('%Y-%m-%d') if rma.return_date else ''
        ws.cell(row=row_num, column=13).value = rma.get_is_delayed_display() if rma.is_delayed else ''
        ws.cell(row=row_num, column=14).value = rma.get_return_status_display() if rma.return_status else ''
    
    # 컬럼 너비 자동 조정
    for col_num in range(1, len(headers) + 1):
        ws.column_dimensions[get_column_letter(col_num)].width = 15
    
    # 파일명 생성
    timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    filename = f'RMA_{timestamp}.xlsx'
    
    response = HttpResponse(
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    response['Content-Disposition'] = f'attachment; filename*=UTF-8\'\'{filename}'
    
    wb.save(response)
    return response

@login_required
@user_passes_test(is_admin, login_url='/')
def netapp_api_management(request):
    """NetApp API 관리 페이지 (관리자만 접근 가능)"""
    config = NetAppAPIConfig.get_config()
    
    if request.method == 'POST':
        if 'update_config' in request.POST:
            config.ntap_uid = request.POST.get('ntap_uid', '')
            config.client_id = request.POST.get('client_id', '')
            config.client_secret = request.POST.get('client_secret', '')
            from django.utils.dateparse import parse_date
            expires = (request.POST.get('credential_expires') or '').strip()
            try:
                config.credential_expires = parse_date(expires) if expires else None
            except ValueError:
                config.credential_expires = None
            if expires and not config.credential_expires:
                messages.error(request, 'Credential 만료일을 YYYY-MM-DD 형식으로 입력하세요.')
                return redirect('netapp_api_management')
            config.save()
            messages.success(request, 'API 설정이 업데이트되었습니다.')
            return redirect('netapp_api_management')
        
        elif 'test_api' in request.POST:
            try:
                # 최근 성공한 시리얼 번호 찾기 (계약 종료일 정보가 있는 것 우선, 없으면 시리얼 번호만 있는 것)
                recent_serial = InstallBase.objects.filter(
                    deleted_at__isnull=True,
                    contract_end_date__isnull=False
                ).order_by('-updated_at').first()
                
                if not recent_serial:
                    recent_serial = InstallBase.objects.filter(
                        deleted_at__isnull=True,
                        serial_number_1__isnull=False
                    ).exclude(serial_number_1='').order_by('-updated_at').first()

                if not recent_serial:
                    messages.error(request, '테스트할 시리얼 번호를 찾을 수 없습니다. 먼저 시리얼 번호가 있는 장비가 필요합니다.')
                    return redirect('netapp_api_management')
                
                test_serial = recent_serial.serial_number_1
                
                token_url = 'https://api.support.netapp.com/api/token'
                api_url = 'https://api.support.netapp.com/api/support/system-entitlements'
                
                token_response = requests.post(
                    token_url,
                    json={
                        'client_id': config.client_id,
                        'client_secret': config.client_secret
                    },
                    headers={'Content-Type': 'application/json'},
                    timeout=30
                )
                
                if token_response.status_code != 200:
                    messages.error(request, f'토큰 발급 실패: {token_response.text}')
                    return redirect('netapp_api_management')
                
                token_data = token_response.json()
                token = token_data.get('token') or token_data.get('access_token')
                
                if not token:
                    messages.error(request, '토큰을 받을 수 없습니다.')
                    return redirect('netapp_api_management')
                
                api_response = requests.post(
                    api_url,
                    json={
                        'systemSerialNumber': test_serial,
                        'ntapUID': config.ntap_uid,
                        'fetchSWEntitlement': 'X'
                    },
                    headers={
                        'Authorization': f'Bearer {token}',
                        'Content-Type': 'application/json'
                    },
                    timeout=30
                )
                
                if api_response.status_code != 200:
                    messages.error(request, f'API 호출 실패: {api_response.text}')
                    config.last_test_result = f"실패: {api_response.text}"
                    config.last_test_date = timezone.now()
                    config.save()
                    return redirect('netapp_api_management')
                
                result_data = api_response.json()
                contract_end_str = result_data.get('systemSerialNumberContractEndDate')
                
                if contract_end_str:
                    # 날짜 형식 변환 (DD-MM-YYYY -> YYYY-MM-DD)
                    try:
                        contract_end_date = datetime.strptime(contract_end_str, '%d-%m-%Y').date()
                    except ValueError:
                        try:
                            contract_end_date = datetime.strptime(contract_end_str, '%Y-%m-%d').date()
                        except ValueError:
                            try:
                                contract_end_date = datetime.fromisoformat(contract_end_str.replace('Z', '+00:00')).date()
                            except ValueError:
                                messages.error(request, f'API 응답 날짜 형식 파싱 실패: {contract_end_str}')
                                config.last_test_result = f"실패: 날짜 형식 파싱 오류 - {contract_end_str}"
                                config.last_test_date = timezone.now()
                                config.save()
                                return redirect('netapp_api_management')

                    config.last_test_serial = test_serial
                    config.last_test_date = timezone.now()
                    config.last_test_result = json.dumps(result_data, indent=2, ensure_ascii=False)
                    config.save()
                    messages.success(request, f'API 테스트 성공! 시리얼: {test_serial}, 계약 종료일: {contract_end_date.strftime("%Y-%m-%d")}')
                else:
                    config.last_test_result = json.dumps(result_data, indent=2, ensure_ascii=False)
                    config.last_test_date = timezone.now()
                    config.save()
                    messages.warning(request, f'API 호출은 성공했지만 계약 종료일 정보가 없습니다. 시리얼: {test_serial}')
                
            except Exception as e:
                messages.error(request, f'API 테스트 중 오류 발생: {str(e)}')
                config.last_test_result = f"오류: {str(e)}"
                config.last_test_date = timezone.now()
                config.save()
            
            return redirect('netapp_api_management')
    
    last_test_result_parsed = None
    if config.last_test_result:
        try:
            last_test_result_parsed = json.loads(config.last_test_result)
        except:
            last_test_result_parsed = config.last_test_result
    
    context = {
        'config': config,
        'last_test_result': last_test_result_parsed,
        'credential_days_left': config.credential_days_left(timezone.localdate()),
        'credential_warn_days': NetAppAPIConfig.CREDENTIAL_WARN_DAYS,
    }
    return render(request, 'installbase/netapp_api_management.html', context)


# 노드별 AutoSupport·위험. 전체 동기화와 매일 도는 가벼운 동기화(sync_active_iq_health)가 같이 쓴다.
ACTIVE_IQ_HEALTH_FIELDS = """
          latestAsup { generatedDate receivedDate subject type }
          recommendedOSVersion lastRebootTime
          systemFirmware { type currentVersion }
          autoSupportConfig { autoSupportStatus }
          risks(pageSize: 500) {
            totalCount
            risks {
              riskId severity impactArea category shortName riskDetail potentialImpact mitigationAction
              correctiveAction { url displayName }
            }
          }"""

ACTIVE_IQ_HEALTH_GRAPHQL_QUERY = """
query($clusterName: String) {
  clusters(clusterName: $clusterName) {
    clusters {
      name
      systems {
        ... on ONTAPSystem {
          hostName
          serialNumber
          %(health)s
        }
      }
    }
  }
}
""" % {'health': ACTIVE_IQ_HEALTH_FIELDS}

ACTIVE_IQ_CLUSTER_GRAPHQL_QUERY = """
query($clusterName: String) {
  clusters(clusterName: $clusterName) {
    cursor
    clusters {
      id
      name
      osVersion
      managementIPAddress
      __typename
      # AFX 공유 저장 영역(SAZ). 2026-11 현재 Active IQ는 AFX도 UnifiedONTAPCluster로 줘서 비어 온다. 오면 동기화 로그에 남는다
      ... on AFXCluster {
        capacity { physical { rawMarketingKiB usedKiB usablePerformanceTierKiB usedPerformanceTierKiB } logical { usedKiB } }
        storagePods { uuid name devices { totalCount } }
      }
      %(switches)s
      systems {
        ... on ONTAPSystem {
          hostName
          systemId
          platformType
          serialNumber
          osVersion
          contract {
            expiryDate
          }
          partner {
            serialNumber
          }
          %(health)s
          storageAggregates {
            aggregates {
              id
              name
              maxRaidSize
              capacity {
                allocatedKB
                physical {
                  usedAggregateKiB
                  usedCapacityPercentage
                }
              }
            }
          }
          storageVolumes {
            volumes {
              name
              capacity {
                availableKB
                sizeKB
              }
              usedCapacityPercentage
              aggregate {
                name
              }
            }
          }
          %(shelves)s
          shelvesSummary {
            shelfType
            count
            shelfModuleName
            firmware {
              currentVersion
            }
          }
          drivesSummary {
            driveModel
            driveType
            count
            firmware {
              currentVersion
            }
          }
          networkPorts {
            networkPorts {
              port
              type
              role
              link
              interfaceGroupOwner
              broadcastDomain
              ipspaceName
              speedOperationalMbps
              maxTransmissionUnitBytes
            }
          }
          portInterface {
            onboardPorts {
              portAddress
              portStatus
              operationalSpeedGbps
              portRole
              configuredProtocol
            }
            adapterCards {
              slotNumber
              adapterName
              ports {
                portAddress
                portStatus
                operationalSpeedGbps
                portRole
                configuredProtocol
              }
            }
          }
          adapterInterface {
            slots {
              slotNumber
              adapters {
                name
                marketingPartNumber
                ... on FibreChannelAdapter {
                  interfaces {
                    name
                    state
                  }
                }
              }
            }
          }
          cluster {
            vservers {
              name
              logicalInterfaces {
                name
                ipAddress
                status {
                  administrative
                  operation
                }
                serviceConfiguration {
                  dataProtocols
                }
                failoverConfiguration {
                  homePort
                  homeNode {
                    hostName
                  }
                  currentNode {
                    hostName
                  }
                  currentPort
                  failoverPolicy
                  isAutoRevertToHomeEnabled
                }
              }
            }
          }
        }
      }
    }
  }
}
"""
# 클러스터 네트워크 스위치(시리얼·IP·RCF). 실패하면 기본 쿼리로 다시 받으므로 기본 쿼리에는 넣지 않는다.
ACTIVE_IQ_SWITCH_FIELDS = 'switches { switchSerialNumber deviceName role model ipAddress versionInfo { fwVersion rcfVersion } }'
ACTIVE_IQ_CLUSTER_GRAPHQL_QUERY_BASE = ACTIVE_IQ_CLUSTER_GRAPHQL_QUERY % {'health': '', 'switches': '', 'shelves': SHELVES_FIELDS}
ACTIVE_IQ_CLUSTER_GRAPHQL_QUERY = ACTIVE_IQ_CLUSTER_GRAPHQL_QUERY % {'health': ACTIVE_IQ_HEALTH_FIELDS, 'switches': ACTIVE_IQ_SWITCH_FIELDS, 'shelves': SHELVES_FIELDS}


def _aiq_as_text(val):
    if val is None:
        return ''
    if isinstance(val, bool):
        return 'true' if val else 'false'
    return str(val)


def _pair_raw_ha_systems(raw_list):
    """hostName 순 정렬된 시스템 dict 리스트 → (node_a, node_b_or_None) 리스트. a는 항상 hostName이 앞선 노드."""
    used_indices = set()
    pairs = []
    serial_to_idx = {}
    for i, s in enumerate(raw_list):
        sn = _aiq_as_text(s.get('serialNumber'))
        if sn:
            serial_to_idx[sn] = i
    for i, s in enumerate(raw_list):
        if i in used_indices:
            continue
        ps = _aiq_as_text((s.get('partner') or {}).get('serialNumber'))
        j = serial_to_idx.get(ps) if ps else None
        if j is not None and j != i and j not in used_indices:
            other = raw_list[j]
            other_ps = _aiq_as_text((other.get('partner') or {}).get('serialNumber'))
            my_sn = _aiq_as_text(s.get('serialNumber'))
            if other_ps == my_sn or other_ps == '':
                if (raw_list[i].get('hostName') or '').lower() <= (raw_list[j].get('hostName') or '').lower():
                    ia, ib = i, j
                else:
                    ia, ib = j, i
                pairs.append((raw_list[ia], raw_list[ib]))
                used_indices.add(ia)
                used_indices.add(ib)
                continue
        pairs.append((s, None))
        used_indices.add(i)
    return pairs


def _aiq_number(value):
    """Active IQ 값은 문자열로 저장되므로 계산할 때 숫자로 되돌린다."""
    try:
        return float(str(value).replace(',', '').strip())
    except (TypeError, ValueError):
        return None


def _aiq_meter(value, root=False):
    percent = _aiq_number(value)
    bar = min(max(percent or 0, 0), 100)
    # root aggregate는 설계상 95% 안팎이라 경고로 칠하지 않는다.
    tone = 'root' if root else 'neg' if bar >= 90 else 'warn' if bar >= 80 else ''
    return {'percent': percent, 'bar': bar, 'tone': tone}


def _aiq_ha_summary(pair):
    """HA 패널 하나에 필요한 표시값을 노드 둘에서 모은다."""
    nodes = [node for node in (pair['node_a'], pair['node_b']) if node]
    drives = ha_drive_rows(nodes)
    aggregates, volumes, ports = [], [], []
    for node in nodes:
        for row in node.aggregates.all():
            root = 'root' in (row.name or '').lower()
            aggregates.append({'row': row, 'host': node.host_name, 'root': root, **_aiq_meter(row.used_capacity_percentage, root)})
        for row in node.volumes.all():
            volumes.append({'row': row, 'host': node.host_name, **_aiq_meter(row.used_capacity_percentage)})
        rows = [
            {'row': row, 'up': (row.port_status or '').lower().endswith('up')}
            for row in node.port_interfaces.all()
        ]
        ports.append({'host': node.host_name, 'rows': rows, 'up': sum(1 for item in rows if item['up'])})
    aggregates.sort(key=lambda item: (item['root'], -(item['percent'] or 0), item['row'].name or ''))
    volumes.sort(key=lambda item: (item['row'].name or '').lower())
    return {
        **pair,
        'aggregates': aggregates,
        'volumes': volumes,
        'ports': ports,
        'drives': drives,
        'shelves': list(pair['node_a'].shelves.all()),
        'disk_total': sum(row['count'] for row in drives),
        'allocated': sum(_aiq_number(item['row'].allocated_kb) or 0 for item in aggregates),
        # usedAggregateKiB는 allocatedKB보다 큰 값이 와서 API의 사용률을 용량으로 가중한다.
        # 사용률이 비어 있는 Aggregate와 95%로 고정되는 root는 평균에서 뺀다.
        'known': [
            ((_aiq_number(item['row'].allocated_kb) or 0), item['percent'])
            for item in aggregates if item['percent'] is not None and not item['root']
        ],
    }


def _pair_db_ha_systems(systems_iterable):
    """ActiveIQSystem 쿼리셋/리스트 → [{'node_a': s, 'node_b': s|None}, ...]"""
    lst = sorted(list(systems_iterable), key=lambda x: (x.host_name or '').lower())
    used = set()
    out = []
    serial_to_s = {s.serial_number: s for s in lst if s.serial_number}
    for s in lst:
        if s.id in used:
            continue
        ps = s.partner_serial
        if ps and ps in serial_to_s:
            other = serial_to_s[ps]
            if other.id != s.id and other.id not in used:
                a, b = (s, other) if (s.host_name or '').lower() <= (other.host_name or '').lower() else (other, s)
                out.append({'node_a': a, 'node_b': b})
                used.add(s.id)
                used.add(other.id)
                continue
        out.append({'node_a': s, 'node_b': None})
        used.add(s.id)
    return out


def _aiq_snapshot(cluster_row):
    """노드별 포트 연결 상태와 슬롯 카드. 동기화 전후를 비교해 바뀐 것을 기록하는 데 쓴다."""
    snap = {}
    for node in cluster_row.systems.prefetch_related('network_ports', 'port_interfaces'):
        key = (node.serial_number or '').strip().upper()
        if key:
            snap[key] = {'host': node.host_name or '', 'ports': {p['name']: p['up'] for p in aiq_node_ports(node)},
                         'slots': {x['slot']: (x.get('part') or ' / '.join(x.get('names') or []))[:200] for x in node.adapter_slots or []}}
    return snap


def _aiq_record_changes(cluster_row, before):
    """이전 동기화와 비교해 포트 연결(UP↔DOWN)과 슬롯 카드가 바뀐 것을 남긴다.
    한쪽에만 있는 포트는 비교하지 않는다(수집 항목이 늘거나 Active IQ가 일부만 보낸 경우 오탐이 된다)."""
    rows = []
    for key, new in _aiq_snapshot(cluster_row).items():
        old = before.get(key)
        if not old:
            continue
        common = dict(cluster_name=cluster_row.cluster_name[:100], host_name=new['host'][:100], serial_number=key[:100])
        for name, up in new['ports'].items():
            if name in old['ports'] and old['ports'][name] != up:
                rows.append(ActiveIQChange(kind='port_up' if up else 'port_down', target=name[:50],
                                           before='UP' if old['ports'][name] else 'DOWN', after='UP' if up else 'DOWN', **common))
        if old['slots'] and new['slots']:  # 어느 한쪽이 비어 있으면 슬롯 정보를 못 받은 것이다
            for slot in sorted(set(old['slots']) | set(new['slots']), key=lambda x: int(x) if x.isdigit() else 999):
                was, now = old['slots'].get(slot, ''), new['slots'].get(slot, '')
                if was != now:
                    kind = 'slot_added' if not was else 'slot_removed' if not now else 'slot_changed'
                    rows.append(ActiveIQChange(kind=kind, target=f'Slot {slot}'[:50], before=was, after=now, **common))
    ActiveIQChange.objects.bulk_create(rows)
    return len(rows)


def _aiq_bulk_save(pending):
    """모아 둔 Active IQ 행을 표마다 한 번에 저장한다. Active IQ 표는 변경 이력 대상이 아니라 저장 신호가 없어도 된다."""
    for model, rows in pending.items():
        model.objects.bulk_create(rows, batch_size=500)


def _active_iq_persist_lifs(srow, sys_dict):
    """LIF는 클러스터 단위로 동일하므로 첫 노드에만 저장."""
    pending = defaultdict(list)
    cl = sys_dict.get('cluster') or {}
    for vidx, vs in enumerate(cl.get('vservers') or []):
        if not isinstance(vs, dict):
            continue
        vs_name = _aiq_as_text(vs.get('name'))
        for li in vs.get('logicalInterfaces') or []:
            if not isinstance(li, dict):
                continue
            st = li.get('status') or {}
            sc = li.get('serviceConfiguration') or {}
            dp = sc.get('dataProtocols')
            if isinstance(dp, list):
                dp_str = ', '.join(_aiq_as_text(x) for x in dp)
            elif dp is None:
                dp_str = ''
            else:
                dp_str = _aiq_as_text(dp)
            fc = li.get('failoverConfiguration') or {}
            hn = fc.get('homeNode') or {}
            cn = fc.get('currentNode') or {}
            pending[ActiveIQLogicalInterface].append(ActiveIQLogicalInterface(
                system=srow,
                vserver_index=vidx,
                vserver_name=vs_name,
                name=_aiq_as_text(li.get('name')),
                ip_address=_aiq_as_text(li.get('ipAddress')),
                admin_status=_aiq_as_text(st.get('administrative')),
                operation_status=_aiq_as_text(st.get('operation')),
                data_protocols=dp_str,
                home_port=_aiq_as_text(fc.get('homePort')),
                home_node=_aiq_as_text(hn.get('hostName')),
                current_node=_aiq_as_text(cn.get('hostName')),
                current_port=_aiq_as_text(fc.get('currentPort')),
                failover_policy=_aiq_as_text(fc.get('failoverPolicy')),
                auto_revert_to_home=_aiq_as_text(fc.get('isAutoRevertToHomeEnabled')),
            ))
    _aiq_bulk_save(pending)


def _dedupe_cluster_lifs(cluster_obj):
    """구버전 중복 행이 있어도 화면에 한 번만 보이도록 키로 정렬·중복 제거."""
    rows = list(
        ActiveIQLogicalInterface.objects.filter(system__cluster=cluster_obj).order_by(
            'vserver_name', 'name', 'ip_address', 'id'
        )
    )
    seen = set()
    out = []
    for row in rows:
        key = (row.vserver_name, row.name, row.ip_address)
        if key in seen:
            continue
        seen.add(key)
        out.append(row)
    out.sort(key=lambda r: ((r.vserver_name or '').lower(), (r.name or '').lower()))
    return out


def _ontap_version_key(value):
    """'9.16.1P7' → (9, 16, 1, 7). 숫자가 없으면 빈 튜플."""
    return tuple(int(n) for n in re.findall(r'\d+', value or ''))


def aiq_node_status(node):
    """노드 카드에 보여 줄 ONTAP 권장 버전과 마지막 재부팅."""
    current, recommended = (node.os_version or '').strip(), (node.recommended_os_version or '').strip()
    behind = bool(current and recommended and _ontap_version_key(current) < _ontap_version_key(recommended))
    reboot = timezone.localtime(node.last_reboot_at) if node.last_reboot_at else None
    return {
        'version': current, 'recommended': recommended, 'behind': behind,
        'reboot': reboot.strftime('%Y.%m.%d') if reboot else '',
        'uptime_days': (timezone.localdate() - reboot.date()).days if reboot else None,
    }


PORT_KINDS = ('Cluster Network', 'HA Network', 'Data Network', 'Management', 'NVMe Storage', 'SAS', 'FC', '기타', '미사용')
# Active IQ는 FC 카드당 첫 포트(1a)만 보고한다. 부품번호로 포트 수를 알면 나머지를 '미보고'로 채워 그린다.
FC_CARD_PORTS = {'X1133A': 2, 'X1135A': 2, 'X60143A': 4}


def _aiq_fill_fc_ports(node, ports):
    names = {p['name'] for p in ports}
    for slot in node.adapter_slots or []:
        count = FC_CARD_PORTS.get(slot.get('part'))
        if not count or not any(p['kind'] == 'FC' and p['name'] == f"{slot['slot']}a" for p in ports):
            continue
        for letter in 'abcd'[:count]:
            name = f"{slot['slot']}{letter}"
            if name not in names:
                ports.append({'name': name, 'role': '', 'speed': '', 'up': False, 'kind': 'FC', 'unreported': True})
    fc = sorted((p for p in ports if p['kind'] == 'FC'), key=lambda p: (len(p['name']), p['name']))
    return [p for p in ports if p['kind'] != 'FC'] + fc


def _aiq_port_kind(name, role, protocol, in_network):
    """포트 상자의 묶음 이름. 프로토콜(SAS·FC)을 먼저 보고, 다음으로 ONTAP 역할을 본다.
    역할이 없고 네트워크 목록에도 없는 이더넷 카드 포트는 NVMe Shelf 연결 포트다."""
    protocol, role = (protocol or '').upper(), (role or '').lower()
    if 'SAS' in protocol:
        return 'SAS'
    if 'FC' in protocol or 'FIBRE' in protocol:
        return 'FC'
    if role == 'cluster':
        return 'Cluster Network'
    if role in ('mgmt', 'node_mgmt', 'node-mgmt'):
        return 'Management'
    if role == 'data':
        return 'Data Network'
    if not in_network and protocol in ('', 'ETHERNET') and (name or '').startswith('e'):
        return 'NVMe Storage'
    return '기타'


def aiq_shelf_summary(rows, details=(), internal_bays=False):
    """장비 상세 'Shelf' 표의 [모델, 수량, 모듈 · 펌웨어] 행.
    Shelf별 상세가 있으면 모델·수량은 그것으로 센다(요약은 일부 모델을 빠뜨린다). 모듈·펌웨어는 요약에서 같은 모델 것을 붙인다.
    상세가 아직 없으면 요약의 수량을 쓴다(그것도 없으면 None)."""
    def norm(name):
        return (name or '').upper().replace('_', '-')
    module_fw = {}
    for row in rows:
        text = ' · '.join(filter(None, (row.shelf_module_name, row.firmware_version)))
        if text and text not in module_fw.setdefault(norm(row.shelf_type), []):
            module_fw[norm(row.shelf_type)].append(text)
    shelves = [d for d in details if not (internal_bays and d.shelf_id == '00')]
    if shelves:
        counts = Counter(d.model or '모델 미상' for d in shelves)
        return [[model, count, ', '.join(module_fw.get(norm(model), []))] for model, count in sorted(counts.items())]
    merged = {}
    for row in rows:
        key = row.shelf_type
        merged[key] = None if row.shelf_count is None and merged.get(key) is None else (merged.get(key) or 0) + (row.shelf_count or 0)
    return [[model, count, ', '.join(module_fw.get(norm(model), []))] for model, count in merged.items()]


def aiq_node_ports(node):
    """노드의 물리 포트. 네트워크 포트 목록(메인보드 포함)을 기준으로 하고, 카드·메인보드 포트 목록의 속도·프로토콜을 같은 이름 포트에 덧붙인다.
    네트워크 목록에 없는 카드 포트(SAS·FC·NVMe Shelf 연결 포트)는 뒤에 붙인다. 메인보드의 이더넷 포트가 네트워크 목록에 없으면(e0S 등 내부 포트) 뺀다."""
    def gbps(value):
        return '' if str(value or '').strip() in ('', '0', '0.0') else str(value).strip()

    def card_row(row):
        return {'name': row.port_address, 'role': row.port_role, 'speed': gbps(row.operational_speed_gbps),
                'up': (row.port_status or '').lower().endswith('up') or (row.port_status or '').upper() == 'ONLINE',
                'kind': _aiq_port_kind(row.port_address, row.port_role, row.protocol, False)}

    cards = {row.port_address: row for row in node.port_interfaces.all()}
    physical = [row for row in node.network_ports.all() if (row.port_type or '').upper() == 'PHYSICAL']
    if not physical:
        return _aiq_fill_fc_ports(node, [card_row(row) for row in cards.values()])
    # 카드를 FC로 바꾼 뒤에도 Active IQ 네트워크 목록에는 그 슬롯의 옛 이더넷 포트(e3a…)가 DOWN으로 남는다. 카드 목록에 없으면 뺀다.
    fc_slots = {row.slot_number for row in cards.values() if row.protocol == 'FC'} - {'0'}
    ports = []
    for row in physical:
        card = cards.get(row.port)
        stale = re.fullmatch(r'e(\d+)[a-z]', row.port or '')
        if not card and stale and stale.group(1) in fc_slots:
            continue
        mbps = _aiq_number(row.speed_mbps)
        role = (row.role or '').lower()
        role = 'mgmt' if role == 'node_mgmt' else role or (card.port_role if card else '')
        ports.append({'name': row.port, 'role': role,
                      'speed': (gbps(card.operational_speed_gbps) if card else '') or (f'{mbps / 1000:g}' if mbps else ''),
                      'up': (row.link or '').upper() == 'UP',
                      # Active IQ에는 관리자 down 여부가 없다. 도메인·ifgrp·클러스터에 묶인 포트만 '써야 하는 포트'로 본다
                      'used': bool(row.broadcast_domain or row.interface_group) or role == 'cluster',
                      'kind': _aiq_port_kind(row.port, role, card.protocol if card else '', True)})
    names = {row.port for row in physical}
    for name, row in cards.items():
        if name in names or (row.slot_number == '0' and (row.protocol or 'ETHERNET') == 'ETHERNET'):
            continue
        ports.append(card_row(row))
    return _aiq_fill_fc_ports(node, ports)


def detail_active_iq(installbase, cluster_nodes):
    """장비 상세 화면에 함께 보여 줄 Active IQ 값. HA 세트와는 시리얼로 짝짓는다. 동기화 기록이 없으면 None."""
    from .templatetags.aiq_format import aiq_kib
    cluster = (
        ActiveIQCluster.objects.filter(cluster_name=(installbase.cluster_name or '').strip())
        .prefetch_related('systems__aggregates', 'systems__volumes', 'systems__shelves', 'systems__drives', 'systems__port_interfaces',
                          'systems__network_ports', 'systems__shelf_details')
        .first()
    )
    if not cluster:
        return None
    nodes_by_pk = {node.pk: node for node in cluster_nodes}

    def ifgroups(node):
        """노드의 ifgrp마다 소속 물리 포트와 그 위의 VLAN을 묶는다."""
        rows = list(node.network_ports.all())
        groups = []
        for grp in (row for row in rows if row.port_type == 'IF_GROUP'):
            groups.append({
                'name': grp.port, 'up': grp.link.upper() == 'UP', 'mtu': grp.mtu, 'role': grp.role,
                'members': [{'port': row.port, 'up': row.link.upper() == 'UP', 'speed': row.speed_mbps}
                            for row in rows if row.interface_group == grp.port],
                'vlans': [{'port': row.port, 'domain': row.broadcast_domain, 'up': row.link.upper() == 'UP'}
                          for row in rows if row.port_type == 'VLAN' and row.port.split('-')[0] == grp.port],
            })
        return groups

    def broadcast_domains(nodes):
        """클러스터 전체 노드의 포트를 broadcast domain별로 묶는다. ifgrp 소속 물리 포트는 domain이 없어 빠진다."""
        domains = {}
        for node in nodes:
            for row in node.network_ports.all():
                if not row.broadcast_domain:
                    continue
                item = domains.setdefault((row.ipspace, row.broadcast_domain), {
                    'name': row.broadcast_domain, 'ipspace': row.ipspace, 'mtu': set(), 'ports': []})
                if row.mtu:
                    item['mtu'].add(row.mtu)
                item['ports'].append({'node': node.host_name, 'serial': (node.serial_number or '').strip(), 'port': row.port,
                                      'type': row.port_type, 'up': row.link.upper() == 'UP'})
        return [{**item, 'mtu': ' / '.join(sorted(item['mtu']))}
                for item in sorted(domains.values(), key=lambda d: (d['ipspace'] != 'Default', d['ipspace'], d['name'].lower()))]
    serial_to_set = {}
    for node in cluster_nodes:
        for serial in (node.serial_number_1, node.serial_number_2):
            if serial:
                serial_to_set[serial.strip()] = node.pk
    sets, known, allocated_total, disk_total = {}, [], 0, 0
    shared = None
    if installbase.product_id and installbase.product.lineup == 'AFX':
        # AFX는 디스크·Shelf를 클러스터 전체가 함께 써서 어느 HA 탭에서든 클러스터 전체 값을 보여 준다
        systems = list(cluster.systems.all())
        shared_drives = ha_drive_rows(systems, shared=True)
        shared = {'drives': shared_drives, 'disks': sum(row['count'] for row in shared_drives),
                  'shelves': aiq_shelf_summary(next((list(s.shelves.all()) for s in systems if s.shelves.all()), []),
                                               list({d.shelf_id: d for s in systems for d in s.shelf_details.all()}.values()))}
    for pair in _pair_db_ha_systems(cluster.systems.all()):
        summary = _aiq_ha_summary(pair)
        if shared:
            summary['drives'], summary['disk_total'] = shared['drives'], shared['disks']
        nodes = [node for node in (pair['node_a'], pair['node_b']) if node]
        disks = summary['disk_total']
        allocated_total += summary['allocated']
        known += summary['known']
        disk_total += disks
        set_pk = next((serial_to_set[n.serial_number.strip()] for n in nodes if (n.serial_number or '').strip() in serial_to_set), None)
        if set_pk is None:
            continue
        kinds = controller_port_kinds(nodes_by_pk[set_pk].product)
        sets[set_pk] = {
            'aggregates': [{'name': item['row'].name, 'size': aiq_kib(item['row'].allocated_kb), 'percent': item['percent'], 'root': item['root']}
                           for item in summary['aggregates']],
            'allocated': aiq_kib(summary['allocated']) if summary['allocated'] else '',
            'disks': disks,
            'drives': [{'model': r['drive_model'], 'type': r['drive_type'], 'fw': r['firmware_version'], 'count': r['count']}
                       for r in summary['drives']],
            'shelves': shared['shelves'] if shared else aiq_shelf_summary(summary['shelves'], [d for node in nodes for d in node.shelf_details.all()],
                                                                          has_internal_bays(nodes_by_pk[set_pk])),
            'ports': {(node.serial_number or '').strip(): [{**p, 'kind': kinds.get(p['name'], p['kind'])} for p in aiq_node_ports(node)]
                      for node in nodes},
            'ifgrps': {(node.serial_number or '').strip(): ifgroups(node) for node in nodes},
            'nodes': {(node.serial_number or '').strip(): aiq_node_status(node) for node in nodes},
        }
    if shared:
        disk_total = shared['disks']  # HA마다 더하면 같은 디스크를 여러 번 센다
    known_size = sum(size for size, _ in known)
    volumes = sorted(
        ({'name': row.name, 'aggr': row.aggregate_name, 'node': system.host_name, 'size': aiq_kib(row.size_kb),
          'avail': aiq_kib(row.available_kb), 'percent': _aiq_number(row.used_capacity_percentage)}
         for system in cluster.systems.all() for row in system.volumes.all()),
        key=lambda row: (row['name'] or '').lower(),
    )
    lifs = [{'name': row.name, 'vserver': row.vserver_name, 'ip': row.ip_address, 'up': (row.operation_status or '').upper() == 'UP',
             'proto': row.data_protocols, 'home': f'{row.home_node} / {row.home_port}'.strip(' /'),
             'moved': bool(row.current_node and (row.current_node, row.current_port) != (row.home_node, row.home_port)),
             'failover': row.failover_policy} for row in _dedupe_cluster_lifs(cluster)]
    synced = timezone.localtime(cluster.synced_at) if cluster.synced_at else None
    return {
        'synced': synced.strftime('%Y.%m.%d %H:%M') if synced else '',
        'url': f"{reverse('active_iq_cluster_view')}?installbase={installbase.pk}",
        'sets': sets,
        'allocated': aiq_kib(allocated_total) if allocated_total else '',
        'used_percent': round(sum(size * pct for size, pct in known) / known_size) if known_size else None,
        'disks': disk_total,
        'volumes': volumes,
        'lifs': lifs,
        'domains': broadcast_domains(sorted(cluster.systems.all(), key=lambda node: (node.host_name or '').lower())),
    }


def _active_iq_read_token():
    token_file_path = '/srv/django/config/installbase/access_token'
    with open(token_file_path, 'r', encoding='utf-8') as token_file:
        token = token_file.read().strip()
    if not token:
        raise ValueError('access_token 파일이 비어 있습니다.')
    return token


def _active_iq_fetch_clusters(cluster_name, query=None):
    """Active IQ GraphQL 호출. 성공 시 (clusters_list, cursor, None), 실패 시 (None, None, error_message)."""
    if query is None:
        # AutoSupport·위험 필드 때문에 실패하면 기존 항목만으로 다시 받아 나머지 동기화는 지킨다
        result = _active_iq_fetch_clusters(cluster_name, ACTIVE_IQ_CLUSTER_GRAPHQL_QUERY)
        if result[2] and result[2] != '조회된 클러스터 정보가 없습니다.':
            return _active_iq_fetch_clusters(cluster_name, ACTIVE_IQ_CLUSTER_GRAPHQL_QUERY_BASE)
        return result
    try:
        auth_header = _active_iq_read_token()
        payload = {
            'query': query,
            'variables': {'clusterName': cluster_name},
        }
        response = requests.post(
            'https://gql.aiq.netapp.com/graphql',
            json=payload,
            headers={
                'Authorization': f'Bearer {auth_header}',
                'Content-Type': 'application/json',
                'Accept': 'application/json'
            },
            timeout=60,
        )
        if response.status_code != 200:
            body = response.text[:800] if response.text else ''
            msg = f'Active IQ API 호출 실패 (HTTP {response.status_code})'
            if body:
                msg += f' — {body}'
            return None, None, msg
        response_json = response.json()
        if response_json.get('errors'):
            first_error = response_json['errors'][0]
            return None, None, first_error.get('message') or 'GraphQL 오류가 발생했습니다.'
        top = (response_json.get('data') or {}).get('clusters') or {}
        cursor_val = top.get('cursor')
        clusters_list = top.get('clusters') or []
        if not clusters_list:
            return None, None, '조회된 클러스터 정보가 없습니다.'
        return clusters_list, cursor_val, None
    except Exception as exc:
        return None, None, f'Active IQ 조회 중 오류: {exc}'


def _aiq_datetime(value):
    from django.utils.dateparse import parse_datetime
    try:
        return parse_datetime(value) if value else None
    except (TypeError, ValueError):
        return None


def _active_iq_apply_health(srow, sys):
    """노드 한 대의 AutoSupport 상태·마지막 수신과 위험 목록을 반영한다. 응답에 해당 필드가 없으면 건드리지 않는다."""
    if 'latestAsup' not in sys and 'risks' not in sys:
        return
    asup = sys.get('latestAsup') or {}
    srow.asup_status = _aiq_as_text((sys.get('autoSupportConfig') or {}).get('autoSupportStatus'))[:20]
    # receivedDate는 비어 오는 경우가 많아 생성 시각으로 대신한다
    srow.asup_generated_at = _aiq_datetime(asup.get('receivedDate')) or _aiq_datetime(asup.get('generatedDate'))
    srow.asup_subject = _aiq_as_text(asup.get('subject'))
    srow.asup_type = _aiq_as_text(asup.get('type'))[:50]
    srow.recommended_os_version = _aiq_as_text(sys.get('recommendedOSVersion'))[:50]
    srow.last_reboot_at = _aiq_datetime(sys.get('lastRebootTime'))
    # 오래된 장비는 BMC 대신 SP 펌웨어가 온다. 어느 쪽이든 관리 보드 펌웨어 버전으로 쓴다.
    srow.bmc_version = _aiq_as_text((sys.get('systemFirmware') or {}).get('currentVersion')).strip()[:50]
    srow.health_synced_at = timezone.now()
    srow.save(update_fields=HEALTH_FIELDS)
    srow.risks.all().delete()
    order = ActiveIQRisk.SEVERITY_ORDER
    rows = []
    for risk in ((sys.get('risks') or {}).get('risks') or []):
        if not isinstance(risk, dict):
            continue
        severity = _aiq_as_text(risk.get('severity')).upper()
        fix = risk.get('correctiveAction') or {}
        fix = fix[0] if isinstance(fix, list) and fix else fix if isinstance(fix, dict) else {}
        rows.append(ActiveIQRisk(
            system=srow, risk_id=_aiq_as_text(risk.get('riskId'))[:50], severity=severity[:20],
            severity_rank=order.index(severity) if severity in order else 9,
            impact_area=_aiq_as_text(risk.get('impactArea'))[:30], category=_aiq_as_text(risk.get('category')),
            short_name=_aiq_as_text(risk.get('shortName')), detail=_aiq_as_text(risk.get('riskDetail')),
            potential_impact=_aiq_as_text(risk.get('potentialImpact')), mitigation_action=_aiq_as_text(risk.get('mitigationAction'))[:30],
            corrective_name=_aiq_as_text(fix.get('displayName')), corrective_url=_aiq_as_text(fix.get('url')),
        ))
    ActiveIQRisk.objects.bulk_create(rows)


HEALTH_FIELDS = ('asup_status', 'asup_generated_at', 'asup_subject', 'asup_type', 'recommended_os_version',
                 'last_reboot_at', 'bmc_version', 'health_synced_at')


def _aiq_keep_health(srow, old, risks):
    """AutoSupport 필드 없이 다시 받은 노드에 이전 AutoSupport 값과 위험 목록을 옮긴다(수신 기록 없음으로 보이지 않게)."""
    for field in HEALTH_FIELDS:
        setattr(srow, field, getattr(old, field))
    srow.save(update_fields=HEALTH_FIELDS)
    for risk in risks:
        risk.pk, risk.system = None, srow
    ActiveIQRisk.objects.bulk_create(risks)


def _aiq_split_switch_name(name):
    """'krgsn_..._ClusterSW_01(FDO292114GA)' → ('krgsn_..._ClusterSW_01', 'FDO292114GA')"""
    match = re.match(r'^(.*?)\s*\(([^()]+)\)\s*$', name or '')
    return (match.group(1).strip(), match.group(2).strip()) if match else ((name or '').strip(), '')


def _aiq_switch_value(value):
    """Active IQ가 가린 값(cii_encrypt/...)이나 'No RCF version found.' 같은 안내 문구는 값으로 쓰지 않는다."""
    text = _aiq_as_text(value).strip()
    return '' if text.lower().startswith(('cii_encrypt', 'no rcf')) else text


def _active_iq_persist_switches(cluster_row, switches):
    cluster_row.switches.all().delete()
    rows = []
    for item in switches or []:
        if not isinstance(item, dict):
            continue
        name, serial_in_name = _aiq_split_switch_name(_aiq_as_text(item.get('deviceName')))
        version = item.get('versionInfo') or {}
        rows.append(ActiveIQSwitch(
            cluster=cluster_row, device_name=name[:255],
            serial_number=(_aiq_switch_value(item.get('switchSerialNumber')) or _aiq_switch_value(serial_in_name))[:100],
            model=_aiq_as_text(item.get('model'))[:100], role=_aiq_as_text(item.get('role'))[:50],
            ip_address=_aiq_switch_value(item.get('ipAddress'))[:100], fw_version=_aiq_switch_value(version.get('fwVersion')),
            rcf_version=_aiq_switch_value(version.get('rcfVersion'))[:255],
        ))
    ActiveIQSwitch.objects.bulk_create(rows)
    _active_iq_fill_switches(cluster_row)


def _aiq_match_switch(aiq_switches, name, serial):
    """등록 스위치 한 대(이름·시리얼)에 해당하는 Active IQ 스위치. 시리얼이 우선이고 없으면 이름으로 찾는다."""
    serial, name = (serial or '').strip().upper(), (name or '').strip().lower()
    return (next((a for a in aiq_switches if serial and a.serial_number.strip().upper() == serial), None)
            or next((a for a in aiq_switches if name and a.device_name.strip().lower() == name), None))


def _active_iq_fill_switches(cluster_row):
    """이 클러스터에 연결된 등록 스위치의 빈 칸(시리얼·관리 IP·적용 RCF)만 Active IQ 값으로 채운다. 적힌 값은 덮어쓰지 않는다."""
    aiq_switches = list(cluster_row.switches.all())
    if not aiq_switches:
        return
    switch_ids = InstallBase.objects.filter(
        cluster_name=cluster_row.cluster_name, deleted_at__isnull=True, is_switch_connected=True, cluster_switch__isnull=False
    ).values_list('cluster_switch_id', flat=True)
    for switch in ClusterSwitch.objects.filter(pk__in=set(switch_ids), deleted_at__isnull=True):
        changed, rcfs = [], set()
        for m in ('1', '2'):
            found = _aiq_match_switch(aiq_switches, getattr(switch, f'switch_name_{m}'), getattr(switch, f'serial_number_{m}'))
            if not found:
                continue
            rcfs.add(found.rcf_version)
            for field, value in ((f'serial_number_{m}', found.serial_number), (f'ip_address_{m}', found.ip_address)):
                if value and not (getattr(switch, field) or '').strip():
                    setattr(switch, field, value[:switch._meta.get_field(field).max_length or 255])
                    changed.append(field)
        rcf = next(iter(rcfs)) if len(rcfs) == 1 else ''
        if rcf and not (switch.rcf_file_name or '').strip():
            switch.rcf_file_name = rcf[:255]
            changed.append('rcf_file_name')
        if changed:
            switch.save(update_fields=changed)


_SLOT_LINE = re.compile(r'^\s*(slot\s*\d+\s*[A-Za-z]*\s*:|X\d+[A-Z]*\s*:)', re.I)


def _aiq_controller_slots_text(slots, current):
    """Active IQ 슬롯 목록을 상세 화면이 읽는 "slot 1: X1148A 이름" 줄로 바꾼다. 슬롯 줄이 아닌 메모 줄은 뒤에 그대로 둔다."""
    # Active IQ가 파트 번호를 안 주는 어댑터는, 사람이 이미 파트 번호를 적어 둔 줄이 있으면 그 줄을 그대로 둔다
    kept = {m.group(1): line.strip() for line in (current or '').splitlines()
            if (m := re.match(r'\s*slot\s*(\d+)\s*[A-Za-z]*\s*:\s*([^\s:]+)', line, re.I)) and m.group(2) != '-'}
    lines = [(not x['part'] and kept.get(x['slot'])) or f"slot {x['slot']}: {x['part'] or '-'} {' / '.join(x['names'])}".rstrip() for x in slots]
    memo = [line for line in (current or '').splitlines() if line.strip() and not _SLOT_LINE.match(line)]
    return '\n'.join(lines + memo).strip()


def _active_iq_update_versions(cluster_row):
    """같은 클러스터의 장비 정보 ONTAP 버전(HA 단위, Node 1 우선)·컨트롤러 슬롯과 노드별 BMC 버전을 Active IQ 노드 값으로 맞춘다. 노드는 시리얼로 찾는다."""
    nodes = {(s.serial_number or '').strip().upper(): s for s in cluster_row.systems.all() if (s.serial_number or '').strip()}
    if not nodes:
        return
    for ib in InstallBase.objects.filter(cluster_name=cluster_row.cluster_name, deleted_at__isnull=True):
        found = [nodes.get((getattr(ib, f'serial_number_{m}') or '').strip().upper()) for m in ('1', '2')]
        changed = []
        values = [('ontap_version', next(((n.os_version or '').strip() for n in found if n and (n.os_version or '').strip()), ''))]
        values += [(f'bmc_version_{m}', (n.bmc_version or '').strip() if n else '') for m, n in zip(('1', '2'), found)]
        for field, value in values:
            if value and value[:50] != (getattr(ib, field) or '').strip():
                setattr(ib, field, value[:50])
                changed.append(field)
        slots = next((n.adapter_slots for n in found if n and n.adapter_slots), None)
        if slots:
            text = _aiq_controller_slots_text(slots, ib.controller_slots)
            if text != (ib.controller_slots or '').strip():
                ib.controller_slots = text
                changed.append('controller_slots')
        if changed:
            ib.save(update_fields=changed + ['updated_at'])


def aiq_switch_mismatches(switch):
    """등록 스위치와 Active IQ 보고값이 다른 항목. 연결 점검 목록에 그대로 붙인다."""
    names = InstallBase.objects.filter(
        Q(cluster_switch=switch) | Q(storage_switch=switch), deleted_at__isnull=True
    ).values_list('cluster_name', flat=True)
    aiq_switches = list(ActiveIQSwitch.objects.filter(cluster__cluster_name__in={(n or '').strip() for n in names}))
    if not aiq_switches:
        return []
    issues, rcfs = [], set()
    norm = lambda v: ' '.join((v or '').split()).lower()
    for m in ('1', '2'):
        name, serial = getattr(switch, f'switch_name_{m}'), getattr(switch, f'serial_number_{m}')
        found = _aiq_match_switch(aiq_switches, name, serial)
        if not found:
            issues.append({'level': 'warning', 'message': f'Switch #{m}({name or serial or "이름 없음"})를 Active IQ 스위치 목록에서 찾지 못했습니다.'})
            continue
        rcfs.add(norm(found.rcf_version))
        for label, ours, theirs in (('이름', name, found.device_name), ('시리얼', serial, found.serial_number),
                                    ('관리 IP', getattr(switch, f'ip_address_{m}'), found.ip_address)):
            if (ours or '').strip() and theirs and norm(ours) != norm(theirs):
                issues.append({'level': 'warning', 'message': f'Switch #{m} {label}: 등록 {ours} / Active IQ {theirs}'})
    ours_rcf = norm(switch.rcf_file_name)
    if ours_rcf and len(rcfs) == 1 and next(iter(rcfs)) and ours_rcf != next(iter(rcfs)):
        theirs = next(a.rcf_version for a in aiq_switches if norm(a.rcf_version) in rcfs)
        issues.append({'level': 'warning', 'message': f'적용 RCF: 등록 {switch.rcf_file_name} / Active IQ {theirs}'})
    return issues


def _active_iq_persist(cluster_name, clusters_payload, cursor_value='', install_base=None):
    """GraphQL clusters 배열의 첫 클러스터를 DB에 반영(기존 하위 행 삭제 후 재생성)."""
    if not clusters_payload:
        return False, '저장할 클러스터 데이터가 없습니다.'
    cdata = clusters_payload[0]
    if not isinstance(cdata, dict):
        return False, '클러스터 데이터 형식이 올바르지 않습니다.'

    raw_list = [s for s in (cdata.get('systems') or []) if isinstance(s, dict)]
    raw_list.sort(key=lambda x: (x.get('hostName') or '').lower())
    ha_pairs_raw = _pair_raw_ha_systems(raw_list)

    with transaction.atomic():
        cluster_row, _ = ActiveIQCluster.objects.update_or_create(
            cluster_name=cluster_name,
            defaults={
                'install_base': install_base,
                'external_id': _aiq_as_text(cdata.get('id')),
                'display_name': _aiq_as_text(cdata.get('name')),
                'os_version': _aiq_as_text(cdata.get('osVersion')),
                'management_ip_address': _aiq_as_text(cdata.get('managementIPAddress')),
                'cursor_value': _aiq_as_text(cursor_value),
            },
        )
        before = _aiq_snapshot(cluster_row)
        # 노드 행을 지우고 다시 만드므로, AutoSupport 필드 없이 받은 날(기본 쿼리)에 쓸 이전 값과 위험을 시리얼별로 붙잡아 둔다
        old_health = {s.serial_number: (s, list(s.risks.all())) for s in cluster_row.systems.prefetch_related('risks')}
        cluster_row.systems.all().delete()
        pending = defaultdict(list)  # 노드 하위 표(포트·애그리게이트 등)는 모아 두었다가 한 번에 저장한다
        if 'switches' in cdata:  # 기본 쿼리로 다시 받은 경우에는 기존 스위치 기록을 그대로 둔다
            _active_iq_persist_switches(cluster_row, cdata.get('switches'))

        srow_by_serial = {}
        for sys in raw_list:
            partner = sys.get('partner') or {}
            contract = sys.get('contract') or {}
            srow = ActiveIQSystem.objects.create(
                cluster=cluster_row,
                host_name=_aiq_as_text(sys.get('hostName')),
                system_id=_aiq_as_text(sys.get('systemId')),
                platform_type=_aiq_as_text(sys.get('platformType')),
                serial_number=_aiq_as_text(sys.get('serialNumber')),
                os_version=_aiq_as_text(sys.get('osVersion')),
                partner_serial=_aiq_as_text(partner.get('serialNumber')),
                contract_expiry=_aiq_as_text(contract.get('expiryDate')),
            )
            sn = _aiq_as_text(sys.get('serialNumber'))
            if sn:
                srow_by_serial[sn] = srow
            if 'latestAsup' in sys or 'risks' in sys:
                _active_iq_apply_health(srow, sys)
            elif sn in old_health:
                _aiq_keep_health(srow, *old_health[sn])

            sa = sys.get('storageAggregates') or {}
            for ag in sa.get('aggregates') or []:
                if not isinstance(ag, dict):
                    continue
                cap = ag.get('capacity') or {}
                phys = cap.get('physical') or {}
                pending[ActiveIQAggregate].append(ActiveIQAggregate(
                    system=srow,
                    external_aggregate_id=_aiq_as_text(ag.get('id')),
                    name=_aiq_as_text(ag.get('name')),
                    max_raid_size=_aiq_as_text(ag.get('maxRaidSize')),
                    allocated_kb=_aiq_as_text(cap.get('allocatedKB')),
                    used_aggregate_kib=_aiq_as_text(phys.get('usedAggregateKiB')),
                    used_capacity_percentage=_aiq_as_text(phys.get('usedCapacityPercentage')),
                ))

            sv = sys.get('storageVolumes') or {}
            for vol in sv.get('volumes') or []:
                if not isinstance(vol, dict):
                    continue
                agn = vol.get('aggregate') or {}
                capv = vol.get('capacity') or {}
                pending[ActiveIQVolume].append(ActiveIQVolume(
                    system=srow,
                    name=_aiq_as_text(vol.get('name')),
                    size_kb=_aiq_as_text(capv.get('sizeKB')),
                    available_kb=_aiq_as_text(capv.get('availableKB')),
                    used_capacity_percentage=_aiq_as_text(vol.get('usedCapacityPercentage')),
                    aggregate_name=_aiq_as_text(agn.get('name')),
                ))

            pi = sys.get('portInterface') or {}
            # 메인보드 포트는 슬롯 '0'으로 넣는다(A400 메인보드 SAS 0a~0d처럼 네트워크 목록에 없는 포트가 있다)
            onboard = [{'slotNumber': '0', 'ports': pi.get('onboardPorts') or []}]
            seen_ports = set()
            for card in onboard + (pi.get('adapterCards') or []):
                if not isinstance(card, dict):
                    continue
                for port in card.get('ports') or []:
                    if not isinstance(port, dict):
                        continue
                    pending[ActiveIQPortInterface].append(ActiveIQPortInterface(
                        system=srow,
                        slot_number=_aiq_as_text(card.get('slotNumber')),
                        adapter_name=_aiq_as_text(card.get('adapterName')),
                        port_address=_aiq_as_text(port.get('portAddress')),
                        port_status=_aiq_as_text(port.get('portStatus')),
                        operational_speed_gbps=_aiq_as_text(port.get('operationalSpeedGbps')),
                        port_role=_aiq_as_text(port.get('portRole')),
                        protocol=_aiq_as_text(port.get('configuredProtocol')).upper(),
                    ))
                    seen_ports.add(_aiq_as_text(port.get('portAddress')))
            slots = []
            for slot in (sys.get('adapterInterface') or {}).get('slots') or []:
                no = _aiq_as_text((slot or {}).get('slotNumber')).strip()
                adapters = [a for a in (slot or {}).get('adapters') or [] if isinstance(a, dict)]
                names = list(dict.fromkeys(_aiq_as_text(a.get('name')).strip() for a in adapters if _aiq_as_text(a.get('name')).strip()))
                # FC 포트는 카드 목록에 없고 FC 어댑터에만 있다(메인보드 FC 포함). 이더넷 겸용(CNA) 카드는 같은 포트가 e2a로 이미 있으면 뺀다.
                for adapter in adapters:
                    for fc in adapter.get('interfaces') or []:
                        name = _aiq_as_text((fc or {}).get('name')).strip()
                        if not name or name in seen_ports or f'e{name}' in seen_ports:
                            continue
                        seen_ports.add(name)
                        pending[ActiveIQPortInterface].append(ActiveIQPortInterface(system=srow, slot_number=no, adapter_name=_aiq_as_text(adapter.get('name')),
                                                             port_address=name, port_status=_aiq_as_text(fc.get('state')), protocol='FC'))
                if not no or no == '0' or not adapters:  # 0은 메인보드
                    continue
                part = next((_aiq_as_text(a.get('marketingPartNumber')).strip() for a in adapters if _aiq_as_text(a.get('marketingPartNumber')).strip()), '')
                slots.append({'slot': no, 'part': part, 'names': names})
            slots.sort(key=lambda x: int(x['slot']) if x['slot'].isdigit() else 999)
            if slots:
                ActiveIQSystem.objects.filter(pk=srow.pk).update(adapter_slots=slots)
            for port in (sys.get('networkPorts') or {}).get('networkPorts') or []:
                if not isinstance(port, dict):
                    continue
                pending[ActiveIQNetworkPort].append(ActiveIQNetworkPort(
                    system=srow,
                    port=_aiq_as_text(port.get('port')),
                    port_type=_aiq_as_text(port.get('type')),
                    role=_aiq_as_text(port.get('role')),
                    link=_aiq_as_text(port.get('link')),
                    # 소속 ifgrp는 'a0a*'처럼 오며 *는 표시용이라 뗀다.
                    interface_group=_aiq_as_text(port.get('interfaceGroupOwner')).rstrip('*'),
                    broadcast_domain=_aiq_as_text(port.get('broadcastDomain')),
                    ipspace=_aiq_as_text(port.get('ipspaceName')),
                    speed_mbps=_aiq_as_text(port.get('speedOperationalMbps')),
                    mtu=_aiq_as_text(port.get('maxTransmissionUnitBytes')),
                ))

        if raw_list:
            first_sn = _aiq_as_text(raw_list[0].get('serialNumber'))
            if first_sn in srow_by_serial:
                _active_iq_persist_lifs(srow_by_serial[first_sn], raw_list[0])

        done_shelf_serials = set()
        raid_cache = []

        def fetch_raid():
            # shortcut: 트랜잭션 안에서 한 번 더 조회한다(Shelf 정보 없는 쌍이 있는 클러스터만, 실측 7곳). 늘어나면 트랜잭션 밖으로 뺀다
            if not raid_cache:
                found, _cursor, raid_err = _active_iq_fetch_clusters(cluster_name, RAID_DEVICES_QUERY)
                raid_cache.append([] if raid_err else [s for s in (found[0].get('systems') or []) if isinstance(s, dict)])
            return raid_cache[0]
        shelf_pairs = []  # (노드 시리얼들, Shelf 실제값) — 저장이 끝난 뒤 장비 Shelf 구성에 반영한다
        for node_a, node_b in ha_pairs_raw:
            canon_sn = _aiq_as_text(node_a.get('serialNumber'))
            if not canon_sn or canon_sn in done_shelf_serials:
                continue
            done_shelf_serials.add(canon_sn)
            if node_b:
                done_shelf_serials.add(_aiq_as_text(node_b.get('serialNumber')))
            srow = srow_by_serial.get(canon_sn)
            if not srow:
                continue
            if 'shelves' in node_a:
                pair_serials = [canon_sn, _aiq_as_text((node_b or {}).get('serialNumber'))]
                units = pair_shelves(node_a, node_b) or fallback_units(node_a, node_b, [s for s in pair_serials if s], fetch_raid)
                pending[ActiveIQShelfDetail].extend(detail_rows(srow, units))
                shelf_pairs.append((pair_serials, units))
            for sh in node_a.get('shelvesSummary') or []:
                if not isinstance(sh, dict):
                    continue
                fw = sh.get('firmware') or {}
                pending[ActiveIQShelf].append(ActiveIQShelf(
                    system=srow,
                    shelf_type=_aiq_as_text(sh.get('shelfType')),
                    shelf_module_name=_aiq_as_text(sh.get('shelfModuleName')),
                    firmware_version=_aiq_as_text(fw.get('currentVersion')),
                    shelf_count=int(_aiq_number(sh.get('count')) or 0) or None,
                ))
            # drivesSummary는 노드별 몫만 주므로 HA 수량은 두 노드를 더해야 실제 장착 수량이 된다.
            drive_rows = {}
            for node in (node_a, node_b):
                for dr in (node or {}).get('drivesSummary') or []:
                    if not isinstance(dr, dict):
                        continue
                    key = (
                        _aiq_as_text(dr.get('driveModel')),
                        _aiq_as_text(dr.get('driveType')),
                        _aiq_as_text((dr.get('firmware') or {}).get('currentVersion')),
                    )
                    drive_rows[key] = drive_rows.get(key, 0) + int(_aiq_number(dr.get('count')) or 0)
            for (drive_model, drive_type, firmware_version), count in drive_rows.items():
                pending[ActiveIQDrive].append(ActiveIQDrive(
                    system=srow,
                    drive_model=drive_model,
                    drive_type=drive_type,
                    count=str(count),
                    firmware_version=firmware_version,
                ))
        _aiq_bulk_save(pending)
        _aiq_record_changes(cluster_row, before)
    sync_installbase_shelves(shelf_pairs)
    _active_iq_update_versions(cluster_row)

    return True, None


@login_required
def active_iq_cluster_view(request):
    """DB에 저장된 Active IQ 클러스터 정보 조회 화면."""
    installbase_pk = request.GET.get('installbase')
    cluster_name = request.GET.get('cluster_name', '').strip()
    ib = None

    if installbase_pk:
        ib = get_object_or_404(InstallBase.objects.filter(deleted_at__isnull=True), pk=installbase_pk)
        if not ib.active_iq_enabled:
            messages.warning(request, '이 장비는 Active IQ 연동이 비활성화되어 있습니다.')
            return redirect('installbase_detail', pk=ib.pk)
        cluster_name = (ib.cluster_name or '').strip()

    if not cluster_name:
        messages.error(request, '클러스터 정보를 찾을 수 없습니다.')
        return redirect('installbase_list')

    cluster_obj = (
        ActiveIQCluster.objects.filter(cluster_name=cluster_name)
        .select_related('install_base')
        .prefetch_related(
            'systems__aggregates',
            'systems__volumes',
            'systems__shelves',
            'systems__drives',
            'systems__port_interfaces',
        )
        .first()
    )

    ha_pairs = []
    lif_deduped = []
    totals = {}
    if cluster_obj:
        ha_pairs = [_aiq_ha_summary(pair) for pair in _pair_db_ha_systems(cluster_obj.systems.all())]
        lif_deduped = _dedupe_cluster_lifs(cluster_obj)
        allocated = sum(pair['allocated'] for pair in ha_pairs)
        known = [row for pair in ha_pairs for row in pair['known']]
        known_size = sum(size for size, _ in known)
        totals = {
            'nodes': sum(2 if pair['node_b'] else 1 for pair in ha_pairs),
            'allocated': allocated,
            'used_percent': round(sum(size * percent for size, percent in known) / known_size) if known_size else None,
            'disks': sum(pair['disk_total'] for pair in ha_pairs),
            'volumes': sum(len(pair['volumes']) for pair in ha_pairs),
        }

    return render(
        request,
        'installbase/active_iq_cluster_view.html',
        {
            'cluster_name': cluster_name,
            'installbase_pk': int(installbase_pk) if installbase_pk and str(installbase_pk).isdigit() else None,
            'cluster_obj': cluster_obj,
            'ha_pairs': ha_pairs,
            'lif_deduped': lif_deduped,
            'totals': totals,
        },
    )


@login_required
@require_http_methods(['POST'])
def active_iq_cluster_view_update(request):
    """Active IQ GraphQL 조회 후 DB 갱신."""
    ib_pk = request.POST.get('installbase')
    if not ib_pk:
        messages.error(request, '장비 정보가 필요합니다.')
        return redirect('installbase_list')
    ib = get_object_or_404(InstallBase.objects.filter(deleted_at__isnull=True), pk=ib_pk)
    if not ib.active_iq_enabled:
        messages.error(request, 'Active IQ 연동이 비활성화된 장비입니다.')
        return redirect('installbase_detail', pk=ib.pk)

    cluster_name = (ib.cluster_name or '').strip()
    if not cluster_name:
        messages.error(request, '클러스터명이 없습니다.')
        return redirect('installbase_detail', pk=ib.pk)

    clusters_list, cursor_val, err = _active_iq_fetch_clusters(cluster_name)
    if err:
        messages.error(request, err)
        return redirect(f"{reverse('active_iq_cluster_view')}?installbase={ib.pk}")

    ok, err2 = _active_iq_persist(cluster_name, clusters_list, cursor_val or '', ib)
    if not ok:
        messages.error(request, err2 or '저장에 실패했습니다.')
    else:
        messages.success(request, 'Active IQ 클러스터 정보를 동기화했습니다.')

    if request.POST.get('next') == 'detail':
        return redirect('installbase_detail', pk=ib.pk)
    return redirect(f"{reverse('active_iq_cluster_view')}?installbase={ib.pk}")


def signup(request):
    """회원 가입"""
    from django.contrib.auth.forms import UserCreationForm
    from django.contrib.auth import login
    
    if request.method == 'POST':
        form = UserCreationForm(request.POST)
        if form.is_valid():
            user = form.save()
            # 추가 필드 저장
            if 'last_name' in request.POST:
                user.last_name = request.POST['last_name']
            if 'first_name' in request.POST:
                user.first_name = request.POST['first_name']
            if 'email' in request.POST:
                user.email = request.POST['email']
            # 계정 신청은 관리자가 사용자 관리에서 활성화해야 쓸 수 있다
            user.is_active = False
            user.save()
            messages.success(request, '계정 신청이 접수됐습니다. 관리자가 승인하면 로그인할 수 있습니다.')
            return redirect('login')
    else:
        form = UserCreationForm()
    
    return render(request, 'registration/signup.html', {
        'form': form
    })


@login_required
def profile_settings(request):
    """로그인 사용자의 기본 정보와 비밀번호를 관리한다."""
    action = request.POST.get('action') if request.method == 'POST' else ''
    profile_form = SelfProfileForm(
        request.POST if action == 'profile' else None,
        user=request.user,
    )
    password_form = PasswordChangeForm(
        request.user,
        request.POST if action == 'password' else None,
    )
    if action == 'profile' and profile_form.is_valid():
        profile_form.save()
        messages.success(request, '프로필을 수정했습니다.')
        return redirect('profile_settings')
    if action == 'password' and password_form.is_valid():
        user = password_form.save()
        update_session_auth_hash(request, user)
        messages.success(request, '비밀번호를 변경했습니다.')
        return redirect('profile_settings')
    return render(request, 'account/profile_settings.html', {
        'profile_form': profile_form,
        'password_form': password_form,
    })


@user_passes_test(is_admin, login_url='/')
def user_management(request):
    User = get_user_model()
    query = (request.GET.get('q') or '').strip()
    missing_profile_ids = User.objects.filter(profile__isnull=True).values_list('pk', flat=True)
    UserProfile.objects.bulk_create(
        [UserProfile(user_id=user_id) for user_id in missing_profile_ids], ignore_conflicts=True
    )
    users = User.objects.select_related('profile').order_by('-is_active', 'last_name', 'first_name', 'username')
    if query:
        users = users.filter(
            Q(username__icontains=query) | Q(last_name__icontains=query)
            | Q(first_name__icontains=query) | Q(email__icontains=query)
        )
    rank_usage = dict(
        UserProfile.objects.values_list('user_rank').annotate(total=Count('pk'))
    )
    ranks = list(UserRank.objects.all())
    rank_names = {rank.code: rank.name for rank in ranks}
    for rank in ranks:
        rank.user_count = rank_usage.get(rank.code, 0)
    for account in users:
        account.profile._rank_display = rank_names.get(
            account.profile.user_rank, account.profile.user_rank
        )
    return render(request, 'account/user_management.html', {
        'users': users,
        'query': query,
        'active_count': User.objects.filter(is_active=True).count(),
        'staff_count': User.objects.filter(is_staff=True, is_active=True).count(),
        'ranks': ranks,
        'rank_form': UserRankForm(),
    })


@user_passes_test(is_admin, login_url='/')
@require_http_methods(['POST'])
def user_rank_create(request):
    form = UserRankForm(request.POST)
    if form.is_valid():
        rank = form.save()
        messages.success(request, f'{rank.name} 직급을 추가했습니다.')
    else:
        for errors in form.errors.values():
            for error in errors:
                messages.error(request, error)
    return redirect('user_management')


@user_passes_test(is_admin, login_url='/')
@require_http_methods(['POST'])
def user_rank_delete(request, pk):
    rank = get_object_or_404(UserRank, pk=pk)
    if rank.code == 'researcher':
        messages.error(request, '기본 직급인 연구원은 삭제할 수 없습니다.')
    elif UserProfile.objects.filter(user_rank=rank.code).exists():
        messages.error(request, f'{rank.name} 직급을 사용 중인 사용자가 있어 삭제할 수 없습니다.')
    else:
        name = rank.name
        rank.delete()
        messages.success(request, f'{name} 직급을 삭제했습니다.')
    return redirect('user_management')


@user_passes_test(is_admin, login_url='/')
def managed_user_create(request):
    form = ManagedUserCreationForm(request.POST or None, actor=request.user)
    if request.method == 'POST' and form.is_valid():
        user = form.save()
        messages.success(request, f'{user.username} 계정을 생성했습니다.')
        return redirect('managed_user_edit', pk=user.pk)
    return render(request, 'account/managed_user_form.html', {
        'form': form, 'target_user': None, 'password_form': None,
    })


@user_passes_test(is_admin, login_url='/')
def managed_user_edit(request, pk):
    User = get_user_model()
    target = get_object_or_404(User.objects.select_related('profile'), pk=pk)
    if target.is_superuser and not request.user.is_superuser:
        raise PermissionDenied
    action = request.POST.get('action') if request.method == 'POST' else ''
    form = ManagedUserUpdateForm(
        request.POST if action == 'account' else None,
        instance=target,
        actor=request.user,
    )
    password_form = SetPasswordForm(
        target,
        request.POST if action == 'password' else None,
    )
    if action == 'account' and form.is_valid():
        if target.is_superuser and not form.cleaned_data.get('is_active', True):
            active_superusers = User.objects.filter(is_superuser=True, is_active=True).exclude(pk=target.pk)
            if not active_superusers.exists():
                form.add_error('is_active', '마지막 활성 최고 관리자는 비활성화할 수 없습니다.')
        if not form.errors:
            user = form.save()
            if form.cleaned_data['is_resigned']:
                user.is_active = False
                user.save(update_fields=['is_active'])
            messages.success(request, f'{user.username} 계정 정보를 수정했습니다.')
            return redirect('managed_user_edit', pk=user.pk)
    if action == 'password' and password_form.is_valid():
        password_form.save()
        messages.success(request, f'{target.username} 계정의 비밀번호를 재설정했습니다.')
        return redirect('managed_user_edit', pk=target.pk)
    otp_devices = list(devices_for_user(target, confirmed=None))
    if action == 'otp_reset':
        # OTP 앱과 백업 코드를 모두 지운다. 다음 로그인 때 RequireOTPMiddleware가 새 등록 화면으로 보낸다
        for device in otp_devices:
            device.delete()
        messages.success(request, f'{target.username} 계정의 OTP를 초기화했습니다. 다음 로그인 때 새로 등록합니다.')
        return redirect('managed_user_edit', pk=target.pk)
    return render(request, 'account/managed_user_form.html', {
        'form': form, 'target_user': target, 'password_form': password_form,
        'otp_registered': any(d.confirmed for d in otp_devices),
    })


@user_passes_test(is_admin, login_url='/')
def hardware_model_rules(request):
    query = (request.GET.get('q') or '').strip()
    status = request.GET.get('status', 'active')
    product_filter = Q(device_type='controller')
    switch_filter = Q()
    if status == 'archived':
        product_filter &= Q(is_active=False)
        switch_filter &= Q(is_active=False)
    elif status != 'all':
        status = 'active'
        product_filter &= Q(is_active=True)
        switch_filter &= Q(is_active=True)
    if query:
        product_filter &= Q(model_name__icontains=query) | Q(lineup__icontains=query)
        switch_filter &= Q(model_name__icontains=query)
    products = list(Product.objects.filter(product_filter).annotate(
        install_count=Count('installbase', distinct=True),
        shelf_count=Count('installed_shelves', distinct=True),
    ).order_by('lineup', 'model_name', 'pk'))
    for product in products:
        product.usage_count = product.install_count + product.shelf_count
    switch_models = list(SwitchModel.objects.filter(switch_filter).annotate(
        member1_count=Count('switches_1', distinct=True),
        member2_count=Count('switches_2', distinct=True),
    ).order_by('model_name', 'pk'))
    for switch_model in switch_models:
        switch_model.usage_count = switch_model.member1_count + switch_model.member2_count
    shelf_filter = Q(device_type='shelf', is_active=False) if status == 'archived' else Q(device_type='shelf') if status == 'all' else Q(device_type='shelf', is_active=True)
    if query:
        shelf_filter &= Q(model_name__icontains=query)
    shelves = list(Product.objects.filter(shelf_filter).annotate(usage_count=Count('installed_shelves', distinct=True)).order_by('model_name', 'pk'))
    return render(request, 'hardware_model_rules.html', {
        'products': products,
        'shelves': shelves,
        'active_shelves': Product.objects.filter(device_type='shelf', is_active=True).order_by('model_name'),
        'switch_models': switch_models,
        'query': query,
        'status': status,
        'active_products': Product.objects.filter(device_type='controller', is_active=True).order_by('lineup', 'model_name'),
        'active_switch_models': SwitchModel.objects.filter(is_active=True).order_by('model_name'),
    })


def _part_usage(parts):
    """파트마다 RMA·내장 디스크·Shelf 디스크에서 쓰인 수."""
    ids = [part.pk for part in parts]
    counts = defaultdict(int)
    for model in (RMA, InternalDisk, ShelfDisk):
        for part_id, n in model.objects.filter(part_id__in=ids).values_list('part_id').annotate(n=Count('pk')):
            counts[part_id] += n
    return counts


@user_passes_test(is_admin, login_url='/')
def part_list(request):
    query = (request.GET.get('q') or '').strip()
    category = request.GET.get('category', '')
    parts = Part.objects.all()
    if query:
        parts = parts.filter(Q(part_number__icontains=query) | Q(part_type__icontains=query) | Q(description__icontains=query))
    if category:
        parts = parts.filter(category=category)
    page = Paginator(parts.order_by('category', 'part_type', 'part_number'), 30).get_page(request.GET.get('page'))
    counts = dict(Part.objects.values_list('category').annotate(n=Count('pk')))
    usage = _part_usage(page.object_list)
    for part in page.object_list:
        part.usage_count = usage.get(part.pk, 0)
    return render(request, 'part_list.html', {
        'page': page, 'query': query, 'category': category, 'total': Part.objects.count(),
        'categories': [(value, label, counts.get(value, 0)) for value, label in PartForm.CATEGORY_CHOICES],
    })


def _part_form_page(request, part=None):
    form = PartForm(request.POST or None, instance=part)
    if request.method == 'POST' and form.is_valid():
        saved = form.save()
        messages.success(request, f'{saved.part_number} 파트를 {"수정" if part else "등록"}했습니다.')
        return redirect('part_list')
    used = _part_usage([part]).get(part.pk, 0) if part else 0
    return render(request, 'part_form.html', {'form': form, 'object': part, 'usage_count': used,
                                              'part_types': sorted(set(Part.objects.values_list('part_type', flat=True)) - {''})})


@user_passes_test(is_admin, login_url='/')
def part_create(request):
    return _part_form_page(request)


@user_passes_test(is_admin, login_url='/')
def part_update(request, pk):
    return _part_form_page(request, get_object_or_404(Part, pk=pk))


@user_passes_test(is_admin, login_url='/')
@require_http_methods(['POST'])
def part_delete(request, pk):
    part = get_object_or_404(Part, pk=pk)
    used = _part_usage([part]).get(part.pk, 0)
    if used:
        messages.error(request, f'{part.part_number}는 RMA·디스크 {used}건에서 쓰고 있어 삭제할 수 없습니다. 파트 넘버나 설명을 수정해서 쓰세요.')
        return redirect('part_update', pk=part.pk)
    part.delete()
    messages.success(request, f'{part.part_number} 파트를 삭제했습니다.')
    return redirect('part_list')


RULE_KIND_LABELS = {'controller': '컨트롤러', 'shelf': 'Shelf'}


@user_passes_test(is_admin, login_url='/')
def product_hardware_rule_create(request, device_type='controller'):
    form = (ShelfHardwareRuleForm if device_type == 'shelf' else ProductHardwareRuleCreateForm)(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        product = form.save()
        messages.success(request, f'{product.model_name} {RULE_KIND_LABELS[device_type]} 규칙을 등록했습니다.')
        return redirect('hardware_model_rules')
    return render(request, 'hardware_rule_form.html', {
        'form': form, 'object': None, 'kind': device_type, 'is_create': True,
    })


@user_passes_test(is_admin, login_url='/')
def product_hardware_rule_update(request, pk, device_type='controller'):
    product = get_object_or_404(Product, pk=pk, device_type=device_type)
    form = (ShelfHardwareRuleForm if device_type == 'shelf' else ProductHardwareRuleForm)(request.POST or None, instance=product)
    if request.method == 'POST' and form.is_valid():
        form.save()
        messages.success(request, f'{product.model_name} 하드웨어 규칙을 저장했습니다.')
        return redirect('hardware_model_rules')
    return render(request, 'hardware_rule_form.html', {'form': form, 'object': product, 'kind': device_type})


@user_passes_test(is_admin, login_url='/')
@require_http_methods(['POST'])
def product_hardware_rule_delete(request, pk, device_type='controller'):
    product = get_object_or_404(Product, pk=pk, device_type=device_type)
    product.is_active = False
    product.deleted_at = timezone.now()
    product.save(update_fields=['is_active', 'deleted_at'])
    messages.success(request, f'{product.model_name} {RULE_KIND_LABELS[device_type]} 규칙을 보관했습니다. 기존 장비 데이터는 유지됩니다.')
    return redirect('hardware_model_rules')


@user_passes_test(is_admin, login_url='/')
@require_http_methods(['POST'])
def product_hardware_rule_restore(request, pk, device_type='controller'):
    product = get_object_or_404(Product, pk=pk, device_type=device_type)
    product.is_active = True
    product.deleted_at = None
    product.save(update_fields=['is_active', 'deleted_at'])
    messages.success(request, f'{product.model_name} {RULE_KIND_LABELS[device_type]} 규칙을 복구했습니다.')
    return redirect(f"{reverse('hardware_model_rules')}?status=archived")


@user_passes_test(is_admin, login_url='/')
@require_http_methods(['POST'])
def product_hardware_rule_merge(request, pk, device_type='controller'):
    source = get_object_or_404(Product, pk=pk, device_type=device_type)
    target = get_object_or_404(Product, pk=request.POST.get('target_id'), device_type=device_type, is_active=True)
    if source.pk == target.pk:
        messages.error(request, '같은 모델로 병합할 수 없습니다.')
        return redirect('hardware_model_rules')
    with transaction.atomic():
        moved_devices = source.installbase_set.update(product=target)
        moved_shelves = source.installed_shelves.update(product=target)
        source.is_active = False
        source.deleted_at = timezone.now()
        source.save(update_fields=['is_active', 'deleted_at'])
        ChangeLog.objects.create(
            actor=request.user, action='update', model_name='장비 모델 병합',
            object_id=str(source.pk), object_label=f'{source} → {target}',
            changes={'target_id': target.pk, 'moved_devices': moved_devices, 'moved_shelves': moved_shelves},
        )
    messages.success(request, f'{source.model_name}을(를) {target.model_name}(으)로 병합했습니다. 장비 {moved_devices}대, Shelf {moved_shelves}개의 참조를 이전했습니다.')
    return redirect('hardware_model_rules')


@user_passes_test(is_admin, login_url='/')
def switch_hardware_rule_create(request):
    form = SwitchHardwareRuleCreateForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        switch_model = form.save()
        messages.success(request, f'{switch_model.model_name} 스위치 규칙을 등록했습니다.')
        return redirect('hardware_model_rules')
    return render(request, 'hardware_rule_form.html', {
        'form': form, 'object': None, 'kind': 'switch', 'is_create': True,
    })


@user_passes_test(is_admin, login_url='/')
def switch_hardware_rule_update(request, pk):
    switch_model = get_object_or_404(SwitchModel, pk=pk)
    form = SwitchHardwareRuleForm(request.POST or None, instance=switch_model)
    if request.method == 'POST' and form.is_valid():
        form.save()
        messages.success(request, f'{switch_model.model_name} 포트 규칙을 저장했습니다.')
        return redirect('hardware_model_rules')
    return render(request, 'hardware_rule_form.html', {'form': form, 'object': switch_model, 'kind': 'switch'})


@user_passes_test(is_admin, login_url='/')
@require_http_methods(['POST'])
def switch_hardware_rule_delete(request, pk):
    switch_model = get_object_or_404(SwitchModel, pk=pk)
    switch_model.is_active = False
    switch_model.deleted_at = timezone.now()
    switch_model.save(update_fields=['is_active', 'deleted_at'])
    messages.success(request, f'{switch_model.model_name} 스위치 규칙을 보관했습니다. 기존 스위치 데이터는 유지됩니다.')
    return redirect('hardware_model_rules')


@user_passes_test(is_admin, login_url='/')
@require_http_methods(['POST'])
def switch_hardware_rule_restore(request, pk):
    switch_model = get_object_or_404(SwitchModel, pk=pk)
    switch_model.is_active = True
    switch_model.deleted_at = None
    switch_model.save(update_fields=['is_active', 'deleted_at'])
    messages.success(request, f'{switch_model.model_name} 스위치 규칙을 복구했습니다.')
    return redirect(f"{reverse('hardware_model_rules')}?status=archived")


@user_passes_test(is_admin, login_url='/')
@require_http_methods(['POST'])
def switch_hardware_rule_merge(request, pk):
    source = get_object_or_404(SwitchModel, pk=pk)
    target = get_object_or_404(SwitchModel, pk=request.POST.get('target_id'), is_active=True)
    if source.pk == target.pk:
        messages.error(request, '같은 모델로 병합할 수 없습니다.')
        return redirect('hardware_model_rules')
    with transaction.atomic():
        moved_1 = source.switches_1.update(switch_model_1=target)
        moved_2 = source.switches_2.update(switch_model_2=target)
        source.is_active = False
        source.deleted_at = timezone.now()
        source.save(update_fields=['is_active', 'deleted_at'])
        ChangeLog.objects.create(
            actor=request.user, action='update', model_name='스위치 모델 병합',
            object_id=str(source.pk), object_label=f'{source} → {target}',
            changes={'target_id': target.pk, 'moved_switch_references': moved_1 + moved_2},
        )
    messages.success(request, f'{source.model_name}을(를) {target.model_name}(으)로 병합했습니다. 스위치 참조 {moved_1 + moved_2}개를 이전했습니다.')
    return redirect('hardware_model_rules')


@login_required
def idc_locations_ajax(request):
    """선택한 고객사의 IDC 목록과 주소 반환"""
    customer_id = request.GET.get("customer_id")
    country = request.GET.get("country", '').strip().upper()

    if not customer_id:
        return JsonResponse({"locations": []})

    locations = IDCLocation.objects.filter(
        customer_id=customer_id, is_active=True,
    ).select_related('customer').order_by("name", "pk")
    if country:
        locations = locations.filter(country=country)

    data = [
        {
            "id": location.id,
            "name": location.name,
            "label": str(location),
            "address": location.address or "",
            "detail": location.detail or "",
            "country": location.country or "",
        }
        for location in locations
    ]

    return JsonResponse({"locations": data})
