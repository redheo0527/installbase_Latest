"""컨트롤러 모델의 참고 사양 (NetApp Hardware Universe, HA 페어 기준).

보고서의 '모델 사양' 표에 쓴다. 장비 Unit·내장 드라이브 베이·포트 수는 모델 규칙(DB)에서 읽고,
여기에는 DB에 없는 값만 둔다. 확실하지 않은 값은 넣지 말고 비워 둔다(표에서 빠진다).
모델을 추가할 때는 Hardware Universe(hwu.netapp.com)에서 HA 페어 값을 확인해 적는다.
"""

SPEC_FIELDS = (
    ('cpu', 'CPU 코어'),
    ('memory', '메모리'),
    ('nvram', 'NVRAM / NVMEM'),
    ('max_drives', '최대 드라이브'),
    ('max_raw', '최대 Raw 용량'),
    ('pcie', 'PCIe 확장 슬롯'),
    ('min_ontap', '최소 ONTAP'),
)


def _spec(cpu=None, memory=None, nvram=None, max_drives=None, max_raw=None, pcie=None, min_ontap=None):
    return {'cpu': cpu, 'memory': memory, 'nvram': nvram, 'max_drives': max_drives, 'max_raw': max_raw, 'pcie': pcie, 'min_ontap': min_ontap}


CONTROLLER_SPECS = {
    # docs.netapp.com/us-en/ontap-systems 의 'key specifications' (2026-11-05 확인). NVRAM·코어·드라이브 수는 문서에 없어 비움
    'A90': _spec(None, '2,048 GB', None, None, '6.6 PB', '18', '9.15.1'),
    'A50': _spec(None, '256 GB', None, None, '4.0 PB', '8', '9.16.1'),
    'A70': _spec(None, '256 GB', None, None, '6.6 PB', '18', '9.15.1'),
    'A30': _spec(None, '128 GB', None, None, '4.0 PB', '8', '9.16.1'),
    'A700': _spec('72 코어', '1,024 GB', '64 GB', '480'),
    'FAS9000': _spec('72 코어', '1,024 GB', '64 GB', '1,440'),
    'A800': _spec(None, '1,280 GB', '64 GB', '240'),
    'C800': _spec(None, '1,280 GB', '64 GB', '240'),
    'FAS8700': _spec(None, '512 GB', '64 GB', '1,440'),
    'A400': _spec('40 코어', '256 GB', '32 GB', '480'),
    'C400': _spec('40 코어', '256 GB', '32 GB', '480'),
    'FAS8300': _spec('40 코어', '256 GB', '32 GB', '720'),
    'A300': _spec('32 코어', '256 GB', '16 GB', '384'),
    'FAS8200': _spec('32 코어', '256 GB', '16 GB', '480'),
    'A250': _spec('24 코어', '128 GB', '16 GB', '48'),
    'A220': _spec(None, '64 GB', '8 GB', '144'),
    'FAS2750': _spec(None, '64 GB', '8 GB', '144'),
    'FAS2720': _spec(None, '64 GB', '8 GB', '144'),
    'FAS2650': _spec(None, '64 GB', '8 GB', '144'),
    'FAS2620': _spec(None, '64 GB', '8 GB', '144'),
    'FAS8080': _spec(None, '256 GB', '32 GB', '1,440'),
    'FAS8060': _spec('40 코어', '128 GB', '16 GB', '1,200'),
    'FAS8040': _spec('32 코어', '64 GB', '16 GB', '720'),
    'FAS8020': _spec('24 코어', '48 GB', '8 GB', '480'),
    'AFF8080': _spec(None, '256 GB', '32 GB'),
    'AFF8060': _spec('40 코어', '128 GB', '16 GB'),
    'AFF8040': _spec('32 코어', '64 GB', '16 GB'),
    'AFF8020': _spec('24 코어', '48 GB', '8 GB'),
}


def controller_spec_rows(product):
    """[(항목, 값)] — DB 값과 참고 사양을 합친다. 값이 없는 항목은 뺀다."""
    rows = [
        ('라인업', product.lineup or product.get_device_type_display()),
        ('구성', product.get_controller_node_count_display()),
        ('랙 높이', f'{product.unit_height}U'),
        ('내장 드라이브 베이', f'{product.max_disk_count}' if product.max_disk_count else '없음 (외장 Shelf)'),
    ]
    spec = CONTROLLER_SPECS.get(product.model_name.strip().upper().replace('AFF ', '').replace('ASA ', ''), {})
    rows += [(label, spec[key]) for key, label in SPEC_FIELDS if spec.get(key)]
    if product.cluster_ports:
        rows.append(('노드당 클러스터 포트', ', '.join(product.cluster_ports)))
    if product.storage_ports_per_node:
        rows.append(('노드당 스토리지 포트', f'{product.storage_ports_per_node}'))
    return rows, bool(spec)
