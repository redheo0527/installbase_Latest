"""Active IQ의 Shelf·디스크 실제값을 정리하고, 연동이 켜진 장비의 Shelf 구성에 덮어쓴다."""
import logging
import re
from collections import Counter, defaultdict

from django.db import transaction
from django.db.models import Count, Q

from .models import ActiveIQDrive, ActiveIQShelfDetail, InstallBase, InstallBaseShelf, InternalDisk, Part, Product, ShelfDisk

logger = logging.getLogger(__name__)

# 노드(시스템)마다 붙은 Shelf. 디스크는 그 디스크를 가진 노드 쪽에만 나오므로 HA 두 노드를 합쳐야 전체가 된다.
# shortcut: 디스크는 Shelf당 첫 100장만 받는다(실측 최대 60장), 더 많으면 그 Shelf의 디스크는 덮어쓰지 않는다
SHELVES_FIELDS = """shelves {
            serialNumber
            shelfId
            isInternal
            hardwareModel { name }
            bays { totalCount emptyCount }
            drives(pageSize: 100) { totalCount drives { serialNumber slot mode hardwareModel { name type } firmwareRevision capacity { physical { rawMarketingKiB } } } }
          }"""

# Active IQ 모델명 → 우리 Shelf 모델명. 여기 없으면 우리 모델명으로 시작하는지 본다(NS224NSM100 → NS224)
SHELF_ALIASES = {'DS224-12': 'DS224C', 'DS212-12': 'DS212C', 'DS460-12': 'DS460C'}
DISK_PREFIX = re.compile(r'X\d{3,4}')


def disk_prefix(name):
    """X357_S164A3T8ATE, X357A → X357. X+숫자 형식이 아니면 원래 이름."""
    match = DISK_PREFIX.match(name or '')
    return match.group() if match else (name or '')


def _number(value):
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def pair_shelves(node_a, node_b):
    """HA 쌍 두 노드의 shelves를 Shelf 시리얼별로 합쳐 Shelf ID 순으로 돌려준다. 내장 디스크는 Shelf ID 00이다.
    같은 ID에 다른 Shelf가 둘 이상 보이면(실측: 디스크 0장인 빈·옛 Shelf가 같은 ID로 남는다) 디스크가 있는 쪽만 남기고,
    그래도 둘 이상이면 어느 쪽인지 알 수 없어 conflict로 표시한다."""
    units = {}
    reporting = 0  # Shelf 목록을 보고한 노드 수
    for index, node in enumerate((node_a, node_b)):
        reporting += bool((node or {}).get('shelves'))
        for sh in (node or {}).get('shelves') or []:
            if not isinstance(sh, dict):
                continue
            raw_id = '0' if sh.get('isInternal') else str(sh.get('shelfId') if sh.get('shelfId') is not None else '').strip()
            if not raw_id.isdigit():
                continue
            sid = raw_id.zfill(2)
            serial = (sh.get('serialNumber') or '').strip()
            bays = sh.get('bays') or {}
            unit = units.setdefault((sid, serial), {
                'shelf_id': sid, 'serial_number': serial, 'model': ((sh.get('hardwareModel') or {}).get('name') or '').strip(),
                'bays_total': None, 'bays_empty': None, 'drives': Counter(), 'seen': set(), 'complete': True, 'conflict': False,
                'owned': False, 'seen_by': set(),
            })
            unit['seen_by'].add(index)
            if unit['bays_total'] is None:
                unit['bays_total'], unit['bays_empty'] = _number(bays.get('totalCount')), _number(bays.get('emptyCount'))
            listing = sh.get('drives') or {}
            drives = [d for d in listing.get('drives') or [] if isinstance(d, dict)]
            if (_number(listing.get('totalCount')) or 0) > len(drives):
                unit['complete'] = False
            for drive in drives:
                mode = (drive.get('mode') or '').upper()
                if mode == 'PARTNER':
                    continue  # 짝 노드 소유 디스크는 그 노드 목록에 다시 나온다. 어느 노드에도 없으면 이 쌍의 디스크가 아니다
                unit['owned'] |= mode != 'UNOWNED'
                # 한 슬롯에는 디스크가 한 장뿐이다. 교체된 옛 디스크가 같은 슬롯으로 남아 있어 시리얼보다 슬롯으로 센다
                slot = _number(drive.get('slot'))
                serial_no = (drive.get('serialNumber') or '').strip()
                key = ('slot', slot) if slot is not None else ('serial', serial_no) if serial_no else None
                if key is None:
                    unit['complete'] = False  # 슬롯도 시리얼도 없으면 두 노드에서 겹친 디스크를 가려낼 수 없다
                    continue
                if key in unit['seen']:
                    continue
                unit['seen'].add(key)
                model = drive.get('hardwareModel') or {}
                capacity = _number(((drive.get('capacity') or {}).get('physical') or {}).get('rawMarketingKiB'))
                name = (model.get('name') or '').strip()
                # model은 우리 Shelf 디스크와 맞추는 앞부분(X4011), name·fw는 화면 표시용 전체 모델명·펌웨어
                unit['drives'][(disk_prefix(name), (model.get('type') or '').strip(), capacity, name, (drive.get('firmwareRevision') or '').strip())] += 1
    by_id = {}
    for unit in units.values():
        # 이 쌍의 어느 노드도 디스크를 소유하지 않은 Shelf는 다른 시스템 것이 보이는 것이다(실측: node01에만 PARTNER로 보이는 DS212·DS4246)
        # 두 노드가 모두 Shelf를 보고하는데 한 노드에만 보이는 Shelf도 이 쌍 것이 아니다(실측: CN_Cloud_PRD Shelf 20, node01에만 SHARED로 보임)
        seen_by_both = len(unit.pop('seen_by')) == 2 or reporting < 2
        if unit.pop('owned') and seen_by_both:
            by_id.setdefault(unit['shelf_id'], []).append(unit)
    result = []
    for sid in sorted(by_id):
        group = by_id[sid]
        if len(group) > 1:
            group = [unit for unit in group if unit['drives']] or group[:1]
        unit = group[0]
        if len(group) > 1:
            unit['conflict'] = True
        if not unit['drives'] or unit['conflict']:
            unit['complete'] = False  # 디스크를 하나도 안 주면 값이 없는 것이다
        unit['drives'] = [
            {'model': model, 'type': dtype, 'capacity_kib': capacity, 'name': name, 'fw': fw, 'count': n}
            for (model, dtype, capacity, name, fw), n in sorted(unit['drives'].items(), key=lambda item: (item[0][0], -item[1]))
        ]
        del unit['seen']
        result.append(unit)
    return result


def summary_internal_units(node_a, node_b, serials):
    """Shelf 목록이 비어 있는 HA 쌍(실측: A50 일부 쌍)은 내장 디스크를 drivesSummary로만 준다.
    그 쌍의 컨트롤러에 내장 슬롯이 있을 때만, 두 노드의 요약을 더해 내장 디스크(Shelf 00) 한 대로 만든다."""
    if not InstallBase.objects.filter(deleted_at__isnull=True, product__max_disk_count__gt=0).filter(
            Q(serial_number_1__in=serials) | Q(serial_number_2__in=serials)).exists():
        return []
    drives = Counter()
    for node in (node_a, node_b):
        for row in (node or {}).get('drivesSummary') or []:
            if isinstance(row, dict) and _number(row.get('count')):
                drives[(disk_prefix(row.get('driveModel')), (row.get('driveType') or '').strip())] += _number(row.get('count'))
    if not drives:
        return []
    return [{'shelf_id': '00', 'serial_number': '', 'model': '', 'bays_total': None, 'bays_empty': None, 'complete': True, 'conflict': False,
             'drives': [{'model': model, 'type': dtype, 'capacity_kib': None, 'count': n} for (model, dtype), n in sorted(drives.items())]}]


# Shelf 정보를 아예 안 주는 HA 쌍에만 따로 받는다(무거운 쿼리라 그런 클러스터에서만 부른다)
RAID_DEVICES_QUERY = """query($clusterName: String) { clusters(clusterName: $clusterName) { cursor clusters { name systems { ... on ONTAPSystem {
  serialNumber storageAggregates { aggregates { raidGroups { devices(pageSize: 500) { totalCount devices { primaryPath hardwareModel { name type } } } } } } } } } } }"""
RAID_PATH = re.compile(r'^[^.]+\.(\d+)\.(\d+)(?:P\d+)?$')  # 2a.00.12 / AFF 파티션 0a.00.11P1 → (Shelf ID, 슬롯)


def raid_units(node_a, node_b, raid_nodes, installbase):
    """Shelf 정보가 없는 HA 쌍: RAID 그룹 디스크 경로로 Shelf별 위치를 잡고, 스페어(디스크 요약 - RAID)는 우리 Shelf의 빈 슬롯에 넣는다.
    빈 슬롯 수가 스페어 수와 같거나 빈 슬롯이 있는 Shelf가 하나뿐일 때만 스페어 자리가 정해진다. 아니면 complete=False(디스크는 덮어쓰지 않음)."""
    located, types, partial = {}, {}, False
    for node in raid_nodes:
        for aggr in ((node or {}).get('storageAggregates') or {}).get('aggregates') or []:
            for group in aggr.get('raidGroups') or []:
                listing = group.get('devices') or {}
                devices = listing.get('devices') or []
                partial |= (_number(listing.get('totalCount')) or 0) > len(devices)
                for device in devices:
                    match = RAID_PATH.match(str(device.get('primaryPath') or ''))
                    if not match:
                        partial = True
                        continue
                    model = device.get('hardwareModel') or {}
                    located[(match.group(1).zfill(2), int(match.group(2)))] = disk_prefix(model.get('name'))
                    types.setdefault(disk_prefix(model.get('name')), (model.get('type') or '').strip())
    if not located:
        return []
    summary = Counter()
    for node in (node_a, node_b):
        for row in (node or {}).get('drivesSummary') or []:
            if isinstance(row, dict):
                summary[disk_prefix(row.get('driveModel'))] += _number(row.get('count')) or 0
                types.setdefault(disk_prefix(row.get('driveModel')), (row.get('driveType') or '').strip())
    spares = summary - Counter(located.values())
    bays = {shelf.shelf_id: shelf.product.max_disk_count for shelf in installbase.shelves.select_related('product')}
    missing = [(sid, bay) for sid in sorted(bays) for bay in range(bays[sid]) if (sid, bay) not in located]
    placeable = sum(spares.values()) == 0 or len(missing) == sum(spares.values()) or (
        len({sid for sid, _ in missing}) == 1 and len(missing) >= sum(spares.values()))
    placed = dict(located)
    if placeable and not partial:
        left = Counter(spares)
        for sid, bay in missing:
            if not +left:
                break
            mine = Counter(model for (shelf_id, _), model in located.items() if shelf_id == sid)
            model = next((m for m, _ in mine.most_common() if left[m]), None) or next(m for m in left if left[m])
            placed[(sid, bay)] = model
            left[model] -= 1
    units = []
    for sid in sorted({shelf_id for shelf_id, _ in placed}):
        drives = Counter(model for (shelf_id, _), model in placed.items() if shelf_id == sid)
        units.append({'shelf_id': sid, 'serial_number': '', 'model': '', 'bays_total': bays.get(sid), 'bays_empty': None,
                      'complete': placeable and not partial, 'conflict': False, 'from_raid': True,
                      'drives': [{'model': m, 'type': types.get(m, ''), 'capacity_kib': None, 'count': n} for m, n in sorted(drives.items())]})
    return units


def fallback_units(node_a, node_b, serials, fetch_raid):
    """Active IQ가 이 HA 쌍의 Shelf 정보를 아예 안 줄 때: 내장 슬롯이 있는 컨트롤러는 디스크 요약으로 내장 디스크를,
    없는 컨트롤러는 RAID 디스크 위치와 스페어 수로 Shelf별 디스크를 계산한다. fetch_raid()는 클러스터의 RAID 조회 결과(노드 목록)."""
    installbase = InstallBase.objects.filter(deleted_at__isnull=True).filter(
        Q(serial_number_1__in=serials) | Q(serial_number_2__in=serials)).select_related('product').first()
    if installbase is None:
        return []
    if has_internal_bays(installbase):
        return summary_internal_units(node_a, node_b, serials)
    raid = {node.get('serialNumber'): node for node in fetch_raid()}
    return raid_units(node_a, node_b, [raid.get(serial) for serial in serials], installbase)


def ha_drive_rows(nodes, shared=False):
    """HA의 디스크 모델별 수량(화면 표시용).

    drivesSummary는 소유가 정해지지 않은 디스크(mode PRESENT: 막 꽂은 디스크·미할당 예비)를 세지 않는다
    (실측: hs105-stg01-M05에 X4011 6장을 꽂은 뒤에도 X4025 18장만 줌). 저장된 Shelf 드라이브 목록이
    빠짐없이 왔고 더 많이 세면 그 수량과 Shelf 목록의 전체 모델명·펌웨어를 쓴다.
    """
    summary = Counter()
    for node in nodes:
        seen = Counter()
        for row in node.drives.all():
            seen[(row.drive_model, row.drive_type, row.firmware_version)] += _number(row.count) or 0
        # shared(AFX): 노드마다 클러스터 디스크를 일부 또는 전부 보고해 더하면 겹친다. 모델별로 가장 많이 본 값을 쓴다
        summary = summary | seen if shared else summary + seen
    details = [detail for node in nodes for detail in node.shelf_details.all()]
    if shared:
        details = list({detail.shelf_id: detail for detail in details}.values())
    shelf = Counter()
    for detail in details:
        for drive in detail.drives or []:
            key = (drive.get('name') or drive.get('model') or '', drive.get('type') or '', drive.get('fw') or '')
            shelf[key] += _number(drive.get('count')) or 0
    if not details or not all(d.complete for d in details) or sum(shelf.values()) <= sum(summary.values()):
        rows = summary
    else:
        # 전체 모델명·펌웨어가 없는 예전 저장값은 같은 앞부분의 drivesSummary 표기를 빌린다
        known = {disk_prefix(model): (model, dtype, fw) for model, dtype, fw in summary}
        rows = Counter()
        for (model, dtype, fw), count in shelf.items():
            rows[(model, dtype, fw) if fw else known.get(disk_prefix(model), (model, dtype, ''))] += count
    return [{'drive_model': m, 'drive_type': t, 'firmware_version': f, 'count': c} for (m, t, f), c in rows.items() if c]


def _size(kib):
    if not kib:
        return '용량 미상'
    tb = kib * 1024 / 1e12
    return f'{tb:.2f}TB' if tb >= 1 else f'{tb * 1000:.0f}GB'


def detail_rows(srow, units):
    return [ActiveIQShelfDetail(system=srow, **{k: v for k, v in unit.items() if k not in ('conflict', 'from_raid')}) for unit in units]


def resolve_shelf_product(name, products):
    upper = (name or '').upper()
    by_name = {product.model_name.upper(): product for product in products}
    target = SHELF_ALIASES.get(upper, upper)
    if target in by_name:
        return by_name[target]
    matches = [key for key in by_name if upper.startswith(key)]
    return by_name[max(matches, key=len)] if matches else None


def _disk_parts():
    parts = {}
    for part in Part.objects.filter(category='disk').order_by('part_number'):
        parts.setdefault(disk_prefix(part.part_number), part)
    return parts


def _drive_counts(unit):
    disks = Counter()
    for drive in unit['drives']:
        disks[(drive['model'], drive['type'])] += drive['count']
    return disks


def cluster_pairs(installbase):
    return InstallBase.objects.filter(customer_id=installbase.customer_id, cluster_name=installbase.cluster_name, deleted_at__isnull=True)


def afx_shelf_owner(installbase):
    """AFX Shelf는 클러스터 전체에 붙으므로 클러스터의 첫 HA 쌍 한 곳에서만 관리한다. AFX가 아니면 None."""
    if not installbase.product_id or installbase.product.lineup != 'AFX':
        return None
    pairs = cluster_pairs(installbase).filter(product__lineup='AFX')
    return pairs.annotate(shelf_total=Count('shelves')).order_by('-shelf_total', 'pk').first()


def afx_cluster_serials(installbase):
    """AFX는 Shelf·디스크를 클러스터가 함께 쓰고 Active IQ는 아무 노드로나 보고해서, 클러스터 AFX 노드 전체 시리얼로 비교한다."""
    return [s for pair in cluster_pairs(installbase).filter(product__lineup='AFX') for s in (pair.serial_number_1, pair.serial_number_2) if s]


def has_internal_bays(installbase):
    """컨트롤러에 디스크 슬롯이 있으면 Active IQ의 Shelf 00은 외장 Shelf가 아니라 내장 디스크다."""
    return bool(installbase.product_id and installbase.product.max_disk_count)


def desired_shelves(units, products, internal_bays=False):
    """Active IQ 값으로 만들 구성 {'shelves': [...], 'internal': Counter 또는 None, 'skipped': [이유]}. Shelf가 하나도 없으면 (None, 이유).
    Shelf마다 따로 판단한다: 디스크를 못 받았으면 그 Shelf의 디스크(disks=None)는 그대로 두고, 모델을 모르면 그 Shelf는 건너뛴다."""
    if not units:
        return None, 'Active IQ에서 받은 Shelf가 없습니다.'
    rows, internal, skipped = [], None, []
    for unit in units:
        if unit.get('conflict'):
            skipped.append(f"Shelf {unit['shelf_id']}: 같은 ID에 다른 Shelf가 보임")
            continue
        disks = _drive_counts(unit) if unit['complete'] else None
        if internal_bays and unit['shelf_id'] == '00':
            internal = disks
            continue
        if unit.get('from_raid'):  # Shelf 정보 없이 디스크 위치로 계산한 Shelf: 모델은 우리 값을 그대로 둔다
            rows.append({'shelf_id': unit['shelf_id'], 'serial_number': '', 'product': None, 'disks': disks})
            if disks is None:
                skipped.append(f"Shelf {unit['shelf_id']}: 스페어 위치를 알 수 없음")
            continue
        product = resolve_shelf_product(unit['model'], products)
        if not product:
            skipped.append(f"Shelf {unit['shelf_id']}: 우리 모델에 없음({unit['model'] or '모델명 없음'})")
            continue
        if disks is None:
            skipped.append(f"Shelf {unit['shelf_id']}: 디스크 정보 없음")
        rows.append({'shelf_id': unit['shelf_id'], 'serial_number': unit['serial_number'], 'product': product, 'disks': disks})
    return {'shelves': rows, 'internal': internal, 'skipped': skipped}, None


def _part_counts(disks, parts):
    """{(X357, SSD): 20} → {Part pk: 20}. 같은 X+숫자의 Part가 없으면 새로 만든다."""
    counts = Counter()
    for (model, dtype), count in disks.items():
        part = parts.get(model)
        if part is None:
            part = parts[model] = Part.objects.create(part_number=model, category='disk', part_type=(dtype or '미확인')[:50],
                                                      description='Active IQ 동기화에서 자동 등록')
        counts[part.pk] += count
    return counts


def overwrite_installbase_shelves(installbase, plan, parts):
    """Active IQ가 보고한 Shelf만 Shelf ID 기준으로 맞춘다. 보고하지 않은 Shelf는 값이 없는 것이라 지우지 않는다.
    Rack에 놓인 Shelf는 높이가 다른 모델로 바꾸지 않는다. 바뀌었으면 True."""
    existing = {shelf.shelf_id: shelf for shelf in installbase.shelves.select_related('product').prefetch_related('disks', 'rack_placements')}
    changed = False
    if plan['internal'] is not None:
        wanted = _part_counts(plan['internal'], parts)
        current = Counter({disk.part_id: disk.quantity for disk in installbase.internal_disks.all()})
        if current != wanted:
            installbase.internal_disks.all().delete()
            InternalDisk.objects.bulk_create([InternalDisk(install_base=installbase, part_id=pk, quantity=n) for pk, n in wanted.items()])
            changed = True
    for row in plan['shelves']:
        shelf = existing.get(row['shelf_id'])
        if shelf is None and row['product'] is None:
            continue  # 모델을 모르는 Shelf는 새로 만들지 않는다
        if shelf is None:
            shelf = InstallBaseShelf.objects.create(install_base=installbase, product=row['product'],
                                                    shelf_id=row['shelf_id'], serial_number=row['serial_number'])
            changed = True
        else:
            fields = []
            placed = bool(shelf.rack_placements.all())
            if row['product'] and shelf.product_id != row['product'].pk and not (placed and shelf.product.unit_height != row['product'].unit_height):
                shelf.product = row['product']
                fields.append('product')
            if row['serial_number'] and shelf.serial_number != row['serial_number']:
                shelf.serial_number = row['serial_number']
                fields.append('serial_number')
            if fields:
                shelf.save(update_fields=fields)
                changed = True
        if row['disks'] is None:
            continue  # Active IQ가 디스크를 주지 않은 Shelf는 우리 디스크 구성을 그대로 둔다
        wanted_disks = _part_counts(row['disks'], parts)
        current = Counter()
        for disk in shelf.disks.all():
            current[disk.part_id] += disk.quantity
        if current != wanted_disks:
            shelf.disks.all().delete()
            ShelfDisk.objects.bulk_create([ShelfDisk(shelf=shelf, part_id=pk, quantity=n) for pk, n in wanted_disks.items()])
            changed = True
    return changed


def sync_installbase_shelves(pair_units):
    """[(노드 시리얼들, units)] → 연동이 켜진 장비의 Shelf 구성을 Active IQ 값으로 맞춘다. AFX는 Shelf를 클러스터가 공유해 뺀다.
    장비의 노드 시리얼이 HA 쌍과 정확히 같고 그런 쌍이 하나뿐일 때만 덮어쓴다(다른 쌍의 Shelf가 섞이지 않게)."""
    products = list(Product.objects.filter(device_type='shelf'))
    matches = {}
    for serials, units in pair_units:
        serials = {serial for serial in serials if serial}
        if not serials:
            continue
        targets = InstallBase.objects.filter(deleted_at__isnull=True, active_iq_enabled=True).filter(
            Q(serial_number_1__in=serials) | Q(serial_number_2__in=serials)).exclude(product__lineup='AFX').select_related('product')
        for installbase in targets:
            if {s for s in (installbase.serial_number_1, installbase.serial_number_2) if s} == serials:
                matches.setdefault(installbase.pk, (installbase, []))[1].append(units)
    parts = None
    for installbase, unit_lists in matches.values():
        if len(unit_lists) != 1:
            continue
        plan, _reason = desired_shelves(unit_lists[0], products, has_internal_bays(installbase))
        if plan is None:
            continue  # 받은 값이 없거나 불완전하면 손으로 넣은 구성을 그대로 둔다
        parts = parts if parts is not None else _disk_parts()
        try:
            with transaction.atomic():
                overwrite_installbase_shelves(installbase, plan, parts)
        except Exception:  # 한 장비의 Shelf 반영이 실패해도 나머지 동기화는 지킨다
            logger.exception('Active IQ Shelf 반영 실패: installbase %s', installbase.pk)
            parts = None  # 롤백으로 사라졌을 수 있는 자동 등록 Part를 다시 읽는다


def _our_disk_counts(disks):
    counts = Counter()
    for disk in disks:
        counts[disk_prefix(disk.part.part_number)] += disk.quantity
    return counts


def _aiq_disk_counts(drives):
    counts = Counter()
    for drive in drives:
        counts[drive['model']] += drive['count']
    return counts


def _disks_differ(ours, drives, complete, totals_differ):
    """Shelf 하나의 디스크가 Active IQ와 다른지. 완전한 값이면 그대로 비교한다.
    불완전한 값(Shelf 정보 없이 RAID 위치로만 계산해 스페어가 빠진 값)은 RAID에서 본 장수보다 적거나 HA 합계가 다를 때만 다르다."""
    theirs = _aiq_disk_counts(drives)
    if complete:
        return ours != theirs
    return totals_differ or any(ours[model] < count for model, count in theirs.items())


def _ha_totals_differ(installbase, summary_rows):
    """HA 쌍의 우리 디스크 모델별 합계가 Active IQ 디스크 요약(drivesSummary, 스페어 포함)과 다른지. 요약이 없으면 비교하지 않는다."""
    theirs = Counter()
    for model, count in summary_rows:
        theirs[disk_prefix(model)] += _number(count) or 0
    if not +theirs:
        return False
    ours = _our_disk_counts(installbase.internal_disks.all())
    for shelf in installbase.shelves.all():
        ours += _our_disk_counts(shelf.disks.all())
    return +ours != +theirs


def disk_mismatch_reasons():
    """목록용: 장비 상세(compare_with_installbase)와 같은 기준으로 디스크 구성이 Active IQ 실제값과 다른 장비 {pk: [사유]}.
    Active IQ가 Shelf 정보를 주지 않은 장비는 비교할 수 없어 빠진다."""
    assets = list(InstallBase.objects.filter(deleted_at__isnull=True, active_iq_enabled=True)
                  .select_related('product').prefetch_related('shelves__disks__part', 'internal_disks__part'))
    serials = [serial for ib in assets for serial in (ib.serial_number_1, ib.serial_number_2) if serial]
    afx_serials = {ib.pk: afx_cluster_serials(ib) for ib in assets if getattr(afx_shelf_owner(ib), 'pk', None) == ib.pk}
    serials += [serial for group in afx_serials.values() for serial in group]
    by_serial, summary_by_serial = defaultdict(list), defaultdict(list)
    for row in ActiveIQShelfDetail.objects.filter(system__serial_number__in=serials).values(
            'system__serial_number', 'system__cluster__cluster_name', 'shelf_id', 'drives', 'complete'):
        by_serial[row['system__serial_number']].append(row)
    for serial, cluster, model, count in ActiveIQDrive.objects.filter(system__serial_number__in=serials).values_list(
            'system__serial_number', 'system__cluster__cluster_name', 'drive_model', 'count'):
        summary_by_serial[serial].append((cluster, model, count))
    result = {}
    for ib in assets:
        cluster = (ib.cluster_name or '').strip()
        if ib.product.lineup == 'AFX' and ib.pk not in afx_serials:
            continue  # AFX는 Shelf를 관리하는 HA 쌍에서 클러스터 전체로 한 번만 비교한다
        ib_serials = afx_serials.get(ib.pk) or [serial for serial in (ib.serial_number_1, ib.serial_number_2) if serial]
        details = {row['shelf_id']: row for serial in ib_serials
                   for row in by_serial.get(serial, []) if row['system__cluster__cluster_name'] == cluster}
        if not details:
            continue
        totals_differ = ib.pk not in afx_serials and not all(row['complete'] for row in details.values()) and _ha_totals_differ(
            ib, [(model, count) for serial in ib_serials for c, model, count in summary_by_serial.get(serial, []) if c == cluster])
        reasons = []
        internal = details.pop('00', None) if has_internal_bays(ib) else None
        if internal is not None and _disks_differ(_our_disk_counts(ib.internal_disks.all()), internal['drives'], internal['complete'], totals_differ):
            reasons.append('내장 디스크')
        mine_ids = set()
        for shelf in ib.shelves.all():
            mine_ids.add(shelf.shelf_id)
            row = details.get(shelf.shelf_id)
            if row is not None and _disks_differ(_our_disk_counts(shelf.disks.all()), row['drives'], row['complete'], totals_differ):
                reasons.append(f'Shelf {shelf.shelf_id}')
        extra = sorted(set(details) - mine_ids)
        if extra:
            reasons.append('미입력 Shelf ' + ', '.join(extra))
        if reasons:
            result[ib.pk] = reasons
    return result


def compare_with_installbase(installbase):
    """장비 상세용: 우리 Shelf마다 Active IQ 실제값(shelf.aiq)과 차이(shelf.aiq_diff)를 붙이고, Active IQ에만 있는 Shelf를 돌려준다.
    연동이 꺼졌거나 받은 값이 없으면 None."""
    serials = [s for s in (installbase.serial_number_1, installbase.serial_number_2) if s]
    owner = afx_shelf_owner(installbase)
    if owner is not None:
        if owner.pk != installbase.pk:
            return None  # AFX 비교는 Shelf를 관리하는 HA 쌍 한 곳에만 보여 준다
        serials = afx_cluster_serials(installbase)
    if not installbase.active_iq_enabled or not serials:
        return None
    # 이름이 바뀐 클러스터의 옛 기록이 남아 있을 수 있어 지금 클러스터 이름으로도 거른다
    details = {d.shelf_id: d for d in ActiveIQShelfDetail.objects.filter(
        system__serial_number__in=serials, system__cluster__cluster_name=(installbase.cluster_name or '').strip())}
    if not details:
        return None
    products = list(Product.objects.filter(device_type='shelf'))
    for detail in details.values():
        detail.drive_labels = [f"{d['model']} · {d['type'] or '종류 미상'} · {_size(d['capacity_kib'])} × {d['count']}" for d in detail.drives]
    # AFX 노드 요약은 서로 겹쳐 HA 합계로 비교할 수 없다
    totals_differ = owner is None and not all(d.complete for d in details.values()) and _ha_totals_differ(installbase, ActiveIQDrive.objects.filter(
        system__serial_number__in=serials, system__cluster__cluster_name=(installbase.cluster_name or '').strip()).values_list('drive_model', 'count'))
    installbase.aiq_internal = details.pop('00', None) if has_internal_bays(installbase) else None
    if installbase.aiq_internal:
        installbase.aiq_internal.model = installbase.aiq_internal.model or 'Internal'  # 화면 표시용, 저장하지 않는다
        differ = _disks_differ(_our_disk_counts(installbase.internal_disks.all()), installbase.aiq_internal.drives,
                               installbase.aiq_internal.complete, totals_differ)
        installbase.aiq_internal_diff = '디스크 다름' if differ else ''
    for shelf in installbase.shelves.all():
        detail = details.get(shelf.shelf_id)
        shelf.aiq = detail
        if detail is None:
            shelf.aiq_diff = 'Active IQ에 없음'
            continue
        product = resolve_shelf_product(detail.model, products)
        problems = []
        if detail.model and (product is None or product.pk != shelf.product_id):
            problems.append('모델')
        if detail.serial_number and shelf.serial_number and detail.serial_number != shelf.serial_number:
            problems.append('시리얼')
        if _disks_differ(_our_disk_counts(shelf.disks.all()), detail.drives, detail.complete, totals_differ):
            problems.append('디스크')
        shelf.aiq_diff = ' · '.join(problems) + ' 다름' if problems else ''
    mine_ids = {shelf.shelf_id for shelf in installbase.shelves.all()}
    return [detail for shelf_id, detail in sorted(details.items()) if shelf_id not in mine_ids]
