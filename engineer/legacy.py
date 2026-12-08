"""기존 InstallBase.assigned_engineers(주/부 구분 없음, HA 페어 행마다) → Assignment 이관 규칙.

- 클러스터 = 같은 (고객사, 클러스터명)인 살아 있는 행 묶음. 행마다 담당이 달라도 모두 합친다.
- 담당이 1명이면 그 사람을 주담당, 2명 이상이면 모두 부담당(주담당은 비워 두고 '미지정 장비'에서 지정한다).
- 삭제한 장비(deleted_at)는 빼고, 기존 필드는 건드리지 않는다.
마이그레이션(0002)이 당시 모델로 이 함수를 부른다.
"""


def import_legacy(InstallBase, Assignment):
    groups = {}
    for row in InstallBase.objects.filter(deleted_at__isnull=True).prefetch_related('assigned_engineers'):
        groups.setdefault((row.customer_id, row.cluster_name), set()).update(e.pk for e in row.assigned_engineers.all())
    objs = []
    for (customer_id, name), users in groups.items():
        role = 'P' if len(users) == 1 else 'S'
        objs += [Assignment(customer_id=customer_id, cluster_name=name, user_id=u, role=role) for u in sorted(users)]
    Assignment.objects.bulk_create(objs, ignore_conflicts=True)
    return {'clusters': len(groups), 'primary': sum(o.role == 'P' for o in objs), 'secondary': sum(o.role == 'S' for o in objs)}
