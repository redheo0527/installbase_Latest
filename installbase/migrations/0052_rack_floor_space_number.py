from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('installbase', '0051_merge_20261014_1638'),
    ]

    operations = [
        migrations.AddField(
            model_name='rack',
            name='floor',
            field=models.CharField(blank=True, default='', max_length=50, verbose_name='층수'),
        ),
        migrations.AddField(
            model_name='rack',
            name='space_number',
            field=models.CharField(blank=True, default='', max_length=100, verbose_name='상면 번호'),
        ),
    ]
