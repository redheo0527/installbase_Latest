"""정기점검 파일(리포트 PDF, 서명본, 엔지니어 서명). nginx가 /media를 로그인 확인 없이 내보내므로 /media 밖에 두고 view로만 내려준다."""
from django.conf import settings
from django.core.files.storage import FileSystemStorage
from django.utils.functional import LazyObject


class _InspectionStorage(LazyObject):
    def _setup(self):
        self._wrapped = FileSystemStorage(location=settings.INSPECTION_PRIVATE_ROOT, base_url=None)


inspection_storage = _InspectionStorage()


def get_inspection_storage():
    # 함수로 넘겨야 서버마다 다른 경로가 마이그레이션에 박히지 않는다
    return inspection_storage
