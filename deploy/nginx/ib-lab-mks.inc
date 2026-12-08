# LAB 6단계: 웹 콘솔(WebMKS) 중계. 브라우저 → wss://<Installbase>/lab/mks/<티켓> → ESXi:443/ticket/<티켓>
# 허용은 Django가 판단한다(로그인 + OTP 로그인 + 이 세션이 OTP로 받은 60초 안의 일회용 티켓). ESXi 주소도 Django가 헤더로 준다
location = /__ib_lab_mks_auth {
    internal;
    proxy_pass http://127.0.0.1:8000/lab/auth/mks/;
    proxy_pass_request_body off;
    proxy_set_header Content-Length "";
    proxy_set_header Host $host;
    proxy_set_header X-Original-URI $request_uri;
    proxy_set_header X-Forwarded-Proto https;
    proxy_set_header X-Real-IP $remote_addr;
}
location ~ "^/lab/mks/(?<ib_mks_ticket>[A-Za-z0-9._-]{8,128})$" {
    auth_request /__ib_lab_mks_auth;
    auth_request_set $ib_mks_host $upstream_http_x_lab_mks_host;
    proxy_pass https://$ib_mks_host:443/ticket/$ib_mks_ticket;
    proxy_http_version 1.1;
    proxy_set_header Host $ib_mks_host;
    proxy_set_header Upgrade $http_upgrade;
    proxy_set_header Connection "upgrade";
    proxy_set_header Origin https://$ib_mks_host;
    proxy_set_header Cookie "";
    proxy_set_header X-Forwarded-For "";
    # ESXi 인증서는 VMCA가 IP로 발급했다. VMCA 루트로 검증한다
    proxy_ssl_verify on;
    proxy_ssl_trusted_certificate /etc/pki/ib-lab/vmca-root.pem;
    proxy_ssl_name $ib_mks_host;
    proxy_read_timeout 1h;
    proxy_send_timeout 1h;
    proxy_buffering off;
}
