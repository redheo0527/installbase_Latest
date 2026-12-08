"""엔지니어 서명 이미지 다듬기(Pillow만 씀). 사진이든 마우스로 그린 것이든 같은 과정을 거친다.

1) 그림자·종이 색을 없앤다: 크게 흐린 배경에서 원본을 빼서 '배경보다 얼마나 어두운가'만 남긴다.
2) 오츠(Otsu) 방법으로 글씨/배경 경계를 정하고 작은 점은 지운다.
3) 서명 부분만 잘라 높이를 맞추고, 획이 얇으면 굵게 한다(weight).
4) 진한 남색 한 가지 색 + 투명 배경 PNG로 만든다.
"""
import base64
import io

from PIL import Image, ImageChops, ImageFilter, ImageOps

MAX_UPLOAD = 10 * 1024 * 1024
WORK = 1600       # 처리 해상도(긴 변)
OUT_H = 240       # 저장 높이(px). 리포트에는 20mm 정도로 줄여 찍힌다
INK = (17, 24, 39)
WEIGHTS = {'auto': None, 'thin': 0, 'normal': 1, 'bold': 2, 'heavy': 3}


class SignatureError(ValueError):
    pass


def _otsu(img):
    hist = img.histogram()
    total = sum(hist)
    s_all = sum(i * h for i, h in enumerate(hist))
    best, w0, s0, cut = -1.0, 0, 0, 128
    for t in range(256):
        w0 += hist[t]
        if not w0 or w0 == total:
            continue
        s0 += t * hist[t]
        m0, m1 = s0 / w0, (s_all - s0) / (total - w0)
        var = w0 * (total - w0) * (m0 - m1) ** 2
        if var > best:
            best, cut = var, t
    return cut


def _count(mask):
    return mask.histogram()[255]


def _stroke_width(mask):
    """획 굵기 추정 = 2 × 면적 ÷ 테두리 길이."""
    area = _count(mask)
    edge = _count(ImageChops.subtract(mask, mask.filter(ImageFilter.MinFilter(3))))
    return 2 * area / edge if edge else 0


def process(raw, weight='auto'):
    """이미지 바이트 → (투명 배경 PNG 바이트, 실제 쓴 굵기 이름)."""
    if weight not in WEIGHTS:
        weight = 'auto'
    try:
        img = Image.open(io.BytesIO(raw))
        img.load()
    except Exception:
        raise SignatureError('이미지 파일을 읽지 못했습니다. PNG·JPG로 올려 주세요.')
    img = ImageOps.exif_transpose(img)
    if img.mode in ('RGBA', 'LA', 'P'):  # 마우스로 그린 투명 PNG는 흰 바탕에 얹는다
        img = img.convert('RGBA')
        bg = Image.new('RGBA', img.size, 'white')
        img = Image.alpha_composite(bg, img)
    gray = img.convert('L')
    gray.thumbnail((WORK, WORK))

    # 1) 배경(그림자·종이 색) 빼기: 획보다 훨씬 크게 흐리면 배경만 남는다
    radius = max(gray.size) / 40
    bg = gray.filter(ImageFilter.MaxFilter(5)).filter(ImageFilter.GaussianBlur(radius))
    dark = ImageOps.autocontrast(ImageChops.subtract(bg, gray), cutoff=0.5)

    # 2) 글씨만 남기기
    cut = max(_otsu(dark), 40)
    mask = dark.point(lambda v: 255 if v > cut else 0).filter(ImageFilter.MedianFilter(3))
    box = mask.getbbox()
    ratio = _count(mask) / (mask.width * mask.height)
    if not box or ratio < 0.0005:
        raise SignatureError('서명을 찾지 못했습니다. 흰 종이에 쓴 서명을 밝은 곳에서 가까이 찍어 주세요.')
    if ratio > 0.35:
        raise SignatureError('배경과 글씨를 구분하지 못했습니다. 흰 종이에 쓴 서명만 나오게 찍어 주세요.')

    # 3) 서명 부분만 자르고 높이 맞추기
    pad = 12
    box = (max(box[0] - pad, 0), max(box[1] - pad, 0), min(box[2] + pad, mask.width), min(box[3] + pad, mask.height))
    soft = dark.crop(box)
    k = OUT_H / soft.height
    size = (max(int(soft.width * k), 1), OUT_H)
    if size[0] > OUT_H * 5:  # 너무 길면 폭 기준
        size = (OUT_H * 5, max(int(soft.height * OUT_H * 5 / soft.width), 1))
    soft = soft.resize(size, Image.LANCZOS)
    mask = soft.point(lambda v: 255 if v > cut else 0)

    passes = WEIGHTS[weight]
    if passes is None:
        w = _stroke_width(mask)
        passes = 0 if w >= 6 else 1 if w >= 4 else 2 if w >= 2.5 else 3
        weight = {0: 'thin', 1: 'normal', 2: 'bold', 3: 'heavy'}[passes]
    for _ in range(passes):
        mask = mask.filter(ImageFilter.MaxFilter(3))

    # 4) 한 가지 진한 색 + 가장자리만 살짝 부드럽게
    alpha = mask.filter(ImageFilter.GaussianBlur(0.7))
    out = Image.new('RGBA', mask.size, INK + (0,))
    out.putalpha(alpha)
    buf = io.BytesIO()
    out.save(buf, 'PNG', optimize=True)
    return buf.getvalue(), weight


def data_url(png):
    return 'data:image/png;base64,' + base64.b64encode(png).decode()


def stored_data_url(sig):
    """저장된 EngineerSignature → data: 주소(없거나 파일이 사라졌으면 빈 문자열)."""
    if not sig or not sig.image or not sig.image.storage.exists(sig.image.name):
        return ''
    with sig.image.open('rb') as f:
        return data_url(f.read())
