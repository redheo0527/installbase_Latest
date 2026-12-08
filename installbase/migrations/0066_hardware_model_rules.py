from django.db import migrations, models
import django.core.validators


CONTROLLER_PORTS = {
    'A800': ['e0a', 'e1a'],
    'C800': ['e0a', 'e1a'],
    'FAS8300': ['e0c', 'e0d'],
    'A400': ['e3a', 'e3b'],
    'FAS9000': ['e4a', 'e8a'],
    'A50': ['e3a', 'e3b'],
    'A30': ['e3a', 'e3b'],
    'C400': ['e0c', 'e0d'],
    'FAS70': ['e1a', 'e7a'],
    'A90': ['e1a', 'e7a'],
}


def normalize(value):
    return ''.join(character for character in (value or '').upper() if character.isalnum())


def populate_hardware_rules(apps, schema_editor):
    Product = apps.get_model('installbase', 'Product')
    SwitchModel = apps.get_model('installbase', 'SwitchModel')
    for product in Product.objects.all():
        ports = []
        normalized = normalize(product.model_name)
        for model_name, configured_ports in CONTROLLER_PORTS.items():
            if normalize(model_name) in normalized:
                ports = configured_ports
                break
        product.controller_node_count = 1 if product.lineup == 'AFX' else 2
        product.cluster_ports = ports
        product.fabric_pool_ports_per_node = 2 if product.device_type == 'controller' else 0
        product.save(update_fields=['controller_node_count', 'cluster_ports', 'fabric_pool_ports_per_node'])

    for switch_model in SwitchModel.objects.all():
        name = (switch_model.model_name or '').upper()
        if '9364' in name:
            port_count = 64
        elif '9332' in name or '3232' in name:
            port_count = 32
        elif 'SN2100' in name:
            port_count = 16
        else:
            port_count = 36
        switch_model.port_count = port_count
        switch_model.isl_ports = [port_count - 1, port_count]
        switch_model.save(update_fields=['port_count', 'isl_ports'])


class Migration(migrations.Migration):

    dependencies = [
        ('installbase', '0065_fabricpoolswitchconnection'),
    ]

    operations = [
        migrations.AddField(
            model_name='product',
            name='cluster_ports',
            field=models.JSONField(blank=True, default=list, verbose_name='노드당 클러스터 포트'),
        ),
        migrations.AddField(
            model_name='product',
            name='controller_node_count',
            field=models.PositiveSmallIntegerField(choices=[(1, '단일 노드'), (2, '2노드 HA')], default=2, verbose_name='컨트롤러 노드 구성'),
        ),
        migrations.AddField(
            model_name='product',
            name='fabric_pool_ports_per_node',
            field=models.PositiveSmallIntegerField(default=2, validators=[django.core.validators.MaxValueValidator(16)], verbose_name='노드당 FabricPool 포트 수'),
        ),
        migrations.AddField(
            model_name='product',
            name='storage_ports_per_node',
            field=models.PositiveSmallIntegerField(default=0, validators=[django.core.validators.MaxValueValidator(32)], verbose_name='노드당 스토리지 포트 수'),
        ),
        migrations.AddField(
            model_name='switchmodel',
            name='isl_ports',
            field=models.JSONField(blank=True, default=list, verbose_name='ISL 포트'),
        ),
        migrations.AddField(
            model_name='switchmodel',
            name='port_count',
            field=models.PositiveSmallIntegerField(default=36, validators=[django.core.validators.MinValueValidator(1), django.core.validators.MaxValueValidator(256)], verbose_name='전체 물리 포트 수'),
        ),
        migrations.AddField(
            model_name='switchmodel',
            name='supports_cluster',
            field=models.BooleanField(default=True, verbose_name='Cluster 연결 지원'),
        ),
        migrations.AddField(
            model_name='switchmodel',
            name='supports_fabric_pool',
            field=models.BooleanField(default=True, verbose_name='FabricPool 연결 지원'),
        ),
        migrations.AddField(
            model_name='switchmodel',
            name='supports_storage',
            field=models.BooleanField(default=False, verbose_name='Storage 연결 지원'),
        ),
        migrations.RunPython(populate_hardware_rules, migrations.RunPython.noop),
    ]
