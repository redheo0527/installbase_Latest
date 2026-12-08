from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [('installbase', '0045_alter_customer_options_remove_rma_rma_quantity_and_more')]
    operations = [
        migrations.CreateModel(
            name='Rack',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('name', models.CharField(max_length=100, verbose_name='Rack 이름')),
                ('location', models.CharField(max_length=200, verbose_name='설치 위치')),
                ('total_u', models.PositiveSmallIntegerField(default=42, verbose_name='랙 높이(U)')),
                ('width_mm', models.PositiveSmallIntegerField(default=600, verbose_name='폭(mm)')),
                ('depth_mm', models.PositiveSmallIntegerField(default=1000, verbose_name='깊이(mm)')),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('customer', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='racks', to='installbase.customer', verbose_name='고객사')),
            ],
            options={'verbose_name': 'Rack 구성도', 'verbose_name_plural': 'Rack 구성도', 'ordering': ['customer__name', 'location', 'name']},
        ),
        migrations.CreateModel(
            name='RackPlacement',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('start_u', models.PositiveSmallIntegerField(verbose_name='시작 U')),
                ('height_u', models.PositiveSmallIntegerField(default=2, verbose_name='장비 높이(U)')),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('asset', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='rack_placements', to='installbase.installbase', verbose_name='장비')),
                ('rack', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='placements', to='installbase.rack', verbose_name='Rack')),
            ],
            options={'verbose_name': 'Rack 장비 배치', 'verbose_name_plural': 'Rack 장비 배치', 'ordering': ['-start_u']},
        ),
        migrations.AddConstraint(model_name='rack', constraint=models.UniqueConstraint(fields=('customer', 'location', 'name'), name='uniq_customer_location_rack')),
        migrations.AddConstraint(model_name='rackplacement', constraint=models.UniqueConstraint(fields=('rack', 'asset'), name='uniq_asset_per_rack')),
    ]
