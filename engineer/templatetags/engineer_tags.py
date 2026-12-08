from django import template
from django.db.models import Min

from installbase.models import InstallBase

from .. import ops

register = template.Library()


@register.inclusion_tag('engineer/_cluster_engineers.html')
def cluster_engineers(ib):
    """장비 등록·수정 화면의 담당 엔지니어(읽기 전용). ib가 없으면 새 클러스터."""
    if ib is None:
        return {'new': True}
    return cluster_engineer_data(ib)


@register.simple_tag
def cluster_engineer_data(ib):
    """그 클러스터의 주·부담당과 대표 행 id. 장비 상세 화면은 json_script로 받아 그린다."""
    key = (ib.customer_id, ib.cluster_name)
    st = ops.states([key])[key]
    users = {u.pk: u for u in ops.get_user_model().objects.filter(pk__in=[x for x in [st['p'], *st['s']] if x]).select_related('profile')}
    person = lambda pk: {'name': ops.person_name(users[pk]), 'gone': ops.is_resigned(users[pk]) or not users[pk].is_active}
    rep = InstallBase.objects.filter(customer_id=key[0], cluster_name=key[1], deleted_at__isnull=True).aggregate(m=Min('pk'))['m']
    return {'primary': person(st['p']) if st['p'] else None, 'secondary': [person(u) for u in st['s']], 'rep': rep}
