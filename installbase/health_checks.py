from collections import Counter, defaultdict
from django.db.models import Count

from .models import InstallBaseShelf, RackPlacement
from .switch_topology import controller_cluster_ports, switch_isl_ports, switch_port_count


def switch_connection_health(switch, storages, connection_accessor):
    issues = []
    port_limit = switch_port_count(switch)
    isl_ports = set(switch_isl_ports(switch))
    for member in ('1', '2'):
        if not getattr(switch, f'switch_model_{member}_id'):
            issues.append({'level': 'error', 'message': f'Switch #{member} 모델이 등록되지 않았습니다.'})
        if not getattr(switch, f'switch_name_{member}'):
            issues.append({'level': 'warning', 'message': f'Switch #{member} 이름이 등록되지 않았습니다.'})

    physical_ports = []
    for storage in storages:
        connections = list(getattr(storage, connection_accessor).all())
        physical_ports.extend((row.switch_member, row.switch_port) for row in connections)
        by_node = defaultdict(list)
        for row in connections:
            by_node[row.node_index].append(row)
            if row.switch_port > port_limit:
                issues.append({'level': 'error', 'message': f'{storage.cluster_name}의 포트 {row.switch_port}가 스위치 포트 범위를 벗어났습니다.'})
            if row.switch_port in isl_ports:
                issues.append({'level': 'error', 'message': f'{storage.cluster_name}이 ISL 포트 {row.switch_port}를 사용하고 있습니다.'})
        node_count = storage.product.controller_node_count
        for node_index in range(1, node_count + 1):
            rows = by_node[node_index]
            if switch.switch_type == 'fabric_pool':
                expected_count = storage.product.fabric_pool_ports_per_node
                missing = max(expected_count - len(rows), 0)
                if missing:
                    issues.append({'level': 'warning', 'message': f'{storage.cluster_name} Node {node_index}: FabricPool 연결 {missing}개가 누락되었습니다.'})
            else:
                expected_ports = set(controller_cluster_ports(storage.product))
                actual_ports = {row.controller_port for row in rows}
                missing_ports = sorted(expected_ports - actual_ports)
                if missing_ports:
                    issues.append({'level': 'warning', 'message': f'{storage.cluster_name} Node {node_index}: {", ".join(missing_ports)} 연결이 누락되었습니다.'})
            members = {row.switch_member for row in rows}
            if len(rows) >= 2 and members != {'1', '2'}:
                issues.append({'level': 'warning', 'message': f'{storage.cluster_name} Node {node_index}: 연결이 두 스위치로 분산되지 않았습니다.'})
    duplicates = [port for port, count in Counter(physical_ports).items() if count > 1]
    for member, port in duplicates:
        issues.append({'level': 'error', 'message': f'Switch #{member} 포트 {port}가 중복 사용 중입니다.'})
    return issues


def rack_layout_health(racks, placements):
    issues = []
    by_rack = defaultdict(list)
    for placement in placements:
        by_rack[placement.rack_id].append(placement)
        if placement.start_u < 1 or placement.start_u + placement.height_u - 1 > placement.rack.total_u:
            issues.append({'level': 'error', 'message': f'{placement.rack.space_number or placement.rack.name}: {placement.start_u}U 배치가 랙 범위를 벗어났습니다.'})
    for rack in racks:
        occupied = {}
        for placement in by_rack[rack.pk]:
            for unit in range(placement.start_u, placement.start_u + placement.height_u):
                if unit in occupied:
                    issues.append({'level': 'error', 'message': f'{rack.space_number or rack.name}: U{unit}에서 장비가 겹칩니다.'})
                occupied[unit] = placement.pk

    controller_placements = {p.asset_id: p for p in placements if p.asset_id}
    shelf_placements = {p.shelf_id for p in placements if p.shelf_id}
    # 컨트롤러마다 세지 않고 한 번에 센다
    missing_by_controller = dict(
        InstallBaseShelf.objects.filter(install_base_id__in=controller_placements).exclude(pk__in=shelf_placements)
        .values('install_base_id').annotate(n=Count('pk')).values_list('install_base_id', 'n'))
    for controller_id, placement in controller_placements.items():
        missing = missing_by_controller.get(controller_id, 0)
        if missing:
            issues.append({'level': 'warning', 'message': f'{placement.asset.cluster_name}: 등록된 Shelf {missing}개가 랙에 배치되지 않았습니다.'})

    return issues
