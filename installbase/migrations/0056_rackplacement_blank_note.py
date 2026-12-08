from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('installbase', '0055_product_switchmodel_unit_height'),
    ]

    operations = [
        migrations.AddField(
            model_name='rackplacement',
            name='blank_note',
            field=models.CharField(blank=True, max_length=200, verbose_name='Blank 메모'),
        ),
    ]
