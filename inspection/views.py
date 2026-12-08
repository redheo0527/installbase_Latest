"""정기점검 화면. 로그인한 사용자는 모두 모든 기능을 쓸 수 있다(관리자 전용 없음)."""
import datetime
import json
from urllib.parse import quote

from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Count, Q
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.clickjacking import xframe_options_sameorigin
from django.views.decorators.http import require_GET, require_POST

from installbase.models import Customer

from . import pdf
from . import report as R
from . import signature as G
from . import state as S
from . import targets as T
from .models import CapacityFinding, CheckItem, CustomCheckTemplate, EngineerSignature, Inspection, ReportTemplate, StatusLog

def _month(request):
    try:
        y, m = map(int, request.GET.get('m', '').split('-'))
        return datetime.date(y, m, 1)
    except ValueError:
        return timezone.localdate().replace(day=1)


def _period_reports(cycle, start, end):
    """이 기간에 해당하는 리포트: 같은 주기·기간으로 만든 것 + 직접 만든 리포트 중 점검일이 기간 안인 것."""
    return Inspection.objects.filter(Q(cycle=cycle, period=start) | Q(cycle='', inspected_at__range=(start, end))).prefetch_related('clusters').order_by('created_at')


def _cluster_states(cycle, start, end):
    """(고객사명, 클러스터명) → 이 기간 리포트. 점검 완료 리포트가 있으면 그것, 없으면 작성중 리포트."""
    states = {}
    for insp in _period_reports(cycle, start, end):
        for c in insp.clusters.all():
            if c.excluded:
                continue
            key = (c.customer, c.name)
            if key not in states or (states[key].status == Inspection.DRAFT and insp.status != Inspection.DRAFT):
                states[key] = insp
    return states


@login_required
def home(request):
    month, today = _month(request), timezone.localdate()
    clusters = T.regular_clusters()
    only_mine = request.GET.get('me') == '1'
    if only_mine:  # 내 담당만: 장비에 지정된 담당 엔지니어 기준. 위 KPI도 내 것만 센다
        clusters = [c for c in clusters if request.user.pk in c['engineer_ids']]
    cust_filter, state_filter = request.GET.get('c', ''), request.GET.get('f', 'all')
    cards, kpi = [], {'targets': {}, 'done': 0, 'total': 0, 'late': 0, 'signed': 0, 'nosign': 0}
    for cycle, label in T.CYCLES:
        start = T.period_start(cycle, month)
        due = T.period_end(cycle, start)
        mine = [c for c in clusters if c['cycle'] == cycle and T.in_contract(c, start, due)]  # 계약 기간에 드는 클러스터만
        if not mine:
            continue  # 반기 대상이 없으면 카드도 없다
        states = _cluster_states(cycle, start, due)
        by_cust = {}
        for c in mine:
            insp = states.get((c['customer'].name, c['name']))
            done = insp is not None and insp.status != Inspection.DRAFT
            signed = insp is not None and insp.status == Inspection.SIGNED
            late = not done and today > due and start >= T.LATE_FROM
            kpi['total'] += 1
            kpi['targets'][label] = kpi['targets'].get(label, 0) + 1
            kpi['done'] += done
            kpi['late'] += late
            kpi['signed'] += signed
            kpi['nosign'] += done and not signed
            if cust_filter and str(c['customer'].pk) != cust_filter:
                continue
            if (state_filter == 'todo' and done) or (state_filter == 'late' and not late) or (state_filter == 'nosig' and not (done and not signed)):
                continue
            g = by_cust.setdefault(c['customer'].pk, {'customer': c['customer'], 'rows': [], 'done': 0, 'nosign': 0})
            g['rows'].append({**c, 'inspection': insp, 'done': done, 'signed': signed, 'late': late, 'due': due, 'period': start})
            g['done'] += done
            g['nosign'] += done and not signed
        for g in by_cust.values():
            g['todo'] = len(g['rows']) - g['done']
        cards.append({'cycle': cycle, 'title': f'{T.period_label(cycle, start)} {label}', 'customers': list(by_cust.values()),
                      'count': sum(len(g['rows']) for g in by_cust.values())})

    # 달과 상관없이 아직 작성중인 리포트
    others = list(Inspection.objects.filter(status=Inspection.DRAFT).select_related('author').prefetch_related('clusters'))
    for o in others:
        o.period_label = T.period_label(o.cycle, o.period) if o.cycle and o.period else ''
        o.deletable = _deletable(o)
    customers = Customer.objects.filter(pk__in={c['customer'].pk for c in clusters}).order_by('name')
    return render(request, 'inspection/home.html', {
        'month': month, 'prev': T.add_months(month, -1), 'next': T.add_months(month, 1), 'cards': cards, 'kpi': kpi,
        'done_pct': round(kpi['done'] * 100 / kpi['total']) if kpi['total'] else 0, 'others': others,
        'has_signature': EngineerSignature.objects.filter(user=request.user).exists(),
        'customers': customers, 'cust_filter': cust_filter, 'state_filter': state_filter, 'only_mine': only_mine,
        'open_all': bool(cust_filter) or state_filter != 'all',  # 거른 결과는 펼쳐서 보여준다('내 담당만'은 접어 둔다)
        'filters': [('all', '전체'), ('todo', '미점검'), ('late', '지연'), ('nosig', '서명본 미수령')],
    })


def _deletable(insp):
    """발송·서명본 수령·잠금 리포트는 고객에게 나간 문서라 지우지 않는다."""
    return not insp.locked and insp.status in (Inspection.DRAFT, Inspection.DONE)


@login_required
@require_POST
def delete(request, pk):
    insp = get_object_or_404(Inspection, pk=pk)
    if not _deletable(insp):
        return JsonResponse({'ok': False, 'error': '발송했거나 잠긴 리포트는 삭제할 수 없습니다.'}, status=409)
    insp.delete()
    back = request.POST.get('next', '')
    return redirect(back if back.startswith(reverse('inspection_home')) else 'inspection_home')


@login_required
@require_POST
def create(request):
    """점검 현황 클러스터 행의 "점검 작성"(cluster·cycle·period 포함) 또는 "+ 정기점검 리포트 생성"(빈 리포트)."""
    today = timezone.localdate()
    cycle = request.POST.get('cycle', '')
    if not cycle:
        with transaction.atomic():
            insp = Inspection.objects.create(title='', author=request.user, inspected_at=today)
            StatusLog.objects.create(inspection=insp, user=request.user, action='작성 시작')
        return redirect('inspection_edit', pk=insp.pk)
    if cycle not in T.CYCLE_MONTHS:
        raise Http404
    try:
        start = T.period_start(cycle, datetime.date.fromisoformat(request.POST.get('period', '')))
        found = T.clusters_for_ids([int(request.POST.get('cluster', ''))])
    except ValueError:
        raise Http404
    if not found:
        raise Http404
    rep, _ = found[0]
    existing = _cluster_states(cycle, start, T.period_end(cycle, start)).get((rep.customer.name, rep.cluster_name))
    if existing:
        return redirect('inspection_edit', pk=existing.pk)  # 이 기간에 이미 이 클러스터가 든 리포트가 있으면 이어서 작성
    with transaction.atomic():
        insp = Inspection.objects.create(customer=rep.customer, service_name=rep.service_name, cycle=cycle, period=start,
                                         title=rep.service_name or rep.cluster_name, author=request.user, inspected_at=today)
        S.sync_clusters(insp, [rep.pk])
        S.copy_from_previous(insp)
        StatusLog.objects.create(inspection=insp, user=request.user, action='작성 시작')
    return redirect('inspection_edit', pk=insp.pk)


def _templates_json():
    return [{'id': t.pk, 'name': t.name, 'scope': t.scope, 'expected': t.expected} for t in CustomCheckTemplate.objects.all()]


def _template_fields(source):
    return {'name': str(source.get('name', '')).strip()[:100], 'scope': str(source.get('scope', '')).strip()[:100],
            'expected': str(source.get('expected', '')).strip()[:50]}


@login_required
def edit(request, pk):
    insp = get_object_or_404(Inspection.objects.select_related('customer', 'author'), pk=pk)
    if insp.locked:
        return redirect('inspection_view', pk=pk)  # 서명본을 받은 리포트는 고치지 않는다
    customers = Customer.objects.filter(storages__deleted_at__isnull=True).distinct().order_by('name')
    return render(request, 'inspection/edit.html', {
        'insp': insp, 'customers': customers, 'state': S.state_json(insp), 'items': S.items_json(),
        'cats': list(CheckItem.CATEGORY), 'kinds': list(CapacityFinding.TYPE), 'templates': _templates_json(),
        'presets': _presets_json(),
    })


@login_required
@require_POST
def save(request, pk):
    insp = get_object_or_404(Inspection, pk=pk)
    if insp.locked:
        return JsonResponse({'ok': False, 'error': '잠긴 리포트입니다.'}, status=409)
    try:
        data = json.loads(request.body)
        if not isinstance(data, dict):
            raise ValueError
        inspected_at = datetime.date.fromisoformat(data['date']) if data.get('date') else None
    except (ValueError, TypeError):
        return JsonResponse({'ok': False, 'error': '입력값이 올바르지 않습니다.'}, status=400)
    title = str(data.get('title', '')).strip()[:100]  # 비어 있어도 임시 저장은 된다(점검 완료 때 막는다)
    try:
        with transaction.atomic():
            insp.title, insp.inspected_at = title, inspected_at
            S.apply_state(insp, data)
            insp.save()
    except S.StateError as e:
        return JsonResponse({'ok': False, 'error': str(e)}, status=400)
    return JsonResponse({'ok': True, 'clusters': S.state_json(insp)['clusters']})


@login_required
@xframe_options_sameorigin  # 작성 화면의 '미리보기' 탭 안(iframe)에 띄운다
def preview(request, pk):
    insp = get_object_or_404(Inspection.objects.select_related('customer', 'author'), pk=pk)
    cover_only = request.GET.get('cover') == '1'  # 서명본 등록 카드의 '서명 전 표지'라 서명본으로 바꾸지 않는다
    return render(request, 'inspection/preview.html', {**R.build(insp), 'embed': request.GET.get('embed') == '1', 'cover_only': cover_only,
                                                       'signed_cover': None if cover_only else _signed_cover(insp)})


def _signed_cover(insp):
    """서명본을 받은 리포트는 표지를 서명본 스캔으로 바꿔 보여주고 내려받는다."""
    if insp.status != Inspection.SIGNED or not insp.signed_file:
        return None
    return {'url': reverse('inspection_signed_file', args=[insp.pk]), 'pdf': insp.signed_file.name.lower().endswith('.pdf')}


@login_required
def view(request, pk):
    """리포트 조회: 점검 완료한 리포트를 읽기 전용으로 보여주고 내려받는다. 서명본이 없으면 수정할 수 있다."""
    insp = get_object_or_404(Inspection.objects.select_related('author'), pk=pk)
    if insp.status == Inspection.DRAFT:
        return redirect('inspection_edit', pk=pk)
    return render(request, 'inspection/view.html', {
        'insp': insp, 'period': T.period_label(insp.cycle, insp.period) if insp.cycle and insp.period else '',
        'editable': not insp.locked, 'signed': _signed_cover(insp), 'pdf_ready': pdf.available()})


@login_required
@require_GET
def download(request, pk):
    """리포트 PDF. 서명본을 받았으면 첫 장(표지)을 서명본 스캔으로 바꾼다."""
    insp = get_object_or_404(Inspection.objects.select_related('customer', 'author'), pk=pk)
    if insp.status == Inspection.DRAFT:
        return JsonResponse({'ok': False, 'error': '점검 완료 저장한 리포트만 내려받을 수 있습니다.'}, status=409)
    try:
        data = pdf.build(insp, request)
    except pdf.Unavailable as e:
        return JsonResponse({'ok': False, 'error': str(e)}, status=503)
    resp = HttpResponse(data, content_type='application/pdf')
    name = f'{insp.doc_no or insp.pk}{"-서명본" if _signed_cover(insp) else ""}.pdf'
    resp['Content-Disposition'] = f"attachment; filename*=UTF-8''{quote(name)}"
    return resp


@login_required
@require_GET
def api_devices(request):
    customer = request.GET.get('customer', '')
    found, total = T.search_clusters(int(customer) if customer.isdigit() else None, request.GET.get('q', '').strip()[:100])
    return JsonResponse({'results': found, 'total': total, 'limit': T.SEARCH_LIMIT})


@login_required
@require_POST
def check_register(request):
    """작성 화면에서 새 고객 요청 항목을 등록한다. 같은 이름이 있으면 그 항목을 돌려준다."""
    try:
        fields = _template_fields(_json_body(request))
    except ValueError:
        return JsonResponse({'ok': False, 'error': '입력값이 올바르지 않습니다.'}, status=400)
    if not fields['name']:
        return JsonResponse({'ok': False, 'error': '항목 이름을 입력하세요.'}, status=400)
    tpl, created = CustomCheckTemplate.objects.get_or_create(name=fields['name'], defaults={**fields, 'created_by': request.user})
    return JsonResponse({'ok': True, 'created': created, 'item': {'id': tpl.pk, 'name': tpl.name, 'scope': tpl.scope, 'expected': tpl.expected},
                         'templates': _templates_json()})


def _json_body(request):
    data = json.loads(request.body)
    if not isinstance(data, dict):
        raise ValueError
    return data


@login_required
@require_POST
def check_update(request, pk):
    """카드에서 등록 항목을 고친다. 이미 리포트에 넣은 항목은 리포트 쪽에 복사돼 있어 바뀌지 않는다."""
    tpl = get_object_or_404(CustomCheckTemplate, pk=pk)
    try:
        fields = _template_fields(_json_body(request))
    except ValueError:
        return JsonResponse({'ok': False, 'error': '입력값이 올바르지 않습니다.'}, status=400)
    if not fields['name']:
        return JsonResponse({'ok': False, 'error': '항목 이름을 입력하세요.'}, status=400)
    if CustomCheckTemplate.objects.filter(name=fields['name']).exclude(pk=tpl.pk).exists():
        return JsonResponse({'ok': False, 'error': f"'{fields['name']}' 항목이 이미 있습니다."}, status=400)
    CustomCheckTemplate.objects.filter(pk=tpl.pk).update(**fields)
    return JsonResponse({'ok': True, 'templates': _templates_json()})


@login_required
@require_POST
def check_delete(request, pk):
    get_object_or_404(CustomCheckTemplate, pk=pk).delete()
    return JsonResponse({'ok': True, 'templates': _templates_json()})


# ── 리포트 템플릿(점검 정보·대상 장비·고객 요청 항목 묶음). 모든 사용자가 저장·불러오기·삭제한다.
def _presets_json():
    return [{'id': t.pk, 'name': t.name, 'title': t.title, 'customer_label': t.customer_label, 'clusters': len(t.clusters),
             'custom': len(t.custom), 'by': (t.created_by.get_full_name() or t.created_by.username) if t.created_by else '',
             'updated': timezone.localtime(t.updated_at).strftime('%Y-%m-%d')}
            for t in ReportTemplate.objects.select_related('created_by')]


@login_required
@require_POST
def preset_save(request):
    """같은 이름이 있으면 overwrite가 참일 때만 덮어쓴다."""
    try:
        data = _json_body(request)
        clusters = list(dict.fromkeys(int(i) for i in data.get('clusters') or []))
        custom = [_template_fields(c) for c in data.get('custom') or [] if isinstance(c, dict)]
    except (ValueError, TypeError):
        return JsonResponse({'ok': False, 'error': '입력값이 올바르지 않습니다.'}, status=400)
    name = str(data.get('name', '')).strip()[:100]
    if not name:
        return JsonResponse({'ok': False, 'error': '템플릿 이름을 입력하세요.'}, status=400)
    fields = {'title': str(data.get('title', '')).strip()[:100], 'customer_label': str(data.get('customer_label', '')).strip()[:100],
              'customer_contact': str(data.get('customer_contact', '')).strip()[:100],
              'clusters': clusters, 'custom': [c for c in custom if c['name']]}
    tpl = ReportTemplate.objects.filter(name=name).first()
    if tpl and not data.get('overwrite'):
        return JsonResponse({'ok': False, 'exists': True, 'error': f"'{name}' 템플릿이 이미 있습니다."}, status=409)
    if tpl:
        ReportTemplate.objects.filter(pk=tpl.pk).update(**fields, updated_at=timezone.now())
    else:
        ReportTemplate.objects.create(name=name, created_by=request.user, **fields)
    return JsonResponse({'ok': True, 'presets': _presets_json()})


@login_required
@require_GET
def preset_load(request, pk):
    """불러올 내용. 그 사이 삭제된 장비는 빼고 몇 개 빠졌는지 알려준다."""
    tpl = get_object_or_404(ReportTemplate, pk=pk)
    found = [T.cluster_json(rep, rows) for rep, rows in T.clusters_for_ids(tpl.clusters)]
    return JsonResponse({'ok': True, 'title': tpl.title, 'customer_label': tpl.customer_label, 'customer_contact': tpl.customer_contact,
                         'clusters': found, 'missing': len(tpl.clusters) - len(found), 'custom': tpl.custom})


@login_required
@require_POST
def preset_delete(request, pk):
    get_object_or_404(ReportTemplate, pk=pk).delete()
    return JsonResponse({'ok': True, 'presets': _presets_json()})


def _next_doc_no(day):
    prefix = f"ETS-PM-{day:%Y%m}-"
    last = Inspection.objects.filter(doc_no__startswith=prefix).order_by('-doc_no').values_list('doc_no', flat=True).first()
    return f"{prefix}{int(last[len(prefix):]) + 1 if last else 1:03d}"


@login_required
@require_POST
def complete(request, pk):
    """점검 완료 저장: 미리보기의 '채우지 않은 곳'이 없어야 한다. 문서번호는 처음 완료할 때 붙인다."""
    insp = get_object_or_404(Inspection.objects.select_related('customer', 'author'), pk=pk)
    if insp.locked:
        return JsonResponse({'ok': False, 'error': '잠긴 리포트입니다.'}, status=409)
    problems = R.build(insp)['problems']
    if problems:
        return JsonResponse({'ok': False, 'error': f'채우지 않은 곳이 {len(problems)}건 있습니다.', 'problems': problems}, status=400)
    with transaction.atomic():
        insp = Inspection.objects.select_for_update().get(pk=pk)
        if not insp.doc_no:
            insp.doc_no = _next_doc_no(insp.inspected_at)
        if insp.status == Inspection.DRAFT:
            insp.status = Inspection.DONE
        insp.save(update_fields=['doc_no', 'status', 'updated_at'])
        StatusLog.objects.create(inspection=insp, user=request.user, action='점검 완료')
    day = insp.period if insp.cycle and insp.period else timezone.localtime(insp.created_at).date()  # 상태 화면에서 이 리포트가 보이는 달
    return JsonResponse({'ok': True, 'doc_no': insp.doc_no, 'status': insp.get_status_display(),
                         'next': f"{reverse('inspection_home')}?m={day:%Y-%m}"})


@login_required
@require_GET
def periods(request, pk):
    """작성 화면의 점검 기간 고르기: 대상 장비 주기와 고를 수 있는 기간."""
    insp = get_object_or_404(Inspection, pk=pk)
    ids = [int(i) for i in request.GET.get('ids', '').split(',') if i.isdigit()]
    cycles = S.target_cycles(ids)
    cycle = request.GET.get('cycle', '')
    cycle = cycle if cycle in cycles else insp.cycle if insp.cycle in cycles else cycles[0]
    return JsonResponse({'cycles': [[c, T.CYCLE_LABEL[c]] for c in cycles], 'cycle': cycle, 'options': S.period_options(insp, ids, cycle)})


# ── 서명본 등록: 고객이 서명한 표지 스캔본(1장)을 리포트에 붙인다 ──
SIGNED_MAX = 20 * 1024 * 1024
SIGNED_TYPES = {b'%PDF': '.pdf', b'\x89PNG': '.png', b'\xff\xd8\xff': '.jpg'}  # 확장자가 아니라 파일 앞부분으로 본다


def _signed_json(insp):
    names = [c.name for c in insp.clusters.all() if not c.excluded]
    return {'id': insp.pk, 'title': insp.title or '(제목 없음)', 'doc_no': insp.doc_no, 'customer': insp.customer_label or ', '.join(dict.fromkeys(c.customer for c in insp.clusters.all() if c.customer)),
            'period': T.period_label(insp.cycle, insp.period) if insp.cycle and insp.period else '', 'date': f'{insp.inspected_at:%Y.%m.%d}' if insp.inspected_at else '',
            'clusters': names, 'status': insp.status, 'status_label': insp.get_status_display(),
            'cover': reverse('inspection_preview', args=[insp.pk]) + '?embed=1&cover=1',
            'signed': reverse('inspection_signed_file', args=[insp.pk]) if insp.signed_file else ''}


@login_required
@require_GET
def signed_search(request):
    """점검 완료된 리포트 검색(문서번호·제목·고객사·클러스터). 이미 서명본이 있는 리포트도 다시 올릴 수 있게 함께 보여준다."""
    q = request.GET.get('q', '').strip()
    qs = Inspection.objects.exclude(status=Inspection.DRAFT).prefetch_related('clusters')
    if q:
        qs = qs.filter(Q(doc_no__icontains=q) | Q(title__icontains=q) | Q(customer_label__icontains=q)
                       | Q(clusters__name__icontains=q) | Q(clusters__customer__icontains=q)).distinct()
    rows = list(qs.order_by('-inspected_at', '-pk')[:30])
    rows.sort(key=lambda i: i.status == Inspection.SIGNED)  # 아직 안 받은 것을 위로
    return JsonResponse({'results': [_signed_json(i) for i in rows]})


@login_required
@require_POST
def signed_upload(request, pk):
    insp = get_object_or_404(Inspection, pk=pk)
    if insp.status == Inspection.DRAFT:
        return JsonResponse({'ok': False, 'error': '점검 완료 저장한 리포트에만 서명본을 올릴 수 있습니다.'}, status=409)
    f = request.FILES.get('file')
    if not f:
        return JsonResponse({'ok': False, 'error': '서명본 파일을 고르세요.'}, status=400)
    if f.size > SIGNED_MAX:
        return JsonResponse({'ok': False, 'error': '파일은 20MB까지 올릴 수 있습니다.'}, status=400)
    head = f.read(4)
    f.seek(0)
    ext = next((e for magic, e in SIGNED_TYPES.items() if head.startswith(magic)), None)
    if not ext:
        return JsonResponse({'ok': False, 'error': 'PDF, PNG, JPG 파일만 올릴 수 있습니다.'}, status=400)
    if ext == '.pdf':  # 해상도는 그대로, 용량만 줄여 저장한다
        from django.core.files.base import ContentFile
        from .pdfshrink import shrink
        f = ContentFile(shrink(f.read()))
    old = insp.signed_file.name
    with transaction.atomic():
        insp.signed_file.save(f'{insp.doc_no or insp.pk}-signed{ext}', f, save=False)
        insp.status, insp.locked = Inspection.SIGNED, True
        insp.signed_received_at, insp.signed_uploaded_by = timezone.now(), request.user
        insp.save()
        StatusLog.objects.create(inspection=insp, user=request.user, action='서명본 다시 등록' if old else '서명본 수령')
    if old and old != insp.signed_file.name:
        insp.signed_file.storage.delete(old)
    return JsonResponse({'ok': True, 'report': _signed_json(insp)})


@login_required
@require_GET
@xframe_options_sameorigin  # 리포트 조회 화면의 표지 자리에 띄운다
def signed_file(request, pk):
    insp = get_object_or_404(Inspection, pk=pk)
    if not insp.signed_file:
        raise Http404
    return FileResponse(insp.signed_file.open('rb'), filename=insp.signed_file.name.rsplit('/', 1)[-1])  # 화면 안에서 보이게 inline


# ── 작성 완료 리포트: 연도·월·주기로 골라 보기·내려받기·삭제 ──
REPORTS_PER_PAGE = 50


def _period_filter(year, month, cycle):
    """점검 기간으로 거른다. 월을 고르면 그 달이 든 기간(분기·반기 포함), 주기가 없는 직접 생성 리포트는 점검일로."""
    cycles = [cycle] if cycle else list(T.CYCLE_MONTHS)
    if month:
        day = datetime.date(year, month, 1)
        q = Q()
        for c in cycles:
            q |= Q(cycle=c, period=T.period_start(c, day))
        return q | (Q(cycle='', inspected_at__year=year, inspected_at__month=month) if not cycle else Q(pk__in=[]))
    q = Q(cycle__in=cycles, period__year=year)
    return q | (Q(cycle='', inspected_at__year=year) if not cycle else Q(pk__in=[]))


@login_required
@require_GET
def report_list(request):
    from django.core.paginator import Paginator
    today = timezone.localdate()
    try:
        year = int(request.GET.get('y') or today.year)
        month = int(request.GET['m'] or 0) if 'm' in request.GET else today.month  # 처음엔 이번 달, '월 전체'는 m= (빈 값)
    except ValueError:
        year, month = today.year, today.month
    month = month if 1 <= month <= 12 else 0
    cycle = request.GET.get('c', '')
    cycle = cycle if cycle in T.CYCLE_MONTHS else ''
    q, st = request.GET.get('q', '').strip(), request.GET.get('s', '')
    finished = Inspection.objects.exclude(status=Inspection.DRAFT)
    base = finished.filter(_period_filter(year, month, cycle))
    if q:
        base = base.filter(Q(title__icontains=q) | Q(doc_no__icontains=q) | Q(customer_label__icontains=q)
                           | Q(clusters__name__icontains=q) | Q(clusters__customer__icontains=q)).distinct()
    counts = dict(Inspection.objects.filter(pk__in=base.values('pk')).order_by().values_list('status').annotate(n=Count('pk')))
    st = st if st in {k for k, _ in Inspection.STATUS} - {Inspection.DRAFT} else ''
    reports = base.filter(status=st) if st else base
    page = Paginator(reports.select_related('author').prefetch_related('clusters').order_by('-period', '-inspected_at', '-pk'),
                     REPORTS_PER_PAGE).get_page(request.GET.get('page'))
    for r in page:
        r.period_label = T.period_label(r.cycle, r.period) if r.cycle and r.period else ''
        r.deletable = _deletable(r)
    first = finished.exclude(period=None).order_by('period').values_list('period', flat=True).first()
    years = list(range(today.year, min(first.year if first else today.year, year) - 1, -1))
    chips = [('', '전체', sum(counts.values()))] + [(k, label, counts.get(k, 0)) for k, label in Inspection.STATUS if k != Inspection.DRAFT]
    from urllib.parse import urlencode
    keep = urlencode({'y': year, 'm': month or '', **{k: v for k, v in (('c', cycle), ('q', q)) if v}})  # 상태 칩·페이지 이동 때 고른 조건 유지('월 전체'도)
    return render(request, 'inspection/reports.html', {
        'page': page, 'q': q, 'st': st, 'chips': chips, 'year': year, 'month': month, 'cycle': cycle, 'keep': keep,
        'years': years, 'months': range(1, 13), 'cycles': T.CYCLES})


# ── 연도별 수행 현황: 작성자 기준, 지연은 점검일이 점검 기간 마지막 날보다 늦은 것 ──
@login_required
def stats(request):
    today = timezone.localdate()
    try:
        year = int(request.GET.get('y', today.year))
    except ValueError:
        year = today.year
    done = (Inspection.objects.exclude(status=Inspection.DRAFT).filter(inspected_at__year=year)
            .select_related('author').prefetch_related('clusters').order_by('inspected_at', 'pk'))
    people, late = {}, []
    for insp in done:
        a = insp.author
        name = (f'{a.last_name}{a.first_name}' or a.username) if a else '(작성자 없음)'
        p = people.setdefault(name, {'name': name, 'months': [0] * 12, 'reports': 0, 'clusters': 0, 'late': 0, 'late_days': 0, 'signed': 0})
        p['months'][insp.inspected_at.month - 1] += 1
        p['reports'] += 1
        p['clusters'] += sum(1 for c in insp.clusters.all() if not c.excluded)
        p['signed'] += insp.status == Inspection.SIGNED
        if insp.cycle and insp.period and insp.period >= T.LATE_FROM:
            due = T.period_end(insp.cycle, insp.period)
            days = (insp.inspected_at - due).days
            if days > 0:
                p['late'] += 1
                p['late_days'] += days
                late.append({'insp': insp, 'name': name, 'period': T.period_label(insp.cycle, insp.period), 'due': due, 'days': days})
    rows = sorted(people.values(), key=lambda p: (-p['reports'], p['name']))
    for p in rows:
        p['avg_late'] = round(p['late_days'] / p['late'], 1) if p['late'] else 0
    total = {'months': [sum(p['months'][i] for p in rows) for i in range(12)], **{k: sum(p[k] for p in rows) for k in ('reports', 'clusters', 'late', 'signed')}}
    first = Inspection.objects.exclude(inspected_at=None).order_by('inspected_at').values_list('inspected_at', flat=True).first()
    years = list(range(today.year, (first.year if first else today.year) - 1, -1))
    if year not in years:
        years.append(year)
    return render(request, 'inspection/stats.html', {'year': year, 'years': years, 'rows': rows, 'total': total,
                                                     'late': sorted(late, key=lambda r: -r['days']), 'month_nums': range(1, 13)})


@login_required
@require_POST
def signed_delete(request, pk):
    """서명본 삭제: 파일을 지우고 점검 완료 상태로 되돌린다(잠금도 푼다)."""
    insp = get_object_or_404(Inspection, pk=pk)
    if not insp.signed_file and insp.status != Inspection.SIGNED:
        return JsonResponse({'ok': False, 'error': '등록된 서명본이 없습니다.'}, status=409)
    name = insp.signed_file.name
    with transaction.atomic():
        insp.signed_file = ''
        insp.status, insp.locked = Inspection.DONE, False
        insp.signed_received_at = insp.signed_uploaded_by = None
        insp.save()
        StatusLog.objects.create(inspection=insp, user=request.user, action='서명본 삭제')
    if name:
        insp.signed_file.storage.delete(name)  # DB가 바뀐 뒤에 지운다(실패해도 리포트는 점검완료로 남는다)
    return redirect('inspection_view', pk=pk)


# ── 내 서명: 마우스로 그리거나 사진을 올리면 다듬어서 저장한다. 리포트 표지에 작성자 서명으로 들어간다 ──
def _my_signature(user):
    return G.stored_data_url(EngineerSignature.objects.filter(user=user).first())


def _signature_source(request):
    f = request.FILES.get('file')
    if not f:
        raise G.SignatureError('서명을 그리거나 사진을 골라 주세요.')
    if f.size > G.MAX_UPLOAD:
        raise G.SignatureError('사진은 10MB까지 올릴 수 있습니다.')
    return G.process(f.read(), request.POST.get('weight', 'auto'))


@login_required
@require_GET
def signature_get(request):
    return JsonResponse({'image': _my_signature(request.user)})


@login_required
@require_POST
def signature_preview(request):
    try:
        png, weight = _signature_source(request)
    except G.SignatureError as e:
        return JsonResponse({'ok': False, 'error': str(e)}, status=400)
    return JsonResponse({'ok': True, 'image': G.data_url(png), 'weight': weight})


@login_required
@require_POST
def signature_save(request):
    """미리보기와 같은 처리를 서버에서 다시 해서 저장한다(브라우저가 보낸 결과 그림을 그대로 믿지 않는다)."""
    from django.core.files.base import ContentFile
    try:
        png, weight = _signature_source(request)
    except G.SignatureError as e:
        return JsonResponse({'ok': False, 'error': str(e)}, status=400)
    sig = EngineerSignature.objects.filter(user=request.user).first() or EngineerSignature(user=request.user)
    old = sig.image.name if sig.pk else ''
    sig.image.save(f'user-{request.user.pk}.png', ContentFile(png), save=False)
    sig.save()
    if old and old != sig.image.name:
        sig.image.storage.delete(old)
    return JsonResponse({'ok': True, 'image': G.data_url(png), 'weight': weight})


@login_required
@require_POST
def signature_delete(request):
    sig = EngineerSignature.objects.filter(user=request.user).first()
    if sig:
        name = sig.image.name
        sig.delete()
        if name:
            sig.image.storage.delete(name)
    return JsonResponse({'ok': True})
