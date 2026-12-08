"""Switch configuration metadata used by forms, validation and topology views."""

import re

SWITCH_CONFIGURATION_CHOICES = [
    ('aff_storage_9336', 'AFF / FAS · 스토리지 스위치 · Nexus 9336'),
    ('aff_cluster_9336_1z', 'AFF / FAS · 클러스터 스위치 · Nexus 9336 (1 Zone)'),
    ('aff_cluster_9336_2z', 'AFF / FAS · 클러스터 스위치 · Nexus 9336 (2 Zone)'),
    ('aff_cluster_9336_4z', 'AFF / FAS · 클러스터 스위치 · Nexus 9336 (4 Zone)'),
    ('aff_shared_9336_1ha', 'AFF / FAS · 클러스터 / 스토리지 공유 · Nexus 9336 (1HA 스토리지)'),
    ('aff_shared_9336_2ha', 'AFF / FAS · 클러스터 / 스토리지 공유 · Nexus 9336 (2HA 스토리지)'),
    ('aff_intercluster_9336', 'AFF / FAS · 인터클러스터 스위치 · Nexus 9336'),
    ('aff_cluster_3232', 'AFF / FAS · 클러스터 스위치 · Nexus 3232C'),
    ('aff_cluster_sn2100', 'AFF / FAS · 클러스터 스위치 · SN2100'),
    ('afx_cluster_9364', 'AFX · 클러스터 스위치 · Nexus 9364 (62Port / 2Port ISL)'),
    ('afx_storage_9364_400g', 'AFX · 스토리지 스위치 · Nexus 9364 (64Port 400G)'),
    ('afx_storage_9364_split', 'AFX · 스토리지 스위치 · Nexus 9364 (32Port 100G / 32Port 400G)'),
]

CONFIGURATION_META = {
    'aff_storage_9336': {
        'platform': 'Nexus 9336', 'ports': 36, 'storage_only': True, 'zones': 1,
        'image': 'AFF-FAS - storage - Nexus 9336.png',
    },
    'aff_cluster_9336_1z': {
        'platform': 'Nexus 9336', 'ports': 36, 'zones': 1,
        'image': 'AFF-FAS - Cluster - Nexus 9336 - 1 Zone.png',
    },
    'aff_cluster_9336_2z': {
        'platform': 'Nexus 9336', 'ports': 36, 'zones': 2,
        'image': 'AFF-FAS - Cluster - Nexus 9336 - 2 Zone.png',
    },
    'aff_cluster_9336_4z': {
        'platform': 'Nexus 9336', 'ports': 36, 'zones': 4,
        'image': 'AFF-FAS - Cluster - Nexus 9336 - 4 Zone.png',
    },
    'aff_shared_9336_1ha': {
        'platform': 'Nexus 9336', 'ports': 36, 'zones': 2, 'shared_ha': 1,
        'image': 'AFF-FAS - Shared - Nexus 9336 - 1HA storage.png',
    },
    'aff_shared_9336_2ha': {
        'platform': 'Nexus 9336', 'ports': 36, 'zones': 2, 'shared_ha': 2,
        'image': 'AFF-FAS - Shared - Nexus 9336 - 2HA storage.png',
    },
    'aff_intercluster_9336': {
        'platform': 'Nexus 9336', 'ports': 36, 'zones': 1,
        'image': 'AFF-FAS - intercluster - Nexus 9336.png',
    },
    'aff_cluster_3232': {
        'platform': 'Nexus 3232', 'ports': 32, 'zones': 1,
        'image': 'AFF-FAS - cluster - Nexus 3232.png',
    },
    'aff_cluster_sn2100': {
        'platform': 'SN2100', 'ports': 16, 'zones': 1,
        'image': 'AFF-FAS - Cluster - SN2100.png',
    },
    'afx_cluster_9364': {
        'platform': 'Nexus 9364', 'ports': 64, 'zones': 1,
        'image': 'AFX - cluster - Nexus 9364.png',
    },
    'afx_storage_9364_400g': {
        'platform': 'Nexus 9364', 'ports': 64, 'storage_only': True, 'zones': 1,
        'image': 'AFX - storage - Nexus 9364 - 64port 100g.png',
    },
    'afx_storage_9364_split': {
        'platform': 'Nexus 9364', 'ports': 64, 'storage_only': True, 'zones': 2,
        'image': 'AFX - storage - Nexus 9364-32port 100g - 32port 400g.png',
    },
}

CONTROLLER_CLUSTER_PORTS = {
    'A800': ('e0a', 'e1a'),
    'C800': ('e0a', 'e1a'),
    'FAS8300': ('e0c', 'e0d'),
    'A400': ('e3a', 'e3b'),
    'FAS9000': ('e4a', 'e8a'),
    'A50': ('e3a', 'e3b'),
    'A30': ('e3a', 'e3b'),
    'C400': ('e0c', 'e0d'),
    'FAS70': ('e1a', 'e7a'),
    'A90': ('e1a', 'e7a'),
    # AFX: e1a·e1b는 HA, e2a·e2b는 Cluster. 모두 클러스터 스위치로 간다
    'AFX': ('e1a', 'e1b', 'e2a', 'e2b'),
}

# 스토리지 스위치에 연결하는 노드 포트와 스위치 멤버. AFX 2K는 e10a·e8b만 NVMe Storage 포트이고 e10b·e8a는 쓰지 않는다
CONTROLLER_STORAGE_PORTS = {
    'AFX 2K': (('e10a', '1'), ('e8b', '2')),
}

PORT_COLORS = ('#ef4444', '#1473b8', '#facc15', '#7c3a83')


def summarize_node_name(value):
    """Keep the identifying tail of a node name for compact switch port labels."""
    node_name = (value or '').strip()
    if not node_name:
        return ''
    node_suffix = re.search(r'([^_]+_N\d+)$', node_name, re.IGNORECASE)
    if node_suffix:
        return node_suffix.group(1)
    hyphen_parts = [part for part in node_name.split('-') if part]
    if len(hyphen_parts) >= 2:
        return '-'.join(hyphen_parts[-2:])
    underscore_parts = [part for part in node_name.split('_') if part]
    if len(underscore_parts) >= 2:
        return '_'.join(underscore_parts[-2:])
    return node_name


def normalize_model_name(value):
    return ''.join(ch for ch in (value or '').upper() if ch.isalnum())


# 스토리지 스위치를 쓸 수 있는 컨트롤러: AFX는 Nexus 9364, NS224(NVMe Shelf)를 지원하는 AFF는 Nexus 9336만
NS224_CONTROLLERS = ('A1K', 'A90', 'A70', 'A50', 'A30', 'A20', 'A800', 'A400', 'C800', 'C400', 'C60')


def storage_switch_platform(product):
    """이 컨트롤러가 쓸 수 있는 스토리지 스위치 플랫폼('9364'/'9336'), 없으면 ''."""
    if not product:
        return ''
    if product.lineup == 'AFX':
        return '9364'
    name = normalize_model_name(product.model_name)
    return '9336' if any(name.endswith(model) for model in NS224_CONTROLLERS) else ''


def switch_platform(switch):
    """스위치 구성 종류나 모델명에서 '9336'/'9364' 같은 플랫폼 번호를 읽는다."""
    text = configuration_meta(switch.configuration_type).get('platform') or ' '.join(
        str(model or '') for model in (switch.switch_model_1, switch.switch_model_2))
    match = re.search(r'93(36|64)', text)
    return match.group(0) if match else ''


# 장비 상세 Active IQ 포트 묶음. Active IQ에는 HA·미사용 구분이 없어 모델별로 정해 둔다
CONTROLLER_PORT_KINDS = {
    'AFX 2K': {'e1a': 'HA Network', 'e1b': 'HA Network', 'e2a': 'Cluster Network', 'e2b': 'Cluster Network',
               'e10a': 'NVMe Storage', 'e8b': 'NVMe Storage', 'e10b': '미사용', 'e8a': '미사용'},
}


def controller_port_kinds(product_or_model_name):
    """{포트: 묶음 이름}. 정해진 모델이 아니면 {}."""
    normalized = normalize_model_name(getattr(product_or_model_name, 'model_name', product_or_model_name))
    return next((kinds for name, kinds in CONTROLLER_PORT_KINDS.items() if normalize_model_name(name) in normalized), {})


def controller_storage_ports(product_or_model_name):
    """스토리지 스위치에 연결할 노드 포트 ((포트, 스위치 멤버), ...). 정해진 모델이 아니면 ()."""
    normalized = normalize_model_name(getattr(product_or_model_name, 'model_name', product_or_model_name))
    return next((ports for name, ports in CONTROLLER_STORAGE_PORTS.items() if normalize_model_name(name) in normalized), ())


def controller_cluster_ports(product_or_model_name):
    configured_ports = getattr(product_or_model_name, 'cluster_ports', None)
    if configured_ports:
        return tuple(configured_ports)
    model_name = getattr(product_or_model_name, 'model_name', product_or_model_name)
    normalized = normalize_model_name(model_name)
    for name, ports in CONTROLLER_CLUSTER_PORTS.items():
        if normalize_model_name(name) in normalized:
            return ports
    return ()


def configuration_meta(configuration_type):
    return CONFIGURATION_META.get(configuration_type, {})


def switch_port_count(switch):
    meta = configuration_meta(switch.configuration_type)
    if meta:
        return meta['ports']
    configured_counts = {
        model.port_count for model in (
            getattr(switch, 'switch_model_1', None), getattr(switch, 'switch_model_2', None)
        ) if model and getattr(model, 'port_count', None)
    }
    if len(configured_counts) == 1:
        return configured_counts.pop()
    model_names = ' '.join(filter(None, [
        getattr(getattr(switch, 'switch_model_1', None), 'model_name', ''),
        getattr(getattr(switch, 'switch_model_2', None), 'model_name', ''),
    ])).upper()
    if '9364' in model_names:
        return 64
    if '9336' in model_names:
        return 36
    if '9332' in model_names or '3232' in model_names:
        return 32
    if 'SN2100' in model_names:
        return 16
    return 36


def switch_isl_ports(switch):
    meta = configuration_meta(switch.configuration_type)
    # 스토리지 스위치는 ISL을 쓰지 않는다 (모델 규칙의 ISL은 Cluster 용도)
    if meta.get('storage_only') or getattr(switch, 'switch_type', '') == 'storage':
        return ()
    if meta:
        return (meta['ports'] - 1, meta['ports'])
    configured = []
    for model in (getattr(switch, 'switch_model_1', None), getattr(switch, 'switch_model_2', None)):
        if model and getattr(model, 'isl_ports', None):
            configured.append(tuple(model.isl_ports))
    if configured and all(ports == configured[0] for ports in configured):
        return configured[0]
    port_count = switch_port_count(switch)
    return (port_count - 1, port_count)


def port_zone(switch, port):
    """Return display zone for a physical port (0 means spare/ISL)."""
    if port in switch_isl_ports(switch):
        return 0
    meta = configuration_meta(switch.configuration_type)
    zones = meta.get('zones', 1)
    usable = meta.get('ports', switch_port_count(switch)) - len(switch_isl_ports(switch))
    if zones <= 1:
        return 1
    zone_size = max(1, usable // zones)
    return min(zones, ((port - 1) // zone_size) + 1)
