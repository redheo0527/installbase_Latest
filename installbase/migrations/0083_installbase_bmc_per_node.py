from django.db import migrations, models


def copy_to_node2(apps, schema_editor):
    """HA 단위로 적혀 있던 BMC 버전을 Node 2에도 채운다. Active IQ 연동 장비는 다음 동기화 때 노드별 실제 값으로 바뀐다."""
    InstallBase = apps.get_model('installbase', 'InstallBase')
    for pk, value in InstallBase.objects.exclude(bmc_version_1='').exclude(serial_number_2='').filter(
            serial_number_2__isnull=False, bmc_version_2='').values_list('pk', 'bmc_version_1'):
        InstallBase.objects.filter(pk=pk).update(bmc_version_2=value)


class Migration(migrations.Migration):

    dependencies = [
        ('installbase', '0082_installbase_bmc_version'),
    ]

    operations = [
        migrations.RenameField(model_name='installbase', old_name='bmc_version', new_name='bmc_version_1'),
        migrations.AlterField(
            model_name='installbase', name='bmc_version_1',
            field=models.CharField(blank=True, default='', max_length=50, verbose_name='BMC Version(Node 1)'),
        ),
        migrations.AddField(
            model_name='installbase', name='bmc_version_2',
            field=models.CharField(blank=True, default='', max_length=50, verbose_name='BMC Version(Node 2)'),
        ),
        migrations.RunPython(copy_to_node2, migrations.RunPython.noop),
    ]
