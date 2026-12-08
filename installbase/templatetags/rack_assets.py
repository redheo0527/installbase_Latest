"""Inline the two bundled rack scripts for deployments without static-file routing."""
from functools import lru_cache
from pathlib import Path

from django import template
from django.utils.safestring import mark_safe

register = template.Library()
_ROOT = Path(__file__).resolve().parent.parent / 'static' / 'installbase'
_ASSETS = {
    'rack-interactions': _ROOT / 'rack-interactions.js',
    'html-to-image': _ROOT / 'vendor' / 'html-to-image-1.11.13' / 'html-to-image.js',
}


@register.simple_tag
@lru_cache(maxsize=2)
def rack_asset_source(name):
    # Only trusted, explicitly listed application files can be included.
    source = _ASSETS[name].read_text(encoding='utf-8')
    return mark_safe(source.replace('</script', '<\\/script'))
