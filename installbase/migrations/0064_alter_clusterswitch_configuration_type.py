from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('installbase', '0063_alter_product_lineup'),
    ]

    operations = [
        migrations.AlterField(
            model_name='clusterswitch',
            name='configuration_type',
            field=models.CharField(
                blank=True,
                choices=[
                    ('aff_storage_9336', 'AFF / FAS · 스토리지 스위치 · Nexus 9336'),
                    ('aff_cluster_9336_1z', 'AFF / FAS · 클러스터 스위치 · Nexus 9336 (1 Zone)'),
                    ('aff_cluster_9336_2z', 'AFF / FAS · 클러스터 스위치 · Nexus 9336 (2 Zone)'),
                    ('aff_cluster_9336_4z', 'AFF / FAS · 클러스터 스위치 · Nexus 9336 (4 Zone)'),
                    ('aff_shared_9336_1ha', 'AFF / FAS · 클러스터 / 스토리지 공유 · Nexus 9336 (1HA 스토리지)'),
                    ('aff_shared_9336_2ha', 'AFF / FAS · 클러스터 / 스토리지 공유 · Nexus 9336 (2HA 스토리지)'),
                    ('aff_intercluster_9336', 'AFF / FAS · 인터클러스터 스위치 · Nexus 9336'),
                    ('aff_cluster_sn2100', 'AFF / FAS · 클러스터 스위치 · SN2100'),
                    ('afx_cluster_9364', 'AFX · 클러스터 스위치 · Nexus 9364 (62Port / 2Port ISL)'),
                    ('afx_storage_9364_400g', 'AFX · 스토리지 스위치 · Nexus 9364 (64Port 400G)'),
                    ('afx_storage_9364_split', 'AFX · 스토리지 스위치 · Nexus 9364 (32Port 100G / 32Port 400G)'),
                ],
                default='',
                max_length=40,
                verbose_name='스위치 구성 종류',
            ),
        ),
    ]
