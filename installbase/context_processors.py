from .health_views import broken_asup_systems
from django.utils import timezone

from .models import Issue, NetAppAPIConfig, RMA, UserProfile

def user_profile(request):
    """모든 템플릿에서 user.profile에 안전하게 접근할 수 있도록 context 제공"""
    context = {}
    if request.user.is_authenticated:
        try:
            context['user_profile'] = request.user.profile
        except UserProfile.DoesNotExist:
            # UserProfile이 없으면 자동으로 생성
            context['user_profile'] = UserProfile.objects.create(user=request.user)
        # 사이드바 배지: 대시보드의 진행 중 이슈, 미반납 RMA와 같은 기준
        context['nav_issue_count'] = Issue.objects.filter(
            deleted_at__isnull=True, status__in=['진행중']
        ).count()
        context['nav_rma_count'] = RMA.objects.filter(
            deleted_at__isnull=True, return_status__in=['not_returned', 'required']
        ).count()
        # AutoSupport 끊김(14일 넘음·OFF·기록 없음) 클러스터 수
        context['nav_aiq_alert'] = broken_asup_systems().values('cluster_id').distinct().count()
        # NetApp API Credential 만료 30일 전부터 관리 메뉴에 남은 날짜를 띄운다(관리 메뉴는 staff에게만 보인다)
        if request.user.is_staff or request.user.is_superuser:
            expires = NetAppAPIConfig.objects.filter(pk=1).values_list('credential_expires', flat=True).first()
            left = (expires - timezone.localdate()).days if expires else None
            if left is not None and left <= NetAppAPIConfig.CREDENTIAL_WARN_DAYS:
                context['nav_api_days_left'] = left
    return context
