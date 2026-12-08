from django.db import migrations


def afx_as_ha_pair(apps, schema_editor):
    # AFX도 HA 구조라 2노드(HA 쌍) 단위로 등록한다
    apps.get_model('installbase', 'Product').objects.filter(device_type='controller', lineup='AFX').update(controller_node_count=2)


class Migration(migrations.Migration):

    dependencies = [
        ('installbase', '0080_aiq_switch_and_os'),
    ]

    operations = [
        migrations.RunPython(afx_as_ha_pair, migrations.RunPython.noop),
    ]
