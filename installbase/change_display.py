"""변경 이력(ChangeLog.changes JSON)을 사람이 읽는 표로 바꾼다.

저장 형식은 audit.py가 정한다:
- 등록  {'created': {필드: 값}}
- 삭제  {'deleted': {필드: 값}}
- 수정  {필드: {'before': 값, 'after': 값}}
- 담당 엔지니어  {'assigned_engineers': {'added'|'removed'|'cleared': [이름]}}
값은 DB 값 그대로라(외래키는 id, 선택지는 코드) 화면에서 이름·한국어로 바꾼다.
"""
from django.db import models

from .audit import TRACKED_MODELS, _label

# 저장된 대상 종류(영문 verbose_name)를 화면에서만 한국어로
MODEL_KO = {'customer': '고객사', 'product': '제품 모델', 'switch model': '스위치 모델',
            'cluster switch': '클러스터 스위치', 'install base': '스토리지 장비'}
# verbose_name이 영문인 필드
FIELD_KO = {'cluster_name': '클러스터명', 'ontap_version': 'ONTAP 버전', 'bmc_version_1': 'BMC 버전 1', 'bmc_version_2': 'BMC 버전 2',
            'cluster_mgmt_ip': '클러스터 관리 IP', 'idc_location': 'IDC 설치 위치', 'shelf_id': 'Shelf ID'}
ENGINEER_KO = {'added': '담당 엔지니어 추가', 'removed': '담당 엔지니어 해제', 'cleared': '담당 엔지니어 모두 해제'}
MAX_TEXT = 300
EMPTY = '—'


def model_label(name):
    return MODEL_KO.get(name, name)


class Describer:
    """한 화면(페이지)에서 여러 이력을 풀 때 외래키 이름 조회를 묶어 둔다."""

    def __init__(self):
        self.models = {_label(m): m for m in TRACKED_MODELS}
        self.names = {}

    def _fk_name(self, field, pk):
        key = (field.related_model, pk)
        if key not in self.names:
            obj = field.related_model._default_manager.filter(pk=pk).first()
            self.names[key] = str(obj) if obj else f'#{pk} (삭제됨)'
        return self.names[key]

    def value(self, field, v):
        if v is None or v == '':
            return EMPTY
        if field is None:
            return str(v)
        if field.is_relation and field.many_to_one:
            return self._fk_name(field, v)
        if field.choices:
            return str(dict(field.flatchoices).get(v, v))
        if isinstance(field, models.BooleanField):
            return '예' if v else '아니오'
        if isinstance(field, models.DateTimeField) and isinstance(v, str):
            return v[:16].replace('T', ' ')
        text = str(v)
        return text if len(text) <= MAX_TEXT else text[:MAX_TEXT] + '…'

    def _field(self, model, name):
        try:
            return model._meta.get_field(name) if model else None
        except Exception:
            return None

    def label(self, model, name):
        if name in FIELD_KO:
            return FIELD_KO[name]
        f = self._field(model, name)
        return str(f.verbose_name) if f is not None else name

    def describe(self, log):
        """→ {'kind': 'update'|'snapshot'|'engineer', 'rows': [...], 'summary': '...'}"""
        model = self.models.get(log.model_name)
        ch = log.changes or {}
        if 'assigned_engineers' in ch and isinstance(ch['assigned_engineers'], dict):
            rows = [{'label': ENGINEER_KO.get(k, k), 'value': ', '.join(v) or EMPTY} for k, v in ch['assigned_engineers'].items()]
            return {'kind': 'engineer', 'rows': rows, 'summary': rows[0]['label'] if rows else ''}
        snap = ch.get('created') if 'created' in ch else ch.get('deleted') if 'deleted' in ch else None
        if isinstance(snap, dict):
            rows = [{'label': self.label(model, k), 'value': self.value(self._field(model, k), v)}
                    for k, v in snap.items() if k != 'id' and v not in (None, '', False)]
            return {'kind': 'snapshot', 'rows': rows, 'summary': f'항목 {len(rows)}개'}
        rows = []
        for k, v in ch.items():
            if not isinstance(v, dict) or 'after' not in v:
                continue
            f = self._field(model, k)
            rows.append({'label': self.label(model, k), 'before': self.value(f, v.get('before')), 'after': self.value(f, v.get('after'))})
        names = ', '.join(r['label'] for r in rows[:3]) + (f' 외 {len(rows) - 3}개' if len(rows) > 3 else '')
        return {'kind': 'update', 'rows': rows, 'summary': names}
