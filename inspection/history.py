"""Installbase 장비 상세의 '정기점검' 탭: 이 장비 클러스터가 들어간 리포트 이력."""
from django.urls import reverse

from . import targets as T
from .models import InspectedCluster, Inspection


def for_device(ib):
    if not ib.customer_id or not (ib.cluster_name or '').strip():
        return []
    snaps = (InspectedCluster.objects.filter(customer=ib.customer.name, name=ib.cluster_name.strip(), excluded=False)
             .select_related('inspection__author').order_by('-inspection__inspected_at', '-inspection__pk'))
    out = []
    for c in snaps:
        insp = c.inspection
        a = insp.author
        out.append({'insp': insp, 'period': T.period_label(insp.cycle, insp.period) if insp.cycle and insp.period else '',
                    'author': (f'{a.last_name}{a.first_name}' or a.username) if a else '',
                    'url': reverse('inspection_edit' if insp.status == Inspection.DRAFT else 'inspection_view', args=[insp.pk])})
    return out
