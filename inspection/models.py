"""정기점검 — 리포트(Inspection) → 클러스터 스냅샷(InspectedCluster) → 항목 결과·용량 특이사항.

Installbase에는 Cluster 모델이 없다. 클러스터 = 같은 (customer, cluster_name)인 InstallBase 행(HA 페어 1개 = 행 1개)의 묶음이라
작성 화면에서 고른 장비를 (customer, cluster_name)으로 묶어 InspectedCluster로 복사한다. 점검 대상·주기는 InstallBase.periodic_inspection을 쓴다.
"""
from django.conf import settings
from django.db import models
from django.db.models import Q

from .storage import get_inspection_storage

USER = settings.AUTH_USER_MODEL
VERDICTS = (('ok', '정상'), ('bad', '비정상'))


class EngineerSignature(models.Model):
    user = models.OneToOneField(USER, on_delete=models.CASCADE, related_name='inspection_signature', verbose_name='사용자')
    image = models.ImageField('서명 이미지', upload_to='signatures/', storage=get_inspection_storage)  # 투명 배경 PNG
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = verbose_name_plural = '엔지니어 서명'

    def __str__(self):
        return self.user.username


class CheckItem(models.Model):
    """공통 점검 기준. 리포트 부록에 한 번만 싣는다."""
    CATEGORY = (('hw', '하드웨어'), ('cluster', '클러스터·HA'), ('net', '네트워크'),
                ('cap', '용량'), ('dp', '데이터 보호'), ('sys', '시스템'))
    category = models.CharField('분야', max_length=10, choices=CATEGORY)
    name = models.CharField('항목', max_length=50)
    command = models.CharField('확인 명령', max_length=200)
    criteria = models.CharField('정상 기준', max_length=100)
    order = models.PositiveSmallIntegerField('순서')
    active = models.BooleanField('사용', default=True)

    class Meta:
        ordering = ('order',)
        verbose_name = verbose_name_plural = '점검 항목'

    def __str__(self):
        return f'{self.get_category_display()} · {self.name}'


CYCLES = (('monthly', '월 점검'), ('quarter', '분기 점검'), ('half', '반기 점검'))  # InstallBase.PERIODIC_CHOICES와 같은 값


class Inspection(models.Model):
    """점검 1회 = 리포트 1부. 대상 장비는 작성 화면에서 고른다.

    점검 현황의 정기 대상 행(고객사 + 서비스명 + 주기 + 기간)에서 만들면 그 키를 함께 저장해 현황에서 '작성중/완료'로 보인다.
    "+ 정기점검 리포트 생성"으로 만든 리포트는 cycle이 비어 있다.
    """
    DRAFT, DONE, SENT, SIGNED = 'draft', 'done', 'sent', 'signed'
    STATUS = ((DRAFT, '작성중'), (DONE, '점검완료'), (SENT, '발송'), (SIGNED, '서명본 수령'))
    customer = models.ForeignKey('installbase.Customer', null=True, blank=True, on_delete=models.PROTECT, related_name='inspections', verbose_name='고객사')
    service_name = models.CharField('서비스명', max_length=100, blank=True)
    cycle = models.CharField('점검 주기', max_length=10, choices=CYCLES, blank=True)
    period = models.DateField('점검 기간 시작일', null=True, blank=True)  # 월=1일, 분기·반기=첫 달 1일
    title = models.CharField('리포트 제목', max_length=100)
    # 엔드유저 대신 SI(예: 현대오토에버)를 고객사로 적어야 하는 경우가 많아 리포트 표시용으로 따로 둔다. 비면 장비의 고객사를 쓴다.
    customer_label = models.CharField('리포트 고객사명', max_length=100, blank=True)
    customer_contact = models.CharField('고객 담당자', max_length=100, blank=True)
    inspected_at = models.DateField('점검일', null=True, blank=True)
    author = models.ForeignKey(USER, null=True, blank=True, on_delete=models.SET_NULL, related_name='+', verbose_name='작성자')  # 리포트에 이 사람 서명이 들어간다
    doc_no = models.CharField('문서 번호', max_length=40, blank=True)  # ETS-PM-YYYYMM-NNN
    status = models.CharField('상태', max_length=10, choices=STATUS, default=DRAFT)
    summary = models.TextField('요약', blank=True)
    opinion = models.TextField('엔지니어 의견', blank=True)
    cap_warn = models.PositiveSmallIntegerField('용량 주의 기준(%)', default=80)
    cap_bad = models.PositiveSmallIntegerField('조치 권고 기준(%)', default=95)
    inode_warn = models.PositiveSmallIntegerField('inode 주의 기준(%)', default=75)
    include_detail_appendix = models.BooleanField('클러스터별 상세 결과 부록', default=False)
    report_pdf = models.FileField('리포트 PDF', upload_to='report/', storage=get_inspection_storage, blank=True)
    sent_at = models.DateTimeField('발송일', null=True, blank=True)
    signed_file = models.FileField('서명본', upload_to='signed/', storage=get_inspection_storage, blank=True)
    signed_received_at = models.DateTimeField('서명본 수령일', null=True, blank=True)
    signed_uploaded_by = models.ForeignKey(USER, null=True, blank=True, on_delete=models.SET_NULL, related_name='+', verbose_name='서명본 올린 사람')
    locked = models.BooleanField('잠금', default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ('-created_at',)
        verbose_name = verbose_name_plural = '점검 리포트'
        constraints = [models.UniqueConstraint(fields=['doc_no'], condition=~Q(doc_no=''), name='uniq_inspection_doc_no')]
        indexes = [models.Index(fields=['customer', 'service_name', 'cycle', 'period'])]

    def __str__(self):
        return self.title


class CustomCheckTemplate(models.Model):
    """등록해 둔 고객 요청 점검 항목. 작성 화면에서 골라 리포트에 넣는다(넣을 때 CustomCheck로 복사)."""
    name = models.CharField('항목', max_length=100, unique=True)
    scope = models.CharField('대상', max_length=100, blank=True)
    expected = models.CharField('정상값', max_length=50, blank=True)
    created_by = models.ForeignKey(USER, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ('name',)
        verbose_name = verbose_name_plural = '등록된 고객 요청 항목'

    def __str__(self):
        return self.name


class ReportTemplate(models.Model):
    """작성 화면에서 저장해 두는 리포트 틀: 점검 정보(제목·고객사명·담당자), 점검 대상 장비, 고객 요청 항목. 점검일·결과값은 넣지 않는다."""
    name = models.CharField('템플릿 이름', max_length=100, unique=True)
    title = models.CharField('리포트 제목', max_length=100, blank=True)
    customer_label = models.CharField('리포트 고객사명', max_length=100, blank=True)
    customer_contact = models.CharField('고객 담당자', max_length=100, blank=True)
    clusters = models.JSONField('점검 대상(대표 행 id)', default=list)
    custom = models.JSONField('고객 요청 항목', default=list)  # [{name, scope, expected}]
    created_by = models.ForeignKey(USER, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ('name',)
        verbose_name = verbose_name_plural = '리포트 템플릿'

    def __str__(self):
        return self.name


class CustomCheck(models.Model):
    """고객 요청 점검 항목(예: Cinder snapdir-access). 리포트마다 두고, 같은 정기 대상의 다음 리포트에 복사한다."""
    inspection = models.ForeignKey(Inspection, on_delete=models.CASCADE, related_name='custom_checks')
    name = models.CharField('항목', max_length=100)
    scope = models.CharField('대상', max_length=100, blank=True)
    expected = models.CharField('정상값', max_length=50, blank=True)
    value = models.CharField('결과값', max_length=100, blank=True)
    verdict = models.CharField('판정', max_length=3, choices=VERDICTS, blank=True)
    order = models.PositiveSmallIntegerField('순서', default=0)

    class Meta:
        ordering = ('order', 'pk')


class InspectedCluster(models.Model):
    """점검 시점 장비 스냅샷 + 분야별 판정. 장비 정보가 나중에 바뀌어도 과거 리포트는 그대로다."""
    inspection = models.ForeignKey(Inspection, on_delete=models.CASCADE, related_name='clusters')
    cluster = models.ForeignKey('installbase.InstallBase', null=True, blank=True, on_delete=models.SET_NULL, related_name='+', verbose_name='대표 장비')
    name = models.CharField('클러스터명', max_length=100)
    customer = models.CharField('고객사', max_length=100, blank=True)
    mgmt_ip = models.CharField('Cluster Mgmt IP', max_length=45, blank=True)
    ontap_version = models.CharField('ONTAP', max_length=30, blank=True)
    site = models.CharField('사이트', max_length=150, blank=True)
    ha_pairs = models.JSONField(default=list)  # [{"model": "AFF A400", "serials": ["…", "…"]}, …]
    status = models.CharField('상태', max_length=4, default='ok')
    verdicts = models.JSONField(default=dict)  # {"hw": "ok", …, "cap": "warn"}
    order = models.PositiveSmallIntegerField(default=0)
    excluded = models.BooleanField('작성 화면에서 뺌', default=False)  # 빼도 입력값을 남겨 두었다가 다시 추가하면 되살린다

    class Meta:
        ordering = ('order', 'pk')
        verbose_name = verbose_name_plural = '점검 클러스터'

    def __str__(self):
        return self.name


class ItemResult(models.Model):
    inspected_cluster = models.ForeignKey(InspectedCluster, on_delete=models.CASCADE, related_name='results')
    item = models.ForeignKey(CheckItem, on_delete=models.PROTECT)
    verdict = models.CharField('판정', max_length=3, choices=VERDICTS, blank=True)  # 빈 값 = 미입력
    memo = models.CharField('내용', max_length=300, blank=True)  # 비정상일 때 필수

    class Meta:
        constraints = [models.UniqueConstraint(fields=['inspected_cluster', 'item'], name='uniq_item_result')]


class CapacityFinding(models.Model):
    """특이사항 - 용량(기준 이상만 저장)."""
    TYPE = (('vol', '볼륨'), ('aggr', 'Aggregate'), ('inode', 'inode'))
    inspected_cluster = models.ForeignKey(InspectedCluster, on_delete=models.CASCADE, related_name='capacity')
    kind = models.CharField('유형', max_length=5, choices=TYPE, default='vol')
    name = models.CharField('이름', max_length=200)
    percent = models.PositiveSmallIntegerField('사용률(%)')

    class Meta:
        ordering = ('-percent',)
        constraints = [models.UniqueConstraint(fields=['inspected_cluster', 'kind', 'name'], name='uniq_capacity_finding')]


class StatusLog(models.Model):
    inspection = models.ForeignKey(Inspection, on_delete=models.CASCADE, related_name='logs')
    user = models.ForeignKey(USER, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    action = models.CharField(max_length=50)
    at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ('-at',)
