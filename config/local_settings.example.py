# 서버마다 다른 비밀값. 이 파일을 config/local_settings.py로 복사해 값을 채운다.
# local_settings.py는 git에 넣지 않는다(.gitignore). 값은 문서·채팅에 적지 않는다.

# 필수 ─────────────────────────────────────────────
# 새로 만들 때: python -c "from django.core.management.utils import get_random_secret_key as k; print(k())"
SECRET_KEY = ''
DB_PASSWORD = ''  # PostgreSQL django 계정 비밀번호
ALLOWED_HOSTS = ['<서버 IP>', '<서버 이름>']  # 이 서버에 접속할 주소(IP·이름)

# nginx 443 뒤에서 돌 때 True: 보안 쿠키, CSRF 출처(https://ALLOWED_HOSTS)
HTTPS = True

# Django 관리자 화면 주소. 기본 admin/ 대신 짐작하기 어려운 값으로(끝에 / 포함). nginx 로그인 횟수 제한 주소와 맞춘다
ADMIN_URL = 'admin/'

# LAB(vCenter) ─────────────────────────────────────
LAB_VCENTER_ADDRESS = '<vCenter IP>'
LAB_VCENTER_TLS_NAME = '<vCenter 인증서의 이름(FQDN)>'  # vCenter 인증서에 IP가 없을 때 이 이름으로 검증
LAB_VCENTER_USER = ''
LAB_VCENTER_PASSWORD = ''
LAB_PROTECTED_VM_NAMES = ('<운영 Installbase VM 이름>', '<vCenter VM 이름>')  # 전원·설정 변경을 막을 VM
LAB_RELAY_NETWORKS = ('<LAB 장비 대역, 예: 192.0.2.0/24>',)  # SSH·RDP·웹 중계를 허용할 대역
LAB_RELAY_DENY = ('<이 서버 IP>',)  # 중계 대상에서 뺄 IP(Installbase 서버 자신)

# 외부(WARP) 접속 ─────────────────────────────────
EXTERNAL_TUNNEL_IPS = ('<cloudflared 컨테이너 IP>',)  # 이 출발지만 외부로 보고 기기 확인
EXTERNAL_DEVICE_ENFORCE = True  # 승인된 기기만 통과. False = 기록만(막지 않음)
