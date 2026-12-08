from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [('installbase', '0046_add_rack_layout')]
    operations = [
        migrations.CreateModel(
            name='IDCLocation',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('name', models.CharField(max_length=150, verbose_name='IDC명')),
                ('address', models.CharField(blank=True, max_length=300, verbose_name='주소')),
                ('detail', models.CharField(blank=True, max_length=200, verbose_name='상세 위치')),
                ('notes', models.TextField(blank=True, verbose_name='메모')),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('customer', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='idc_locations', to='installbase.customer', verbose_name='고객사')),
            ],
            options={'ordering': ['customer__name', 'name'], 'verbose_name': 'IDC 설치 위치', 'verbose_name_plural': 'IDC 설치 위치'},
        ),
        migrations.AddConstraint(model_name='idclocation', constraint=models.UniqueConstraint(fields=('customer', 'name'), name='uniq_customer_idc_name')),
        migrations.AddField(
            model_name='installbase',
            name='idc_location',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='installbases', to='installbase.idclocation', verbose_name='IDC 설치 위치'),
        ),
    ]
