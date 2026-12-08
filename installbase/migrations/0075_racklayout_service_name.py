from collections import Counter

from django.db import migrations, models


def populate_layout_service_names(apps, schema_editor):
    RackLayout = apps.get_model('installbase', 'RackLayout')
    RackPlacement = apps.get_model('installbase', 'RackPlacement')

    for layout in RackLayout.objects.all().iterator():
        names = []
        placements = RackPlacement.objects.filter(rack__layout_id=layout.pk).select_related(
            'asset', 'shelf__install_base',
        )
        for placement in placements.iterator():
            controller = placement.asset or (placement.shelf.install_base if placement.shelf_id else None)
            service_name = (controller.service_name or '').strip() if controller else ''
            if service_name:
                names.append(service_name)
        if names:
            layout.service_name = Counter(names).most_common(1)[0][0]
            layout.save(update_fields=['service_name'])


class Migration(migrations.Migration):
    dependencies = [
        ('installbase', '0074_rack_layout_order'),
    ]

    operations = [
        migrations.AddField(
            model_name='racklayout',
            name='service_name',
            field=models.CharField(blank=True, default='', max_length=200, verbose_name='서비스명'),
        ),
        migrations.RunPython(populate_layout_service_names, migrations.RunPython.noop),
    ]
