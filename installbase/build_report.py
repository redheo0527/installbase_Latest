"""구축 완료 보고서 PPT 생성.

선택한 클러스터의 installbase 정보(장비 상세 화면과 같은 내용: 모델 사양, 노드·IP, 스위치 연결,
디스크·셸프, Active IQ 용량·볼륨·LIF·포트, Rack 실장도, 이력)와 작성자가 폼에 입력한 내용을
16:9 PPTX 한 개로 만든다. 색은 화면의 네이비 테마를 따른다.
"""
import re
from collections import OrderedDict
from io import BytesIO
from pathlib import Path

from django.conf import settings
from django.db.models import Q
from django.utils import timezone
from lxml import etree
from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.shapes import MSO_SHAPE
from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
from pptx.oxml.ns import qn
from pptx.util import Emu, Inches, Pt

from .controller_specs import controller_spec_rows

FONT = '맑은 고딕'


def rgb(value):
    return RGBColor.from_string(value)


NAVY, NAVY2, NAVY3 = rgb('0B1F3A'), rgb('14304F'), rgb('1E3F66')
INK, MUTE, FAINT = rgb('15233B'), rgb('5A6A82'), rgb('8C9AAE')
LINE, TINT, WHITE = rgb('DCE3EC'), rgb('F2F5F9'), rgb('FFFFFF')
SKY, ICE = rgb('8FB8EC'), rgb('C9DCF5')
ACCENT, GREEN, AMBER, RED = rgb('1F6FD1'), rgb('17824F'), rgb('B26A00'), rgb('C93636')
GOLD, RACK, RACK_IN = rgb('F5B83D'), rgb('1C2633'), rgb('0E141C')
W, H = Inches(13.333), Inches(7.5)
M = Inches(0.6)
TOP = Inches(1.55)          # 본문 시작
BOTTOM = Inches(6.85)       # 본문 끝
BODY_W = W - M * 2
BRAND = Path(settings.BASE_DIR) / 'media' / 'ui' / 'img' / 'brand'
OK_WORDS = ('정상', '양호', '완료', 'ok', 'pass', '이상 없음', '이상없음')
STATUS = {'ok': GREEN, 'warn': AMBER, 'bad': RED}


# ---------------------------------------------------------------- 그리기 도구

def _font(run, size, bold=False, color=INK):
    run.font.size = Pt(size)
    run.font.bold = bold
    run.font.color.rgb = color
    run.font.name = FONT
    rpr = run._r.get_or_add_rPr()
    for tag in ('a:ea', 'a:cs'):
        el = rpr.find(qn(tag))
        if el is None:
            el = rpr.makeelement(qn(tag), {})
            rpr.append(el)
        el.set('typeface', FONT)


def text_w(value, size, bold=False):
    """대략적인 글자 폭(인치). 한글·전각은 1em, 그 외는 0.56em."""
    em = sum(1.0 if ord(ch) >= 0x1100 else 0.6 for ch in str(value))
    return em * size / 72 * (1.06 if bold else 1.0)


def clip_w(value, width_in, size, bold=False):
    """폭에 맞게 자른다. 한 줄 표 칸이 줄바꿈되어 행 높이가 늘어나는 것을 막는다."""
    value = str(value)
    if text_w(value, size, bold) <= width_in:
        return value
    while value and text_w(value + '…', size, bold) > width_in:
        value = value[:-1]
    return value + '…'


def text(slide, x, y, w, h, lines, size=12, color=INK, bold=False, align=PP_ALIGN.LEFT, anchor=MSO_ANCHOR.TOP, spacing=1.15):
    """lines: 문자열 또는 [(글, 크기, 굵게, 색)] 목록. 한 줄이 한 문단이다."""
    box = slide.shapes.add_textbox(int(x), int(y), int(w), int(h))
    frame = box.text_frame
    frame.word_wrap = True
    frame.vertical_anchor = anchor
    frame.margin_left = frame.margin_right = frame.margin_top = frame.margin_bottom = 0
    if isinstance(lines, str):
        lines = [lines]
    for i, line in enumerate(lines):
        para = frame.paragraphs[0] if i == 0 else frame.add_paragraph()
        para.alignment = align
        para.line_spacing = spacing
        content, s, b, c = (line, size, bold, color) if isinstance(line, str) else (list(line) + [size, bold, color][len(line) - 1:])[:4]
        _font(para.add_run(), s, b, c)
        para.runs[0].text = str(content).replace('\r', '')
    return box


def rect(slide, x, y, w, h, fill, line=None, shape=MSO_SHAPE.RECTANGLE, radius=None, alpha=None, line_w=0.75):
    item = slide.shapes.add_shape(shape, int(x), int(y), int(w), int(h))
    style = item._element.find(qn('p:style'))
    if style is not None:  # 기본 테마의 그림자·윤곽선 효과를 없앤다
        item._element.remove(style)
    if fill is None:
        item.fill.background()
    else:
        item.fill.solid()
        item.fill.fore_color.rgb = fill
        if alpha is not None:  # 0~100 불투명도
            clr = item.fill._xPr.find(qn('a:solidFill')).find(qn('a:srgbClr'))
            etree.SubElement(clr, qn('a:alpha')).set('val', str(int(alpha * 1000)))
    if line is None:
        item.line.fill.background()
    else:
        item.line.color.rgb = line
        item.line.width = Pt(line_w)
    if radius is not None and shape == MSO_SHAPE.ROUNDED_RECTANGLE:
        item.adjustments[0] = radius
    return item


def card(slide, x, y, w, h, fill=TINT):
    """모서리 반경을 크기와 상관없이 약 0.12"로 맞춘 둥근 상자."""
    return rect(slide, x, y, w, h, fill, shape=MSO_SHAPE.ROUNDED_RECTANGLE, radius=min(0.5, Inches(0.12) / max(1, min(w, h))))


def picture(slide, source, x, y, max_w, max_h, align='center', stretch=False):
    """비율을 지켜 상자 안에 맞춘다(stretch면 상자를 채운다). source는 경로나 bytes."""
    stream = BytesIO(source) if isinstance(source, bytes) else str(source)
    try:
        pic = slide.shapes.add_picture(stream, int(x), int(y))
    except Exception:  # 손상되었거나 지원하지 않는 이미지는 빼고 계속 만든다
        return None
    if stretch:
        pic.width, pic.height = int(max_w), int(max_h)
        return pic
    ratio = min(max_w / pic.width, max_h / pic.height)
    pic.width, pic.height = int(pic.width * ratio), int(pic.height * ratio)
    pic.left = int(x + (max_w - pic.width) // 2) if align == 'center' else int(x)
    pic.top = int(y + (max_h - pic.height) // 2)
    return pic


def table(slide, x, y, w, rows, widths, size=10.5, row_h=Inches(0.34), styles=None, bold_rows=(), aligns=None, pad=Inches(0.08), wrap=False):
    """rows[0]은 머리글. styles: {(행, 열): 색}. aligns: 열별 PP_ALIGN 또는 None."""
    shape = slide.shapes.add_table(len(rows), len(widths), int(x), int(y), int(w), int(row_h * len(rows)))
    grid = shape.table
    tbl_pr = shape._element.graphic.graphicData.tbl.tblPr
    tbl_pr.set('firstRow', '0')
    tbl_pr.set('bandRow', '0')
    style_id = tbl_pr.find(qn('a:tableStyleId'))
    if style_id is not None:
        style_id.text = '{2D5ABB26-0587-4C30-8999-92F81FD0307C}'  # No Style, No Grid
    total = sum(widths)
    for i, ratio in enumerate(widths):
        grid.columns[i].width = int(w * ratio / total)
    for r, values in enumerate(rows):
        grid.rows[r].height = int(row_h)
        for c, value in enumerate(values):
            cell = grid.cell(r, c)
            cell.fill.solid()
            cell.fill.fore_color.rgb = NAVY if r == 0 else WHITE
            cell.margin_left = cell.margin_right = int(pad)
            cell.margin_top = cell.margin_bottom = Inches(0.03)
            cell.vertical_anchor = MSO_ANCHOR.MIDDLE
            frame = cell.text_frame
            frame.word_wrap = True
            para = frame.paragraphs[0]
            if aligns and aligns[c] is not None:
                para.alignment = aligns[c]
            run = para.add_run()
            bold, font_size = r == 0 or r in bold_rows, size - 0.5 if r == 0 else size
            value = str(value if value not in (None, '') else '—').replace('\r', '').replace('\n', ' ')
            room = (grid.columns[c].width - pad * 2) / 914400 * 0.94
            run.text = value if wrap else clip_w(value, room, font_size, bold)
            color = WHITE if r == 0 else (styles or {}).get((r, c), INK)
            _font(run, font_size, bold, color)
            _cell_border(cell, bottom=r < len(rows) - 1)
    return shape


def _cell_border(cell, bottom=True):
    tc_pr = cell._tc.get_or_add_tcPr()
    for edge in ('a:lnL', 'a:lnR', 'a:lnT', 'a:lnB'):
        on = edge == 'a:lnB' and bottom
        ln = tc_pr.makeelement(qn(edge), {'w': '9525' if on else '0'})
        if on:
            fill = ln.makeelement(qn('a:solidFill'), {})
            fill.append(fill.makeelement(qn('a:srgbClr'), {'val': 'DCE3EC'}))
            ln.append(fill)
        else:
            ln.append(ln.makeelement(qn('a:noFill'), {}))
        tc_pr.append(ln)


def fit_size(content, width_in, height_in, start=14, floor=9):
    """글자 폭으로 줄 수를 세어, 상자에 들어가는 가장 큰 글자 크기를 고른다."""
    paragraphs = str(content or '').replace('\r', '').split('\n') or ['']
    for size in range(int(start), int(floor) - 1, -1):
        lines = sum(max(1, -(-text_w(p, size, True) // (width_in * 0.97))) for p in paragraphs)
        if lines * size * 1.3 / 72 <= height_in:
            return size
    return floor


def clip(value, limit):
    value = str(value if value is not None else '')
    return value if len(value) <= limit else value[:limit - 1] + '…'


def kv_list(slide, x, y, w, rows, label_w=Inches(1.45), size=11, step=Inches(0.36)):
    """라벨-값 목록. 값이 한 줄에 안 들어가면 글자를 줄인다. 다음 y를 돌려준다."""
    val_w = (w - label_w) / 914400
    for k, v in rows:
        v = str(v or '—')
        s = size if text_w(v, size, True) <= val_w else max(8.5, size - 2)
        text(slide, x, y, label_w, step, k, size - 1, MUTE)
        text(slide, x + label_w, y, w - label_w, step, clip_w(v, val_w, s, True), s, INK, True)
        y += step
    return y


def chip(slide, x, y, label, fill, color=WHITE, size=9):
    w = Inches(0.24) + Inches(sum(1.0 if ord(ch) > 0x2000 else 0.6 for ch in str(label)) * size / 72)
    rect(slide, x, y, w, Inches(0.26), fill, shape=MSO_SHAPE.ROUNDED_RECTANGLE, radius=0.5)
    text(slide, x, y, w, Inches(0.26), label, size, color, True, align=PP_ALIGN.CENTER, anchor=MSO_ANCHOR.MIDDLE)
    return w


def stat(slide, x, y, w, label, value, unit='', dark=False, h=Inches(1.1)):
    card(slide, x, y, w, h, NAVY2 if dark else TINT)
    text(slide, x + Inches(0.2), y + Inches(0.14), w - Inches(0.3), Inches(0.3), label, 10.5, SKY if dark else MUTE)
    value = '—' if value in (None, '', 0) else (f'{value:,}' if isinstance(value, int) else str(value))
    size = 26 if len(value) <= 7 else 20 if len(value) <= 10 else 15
    text(slide, x + Inches(0.2), y + Inches(0.4), w - Inches(0.3), Inches(0.5), value, size, WHITE if dark else INK, True)
    if unit:
        text(slide, x + Inches(0.2), y + h - Inches(0.32), w - Inches(0.3), Inches(0.25), unit, 9.5, ICE if dark else FAINT)


def bar(slide, x, y, w, percent, h=Inches(0.12)):
    rect(slide, x, y, w, h, LINE, shape=MSO_SHAPE.ROUNDED_RECTANGLE, radius=0.5)
    if percent not in (None, ''):
        p = max(0.0, min(100.0, float(percent)))
        color = RED if p >= 90 else AMBER if p >= 80 else ACCENT
        if p > 0:
            rect(slide, x, y, max(int(h), int(w * p / 100)), h, color, shape=MSO_SHAPE.ROUNDED_RECTANGLE, radius=0.5)


# ---------------------------------------------------------------- 데이터 정리

def dot(value):
    return value.strftime('%Y.%m.%d') if value else ''


def ip(value):
    return str(value).split(':')[-1].strip() if value else ''


def image_path(field):
    try:
        return Path(field.path) if field and Path(field.path).exists() else None
    except (ValueError, NotImplementedError):
        return None


def _switch_info(switch, kind):
    members = []
    for n in ('1', '2'):
        model = getattr(switch, f'switch_model_{n}')
        name = getattr(switch, f'switch_name_{n}')
        if model or name:
            members.append({
                'name': name or f'Switch #{n}', 'model': model.model_name if model else '',
                'serial': getattr(switch, f'serial_number_{n}') or '', 'ip': getattr(switch, f'ip_address_{n}') or '',
                'version': getattr(switch, f'switch_version_{n}') or '',
                'image': image_path(model.front_image) if model else None,
            })
    return {'kind': kind, 'obj': switch, 'members': members, 'rcf': switch.rcf_file_name,
            'config': switch.get_configuration_type_display() if switch.configuration_type else ''}


def collect(installbases):
    """클러스터 이름으로 묶고, 장비 상세 화면과 같은 값을 모은다."""
    from .models import ExpansionHistory, FabricPoolSwitchConnection, Issue, StorageNetworkConnection, StorageSwitchConnection
    from .views import cluster_summary, detail_active_iq, installed_disk_model_totals

    clusters = OrderedDict()
    for ib in installbases:
        clusters.setdefault(ib.cluster_name or f'#{ib.pk}', []).append(ib)
    result = []
    for name, sets in clusters.items():
        sets.sort(key=lambda ib: (ib.node_number_1 if ib.node_number_1 is not None else 999, ib.pk))
        first = sets[0]
        ids = [ib.pk for ib in sets]
        nodes = []
        for i, ib in enumerate(sets, 1):
            for n in (1, 2):
                node_name, serial = getattr(ib, f'node_name_{n}'), getattr(ib, f'serial_number_{n}')
                if node_name or serial:
                    nodes.append({'ha': f'HA {i}', 'no': getattr(ib, f'node_number_{n}'), 'name': node_name or '', 'serial': (serial or '').strip(),
                                  'mgmt': ip(getattr(ib, f'node{n}_mgmt_ip')), 'bmc': ip(getattr(ib, f'node{n}_bmc_ip')),
                                  'set': ib.pk, 'index': n})
        switches, seen = [], set()
        for ib in sets:
            for kind, sw, on in (('Cluster', ib.cluster_switch, ib.is_switch_connected), ('FabricPool', ib.fabric_pool_switch, ib.is_fabric_pool_connected),
                                 ('Storage', ib.storage_switch, ib.is_storage_switch_connected)):
                if on and sw and sw.pk not in seen:
                    seen.add(sw.pk)
                    switches.append(_switch_info(sw, kind))
        node_label = {(n['set'], n['index']): n['name'] or n['serial'] for n in nodes}
        links = []
        for model, kind in ((StorageSwitchConnection, 'Cluster'), (FabricPoolSwitchConnection, 'FabricPool')):
            for row in model.objects.filter(install_base_id__in=ids).select_related('switch').order_by('install_base_id', 'node_index', 'controller_port'):
                sw_name = getattr(row.switch, f'switch_name_{row.switch_member}') or f'Switch #{row.switch_member}'
                links.append([kind, node_label.get((row.install_base_id, row.node_index), f'Node {row.node_index}'), row.controller_port, sw_name, f'{row.switch_port}'])
        for row in StorageNetworkConnection.objects.filter(install_base_id__in=ids).select_related('switch'):
            sw_name = getattr(row.switch, f'switch_name_{row.switch_member}') or f'Switch #{row.switch_member}'
            device = f'Shelf {row.shelf_id}' if row.shelf_id else node_label.get((row.install_base_id, row.node_index), f'Node {row.node_index}')
            links.append(['Storage', device, row.port, sw_name, f'{row.switch_port}'])
        shelves = []
        for i, ib in enumerate(sets, 1):
            internal = ', '.join(f'{d.part.part_number} × {d.quantity}' for d in ib.internal_disks.all())
            if internal:
                shelves.append([f'HA {i}', '내장', ib.product.model_name, internal])
            for shelf in sorted(ib.shelves.all(), key=lambda s: s.shelf_id):
                disks = ', '.join(f'{d.part.part_number} × {d.quantity}' for d in shelf.disks.all())
                shelves.append([f'HA {i}', shelf.shelf_id, shelf.product.model_name, disks or '—'])
        facts, checks = cluster_summary(sets)
        aiq = None
        if any(ib.active_iq_enabled for ib in sets):
            try:
                aiq = detail_active_iq(first, sets)
            except Exception:  # Active IQ 값이 이상해도 보고서 자체는 만든다
                aiq = None
        issues = list(Issue.objects.filter(Q(target_cluster_id__in=ids) | Q(target_node_id__in=ids), deleted_at__isnull=True)
                      .distinct().order_by('-issue_date', '-pk')[:7])
        issue_total = Issue.objects.filter(Q(target_cluster_id__in=ids) | Q(target_node_id__in=ids), deleted_at__isnull=True).distinct().count()
        expansions = list(ExpansionHistory.objects.filter(install_base_id__in=ids).order_by('-expansion_date'))
        racks = OrderedDict()
        for ib in sets:
            for placement in ib.rack_placements.all():
                racks.setdefault(placement.rack_id, placement.rack)
        disk_totals = installed_disk_model_totals(sets)
        engineers = list(dict.fromkeys(f'{u.last_name}{u.first_name}' or u.username for ib in sets for u in ib.assigned_engineers.all()))
        result.append({
            'name': name, 'sets': sets, 'ids': ids, 'first': first, 'customer': first.customer, 'product': first.product,
            'model': ' / '.join(dict.fromkeys(ib.product.model_name for ib in sets)),
            'node_count': len(nodes), 'nodes': nodes,
            'ontap': ' / '.join(dict.fromkeys(ib.ontap_version for ib in sets if ib.ontap_version)),
            'location': ' / '.join(dict.fromkeys(filter(None, (ib.idc_location.name if ib.idc_location else ib.location for ib in sets)))),
            'install': min((ib.install_date for ib in sets if ib.install_date), default=None),
            'contract_end': min((ib.contract_end_date for ib in sets if ib.contract_end_date), default=None),
            'maint_start': min((ib.maintenance_start for ib in sets if ib.maintenance_start), default=None),
            'maint_end': min((ib.maintenance_end for ib in sets if ib.maintenance_end), default=None),
            'disk_totals': disk_totals, 'disk_total': sum(d['quantity'] for d in disk_totals),
            'switches': switches, 'links': links, 'shelves': shelves, 'checks': checks, 'aiq': aiq,
            'issues': issues, 'issue_total': issue_total, 'expansions': expansions,
            'racks': list(racks.values()), 'engineers': engineers,
            'switchless': not switches and len(sets) == 1 and first.product.controller_node_count == 2,
            'image': image_path(first.product.image),
        })
    return result


def rack_items(rack, cluster):
    """Rack의 배치를 그림용 값으로 바꾼다. mine: 이 클러스터의 장비인지. 위쪽 U부터."""
    from .models import RackPlacement
    switch_ids = {s['obj'].pk for s in cluster['switches']}
    items = []
    placements = RackPlacement.objects.filter(rack=rack).select_related(
        'asset__product', 'shelf__product', 'shelf__install_base', 'switch__switch_model_1', 'switch__switch_model_2')
    for p in placements:
        images, mine, owner = [], False, ''
        if p.asset_id:
            kind, model = 'Controller', p.asset.product.model_name
            label = ' / '.join(filter(None, [p.asset.node_name_1, p.asset.node_name_2])) or p.asset.serial_number_1
            images, mine, owner = [image_path(p.asset.product.image)], p.asset_id in cluster['ids'], p.asset.cluster_name
        elif p.shelf_id:
            kind, model = 'Shelf', p.shelf.product.model_name
            label = f'Shelf {p.shelf.shelf_id}'
            images, mine, owner = [image_path(p.shelf.product.image)], p.shelf.install_base_id in cluster['ids'], p.shelf.install_base.cluster_name
        elif p.switch_id:
            sw = p.switch
            sides = ('1', '2') if p.switch_member in ('pair', 'legacy') else (p.switch_member,)
            models = [getattr(sw, f'switch_model_{side}') for side in sides]
            kind = 'Switch'
            model = ' / '.join(dict.fromkeys(m.model_name for m in models if m)) or 'Switch'
            label = ' / '.join(filter(None, (getattr(sw, f'switch_name_{side}') for side in sides)))
            # 트윈레일 세트는 1U에 두 대가 나란히, 그 외는 한 장
            shown = models if p.switch_member == 'pair' else models[:1]
            images, mine = [image_path(m.front_image) if m else None for m in shown], sw.pk in switch_ids
            owner = cluster['name'] if mine else ''
        else:
            kind, model, label = 'Blank', '', p.blank_note or 'Blank'
        items.append({'start': p.start_u, 'height': p.height_u, 'kind': kind, 'model': model, 'label': label or '',
                      'images': images, 'mine': mine, 'owner': owner or ''})
    return sorted(items, key=lambda i: -i['start'])


def check_rows(raw):
    """'항목 | 결과 | 비고' 또는 '항목: 결과' 줄을 표 행으로 바꾼다."""
    rows = []
    for line in str(raw or '').splitlines():
        if not line.strip():
            continue
        parts = [p.strip() for p in line.split('|')] if '|' in line else [p.strip() for p in line.split(':', 1)]
        rows.append((parts + ['', '', ''])[:3])
    return rows


def pages(rows, per):
    return [rows[i:i + per] for i in range(0, len(rows), per)] or [[]]


def page_note(i, chunks):
    return f'{i + 1} / {len(chunks)}' if len(chunks) > 1 else None


# ---------------------------------------------------------------- 슬라이드

class Deck:
    def __init__(self, info):
        self.info = info
        self.prs = Presentation()
        self.prs.slide_width, self.prs.slide_height = W, H
        self.blank = self.prs.slide_layouts[6]
        self.page = 0

    def slide(self, section=None, title=None, sub=None, dark=False):
        slide = self.prs.slides.add_slide(self.blank)
        self.page += 1
        rect(slide, 0, 0, W, H, NAVY if dark else WHITE)
        if section is None:
            return slide
        num, _, label = section.partition('  ')
        w = chip(slide, M, Inches(0.42), num, NAVY, size=9.5)
        text(slide, M + w + Inches(0.12), Inches(0.42), Inches(9), Inches(0.26), label, 10.5, MUTE, True, anchor=MSO_ANCHOR.MIDDLE)
        text(slide, M, Inches(0.78), Inches(8.6), Inches(0.55), title, 24, INK, True)
        if sub:
            text(slide, W - M - Inches(3.6), Inches(0.92), Inches(3.6), Inches(0.35), sub, 11, MUTE, align=PP_ALIGN.RIGHT)
        text(slide, M, Inches(7.05), Inches(9), Inches(0.25), f"{self.info['customer']}  ·  {self.info['title']}", 8.5, FAINT)
        text(slide, W - M - Inches(1), Inches(7.05), Inches(1), Inches(0.25), f'{self.page:02d}', 8.5, FAINT, True, align=PP_ALIGN.RIGHT)
        return slide

    # -- 표지·개요 -------------------------------------------------------

    def cover(self, clusters):
        info = self.info
        s = self.slide(dark=True)
        text(s, Inches(0.8), Inches(0.75), Inches(7), Inches(0.3), 'NetApp 스토리지  ·  구축 완료 보고서', 11, SKY, True)
        text(s, Inches(0.8), Inches(1.3), Inches(7.1), Inches(2.3), info['title'], fit_size(info['title'], 7.1, 2.3, 36, 24), WHITE, True, spacing=1.1)
        text(s, Inches(0.8), Inches(3.75), Inches(7.1), Inches(0.9), [info['customer'], (info['project'], 14, False, ICE)], 20, WHITE, True)
        meta = [m for m in (('작성일', info['date']), ('작성', info['author']), ('구축 기간', info['period'])) if m[1]]
        for i, (k, v) in enumerate(meta):
            y = Inches(5.25 + i * 0.4)
            text(s, Inches(0.8), y, Inches(1.2), Inches(0.3), k, 11, SKY)
            text(s, Inches(2.0), y, Inches(5.8), Inches(0.3), v, 12, WHITE, True)
        cx, cw = Inches(8.45), Inches(4.3)
        card(s, cx, Inches(0.75), cw, Inches(5.0), WHITE)
        logo = image_path(clusters[0]['customer'].logo) if clusters else None
        if logo:
            picture(s, logo, cx + Inches(0.35), Inches(1.0), Inches(2.2), Inches(0.7), align='left')
        image = next((c['image'] for c in clusters if c['image']), None)
        if image:
            picture(s, image, cx + Inches(0.3), Inches(1.95), cw - Inches(0.6), Inches(2.3))
        models = ', '.join(dict.fromkeys(c['model'] for c in clusters))
        text(s, cx + Inches(0.35), Inches(4.45), cw - Inches(0.7), Inches(0.4), models, fit_size(models, 3.6, 0.4, 16, 10), INK, True)
        text(s, cx + Inches(0.35), Inches(4.9), cw - Inches(0.7), Inches(0.6),
             f"클러스터 {len(clusters)}개 · HA {sum(len(c['sets']) for c in clusters)}쌍 · 노드 {sum(c['node_count'] for c in clusters)}개", 11, MUTE)
        if (BRAND / 'etech-w.png').exists():
            picture(s, BRAND / 'etech-w.png', Inches(8.45), Inches(6.35), Inches(0.5), Inches(0.5), align='left')
            text(s, Inches(9.05), Inches(6.35), Inches(1.8), Inches(0.5), info['vendor'], 12, WHITE, True, anchor=MSO_ANCHOR.MIDDLE)
        if (BRAND / 'netapp-w.png').exists():
            picture(s, BRAND / 'netapp-w.png', Inches(11.45), Inches(6.3), Inches(1.3), Inches(0.6), align='left')

    def overview(self, clusters):
        info = self.info
        s = self.slide('01  구축 개요', '구축 개요')
        sites = ', '.join(dict.fromkeys(c['location'] for c in clusters if c['location'])) or '—'
        rows = [('고객사', info['customer']), ('프로젝트', info['project']), ('구축 기간', info['period']), ('설치 장소', sites),
                ('수행사', info['vendor']), ('작성자', info['author']), ('고객 담당자', info['customer_contact'])]
        card(s, M, TOP, Inches(5.4), Inches(3.3))
        kv_list(s, M + Inches(0.3), TOP + Inches(0.25), Inches(4.9), rows, Inches(1.35), 11.5, Inches(0.4))
        kpis = [('클러스터', len(clusters), '개'), ('HA 페어', sum(len(c['sets']) for c in clusters), 'Set'),
                ('컨트롤러 노드', sum(c['node_count'] for c in clusters), '개'), ('디스크', sum(c['disk_total'] for c in clusters), 'EA'),
                ('스위치', sum(len(c['switches']) for c in clusters), '세트'), ('Rack', len({r.pk for c in clusters for r in c['racks']}), '개')]
        x0, gap = M + Inches(5.7), Inches(0.2)
        tw = (W - M - x0 - gap * 2) / 3
        for i, (k, v, unit) in enumerate(kpis):
            stat(s, x0 + (tw + gap) * (i % 3), TOP + (Inches(1.1) + gap) * (i // 3), tw, k, v, unit, dark=i == 0)
        summary = info['summary'] or '작업 개요가 입력되지 않았습니다.'
        y = TOP + Inches(3.55)
        card(s, M, y, BODY_W, BOTTOM - y)
        text(s, M + Inches(0.3), y + Inches(0.22), Inches(3), Inches(0.3), '작업 개요', 12, INK, True)
        box_h = (BOTTOM - y - Inches(0.75)) / 914400
        text(s, M + Inches(0.3), y + Inches(0.6), BODY_W - Inches(0.6), Inches(box_h), summary.split('\n'),
             fit_size(summary, 11.5, box_h, 13, 9), INK if info['summary'] else FAINT)

    def summary_table(self, clusters):
        head = ['클러스터', '모델', 'HA / 노드', 'ONTAP', '설치 장소', '설치일', '유지보수 종료', '디스크']
        chunks = pages(clusters, 12)
        for i, part in enumerate(chunks):
            s = self.slide('02  장비 구성', '장비 구성 요약', page_note(i, chunks))
            rows = [head] + [[c['name'], c['model'], f"{len(c['sets'])} / {c['node_count']}", c['ontap'], c['location'],
                              dot(c['install']), dot(c['maint_end']), f"{c['disk_total']:,}" if c['disk_total'] else '—'] for c in part]
            table(s, M, TOP, BODY_W, rows, [2.3, 1.5, 0.85, 1.15, 2.3, 1.0, 1.1, 0.7], 10.5, Inches(0.4),
                  aligns=[None, None, PP_ALIGN.CENTER, None, None, PP_ALIGN.CENTER, PP_ALIGN.CENTER, PP_ALIGN.RIGHT])

    # -- 클러스터 ---------------------------------------------------------

    def cluster(self, c, no):
        sec = f'03  {c["name"]}'
        self.divider(c, no)
        self.hardware(c, sec)
        self.nodes(c, sec)
        if c['switches'] or c['links']:
            self.switches(c, sec)
        if c['shelves'] or c['disk_totals']:
            self.disks(c, sec)
        for rack in c['racks']:
            self.rack(c, rack, sec)
        if c['aiq']:
            self.capacity(c, sec)
            self.ports(c, sec)
        self.history(c, sec)

    def divider(self, c, no):
        s = self.slide(dark=True)
        first = c['first']
        text(s, Inches(0.8), Inches(0.8), Inches(7), Inches(0.3), f'클러스터 {no:02d}', 12, SKY, True)
        size = next((n for n in range(40, 21, -2) if text_w(c['name'], n, True) <= 7.2), 22) if ' ' not in c['name'] else fit_size(c['name'], 7.4, 1.5, 40, 22)
        text(s, Inches(0.8), Inches(1.25), Inches(7.4), Inches(1.5), c['name'], size, WHITE, True, anchor=MSO_ANCHOR.BOTTOM)
        text(s, Inches(0.8), Inches(2.85), Inches(7.4), Inches(0.9),
             [f"{c['customer'].name}  ·  {c['model']}", (' · '.join(filter(None, [first.service_name, first.project])), 12, False, ICE)], 15, WHITE, True)
        aiq = c['aiq'] or {}
        used = aiq.get('used_percent')
        kpis = [('노드', c['node_count'], '개'), ('HA 페어', len(c['sets']), 'Set'), ('디스크', c['disk_total'] or aiq.get('disks'), 'EA'),
                ('할당 용량', aiq.get('allocated') or '', f'사용률 {used}%' if used is not None else 'Active IQ')]
        for i, (k, v, unit) in enumerate(kpis):
            stat(s, Inches(0.8) + Inches(1.85) * i, Inches(4.2), Inches(1.7), k, v, unit, dark=True, h=Inches(1.25))
        text(s, Inches(0.8), Inches(5.85), Inches(7.4), Inches(0.6),
             f"ONTAP {c['ontap'] or '—'}   ·   설치 {dot(c['install']) or '—'}   ·   {c['location'] or '설치 장소 미입력'}", 11, ICE)
        card(s, Inches(8.6), Inches(0.8), Inches(4.15), Inches(5.6), WHITE)
        if c['image']:
            picture(s, c['image'], Inches(8.9), Inches(1.3), Inches(3.55), Inches(3.4))
        text(s, Inches(8.9), Inches(4.95), Inches(3.55), Inches(0.4), c['model'], 18, INK, True, align=PP_ALIGN.CENTER)
        p = c['product']
        text(s, Inches(8.9), Inches(5.4), Inches(3.55), Inches(0.6),
             ' · '.join(filter(None, [p.lineup, f'{p.unit_height}U', p.get_controller_node_count_display()])), 11, MUTE, align=PP_ALIGN.CENTER)

    def hardware(self, c, sec):
        s = self.slide(sec, '하드웨어 사양 및 운영 정보')
        first = c['first']
        lw = Inches(5.55)
        card(s, M, TOP, lw, Inches(1.85), TINT)
        if c['image']:
            picture(s, c['image'], M + Inches(0.3), TOP + Inches(0.15), lw - Inches(0.6), Inches(1.55))
        products = list({ib.product.pk: ib.product for ib in c['sets']}.values())[:3]
        specs = [controller_spec_rows(p) for p in products]
        known = any(k for _, k in specs)
        labels = list(dict.fromkeys(label for rows, _ in specs for label, _ in rows))
        values = [dict(rows) for rows, _ in specs]
        text(s, M, TOP + Inches(2.05), lw, Inches(0.3), f"{' / '.join(p.model_name for p in products)} 모델 사양", 12.5, INK, True)
        table(s, M, TOP + Inches(2.42), lw, [['항목'] + [p.model_name for p in products]] + [[label] + [v.get(label, '—') for v in values] for label in labels],
              [1.5] + [2.6 / len(products)] * len(products), 10, min(Inches(0.28), int((BOTTOM - TOP - Inches(2.75)) / (len(labels) + 1))))
        note = '참고 사양: NetApp 공식 사양(Hardware Universe·제품 문서), HA 페어 기준' if known else '참고 사양 미등록 · 모델 규칙 값만 표시'
        text(s, M, BOTTOM - Inches(0.18), lw, Inches(0.2), note, 8.5, FAINT)
        x = M + lw + Inches(0.4)
        rw = W - M - x
        maint = f"{dot(c['maint_start'])} ~ {dot(c['maint_end'])}" if c['maint_start'] or c['maint_end'] else ''
        rows = [('ONTAP', c['ontap']), ('라이선스', first.get_license_type_display()), ('서비스 레벨', first.get_service_level_display()),
                ('정기 점검', first.get_periodic_inspection_display()), ('서비스명', first.service_name), ('프로젝트', first.project),
                ('설치일', dot(c['install'])), ('백계약 종료', dot(c['contract_end'])), ('유지보수', maint),
                ('설치 국가', first.get_country_display()), ('설치 장소', c['location']),
                ('상면 번호', ' / '.join(dict.fromkeys(filter(None, (ib.rack_space for ib in c['sets']))))),
                ('담당 엔지니어', ', '.join(c['engineers']))]
        card(s, x, TOP, rw, BOTTOM - TOP)
        text(s, x + Inches(0.3), TOP + Inches(0.2), Inches(4), Inches(0.3), '운영 정보', 12.5, INK, True)
        kv_list(s, x + Inches(0.3), TOP + Inches(0.62), rw - Inches(0.6), rows, Inches(1.5), 11, Inches(0.355))
        extra = [(k, v) for k, v in (('컨트롤러 슬롯', first.controller_slots), ('라이선스 정보', first.license_info)) if (v or '').strip()]
        if extra:
            self.notes_slide(sec, '컨트롤러 슬롯 및 라이선스', extra)

    def notes_slide(self, sec, title, blocks):
        s = self.slide(sec, title)
        col_w = (BODY_W - Inches(0.4) * (len(blocks) - 1)) / len(blocks)
        for i, (label, body) in enumerate(blocks):
            x = M + (col_w + Inches(0.4)) * i
            body = body.replace('\r\n', '\n').strip()
            inner_w = (col_w - Inches(0.6)) / 914400
            full_h = (BOTTOM - TOP - Inches(0.85)) / 914400
            size = fit_size(body, inner_w, full_h, 12, 8)
            lines = sum(max(1, -(-text_w(p, size) // (inner_w * 0.97))) for p in body.split('\n'))
            h = min(full_h, max(1.2, lines * size * 1.3 / 72 + 0.2))
            card(s, x, TOP, col_w, Inches(h + 0.85))
            text(s, x + Inches(0.3), TOP + Inches(0.22), col_w - Inches(0.6), Inches(0.3), label, 12.5, INK, True)
            text(s, x + Inches(0.3), TOP + Inches(0.65), col_w - Inches(0.6), Inches(h), body.split('\n'), size)

    def nodes(self, c, sec):
        first = c['first']
        node_rows = [[n['ha'], n['no'] if n['no'] is not None else '', n['name'], n['serial'], n['mgmt'], n['bmc']] for n in c['nodes']]
        chunks = pages(node_rows, 12)
        topo = ('Switchless (노드 간 직결)' if c['switchless'] else
                ' / '.join(f"{sw['kind']} · {', '.join(dict.fromkeys(m['model'] for m in sw['members'] if m['model'])) or 'Switch'}" for sw in c['switches']) or '미등록')
        other = '\n'.join(filter(None, [(ib.other_ips or '').strip() for ib in c['sets']] + [(ib.ip_lists or '').strip() for ib in c['sets']]))
        for i, part in enumerate(chunks):
            s = self.slide(sec, '노드 및 관리 네트워크', page_note(i, chunks))
            tw = Inches(7.9)
            table(s, M, TOP, tw, [['HA', 'No.', '노드 이름', '시리얼', '관리 IP', 'BMC IP']] + (part or [['—', '', '등록된 노드 없음', '', '', '']]),
                  [0.5, 0.42, 2.3, 1.3, 1.45, 1.45], 10 if max((len(r[2]) for r in part), default=0) <= 24 else 9, Inches(0.38),
                  aligns=[PP_ALIGN.CENTER, PP_ALIGN.CENTER, None, None, None, None], pad=Inches(0.06))
            x = M + tw + Inches(0.4)
            rw = W - M - x
            card(s, x, TOP, rw, Inches(1.3), NAVY)
            text(s, x + Inches(0.3), TOP + Inches(0.2), rw, Inches(0.3), 'Cluster Management IP', 10.5, SKY)
            text(s, x + Inches(0.3), TOP + Inches(0.5), rw - Inches(0.5), Inches(0.5), ip(first.cluster_mgmt_ip) or '—', 22, WHITE, True)
            y = TOP + Inches(1.5)
            card(s, x, y, rw, BOTTOM - y)
            y2 = kv_list(s, x + Inches(0.3), y + Inches(0.22), rw - Inches(0.6),
                         [('구성', topo), ('노드 수', f"{c['node_count']}개 (HA {len(c['sets'])}쌍)")], Inches(0.8), 10.5, Inches(0.34))
            text(s, x + Inches(0.3), y2 + Inches(0.1), rw, Inches(0.3), '그 외 IP', 10.5, MUTE)
            h = (BOTTOM - y2 - Inches(0.6)) / 914400
            text(s, x + Inches(0.3), y2 + Inches(0.42), rw - Inches(0.6), Inches(h), (other or '등록된 IP가 없습니다.').split('\n'),
                 fit_size(other, (rw - Inches(0.6)) / 914400, h, 10, 7) if other else 10.5, INK if other else FAINT)

    def switches(self, c, sec):
        # 스위치 카드는 한 장에 두 세트까지. Cluster·FabricPool·Storage가 다 있으면 두 장으로 나눈다
        chunks = [c['switches'][i:i + 2] for i in range(0, len(c['switches']), 2)] or [[]]
        for k, sws in enumerate(chunks):
            s = self.slide(sec, '스위치 및 포트 연결' + (f' ({k + 1}/{len(chunks)})' if len(chunks) > 1 else ''))
            y = TOP
            h = Inches(1.45) if len(sws) > 1 else Inches(1.75)
            for sw in sws:
                card(s, M, y, BODY_W, h)
                w = chip(s, M + Inches(0.25), y + Inches(0.2), f"{sw['kind']} Switch", NAVY)
                sub = ' · '.join(filter(None, [sw['config'], f"RCF {sw['rcf']}" if sw['rcf'] else '']))
                text(s, M + Inches(0.4) + w, y + Inches(0.2), Inches(8), Inches(0.26), sub, 10, MUTE, anchor=MSO_ANCHOR.MIDDLE)
                col_w = (BODY_W - Inches(0.5)) / 2
                for j, m in enumerate(sw['members'][:2]):
                    x = M + Inches(0.25) + col_w * j
                    tx = x
                    if m['image'] and picture(s, m['image'], x, y + Inches(0.6), Inches(2.3), h - Inches(0.8)):
                        tx = x + Inches(2.5)
                    text(s, tx, y + Inches(0.58), col_w - (tx - x) - Inches(0.2), h - Inches(0.7),
                         [(m['name'], 12, True, INK), (m['model'] + (f"  ·  {m['version']}" if m['version'] else ''), 10, False, MUTE),
                          (f"S/N {m['serial'] or '—'}   ·   IP {m['ip'] or '—'}", 10, False, INK)], 10, spacing=1.25)
                y += h + Inches(0.25)
        if not c['links']:
            text(s, M, y, BODY_W, Inches(0.3), '입력된 포트 연결 정보가 없습니다.', 11, FAINT)
            return
        links = c['links']
        while links:
            # 남은 연결은 '(계속)' 슬라이드로 넘긴다. 스토리지 스위치 연결이 뒤에 붙어 잘리지 않도록
            fit = max(1, int((BOTTOM - y - Inches(0.25)) / Inches(0.3)) - 1)
            rows, links = links[:fit * 2], links[fit * 2:]
            cols = [rows[:fit], rows[fit:]] if len(rows) > fit else [rows[:(len(rows) + 1) // 2], rows[(len(rows) + 1) // 2:]] if len(rows) > 6 else [rows]
            cols = [col for col in cols if col]
            cw = (BODY_W - Inches(0.3) * (len(cols) - 1)) / len(cols)
            for j, part in enumerate(cols):
                table(s, M + (cw + Inches(0.3)) * j, y, cw, [['구분', '장비', '장비 포트', '스위치', '포트']] + [[clip(x, 24) for x in r] for r in part],
                      [0.85, 1.9, 0.9, 1.75, 0.5], 9, Inches(0.3), aligns=[None, None, None, None, PP_ALIGN.CENTER], pad=Inches(0.05))
            if links:
                s, y = self.slide(sec, '스위치 포트 연결 (계속)'), TOP

    def disks(self, c, sec):
        s = self.slide(sec, '디스크 및 Shelf 구성')
        lw = Inches(5.6)
        text(s, M, TOP, lw, Inches(0.3), f"디스크 모델별 수량  ·  총 {c['disk_total']:,} EA" if c['disk_total'] else '디스크 모델별 수량', 12.5, INK, True)
        rows = [[d['part_number'], d['part_type'], clip(d['description'], 30), f"{d['quantity']:,}"] for d in c['disk_totals'][:10]]
        table(s, M, TOP + Inches(0.4), lw, [['파트 넘버', '타입', '설명', '수량']] + (rows or [['—', '', '입력된 디스크 없음', '']]),
              [1.3, 0.8, 2.4, 0.6], 10, Inches(0.33), aligns=[None, None, None, PP_ALIGN.RIGHT])
        aiq_sets = (c['aiq'] or {}).get('sets', {})
        merged = OrderedDict()
        for sid in c['ids']:
            for d in aiq_sets.get(sid, {}).get('drives', []):
                key = (d['model'], d['type'], d['fw'])
                merged[key] = merged.get(key, 0) + int(d['count'] or 0)
        drives = [{'model': m, 'type': t, 'fw': f, 'count': f'{n:,}'} for (m, t, f), n in merged.items()]
        if drives:
            y = TOP + Inches(0.4) + Inches(0.33) * (max(1, len(rows)) + 1) + Inches(0.35)
            fit = int((BOTTOM - y - Inches(0.4)) / Inches(0.3)) - 1
            if fit >= 1:
                text(s, M, y, lw, Inches(0.3), 'Active IQ 드라이브 (모델 · 펌웨어)', 12.5, INK, True)
                table(s, M, y + Inches(0.38), lw, [['모델', '타입', '펌웨어', '수량']] + [[d['model'], d['type'], d['fw'], d['count']] for d in drives[:fit]],
                      [2.0, 1.0, 1.1, 0.6], 9.5, Inches(0.3), aligns=[None, None, None, PP_ALIGN.RIGHT])
        x = M + lw + Inches(0.4)
        rw = W - M - x
        per = 13
        text(s, x, TOP, rw, Inches(0.3), f"Shelf 구성  ·  {sum(1 for r in c['shelves'] if r[1] != '내장')}대", 12.5, INK, True)
        shelves = c['shelves'][:per]
        table(s, x, TOP + Inches(0.4), rw, [['HA', 'ID', '모델', '장착 디스크']] + ([[r[0], r[1], r[2], clip(r[3], 40)] for r in shelves] or [['—', '', 'Shelf 없음', '']]),
              [0.6, 0.55, 1.1, 2.9], 10, Inches(0.33), aligns=[PP_ALIGN.CENTER, PP_ALIGN.CENTER, None, None])
        if len(c['shelves']) > per:
            text(s, x, BOTTOM - Inches(0.2), rw, Inches(0.2), f"외 {len(c['shelves']) - per}개 Shelf는 장비 상세 화면 참고", 8.5, FAINT)

    def rack(self, c, rack, sec):
        items = rack_items(rack, c)
        where = ' · '.join(filter(None, [rack.idc_location.name if rack.idc_location else rack.location, rack.floor, rack.space_number]))
        s = self.slide(sec, f'Rack 실장도  ·  {rack.name}', clip(where, 40))
        total = max(1, rack.total_u)
        # 랙 그림: 실제 19" 비율보다 넓게 그려 장비 사진이 보이게 한다
        fx, fy, fh, fw = M + Inches(0.45), TOP, BOTTOM - TOP, Inches(3.6)
        rect(s, fx - Inches(0.08), fy - Inches(0.08), fw + Inches(0.16), fh + Inches(0.16), RACK, shape=MSO_SHAPE.ROUNDED_RECTANGLE, radius=0.02)
        rect(s, fx, fy, fw, fh, RACK_IN)
        uh = fh / total
        for u in range(1, total + 1):
            if u == 1 or u == total or u % 5 == 0:
                text(s, M - Inches(0.05), fy + fh - uh * u, Inches(0.38), uh, f'{u}', 7, MUTE, align=PP_ALIGN.RIGHT, anchor=MSO_ANCHOR.MIDDLE)
        pad = Emu(6000)
        for it in items:
            y = fy + fh - uh * (it['start'] + it['height'] - 1)
            h = uh * it['height']
            ix, iw = fx + Inches(0.04), fw - Inches(0.08)
            drawn = bool(it['images']) and all(it['images'])
            if drawn:
                part_w = iw / len(it['images'])
                for k, p in enumerate(it['images']):
                    if picture(s, p, ix + part_w * k, y + pad, part_w - pad, h - pad * 2, stretch=True) is None:
                        drawn = False
            if not drawn:
                fill = rgb('3A4A5E') if it['kind'] == 'Blank' else rgb('2B5C94') if it['mine'] else rgb('556273')
                rect(s, ix, y + pad, iw, h - pad * 2, fill)
                if h >= Inches(0.1):
                    text(s, ix + Inches(0.08), y, iw - Inches(0.16), h, clip(f"{it['model']} {it['label']}".strip(), 44),
                         min(8, max(5.5, h / 12700 * 0.55)), WHITE, True, anchor=MSO_ANCHOR.MIDDLE)
            if not it['mine'] and it['kind'] != 'Blank':
                rect(s, ix, y + pad, iw, h - pad * 2, RACK_IN, alpha=55)
            if it['mine']:
                rect(s, ix - Emu(9000), y, iw + Emu(18000), h, None, GOLD, line_w=1.75)
        x = fx + fw + Inches(0.55)
        rw = W - M - x
        mine = sum(1 for i in items if i['mine'])
        info = [('Rack 높이', f'{rack.total_u}U'), ('크기 (mm)', f'{rack.width_mm} × {rack.depth_mm}'), ('배치 장비', f'{len(items)}개'), ('이 클러스터', f'{mine}개')]
        tw = (rw - Inches(0.2) * 3) / 4
        for i, (k, v) in enumerate(info):
            tx = x + (tw + Inches(0.2)) * i
            card(s, tx, TOP, tw, Inches(0.75), NAVY if i == 3 else TINT)
            text(s, tx + Inches(0.15), TOP + Inches(0.1), tw, Inches(0.25), k, 9.5, SKY if i == 3 else MUTE)
            text(s, tx + Inches(0.15), TOP + Inches(0.34), tw - Inches(0.2), Inches(0.35), v, 14, WHITE if i == 3 else INK, True)
        per = 16
        shown = items[:per]
        rows = [[f"U{it['start']}" if it['height'] == 1 else f"U{it['start']}–{it['start'] + it['height'] - 1}", it['kind'], clip(it['model'], 14),
                 clip(it['label'], 30), clip(it['owner'], 22)] for it in shown]
        styles = {(r + 1, col): (INK if it['mine'] else FAINT) for r, it in enumerate(shown) for col in range(5)}
        table(s, x, TOP + Inches(0.95), rw, [['위치', '구분', '모델', '이름 / 노드', '클러스터']] + (rows or [['—', '', '배치 없음', '', '']]),
              [0.75, 0.8, 1.0, 2.3, 1.7], 8.5, Inches(0.29), styles=styles, pad=Inches(0.05), bold_rows=[r + 1 for r, it in enumerate(shown) if it['mine']])
        legend_y = BOTTOM - Inches(0.2)
        rect(s, x, legend_y + Inches(0.04), Inches(0.28), Inches(0.14), None, GOLD, line_w=1.75)
        note = '이 클러스터 장비   ·   흐리게 표시된 장비는 같은 Rack의 다른 장비' + (f'   ·   외 {len(items) - per}개' if len(items) > per else '')
        text(s, x + Inches(0.38), legend_y, rw - Inches(0.4), Inches(0.22), note, 8.5, MUTE)

    def capacity(self, c, sec):
        aiq = c['aiq']
        aggrs = []
        for i, sid in enumerate(c['ids'], 1):
            for a in aiq['sets'].get(sid, {}).get('aggregates', []):
                aggrs.append((f'HA {i}', a))
        roots = sum(1 for _, a in aggrs if a['root'])
        data = [(ha, a) for ha, a in aggrs if not a['root']]
        chunks = [data[:8]] + pages(data[8:], 12) if len(data) > 8 else [data]
        for p, part in enumerate(chunks):
            sub = ' · '.join(filter(None, [f"동기화 {aiq['synced']}" if aiq['synced'] else '', page_note(p, chunks)]))
            s = self.slide(sec, 'Active IQ 스토리지 용량', sub)
            used = aiq['used_percent']
            kpis = [('할당 용량', aiq['allocated'], 'Aggregate 합계'), ('평균 사용률', f'{used}%' if used is not None else '', 'Root 제외'),
                    ('Data Aggregate', len(data), f'개 · root {roots}개 별도'), ('볼륨', len(aiq['volumes']), '개'), ('디스크', aiq['disks'], 'EA · Active IQ')]
            tw = (BODY_W - Inches(0.2) * 4) / 5
            if p == 0:
                for i, (k, v, unit) in enumerate(kpis):
                    stat(s, M + (tw + Inches(0.2)) * i, TOP, tw, k, v, unit, dark=i == 0)
            y = TOP + (Inches(1.4) if p == 0 else 0)
            for label, off in (('HA', 0.0), ('Aggregate', 0.9), ('크기', 5.2), ('사용률', 6.7)):
                text(s, M + Inches(off), y, Inches(2), Inches(0.25), label, 10, MUTE, True)
            y += Inches(0.35)
            for ha, a in part:
                rect(s, M, y + Inches(0.37), BODY_W, Emu(9525), LINE)
                text(s, M, y + Inches(0.05), Inches(0.9), Inches(0.28), ha, 10.5, MUTE)
                text(s, M + Inches(0.9), y + Inches(0.05), Inches(4.2), Inches(0.28), clip_w(a['name'], 4.1, 10.5, True), 10.5, INK, True)
                text(s, M + Inches(5.2), y + Inches(0.05), Inches(1.4), Inches(0.28), a['size'] or '—', 10.5, INK)
                bar(s, M + Inches(6.7), y + Inches(0.14), Inches(4.6), a['percent'])
                text(s, M + Inches(11.4), y + Inches(0.05), BODY_W - Inches(11.4), Inches(0.28),
                     f"{a['percent']}%" if a['percent'] not in (None, '') else '—', 10.5, INK, True, align=PP_ALIGN.RIGHT)
                y += Inches(0.4)
            if not part:
                text(s, M, y, BODY_W, Inches(0.3), 'Active IQ에 Aggregate 정보가 없습니다.', 11, FAINT)

    def volumes(self, c, sec):
        vols = c['aiq']['volumes']
        if not vols:
            return
        rows = [[clip(v['name'], 26), clip(v['aggr'], 20), clip(v['node'], 16), v['size'] or '—', v['avail'] or '—',
                 f"{v['percent']}%" if v['percent'] not in (None, '') else '—'] for v in vols]
        chunks = pages(rows, 40)
        for i, part in enumerate(chunks):
            s = self.slide(sec, f'{c["name"]} 볼륨  ·  {len(vols)}개', page_note(i, chunks))
            cw = (BODY_W - Inches(0.3)) / 2
            for j, half in enumerate((part[:20], part[20:])):
                if half:
                    table(s, M + (cw + Inches(0.3)) * j, TOP, cw, [['볼륨', 'Aggregate', '노드', '크기', '여유', '사용']] + half,
                          [1.6, 1.3, 0.9, 1.0, 1.0, 0.55], 8, Inches(0.25), aligns=[None, None, None, PP_ALIGN.RIGHT, PP_ALIGN.RIGHT, PP_ALIGN.RIGHT], pad=Inches(0.04))

    def lifs(self, c, sec):
        lifs = c['aiq']['lifs']
        if not lifs:
            return
        rows = [[clip(l['name'], 40), clip(l['vserver'], 24), l['ip'], clip(l['proto'], 22), clip(l['home'], 40),
                 ('Up' if l['up'] else 'Down') + (' · 이동' if l['moved'] else '')] for l in lifs]
        chunks = pages(rows, 20)
        for i, part in enumerate(chunks):
            s = self.slide(sec, f'{c["name"]} LIF  ·  {len(lifs)}개', page_note(i, chunks))
            styles = {(r, 5): GREEN if row[5].startswith('Up') else RED for r, row in enumerate(part, 1)}
            table(s, M, TOP, BODY_W, [['LIF', 'SVM', 'IP 주소', '프로토콜', 'Home 노드 / 포트', '상태']] + part,
                  [2.6, 1.7, 1.5, 1.6, 2.8, 0.9], 9, Inches(0.25), styles=styles)

    def ports(self, c, sec):
        aiq = c['aiq']
        groups = []
        for sid in c['ids']:
            for serial, items in aiq['sets'].get(sid, {}).get('ifgrps', {}).items():
                node = next((n['name'] for n in c['nodes'] if n['serial'] == serial and n['name']), serial)
                for g in items:
                    members = ', '.join(m['port'] for m in g['members'])
                    vlans = ', '.join(v['port'].split('-', 1)[-1] for v in g['vlans'])
                    groups.append([clip(node, 22), g['name'], clip(members or '—', 26), g['mtu'] or '', clip(vlans or '—', 24), 'Up' if g['up'] else 'Down'])
        domains = [[clip(d['ipspace'], 12), clip(d['name'], 20), d['mtu'], len(d['ports']), clip(', '.join(sorted({p['port'] for p in d['ports']})), 30)]
                   for d in aiq['domains']]
        if not groups and not domains:
            return
        g_pages, d_pages = pages(groups, 16), pages(domains, 16)
        n = max(len(g_pages), len(d_pages))
        for i in range(n):
            s = self.slide(sec, '포트 · ifgrp · Broadcast Domain', f'{i + 1} / {n}' if n > 1 else None)
            lw = Inches(6.6)
            part = g_pages[i] if i < len(g_pages) else []
            text(s, M, TOP, lw, Inches(0.3), f'ifgrp  ·  {len(groups)}개', 12.5, INK, True)
            styles = {(r, 5): GREEN if row[5] == 'Up' else RED for r, row in enumerate(part, 1)}
            table(s, M, TOP + Inches(0.4), lw, [['노드', 'ifgrp', '멤버 포트', 'MTU', 'VLAN', '상태']] + (part or [['—', '', '이 페이지에 없음', '', '', '']]),
                  [2.2, 0.6, 1.2, 0.5, 1.2, 0.45], 8.5, Inches(0.28), styles=styles, pad=Inches(0.05))
            x = M + lw + Inches(0.35)
            rw = W - M - x
            part = d_pages[i] if i < len(d_pages) else []
            if not part and i:
                continue
            text(s, x, TOP, rw, Inches(0.3), f'Broadcast Domain  ·  {len(domains)}개', 12.5, INK, True)
            table(s, x, TOP + Inches(0.4), rw, [['IPspace', 'Domain', 'MTU', '포트', '포트 이름']] + (part or [['—', '', '', '', '']]),
                  [0.9, 1.3, 0.55, 0.45, 1.7], 8.5, Inches(0.28), aligns=[None, None, None, PP_ALIGN.CENTER, None], pad=Inches(0.05))

    def history(self, c, sec):
        s = self.slide(sec, '구성 점검 및 이력')
        lw = Inches(3.9)
        card(s, M, TOP, lw, BOTTOM - TOP)
        text(s, M + Inches(0.3), TOP + Inches(0.2), lw, Inches(0.3), '구성 점검', 12.5, INK, True)
        y = TOP + Inches(0.7)
        for state, label, value in c['checks']:
            rect(s, M + Inches(0.3), y + Inches(0.08), Inches(0.14), Inches(0.14), STATUS.get(state, MUTE), shape=MSO_SHAPE.OVAL)
            text(s, M + Inches(0.55), y, Inches(1.9), Inches(0.3), label, 11, INK)
            text(s, M + Inches(2.3), y, lw - Inches(2.6), Inches(0.3), value, 11, STATUS.get(state, INK), True, align=PP_ALIGN.RIGHT)
            y += Inches(0.42)
        x = M + lw + Inches(0.4)
        rw = W - M - x
        shown = f"최근 {len(c['issues'])}건 / 전체 {c['issue_total']}건" if c['issue_total'] > len(c['issues']) else f"{c['issue_total']}건"
        text(s, x, TOP, rw, Inches(0.3), f'이슈 이력  ·  {shown}', 12.5, INK, True)
        rows = [[dot(i.issue_date), clip(i.title, 44), i.case_number or '—', i.status] for i in c['issues']]
        styles = {(r, 3): GREEN if row[3] == '종료' else RED for r, row in enumerate(rows, 1)}
        table(s, x, TOP + Inches(0.4), rw, [['발생일', '제목', '케이스', '상태']] + (rows or [['—', '등록된 이슈 없음', '', '']]),
              [1.2, 4.2, 1.3, 0.8], 10, Inches(0.32), styles=styles, aligns=[None, None, None, PP_ALIGN.CENTER])
        y = TOP + Inches(0.4) + Inches(0.32) * (max(1, len(rows)) + 1) + Inches(0.35)
        fit = max(1, int((BOTTOM - y - Inches(0.4)) / Inches(0.32)) - 1)
        exp = c['expansions']
        shown = f'최근 {fit}건 / 전체 {len(exp)}건' if len(exp) > fit else f'{len(exp)}건'
        text(s, x, y, rw, Inches(0.3), f'증설 이력  ·  {shown}', 12.5, INK, True)
        rows = [[dot(e.expansion_date), clip(e.description.replace('\n', ' '), 80)] for e in exp[:fit]]
        table(s, x, y + Inches(0.4), rw, [['날짜', '내용']] + (rows or [['—', '증설 이력 없음']]), [1.2, 6.3], 10, Inches(0.32))

    # -- 마무리 -------------------------------------------------------------

    def checks(self):
        rows = check_rows(self.info['checks'])
        if not rows:
            return
        chunks = pages(rows, 12)
        for i, part in enumerate(chunks):
            s = self.slide('04  점검 결과', '구축 점검 결과', page_note(i, chunks))
            body = [['No.', '점검 항목', '결과', '비고']] + [[i * 12 + k + 1, *r] for k, r in enumerate(part)]
            styles = {(k, 2): GREEN if any(w in r[1].lower() for w in OK_WORDS) else AMBER for k, r in enumerate(part, 1) if r[1]}
            table(s, M, TOP, BODY_W, body, [0.5, 4.4, 1.4, 4.0], 11, Inches(0.4), styles=styles,
                  aligns=[PP_ALIGN.CENTER, None, PP_ALIGN.CENTER, None])

    def notes(self):
        info = self.info
        if info['issues'] or info['plans']:
            self.notes_slide('05  특이사항', '특이사항 및 향후 계획', [('특이사항', info['issues'] or '없음'), ('향후 계획', info['plans'] or '없음')])

    def sign(self):
        info = self.info
        s = self.slide('06  확인', '구축 완료 확인')
        names = ', '.join(info['cluster_names'])
        message = f"{info['customer']} {info['project'] or ''} 사업의 NetApp 스토리지({names}) 구축을 위와 같이 완료하였음을 확인합니다.".replace('  ', ' ')
        text(s, M, TOP + Inches(0.1), BODY_W, Inches(1.1), message, fit_size(message, 12.1, 1.1, 16, 11), INK)
        text(s, M, TOP + Inches(1.3), BODY_W, Inches(0.4), info['date'], 14, MUTE, align=PP_ALIGN.CENTER)
        box_w = (BODY_W - Inches(0.6)) / 2
        for i, (who, company, person) in enumerate((('고객사', info['customer'], info['customer_contact']), ('수행사', info['vendor'], info['author']))):
            x = M + (box_w + Inches(0.6)) * i
            card(s, x, Inches(3.6), box_w, Inches(2.9))
            chip(s, x + Inches(0.35), Inches(3.85), who, NAVY, size=10)
            text(s, x + Inches(0.35), Inches(4.25), box_w - Inches(0.7), Inches(0.4), company, 16, INK, True)
            for j, label in enumerate(('담당자', '서명')):
                y = Inches(4.95 + j * 0.65)
                text(s, x + Inches(0.35), y, Inches(1), Inches(0.3), label, 11, MUTE)
                text(s, x + Inches(1.35), y, box_w - Inches(1.7), Inches(0.3), person if j == 0 and person else '', 12, INK, True)
                rect(s, x + Inches(1.35), y + Inches(0.38), box_w - Inches(1.7), Emu(9525), FAINT)
            text(s, x + box_w - Inches(1.0), Inches(5.6), Inches(0.6), Inches(0.3), '(인)', 11, FAINT)

    def save(self):
        out = BytesIO()
        self.prs.save(out)
        return out.getvalue()


def build_report(installbases, info):
    """installbases: 선택한 클러스터의 활성 InstallBase 목록. info: 폼 입력값(정리된 dict)."""
    clusters = collect(installbases)
    customers = list(dict.fromkeys(c['customer'].name for c in clusters))
    info = {
        'vendor': '이테크시스템',
        'date': timezone.localdate().strftime('%Y년 %m월 %d일'),
        **info,
    }
    info['customer'] = info.get('customer') or ', '.join(customers)
    info['title'] = info.get('title') or f"{info['customer']} NetApp 스토리지 구축 완료 보고서"
    info['cluster_names'] = [c['name'] for c in clusters]
    if not info.get('period'):
        dates = [c['install'] for c in clusters if c['install']]
        info['period'] = f'{dot(min(dates))} ~ {dot(max(dates))}' if dates else ''
    deck = Deck(info)
    deck.cover(clusters)
    deck.overview(clusters)
    deck.summary_table(clusters)
    for no, cluster in enumerate(clusters, 1):
        deck.cluster(cluster, no)
    deck.checks()
    deck.notes()
    deck.sign()
    # 볼륨·LIF 전체 목록은 분량이 많아 본문 뒤 부록에 둔다
    for cluster in clusters:
        if cluster['aiq']:
            deck.volumes(cluster, 'A  부록 · 볼륨 목록')
    for cluster in clusters:
        if cluster['aiq']:
            deck.lifs(cluster, 'B  부록 · LIF 목록')
    return deck.save(), info


def report_filename(info):
    name = re.sub(r'[\\/:*?"<>|]+', ' ', f"{info['title']}_{timezone.localdate():%Y%m%d}.pptx")
    return re.sub(r'\s+', ' ', name).strip()
