"""LAB 물리 장비 웹(HTTPS) 중계 nginx 설정 생성기. 표준 라이브러리만 쓴다(서버 기본 python3에서 root로 실행).

Django(nginx 계정)는 "IP ↔ 포트" 목록 JSON만 쓰고 ib-lab-nginx.service를 시작한다(sudoers에 그 명령 하나만 허용).
값은 여기서 다시 검사하고(사내 대역 IPv4 · 정해진 포트 범위) 설정 문장은 이 파일의 틀로만 만든다.
`nginx -t`가 실패하면 이전 설정으로 되돌린다. 결과는 status.json으로 남겨 LAB 화면에 보인다.
"""
import ipaddress
import json
import os
import subprocess
import sys
import time

TARGETS_FILE = '/srv/django/lab-nginx/web-targets.json'
STATUS_FILE = '/srv/django/lab-nginx/status.json'
CONF_FILE = '/etc/nginx/conf.d/ib-lab-web.conf'
PORTS = (9443, 9499)


def _env_list(name):
    return tuple(x.strip() for x in os.environ.get(name, '').split(',') if x.strip())


# 사내 주소는 코드(공개 레포)에 두지 않고 root 소유 systemd 유닛(ib-lab-nginx.service)의 Environment=로 받는다
NETWORKS = _env_list('IB_LAB_NETWORKS')  # 중계를 허용할 대역. 비어 있으면 아무 장비도 열지 않는다
DENY = _env_list('IB_LAB_DENY')  # Installbase 서버 자신

HEAD = r'''# 자동 생성 파일(ib-lab-nginx-gen). 직접 고치지 마세요. LAB > 물리 장비에서 접속 IP를 바꾸면 다시 만들어집니다.
# 접속 허용은 Django가 판단한다(로그인 + OTP + 이 IP 웹 접속 허용 2시간). 허용이 없으면 OTP 화면으로 보낸다.

# Installbase 로그인 쿠키(옛 이름 포함)와 외부 접속 기기 토큰(ib_device)은 장비로 넘기지 않는다. 한 번에 하나씩 지우므로 다섯 번 거친다
map $http_cookie $ib_lab_ck1 { default $http_cookie; "~^(?<a>.*?)(?:^|;\s*)(?:ib_sessionid|ib_csrftoken|ib_device|sessionid|csrftoken|rework_sessionid)=[^;]*(?<b>.*)$" "$a$b"; }
map $ib_lab_ck1  $ib_lab_ck2 { default $ib_lab_ck1;  "~^(?<a>.*?)(?:^|;\s*)(?:ib_sessionid|ib_csrftoken|ib_device|sessionid|csrftoken|rework_sessionid)=[^;]*(?<b>.*)$" "$a$b"; }
map $ib_lab_ck2  $ib_lab_ck3 { default $ib_lab_ck2;  "~^(?<a>.*?)(?:^|;\s*)(?:ib_sessionid|ib_csrftoken|ib_device|sessionid|csrftoken|rework_sessionid)=[^;]*(?<b>.*)$" "$a$b"; }
map $ib_lab_ck3  $ib_lab_ck4 { default $ib_lab_ck3; "~^(?<a>.*?)(?:^|;\s*)(?:ib_sessionid|ib_csrftoken|ib_device|sessionid|csrftoken|rework_sessionid)=[^;]*(?<b>.*)$" "$a$b"; }
map $ib_lab_ck4  $ib_lab_ck5 { default $ib_lab_ck4; "~^(?<a>.*?)(?:^|;\s*)(?:ib_sessionid|ib_csrftoken|ib_device|sessionid|csrftoken|rework_sessionid)=[^;]*(?<b>.*)$" "$a$b"; }
map $ib_lab_ck5 $ib_lab_cookie { default $ib_lab_ck5; "~^;\s*(?<r>.*)$" "$r"; }
# Installbase 화면 안(iframe)에 띄우려고 장비의 frame-ancestors에 Installbase 주소(https://$host)만 더한다
map $upstream_http_content_security_policy $ib_lab_csp { "" ""; "~^(?<a>.*?frame-ancestors)[^;]*(?<b>.*)$" "$a 'self' https://$host$b"; default "$upstream_http_content_security_policy; frame-ancestors 'self' https://$host"; }
map $http_upgrade $ib_lab_conn { default upgrade; "" ""; }
'''

SERVER = r'''
# ── {ip} → :{port} ──
map $http_origin $ib_lab_origin_{port} {{ "" ""; default "https://{ip}"; }}
map $http_referer $ib_lab_referer_{port} {{ "" ""; "~^https?://[^/]+(?<p>/.*)?$" "https://{ip}$p"; default ""; }}
server {{
    listen {port} ssl http2;
    listen [::]:{port} ssl http2;
    server_name _;
    ssl_certificate     /etc/pki/nginx/server.crt;
    ssl_certificate_key /etc/pki/nginx/private/server.key;
    ssl_protocols TLSv1.2 TLSv1.3;
    client_max_body_size 200m;
    access_log /var/log/nginx/ib_lab_web_access.log;
    error_log  /var/log/nginx/ib_lab_web_error.log;

    location = /__ib_lab_auth {{
        internal;
        proxy_pass http://127.0.0.1:8000/lab/auth/web/{ip}/;
        proxy_pass_request_body off;
        proxy_set_header Content-Length "";
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto https;
        proxy_set_header X-Real-IP $remote_addr;
    }}
    location @ib_lab_otp {{
        default_type text/html;
        add_header Cache-Control "no-store" always;
        return 401 "<!doctype html><meta charset=utf-8><title>OTP 인증 필요</title><body style='font-family:sans-serif;padding:40px;color:#17181B'><p>접속 허용 시간이 끝났습니다. Installbase에서 OTP 인증을 다시 하세요.</p><p><a href='https://$host/lab/device/?otp={ip}' target='_top'>OTP 인증하러 가기</a></p><script>if(window.top!==window){{parent.postMessage({{lab:'otp',ip:'{ip}'}},'https://$host');}}else{{location.replace('https://$host/lab/device/?otp={ip}');}}</script>";
    }}
    location / {{
        auth_request /__ib_lab_auth;
        error_page 401 403 = @ib_lab_otp;
        proxy_pass https://{ip};
        # 장비 인증서가 자체 서명이라 검증하지 않는다(사내 대역 · 장비 인증서 정비 후 검증으로 바꾼다)
        proxy_ssl_verify off;
        proxy_http_version 1.1;
        proxy_set_header Host {ip};
        proxy_set_header Cookie $ib_lab_cookie;
        proxy_set_header Origin $ib_lab_origin_{port};
        proxy_set_header Referer $ib_lab_referer_{port};
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection $ib_lab_conn;
        proxy_set_header X-Forwarded-For "";
        proxy_redirect https://{ip}/ /;
        proxy_redirect https://{ip}:443/ /;
        proxy_cookie_domain {ip} $host;
        proxy_hide_header Strict-Transport-Security;
        proxy_hide_header X-Frame-Options;
        proxy_hide_header Content-Security-Policy;
        add_header Content-Security-Policy $ib_lab_csp always;
        proxy_read_timeout 300s;
        proxy_buffering off;
    }}
}}
'''


def clean_targets(raw):
    """[{ip, port}] 검사. (통과 목록, 오류 문장 목록)."""
    good, errors, seen_ip, seen_port = [], [], set(), set()
    nets = [ipaddress.ip_network(n) for n in NETWORKS]
    for item in raw if isinstance(raw, list) else []:
        try:
            ip = ipaddress.IPv4Address(str(item['ip']))
            port = int(item['port'])
        except (KeyError, TypeError, ValueError):
            errors.append(f'형식 오류: {item!r}'[:200])
            continue
        if not any(ip in n for n in nets) or str(ip) in DENY:
            errors.append(f'{ip}: 허용 대역 밖')
        elif not PORTS[0] <= port <= PORTS[1]:
            errors.append(f'{ip}: 포트 {port} 범위 밖')
        elif str(ip) in seen_ip or port in seen_port:
            errors.append(f'{ip}:{port} 중복')
        else:
            seen_ip.add(str(ip))
            seen_port.add(port)
            good.append({'ip': str(ip), 'port': port})
    return sorted(good, key=lambda t: t['port']), errors


def render(targets):
    return HEAD + ''.join(SERVER.format(ip=t['ip'], port=t['port']) for t in targets)


def _status(**data):
    data['at'] = time.strftime('%Y-%m-%d %H:%M:%S')
    tmp = STATUS_FILE + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False)
    os.chmod(tmp, 0o644)
    os.replace(tmp, STATUS_FILE)


def main():
    try:
        with open(TARGETS_FILE, encoding='utf-8') as f:
            raw = json.load(f)
    except FileNotFoundError:
        raw = []
    except ValueError:
        _status(ok=False, error='대상 목록 JSON을 읽지 못했습니다.', count=0)
        return 1
    targets, errors = clean_targets(raw)
    conf = render(targets)
    old = None
    if os.path.exists(CONF_FILE):
        with open(CONF_FILE, encoding='utf-8') as f:
            old = f.read()
    if old == conf:
        _status(ok=not errors, error=' · '.join(errors), count=len(targets))
        return 0
    with open(CONF_FILE, 'w', encoding='utf-8') as f:
        f.write(conf)
    test = subprocess.run(['nginx', '-t'], capture_output=True, text=True)
    if test.returncode != 0:
        if old is None:
            os.remove(CONF_FILE)
        else:
            with open(CONF_FILE, 'w', encoding='utf-8') as f:
                f.write(old)
        _status(ok=False, error='nginx 설정 검사 실패 — 이전 설정 유지: ' + test.stderr.strip()[-300:], count=len(targets))
        return 1
    subprocess.run(['systemctl', 'reload', 'nginx'], check=False)
    _status(ok=not errors, error=' · '.join(errors), count=len(targets))
    return 0


if __name__ == '__main__':
    sys.exit(main())
