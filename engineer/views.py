"""담당 엔지니어 화면·API. 로그인한 사용자는 누구나 바꿀 수 있고 모든 변경은 ChangeBatch로 남는다."""
import json

from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.shortcuts import render
from django.views.decorators.http import require_GET, require_POST

from . import ops


def _body(request):
    try:
        data = json.loads(request.body)
    except ValueError:
        raise ops.OpError('입력값이 올바르지 않습니다.')
    if not isinstance(data, dict):
        raise ops.OpError('입력값이 올바르지 않습니다.')
    try:
        ids = [int(i) for i in data.get('cluster_ids') or []]
        a = int(data['a']) if data.get('a') else None
        b = int(data['b']) if data.get('b') else None
    except (TypeError, ValueError):
        raise ops.OpError('입력값이 올바르지 않습니다.')
    return ids, str(data.get('op', '')), a, b, str(data.get('old_primary') or 'sub')


def _people(result):
    ids = {u for r in result['rows'] for st in (r['before'], r['after']) for u in ([st['p']] if st['p'] else []) + st['s']}
    users = get_user_model().objects.filter(pk__in=ids).select_related('profile')
    return {u.pk: {'name': ops.person_name(u), 'resigned': ops.is_resigned(u)} for u in users}


def _json(result):
    rows = [{k: v for k, v in r.items() if k != 'key'} for r in result['rows']]
    return {**result, 'rows': rows, 'people': _people(result), 'ok': True}


@login_required
@require_POST
def api_plan(request):
    try:
        return JsonResponse(_json(ops.plan(*_body(request))))
    except ops.OpError as e:
        return JsonResponse({'ok': False, 'error': str(e)}, status=400)


@login_required
@require_POST
def api_apply(request):
    try:
        return JsonResponse(_json(ops.apply(request.user, *_body(request))))
    except ops.OpError as e:
        return JsonResponse({'ok': False, 'error': str(e)}, status=400)


@login_required
@require_POST
def api_undo(request, pk):
    try:
        return JsonResponse({'ok': True, **ops.undo(request.user, pk)})
    except ops.OpError as e:
        return JsonResponse({'ok': False, 'error': str(e)}, status=400)


@login_required
def home(request):
    return render(request, 'engineer/home.html', {'me': request.user.pk})


@login_required
@require_GET
def api_board(request):
    return JsonResponse(ops.board())


@login_required
@require_GET
def api_summary(request):
    return JsonResponse(ops.summary())


@login_required
@require_GET
def api_history(request):
    return JsonResponse(ops.history())


@login_required
def api_rule(request):
    if request.method == 'GET':
        return JsonResponse(ops.rule_info())
    if request.method != 'POST':
        return JsonResponse({'ok': False, 'error': '허용하지 않는 요청입니다.'}, status=405)
    try:
        data = json.loads(request.body)
        if not isinstance(data, dict):
            raise ValueError
        return JsonResponse({'ok': True, **ops.save_rule(data.get('excluded_ranks'), data.get('included'))})
    except ValueError as e:  # OpError도 ValueError
        return JsonResponse({'ok': False, 'error': str(e) if isinstance(e, ops.OpError) else '입력값이 올바르지 않습니다.'}, status=400)


@login_required
@require_GET
def export_xlsx(request):
    from .export import workbook
    raw = request.GET.get('ids')
    try:
        ids = None if raw is None else {int(x) for x in raw.split(',') if x}
    except ValueError:
        return JsonResponse({'ok': False, 'error': '입력값이 올바르지 않습니다.'}, status=400)
    return workbook(ids)
