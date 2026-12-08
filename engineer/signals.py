"""장비 수정에서 클러스터명·고객사를 바꾸면 담당 배정이 새 클러스터 키로 따라가게 한다.

- 옛 키에 남은 장비가 없으면 옮기고(이름만 바꾼 경우), 남아 있으면 복사한다(클러스터를 나눈 경우).
- 새 키에 이미 배정이 있으면(다른 클러스터로 합친 경우) 새 쪽을 그대로 두고, 옛 키에 장비가 안 남았으면 옛 배정은 지운다.
- 장비를 새로 등록·이동·복구하면 그 클러스터 배정을 옛 담당 필드(assigned_engineers)에 그대로 맞춘다.
"""
from django.db import transaction
from django.db.models.signals import post_save, pre_save
from django.dispatch import receiver

from installbase.models import InstallBase

from . import ops
from .models import Assignment


@receiver(pre_save, sender=InstallBase)
def _remember_cluster_key(sender, instance, raw=False, **kwargs):
    if raw or not instance.pk:
        return
    old = sender.objects.filter(pk=instance.pk).values_list('customer_id', 'cluster_name', 'deleted_at').first()
    instance._engineer_old = old


@receiver(post_save, sender=InstallBase)
def _follow_cluster_key(sender, instance, created, raw=False, **kwargs):
    if raw:
        return
    old = getattr(instance, '_engineer_old', None)
    new = (instance.customer_id, instance.cluster_name)
    moved = bool(old) and old[:2] != new
    if moved:
        follow_cluster_key(old[:2], new)
    if created or moved or (old and old[2] and not instance.deleted_at):
        # 새로 붙거나 옮겨 오거나 복구한 장비도 옛 담당 필드를 클러스터 배정에 맞춘다(변경 이력 없이)
        ops.mirror_current(new)


def follow_cluster_key(old, new):
    with transaction.atomic():
        src = Assignment.objects.filter(customer_id=old[0], cluster_name=old[1])
        if not src.exists():
            return
        still = InstallBase.objects.filter(customer_id=old[0], cluster_name=old[1], deleted_at__isnull=True).exists()
        if Assignment.objects.filter(customer_id=new[0], cluster_name=new[1]).exists():
            if not still:
                src.delete()  # 옛 클러스터에 장비가 하나도 안 남으면 쓸 데 없는 배정이라 지운다
            return
        if still:
            Assignment.objects.bulk_create([Assignment(customer_id=new[0], cluster_name=new[1], user_id=a.user_id, role=a.role) for a in src])
        else:
            src.update(customer_id=new[0], cluster_name=new[1])
