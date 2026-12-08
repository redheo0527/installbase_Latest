"""점검 대상 계산과 장비 검색. Installbase에는 Cluster 모델이 없어 (customer, cluster_name)이 같은 InstallBase 행을 클러스터 하나로 묶는다."""
import re
import datetime
from collections import OrderedDict

from django.db.models import Q

from installbase.models import InstallBase

from .models import CYCLES

CYCLE_MONTHS = {'monthly': 1, 'quarter': 3, 'half': 6}
CYCLE_LABEL = dict(CYCLES)
LATE_FROM = datetime.date(2027, 1, 1)  # 2027년 1월부터 쓴다. 이전 점검 기간(2026년분)은 지연으로 세지 않는다


def period_start(cycle, day):
    months = CYCLE_MONTHS[cycle]
    return datetime.date(day.year, (day.month - 1) // months * months + 1, 1)


def add_months(day, n):
    month = day.month - 1 + n
    return datetime.date(day.year + month // 12, month % 12 + 1, 1)


def period_end(cycle, start):
    return add_months(start, CYCLE_MONTHS[cycle]) - datetime.timedelta(days=1)


def period_label(cycle, start):
    if cycle == 'quarter':
        return f'{start.year}년 {(start.month - 1) // 3 + 1}분기'
    if cycle == 'half':
        return f'{start.year}년 {"상" if start.month == 1 else "하"}반기'
    return f'{start.year}년 {start.month}월'


def live_rows():
    return InstallBase.objects.filter(deleted_at__isnull=True).select_related('customer', 'product', 'idc_location')


def mgmt_ip(rows):
    ip = next((r.cluster_mgmt_ip for r in rows if r.cluster_mgmt_ip), '')
    # 'cluster_mgmt : 10.x.x.x', '10.x.x.x/24', '10.x.x.x (cluster_mgmt : )' 등 자유 입력에서 IPv4만 꺼낸다
    m = re.search(r'\b\d{1,3}(?:\.\d{1,3}){3}\b', ip)
    return m.group(0) if m else ip.strip()


def node_count(row):
    return 1 if row.product and row.product.controller_node_count == 1 else 2


def ha_pairs(rows):
    return [{'model': r.product.model_name if r.product else '',
             'serials': [s for s in (r.serial_number_1, r.serial_number_2) if s]} for r in rows]


def group_clusters(rows):
    """InstallBase 행 → [(대표 행, [행…])]. 대표 행의 pk가 클러스터 id 역할을 한다."""
    groups = OrderedDict()
    for row in rows:
        groups.setdefault((row.customer_id, row.cluster_name), []).append(row)
    return [(sorted(g, key=lambda r: r.pk)[0], g) for g in groups.values()]


def cluster_json(rep, rows):
    sites = sorted({r.idc_location.name for r in rows if r.idc_location})
    return {
        'id': rep.pk, 'name': rep.cluster_name, 'customer': rep.customer.name, 'customer_id': rep.customer_id,
        'service': rep.service_name, 'site': ', '.join(sites), 'mgmt_ip': mgmt_ip(rows),
        'models': sorted({p['model'] for p in ha_pairs(rows) if p['model']}),
        'nodes': sum(node_count(r) for r in rows), 'cycle': CYCLE_LABEL.get(rep.periodic_inspection, ''),
    }


SEARCH_LIMIT = 100


def search_clusters(customer_id=None, q=''):
    rows = live_rows().order_by('customer__name', 'cluster_name', 'pk')
    if customer_id:
        rows = rows.filter(customer_id=customer_id)
    if q:
        hit = live_rows().filter(
            Q(cluster_name__icontains=q) | Q(cluster_mgmt_ip__icontains=q) | Q(node1_mgmt_ip__icontains=q) | Q(node2_mgmt_ip__icontains=q)
            | Q(product__model_name__icontains=q) | Q(serial_number_1__icontains=q) | Q(serial_number_2__icontains=q)
            | Q(idc_location__name__icontains=q) | Q(service_name__icontains=q) | Q(customer__name__icontains=q))
        keys = set(hit.values_list('customer_id', 'cluster_name'))  # 한 행만 맞아도 클러스터 전체를 보여준다
        rows = [r for r in rows if (r.customer_id, r.cluster_name) in keys]
    clusters = group_clusters(rows)
    return [cluster_json(rep, g) for rep, g in clusters[:SEARCH_LIMIT]], len(clusters)


def clusters_for_ids(ids):
    """대표 행 id 목록 → 그 클러스터의 현재 행 전체(삭제 제외). 순서는 ids 순서."""
    reps = {r.pk: r for r in live_rows().filter(pk__in=ids)}
    keys = [(reps[i].customer_id, reps[i].cluster_name) for i in ids if i in reps]
    q = Q(pk__in=[])
    for customer_id, name in keys:
        q |= Q(customer_id=customer_id, cluster_name=name)
    grouped = {(rep.customer_id, rep.cluster_name): (rep, g) for rep, g in group_clusters(live_rows().filter(q).order_by('pk'))}
    return [grouped[k] for k in dict.fromkeys(keys) if k in grouped]


def snapshot(rep, rows):
    sites = sorted({r.idc_location.name for r in rows if r.idc_location})
    return {'name': rep.cluster_name, 'customer': rep.customer.name, 'mgmt_ip': mgmt_ip(rows),
            'ontap_version': next((r.ontap_version for r in rows if r.ontap_version), ''),
            'site': ', '.join(sites), 'ha_pairs': ha_pairs(rows)}


def contract_span(row):
    """정기점검을 하는 계약 기간 (시작, 끝). 끝은 유지보수 종료일, 없으면 백계약 종료일. 모르면 None(제한 없음).
    유지보수 시작일이 아직 오지 않은 장비도 지금 점검 대상이라 시작 쪽은 막지 않는다."""
    return None, row.maintenance_end or row.contract_end_date


def in_contract(cluster, start, end):
    """점검 기간 [start, end]가 계약 기간과 하루라도 겹치면 그 기간의 점검 대상이다."""
    lo, hi = cluster['span']
    return (lo is None or lo <= end) and (hi is None or hi >= start)


def regular_clusters():
    """정기점검 대상 클러스터: InstallBase.periodic_inspection이 있는 장비를 (고객사, 클러스터명)으로 묶는다. 주기는 대표 행 기준."""
    rows = live_rows().exclude(periodic_inspection__in=['none', '']).prefetch_related('assigned_engineers').order_by('customer__name', 'cluster_name', 'pk')
    groups = [(rep, g) for rep, g in group_clusters(rows) if rep.periodic_inspection in CYCLE_MONTHS]
    roles = engineer_roles([(rep.customer_id, rep.cluster_name) for rep, _ in groups])
    out = []
    for rep, group in groups:
        role = roles.get((rep.customer_id, rep.cluster_name))
        if role:
            text, ids = role
        else:  # 담당 엔지니어 메뉴에 배정이 없는 클러스터는 예전처럼 장비의 담당자 필드
            engineers = OrderedDict((e.pk, f'{e.last_name}{e.first_name}' or e.username) for r in group for e in r.assigned_engineers.all())
            text, ids = ', '.join(engineers.values()) or '—', set(engineers)
        out.append({'customer': rep.customer, 'name': rep.cluster_name, 'rep_id': rep.pk, 'cycle': rep.periodic_inspection, 'span': contract_span(rep),
                    'service_name': rep.service_name, 'site': ', '.join(sorted({r.idc_location.name for r in group if r.idc_location})),
                    'engineers': text, 'engineer_ids': ids})
    return out


def engineer_roles(keys):
    """(고객사 id, 클러스터명) → ('주 김병수 · 부 석동주', {user id…}). 담당 엔지니어 메뉴의 주·부담당 기준."""
    from django.contrib.auth import get_user_model
    from engineer import ops
    st = {k: v for k, v in ops.states(keys).items() if v['p'] is not None or v['s']}
    users = {u.pk: u for u in get_user_model().objects.filter(pk__in={x for v in st.values() for x in [v['p'], *v['s']] if x}).select_related('profile')}
    name = lambda pk: ops.person_name(users[pk]) + (' (퇴사)' if ops.is_resigned(users[pk]) else '') if pk in users else f'#{pk}'
    out = {}
    for k, v in st.items():
        head = f'주 {name(v["p"])}' if v['p'] is not None else '주담당 없음'
        out[k] = (head + (' · 부 ' + ', '.join(name(x) for x in v['s']) if v['s'] else ''), {x for x in [v['p'], *v['s']] if x is not None})
    return out
