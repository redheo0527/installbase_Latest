"""서명본 PDF 용량 줄이기. 이미지의 픽셀 해상도는 그대로 두고 JPEG로 다시 저장하고, 같은 내용 객체를 합친다.
줄지 않거나 읽지 못하는 PDF(암호 등)는 원본을 그대로 쓴다 — 올린 파일을 잃으면 안 된다."""
import io
import logging

log = logging.getLogger(__name__)
JPEG_QUALITY = 80  # 스캔한 글씨·서명이 뭉개지지 않는 선


def _recompress_images(page):
    for img in page.images:
        try:
            pil = img.image
            # 흑백 1비트(이미 작음)·투명 이미지는 JPEG로 바꾸면 커지거나 깨진다
            if pil.mode in ('1', 'P', 'RGBA', 'LA') or 'transparency' in pil.info:
                continue
            if pil.mode not in ('RGB', 'L', 'CMYK'):
                pil = pil.convert('RGB')
            img.replace(pil, quality=JPEG_QUALITY, optimize=True)
        except Exception:  # 이미지 하나를 못 다뤄도 나머지는 계속
            log.debug('서명본 이미지 압축 건너뜀', exc_info=True)


def shrink(data):
    """PDF bytes → 더 작은 PDF bytes. 줄지 않으면 원본 그대로."""
    from pypdf import PdfReader, PdfWriter

    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            return data
        writer = PdfWriter(clone_from=reader)
        for page in writer.pages:
            _recompress_images(page)
            page.compress_content_streams()
        writer.compress_identical_objects(remove_duplicates=True, remove_unreferenced=True)
        out = io.BytesIO()
        writer.write(out)
        small = out.getvalue()
    except Exception:
        log.warning('서명본 PDF 압축 실패 — 원본 저장', exc_info=True)
        return data
    if len(small) >= len(data) or len(PdfReader(io.BytesIO(small)).pages) != len(reader.pages):
        return data
    return small
