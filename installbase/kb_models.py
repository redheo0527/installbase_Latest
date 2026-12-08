"""Knowledge Base: Notebook > Section > Page (OneNote 방식). 장비·고객사와 연결하지 않는다(필요하면 본문에 적는다)."""
import os
import uuid

from django.conf import settings
from django.core.files.storage import FileSystemStorage
from django.db import models
from django.utils.functional import LazyObject
from simple_history.models import HistoricalRecords


class _KBStorage(LazyObject):
    # nginx가 /media를 로그인 확인 없이 내보내므로 KB 파일은 /media 밖에 두고 kb_file 화면으로만 내려준다
    def _setup(self):
        self._wrapped = FileSystemStorage(location=settings.KB_PRIVATE_ROOT, base_url=None)


kb_storage = _KBStorage()


def get_kb_storage():
    # 함수로 넘겨야 서버마다 다른 KB_PRIVATE_ROOT가 마이그레이션에 박히지 않는다
    return kb_storage

NOTEBOOK_COLORS = (('red', '빨강'), ('blue', '파랑'), ('orange', '주황'), ('green', '초록'), ('purple', '보라'), ('gray', '회색'))


class KBNotebook(models.Model):
    name = models.CharField(max_length=100, verbose_name='노트북')
    color = models.CharField(max_length=10, choices=NOTEBOOK_COLORS, default='blue', verbose_name='색')
    order = models.PositiveIntegerField(default=0, verbose_name='순서')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ('order', 'id')
        verbose_name = 'KB 노트북'
        verbose_name_plural = 'KB 노트북'

    def __str__(self):
        return self.name


class KBSection(models.Model):
    notebook = models.ForeignKey(KBNotebook, related_name='sections', on_delete=models.PROTECT, verbose_name='노트북')
    name = models.CharField(max_length=100, verbose_name='섹션')
    order = models.PositiveIntegerField(default=0, verbose_name='순서')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ('order', 'id')
        verbose_name = 'KB 섹션'
        verbose_name_plural = 'KB 섹션'

    def __str__(self):
        return f'{self.notebook} › {self.name}'


class KBPage(models.Model):
    STATUS_CHOICES = (('', '상태 없음'), ('monitoring', '진행중 · 재발 모니터링'), ('resolved', '해결됨'), ('reference', '참고'))

    section = models.ForeignKey(KBSection, related_name='pages', on_delete=models.PROTECT, verbose_name='섹션')
    title = models.CharField(max_length=200, verbose_name='제목')
    body = models.JSONField(default=dict, blank=True, verbose_name='본문')  # Tiptap JSON
    body_text = models.TextField(blank=True, verbose_name='본문 평문')  # 통합 검색용
    tags = models.JSONField(default=list, blank=True, verbose_name='태그')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, blank=True, verbose_name='상태')
    order = models.PositiveIntegerField(default=0, verbose_name='순서')
    rev = models.PositiveIntegerField(default=0, verbose_name='저장 번호')  # 동시 편집 시 덮어쓰기 방지
    author = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name='kb_pages', verbose_name='작성자')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True, verbose_name='수정일')
    deleted_at = models.DateTimeField(null=True, blank=True)
    history = HistoricalRecords(excluded_fields=['order', 'rev', 'body_text', 'updated_at'])

    class Meta:
        ordering = ('order', 'id')
        verbose_name = 'KB 페이지'
        verbose_name_plural = 'KB 페이지'

    def __str__(self):
        return self.title


def _kb_upload_to(instance, filename):
    return f'{instance.page_id}/{uuid.uuid4().hex}{os.path.splitext(filename)[1].lower()}'


class KBAttachment(models.Model):
    page = models.ForeignKey(KBPage, related_name='attachments', on_delete=models.CASCADE, verbose_name='페이지')
    file = models.FileField(upload_to=_kb_upload_to, storage=get_kb_storage, max_length=200)
    original_name = models.CharField(max_length=200, verbose_name='파일 이름')
    size = models.PositiveIntegerField(default=0)
    inline = models.BooleanField(default=False, verbose_name='본문 이미지')  # 붙여넣은 스크린샷은 첨부 목록에 넣지 않는다
    uploaded_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ('created_at', 'id')
        verbose_name = 'KB 첨부파일'
        verbose_name_plural = 'KB 첨부파일'

    def __str__(self):
        return self.original_name

    @property
    def ext(self):
        return os.path.splitext(self.original_name)[1].lstrip('.').lower()
