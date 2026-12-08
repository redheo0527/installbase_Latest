from django.apps import AppConfig


class EngineerConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'engineer'
    verbose_name = '담당 엔지니어'

    def ready(self):
        from . import signals  # noqa: F401  장비의 클러스터명·고객사가 바뀌면 배정이 따라가게
