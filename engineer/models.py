"""담당 엔지니어(docs/engineer/SPEC.md).

Installbase에는 Cluster 모델이 없다. 클러스터 = 같은 (고객사, 클러스터명)인 InstallBase 행(HA 페어 1개 = 1행) 묶음이라
배정·이력은 (customer, cluster_name)을 클러스터 키로 쓴다(정기점검과 같은 방식). 클러스터명이 바뀌면 signals.py가 따라 옮긴다.
"""
from django.conf import settings
from django.db import models
from django.db.models import Q

USER = settings.AUTH_USER_MODEL
DEFAULT_EXCLUDED_RANKS = ['부장', '사업부장', '본부장']


def default_excluded_ranks():
    return list(DEFAULT_EXCLUDED_RANKS)


class Assignment(models.Model):
    PRIMARY, SECONDARY = 'P', 'S'
    ROLE = ((PRIMARY, '주담당'), (SECONDARY, '부담당'))
    customer = models.ForeignKey('installbase.Customer', on_delete=models.CASCADE, related_name='engineer_assignments', verbose_name='고객사')
    cluster_name = models.CharField('클러스터명', max_length=100)
    user = models.ForeignKey(USER, on_delete=models.PROTECT, related_name='engineer_assignments', verbose_name='엔지니어')
    role = models.CharField('역할', max_length=1, choices=ROLE)

    class Meta:
        verbose_name = verbose_name_plural = '담당 배정'
        constraints = [
            models.UniqueConstraint(fields=['customer', 'cluster_name', 'user'], name='uniq_engineer_cluster_user'),
            models.UniqueConstraint(fields=['customer', 'cluster_name'], condition=Q(role='P'), name='one_primary_per_cluster'),
        ]
        indexes = [models.Index(fields=['customer', 'cluster_name'])]

    def __str__(self):
        return f'{self.cluster_name} · {self.user} ({self.get_role_display()})'


class EngineerRule(models.Model):
    """엔지니어 기준(한 행만 쓴다). 제외 직급은 직급 이름으로 비교한다."""
    excluded_ranks = models.JSONField('제외 직급', default=default_excluded_ranks)
    included_users = models.ManyToManyField(USER, blank=True, related_name='+', verbose_name='제외 직급이지만 엔지니어로 포함')

    class Meta:
        verbose_name = verbose_name_plural = '엔지니어 기준'

    @classmethod
    def get(cls):
        return cls.objects.get_or_create(pk=1)[0]


class ChangeBatch(models.Model):
    """일괄 작업 1회."""
    OPS = (('add', '부담당 추가'), ('primary', '주담당 지정'), ('remove', '담당 빼기'), ('replace', '담당 교체'), ('undo', '되돌리기'))
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(USER, on_delete=models.PROTECT, related_name='+', verbose_name='작업자')
    op = models.CharField('작업', max_length=10, choices=OPS)
    description = models.CharField('설명', max_length=200)  # "담당 교체: 한도윤 → 박지훈"
    params = models.JSONField(default=dict)  # {"a": user_id, "b": user_id, "old_primary": "sub"|"remove"}
    skipped = models.PositiveIntegerField('건너뜀', default=0)
    undone_by = models.OneToOneField('self', null=True, blank=True, on_delete=models.SET_NULL, related_name='undo_of')

    class Meta:
        ordering = ('-created_at', '-pk')
        verbose_name = verbose_name_plural = '담당 변경 작업'


class ChangeItem(models.Model):
    """클러스터별 전/후: {"p": user_id|null, "s": [user_id, ...]}"""
    batch = models.ForeignKey(ChangeBatch, on_delete=models.CASCADE, related_name='items')
    customer = models.ForeignKey('installbase.Customer', on_delete=models.CASCADE, related_name='+')
    cluster_name = models.CharField(max_length=100)
    before = models.JSONField()
    after = models.JSONField()

    class Meta:
        ordering = ('pk',)
