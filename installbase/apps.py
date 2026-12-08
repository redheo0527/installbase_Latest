from django.apps import AppConfig


class InstallbaseConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'installbase'

    def ready(self):
        from . import audit, middleware  # noqa: F401  (middleware: 로그인 날짜 기록 신호 등록)
