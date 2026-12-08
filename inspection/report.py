"""리포트 미리보기·PDF가 함께 쓰는 계산: 분야별 판정, 요약 KPI·문장, 빠진 입력 목록. 양식은 docs/inspection/prototype_report.html."""
from . import targets as T
from .models import CapacityFinding, CheckItem, EngineerSignature, ItemResult
from .signature import stored_data_url

# 판정 매트릭스 열: 점검 항목 분야 + 용량(작성 화면 '용량 사용량 주의'에서 계산)
MATRIX_CATS = [('hw', '하드웨어'), ('cluster', '클러스터·HA'), ('net', '네트워크'), ('cap', '용량'), ('dp', '데이터 보호'), ('sys', '시스템')]
LEVEL = {'ok': '정상', 'warn': '주의', 'bad': '조치 권고', 'none': '미입력'}
MARK = {'ok': '✓', 'warn': '!', 'bad': '✕', 'none': '–'}
KIND_LABEL = {'vol': '볼륨', 'aggr': 'Aggregate', 'inode': 'inode'}
SEVERITY = ['ok', 'none', 'warn', 'bad']


def _level(percent, insp):
    return 'bad' if percent >= insp.cap_bad else 'warn' if percent >= insp.cap_warn else 'ok'


def _nodes(cluster):
    return sum(max(len(p.get('serials', [])), 1) for p in cluster.ha_pairs)


def _worst(levels):
    return max(levels, key=SEVERITY.index, default='ok')


def _cluster_row(c, items, results, caps, insp, abnormal, problems):
    item_rows, by_cat, missing = [], {}, 0
    for it in items:
        r = results.get((c.pk, it.pk))
        v = r.verdict if r else ''
        missing += not v
        if v == 'bad':
            abnormal.append({'cluster': c.name, 'cat': it.get_category_display(), 'item': it.name, 'memo': r.memo})
            if not r.memo.strip():
                problems.append(f'{c.name} · {it.name}: 비정상 내용이 비어 있습니다.')
        item_rows.append({'item': it, 'verdict': v or 'none', 'label': LEVEL[v or 'none'], 'memo': r.memo if r else ''})
        by_cat.setdefault(it.category, []).append(v or 'none')
    if missing:
        problems.append(f'{c.name}: 점검 항목 {missing}개가 입력되지 않았습니다.')
    cap_rows = [{'f': f, 'level': _level(f.percent, insp), 'kind': KIND_LABEL[f.kind]} for f in caps.get(c.pk, [])]
    for r in cap_rows:
        r['label'] = LEVEL[r['level']]
    verdicts = {k: _worst(v) for k, v in by_cat.items()}
    verdicts['cap'] = _worst(r['level'] for r in cap_rows)
    overall = _worst(verdicts.values())
    return {'c': c, 'nodes': _nodes(c), 'items': item_rows, 'caps': cap_rows, 'overall': overall, 'overall_label': LEVEL[overall],
            'matrix': [{'v': verdicts.get(k, 'ok'), 'm': MARK[verdicts.get(k, 'ok')]} for k, _ in MATRIX_CATS]}


def _lead(insp, rows, abnormal):
    cap_all = [r for row in rows for r in row['caps'] if r['level'] != 'ok']
    cap_bad = sum(r['level'] == 'bad' for r in cap_all)
    cap_clusters = sum(1 for row in rows if any(r['level'] != 'ok' for r in row['caps']))
    core_bad = sum(1 for a in abnormal if a['cat'] in ('하드웨어', '클러스터·HA', '네트워크'))
    lead = ['전 클러스터 하드웨어·클러스터·네트워크 상태는 정상입니다.' if not core_bad
            else f'하드웨어·클러스터·네트워크에서 비정상 {core_bad}건이 확인되었습니다. 내용은 특이사항을 참고해 주십시오.']
    if cap_bad:
        lead.append(f'용량 {insp.cap_warn}% 이상 항목이 {cap_clusters}개 클러스터에서 {len(cap_all)}건 확인되었고, '
                    f'이 중 {cap_bad}건은 {insp.cap_bad}% 이상으로 정리 또는 증설을 권고드립니다.')
    elif cap_all:
        lead.append(f'용량 {insp.cap_warn}% 이상 항목이 {cap_clusters}개 클러스터에서 {len(cap_all)}건 확인되었습니다.')
    else:
        lead.append(f'용량 사용률 {insp.cap_warn}% 이상 항목은 없습니다.')
    if len(abnormal) > core_bad:
        lead.append(f'데이터 보호·시스템 분야에서 비정상 {len(abnormal) - core_bad}건이 확인되었습니다.')
    kpi = {'hw_bad': sum(1 for a in abnormal if a['cat'] in ('하드웨어', '클러스터·HA')), 'cap': len(cap_all), 'cap_bad': cap_bad}
    return ' '.join(lead), kpi


def build(insp):
    items = list(CheckItem.objects.filter(active=True))
    clusters = [c for c in insp.clusters.all() if not c.excluded]
    results = {(r.inspected_cluster_id, r.item_id): r for r in ItemResult.objects.filter(inspected_cluster__in=clusters)}
    caps = {}
    for f in CapacityFinding.objects.filter(inspected_cluster__in=clusters).order_by('-percent', 'name'):
        caps.setdefault(f.inspected_cluster_id, []).append(f)

    abnormal, problems = [], []
    rows = [_cluster_row(c, items, results, caps, insp, abnormal, problems) for c in clusters]
    if not clusters:
        problems.append('점검 대상 장비가 없습니다.')
    if not insp.title.strip():
        problems.append('리포트 제목(서비스명)이 비어 있습니다.')
    if not (insp.cycle and insp.period):
        problems.append('점검 기간(년월·분기)을 선택하세요.')
    if not insp.inspected_at:
        problems.append('점검일이 비어 있습니다.')
    author_name = (f'{insp.author.last_name}{insp.author.first_name}' or insp.author.username) if insp.author else ''
    sig = EngineerSignature.objects.filter(user_id=insp.author_id).first() if insp.author_id else None
    signature_url = stored_data_url(sig)
    if insp.author_id and not signature_url:
        problems.append(f'{author_name}의 서명이 등록되지 않았습니다. 정기점검 화면의 \'내 서명\'에서 등록하세요.')
    custom = list(insp.custom_checks.all())
    problems += [f'고객 요청 항목 "{cc.name}"의 판정이 비어 있습니다.' for cc in custom if not cc.verdict]
    lead, kpi = _lead(insp, rows, abnormal)

    customers = list(dict.fromkeys(c.customer for c in clusters if c.customer)) or ([insp.customer.name] if insp.customer else [])
    sites = list(dict.fromkeys(c.site for c in clusters if c.site))
    single = len(rows) == 1
    return {
        'insp': insp, 'rows': rows, 'single': single, 'one': rows[0] if single else None, 'items': items,
        'cats': MATRIX_CATS, 'level': LEVEL, 'mark': MARK, 'abnormal': abnormal, 'problems': problems,
        'customer': insp.customer_label or ', '.join(customers), 'contact': insp.customer_contact, 'site': sites[0] if len(sites) == 1 else (f'사이트 {len(sites)}곳' if sites else ''),
        'period_title': f'{T.period_label(insp.cycle, insp.period)} 정기점검 리포트' if insp.cycle and insp.period else '',
        'node_total': sum(r['nodes'] for r in rows), 'kpi': kpi, 'lead': lead, 'custom': custom,
        'cap_groups': [r for r in rows if r['caps']], 'pages': 2 if single else 5,
        'author_name': author_name, 'signature_url': signature_url,  # 서명은 data: 주소로 넣어 PDF에도 그대로 들어간다
    }
