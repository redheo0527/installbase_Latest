"""리포트 작성 화면 상태 ↔ DB. 화면은 상태 전체를 JSON으로 보내고(자동 저장), 여기서 검증해 한 번에 반영한다.

클러스터는 InspectedCluster.cluster_id(대표 InstallBase 행 id)로 가리킨다. 뺀 클러스터는 excluded로 남겨 입력값을 지키다가 다시 추가하면 되살린다.
"""
from . import targets as T
import datetime

from django.db.models import Q
from django.utils import timezone

from .models import VERDICTS, CapacityFinding, CheckItem, CustomCheck, Inspection, InspectedCluster, ItemResult

KINDS = dict(CapacityFinding.TYPE)
OK_VERDICTS = {v for v, _ in VERDICTS} | {''}
MAX_CAPACITY_ROWS = 500
MAX_CUSTOM_ROWS = 50
LOOKBACK = {'monthly': 12, 'quarter': 4, 'half': 2}  # 지금 기간부터 몇 기간 전까지 고를 수 있나


class StateError(ValueError):
    pass


def _cluster_json(c):
    return {'id': c.cluster_id, 'name': c.name, 'customer': c.customer, 'site': c.site, 'mgmt_ip': c.mgmt_ip,
            'models': sorted({p.get('model', '') for p in c.ha_pairs if p.get('model')}),
            'nodes': sum(max(len(p.get('serials', [])), 1) for p in c.ha_pairs), 'excluded': c.excluded}


def items_json():
    return [{'id': i.pk, 'cat': i.category, 'name': i.name, 'command': i.command, 'criteria': i.criteria}
            for i in CheckItem.objects.filter(active=True)]


def state_json(insp):
    clusters = [c for c in insp.clusters.all() if c.cluster_id]
    by_pk = {c.pk: c.cluster_id for c in clusters}
    results = {}
    for r in ItemResult.objects.filter(inspected_cluster__in=clusters):
        results.setdefault(str(by_pk[r.inspected_cluster_id]), {})[str(r.item_id)] = {'v': r.verdict, 'm': r.memo}
    return {
        'title': insp.title, 'cycle': insp.cycle, 'period': insp.period.isoformat() if insp.period else '', 'customer_label': insp.customer_label, 'customer_contact': insp.customer_contact, 'date': insp.inspected_at.isoformat() if insp.inspected_at else '',
        'clusters': [_cluster_json(c) for c in clusters], 'results': results,
        'capacity': [{'c': by_pk[f.inspected_cluster_id], 't': f.kind, 'n': f.name, 'p': f.percent}
                     for f in CapacityFinding.objects.filter(inspected_cluster__in=clusters).order_by('inspected_cluster__order', '-percent', 'pk')],
        'custom': [{'name': c.name, 'scope': c.scope, 'expected': c.expected, 'value': c.value, 'verdict': c.verdict} for c in insp.custom_checks.all()],
        'opinion': insp.opinion, 'cap_warn': insp.cap_warn, 'cap_bad': insp.cap_bad,
    }


def _text(value, limit):
    return str(value if value is not None else '').strip()[:limit]


def _percent(value):
    p = int(value)
    if not 0 <= p <= 100:
        raise StateError('사용률은 0~100 사이여야 합니다.')
    return p


def sync_clusters(insp, ids):
    """화면의 장비 목록(대표 행 id 순서)으로 맞춘다. 목록에 없는 클러스터는 지우지 않고 excluded로 둔다."""
    wanted = T.clusters_for_ids(ids)
    have = {c.cluster_id: c for c in insp.clusters.all() if c.cluster_id}
    wanted_ids = [rep.pk for rep, _ in wanted]
    insp.clusters.exclude(cluster_id__in=wanted_ids).update(excluded=True)
    for order, (rep, rows) in enumerate(wanted):
        if rep.pk in have:
            InspectedCluster.objects.filter(pk=have[rep.pk].pk).update(order=order, excluded=False)
        else:
            InspectedCluster.objects.create(inspection=insp, cluster=rep, order=order, **T.snapshot(rep, rows))


def target_cycles(ids):
    """대상 장비의 점검 주기(Installbase 정기점검 값). 하나도 없으면 모든 주기."""
    cycles = [c for c in dict.fromkeys(rep.periodic_inspection for rep, _ in T.clusters_for_ids(ids)) if c in T.CYCLE_MONTHS]
    return cycles or list(T.CYCLE_MONTHS)


def _done_keys(insp, cycle, start):
    """이 기간에 다른 리포트로 점검을 마친 (고객사명, 클러스터명)."""
    reports = (Inspection.objects.filter(Q(cycle=cycle, period=start) | Q(cycle='', inspected_at__range=(start, T.period_end(cycle, start))))
               .exclude(pk=insp.pk).exclude(status=Inspection.DRAFT))
    return set(InspectedCluster.objects.filter(inspection__in=reports, excluded=False).values_list('customer', 'name'))


def period_options(insp, ids, cycle):
    """고를 수 있는 기간(최근 것부터). 아직 오지 않은 기간은 넣지 않고, 대상 장비가 모두 점검을 마친 기간은 done."""
    keys = {(rep.customer.name, rep.cluster_name) for rep, _ in T.clusters_for_ids(ids)}
    now = T.period_start(cycle, timezone.localdate())
    out = []
    for n in range(LOOKBACK[cycle]):
        start = T.add_months(now, -n * T.CYCLE_MONTHS[cycle])
        out.append({'v': start.isoformat(), 'l': T.period_label(cycle, start), 'done': bool(keys) and keys <= _done_keys(insp, cycle, start)})
    if insp.cycle == cycle and insp.period and all(o['v'] != insp.period.isoformat() for o in out):
        out.append({'v': insp.period.isoformat(), 'l': T.period_label(cycle, insp.period), 'done': False})  # 이미 고른 오래된 기간은 그대로 둔다
    return out


def _apply_period(insp, data, ids):
    cycle, period = data.get('cycle') or '', data.get('period') or ''
    if not period:
        return  # 아직 고르지 않음(점검 완료 때 막는다)
    try:
        start = datetime.date.fromisoformat(str(period))
    except ValueError:
        raise StateError('점검 기간이 올바르지 않습니다.')
    if (cycle, start) == (insp.cycle, insp.period):
        return
    if cycle not in target_cycles(ids):
        raise StateError('대상 장비의 점검 주기와 맞지 않습니다.')
    allowed = {o['v']: o['done'] for o in period_options(insp, ids, cycle)}
    if start.isoformat() not in allowed:
        raise StateError('고를 수 없는 점검 기간입니다.')
    if allowed[start.isoformat()]:
        raise StateError('대상 장비 모두 이미 점검을 마친 기간입니다.')
    insp.cycle, insp.period = cycle, start


def apply_state(insp, data):
    """검증 후 반영. 잘못된 값이 있으면 StateError(화면에 보여줄 문장)를 올린다. 호출하는 쪽에서 transaction으로 감싼다."""
    try:
        ids = [int(i) for i in data.get('clusters', [])]
        cap_warn, cap_bad = _percent(data.get('cap_warn', insp.cap_warn)), _percent(data.get('cap_bad', insp.cap_bad))
    except (TypeError, ValueError):
        raise StateError('입력값이 올바르지 않습니다.')
    if cap_warn >= cap_bad:
        raise StateError('조치 권고 기준은 주의 기준보다 커야 합니다.')
    _apply_period(insp, data, ids)
    insp.opinion = _text(data.get('opinion'), 5000)
    insp.customer_label = _text(data.get('customer_label'), 100).strip()
    insp.customer_contact = _text(data.get('customer_contact'), 100).strip()
    insp.cap_warn, insp.cap_bad = cap_warn, cap_bad
    sync_clusters(insp, ids)
    ics = {c.cluster_id: c for c in insp.clusters.all() if c.cluster_id}
    item_ids = set(CheckItem.objects.values_list('pk', flat=True))

    results = []
    for cid, items in (data.get('results') or {}).items():
        ic = ics.get(int(cid)) if str(cid).isdigit() else None
        if ic is None or not isinstance(items, dict):
            continue  # 리포트에 없는 클러스터 값은 버린다
        for iid, r in items.items():
            verdict = _text((r or {}).get('v'), 3)
            if not str(iid).isdigit() or int(iid) not in item_ids or verdict not in OK_VERDICTS:
                continue
            memo = _text(r.get('m'), 300)
            if verdict or memo:
                results.append(ItemResult(inspected_cluster=ic, item_id=int(iid), verdict=verdict, memo=memo))
    ItemResult.objects.filter(inspected_cluster__in=ics.values()).delete()
    ItemResult.objects.bulk_create(results)

    capacity, seen = [], set()
    for row in (data.get('capacity') or [])[:MAX_CAPACITY_ROWS]:
        try:
            ic, kind, name = ics.get(int(row['c'])), row.get('t'), _text(row.get('n'), 200)
            percent = _percent(row['p'])
        except (TypeError, ValueError, KeyError):
            raise StateError('용량 항목의 값이 올바르지 않습니다.')
        if ic is None or kind not in KINDS or not name or (ic.pk, kind, name) in seen:
            continue  # 같은 클러스터·유형·이름은 한 번만
        seen.add((ic.pk, kind, name))
        capacity.append(CapacityFinding(inspected_cluster=ic, kind=kind, name=name, percent=percent))
    CapacityFinding.objects.filter(inspected_cluster__in=ics.values()).delete()
    CapacityFinding.objects.bulk_create(capacity)

    custom = []
    for order, row in enumerate((data.get('custom') or [])[:MAX_CUSTOM_ROWS]):
        name = _text((row or {}).get('name'), 100)
        verdict = _text(row.get('verdict'), 3) if name else ''
        if name and verdict in OK_VERDICTS:
            custom.append(CustomCheck(inspection=insp, name=name, scope=_text(row.get('scope'), 100), expected=_text(row.get('expected'), 50),
                                      value=_text(row.get('value'), 100), verdict=verdict, order=order))
    insp.custom_checks.all().delete()
    CustomCheck.objects.bulk_create(custom)


def copy_from_previous(insp):
    """같은 고객사·서비스의 직전 리포트에서 리포트 고객사명·담당자와 고객 요청 항목(이름·대상·정상값)을 가져온다. 결과값은 비운다."""
    same = insp.__class__.objects.filter(customer=insp.customer, service_name=insp.service_name).exclude(pk=insp.pk).order_by('-created_at')
    named = same.exclude(customer_label='', customer_contact='').first()
    if named:
        insp.customer_label, insp.customer_contact = named.customer_label, named.customer_contact
        insp.save(update_fields=['customer_label', 'customer_contact'])
    prev = same.filter(custom_checks__isnull=False).first()
    if prev:
        CustomCheck.objects.bulk_create(CustomCheck(inspection=insp, name=c.name, scope=c.scope, expected=c.expected, order=c.order)
                                        for c in prev.custom_checks.all())
