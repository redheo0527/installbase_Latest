from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('installbase', '0073_korean_country_labels'),
    ]

    operations = [
        migrations.AddField(
            model_name='rack',
            name='layout_order',
            field=models.PositiveSmallIntegerField(
                db_index=True,
                default=0,
                verbose_name='구성도 표시 순서',
            ),
        ),
    ]
