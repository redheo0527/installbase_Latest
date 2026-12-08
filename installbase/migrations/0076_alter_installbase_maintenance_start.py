from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('installbase', '0075_racklayout_service_name'),
    ]

    operations = [
        migrations.AlterField(
            model_name='installbase',
            name='maintenance_start',
            field=models.DateField(blank=True, null=True, verbose_name='유지보수 시작일'),
        ),
    ]
