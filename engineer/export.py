"""엑셀 export(SPEC.md 4장). 삭제한 장비는 뺀다."""
from io import BytesIO

from django.http import HttpResponse
from django.utils import timezone
from django.utils.http import content_disposition_header
from openpyxl import Workbook
from openpyxl.styles import Font

from . import ops


def _sheet(ws, title, head, rows, widths):
    ws.title = title
    ws.append(head)
    for cell in ws[1]:
        cell.font = Font(bold=True)
    ws.freeze_panes = 'A2'
    for r in rows:
        ws.append(r)
    for i, w in enumerate(widths):
        ws.column_dimensions[chr(65 + i)].width = w


def _status(u):
    return '퇴사' if u['resigned'] else '비활성' if u['inactive'] else '재직'


def workbook(cluster_ids=None):
    """cluster_ids가 있으면(배정 탭의 현재 필터) 장비별 시트만 그 클러스터로 만든다."""
    board = ops.board()
    people = {u['id']: u for u in board['people']}
    name = lambda pk: people[pk]['name'] + ('' if _status(people[pk]) == '재직' else f' ({_status(people[pk])})') if pk in people else f'#{pk}'
    live = [c for c in board['clusters'] if not c['del']]
    if cluster_ids is not None:
        live = [c for c in live if c['id'] in cluster_ids]
    wb = Workbook()
    if cluster_ids is None:
        engs = {e['id']: e for e in ops.summary()['engineers']}
        ids = [u['id'] for u in board['people'] if u['can'] or u['id'] in engs]
        zero = {'pn': 0, 'sn': 0, 'pc': 0, 'sc': 0, 'cu': []}
        rows = []
        for pk in ids:
            u, e = people[pk], engs.get(pk, zero)
            rows.append([u['name'], u['rank'], _status(u), e['pn'], e['sn'], e['pc'] + e['sc'], len(e['cu'])])
        rows.sort(key=lambda r: (-(r[3] + r[4]), r[0]))
        _sheet(wb.active, '엔지니어별', ['엔지니어', '직급', '재직', '주담당 노드', '부담당 노드', '클러스터 수', '고객사 수'], rows, (16, 12, 8, 12, 12, 12, 10))
        cross = [[people[pk]['name'], c['name'], c['pc'] + c['sc'], c['pn'], c['sn']] for pk in ids for c in engs.get(pk, zero)['cu']]
        _sheet(wb.create_sheet(), '엔지니어×고객사', ['엔지니어', '고객사', '클러스터 수', '주 노드', '부 노드'], cross, (16, 24, 12, 10, 10))
        ws = wb.create_sheet()
    else:
        ws = wb.active
    _sheet(ws, '장비별', ['고객사', '사이트', '클러스터', 'mgmt IP', '노드 수', '주담당', '부담당'],
           [[c['customer'], c['site'], c['name'], c['ip'], c['nodes'], name(c['p']) if c['p'] else '', ', '.join(name(x) for x in c['s'])] for c in live],
           (24, 20, 24, 22, 8, 16, 30))
    out = BytesIO()
    wb.save(out)
    res = HttpResponse(out.getvalue(), content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    res['Content-Disposition'] = content_disposition_header(True, f'담당엔지니어_{timezone.localdate():%Y%m%d}.xlsx')
    return res
