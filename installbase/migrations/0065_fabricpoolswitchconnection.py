from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ('installbase', '0064_alter_clusterswitch_configuration_type'),
    ]

    operations = [
        migrations.CreateModel(
            name='FabricPoolSwitchConnection',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('node_index', models.PositiveSmallIntegerField(choices=[(1, 'Node 1'), (2, 'Node 2')], verbose_name='노드')),
                ('controller_port', models.CharField(max_length=20, verbose_name='컨트롤러 포트')),
                ('switch_member', models.CharField(choices=[('1', 'Switch #1'), ('2', 'Switch #2')], max_length=1, verbose_name='스위치 멤버')),
                ('switch_port', models.PositiveSmallIntegerField(verbose_name='스위치 포트')),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('install_base', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='fabric_pool_port_connections', to='installbase.installbase', verbose_name='스토리지')),
                ('switch', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='fabric_pool_port_connections', to='installbase.clusterswitch', verbose_name='FabricPool 스위치')),
            ],
            options={
                'verbose_name': 'FabricPool 포트 연결',
                'verbose_name_plural': 'FabricPool 포트 연결',
                'ordering': ['install_base_id', 'node_index', 'switch_member'],
            },
        ),
        migrations.AddConstraint(
            model_name='fabricpoolswitchconnection',
            constraint=models.UniqueConstraint(fields=('install_base', 'node_index', 'controller_port'), name='uniq_fabric_pool_controller_port'),
        ),
        migrations.AddConstraint(
            model_name='fabricpoolswitchconnection',
            constraint=models.UniqueConstraint(fields=('switch', 'switch_member', 'switch_port'), name='uniq_fabric_pool_switch_physical_port'),
        ),
    ]
