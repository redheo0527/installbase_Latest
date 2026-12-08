"""
일요일 05:00 등 주기 실행용: Active IQ 연동이 켜진 장비의 클러스터별 GraphQL 동기화.

crontab 예시 (서버 로컬 시간 기준 일요일 05:00):

    0 5 * * 0 cd /srv/django/config && /srv/django/venv/bin/python manage.py sync_active_iq_clusters >> /var/log/active_iq_sync.log 2>&1
"""

import json

from django.core.management.base import BaseCommand

from django.utils import timezone

from installbase.models import ActiveIQSyncRun, InstallBase
from installbase.views import _active_iq_fetch_clusters, _active_iq_persist


class Command(BaseCommand):
    help = (
        '삭제되지 않았고 Active IQ 연동(active_iq_enabled)이 켜진 InstallBase에서 '
        '고유한 cluster_name만 추려 Active IQ GraphQL 데이터를 DB에 동기화합니다.'
    )

    def handle(self, *args, **options):
        base_qs = InstallBase.objects.filter(
            deleted_at__isnull=True,
            active_iq_enabled=True,
        )

        seen = set()
        cluster_names = []
        for raw in base_qs.values_list('cluster_name', flat=True):
            cn = (raw or '').strip()
            if not cn or cn in seen:
                continue
            seen.add(cn)
            cluster_names.append(cn)

        cluster_names.sort()
        self.stdout.write(f'Active IQ 동기화 대상 클러스터(유니크): {len(cluster_names)}개')

        run = ActiveIQSyncRun.objects.create(total=len(cluster_names))
        failures = []
        ok_count = 0
        fail_count = 0
        for cn in cluster_names:
            ib = base_qs.filter(cluster_name=cn).order_by('pk').first()
            clusters_list, cursor_val, err = _active_iq_fetch_clusters(cn)
            if err:
                fail_count += 1
                failures.append({'cluster': cn, 'error': str(err)[:300]})
                self.stderr.write(self.style.ERROR(f'[실패] {cn}: {err}'))
                continue

            ok_p, err2 = _active_iq_persist(cn, clusters_list, cursor_val or '', ib)
            if not ok_p:
                fail_count += 1
                failures.append({'cluster': cn, 'error': str(err2 or '저장 오류')[:300]})
                self.stderr.write(self.style.ERROR(f'[실패] {cn}: {err2 or "저장 오류"}'))
            else:
                ok_count += 1
                # AutoSupport 포함 쿼리가 실패해 기본 쿼리로 다시 받으면 스위치 항목이 없다(_active_iq_persist와 같은 판단)
                label = '[완료]' if 'switches' in (clusters_list[0] or {}) else '[완료·AutoSupport 제외]'
                self.stdout.write(self.style.SUCCESS(f'{label} {cn}'))
                first = clusters_list[0] or {}
                if first.get('__typename') == 'AFXCluster':
                    # Active IQ가 AFX로 분류해 주기 시작한 날을 알 수 있게 받은 값을 남긴다. 저장·화면은 이 값을 보고 만든다
                    pods = {'storagePods': first.get('storagePods'), 'capacity': first.get('capacity')}
                    self.stdout.write(self.style.WARNING(f'[AFX storagePods 수신] {cn}: {json.dumps(pods, ensure_ascii=False)}'))

        ActiveIQSyncRun.objects.filter(pk=run.pk).update(finished_at=timezone.now(), ok_count=ok_count, fail_count=fail_count, failures=failures)
        self.stdout.write(self.style.NOTICE(f'요약: 성공 {ok_count}, 실패 {fail_count}'))
