"""Tiptap 본문 JSON 검증. 브라우저가 보낸 JSON은 그대로 믿지 않고, 아는 블록·속성만 남긴다."""
import re

CALLOUT_KINDS = ('symptom', 'cause', 'action', 'note')
# 노드 종류 → 남길 속성. 여기 없는 노드는 거부한다
NODE_ATTRS = {
    'doc': (), 'paragraph': (), 'text': (), 'hardBreak': (), 'horizontalRule': (),
    'heading': ('level',), 'bulletList': (), 'orderedList': ('start', 'type'), 'listItem': (), 'blockquote': (),
    'codeBlock': ('language',), 'image': ('src', 'alt', 'title', 'width'),
    'calloutRow': (), 'callout': ('kind',),
    'table': (), 'tableRow': (), 'tableHeader': ('colspan', 'rowspan', 'colwidth'), 'tableCell': ('colspan', 'rowspan', 'colwidth'),
}
MARK_ATTRS = {'bold': (), 'italic': (), 'strike': (), 'underline': (), 'code': (), 'link': ('href', 'target', 'rel')}
KB_IMAGE_SRC = re.compile(r'^/kb/files/\d+/$')
SAFE_HREF = re.compile(r'^(https?://|mailto:|/(?!/))', re.I)
MAX_NODES = 20000
MAX_DEPTH = 40
MAX_SPAN = 50
CELL_KINDS = ('tableHeader', 'tableCell')


class InvalidBody(ValueError):
    pass


def _attrs(raw, allowed):
    if not allowed or not isinstance(raw, dict):
        return None
    kept = {k: raw[k] for k in allowed if raw.get(k) is not None and (isinstance(raw[k], (str, int)) or k == 'colwidth')}
    return kept or None


def _check_cell(attrs):
    span = {k: attrs.get(k, 1) for k in ('colspan', 'rowspan')}
    if not all(isinstance(v, int) and not isinstance(v, bool) and 1 <= v <= MAX_SPAN for v in span.values()):
        raise InvalidBody('표 칸 병합 값이 올바르지 않습니다.')
    width = attrs.get('colwidth')
    if width is not None and not (isinstance(width, list) and len(width) <= span['colspan']
                                  and all(isinstance(w, int) and not isinstance(w, bool) and 0 <= w <= 4000 for w in width)):
        raise InvalidBody('표 열 너비 값이 올바르지 않습니다.')


def _check_attrs(kind, attrs):
    attrs = attrs or {}
    if kind == 'image' and not KB_IMAGE_SRC.match(str(attrs.get('src', ''))):
        raise InvalidBody('본문 이미지는 KB에 올린 파일만 넣을 수 있습니다.')
    if kind in CELL_KINDS:
        _check_cell(attrs)
    if kind == 'callout' and attrs.get('kind') not in CALLOUT_KINDS:
        raise InvalidBody('알 수 없는 콜아웃 종류입니다.')
    if kind == 'heading' and attrs.get('level') not in (1, 2, 3):
        raise InvalidBody('제목 단계는 1~3만 쓸 수 있습니다.')
    if kind == 'link' and not SAFE_HREF.match(str(attrs.get('href', ''))):
        raise InvalidBody('링크는 http, https, mailto 주소만 넣을 수 있습니다.')


def clean_body(node):
    """검증한 새 JSON과 검색용 평문을 돌려준다. 문제가 있으면 InvalidBody."""
    texts, count = [], [0]

    def walk(item, depth):
        count[0] += 1
        if depth > MAX_DEPTH or count[0] > MAX_NODES or not isinstance(item, dict):
            raise InvalidBody('본문 구조가 올바르지 않거나 너무 큽니다.')
        kind = item.get('type')
        if kind not in NODE_ATTRS:
            raise InvalidBody(f'지원하지 않는 블록입니다: {str(kind)[:30]}')
        out = {'type': kind}
        attrs = _attrs(item.get('attrs'), NODE_ATTRS[kind])
        _check_attrs(kind, attrs)
        if attrs:
            out['attrs'] = attrs
        if kind == 'text':
            text = item.get('text')
            if not isinstance(text, str) or not text:
                raise InvalidBody('빈 글자 블록이 있습니다.')
            out['text'] = text
            texts.append(text)
            marks = []
            for mark in item.get('marks') or []:
                mkind = (mark or {}).get('type') if isinstance(mark, dict) else None
                if mkind not in MARK_ATTRS:
                    raise InvalidBody(f'지원하지 않는 글자 서식입니다: {str(mkind)[:30]}')
                mattrs = _attrs(mark.get('attrs'), MARK_ATTRS[mkind])
                _check_attrs(mkind, mattrs)
                marks.append({'type': mkind, **({'attrs': mattrs} if mattrs else {})})
            if marks:
                out['marks'] = marks
            return out
        content = item.get('content')
        if content is not None:
            if not isinstance(content, list):
                raise InvalidBody('본문 구조가 올바르지 않습니다.')
            out['content'] = [walk(child, depth + 1) for child in content]
            if kind in ('paragraph', 'heading', 'codeBlock', 'listItem', 'tableRow'):
                texts.append('\n')
            elif kind in CELL_KINDS:
                texts.append(' ')
        return out

    if node in (None, {}):
        return {'type': 'doc', 'content': [{'type': 'paragraph'}]}, ''
    cleaned = walk(node, 0)
    if cleaned['type'] != 'doc':
        raise InvalidBody('본문 최상위는 문서여야 합니다.')
    return cleaned, re.sub(r'\n{2,}', '\n', ''.join(texts)).strip()


def body_text(node):
    try:
        return clean_body(node)[1]
    except InvalidBody:
        return ''
