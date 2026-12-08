from collections import OrderedDict
from datetime import timedelta

from django.contrib import messages
from django.db.models import Q
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.views.decorators.http import require_POST
from django.http import HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_date
from urllib.parse import urlencode
from django.utils.http import content_disposition_header

from .build_report import build_report, report_filename
from .models import InstallBase

CHECK_TEMPLATE = '\n'.join(f'{item} |  | ' for item in (
    'HA 페일오버 / 기브백 테스트',
    '클러스터 인터커넥트 상태',
    '네트워크(LIF) 이중화 확인',
    '디스크 · 셸프 상태',
    'ONTAP 버전 및 펌웨어 확인',
    'AutoSupport 전송 확인',
    'Active IQ 등록 확인',
))
TEXT_LIMITS = {'title': 120, 'customer': 120, 'project': 200, 'author': 60, 'customer_contact': 120, 'period': 60,
               'summary': 3000, 'checks': 5000, 'issues': 3000, 'plans': 3000}


def _active():
    return InstallBase.objects.filter(deleted_at__isnull=True)


@login_required
def build_report_view(request):
    if request.method == 'POST':
        # 값은 '고객사ID:클러스터명'. 고객사가 달라도 클러스터 이름이 같을 수 있다.
        match = Q(pk__in=[])
        for value in request.POST.getlist('clusters'):
            customer_id, _, name = value.partition(':')
            if customer_id.isdigit() and name:
                match |= Q(customer_id=int(customer_id), cluster_name=name)
        installbases = list(
            _active().filter(match)
            .select_related('customer', 'product', 'idc_location', 'cluster_switch__switch_model_1', 'cluster_switch__switch_model_2',
                            'fabric_pool_switch__switch_model_1', 'fabric_pool_switch__switch_model_2',
                            'storage_switch__switch_model_1', 'storage_switch__switch_model_2')
            .prefetch_related('internal_disks__part', 'shelves__product', 'shelves__disks__part', 'rack_placements__rack__idc_location',
                              'assigned_engineers')
        )
        if not installbases:
            messages.error(request, '보고서에 넣을 클러스터를 하나 이상 고르세요.')
            return redirect('build_report')
        # 브라우저는 여러 줄 입력을 CRLF로 보낸다. \r이 남으면 PPT에 _x000D_로 찍힌다.
        info = {key: (request.POST.get(key) or '').replace('\r\n', '\n').replace('\r', '\n').strip()[:limit] for key, limit in TEXT_LIMITS.items()}
        data, info = build_report(installbases, info)
        response = HttpResponse(data, content_type='application/vnd.openxmlformats-officedocument.presentationml.presentation')
        response['Content-Disposition'] = content_disposition_header(True, report_filename(info))
        return response

    selected = set(request.GET.getlist('cluster'))
    picked = request.GET.get('installbase')
    if picked and picked.isdigit():
        selected.update(f'{c}:{n}' for c, n in _active().filter(pk=picked).values_list('customer_id', 'cluster_name'))
    groups = OrderedDict()
    rows = (_active().exclude(cluster_name='').select_related('customer', 'product')
            .order_by('customer__name', 'cluster_name', 'pk'))
    for ib in rows:
        clusters = groups.setdefault(ib.customer.name, OrderedDict())
        item = clusters.setdefault(ib.cluster_name, {'key': f'{ib.customer_id}:{ib.cluster_name}', 'name': ib.cluster_name, 'models': [], 'sets': 0, 'service': ib.service_name})
        item['sets'] += 1
        if ib.product.model_name not in item['models']:
            item['models'].append(ib.product.model_name)
    user = request.user
    return render(request, 'build_report_form.html', {
        'groups': [(customer, list(clusters.values())) for customer, clusters in groups.items()],
        'selected': selected,
        'default_author': f'{user.last_name}{user.first_name}' or user.username,
        'check_template': CHECK_TEMPLATE,
    })


CONTRACT_WINDOWS = (('30', '30일'), ('90', '90일'), ('180', '180일'), ('365', '1년'), ('expired', '이미 만료'))


def contract_items():
    return list(_active().select_related('customer', 'product').prefetch_related('assigned_engineers').order_by('customer__name', 'cluster_name', 'pk'))


def contract_window(value):
    """'30'·'90'… 같은 기간 키나 'YYYY-MM-DD' 날짜를 받는다. 알 수 없으면 None."""
    if value in dict(CONTRACT_WINDOWS):
        return value
    try:
        return value if parse_date(value or '') else None
    except ValueError:
        return None


def contract_rows(window, today, query='', items=None):
    """유지보수 종료일·백계약 종료일 중 기간 안에 드는 날을 기준일로 삼는다. 'expired'는 유지보수가 이미 끝난 활성 장비.
    window가 날짜면 오늘부터 그 날짜까지."""
    until = parse_date(window) if '-' in window else None
    last = until or (today + timedelta(days=int(window)) if window != 'expired' else today)
    rows = []
    for ib in contract_items() if items is None else items:
        ends = [(label, value) for label, value in (('유지보수', ib.maintenance_end), ('백계약', ib.contract_end_date)) if value]
        if window == 'expired':
            hit = [(l, v) for l, v in ends if l == '유지보수' and v < today]
        else:
            hit = [(l, v) for l, v in ends if today <= v <= last]
        if not hit:
            continue
        label, due = min(hit, key=lambda x: x[1])
        if query and not any(query in (text or '').lower() for text in (ib.customer.name, ib.cluster_name, ib.serial_number_1, ib.serial_number_2, ib.project)):
            continue
        rows.append({'ib': ib, 'basis': label, 'due': due, 'days': (due - today).days, 'overdue': (today - due).days,
                     'engineers': ', '.join(f'{u.last_name}{u.first_name}' or u.username for u in ib.assigned_engineers.all())})
    rows.sort(key=lambda r: (r['ib'].customer.name, r['due'], r['ib'].cluster_name))
    return rows


@login_required
def contract_expiry_view(request):
    today = timezone.localdate()
    window = contract_window(request.GET.get('d')) or '90'
    until = parse_date(window) if '-' in window else None
    query = (request.GET.get('q') or '').strip()
    items = contract_items()
    rows = contract_rows(window, today, query.lower(), items)
    if request.GET.get('format') == 'xlsx':
        return _contract_xlsx(rows, f'{until:%Y.%m.%d}까지' if until else dict(CONTRACT_WINDOWS)[window], today)
    groups = OrderedDict()
    for row in rows:
        groups.setdefault(row['ib'].customer, []).append(row)
    counts = {key: len(contract_rows(key, today, items=items)) for key, _ in CONTRACT_WINDOWS}
    return render(request, 'contract_expiry.html', {
        'groups': groups, 'rows': rows, 'window': window, 'until': until, 'windows': CONTRACT_WINDOWS, 'query': query, 'today': today,
        'kpis': [(key, label, counts[key]) for key, label in CONTRACT_WINDOWS],
    })


@login_required
@require_POST
def contract_bulk_maintenance(request):
    """계약 만료 예정 화면에서 고른 장비들의 유지보수 시작·종료일을 한 번에 바꾼다."""
    window = contract_window(request.POST.get('d')) or '90'
    back = f"{reverse('contract_expiry')}?{urlencode({'d': window, 'q': (request.POST.get('q') or '').strip()[:100]})}"
    try:
        start, end = parse_date(request.POST.get('maintenance_start') or ''), parse_date(request.POST.get('maintenance_end') or '')
    except ValueError:
        start = end = None
    ids = [int(v) for v in request.POST.getlist('ids') if v.isdigit()]
    if not ids:
        messages.error(request, '변경할 장비를 하나 이상 고르세요.')
        return redirect(back)
    if not start or not end or end < start:
        messages.error(request, '유지보수 시작일과 종료일을 바르게 입력하세요. 종료일은 시작일보다 빠를 수 없습니다.')
        return redirect(back)
    with transaction.atomic():
        targets = list(_active().select_for_update().filter(pk__in=ids))
        for ib in targets:
            # 변경 이력(audit 신호)이 남도록 한 대씩 저장한다
            ib.maintenance_start, ib.maintenance_end = start, end
            ib.save(update_fields=['maintenance_start', 'maintenance_end'])
    messages.success(request, f'{len(targets)} Set의 유지보수 기간을 {start:%Y.%m.%d} ~ {end:%Y.%m.%d}로 바꿨습니다.')
    return redirect(back)


def _contract_xlsx(rows, window_label, today):
    from io import BytesIO
    from openpyxl import Workbook
    from openpyxl.styles import Font
    wb = Workbook()
    ws = wb.active
    ws.title = '계약 만료 예정'
    head = ['고객사', '클러스터', '모델', '시리얼(Node 1)', '시리얼(Node 2)', '프로젝트', '기준', '기준일', '남은 일수', '유지보수 종료일', '백계약 종료일', '서비스 레벨', '담당 엔지니어', 'Active IQ']
    ws.append(head)
    for cell in ws[1]:
        cell.font = Font(bold=True)
    for r in rows:
        ib = r['ib']
        ws.append([ib.customer.name, ib.cluster_name, ib.product.model_name if ib.product_id else '', ib.serial_number_1, ib.serial_number_2 or '',
                   ib.project, r['basis'], r['due'], r['days'], ib.maintenance_end, ib.contract_end_date, ib.get_service_level_display(), r['engineers'],
                   '활성' if ib.active_iq_enabled else '비활성'])
    for col, width in zip('ABCDEFGHIJKLMN', (24, 24, 12, 18, 18, 30, 8, 12, 9, 14, 14, 10, 20, 10)):
        ws.column_dimensions[col].width = width
    for row in ws.iter_rows(min_row=2):
        for idx in (7, 9, 10):
            row[idx].number_format = 'yyyy-mm-dd'
    out = BytesIO()
    wb.save(out)
    response = HttpResponse(out.getvalue(), content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    response['Content-Disposition'] = content_disposition_header(True, f'계약만료예정_{window_label}_{today:%Y%m%d}.xlsx')
    return response
