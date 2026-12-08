# Generated for IDC selection and Rack placement support for ClusterSwitch.
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [
        # ClusterSwitch.idc_location is introduced by 0049.  Keep the
        # historical migration graph deterministic on a fresh 0045 database.
        ('installbase', '0049_remove_rma_rma_quantity_clusterswitch_customer_and_more'),
    ]

    operations = [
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
        migrations.AlterField(
            model_name='rackplacement',
            name='asset',
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name='rack_placements',
                to='installbase.installbase',
                verbose_name='스토리지 장비',
            ),
        ),
        migrations.AddField(
            model_name='rackplacement',
            name='switch',
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name='rack_placements',
                to='installbase.clusterswitch',
                verbose_name='스위치',
            ),
        ),
        migrations.AddConstraint(
            model_name='rackplacement',
            constraint=models.UniqueConstraint(
                fields=('rack', 'switch'),
                name='uniq_switch_per_rack',
            ),
        ),
    ]
