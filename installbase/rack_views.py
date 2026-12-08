import hashlib
import json
from functools import lru_cache
from io import BytesIO

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Count, Max, Prefetch, Q
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from .models import Customer, IDCLocation, InstallBase, InstallBaseShelf, ClusterSwitch, Rack, RackLayout, RackPlacement
from .health_checks import rack_layout_health


def _rack_preview_color(seed, item_type):
    if item_type == 'blank':
        return '#168eea'
    if item_type == 'switch':
        return '#0ea5e9'
    palette = ('#00a8cc', '#d9a900', '#d946ef', '#22c55e', '#f43f5e', '#3b82f6', '#f97316', '#8b5cf6')
    digest = hashlib.sha1((seed or item_type).encode('utf-8')).digest()
    return palette[digest[0] % len(palette)]


@lru_cache(maxsize=256)
def _render_rack_preview(space_number, total_u, rows, target_asset_id):
    from PIL import Image, ImageDraw, ImageFont

    width, height = 360, 520
    image = Image.new('RGB', (width, height), '#eef3f8')
    draw = ImageDraw.Draw(image)
    regular_path = '/usr/share/fonts/google-noto-cjk/NotoSansCJK-Regular.ttc'
    bold_path = '/usr/share/fonts/google-noto-cjk/NotoSansCJK-Bold.ttc'
    try:
        title_font = ImageFont.truetype(bold_path, 18)
        unit_font = ImageFont.truetype(regular_path, 9)
        device_font = ImageFont.truetype(bold_path, 10)
    except OSError:
        title_font = unit_font = device_font = ImageFont.load_default()

    draw.rounded_rectangle((10, 8, width - 10, height - 8), radius=16, fill='#0f172a')
    draw.text((24, 18), str(space_number)[:24], font=title_font, fill='#f8fafc')
    height_label = f'{total_u}U'
    label_width = draw.textbbox((0, 0), height_label, font=title_font)[2]
    draw.text((width - 24 - label_width, 18), height_label, font=title_font, fill='#cbd5e1')

    rack_left, rack_top, rack_right, rack_bottom = 52, 55, width - 24, height - 22
    draw.rectangle((rack_left, rack_top, rack_right, rack_bottom), fill='#111827', outline='#64748b', width=3)
    unit_height = (rack_bottom - rack_top) / max(1, total_u)
    for unit in range(1, total_u + 1):
        y = rack_bottom - unit * unit_height
        draw.line((rack_left, round(y), rack_right, round(y)), fill='#334155', width=1)
        if unit == 1 or unit == total_u or unit % 5 == 0:
            draw.text((20, round(y + unit_height / 2 - 5)), f'U{unit}', font=unit_font, fill='#cbd5e1')

    for item_type, start_u, height_u, label, cluster, asset_id in rows:
        end_u = start_u + height_u - 1
        top = round(rack_bottom - end_u * unit_height)
        bottom = round(rack_bottom - (start_u - 1) * unit_height)
        color = _rack_preview_color(cluster or label, item_type)
        highlighted = bool(target_asset_id and asset_id == target_asset_id)
        draw.rounded_rectangle(
            (rack_left + 3, top + 1, rack_right - 3, max(top + 3, bottom - 1)),
            radius=2, fill=color, outline='#fde047' if highlighted else '#e2e8f0', width=4 if highlighted else 1,
        )
        if bottom - top >= 11:
            text = str(label or item_type)[:34]
            draw.text((rack_left + 9, top + max(1, (bottom - top - 10) / 2)), text, font=device_font, fill='#ffffff')

    output = BytesIO()
    image.save(output, format='PNG', optimize=True)
    return output.getvalue()


def rack_preview_rows(rack):
    placements = RackPlacement.objects.filter(rack=rack).select_related(
        'asset__product', 'switch__switch_model_1', 'switch__switch_model_2',
        'shelf__product', 'shelf__install_base',
    )
    rows = []
    for placement in placements:
        if placement.asset_id:
            item_type, label = 'asset', placement.asset.product.model_name
            cluster, asset_id = placement.asset.cluster_name or '', placement.asset_id
        elif placement.shelf_id:
            item_type, label = 'shelf', placement.shelf.product.model_name
            cluster, asset_id = placement.shelf.install_base.cluster_name or '', 0
        elif placement.switch_id:
            item_type = 'switch'
            models = [model.model_name for model in (placement.switch.switch_model_1, placement.switch.switch_model_2) if model]
            label, cluster, asset_id = ' / '.join(dict.fromkeys(models)) or 'Switch', '', 0
        else:
            item_type, label, cluster, asset_id = 'blank', placement.blank_note, '', 0
        rows.append((item_type, placement.start_u, placement.height_u, label, cluster, asset_id))
    return tuple(rows)


@login_required
def rack_preview_image(request, pk):
    rack = get_object_or_404(Rack, pk=pk)
    try:
        target_asset_id = int(request.GET.get('asset', ''))
    except (TypeError, ValueError):
        target_asset_id = 0
    rows = rack_preview_rows(rack)
    signature = hashlib.sha256(repr((rack.space_number, rack.total_u, rows, target_asset_id)).encode()).hexdigest()
    etag = f'"{signature}"'
    if request.headers.get('If-None-Match') == etag:
        response = HttpResponse(status=304)
    else:
        png = _render_rack_preview(rack.space_number or rack.name, rack.total_u, rows, target_asset_id)
        response = HttpResponse(png, content_type='image/png')
        response['Content-Length'] = len(png)
    response['ETag'] = etag
    response['Cache-Control'] = 'private, max-age=60, stale-while-revalidate=300'
    return response


def _placement_integer(value):
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ValueError('정수로 입력하세요.')
    return int(value)


def _asset_nodes(asset):
    """Rack에 놓는 단위. 노드마다 섀시가 따로인 모델(AFX)은 입력된 노드별('1', '2'), 그 밖에는 HA 한 덩어리('')."""
    if not asset.places_per_node:
        return ('',)
    return ('1',) + (('2',) if asset.node_name_2 or asset.serial_number_2 else ())


def _asset_names(asset, node=''):
    """(표시 이름, 시리얼). node가 있으면 그 노드 것만."""
    members = (node,) if node else ('1', '2')
    names = [getattr(asset, f'node_name_{m}') for m in members]
    serials = [getattr(asset, f'serial_number_{m}') for m in members]
    label = ' / '.join(name for name in names if name) or (f'{asset.cluster_name} Node {node}' if node else asset.cluster_name)
    return label, ' / '.join(number for number in serials if number)


def _controller_rack_details(asset, node=''):
    label, serial = _asset_names(asset, node)
    details = [
        ['모델', ' · '.join(filter(None, [asset.product.model_name, asset.ontap_version]))],
        ['노드 이름', label if (node or asset.node_name_1 or asset.node_name_2) else ''],
        ['시리얼 번호', serial],
    ]
    disk_summary = ' / '.join(
        f'{disk.part.part_number} x {disk.quantity}EA'
        for disk in sorted(asset.internal_disks.all(), key=lambda item: item.part.part_number)
    )
    if disk_summary:
        details.append(['장착 디스크', disk_summary])
    return details


def _shelf_connected_nodes(shelf):
    return ' / '.join(filter(None, [shelf.install_base.node_name_1, shelf.install_base.node_name_2]))


def _shelf_rack_details(shelf, disk_summary):
    # 수량은 장착 디스크(모델 x 장수)로 보이므로 따로 두지 않는다
    return [['Shelf ID', shelf.shelf_id], ['시리얼 번호', shelf.serial_number], ['장착 디스크', disk_summary]]


def _switch_item(switch, member):
    sides = ('1', '2') if member in ('pair', 'legacy') else (member,)
    units = []
    for side in sides:
        model = getattr(switch, f'switch_model_{side}')
        units.append({'label': getattr(switch, f'switch_name_{side}') or f'스위치 #{side}',
                      'serial': getattr(switch, f'serial_number_{side}') or '',
                      'model': model.model_name if model else 'Switch',
                      'image': model.front_image.url if model and model.front_image else '',
                      'back_image': model.back_image.url if model and model.back_image else '',
                      'unit_height': model.unit_height if model else 1})
    item = {'item_type': 'switch', 'id': switch.pk, 'switch_member': member,
            'label': ' / '.join(unit['label'] for unit in units),
            'model': ' / '.join(dict.fromkeys(unit['model'] for unit in units)),
            'serial': ' / '.join(unit['serial'] for unit in units if unit['serial']),
            'cluster': switch.get_switch_type_display(), 'image': units[0]['image'], 'back_image': units[0]['back_image'],
            'unit_height': 1 if member == 'pair' else units[0]['unit_height'],
            'legacy': member == 'legacy'}
    item['details'] = [
        ['모델', item['model']],
        ['장비 이름', item['label']], ['시리얼', item['serial']],
        ['버전', ' / '.join(getattr(switch, f'switch_version_{side}') for side in sides if getattr(switch, f'switch_version_{side}'))],
    ]
    if member in ('1', '2'):
        item['label'] = f"#{member} · {item['label']}"
    if member == 'pair':
        item.update(twin_units=units, note='트윈레일 · 2대 / 1U')
    if member == 'legacy':
        item['label'] += ' · 기존 세트 (위치 전환 필요)'
    return item


def _switch_members(switch):
    if switch.is_twin_rack_pair:
        return ['pair']
    return [side for side in ('1', '2') if any(getattr(switch, f'{field}_{side}')
            for field in ('switch_model', 'switch_name', 'serial_number'))]


def _switch_conflicts(member):
    return [member, 'pair', 'legacy'] if member in ('1', '2') else ['1', '2', 'pair', 'legacy']


def _refresh_switch_locations(switch_ids):
    switches = ClusterSwitch.objects.filter(pk__in=switch_ids).prefetch_related(
        Prefetch('rack_placements', queryset=RackPlacement.objects.filter(rack__deleted_at__isnull=True).select_related('rack')))
    for switch in switches:
        summary = ' / '.join(f"{position['label']}: {position['position']}" for position in switch.rack_positions if position['rack_id'])
        ClusterSwitch.objects.filter(pk=switch.pk).update(rack_space=summary[:100])


def _archive_racks(racks):
    switch_ids = set()
    for rack in racks:
        placements = list(rack.placements.select_related('asset', 'switch'))
        rack.archived_placements = [{
            'asset_id': row.asset_id, 'asset_node': row.asset_node, 'switch_id': row.switch_id,
            'switch_member': row.switch_member, 'shelf_id': row.shelf_id,
            'blank_note': row.blank_note, 'start_u': row.start_u, 'height_u': row.height_u,
        } for row in placements]
        for row in placements:
            if row.asset_id:
                InstallBase.objects.filter(pk=row.asset_id).update(rack_space='')
            if row.switch_id:
                switch_ids.add(row.switch_id)
        rack.placements.all().delete()
        rack.deleted_at = timezone.now()
        rack.save(update_fields=['archived_placements', 'deleted_at', 'updated_at'])
    _refresh_switch_locations(switch_ids)


def _delete_racks(racks):
    # 보관하지 않고 지운다. 장비 위치 글자·스위치 위치 정리는 보관과 같고, 빈 구성도도 함께 지운다
    _archive_racks(racks)
    layout_ids = {rack.layout_id for rack in racks if rack.layout_id}
    Rack.objects.filter(pk__in=[rack.pk for rack in racks]).delete()
    RackLayout.objects.filter(pk__in=layout_ids, racks__isnull=True).delete()


def _restore_racks(racks):
    restored_switches = set()
    for rack in racks:
        for row in rack.archived_placements or []:
            placement = RackPlacement(
                rack=rack, asset_id=row.get('asset_id'), asset_node=row.get('asset_node', ''), switch_id=row.get('switch_id'),
                switch_member=row.get('switch_member', ''), shelf_id=row.get('shelf_id'),
                blank_note=row.get('blank_note', ''), start_u=row['start_u'], height_u=row['height_u'],
            )
            placement.full_clean()
            placement.save()
            if placement.asset_id:
                end_u = placement.start_u + placement.height_u - 1
                label = f'{rack.name} U{placement.start_u}' if placement.height_u == 1 else f'{rack.name} U{placement.start_u}-U{end_u}'
                InstallBase.objects.filter(pk=placement.asset_id).update(rack_space=label)
            if placement.switch_id:
                restored_switches.add(placement.switch_id)
        rack.deleted_at = None
        rack.archived_placements = []
        rack.save(update_fields=['archived_placements', 'deleted_at', 'updated_at'])
    _refresh_switch_locations(restored_switches)


@login_required
def rack_list(request):
    show_archived = request.GET.get('status') == 'archived'
    racks = Rack.objects.filter(deleted_at__isnull=not show_archived).select_related('customer', 'idc_location', 'layout').annotate(
        placement_count=Count('placements')
    ).order_by('customer__name', 'idc_location__name', 'layout_id', 'layout_order', 'pk')
    groups = {}
    for rack in racks:
        key = ('layout', rack.layout_id) if rack.layout_id else ('rack', rack.pk)
        group = groups.setdefault(key, {'rack': rack, 'members': [], 'placement_count': 0})
        group['members'].append(rack)
        group['placement_count'] += rack.placement_count
    for group in groups.values():
        group['is_multi'] = len(group['members']) > 1
        group['title'] = ' / '.join(member.space_number or member.name for member in group['members'])
        heights = [member.total_u for member in group['members']]
        group['height_label'] = f'{heights[0]}U' + (f' × {len(heights)}' if len(heights) > 1 else '') if len(set(heights)) == 1 else ' / '.join(f'{u}U' for u in heights)
        group['service_name'] = (
            group['rack'].layout.service_name.strip()
            if group['rack'].layout_id and group['rack'].layout.service_name.strip()
            else '서비스 미지정'
        )
    customer_groups, customer_map = [], {}
    for group in groups.values():
        rack = group['rack']
        customer_group = customer_map.get(rack.customer_id)
        if customer_group is None:
            customer_group = {'customer': rack.customer, 'idcs': [], '_idc_map': {}}
            customer_map[rack.customer_id] = customer_group
            customer_groups.append(customer_group)
        idc_key = f'idc-{rack.idc_location_id}' if rack.idc_location_id else f'legacy-{rack.pk}'
        idc_group = customer_group['_idc_map'].get(idc_key)
        if idc_group is None:
            idc_group = {
                'key': idc_key,
                'idc': rack.idc_location,
                'name': rack.idc_location.name if rack.idc_location else (rack.location or '위치 미지정'),
                'address': rack.idc_location.address if rack.idc_location else '',
                'rack_groups': [],
                'services': [],
                '_service_map': {},
            }
            customer_group['_idc_map'][idc_key] = idc_group
            customer_group['idcs'].append(idc_group)
        idc_group['rack_groups'].append(group)
        service_group = idc_group['_service_map'].get(group['service_name'])
        if service_group is None:
            service_group = {'name': group['service_name'], 'rack_groups': []}
            idc_group['_service_map'][group['service_name']] = service_group
            idc_group['services'].append(service_group)
        service_group['rack_groups'].append(group)
    for customer_group in customer_groups:
        for idc_group in customer_group['idcs']:
            idc_group.pop('_service_map', None)
            idc_group['services'].sort(key=lambda item: (item['name'] == '서비스 미지정', item['name']))
        customer_group.pop('_idc_map', None)
    return render(request, 'installbase/rack_list.html', {
        'rack_groups': list(groups.values()), 'customer_groups': customer_groups,
        'show_archived': show_archived,
    })


def _layout_racks(rack):
    members = Rack.objects.filter(layout_id=rack.layout_id, deleted_at__isnull=rack.deleted_at is None) if rack.layout_id else Rack.objects.filter(pk=rack.pk)
    return members.select_related('customer', 'idc_location', 'layout').order_by('layout_order', 'pk')


def _rack_service_names(customer_id, idc_location_id):
    controller_names = InstallBase.objects.filter(
        customer_id=customer_id, idc_location_id=idc_location_id, deleted_at__isnull=True,
    ).exclude(service_name='').values_list('service_name', flat=True)
    layout_names = RackLayout.objects.filter(
        racks__customer_id=customer_id,
        racks__idc_location_id=idc_location_id,
        racks__deleted_at__isnull=True,
    ).exclude(service_name='').values_list('service_name', flat=True)
    return sorted({name.strip() for name in [*controller_names, *layout_names] if name and name.strip()}, key=str.casefold)


@login_required
def rack_create(request):
    customers = Customer.objects.order_by('name')
    fields = ('customer', 'idc_location', 'service_mode', 'service_name', 'floor', 'space_number', 'rack_type', 'total_u')
    initial_data = {field: request.POST.get(field, '') for field in fields} if request.method == 'POST' else {}
    initial_rows = []
    if request.method == 'POST':
        try:
            if 'racks_payload' in request.POST:
                rows = json.loads(request.POST['racks_payload'])
            else:
                rows = [{field: request.POST.get(field, '') for field in fields[2:]}]
            if not isinstance(rows, list) or not 1 <= len(rows) <= 10 or any(not isinstance(row, dict) for row in rows):
                raise ValidationError('Rack은 1~10대까지 생성할 수 있습니다.')
            initial_rows = rows
            customer = Customer.objects.get(pk=_placement_integer(request.POST.get('customer')))
            idc = IDCLocation.objects.get(pk=_placement_integer(request.POST.get('idc_location')), customer=customer, is_active=True)
            service_mode = request.POST.get('service_mode', 'existing')
            service_name = str(request.POST.get('service_name', '')).strip()
            available_services = _rack_service_names(customer.pk, idc.pk)
            if service_mode not in ('existing', 'new'):
                raise ValidationError('서비스 선택 방식을 확인하세요.')
            if not service_name or len(service_name) > 200:
                raise ValidationError('서비스명을 1~200자로 입력하세요.')
            if service_mode == 'existing' and service_name not in available_services:
                raise ValidationError('선택한 고객사와 IDC에 등록된 기존 서비스를 선택하세요.')
            candidates, keys = [], set()
            valid_types = dict(Rack.RACK_TYPE_CHOICES)
            for index, row in enumerate(rows, 1):
                floor = str(row.get('floor', '')).strip()
                space = str(row.get('space_number', '')).strip()
                kind = row.get('rack_type', Rack.RACK_TYPE_NETAPP)
                total_u = _placement_integer(row.get('total_u', 42))
                if not floor or not space or kind not in valid_types or not 1 <= total_u <= 100:
                    raise ValidationError(f'Rack {index}: 층수, 상면 번호, 랙 종류와 1~100U 높이를 입력하세요.')
                key = (floor, space, kind)
                if key in keys:
                    raise ValidationError('같은 층수·상면 번호·종류의 Rack을 중복 입력할 수 없습니다.')
                keys.add(key)
                candidate = Rack(customer=customer, idc_location=idc, floor=floor, space_number=space,
                                 rack_type=kind, total_u=total_u, name=f'{valid_types[kind]} {space}'[:100],
                                 location=f'{idc.name} / {floor} / {space}')
                candidate.full_clean()
                candidates.append(candidate)
            with transaction.atomic():
                layout = RackLayout.objects.create(service_name=service_name)
                for order, candidate in enumerate(candidates):
                    candidate.layout = layout
                    candidate.layout_order = order
                    candidate.save()
            messages.success(request, f'Rack {len(candidates)}대의 구성도를 생성했습니다.')
            return redirect('rack_edit', pk=candidates[0].pk)
        except ValidationError as exc:
            messages.error(request, '; '.join(exc.messages))
        except IntegrityError:
            messages.error(request, '같은 위치에 동일한 Rack이 이미 등록되어 있습니다.')
        except (ValueError, TypeError, Customer.DoesNotExist, IDCLocation.DoesNotExist):
            messages.error(request, '고객사·IDC와 Rack 입력 정보를 확인하세요.')
    if not initial_rows:
        initial_rows = [{'floor': '', 'space_number': '', 'rack_type': Rack.RACK_TYPE_NETAPP, 'total_u': 42}]
    return render(request, 'installbase/rack_create.html', {
        'customers': customers, 'initial_data': initial_data, 'initial_racks': initial_rows[:10],
    })


@login_required
@require_POST
def rack_delete(request, pk):
    rack = get_object_or_404(Rack, pk=pk, deleted_at__isnull=True)
    controllers = rack.placements.filter(asset__isnull=False).values('asset_id')
    if rack.layout_id and RackPlacement.objects.filter(
        rack__layout_id=rack.layout_id, shelf__install_base_id__in=controllers,
    ).exclude(rack=rack).exists():
        messages.error(request, '다른 Rack에 배치된 연결 Shelf를 먼저 제거한 뒤 Controller가 있는 Rack을 삭제하세요.')
        return redirect('rack_detail', pk=rack.pk)
    with transaction.atomic():
        _delete_racks([rack])
    messages.success(request, 'Rack을 삭제했습니다. 장비 등록 정보는 그대로 있습니다.')
    return redirect('rack_list')


@login_required
@require_POST
def rack_layout_delete(request, pk):
    with transaction.atomic():
        root = get_object_or_404(Rack, pk=pk, deleted_at__isnull=True)
        racks = list(_layout_racks(root).select_for_update(of=('self',)))
        rack_ids = [rack.pk for rack in racks]
        controller_ids = list(RackPlacement.objects.filter(rack_id__in=rack_ids, asset__isnull=False).values_list('asset_id', flat=True))
        if RackPlacement.objects.filter(shelf__install_base_id__in=controller_ids).exclude(rack_id__in=rack_ids).exists():
            messages.error(request, '다른 구성도에 배치된 연결 Shelf를 먼저 제거한 뒤 삭제하세요.')
            return redirect('rack_detail', pk=root.pk)
        _delete_racks(racks)
    messages.success(request, f'Rack {len(racks)}대의 구성도를 삭제했습니다. 장비 등록 정보는 그대로 있습니다.')
    return redirect('rack_list')


@login_required
@require_POST
def rack_restore(request, pk):
    root = get_object_or_404(Rack, pk=pk, deleted_at__isnull=False)
    members = list(Rack.objects.filter(layout_id=root.layout_id, deleted_at__isnull=False) if root.layout_id else Rack.objects.filter(pk=root.pk))
    try:
        with transaction.atomic():
            _restore_racks(members)
    except (ValidationError, IntegrityError) as exc:
        detail = '; '.join(exc.messages) if isinstance(exc, ValidationError) else '이미 다른 Rack에 배치된 장비가 있습니다.'
        messages.error(request, f'배치 충돌로 복구할 수 없습니다: {detail}')
        return redirect(f"{reverse('rack_list')}?status=archived")
    messages.success(request, f'Rack {len(members)}대의 구성도와 배치를 복구했습니다.')
    return redirect('rack_list')


@login_required
@require_POST
@transaction.atomic
def rack_permanent_delete(request, pk):
    root = get_object_or_404(
        Rack.objects.select_for_update(),
        pk=pk, deleted_at__isnull=False,
    )
    if request.POST.get('confirmation') != 'permanent':
        messages.error(request, '완전 삭제 확인 정보가 올바르지 않습니다.')
        return redirect(f"{reverse('rack_list')}?status=archived")
    if root.layout_id:
        members = list(Rack.objects.select_for_update().filter(
            layout_id=root.layout_id, deleted_at__isnull=False,
        ))
    else:
        members = [root]
    member_ids = [member.pk for member in members]
    if RackPlacement.objects.filter(rack_id__in=member_ids).exists():
        messages.error(request, '배치 정보가 남아 있어 완전 삭제할 수 없습니다. 관리자에게 문의하세요.')
        return redirect(f"{reverse('rack_list')}?status=archived")
    layout = RackLayout.objects.select_for_update().filter(pk=root.layout_id).first() if root.layout_id else None
    Rack.objects.filter(pk__in=member_ids, deleted_at__isnull=False).delete()
    if layout and not Rack.objects.filter(layout=layout).exists():
        layout.delete()
    messages.success(request, f'보관된 Rack {len(member_ids)}대를 완전히 삭제했습니다.')
    return redirect(f"{reverse('rack_list')}?status=archived")


@login_required
def rack_detail(request, pk):
    return _rack_page(request, pk, editing=False)


@login_required
def rack_edit(request, pk):
    return _rack_page(request, pk, editing=True)


def _rack_page(request, pk, editing):
    rack = get_object_or_404(Rack.objects.select_related('customer', 'idc_location', 'layout'), pk=pk, deleted_at__isnull=True)
    racks = list(_layout_racks(rack))
    service_name = rack.layout.service_name.strip() if rack.layout_id and rack.layout.service_name.strip() else '서비스 미지정'
    rack_ids = [member.pk for member in racks]
    placements = list(RackPlacement.objects.filter(rack_id__in=rack_ids).select_related(
        'rack',
        'asset', 'asset__product', 'asset__idc_location', 'shelf', 'shelf__product', 'shelf__install_base',
        'switch', 'switch__idc_location',
        'switch__switch_model_1', 'switch__switch_model_2'
    ).prefetch_related('asset__internal_disks__part').all())
    all_items = []
    if editing:
        asset_qs = InstallBase.objects.filter(
            customer=rack.customer,
            idc_location=rack.idc_location,
            deleted_at__isnull=True,
        ).select_related('product').prefetch_related(
            'internal_disks__part',
            Prefetch('rack_placements', queryset=RackPlacement.objects.filter(rack__deleted_at__isnull=True).exclude(rack_id__in=rack_ids), to_attr='external_placements'))
        switch_qs = ClusterSwitch.objects.filter(
            customer=rack.customer,
            idc_location=rack.idc_location,
            deleted_at__isnull=True,
        ).select_related('switch_model_1', 'switch_model_2').prefetch_related('rack_placements')
        shelf_qs = InstallBaseShelf.objects.filter(
            install_base__customer=rack.customer,
            install_base__idc_location=rack.idc_location,
            install_base__deleted_at__isnull=True,
        ).exclude(rack_placements__rack__deleted_at__isnull=True, rack_placements__rack__in=Rack.objects.exclude(pk__in=rack_ids)).select_related('install_base', 'product').prefetch_related('disks__part')

        for asset in asset_qs.order_by('node_name_1', 'node_name_2', 'cluster_name'):
            placed_elsewhere = {placement.asset_node for placement in asset.external_placements}
            for node in _asset_nodes(asset):
                # 다른 구성도에 이미 놓인 장비(노드)는 빼고, HA 한 덩어리로 놓인 장비는 노드도 모두 뺀다
                if placed_elsewhere and (not node or '' in placed_elsewhere or node in placed_elsewhere):
                    continue
                label, serial = _asset_names(asset, node)
                all_items.append({
                    'item_type': 'asset',
                    'id': asset.pk,
                    'node': node,
                    'label': label,
                    'model': asset.product.model_name,
                    'cluster': asset.cluster_name or '',
                    'details': _controller_rack_details(asset, node),
                    'unit_height': asset.product.unit_height,
                    'serial': serial,
                    'image': asset.product.image.url if asset.product and asset.product.image else '',
                })

        for switch in switch_qs.order_by('switch_name_1', 'switch_name_2'):
            external = [placement for placement in switch.rack_placements.all() if placement.rack_id not in rack_ids]
            for member in _switch_members(switch):
                if not any(placement.switch_member in _switch_conflicts(member) for placement in external):
                    all_items.append(_switch_item(switch, member))

        for shelf in shelf_qs.order_by('install_base__cluster_name', 'shelf_id'):
            disk_summary = ' / '.join(
                f'{disk.part.part_number} x {disk.quantity}EA'
                for disk in shelf.disks.all()
            )
            all_items.append({
                'item_type': 'shelf',
                'id': shelf.pk,
                'controller_id': shelf.install_base_id,
                'controller_label': shelf.install_base.cluster_name,
                'connected_nodes': _shelf_connected_nodes(shelf),
                'label': f'Shelf {shelf.shelf_id}',
                'model': shelf.product.model_name,
                'cluster': shelf.install_base.cluster_name,
                'serial': shelf.shelf_id,
                'note': disk_summary,
                'details': _shelf_rack_details(shelf, disk_summary),
                'unit_height': shelf.product.unit_height,
                'image': shelf.product.image.url if shelf.product.image else '',
            })
    data = []
    for placement in placements:
        if placement.asset_id:
            asset = placement.asset
            model = asset.product
            label, serial = _asset_names(asset, placement.asset_node)
            data.append({
                'id': placement.pk,
                'rack_id': placement.rack_id,
                'item_type': 'asset',
                'item_id': asset.pk,
                'node': placement.asset_node,
                'label': label,
                'model': model.model_name,
                'cluster': asset.cluster_name or '',
                'details': _controller_rack_details(asset, placement.asset_node),
                'serial': serial,
                'image': model.image.url if model and model.image else '',
                'start_u': placement.start_u,
                'height_u': placement.height_u,
            })
        elif placement.switch_id:
            item = _switch_item(placement.switch, placement.switch_member)
            data.append({**item, 'id': placement.pk, 'item_id': placement.switch_id, 'rack_id': placement.rack_id,
                         'start_u': placement.start_u, 'height_u': placement.height_u})
        elif placement.shelf_id:
            shelf = placement.shelf
            disk_summary = ' / '.join(
                f'{disk.part.part_number} x {disk.quantity}EA'
                for disk in shelf.disks.select_related('part').all()
            )
            data.append({
                'id': placement.pk,
                'rack_id': placement.rack_id,
                'item_type': 'shelf',
                'item_id': shelf.pk,
                'controller_id': shelf.install_base_id,
                'controller_label': shelf.install_base.cluster_name,
                'connected_nodes': _shelf_connected_nodes(shelf),
                'label': f'Shelf {shelf.shelf_id}',
                'model': shelf.product.model_name,
                'cluster': shelf.install_base.cluster_name,
                'serial': shelf.shelf_id,
                'note': disk_summary,
                'details': _shelf_rack_details(shelf, disk_summary),
                'image': shelf.product.image.url if shelf.product.image else '',
                'start_u': placement.start_u,
                'height_u': placement.height_u,
            })
        else:
            data.append({
                'id': placement.pk,
                'rack_id': placement.rack_id,
                'item_type': 'blank',
                'item_id': placement.pk,
                'label': 'Blank',
                'model': '',
                'cluster': '',
                'serial': '',
                'image': '',
                'note': placement.blank_note,
                'start_u': placement.start_u,
                'height_u': placement.height_u,
            })

    # 스위치는 #1/#2, 노드별로 놓는 컨트롤러는 노드 번호까지 같아야 같은 장비다
    placed_keys = {(item['item_type'], item['item_id'], item.get('switch_member') or item.get('node', '')) for item in data}
    controllers_on_rack = {item['item_id'] for item in data if item['item_type'] == 'asset'}
    available = [
        item for item in all_items
        if (item['item_type'], item['id'], item.get('switch_member') or item.get('node', '')) not in placed_keys
        and not (item['item_type'] == 'asset' and ('asset', item['id'], '') in placed_keys)
        and (item['item_type'] != 'shelf' or item['controller_id'] in controllers_on_rack)
    ]
    for item in data:
        item['end_u'] = item['start_u'] + item['height_u'] - 1
        item['rack_label'] = next(member.space_number or member.name for member in racks if member.pk == item['rack_id'])
    cluster_names = {name.strip() for name in InstallBase.objects.filter(
        customer=rack.customer, idc_location=rack.idc_location,
    ).values_list('cluster_name', flat=True) if name and name.strip()}
    cluster_names.update(item['cluster'].strip() for item in data
                         if item['item_type'] in ('asset', 'shelf') and item['cluster'].strip())
    health_issues = rack_layout_health(racks, placements)
    return render(request, 'installbase/rack_detail.html' if editing else 'installbase/rack_view.html', {
        'rack': rack,
        'racks': racks,
        'is_multi_rack': len(racks) > 1,
        'is_editing': editing,
        'racks_json': [{'id': member.pk, 'space_number': member.space_number or member.name,
                        'service_name': service_name,
                        'floor': member.floor, 'rack_type': member.get_rack_type_display(),
                        'rack_type_code': member.rack_type, 'total_u': member.total_u}
                       for member in racks],
        'placements': data,
        'all_items': all_items,
        'available_items': available,
        'rack_json': data,
        'items_json': all_items,
        'cluster_names_json': sorted(cluster_names),
        'rack_export_meta': {'customer': rack.customer.name,
                             'location': rack.idc_location.name if rack.idc_location else rack.location,
                             'service_name': service_name},
        'rack_service_name': service_name,
        'move_targets': _move_targets(rack) if editing else [],
        'health_issues': health_issues,
    })


def _prepare_rack_changes(root, racks, batches):
    """Resolve temporary rack IDs inside the placement save transaction."""
    if not isinstance(batches, list) or len(batches) > 10:
        raise ValidationError('Rack은 최대 10대까지 구성할 수 있습니다.')
    existing = {rack.pk: rack for rack in racks}
    resolved, kept, seen, locations = [], [], set(), set()
    layout = root.layout
    for order, batch in enumerate(batches):
        if not isinstance(batch, dict):
            raise ValueError
        rack_id = _placement_integer(batch['rack_id'])
        if rack_id == 0 or rack_id in seen or (rack_id > 0 and rack_id not in existing):
            raise ValidationError('구성도에 없는 Rack이거나 Rack이 중복되었습니다.')
        seen.add(rack_id)
        if rack_id > 0:
            candidate = existing[rack_id]
            space = str(batch.get('space_number', candidate.space_number)).strip()
            total_u = _placement_integer(batch.get('total_u', candidate.total_u))
            if not space or len(space) > 100 or not 1 <= total_u <= 100:
                raise ValidationError('랙 번호는 1~100자, 높이는 1~100U로 입력하세요.')
            metadata_changed = candidate.space_number != space
            height_changed = candidate.total_u != total_u
            if metadata_changed:
                candidate.space_number = space
                candidate.name = f'{candidate.get_rack_type_display()} {space}'[:100]
                location_name = candidate.idc_location.name if candidate.idc_location else root.location
                candidate.location = f'{location_name} / {candidate.floor} / {space}'
            if height_changed:
                candidate.total_u = total_u
            if metadata_changed or height_changed:
                candidate.full_clean()
        else:
            floor = str(batch.get('floor', '')).strip()
            space = str(batch.get('space_number', '')).strip()
            kind = batch.get('rack_type', Rack.RACK_TYPE_NETAPP)
            total_u = _placement_integer(batch.get('total_u', 42))
            types = dict(Rack.RACK_TYPE_CHOICES)
            if not floor or not space or kind not in types or not 1 <= total_u <= 100:
                raise ValidationError('새 Rack의 층수, 상면 번호, 랙 종류와 1~100U 높이를 입력하세요.')
            candidate = Rack(customer=root.customer, idc_location=root.idc_location,
                             floor=floor, space_number=space, rack_type=kind, total_u=total_u,
                             layout_order=order,
                             name=f'{types[kind]} {space}'[:100],
                             location=f'{root.idc_location.name if root.idc_location else root.location} / {floor} / {space}')
            candidate.full_clean()
            if layout is None:
                layout = RackLayout.objects.create()
                Rack.objects.filter(pk=root.pk).update(layout=layout)
            candidate.layout = layout
            candidate.save()
        if candidate.layout_order != order or (rack_id > 0 and (metadata_changed or height_changed)):
            candidate.layout_order = order
            fields = ['layout_order', 'updated_at']
            if rack_id > 0 and metadata_changed:
                fields.extend(['space_number', 'name', 'location'])
            if rack_id > 0 and height_changed:
                fields.append('total_u')
            candidate.save(update_fields=fields)
        key = (candidate.floor, candidate.space_number, candidate.rack_type)
        if key in locations:
            raise ValidationError('같은 층수·상면 번호·종류의 Rack을 중복 입력할 수 없습니다.')
        locations.add(key)
        kept.append(candidate)
        resolved.append({**batch, 'rack_id': candidate.pk})
    return kept, resolved, set(existing) - seen, layout


@login_required
@require_POST
@transaction.atomic
def rack_update_number(request, pk):
    rack = get_object_or_404(
        Rack.objects.select_for_update(),
        pk=pk, deleted_at__isnull=True,
    )
    try:
        payload = json.loads(request.body.decode('utf-8'))
        space = str(payload.get('space_number', '')).strip()
        if not space or len(space) > 100:
            raise ValidationError('랙 번호를 1~100자로 입력하세요.')
        siblings = _layout_racks(rack).select_for_update().exclude(pk=rack.pk)
        if siblings.filter(floor=rack.floor, rack_type=rack.rack_type, space_number=space).exists():
            raise ValidationError('같은 층과 종류에 동일한 랙 번호가 이미 있습니다.')
        if rack.space_number != space:
            rack.space_number = space
            rack.name = f'{rack.get_rack_type_display()} {space}'[:100]
            location_name = rack.idc_location.name if rack.idc_location else rack.location.split(' / ')[0]
            rack.location = f'{location_name} / {rack.floor} / {space}'
            rack.full_clean()
            rack.save(update_fields=['space_number', 'name', 'location', 'updated_at'])
            for placement in rack.placements.filter(asset__isnull=False).select_related('asset'):
                end_u = placement.start_u + placement.height_u - 1
                placement.asset.rack_space = (
                    f'{rack.name} U{placement.start_u}' if placement.height_u == 1
                    else f'{rack.name} U{placement.start_u}-U{end_u}'
                )
                placement.asset.save(update_fields=['rack_space'])
            _refresh_switch_locations(set(rack.placements.filter(switch__isnull=False).values_list('switch_id', flat=True)))
        return JsonResponse({'ok': True, 'space_number': rack.space_number})
    except (ValueError, TypeError, json.JSONDecodeError):
        return JsonResponse({'ok': False, 'error': '입력 형식이 올바르지 않습니다.'}, status=400)
    except ValidationError as exc:
        return JsonResponse({'ok': False, 'error': '; '.join(exc.messages)}, status=400)
    except IntegrityError:
        return JsonResponse({'ok': False, 'error': '같은 위치에 동일한 Rack이 이미 등록되어 있습니다.'}, status=400)


@login_required
@require_POST
@transaction.atomic
def rack_update_service(request, pk):
    rack = get_object_or_404(
        Rack.objects.select_for_update(),
        pk=pk, deleted_at__isnull=True,
    )
    try:
        payload = json.loads(request.body.decode('utf-8'))
        service_name = str(payload.get('service_name', '')).strip()
        if not service_name or len(service_name) > 200:
            raise ValidationError('서비스명을 1~200자로 입력하세요.')
        layout = None
        if rack.layout_id:
            layout = RackLayout.objects.select_for_update().get(pk=rack.layout_id)
        else:
            layout = RackLayout.objects.create()
            rack.layout = layout
            rack.save(update_fields=['layout', 'updated_at'])
        if layout.service_name != service_name:
            layout.service_name = service_name
            layout.save(update_fields=['service_name'])
        return JsonResponse({'ok': True, 'service_name': layout.service_name})
    except (ValueError, TypeError, json.JSONDecodeError):
        return JsonResponse({'ok': False, 'error': '입력 형식이 올바르지 않습니다.'}, status=400)
    except ValidationError as exc:
        return JsonResponse({'ok': False, 'error': '; '.join(exc.messages)}, status=400)


def _move_targets(rack):
    """같은 고객사·IDC의 다른 구성도(서비스). 이 랙을 옮겨 갈 수 있는 곳이다."""
    layouts = RackLayout.objects.filter(
        racks__customer_id=rack.customer_id, racks__idc_location_id=rack.idc_location_id, racks__deleted_at__isnull=True,
    ).exclude(pk=rack.layout_id or 0).distinct().prefetch_related('racks')
    targets = []
    for layout in layouts:
        members = sorted((m for m in layout.racks.all() if m.deleted_at is None), key=lambda m: (m.layout_order, m.pk))
        targets.append({'id': layout.pk, 'service_name': layout.service_name.strip() or '서비스 미지정',
                        'racks': ' / '.join(m.space_number or m.name for m in members)})
    return sorted(targets, key=lambda t: (t['service_name'].casefold(), t['id']))


@login_required
@require_POST
@transaction.atomic
def rack_move_service(request, pk):
    rack = get_object_or_404(Rack.objects.select_for_update(), pk=pk, deleted_at__isnull=True)
    back = redirect('rack_edit', pk=rack.pk)
    target = str(request.POST.get('target', '')).strip()
    if target == 'new':
        service_name = str(request.POST.get('service_name', '')).strip()
        if not service_name or len(service_name) > 200:
            messages.error(request, '새 서비스명을 1~200자로 입력하세요.')
            return back
        layout = None
    else:
        allowed = {t['id'] for t in _move_targets(rack)}
        layout_id = int(target) if target.isdigit() else 0
        if layout_id not in allowed:
            messages.error(request, '옮길 서비스를 다시 선택하세요. 같은 고객사·IDC의 다른 서비스로만 옮길 수 있습니다.')
            return back
        layout = RackLayout.objects.select_for_update().get(pk=layout_id)
    old_layout_id = rack.layout_id
    siblings = Rack.objects.filter(layout_id=old_layout_id, deleted_at__isnull=True).exclude(pk=rack.pk) if old_layout_id else Rack.objects.none()
    # 같은 컨트롤러의 노드·Shelf가 서로 다른 서비스로 갈라지면 구성도 점검이 깨지니 먼저 막는다
    here = RackPlacement.objects.filter(rack=rack)
    controller_ids = set(here.filter(asset__isnull=False).values_list('asset_id', flat=True))
    controller_ids |= set(here.filter(shelf__isnull=False).values_list('shelf__install_base_id', flat=True))
    linked = RackPlacement.objects.filter(rack__in=siblings).filter(
        Q(asset_id__in=controller_ids) | Q(shelf__install_base_id__in=controller_ids)).exists()
    if linked:
        messages.error(request, '이 랙의 Controller·Shelf가 같은 서비스의 다른 랙에도 놓여 있습니다. 함께 놓인 장비를 한 랙으로 모은 뒤 옮기세요.')
        return back
    if layout is None:
        layout = RackLayout.objects.create(service_name=service_name)
    last = Rack.objects.filter(layout=layout, deleted_at__isnull=True).aggregate(m=Max('layout_order'))['m']
    rack.layout = layout
    rack.layout_order = 0 if last is None else last + 1
    rack.save(update_fields=['layout', 'layout_order', 'updated_at'])
    if old_layout_id and not Rack.objects.filter(layout_id=old_layout_id).exists():
        RackLayout.objects.filter(pk=old_layout_id).delete()
    messages.success(request, f'{rack.space_number or rack.name} 랙을 "{layout.service_name or "서비스 미지정"}" 서비스로 옮겼습니다.')
    return redirect('rack_edit', pk=rack.pk)


@login_required
@require_POST
@transaction.atomic
def rack_update_height(request, pk):
    rack = get_object_or_404(Rack.objects.select_for_update(), pk=pk, deleted_at__isnull=True)
    try:
        payload = json.loads(request.body.decode('utf-8'))
        total_u = _placement_integer(payload.get('total_u'))
        if not 1 <= total_u <= 100:
            raise ValidationError('랙 높이를 1~100U로 입력하세요.')
        highest_u = max(
            (start_u + height_u - 1 for start_u, height_u in rack.placements.values_list('start_u', 'height_u')),
            default=0,
        )
        if highest_u > total_u:
            raise ValidationError(f'U{highest_u}까지 배치된 장비가 있습니다. 장비를 먼저 낮은 위치로 옮긴 뒤 배치 저장하세요.')
        if rack.total_u != total_u:
            rack.total_u = total_u
            rack.full_clean()
            rack.save(update_fields=['total_u', 'updated_at'])
        return JsonResponse({'ok': True, 'total_u': rack.total_u})
    except (ValueError, TypeError, json.JSONDecodeError):
        return JsonResponse({'ok': False, 'error': '랙 높이를 1~100U의 정수로 입력하세요.'}, status=400)
    except ValidationError as exc:
        return JsonResponse({'ok': False, 'error': '; '.join(exc.messages)}, status=400)


@login_required
@require_POST
@transaction.atomic
def rack_save_placements(request, pk):
    root = get_object_or_404(Rack, pk=pk)
    racks = list(_layout_racks(root).select_for_update(of=('self',)))
    by_id = {rack.pk: rack for rack in racks}
    rack_ids = set(by_id)
    try:
        with transaction.atomic():
            if not 1 <= len(racks) <= 10 or any(
                rack.customer_id != root.customer_id or rack.idc_location_id != root.idc_location_id for rack in racks
            ):
                raise ValidationError('같은 고객사와 IDC의 Rack 1~10대로 구성해야 합니다.')
            payload = json.loads(request.body.decode('utf-8'))
            if not isinstance(payload, dict):
                raise ValueError
            if 'racks' in payload:
                batches = payload['racks']
            elif len(racks) == 1:
                batches = [{'rack_id': root.pk, 'placements': payload['placements']}]
            else:
                raise ValidationError('멀티랙 구성도의 모든 Rack 배치를 함께 저장하세요.')
            removed_ids, layout = set(), root.layout
            editing_racks = payload.get('edit_racks') is True
            if editing_racks:
                racks, batches, removed_ids, layout = _prepare_rack_changes(root, racks, batches)
                by_id = {rack.pk: rack for rack in racks}
                rack_ids.update(by_id)
            if not isinstance(batches, list) or len(batches) != len(racks):
                raise ValidationError('구성도에 포함된 모든 Rack 배치를 함께 저장하세요.')
            batch_ids, flat_rows = set(), []
            for batch in batches:
                if not isinstance(batch, dict):
                    raise ValueError
                rack_id = _placement_integer(batch['rack_id'])
                if rack_id not in by_id or rack_id in batch_ids:
                    raise ValidationError('구성도에 없는 Rack이거나 Rack이 중복되었습니다.')
                batch_ids.add(rack_id)
                rows = batch['placements']
                if not isinstance(rows, list) or len(rows) > by_id[rack_id].total_u or any(not isinstance(row, dict) for row in rows):
                    raise ValueError
                flat_rows.extend((by_id[rack_id], row) for row in rows)
            controller_ids = {_placement_integer(row.get('item_id', row.get('asset_id'))) for _, row in flat_rows
                              if row.get('item_type', 'asset') == 'asset'}
            normalized, occupied, keys = [], {rack.pk: set() for rack in racks}, set()
            switch_slots = {}
            for rack, row in flat_rows:
                item_type = row.get('item_type', 'asset')
                item_id = _placement_integer(row.get('item_id', row.get('asset_id')))
                start_u, height_u = _placement_integer(row['start_u']), _placement_integer(row['height_u'])
                member = str(row.get('switch_member', '')) if item_type == 'switch' else str(row.get('asset_node', '')) if item_type == 'asset' else ''
                key = (item_type, item_id, member) if item_type != 'blank' else (rack.pk, item_type, item_id)
                if key in keys:
                    raise ValidationError('같은 장비를 두 번 배치할 수 없습니다.')
                if item_type == 'asset':
                    item = get_object_or_404(InstallBase.objects.select_for_update(of=('self',)).select_related('product'),
                                            pk=item_id, customer=root.customer, idc_location=root.idc_location, deleted_at__isnull=True)
                    label = item.product.model_name
                    if member not in _asset_nodes(item):
                        # 노드별 배치 전부터 HA 한 덩어리로 놓여 있던 AFX는 그대로 둘 수 있다
                        if not (member == '' and item.rack_placements.filter(rack_id__in=rack_ids, asset_node='').exists()):
                            raise ValidationError(f'{label}: 이 컨트롤러는 노드별로 배치하세요.' if item.places_per_node else f'{label}: 이 컨트롤러는 HA 단위로 배치하세요.')
                    if ('asset', item_id, '') in keys or (member == '' and any(key[:2] == ('asset', item_id) for key in keys)):
                        raise ValidationError('같은 장비를 두 번 배치할 수 없습니다.')
                    elsewhere = item.rack_placements.filter(rack__deleted_at__isnull=True).exclude(rack_id__in=rack_ids)
                    if (elsewhere.filter(asset_node__in=['', member]) if member else elsewhere).exists():
                        raise ValidationError(f'{label}: 다른 Rack 구성도에 이미 배치된 장비입니다. 기존 배치를 먼저 제거하세요.')
                elif item_type == 'switch':
                    item = get_object_or_404(ClusterSwitch.objects.select_for_update(of=('self',)).select_related('switch_model_1', 'switch_model_2'),
                                            pk=item_id, customer=root.customer, idc_location=root.idc_location, deleted_at__isnull=True)
                    if member == 'legacy':
                        if not item.rack_placements.filter(rack_id__in=rack_ids, switch_member='legacy').exists():
                            raise ValidationError('기존 세트 배치만 유지할 수 있습니다. 새 배치는 #1/#2를 각각 지정하세요.')
                    else:
                        if member not in _switch_members(item):
                            raise ValidationError('스위치 배치 단위를 확인하세요. 트윈레일 모델은 세트로, 일반 모델은 #1/#2로 배치하세요.')
                        expected_height = _switch_item(item, member)['unit_height']
                        if height_u != expected_height:
                            raise ValidationError('트윈레일 세트는 1U, 일반 스위치는 각 모델의 Unit 높이로 배치하세요.')
                    used = {'1', '2'} if member in ('pair', 'legacy') else {member}
                    if switch_slots.get(item.pk, set()) & used:
                        raise ValidationError('같은 스위치 장비를 두 번 배치할 수 없습니다.')
                    switch_slots.setdefault(item.pk, set()).update(used)
                    if item.rack_placements.exclude(rack_id__in=rack_ids).filter(switch_member__in=_switch_conflicts(member)).exists():
                        raise ValidationError('같은 스위치 장비가 다른 Rack 구성도에 이미 배치되어 있습니다.')
                    label = _switch_item(item, member)['label']
                elif item_type == 'shelf':
                    item = get_object_or_404(InstallBaseShelf.objects.select_for_update(of=('self',)).select_related('install_base', 'product'),
                                            pk=item_id, install_base__customer=root.customer,
                                            install_base__idc_location=root.idc_location, install_base__deleted_at__isnull=True)
                    if item.install_base_id not in controller_ids:
                        raise ValidationError('Shelf를 배치하려면 해당 Controller를 먼저 같은 구성도에 배치하세요.')
                    label = f'{item.install_base.cluster_name} Shelf {item.shelf_id}'
                elif item_type == 'blank':
                    note = str(row.get('note', '')).strip() or 'Blank'
                    if len(note) > 200:
                        raise ValidationError('Blank 메모는 200자 이내로 입력하세요.')
                    item, label = {'note': note}, 'Blank'
                else:
                    raise ValidationError('알 수 없는 장비 종류입니다.')
                if item_type == 'shelf' and item.rack_placements.filter(rack__deleted_at__isnull=True).exclude(rack_id__in=rack_ids).exists():
                    raise ValidationError(f'{label}: 다른 Rack 구성도에 이미 배치된 장비입니다. 기존 배치를 먼저 제거하세요.')
                if start_u < 1 or height_u < 1 or start_u + height_u - 1 > rack.total_u:
                    raise ValidationError(f'{rack.space_number or rack.name} / {label}: 랙의 U 범위를 벗어났습니다.')
                slots = set(range(start_u, start_u + height_u))
                if occupied[rack.pk].intersection(slots):
                    raise ValidationError('장비 간 U 위치가 겹칩니다.')
                occupied[rack.pk].update(slots)
                keys.add(key)
                normalized.append((rack, item_type, item, start_u, height_u, member))
            old_placements = list(RackPlacement.objects.filter(rack_id__in=rack_ids).select_related('asset', 'switch'))
            affected_switches = {old.switch_id for old in old_placements if old.switch_id}
            for old in old_placements:
                if old.asset_id:
                    old.asset.rack_space = ''
                    old.asset.save(update_fields=['rack_space'])
                if old.switch_id:
                    old.switch.rack_space = ''
                    old.switch.save(update_fields=['rack_space'])
            RackPlacement.objects.filter(rack_id__in=rack_ids).delete()
            asset_spots = {}
            for rack, item_type, item, start_u, height_u, member in normalized:
                kwargs = {'rack': rack, 'start_u': start_u, 'height_u': height_u}
                if item_type == 'blank':
                    kwargs['blank_note'] = item['note']
                else:
                    kwargs[{'asset': 'asset', 'switch': 'switch', 'shelf': 'shelf'}[item_type]] = item
                if item_type == 'switch':
                    kwargs['switch_member'] = member
                    affected_switches.add(item.pk)
                if item_type == 'asset':
                    kwargs['asset_node'] = member
                RackPlacement.objects.create(**kwargs)
                if item_type == 'asset':
                    end_u = start_u + height_u - 1
                    spot = f'{rack.name} U{start_u}' if height_u == 1 else f'{rack.name} U{start_u}-U{end_u}'
                    # 노드별로 놓은 장비는 두 위치를 함께 적는다
                    asset_spots.setdefault(item.pk, []).append(f'Node {member}: {spot}' if member else spot)
                    InstallBase.objects.filter(pk=item.pk).update(rack_space=' / '.join(sorted(asset_spots[item.pk]))[:InstallBase._meta.get_field('rack_space').max_length])
            _refresh_switch_locations(affected_switches)
            _archive_racks(list(Rack.objects.filter(pk__in=removed_ids)))
            destination = reverse('rack_detail', args=[root.pk if root.pk in by_id else racks[0].pk]) if racks else reverse('rack_list')
            return JsonResponse({'ok': True, 'message': 'Rack 구성과 배치를 저장했습니다.', 'redirect_url': destination})
    except IntegrityError:
        return JsonResponse({'ok': False, 'error': '같은 위치에 동일한 Rack 또는 장비 배치가 이미 등록되어 있습니다.'}, status=400)
    except (ValueError, KeyError, TypeError):
        return JsonResponse({'ok': False, 'error': '입력 형식이 올바르지 않습니다.'}, status=400)
    except ValidationError as exc:
        return JsonResponse({'ok': False, 'error': '; '.join(exc.messages)}, status=400)


@login_required
def switch_installation_info_ajax(request, pk):
    switch = get_object_or_404(ClusterSwitch.objects.select_related('idc_location').prefetch_related(
        Prefetch('rack_placements', queryset=RackPlacement.objects.select_related('rack'))), pk=pk)
    positions = switch.rack_positions
    placement = next(iter(switch.rack_placements.all()), None)
    return JsonResponse({
        'customer_id': switch.customer_id,
        'idc_location_id': switch.idc_location_id,
        'address': switch.idc_location.address if switch.idc_location else '',
        'rack_space': ' / '.join(f"{position['label']}: {position['position']}" for position in positions),
        'positions': positions,
        'rack_id': placement.rack_id if placement else None,
        'rack_name': placement.rack.name if placement else '',
        'start_u': placement.start_u if placement else None,
        'height_u': placement.height_u if placement else None,
    })


@login_required
def rack_idc_locations_ajax(request):
    customer_id = request.GET.get('customer_id')
    if not customer_id:
        return JsonResponse({'locations': []})
    locations = IDCLocation.objects.filter(customer_id=customer_id, is_active=True).order_by('name')
    return JsonResponse({'locations': [
        {'id': location.pk, 'name': location.name, 'address': location.address or '', 'detail': location.detail or ''}
        for location in locations
    ]})


@login_required
def rack_service_names_ajax(request):
    try:
        customer_id = _placement_integer(request.GET.get('customer_id'))
        idc_location_id = _placement_integer(request.GET.get('idc_location_id'))
    except (ValueError, TypeError):
        return JsonResponse({'services': []})
    if not IDCLocation.objects.filter(pk=idc_location_id, customer_id=customer_id, is_active=True).exists():
        return JsonResponse({'services': []})
    return JsonResponse({'services': _rack_service_names(customer_id, idc_location_id)})
