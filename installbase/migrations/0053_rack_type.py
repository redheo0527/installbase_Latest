from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('installbase', '0052_rack_floor_space_number'),
    ]

    operations = [
        migrations.AddField(
            model_name='rack',
            name='rack_type',
            field=models.CharField(
                choices=[('server', '서버 랙'), ('netapp_storage', 'NetApp 스토리지 랙')],
                default='netapp_storage',
                max_length=30,
                verbose_name='랙 종류',
            ),
        ),
    ]
