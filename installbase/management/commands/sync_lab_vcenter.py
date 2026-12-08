from django.core.management.base import BaseCommand, CommandError

from installbase.lab_vcenter import VCenterError, run_sync


class Command(BaseCommand):
    help = 'LAB: vCenter의 ESXi·VM·템플릿 목록을 DB에 동기화합니다 (5분마다 cron).'

    def handle(self, *args, **options):
        try:
            data = run_sync()
        except VCenterError as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(f"ESXi {len(data['hosts'])}대, VM·템플릿 {len(data['vms'])}개 동기화")
