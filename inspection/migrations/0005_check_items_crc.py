"""점검 항목 조정(사용자 요청 2026-12-04).
- '클러스터 링' 뺌
- 용량 분야 3개(Aggregate·볼륨·inode 사용률) 뺌: 작성 화면의 '용량 사용량 주의'로 확인한다
- 네트워크에 '네트워크 포트 CRC 에러'를 ifgrp 다음에 넣음
"""
from django.db import migrations

CRC = {'category': 'net', 'name': '네트워크 포트 CRC 에러', 'command': 'node run -node * ifstat -a', 'criteria': 'CRC 오류 없음·증가 없음'}
RING = {'category': 'cluster', 'name': '클러스터 링', 'command': 'cluster ring show', 'criteria': 'epoch 일치'}
CAP = [
    {'category': 'cap', 'name': 'Aggregate 사용률', 'command': 'storage aggregate show-space', 'criteria': '80% 미만'},
    {'category': 'cap', 'name': '볼륨 사용률', 'command': 'volume show -percent-used >=80', 'criteria': '80% 미만'},
    {'category': 'cap', 'name': 'inode 사용률', 'command': 'volume show -fields files-used', 'criteria': '75% 미만'},
]


def _remove(apps, names):
    CheckItem, ItemResult = apps.get_model('inspection', 'CheckItem'), apps.get_model('inspection', 'ItemResult')
    ItemResult.objects.filter(item__name__in=names).delete()  # 작업본에서 입력해 본 결과만 있다(운영 미반영)
    CheckItem.objects.filter(name__in=names).delete()


def _insert_after(apps, rows, after_name):
    """rows를 after_name 항목 바로 뒤에 넣고 순서를 1부터 다시 매긴다."""
    CheckItem = apps.get_model('inspection', 'CheckItem')
    new = [CheckItem.objects.get_or_create(name=r['name'], defaults={**r, 'order': 0})[0].pk for r in rows]
    pks = list(CheckItem.objects.exclude(pk__in=new).order_by('order').values_list('pk', flat=True))
    after = CheckItem.objects.filter(name=after_name).values_list('pk', flat=True).first()
    at = pks.index(after) + 1 if after in pks else len(pks)
    for order, pk in enumerate(pks[:at] + new + pks[at:], 1):
        CheckItem.objects.filter(pk=pk).update(order=order)


def forward(apps, schema_editor):
    _remove(apps, [RING['name']] + [r['name'] for r in CAP])
    _insert_after(apps, [CRC], 'ifgrp')


def backward(apps, schema_editor):
    _remove(apps, [CRC['name']])
    _insert_after(apps, [RING], 'HA 페일오버')
    _insert_after(apps, CAP, 'ifgrp')


class Migration(migrations.Migration):
    dependencies = [('inspection', '0004_custom_check_template')]
    operations = [migrations.RunPython(forward, backward)]
