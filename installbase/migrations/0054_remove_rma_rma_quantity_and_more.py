from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ('installbase', '0053_rack_type'),
    ]

    operations = [
        # DB에는 rma_quantity 컬럼이 이미 없으므로
        # Django 마이그레이션 상태에서만 제거
        migrations.SeparateDatabaseAndState(
            database_operations=[],
            state_operations=[
                migrations.RemoveField(
                    model_name='rma',
                    name='rma_quantity',
                ),
            ],
        ),

        # ClusterSwitch의 IDC 위치 필드 정의 정리
        migrations.AlterField(
            model_name='clusterswitch',
            name='idc_location',
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name='cluster_switches',
                to='installbase.idclocation',
                verbose_name='Location (IDC)',
            ),
        ),
    ]
