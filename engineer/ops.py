"""일괄 작업 계산·적용·되돌리기(SPEC.md 2장 표). 미리보기(plan)와 적용(apply)이 같은 compute()를 쓴다.

클러스터 상태는 {'p': 주담당 user_id 또는 None, 's': [부담당 user_id, ...(정렬)]}.
클러스터 id는 정기점검과 같이 그 클러스터 살아 있는 행 중 가장 작은 pk(대표 행).
"""
from django.contrib.auth import get_user_model
from django.db import transaction

from installbase.models import InstallBase

from .models import Assignment, ChangeBatch, ChangeItem, EngineerRule

OPS = dict(ChangeBatch.OPS)
OLD_PRIMARY = {'sub': '부담당으로 내림', 'remove': '빼기'}


class OpError(ValueError):
    pass


# ── 사람 ──
def person_name(u):
    return (f'{u.last_name}{u.first_name}' or u.username) if u else ''


def is_resigned(u):
    profile = getattr(u, 'profile', None)
    return bool(profile and profile.is_resigned)


def rank_name(u, rank_names):
    profile = getattr(u, 'profile', None)
    return rank_names.get(profile.user_rank, profile.user_rank) if profile else ''


def is_engineer(u, rule, rank_names, included=None):
    """엔지니어 = 제외 직급이 아니거나 예외로 포함한 사람(퇴사 여부는 따로 본다)."""
    if included is None:
        included = set(rule.included_users.values_list('pk', flat=True))
    return rank_name(u, rank_names) not in rule.excluded_ranks or u.pk in included


def can_assign(u, rule, rank_names, included=None):
    """새로 배정할 수 있는 사람: 재직(퇴사 표시 없음, 계정 사용 중) 엔지니어."""
    return u.is_active and not is_resigned(u) and is_engineer(u, rule, rank_names, included)


def _rank_names():
    from installbase.models import UserRank
    return dict(UserRank.objects.values_list('code', 'name'))


# ── 클러스터 ──
def clusters_for_ids(ids):
    """대표 행 id → [(id, (customer_id, cluster_name), 대표 행)]. 삭제한 장비·대표 행이 아닌 id는 OpError."""
    from django.db.models import Min
    ids = [int(i) for i in ids]
    reps = {r.pk: r for r in InstallBase.objects.filter(pk__in=ids).select_related('customer')}
    keys = {(r.customer_id, r.cluster_name) for r in reps.values()}
    first = {(x['customer_id'], x['cluster_name']): x['m'] for x in InstallBase.objects.filter(deleted_at__isnull=True, customer_id__in={k[0] for k in keys})
             .values('customer_id', 'cluster_name').annotate(m=Min('pk'))}
    out = []
    for i in dict.fromkeys(ids):
        r = reps.get(i)
        if r is None or r.deleted_at:
            raise OpError('삭제했거나 없는 장비가 들어 있습니다. 목록을 새로 고쳐 주세요.')
        if first.get((r.customer_id, r.cluster_name)) != r.pk:
            raise OpError('클러스터 대표 장비가 아닌 id가 들어 있습니다. 목록을 새로 고쳐 주세요.')
        out.append((r.pk, (r.customer_id, r.cluster_name), r))
    return out


def states(keys):
    st = {k: {'p': None, 's': []} for k in keys}
    if not keys:
        return st
    customers = {k[0] for k in keys}
    for a in Assignment.objects.filter(customer_id__in=customers).values('customer_id', 'cluster_name', 'user_id', 'role'):
        k = (a['customer_id'], a['cluster_name'])
        if k in st:
            if a['role'] == Assignment.PRIMARY:
                st[k]['p'] = a['user_id']
            else:
                st[k]['s'].append(a['user_id'])
    for v in st.values():
        v['s'].sort()
    return st


def board():
    """배정 화면 데이터: 클러스터 목록(삭제한 클러스터 포함, del 표시)과 사람 목록."""
    groups = {}
    for r in InstallBase.objects.order_by('pk').values(
            'pk', 'customer_id', 'customer__name', 'cluster_name', 'cluster_mgmt_ip', 'serial_number_1', 'serial_number_2',
            'idc_location__name', 'deleted_at', 'product__controller_node_count'):
        g = groups.setdefault((r['customer_id'], r['cluster_name']), {'live': [], 'dead': []})
        g['dead' if r['deleted_at'] else 'live'].append(r)
    st = states(list(groups))
    clusters = []
    for key, g in groups.items():
        rows = g['live'] or g['dead']  # 살아 있는 행이 있으면 그것만 센다
        clusters.append({
            'id': rows[0]['pk'], 'name': key[1], 'customer': rows[0]['customer__name'],
            'site': ', '.join(dict.fromkeys(r['idc_location__name'] for r in rows if r['idc_location__name'])),
            'ip': next((r['cluster_mgmt_ip'] for r in rows if r['cluster_mgmt_ip']), ''),
            'serials': [x for r in rows for x in (r['serial_number_1'], r['serial_number_2']) if x],
            'nodes': sum(1 if r['product__controller_node_count'] == 1 else 2 for r in rows),
            'del': not g['live'], **st[key]})
    clusters.sort(key=lambda c: (c['del'], c['customer'].lower(), c['name'].lower()))
    rule, ranks = EngineerRule.get(), _rank_names()
    included = set(rule.included_users.values_list('pk', flat=True))
    involved = set(Assignment.objects.values_list('user_id', flat=True))
    people = []
    for u in get_user_model().objects.select_related('profile').order_by('last_name', 'first_name', 'username'):
        can = can_assign(u, rule, ranks, included)
        if can or u.pk in involved:
            people.append({'id': u.pk, 'name': person_name(u), 'rank': rank_name(u, ranks), 'resigned': is_resigned(u), 'inactive': not u.is_active, 'can': can})
    return {'clusters': clusters, 'people': people, 'excluded_ranks': rule.excluded_ranks}


def summary():
    """현황 탭: 엔지니어별 고객사별 주/부 클러스터·노드. 배정마다 노드 수를 서브쿼리 annotate로 붙여 쿼리 한 번에 센다.
    살아 있는 장비가 없는 클러스터(삭제한 장비)는 빠진다."""
    from django.db.models import Case, IntegerField, OuterRef, Subquery, Sum, Value, When
    node_count = (InstallBase.objects
                  .filter(customer_id=OuterRef('customer_id'), cluster_name=OuterRef('cluster_name'), deleted_at__isnull=True)
                  .values('customer_id')
                  .annotate(n=Sum(Case(When(product__controller_node_count=1, then=Value(1)), default=Value(2), output_field=IntegerField())))
                  .values('n'))
    rows = (Assignment.objects.annotate(nodes=Subquery(node_count, output_field=IntegerField()))
            .filter(nodes__isnull=False).values('user_id', 'role', 'customer__name', 'nodes'))
    out = {}
    for r in rows:
        e = out.setdefault(r['user_id'], {'id': r['user_id'], 'pn': 0, 'sn': 0, 'pc': 0, 'sc': 0, 'cu': {}})
        c = e['cu'].setdefault(r['customer__name'], {'name': r['customer__name'], 'pc': 0, 'sc': 0, 'pn': 0, 'sn': 0})
        k = 'p' if r['role'] == Assignment.PRIMARY else 's'
        for d in (e, c):
            d[k + 'n'] += r['nodes']
            d[k + 'c'] += 1
    for e in out.values():
        e['cu'] = sorted(e['cu'].values(), key=lambda c: (-(c['pn'] + c['sn']), c['name']))
    return {'engineers': list(out.values())}


# ── 계산(표 그대로) ──
def compute(before, op, a, b=None, old_primary='sub'):
    """→ (after, 건너뜀 사유 또는 '')."""
    p, s = before['p'], list(before['s'])
    involved = a == p or a in s
    if op == 'add':
        if involved:
            return before, '이미 주담당' if a == p else '이미 부담당'
        s.append(a)
    elif op == 'primary':
        if a == p:
            return before, '이미 주담당'
        if a in s:
            s.remove(a)
        if p is not None and old_primary == 'sub':
            s.append(p)
        p = a
    elif op == 'remove':
        if not involved:
            return before, '담당 아님'
        if a == p:
            p = None
        else:
            s.remove(a)
    elif op == 'replace':
        if not involved:
            return before, '담당 아님'
        b_involved = b == p or b in s
        if a == p:
            p = None
            if b in s:  # A가 주였고 B가 부였으면 B가 주로 올라간다
                s.remove(b)
            p = b
        else:
            s.remove(a)
            if not b_involved:
                s.append(b)
    else:
        raise OpError('알 수 없는 작업입니다.')
    return {'p': p, 's': sorted(s)}, ''


def _validate(op, a, b, old_primary):
    U = get_user_model()
    if op not in ('add', 'primary', 'remove', 'replace'):
        raise OpError('작업을 고르세요.')
    users = {u.pk: u for u in U.objects.filter(pk__in=[x for x in (a, b) if x]).select_related('profile')}
    ua, ub = users.get(a), users.get(b)
    if ua is None:
        raise OpError('엔지니어를 고르세요.')
    rule, ranks = EngineerRule.get(), _rank_names()
    if op in ('add', 'primary') and not can_assign(ua, rule, ranks):
        raise OpError(f'{person_name(ua)}은(는) 새로 배정할 수 있는 엔지니어가 아닙니다(퇴사·비활성 계정 또는 제외 직급).')
    if op == 'replace':
        if ub is None:
            raise OpError('넘겨받을 엔지니어를 고르세요.')
        if ub.pk == ua.pk:
            raise OpError('같은 사람으로는 교체할 수 없습니다.')
        if not can_assign(ub, rule, ranks):
            raise OpError(f'{person_name(ub)}은(는) 새로 배정할 수 있는 엔지니어가 아닙니다(퇴사·비활성 계정 또는 제외 직급).')
    if op == 'primary' and old_primary not in OLD_PRIMARY:
        raise OpError('기존 주담당 처리 방법을 고르세요.')
    return ua, ub


def describe(op, ua, ub, old_primary):
    if op == 'replace':
        return f'담당 교체: {person_name(ua)} → {person_name(ub)}'
    if op == 'primary':
        return f'주담당 지정: {person_name(ua)} (기존 주담당 {OLD_PRIMARY[old_primary]})'
    return f'{OPS[op]}: {person_name(ua)}'


def plan(ids, op, a, b=None, old_primary='sub'):
    """DB를 바꾸지 않고 클러스터별 전·후를 계산한다."""
    ua, ub = _validate(op, a, b, old_primary)
    found = clusters_for_ids(ids)
    if not found:
        raise OpError('장비를 고르세요.')
    st = states([k for _, k, _ in found])
    rows = []
    for cid, key, rep in found:
        before = st[key]
        after, skip = compute(before, op, a, b, old_primary)
        rows.append({'id': cid, 'key': key, 'name': rep.cluster_name, 'customer': rep.customer.name, 'before': before, 'after': after,
                     'skip': skip, 'changed': not skip and after != before,
                     'warn': '주담당 없어짐' if not skip and before['p'] is not None and after['p'] is None else ''})
    return {'description': describe(op, ua, ub, old_primary), 'rows': rows,
            'changed': sum(r['changed'] for r in rows), 'skipped': sum(bool(r['skip']) for r in rows),
            'lost_primary': sum(bool(r['warn']) for r in rows)}


# ── 저장 ──
def _write(key, state):
    Assignment.objects.filter(customer_id=key[0], cluster_name=key[1]).delete()
    objs = [Assignment(customer_id=key[0], cluster_name=key[1], user_id=u, role='S') for u in state['s']]
    if state['p'] is not None:
        objs.append(Assignment(customer_id=key[0], cluster_name=key[1], user_id=state['p'], role='P'))
    Assignment.objects.bulk_create(objs)
    mirror(key, state)


def mirror_current(key):
    """배정이 있는 클러스터면 지금 배정을 그 클러스터 장비들의 옛 필드에 맞춘다(장비 추가·이동·복구 때)."""
    st = states([key])[key]
    if st['p'] is not None or st['s']:
        mirror(key, st)


def mirror(key, state):
    """기존 장비 화면·검색·보고서가 쓰는 InstallBase.assigned_engineers를 주+부로 맞춘다.
    중간 표에 직접 써서 m2m 신호가 나가지 않으므로 기존 '변경 이력'에는 남지 않는다(사용자 결정)."""
    through = InstallBase.assigned_engineers.through
    rows = list(InstallBase.objects.filter(customer_id=key[0], cluster_name=key[1], deleted_at__isnull=True).values_list('pk', flat=True))
    users = ([state['p']] if state['p'] is not None else []) + state['s']
    through.objects.filter(installbase_id__in=rows).delete()
    through.objects.bulk_create([through(installbase_id=r, user_id=u) for r in rows for u in users])


def apply(user, ids, op, a, b=None, old_primary='sub'):
    """적용 시점에 다시 계산한다(미리보기 뒤에 누가 바꿨을 수 있으므로)."""
    with transaction.atomic():
        result = plan(ids, op, a, b, old_primary)
        batch = ChangeBatch.objects.create(created_by=user, op=op, description=result['description'],
                                           params={'a': a, 'b': b, 'old_primary': old_primary if op == 'primary' else None},
                                           skipped=result['skipped'])
        for r in result['rows']:
            if r['changed']:
                _write(r['key'], r['after'])
                ChangeItem.objects.create(batch=batch, customer_id=r['key'][0], cluster_name=r['key'][1], before=r['before'], after=r['after'])
    result['batch'] = batch.pk
    return result


def undo(user, batch_id):
    """각 클러스터가 그 작업 직후 상태 그대로일 때만 되돌린다. 이후 다시 바뀐 클러스터는 건너뛴다."""
    with transaction.atomic():
        batch = ChangeBatch.objects.select_for_update().filter(pk=batch_id).first()
        if batch is None:
            raise OpError('작업을 찾을 수 없습니다.')
        if batch.op == 'undo':
            raise OpError('되돌리기 작업은 다시 되돌릴 수 없습니다.')
        if batch.undone_by_id:
            raise OpError('이미 되돌린 작업입니다.')
        items = list(batch.items.all())
        st = states([(i.customer_id, i.cluster_name) for i in items])
        new = ChangeBatch.objects.create(created_by=user, op='undo', description=f'되돌리기: {batch.description}', params={'batch': batch.pk})
        done = skipped = 0
        for i in items:
            key = (i.customer_id, i.cluster_name)
            if st[key] != _norm(i.after):
                skipped += 1
                continue
            _write(key, _norm(i.before))
            ChangeItem.objects.create(batch=new, customer_id=key[0], cluster_name=key[1], before=_norm(i.after), after=_norm(i.before))
            done += 1
        new.skipped = skipped
        new.save(update_fields=['skipped'])
        batch.undone_by = new
        batch.save(update_fields=['undone_by'])
    return {'batch': new.pk, 'changed': done, 'skipped': skipped}


def _norm(state):
    return {'p': state.get('p'), 's': sorted(state.get('s') or [])}


HISTORY_LIMIT = 100


def history():
    """변경 이력 탭: 최근 작업부터 HISTORY_LIMIT개. 항목 안 사람 이름도 함께 돌려준다."""
    from django.db.models import Prefetch
    batches = list(ChangeBatch.objects.select_related('created_by')
                   .prefetch_related(Prefetch('items', queryset=ChangeItem.objects.select_related('customer')))[:HISTORY_LIMIT])
    ids = {u for b in batches for i in b.items.all() for st in (i.before, i.after) for u in [st.get('p'), *(st.get('s') or [])] if u}
    users = get_user_model().objects.filter(pk__in=ids).select_related('profile')
    people = {u.pk: {'name': person_name(u), 'resigned': is_resigned(u), 'inactive': not u.is_active} for u in users}
    out = [{'id': b.pk, 'at': b.created_at.isoformat(), 'by': person_name(b.created_by), 'description': b.description, 'op': b.op,
            'skipped': b.skipped, 'undone': b.undone_by_id is not None, 'undoable': b.op != 'undo' and b.undone_by_id is None,
            'items': [{'name': i.cluster_name, 'customer': i.customer.name, 'before': _norm(i.before), 'after': _norm(i.after)} for i in b.items.all()]}
           for b in batches]
    return {'batches': out, 'people': people, 'limit': HISTORY_LIMIT}


# ── 엔지니어 기준 ──
RANK_MAX = 50


def rule_info():
    """설정 창 데이터: 제외 직급, 직급 목록, 예외 포함 후보(재직 사용자 전체 — 창에서 직급을 바꾸면 후보가 달라지므로)."""
    from installbase.models import UserRank
    rule, ranks = EngineerRule.get(), _rank_names()
    users = [{'id': u.pk, 'name': person_name(u), 'rank': rank_name(u, ranks)}
             for u in get_user_model().objects.select_related('profile').order_by('last_name', 'first_name', 'username')
             if u.is_active and not is_resigned(u)]
    return {'excluded_ranks': rule.excluded_ranks, 'ranks': list(UserRank.objects.order_by('name').values_list('name', flat=True)),
            'users': users, 'included': sorted(rule.included_users.values_list('pk', flat=True))}


def save_rule(excluded_ranks, included):
    if not isinstance(excluded_ranks, list) or not isinstance(included, list):
        raise OpError('입력값이 올바르지 않습니다.')
    ranks = []
    for r in excluded_ranks:
        r = str(r).strip()
        if not r or len(r) > RANK_MAX:
            raise OpError(f'직급 이름은 1~{RANK_MAX}자로 적어 주세요.')
        if r not in ranks:
            ranks.append(r)
    try:
        ids = {int(i) for i in included}
    except (TypeError, ValueError):
        raise OpError('입력값이 올바르지 않습니다.')
    users = list(get_user_model().objects.filter(pk__in=ids))
    if len(users) != len(ids):
        raise OpError('없는 사용자가 들어 있습니다. 새로 고쳐 주세요.')
    rule = EngineerRule.get()
    with transaction.atomic():
        rule.excluded_ranks = ranks
        rule.save(update_fields=['excluded_ranks'])
        rule.included_users.set(users)
    return rule_info()
