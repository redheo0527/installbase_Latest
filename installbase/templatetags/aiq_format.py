"""Active IQ KiB 단위 용량 표시 (GiB / TiB 변환)."""
from django import template

register = template.Library()

_KIB_PER_MIB = 1024  # 1024**1
_KIB_PER_GIB = 1048576  # 1024**2
_KIB_PER_TIB = 1073741824  # 1024**3


def _parse_kib(value):
    if value is None:
        return None
    s = str(value).strip()
    if not s or s == '-':
        return None
    s = s.replace(',', '')
    try:
        return float(s)
    except ValueError:
        return None


@register.filter
def aiq_kib(value):
    """KiB 숫자/문자열을 읽기 쉬운 단위로 (임계값: GiB, TiB)."""
    kib = _parse_kib(value)
    if kib is None:
        return value if value not in (None, '') else '—'
    if kib >= _KIB_PER_TIB:
        return f'{kib / _KIB_PER_TIB:.2f} TiB'
    if kib >= _KIB_PER_GIB:
        return f'{kib / _KIB_PER_GIB:.2f} GiB'
    if kib >= _KIB_PER_MIB:
        return f'{kib / _KIB_PER_MIB:.2f} MiB'
    return f'{kib:,.2f} KiB'
