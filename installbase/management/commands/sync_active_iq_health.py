"""매일 돌리는 가벼운 Active IQ 동기화: 노드별 마지막 AutoSupport와 위험(Risk)만 갱신한다.

볼륨·포트 같은 나머지 값은 주 1회 sync_active_iq_clusters가 맡는다. 한 번이라도 전체 동기화된 클러스터만 대상이다.

    0 6 * * * cd /srv/django/config && /srv/django/venv/bin/python manage.py sync_active_iq_health >> /var/log/active_iq_health.log 2>&1
"""
from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from installbase.models import ActiveIQCluster
from installbase.views import ACTIVE_IQ_HEALTH_GRAPHQL_QUERY, _active_iq_apply_health, _active_iq_fetch_clusters, _aiq_as_text


class Command(BaseCommand):
    help = '동기화된 Active IQ 클러스터의 노드별 마지막 AutoSupport와 위험 목록을 갱신합니다.'

    def handle(self, *args, **options):
        clusters = list(ActiveIQCluster.objects.prefetch_related('systems').order_by('cluster_name'))
        self.stdout.write(f'[{timezone.localtime():%Y-%m-%d %H:%M}] AutoSupport·위험 동기화 대상: {len(clusters)}개')
        ok = fail = 0
        for cluster in clusters:
            data, _, err = _active_iq_fetch_clusters(cluster.cluster_name, ACTIVE_IQ_HEALTH_GRAPHQL_QUERY)
            if err:
                fail += 1
                self.stderr.write(f'[실패] {cluster.cluster_name}: {err}')
                continue
            by_serial = {(s.serial_number or '').strip(): s for s in cluster.systems.all()}
            matched = 0
            with transaction.atomic():
                for sys in (data[0].get('systems') or []):
                    row = by_serial.get(_aiq_as_text((sys or {}).get('serialNumber')).strip())
                    if row:
                        _active_iq_apply_health(row, sys)
                        matched += 1
            ok += 1
            self.stdout.write(f'[완료] {cluster.cluster_name} 노드 {matched}대')
        self.stdout.write(f'요약: 성공 {ok}, 실패 {fail}')
