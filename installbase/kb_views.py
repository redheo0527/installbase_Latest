"""Knowledge Base 화면. 로그인한 사용자는 모두 읽기·작성·수정, 페이지 삭제는 작성자·관리자, 노트북·섹션 관리는 관리자."""
import json
import os
from datetime import timedelta

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Max, Prefetch, Q
from django.http import FileResponse, Http404, HttpResponseBadRequest, HttpResponseForbidden, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST
from PIL import Image, UnidentifiedImageError

from .kb_content import InvalidBody, clean_body
from .kb_models import NOTEBOOK_COLORS, KBAttachment, KBNotebook, KBPage, KBSection

FILE_TYPES = {
    'png': 'image/png', 'jpg': 'image/jpeg', 'jpeg': 'image/jpeg', 'gif': 'image/gif', 'webp': 'image/webp',
    'pdf': 'application/pdf', 'txt': 'text/plain; charset=utf-8', 'log': 'text/plain; charset=utf-8', 'zip': 'application/zip',
}
IMAGE_EXTS = {'png', 'jpg', 'jpeg', 'gif', 'webp'}
SHOWN_INLINE = IMAGE_EXTS | {'pdf'}  # 나머지는 내려받기로만 준다
MAX_BODY_BYTES = 4 * 1024 * 1024
HISTORY_MERGE = timedelta(minutes=10)
HISTORY_FIELDS = {'title': '제목', 'body': '본문', 'tags': '태그', 'status': '상태', 'section': '위치', 'deleted_at': '삭제'}
STATUS_KEYS = {key for key, _ in KBPage.STATUS_CHOICES}


def _is_admin(user):
    return user.is_staff or user.is_superuser


def _name(user):
    if not user:
        return '알 수 없음'
    return f'{user.last_name}{user.first_name}' if (user.last_name or user.first_name) else user.username


def _live_pages():
    return KBPage.objects.filter(deleted_at__isnull=True)


def _back(request):
    nxt = request.POST.get('next', '')
    return redirect(nxt if url_has_allowed_host_and_scheme(nxt, {request.get_host()}) else 'kb_home')


def _tree():
    pages = _live_pages().only('id', 'title', 'status', 'section_id', 'order')
    return KBNotebook.objects.prefetch_related(Prefetch('sections', KBSection.objects.prefetch_related(Prefetch('pages', pages))))


def _search_scopes(tree, scope):
    """검색 범위 목록 [(값, 이름, 섹션인지, 선택)] — 전체, 노트북, 그 아래 섹션 순."""
    options = [('', '전체', False, not scope)]
    for nb in tree:
        options.append((f'nb-{nb.pk}', nb.name, False, scope == f'nb-{nb.pk}'))
        options += [(f'sec-{sec.pk}', sec.name, True, scope == f'sec-{sec.pk}') for sec in nb.sections.all()]
    return options


def _history(page):
    records = list(page.history.select_related('history_user').order_by('-history_date', '-history_id')[:21])
    rows = []
    for i, rec in enumerate(records[:20]):
        prev = records[i + 1] if i + 1 < len(records) else None
        if rec.history_type == '+' or prev is None:
            what = '페이지 생성'
        else:
            changed = [HISTORY_FIELDS[f] for f in rec.diff_against(prev).changed_fields if f in HISTORY_FIELDS]
            what = ' · '.join(changed) + ' 수정' if changed else '수정'
        who = rec.history_user or (page.author if what == '페이지 생성' else None)  # 셸·관리 화면에서 만든 페이지는 이력에 사람이 없다
        rows.append({'who': _name(who), 'what': what, 'when': rec.history_date})
    return rows


def _page_context(request, page):
    tree = list(_tree())
    live = _live_pages()
    return {
        'notebooks': tree, 'page': page, 'colors': NOTEBOOK_COLORS, 'statuses': KBPage.STATUS_CHOICES,
        'doc_count': live.count(), 'monitoring_count': live.filter(status='monitoring').count(),
        'is_admin': _is_admin(request.user), 'search_scopes': _search_scopes(tree, ''),
        'first_section': next((s for nb in tree for s in nb.sections.all()), None),
        'attachments': page.attachments.filter(inline=False) if page else [],
        'history': _history(page) if page else [],
        'author_name': _name(page.author) if page else '',
        'can_delete': bool(page) and (_is_admin(request.user) or page.author_id == request.user.id),
        'editor_state': {
            'id': page.pk, 'rev': page.rev, 'title': page.title, 'body': page.body or None, 'tags': page.tags,
            'status': page.status, 'saveUrl': f'/kb/{page.pk}/save/', 'uploadUrl': f'/kb/{page.pk}/upload/',
        } if page else None,
    }


@login_required
def kb_home(request):
    first = _live_pages().select_related('section__notebook').order_by('section__notebook__order', 'section__notebook_id', 'section__order', 'section_id', 'order', 'id').first()
    if first:
        return redirect('kb_page', pk=first.pk)
    return render(request, 'kb/kb_page.html', _page_context(request, None))


@login_required
def kb_page(request, pk):
    page = get_object_or_404(_live_pages().select_related('section__notebook', 'author'), pk=pk)
    return render(request, 'kb/kb_page.html', _page_context(request, page))


def _clean_tags(raw):
    if not isinstance(raw, list):
        raise InvalidBody('태그 형식이 올바르지 않습니다.')
    tags = []
    for tag in raw:
        tag = str(tag).strip()[:40]
        if tag and tag not in tags:
            tags.append(tag)
    return tags[:20]


def _merge_history(page, user):
    """같은 사람이 10분 안에 다시 저장하면 바로 앞 이력을 지워 마지막 한 줄만 남긴다(자동 저장으로 이력이 쌓이지 않게)."""
    recs = list(page.history.order_by('-history_date', '-history_id')[:2])
    if len(recs) == 2 and recs[1].history_type == '~' and recs[1].history_user_id == user.id \
            and recs[0].history_date - recs[1].history_date <= HISTORY_MERGE:
        recs[1].delete()


@login_required
@require_POST
def kb_page_save(request, pk):
    if len(request.body) > MAX_BODY_BYTES:
        return JsonResponse({'error': '본문이 너무 큽니다. 스크린샷은 붙여넣기로 올려 주세요.'}, status=413)
    try:
        data = json.loads(request.body)
        if not isinstance(data, dict):
            raise ValueError
    except ValueError:
        return JsonResponse({'error': '요청 형식이 올바르지 않습니다.'}, status=400)
    with transaction.atomic():
        page = get_object_or_404(_live_pages().select_for_update(), pk=pk)
        if data.get('rev') != page.rev:
            return JsonResponse({'error': '다른 사용자가 먼저 수정했습니다. 새로고침한 뒤 다시 편집해 주세요.', 'rev': page.rev}, status=409)
        changes = {}
        try:
            if 'title' in data:
                title = str(data['title'] or '').strip()[:200]
                if not title:
                    raise InvalidBody('제목을 입력해 주세요.')
                changes['title'] = title
            if 'body' in data:
                changes['body'], changes['body_text'] = clean_body(data['body'])
            if 'tags' in data:
                changes['tags'] = _clean_tags(data['tags'])
            if 'status' in data:
                if data['status'] not in STATUS_KEYS:
                    raise InvalidBody('알 수 없는 상태입니다.')
                changes['status'] = data['status']
        except InvalidBody as exc:
            return JsonResponse({'error': str(exc)}, status=400)
        changes = {k: v for k, v in changes.items() if getattr(page, k) != v}
        if changes:
            for key, value in changes.items():
                setattr(page, key, value)
            page.rev += 1
            page.save()
            _merge_history(page, request.user)
    return JsonResponse({'ok': True, 'rev': page.rev, 'saved_at': timezone.localtime(page.updated_at).strftime('%H:%M')})


@login_required
@require_POST
def kb_page_create(request):
    section = get_object_or_404(KBSection, pk=request.POST.get('section'))
    order = (_live_pages().filter(section=section).aggregate(m=Max('order'))['m'] or 0) + 1
    page = KBPage.objects.create(section=section, title='제목 없음', author=request.user, order=order,
                                 body={'type': 'doc', 'content': [{'type': 'paragraph'}]})
    return redirect('kb_page', pk=page.pk)


@login_required
@require_POST
def kb_page_delete(request, pk):
    page = get_object_or_404(_live_pages(), pk=pk)
    if not (_is_admin(request.user) or page.author_id == request.user.id):
        return HttpResponseForbidden('작성자나 관리자만 삭제할 수 있습니다.')
    page.deleted_at = timezone.now()
    page.save()
    messages.success(request, f"'{page.title}' 페이지를 삭제했습니다.")
    return redirect('kb_home')


@login_required
@require_POST
def kb_upload(request, pk):
    page = get_object_or_404(_live_pages(), pk=pk)
    upload = request.FILES.get('file')
    if not upload:
        return JsonResponse({'error': '파일이 없습니다.'}, status=400)
    name = os.path.basename(upload.name or 'file')[-200:]
    ext = os.path.splitext(name)[1].lstrip('.').lower()
    if ext not in FILE_TYPES:
        return JsonResponse({'error': '이미지(png·jpg·gif·webp), PDF, txt·log, zip만 올릴 수 있습니다.'}, status=400)
    if upload.size > settings.KB_MAX_UPLOAD_BYTES:
        return JsonResponse({'error': f'파일은 {settings.KB_MAX_UPLOAD_BYTES // (1024 * 1024)}MB까지 올릴 수 있습니다.'}, status=400)
    if ext in IMAGE_EXTS:
        try:
            Image.open(upload).verify()
        except (UnidentifiedImageError, OSError, SyntaxError, ValueError):
            return JsonResponse({'error': '이미지 파일이 아니거나 손상되었습니다.'}, status=400)
        upload.seek(0)
    att = KBAttachment.objects.create(page=page, file=upload, original_name=name, size=upload.size,
                                      inline=request.POST.get('inline') == '1', uploaded_by=request.user)
    return JsonResponse({'id': att.pk, 'url': f'/kb/files/{att.pk}/', 'name': name, 'size': att.size, 'ext': ext, 'inline': att.inline})


@login_required
def kb_file(request, pk):
    att = get_object_or_404(KBAttachment.objects.select_related('page'), pk=pk, page__deleted_at__isnull=True)
    ext = att.ext
    try:
        fh = att.file.open('rb')
    except FileNotFoundError:
        raise Http404('파일이 없습니다.')
    resp = FileResponse(fh, content_type=FILE_TYPES.get(ext, 'application/octet-stream'),
                        as_attachment=ext not in SHOWN_INLINE, filename=att.original_name)
    resp['X-Content-Type-Options'] = 'nosniff'
    resp['Cache-Control'] = 'private, max-age=86400'
    return resp


@login_required
@require_POST
def kb_attachment_delete(request, pk):
    att = get_object_or_404(KBAttachment.objects.select_related('page'), pk=pk)
    if not (_is_admin(request.user) or request.user.id in (att.uploaded_by_id, att.page.author_id)):
        return HttpResponseForbidden('올린 사람, 페이지 작성자, 관리자만 지울 수 있습니다.')
    att.file.delete(save=False)
    att.delete()
    return JsonResponse({'ok': True})


def _admin_only(view):
    def wrapped(request, *args, **kwargs):
        if not _is_admin(request.user):
            return HttpResponseForbidden('관리자만 노트북과 섹션을 관리할 수 있습니다.')
        return view(request, *args, **kwargs)
    return login_required(require_POST(wrapped))


@_admin_only
def kb_notebook_save(request):
    name = (request.POST.get('name') or '').strip()[:100]
    color = request.POST.get('color') if request.POST.get('color') in dict(NOTEBOOK_COLORS) else 'blue'
    if not name:
        return HttpResponseBadRequest('노트북 이름을 입력해 주세요.')
    if request.POST.get('id'):
        KBNotebook.objects.filter(pk=request.POST['id']).update(name=name, color=color)
    else:
        KBNotebook.objects.create(name=name, color=color, order=(KBNotebook.objects.aggregate(m=Max('order'))['m'] or 0) + 1)
    return _back(request)


@_admin_only
def kb_section_save(request):
    name = (request.POST.get('name') or '').strip()[:100]
    if not name:
        return HttpResponseBadRequest('섹션 이름을 입력해 주세요.')
    if request.POST.get('id'):
        KBSection.objects.filter(pk=request.POST['id']).update(name=name)
    else:
        notebook = get_object_or_404(KBNotebook, pk=request.POST.get('notebook'))
        KBSection.objects.create(notebook=notebook, name=name, order=(notebook.sections.aggregate(m=Max('order'))['m'] or 0) + 1)
    return _back(request)


@_admin_only
def kb_notebook_delete(request, pk):
    notebook = get_object_or_404(KBNotebook, pk=pk)
    if notebook.sections.exists():
        return HttpResponseBadRequest('섹션이 남아 있는 노트북은 지울 수 없습니다. 섹션을 먼저 옮기거나 지워 주세요.')
    notebook.delete()
    return _back(request)


@_admin_only
def kb_section_delete(request, pk):
    section = get_object_or_404(KBSection, pk=pk)
    if section.pages.exists():
        return HttpResponseBadRequest('페이지가 남아 있는 섹션은 지울 수 없습니다(삭제한 페이지도 이력 보존을 위해 남아 있습니다).')
    section.delete()
    return _back(request)


@login_required
@require_POST
def kb_reorder(request):
    try:
        data = json.loads(request.body)
        kind, ids = data['kind'], [int(x) for x in data['ids']]
        parent = int(data['parent']) if data.get('parent') is not None else None
    except (ValueError, KeyError, TypeError):
        return JsonResponse({'error': '요청 형식이 올바르지 않습니다.'}, status=400)
    if kind in ('notebook', 'section') and not _is_admin(request.user):
        return JsonResponse({'error': '관리자만 노트북과 섹션 순서를 바꿀 수 있습니다.'}, status=403)
    # 종류마다 (모델, 부모 모델, 부모 필드). 노트북은 부모가 없다
    model, parent_model, parent_field = {
        'notebook': (KBNotebook, None, None), 'section': (KBSection, KBNotebook, 'notebook'), 'page': (KBPage, KBSection, 'section'),
    }.get(kind, (None, None, None))
    if model is None or (parent_model and parent is None):
        return JsonResponse({'error': '요청 형식이 올바르지 않습니다.'}, status=400)
    extra = {parent_field: get_object_or_404(parent_model, pk=parent)} if parent_model else {}
    qs = _live_pages() if model is KBPage else model.objects
    if len(set(ids)) != len(ids) or qs.filter(pk__in=ids).count() != len(ids):
        return JsonResponse({'error': '목록이 바뀌었습니다. 새로고침해 주세요.'}, status=400)
    with transaction.atomic():
        for order, pk in enumerate(ids):
            qs.filter(pk=pk).update(order=order, **extra)  # update()는 이력을 남기지 않는다(순서는 이력 대상 아님)
    return JsonResponse({'ok': True})


def kb_search(query, scope=''):
    """제목·본문·태그에서 찾는다. 띄어 쓴 단어는 모두 들어 있어야 한다. scope: '' 전체, 'nb-3' 노트북, 'sec-7' 섹션."""
    pages = _live_pages().select_related('section__notebook')
    kind, _, pk = scope.partition('-')
    if pk.isdigit():
        pages = pages.filter(**{'nb': {'section__notebook_id': pk}, 'sec': {'section_id': pk}}.get(kind, {}))
    for word in query.split()[:10]:
        pages = pages.filter(Q(title__icontains=word) | Q(body_text__icontains=word) | Q(tags__icontains=word))
    return pages.order_by('-updated_at')[:100] if query.split() else pages.none()


SNIPPET = 70


def _snippet(text, words):
    """본문에서 처음 찾은 단어 앞뒤를 잘라 (앞, 찾은 말, 뒤)로 준다. 템플릿이 이스케이프하고 찾은 말만 강조한다."""
    lower = text.lower()
    hits = [(lower.find(w.lower()), w) for w in words if lower.find(w.lower()) >= 0]
    if not hits:
        return None
    at, word = min(hits)
    start = max(0, at - SNIPPET)
    return {'pre': ('…' if start else '') + text[start:at], 'hit': text[at:at + len(word)],
            'post': text[at + len(word):at + len(word) + SNIPPET * 2] + ('…' if at + len(word) + SNIPPET * 2 < len(text) else '')}


@login_required
def kb_search_page(request):
    query = (request.GET.get('q') or '').strip()[:100]
    scope = (request.GET.get('scope') or '').strip()
    words = query.split()
    results = []
    for page in kb_search(query, scope):
        title_hit = any(w.lower() in page.title.lower() for w in words)
        results.append({'page': page, 'snippet': _snippet(page.body_text or '', words), 'title_hit': title_hit,
                        'status': dict(KBPage.STATUS_CHOICES).get(page.status, '') if page.status else ''})
    results.sort(key=lambda r: not r['title_hit'])  # 제목에서 찾은 문서를 먼저
    tree = list(_tree())
    scopes = _search_scopes(tree, scope)
    return render(request, 'kb/kb_search.html', {
        'query': query, 'scope': scope, 'results': results, 'search_scopes': scopes,
        'scope_name': next((name for value, name, _, on in scopes if on), '전체'),
    })

