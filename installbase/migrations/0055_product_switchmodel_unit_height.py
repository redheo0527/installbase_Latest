import django.core.validators
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('installbase', '0054_remove_rma_rma_quantity_and_more'),
    ]

    operations = [
        migrations.AddField(
            model_name='product',
            name='unit_height',
            field=models.PositiveSmallIntegerField(
                default=1,
                validators=[django.core.validators.MinValueValidator(1), django.core.validators.MaxValueValidator(100)],
                verbose_name='장비 Unit',
            ),
        ),
        migrations.AddField(
            model_name='switchmodel',
            name='unit_height',
            field=models.PositiveSmallIntegerField(
                default=1,
                validators=[django.core.validators.MinValueValidator(1), django.core.validators.MaxValueValidator(100)],
                verbose_name='장비 Unit',
            ),
        ),
    ]
