from django.db import migrations


def drop_leftover_column(apps, schema_editor):
    # 0054는 상태에서만 지워서, 새로 만든 PostgreSQL DB(테스트 DB)에 NOT NULL 컬럼이 남는다. 운영 DB에는 없어 아무 일도 안 한다
    if schema_editor.connection.vendor == 'postgresql':
        schema_editor.execute('ALTER TABLE installbase_rma DROP COLUMN IF EXISTS rma_quantity')


class Migration(migrations.Migration):

    dependencies = [
        ('installbase', '0091_kb_storage_callable'),
    ]

    operations = [
        migrations.RunPython(drop_leftover_column, migrations.RunPython.noop),
    ]
