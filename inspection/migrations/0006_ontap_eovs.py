"""ONTAP 버전 항목의 정상 기준을 'EOVS(버전 지원 종료) 전 버전'으로 바꾼다(사용자 요청 2026-12-04)."""
from django.db import migrations

NEW, OLD = 'EOVS(버전 지원 종료) 전 버전', '권장 버전 이상'


def set_criteria(value):
    def run(apps, schema_editor):
        apps.get_model('inspection', 'CheckItem').objects.filter(name='ONTAP 버전').update(criteria=value)
    return run


class Migration(migrations.Migration):
    dependencies = [('inspection', '0005_check_items_crc')]
    operations = [migrations.RunPython(set_criteria(NEW), set_criteria(OLD))]
