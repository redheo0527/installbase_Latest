"""AutoSupport 수신 상태와 Active IQ 위험(Risk) 모니터링.

값은 sync_active_iq_health(매일)와 sync_active_iq_clusters(주 1회)가 채운다. 이 화면은 DB만 읽는다.
"""
from collections import OrderedDict, defaultdict
from datetime import timedelta

from django.utils.html import format_html, format_html_join
from django.contrib.auth.decorators import login_required
from django.db.models import Q
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone

from .models import ActiveIQCluster, ActiveIQRisk, ActiveIQSystem, InstallBase

ASUP_OK_DAYS = 8      # 주 1회 정기 AutoSupport 기준. 이 안이면 정상
ASUP_BAD_DAYS = 14    # 이보다 오래되면 수신 끊김으로 본다
SEVERITIES = ActiveIQRisk.SEVERITY_ORDER
LABELS = ActiveIQRisk.SEVERITY_LABELS
IMPACT_LABELS = {
    'CAPACITY': '용량', 'CONFIGURATION': '구성', 'SECURITY': '보안', 'AVAILABILITY': '가용성', 'PROTECTION': '데이터 보호',
    'PERFORMANCE': '성능', 'EFFICIENCY': '효율', 'RANSOMWARE': '랜섬웨어', 'INTEROPERABILITY': '호환성', 'SUSTAINABILITY': '지속 가능성',
}


def asup_state(system, now):
    """노드 한 대의 AutoSupport 상태: (등급 ok/warn/bad, 경과 일수 또는 None, 설명)."""
    if not system.asup_generated_at:
        return 'bad', None, '수신 기록 없음' if system.health_synced_at else '동기화 전'
    days = max(0, (now - system.asup_generated_at).days)
    # Active IQ의 OFF·RSS는 정기 수신 이력으로 늦게 바뀌므로, 최근에 받았으면 날짜를 믿는다. DECLINE(전송 안 함 설정)만 바로 끊김
    status = (system.asup_status or '').upper()
    if status and status != 'ON' and (status == 'DECLINE' or days > ASUP_OK_DAYS):
        return 'bad', days, f'AutoSupport {system.asup_status}'
    if days > ASUP_BAD_DAYS:
        return 'bad', days, f'{days}일째 미수신'
    if days > ASUP_OK_DAYS:
        return 'warn', days, f'{days}일 전'
    return 'ok', days, '오늘' if days == 0 else f'{days}일 전'


def broken_asup_systems(now=None):
    """AutoSupport가 끊긴 노드(asup_state의 'bad'와 같은 기준). 사이드바 배지와 대시보드가 같이 쓴다."""
    now = now or timezone.now()
    active = InstallBase.objects.filter(deleted_at__isnull=True, active_iq_enabled=True).values('cluster_name')
    return ActiveIQSystem.objects.filter(
        Q(asup_generated_at__isnull=True) | Q(asup_generated_at__lt=now - timedelta(days=ASUP_BAD_DAYS + 1))
        | (~Q(asup_status='ON') & ~Q(asup_status='')
           & (Q(asup_status='DECLINE') | Q(asup_generated_at__lt=now - timedelta(days=ASUP_OK_DAYS + 1)))),
        health_synced_at__isnull=False, cluster__cluster_name__in=active,
    )


RISK_FIELDS = ('risk_id', 'severity', 'severity_rank', 'impact_area', 'category', 'short_name', 'detail', 'potential_impact',
               'corrective_name', 'corrective_url', 'mitigation_action')


def risks_by_system(system_ids, detail_rank=1):
    """여러 노드의 위험을 모델 객체 없이 한 번에 읽는다. 설명 글은 detail_rank 이하(심각·높음)만 읽는다(목록 화면이 그것만 보여 준다)."""
    out = defaultdict(list)
    risks = ActiveIQRisk.objects.filter(system_id__in=system_ids)
    light = ('risk_id', 'severity', 'severity_rank', 'impact_area', 'category', 'short_name')
    for row in risks.filter(severity_rank__lte=detail_rank).values('system_id', *RISK_FIELDS):
        out[row['system_id']].append(row)
    for row in risks.filter(severity_rank__gt=detail_rank).values('system_id', *light):
        out[row['system_id']].append(dict.fromkeys(RISK_FIELDS, '') | row)
    for rows in out.values():
        rows.sort(key=lambda r: (r['severity_rank'], r['risk_id']))  # 모델 기본 정렬과 같게
    return out


def unique_risks(systems, by_system=None):
    """클러스터 안 여러 노드에 같은 위험이 반복되므로 risk_id 기준으로 합치고 해당 노드를 모은다.
    by_system(risks_by_system 결과)을 주면 DB를 다시 읽지 않는다."""
    merged = OrderedDict()
    for system in systems:
        for risk in (by_system.get(system.pk, []) if by_system is not None else system.risks.all().values(*RISK_FIELDS)):
            key = risk['risk_id'] or f"{risk['short_name']}|{risk['severity']}"
            item = merged.setdefault(key, {
                'id': risk['risk_id'], 'severity': risk['severity'], 'rank': risk['severity_rank'],
                'label': LABELS.get(risk['severity'], risk['severity'] or '—'),
                'impact': IMPACT_LABELS.get(risk['impact_area'], risk['impact_area']), 'name': risk['short_name'] or risk['category'],
                'detail': risk['detail'], 'potential': risk['potential_impact'], 'fix_name': risk['corrective_name'],
                'fix_url': risk['corrective_url'], 'mitigation': risk['mitigation_action'], 'nodes': [],
            })
            item['nodes'].append(system.host_name)
    return sorted(merged.values(), key=lambda r: (r['rank'], r['name'] or ''))


def cluster_health(cluster, systems, now, by_system=None):
    """클러스터 한 개의 AutoSupport·위험 요약. 상세 화면과 모니터링 화면이 같이 쓴다."""
    nodes = []
    for system in sorted(systems, key=lambda s: (s.host_name or '').lower()):
        grade, days, text = asup_state(system, now)
        nodes.append({'name': system.host_name, 'serial': system.serial_number, 'status': system.asup_status or '—',
                      'at': system.asup_generated_at, 'days': days, 'grade': grade, 'text': text, 'subject': system.asup_subject})
    risks = unique_risks(systems, by_system)
    counts = OrderedDict((sev, 0) for sev in SEVERITIES)
    for risk in risks:
        if risk['severity'] in counts:
            counts[risk['severity']] += 1
    grades = [n['grade'] for n in nodes] or ['bad']
    worst = 'bad' if 'bad' in grades else 'warn' if 'warn' in grades else 'ok'
    dated = [n for n in nodes if n['at']]
    oldest = min(dated, key=lambda n: n['at']) if dated else None
    synced = max((s.health_synced_at for s in systems if s.health_synced_at), default=None)
    return {
        'cluster': cluster, 'nodes': nodes, 'risks': risks, 'counts': counts,
        'count_list': [(sev, LABELS[sev], n) for sev, n in counts.items()],
        'high': counts['CRITICAL'] + counts['HIGH'], 'grade': worst, 'oldest': oldest,
        'bad_nodes': sum(1 for n in nodes if n['grade'] == 'bad'), 'synced': timezone.localtime(synced) if synced else None,
    }


def health_for_installbase(installbase):
    """장비 상세 화면용. 해당 클러스터의 Active IQ 기록이 없으면 None."""
    cluster = (ActiveIQCluster.objects.filter(cluster_name=(installbase.cluster_name or '').strip())
               .prefetch_related('systems').first())
    if not cluster:
        return None
    systems = list(cluster.systems.all())
    if not any(s.health_synced_at for s in systems):
        return None
    return cluster_health(cluster, systems, timezone.now(), risks_by_system([s.pk for s in systems], detail_rank=99))


def top_risks_html(risks):
    """심각·높음 위험 목록의 HTML. 클러스터 수 x 위험 수만큼 반복돼 템플릿 반복문으로는 느려서 여기서 만든다(값은 모두 이스케이프된다)."""
    return format_html_join(
        '', '<div class="hl-risk"><span class="hl-sev"><b class="{}">{}</b></span> <span class="ib-muted ib-small">{} · 노드 {}대</span>\n'
            '                                <h4>{}</h4>{}</div>',
        ((k['severity'], k['label'], k['impact'], len(k['nodes']), k['name'],
          format_html('<a class="ib-link" href="{}" target="_blank" rel="noopener">{}</a>', k['fix_url'], k['fix_name'] or '조치 안내') if k['fix_url'] else '')
         for k in risks))


@login_required
def aiq_health_view(request):
    now = timezone.now()
    devices = OrderedDict()
    for ib in (InstallBase.objects.filter(deleted_at__isnull=True, active_iq_enabled=True).exclude(cluster_name='')
               .select_related('customer', 'product').order_by('customer__name', 'cluster_name', 'pk')):
        devices.setdefault(ib.cluster_name.strip(), ib)
    clusters = {c.cluster_name: c for c in ActiveIQCluster.objects.filter(cluster_name__in=list(devices)).prefetch_related('systems')}
    by_system = risks_by_system([s.pk for c in clusters.values() for s in c.systems.all()])
    rows, logos = [], {}  # 로고 주소·상세 주소는 행마다 템플릿에서 만들면 느려서 미리 만든다
    for name, ib in devices.items():
        cluster = clusters.get(name)
        systems = list(cluster.systems.all()) if cluster else []
        if systems:
            row = cluster_health(cluster, systems, now, by_system)
        else:
            row = {'cluster': None, 'nodes': [], 'risks': [], 'counts': OrderedDict((s, 0) for s in SEVERITIES),
                   'count_list': [(s, LABELS[s], 0) for s in SEVERITIES], 'high': 0, 'grade': 'none', 'oldest': None, 'bad_nodes': 0, 'synced': None}
        row.update({'name': name, 'ib': ib, 'customer': ib.customer, 'model': ib.product.model_name if ib.product_id else '',
                    'logo': logos.setdefault(ib.customer_id, ib.customer.logo.url if ib.customer.logo else ''),
                    'url': reverse('installbase_detail', args=[ib.pk]),
                    'top_risks_html': top_risks_html([r for r in row['risks'] if r['rank'] <= 1][:15])})
        rows.append(row)

    order = {'bad': 0, 'warn': 1, 'ok': 2, 'none': 3}
    rows.sort(key=lambda r: (order[r['grade']], -r['counts']['CRITICAL'], -r['high'], -(r['oldest']['days'] if r['oldest'] else 9999), r['name'].lower()))
    summary = {
        'total': len(rows),
        'ok': sum(1 for r in rows if r['grade'] == 'ok'),
        'warn': sum(1 for r in rows if r['grade'] == 'warn'),
        'bad': sum(1 for r in rows if r['grade'] == 'bad'),
        'none': sum(1 for r in rows if r['grade'] == 'none'),
        'critical': sum(1 for r in rows if r['counts']['CRITICAL']),
        'high': sum(1 for r in rows if r['counts']['HIGH']),
    }
    tab = request.GET.get('tab', 'all')
    query = (request.GET.get('q') or '').strip().lower()
    shown = rows
    if tab == 'asup':
        shown = [r for r in shown if r['grade'] in ('warn', 'bad')]
    elif tab == 'risk':
        shown = [r for r in shown if r['high']]
    elif tab == 'none':
        shown = [r for r in shown if r['grade'] == 'none']
    if query:
        shown = [r for r in shown if query in r['name'].lower() or query in r['customer'].name.lower()
                 or any(query in (n['name'] or '').lower() or query in (n['serial'] or '').lower() for n in r['nodes'])]
    synced = max((r['synced'] for r in rows if r['synced']), default=None)
    return render(request, 'active_iq_health.html', {
        'rows': shown, 'summary': summary, 'tab': tab, 'query': request.GET.get('q', ''), 'synced': synced,
        'ok_days': ASUP_OK_DAYS, 'bad_days': ASUP_BAD_DAYS, 'severities': [(s, LABELS[s]) for s in SEVERITIES],
    })
