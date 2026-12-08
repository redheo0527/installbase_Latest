"""공통 점검 항목 20개(docs/inspection/prototype_report.html의 ITEMS)."""
from django.db import migrations

ITEMS = [
    ('hw', '노드 상태', 'system node show', 'health true'),
    ('hw', '전원·팬·온도', 'system environment sensors show', 'fault 없음'),
    ('hw', 'NVRAM 배터리', 'system node environment sensors show -name *Bat*', '정상 충전'),
    ('hw', '디스크 장애·스페어', 'storage disk show -broken / -container-type spare', '장애 0, 스페어 확보'),
    ('hw', '셸프·SP', 'storage shelf show -errors / system service-processor show', '오류 없음, SP online'),
    ('cluster', '클러스터 상태', 'cluster show', 'health·eligibility true'),
    ('cluster', 'HA 페일오버', 'storage failover show', 'takeover 가능'),
    ('cluster', '클러스터 링', 'cluster ring show', 'epoch 일치'),
    ('net', '포트 상태', 'network port show', '사용 포트 up, 오류 증가 없음'),
    ('net', 'LIF 위치', 'network interface show -is-home false', '비 home LIF 없음'),
    ('net', 'ifgrp', 'network port ifgrp show', '멤버 포트 모두 활성'),
    ('cap', 'Aggregate 사용률', 'storage aggregate show-space', '80% 미만'),
    ('cap', '볼륨 사용률', 'volume show -percent-used >=80', '80% 미만'),
    ('cap', 'inode 사용률', 'volume show -fields files-used', '75% 미만'),
    ('dp', 'SnapMirror', 'snapmirror show -healthy false', 'unhealthy 관계 없음'),
    ('dp', '스냅샷 정책', 'volume show -snapshot-policy none', '정책 누락 없음'),
    ('sys', 'ONTAP 버전', 'version', '권장 버전 이상'),
    ('sys', '이벤트 로그', 'event log show -severity ERROR', '반복 오류 없음'),
    ('sys', 'AutoSupport', 'system node autosupport history show', '정상 전송'),
    ('sys', 'NTP·인증서', 'cluster time-service ntp server show / security certificate show', '동기화, 90일 내 만료 없음'),
]


def add_items(apps, schema_editor):
    CheckItem = apps.get_model('inspection', 'CheckItem')
    CheckItem.objects.bulk_create(CheckItem(category=c, name=n, command=cmd, criteria=crit, order=i)
                                  for i, (c, n, cmd, crit) in enumerate(ITEMS, 1))


def remove_items(apps, schema_editor):
    apps.get_model('inspection', 'CheckItem').objects.filter(name__in=[row[1] for row in ITEMS]).delete()


class Migration(migrations.Migration):
    dependencies = [('inspection', '0001_initial')]
    operations = [migrations.RunPython(add_items, remove_items)]
