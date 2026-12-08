"""기존 장비 담당자(InstallBase.assigned_engineers) → 담당 배정. 규칙은 engineer/legacy.py."""
from django.db import migrations


def forwards(apps, schema_editor):
    from engineer.legacy import import_legacy
    import_legacy(apps.get_model('installbase', 'InstallBase'), apps.get_model('engineer', 'Assignment'))


def backwards(apps, schema_editor):
    apps.get_model('engineer', 'Assignment').objects.all().delete()  # 기존 필드는 건드리지 않았으니 배정만 지운다


class Migration(migrations.Migration):
    dependencies = [('engineer', '0001_initial'), ('installbase', '0098_trusted_device')]
    operations = [migrations.RunPython(forwards, backwards)]
