"""리포트 PDF. WeasyPrint로 미리보기와 같은 HTML을 A4로 찍고, 서명본을 받았으면 첫 장을 서명본 스캔으로 바꾼다(pypdf)."""
import io
import mimetypes
import os

from django.conf import settings
from django.template.loader import render_to_string

from . import report as R


class Unavailable(Exception):
    pass


def _fetcher():
    """/media/... 는 파일에서 바로 읽는다(로고·글꼴). data: 말고 그 밖의 주소는 가져오지 않는다."""
    from weasyprint.urls import URLFetcher, URLFetcherResponse

    class MediaFetcher(URLFetcher):
        def fetch(self, url, headers=None):
            if url.startswith('data:'):
                return super().fetch(url, headers)
            if url.startswith('file:///media/'):
                root = os.path.realpath(settings.MEDIA_ROOT)
                path = os.path.realpath(os.path.join(root, url[len('file:///media/'):].split('?')[0]))
                if path.startswith(root + os.sep) and os.path.isfile(path):
                    with open(path, 'rb') as f:
                        return URLFetcherResponse(url, f.read(), {'Content-Type': mimetypes.guess_type(path)[0] or 'application/octet-stream'})
            raise ValueError(f'가져오지 않는 주소: {url}')

    return MediaFetcher()


def _scan_page(insp):
    """서명본 스캔의 첫 장을 PDF 한 쪽으로."""
    from pypdf import PdfReader, PdfWriter
    with insp.signed_file.open('rb') as f:
        raw = f.read()
    if raw.startswith(b'%PDF'):
        reader = PdfReader(io.BytesIO(raw))
    else:
        from PIL import Image
        im = Image.open(io.BytesIO(raw)).convert('RGB')
        buf = io.BytesIO()
        im.save(buf, 'PDF', resolution=max(im.width / 8.27, im.height / 11.69))  # A4(8.27×11.69in)에 들어가게
        reader = PdfReader(buf)
    w = PdfWriter()
    w.add_page(reader.pages[0])
    return w


def build(insp, request=None):
    try:
        from pypdf import PdfReader
        from weasyprint import HTML
    except ImportError:
        raise Unavailable('PDF 만드는 프로그램(WeasyPrint)이 서버에 아직 설치되지 않았습니다.')
    signed = insp.status == insp.SIGNED and bool(insp.signed_file)
    html = render_to_string('inspection/preview.html', {**R.build(insp), 'embed': True, 'pdf': True,
                                                        'skip_cover': signed}, request=request)
    body = HTML(string=html, base_url='file:///', url_fetcher=_fetcher()).write_pdf()
    if not signed:
        return body
    out = _scan_page(insp)
    for page in PdfReader(io.BytesIO(body)).pages:
        out.add_page(page)
    buf = io.BytesIO()
    out.write(buf)
    return buf.getvalue()


def available():
    import importlib.util
    return all(importlib.util.find_spec(m) for m in ('weasyprint', 'pypdf'))
