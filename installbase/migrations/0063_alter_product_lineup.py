from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('installbase', '0062_clusterswitch_configuration_type_and_more'),
    ]

    operations = [
        migrations.AlterField(
            model_name='product',
            name='lineup',
            field=models.CharField(
                blank=True,
                choices=[('AFF', 'AFF'), ('FAS', 'FAS'), ('AFX', 'AFX')],
                default='',
                max_length=10,
                verbose_name='라인업',
            ),
        ),
    ]
