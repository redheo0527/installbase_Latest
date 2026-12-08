import contextvars
from datetime import date, datetime
from decimal import Decimal

from django.db.models.signals import m2m_changed, post_delete, post_save, pre_save
from django.dispatch import receiver

from .models import (
    RMA, ChangeLog, ClusterSwitch, Customer, ExpansionHistory, IDCLocation, InstallBase, InstallBaseShelf, Issue, Part, Product, Rack,
    RMAShippingAddress, SwitchModel, TrustedDevice, UserRank,
)


_audit_actor = contextvars.ContextVar('installbase_audit_actor', default=None)
TRACKED_MODELS = (Customer, IDCLocation, RMAShippingAddress, Product, SwitchModel, ClusterSwitch, InstallBase, Rack,
                  Issue, RMA, Part, InstallBaseShelf, ExpansionHistory, UserRank, TrustedDevice)
# 모델 표시 이름이 영어인 것은 이력에서 한국어로 보여 준다(기존 이력과 섞이지 않게 새로 추적하는 모델만)
MODEL_LABELS = {Issue: '이슈', RMA: 'RMA', Part: 'RMA 파트', ExpansionHistory: '증설 이력', TrustedDevice: '외부 접속 기기'}
IGNORED_FIELDS = {'created_at', 'updated_at', 'token_hash', 'last_used_at'}  # 기기 토큰 해시·사용 시각은 이력에 남기지 않는다


def _label(model):
    return MODEL_LABELS.get(model, model._meta.verbose_name)


def set_audit_actor(user):
    return _audit_actor.set(user if getattr(user, 'is_authenticated', False) else None)


def reset_audit_actor(token):
    _audit_actor.reset(token)


def _json_value(value):
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if hasattr(value, 'name'):
        return value.name
    return value


def _snapshot(instance):
    return {
        field.name: _json_value(getattr(instance, field.attname))
        for field in instance._meta.concrete_fields
        if field.name not in IGNORED_FIELDS
    }


@receiver(pre_save)
def capture_previous_state(sender, instance, **kwargs):
    if sender not in TRACKED_MODELS or not instance.pk:
        return
    previous = sender.objects.filter(pk=instance.pk).first()
    instance._audit_previous = _snapshot(previous) if previous else None


@receiver(post_save)
def record_saved_state(sender, instance, created, raw=False, **kwargs):
    if raw or sender not in TRACKED_MODELS:
        return
    current = _snapshot(instance)
    previous = getattr(instance, '_audit_previous', None)
    if created:
        changes = {'created': current}
        action = 'create'
    else:
        changes = {
            key: {'before': previous.get(key), 'after': value}
            for key, value in current.items()
            if previous is not None and previous.get(key) != value
        }
        if not changes:
            return
        action = 'update'
    ChangeLog.objects.create(
        actor=_audit_actor.get(), action=action, model_name=_label(sender),
        object_id=str(instance.pk), object_label=str(instance)[:255], changes=changes,
    )


@receiver(post_delete)
def record_deleted_state(sender, instance, **kwargs):
    if sender not in TRACKED_MODELS:
        return
    ChangeLog.objects.create(
        actor=_audit_actor.get(), action='delete', model_name=_label(sender),
        object_id=str(instance.pk), object_label=str(instance)[:255],
        changes={'deleted': _snapshot(instance)},
    )


@receiver(m2m_changed, sender=InstallBase.assigned_engineers.through)
def record_engineer_change(sender, instance, action, reverse, pk_set, **kwargs):
    """담당 엔지니어 추가·해제는 장비 저장과 따로 일어나서 위 신호로는 남지 않는다."""
    if reverse or action not in ('post_add', 'post_remove', 'post_clear'):
        return
    if action != 'post_clear' and not pk_set:
        return
    from django.contrib.auth import get_user_model
    names = sorted(get_user_model().objects.filter(pk__in=pk_set or []).values_list('username', flat=True))
    key = {'post_add': 'added', 'post_remove': 'removed', 'post_clear': 'cleared'}[action]
    ChangeLog.objects.create(
        actor=_audit_actor.get(), action='update', model_name=_label(InstallBase),
        object_id=str(instance.pk), object_label=str(instance)[:255],
        changes={'assigned_engineers': {key: names}},
    )
