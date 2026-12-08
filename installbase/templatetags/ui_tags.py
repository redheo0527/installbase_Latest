"""Data for the connection diagrams drawn by /media/ui/fabric.js."""
from django import template

from ..models import InstallBase, Issue, RackPlacement
from ..switch_topology import (
    controller_cluster_ports,
    port_zone,
    summarize_node_name,
    switch_isl_ports,
    switch_port_count,
)

register = template.Library()


def _rows(connections):
    return [
        [row.node_index, row.controller_port, int(row.switch_member), row.switch_port]
        for row in connections
    ]


def _image(field):
    return field.url if field else ''


def _order(node):
    return (
        node.node_number_1 if node.node_number_1 is not None else 999,
        node.node_number_2 if node.node_number_2 is not None else 999,
        node.pk,
    )


def _pair(switch):
    if not switch:
        return None
    models = [switch.switch_model_1, switch.switch_model_2]
    return {
        'id': switch.pk,
        'names': [switch.switch_name_1 or 'Switch #1', switch.switch_name_2 or 'Switch #2'],
        'models': [str(model or '') for model in models],
        'img': [_image(model.front_image) if model else '' for model in models],
        'sn': [switch.serial_number_1 or '', switch.serial_number_2 or ''],
    }


def _members(cluster_name):
    name = (cluster_name or '').strip()
    nodes = InstallBase.objects.filter(
        deleted_at__isnull=True, cluster_name__icontains=name
    ).select_related(
        'product', 'cluster_switch__switch_model_1', 'cluster_switch__switch_model_2',
        'fabric_pool_switch__switch_model_1', 'fabric_pool_switch__switch_model_2',
        'storage_switch__switch_model_1', 'storage_switch__switch_model_2',
    ).prefetch_related('cluster_port_connections', 'fabric_pool_port_connections',
                       'storage_network_connections', 'shelves__product')
    return sorted([n for n in nodes if (n.cluster_name or '').strip() == name], key=_order)


@register.simple_tag
def cluster_fabric(installbase):
    nodes = _members(installbase.cluster_name) or [installbase]
    placements = {
        row.asset_id: row
        for row in RackPlacement.objects.filter(asset__in=nodes).select_related('rack')
    }
    open_issues = {}
    for issue in Issue.objects.filter(target_node__in=nodes, deleted_at__isnull=True).exclude(status='종료'):
        open_issues.setdefault(issue.target_node_id, set()).add(issue.target_node_number)
    sets = []
    for node in nodes:
        placed = placements.get(node.pk)
        sets.append({
            'pk': node.pk,
            'model': node.product.model_name,
            'img': _image(node.product.image),
            'no': [node.node_number_1, node.node_number_2],
            'names': [node.node_name_1 or '', node.node_name_2 or ''],
            'where': f'{placed.rack.space_number or placed.rack.name} U{placed.start_u}' if placed else (node.rack_space or ''),
            'month': node.install_date.strftime('%Y.%m') if node.install_date else '',
            'date': str(node.install_date or ''),
            'cports': list(controller_cluster_ports(node.product)),
            'fpn': node.product.fabric_pool_ports_per_node,
            'fp': node.is_fabric_pool_connected,
            'conn': _rows(node.cluster_port_connections.all()),
            'fconn': _rows(node.fabric_pool_port_connections.all()),
            'single': node.product.controller_node_count == 1,
            'sconn': [[r.node_index, r.port, int(r.switch_member), r.switch_port]
                      for r in node.storage_network_connections.all() if r.node_index] if node.is_storage_switch_connected else [],
            'bad': sorted(n for n in open_issues.get(node.pk, ()) if n),
        })
    cluster = next((n.cluster_switch for n in nodes if n.is_switch_connected and n.cluster_switch_id), None)
    fabric = next((n.fabric_pool_switch for n in nodes if n.is_fabric_pool_connected and n.fabric_pool_switch_id), None)
    storage = next((n.storage_switch for n in nodes if n.is_storage_switch_connected and n.storage_switch_id), None)
    # 스토리지 스위치 아래 Shelf: 연동을 켠 장비의 Shelf만, 어느 노드(set) 소속인지 함께 보낸다
    shelves = []
    for index, node in enumerate(nodes):
        if not (storage and node.is_storage_switch_connected):
            continue
        links = {}
        for r in node.storage_network_connections.all():
            if r.shelf_id:
                links.setdefault(r.shelf_id, []).append([r.port, int(r.switch_member), r.switch_port])
        for shelf in node.shelves.all():
            shelves.append({'set': index, 'id': shelf.shelf_id, 'model': shelf.product.model_name,
                            'img': _image(shelf.product.image), 'conn': links.get(shelf.shelf_id, [])})
    # 스위치 연동을 켰는데 스위치가 비어 있으면 입력 누락이므로 Switchless로 보지 않는다.
    switchless = (
        len(nodes) == 1
        and not nodes[0].is_switch_connected
        and nodes[0].product.controller_node_count == 2
    )
    return {'current': installbase.pk, 'sets': sets, 'csw': _pair(cluster), 'fsw': _pair(fabric), 'ssw': _pair(storage),
            'shelves': shelves, 'switchless': switchless,
            'afx': any(n.product.lineup == 'AFX' for n in nodes)}


@register.simple_tag
def storage_fabric(groups):
    """스토리지 스위치 화면 구성도: 클러스터마다 상세 화면 구성도에서 컨트롤러·스토리지 스위치·Shelf만 쓴다."""
    out = []
    for g in groups:
        data = cluster_fabric(g['storage'])
        out.append({**data, 'name': g['name'], 'csw': None, 'fsw': None, 'switchless': False})
    return {'groups': out}


@register.simple_tag
def switch_fabric(switch):
    is_fabric = switch.switch_type == 'fabric_pool'
    if is_fabric:
        attached = InstallBase.objects.filter(fabric_pool_switch=switch, is_fabric_pool_connected=True, deleted_at__isnull=True)
    else:
        attached = InstallBase.objects.filter(cluster_switch=switch, is_switch_connected=True, deleted_at__isnull=True)
    groups = {}
    for node in attached.select_related('product'):
        groups.setdefault((node.cluster_name or '').strip(), []).append(node)
    accessor = 'fabric_pool_port_connections' if is_fabric else 'cluster_port_connections'
    clusters = []
    for name, nodes in groups.items():
        order = [member.pk for member in _members(name)]
        sets = []
        for node in sorted(nodes, key=_order):
            sets.append({
                'pk': node.pk,
                'ha': order.index(node.pk) + 1 if node.pk in order else 0,
                'model': node.product.model_name,
                'img': _image(node.product.image),
                'n': [node.node_name_1 or 'Node 1', node.node_name_2 or 'Node 2'],
                'short': [summarize_node_name(node.node_name_1), summarize_node_name(node.node_name_2)],
                'sn': [node.serial_number_1 or '', node.serial_number_2 or ''],
                'cports': list(controller_cluster_ports(node.product)),
                'fpn': node.product.fabric_pool_ports_per_node,
                'conn': _rows(getattr(node, accessor).all()),
                'afx': node.product.lineup == 'AFX',
            })
        clusters.append({'name': name, 'sets': sets})
    clusters.sort(key=lambda c: min([row[3] for s in c['sets'] for row in s['conn']] or [999]))
    ports = switch_port_count(switch)
    return {
        **_pair(switch),
        'fp': is_fabric,
        'ports': ports,
        'isl': list(switch_isl_ports(switch)),
        'zones': [port_zone(switch, port) for port in range(1, ports + 1)],
        'clusters': clusters,
    }
