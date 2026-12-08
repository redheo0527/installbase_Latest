# /etc/nginx/ib-device-check.inc — django.conf의 443 server 안에서 include. 외부 접속은 승인된 기기만(외부 접속 계획서 3장)
# 사내 출발지는 Django를 거치지 않고 바로 통과한다. 외부만 Django /ib/device-check/가 판단한다(기록 모드면 막지 않고 기록만)
# 위치마다 auth_request를 따로 두는 곳(LAB 콘솔 /lab/mks/)은 이 확인이 상속되지 않아 Django 쪽 lab_mks_auth가 같은 확인을 한다
auth_request /__ib_device_check;
error_page 401 = @ib_device_required;  # 기기 확인 실패는 401로 온다(Django가 내는 401·403은 가로채지 않는다)

location = /__ib_device_check {
    internal;
    if ($ib_external = 0) { return 204; }
    proxy_pass http://127.0.0.1:8000/ib/device-check/;
    proxy_pass_request_body off;
    proxy_set_header Content-Length "";
    proxy_set_header Host $host;
    proxy_set_header X-Original-URI $request_uri;
    proxy_set_header X-Forwarded-Proto https;
    proxy_set_header X-Real-IP $remote_addr;
}

location @ib_device_required {
    default_type text/html;
    add_header Cache-Control "no-store" always;
    return 403 "<!doctype html><meta charset=utf-8><title>전용 프로그램으로 접속하세요</title><body style='font-family:sans-serif;padding:40px;color:#17181B'><h1 style='font-size:20px'>전용 프로그램으로 접속하세요</h1><p>외부에서는 Installbase 전용 프로그램으로만 접속할 수 있습니다. 프로그램에서 기기를 등록하고 관리자 승인을 받으세요.</p><p><a href='/device/enroll/'>이 기기 등록하기</a> · <a href='/accounts/devices/'>내 기기</a></p></body>";
}
