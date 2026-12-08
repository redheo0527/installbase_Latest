# InstallBase

이테크시스템 NetApp 장비 관리 시스템입니다. 고객사 스토리지·스위치 설치 정보, 이슈·RMA, Active IQ 연동, 정기점검 리포트, 담당 엔지니어, Knowledge Base, LAB(실습 장비) 접속을 한 곳에서 다룹니다.

이 문서는 **새 서버에 이 레포를 받아 지금 운영 서버와 같은 상태로 설치하는 순서**입니다. 위에서부터 차례로 따라 하면 됩니다.

- 레포: `https://github.com/redheo0527/installbase_Latest` (`main`)

---

## 0. 운영 구성 한눈에

| 항목 | 내용 |
|---|---|
| OS | Rocky Linux 9 (x86_64) |
| Python | 3.12, 가상환경 `/srv/django/venv` |
| Django | 5.2 (패키지 목록 `requirements.txt`) |
| DB | PostgreSQL 18, DB `boarddb`, 계정 `django` |
| 웹 | nginx 443(자체 CA 인증서) → gunicorn `127.0.0.1:8000` |
| 앱 서비스 | `django.service` (gunicorn 4 workers, 실행 계정 `nginx`) |
| 코드 위치 | `/srv/django/config` (소유자 `nginx`) |
| 보안 | SELinux Enforcing, firewalld, 로그인 = 비밀번호 + Google OTP |

```
/srv/django/
├── config/                 ← 이 레포
│   ├── config/             설정(settings.py, urls.py). 서버별 비밀값은 local_settings.py(직접 만듦)
│   ├── installbase/        본 앱: 장비·스위치·랙·이슈·RMA·Active IQ·KB·LAB·기기 승인·변경 이력
│   ├── inspection/         정기점검 앱 (docs/inspection/SPEC.md)
│   ├── engineer/           담당 엔지니어 앱 (docs/engineer/SPEC.md)
│   ├── deploy/             서버 설정 파일 예시(nginx, systemd, sudoers, cron) ← 이 문서가 복사해 쓴다
│   ├── docs/               기능 명세·계획서(LAB, 외부 접속 등)
│   ├── installer/          Windows 전용 프로그램(WebView2)·링크 처리기 소스
│   ├── media/              화면 이미지·스크립트, 제품·고객사 로고(레포에 포함)
│   ├── private/            KB 첨부, 정기점검 리포트·서명본(레포에 없음 → 백업에서 복원)
│   └── static/             collectstatic 결과(레포에 없음 → 만든다)
├── venv/                   Python 가상환경
├── lab-nginx/              LAB 웹 중계 대상 목록(Django가 씀)
└── backups/                db/, files/ 매일 백업
```

---

## 1. OS 패키지

root로 실행합니다.

```bash
dnf -y update
dnf -y module enable postgresql:18      # 운영은 PostgreSQL 18 (dnf module list postgresql로 확인)
dnf -y install python3.12 python3.12-pip nginx postgresql-server postgresql \
    pango cairo gdk-pixbuf2 ghostscript jq git rsync tar \
    policycoreutils-python-utils firewalld cronie
```

- `pango`·`cairo`·`gdk-pixbuf2`: 정기점검 PDF(WeasyPrint)
- `jq`: Active IQ 토큰 갱신 스크립트
- `policycoreutils-python-utils`: `semanage`(SELinux 설정)

---

## 2. 레포 받기와 가상환경

```bash
mkdir -p /srv/django
git clone https://github.com/redheo0527/installbase_Latest.git /srv/django/config

python3.12 -m venv /srv/django/venv
/srv/django/venv/bin/pip install --upgrade pip
/srv/django/venv/bin/pip install -r /srv/django/config/requirements.txt
```

---

## 3. PostgreSQL

```bash
postgresql-setup --initdb
systemctl enable --now postgresql
```

`/var/lib/pgsql/data/pg_hba.conf`의 접속 방식을 운영과 같게 맞춥니다(로컬은 비밀번호 방식).

```
local   all       postgres                peer
local   all       all                     md5
host    all       all       127.0.0.1/32  md5
host    all       all       ::1/128       md5
```

```bash
systemctl restart postgresql
# 비밀번호는 직접 정해 local_settings.py의 DB_PASSWORD에 같은 값을 넣는다
runuser -u postgres -- psql -c "CREATE USER django PASSWORD '<DB 비밀번호>';"
runuser -u postgres -- psql -c "CREATE DATABASE boarddb OWNER django ENCODING 'UTF8';"
```

### 데이터 가져오기 (둘 중 하나)

**A. 운영 데이터를 옮길 때(권장)** — 운영 서버의 매일 백업 `/srv/django/backups/db/boarddb-YYYYMMDD.dump`를 새 서버로 복사한 뒤:

```bash
runuser -u postgres -- pg_restore --no-owner --role=django -d boarddb /path/boarddb-YYYYMMDD.dump
```

**B. 빈 DB로 시작할 때** — 아래 6단계의 `migrate`가 테이블을 만듭니다.

> 운영은 평소 `django` 계정에 테이블 만들기 권한(public 스키마 CREATE)을 주지 않습니다. 새 테이블이 생기는 마이그레이션 때만 잠깐 열고 닫습니다.
> ```bash
> runuser -u postgres -- psql -d boarddb -c "GRANT CREATE ON SCHEMA public TO django;"
> # ... migrate ...
> runuser -u postgres -- psql -d boarddb -c "REVOKE CREATE ON SCHEMA public FROM django;"
> ```

---

## 4. 서버별 설정 `config/local_settings.py`

git에 들어 있지 않으므로 예시를 복사해 값을 채웁니다. **값은 문서·채팅·git에 남기지 않습니다.**

```bash
cd /srv/django/config
cp config/local_settings.example.py config/local_settings.py
chmod 640 config/local_settings.py
vi config/local_settings.py
```

| 이름 | 내용 |
|---|---|
| `SECRET_KEY` | 새로 만든다(예시 파일 주석의 명령). 운영 데이터를 옮기면 기존 서버 값을 그대로 써야 로그인 세션·OTP가 이어진다 |
| `DB_PASSWORD` | 3단계에서 정한 `django` 계정 비밀번호 |
| `ALLOWED_HOSTS` | 이 서버에 접속하는 주소(IP·이름) |
| `HTTPS` | `True` (nginx 443 뒤) |
| `ADMIN_URL` | Django 관리자 화면 주소(짐작하기 어려운 값, 끝에 `/`). nginx 설정에도 같은 값 |
| `LAB_VCENTER_ADDRESS`, `LAB_VCENTER_TLS_NAME` | LAB용 vCenter 주소와 인증서 이름 |
| `LAB_VCENTER_USER`, `LAB_VCENTER_PASSWORD` | LAB용 vCenter 계정 |
| `LAB_PROTECTED_VM_NAMES` | 전원·설정 변경을 막을 VM 이름(운영 Installbase VM, vCenter VM) |
| `LAB_RELAY_NETWORKS`, `LAB_RELAY_DENY` | LAB 중계를 허용할 대역, 뺄 IP(이 서버 자신) |
| `EXTERNAL_TUNNEL_IPS` | 외부 접속 cloudflared 컨테이너 IP(13단계) |
| `EXTERNAL_DEVICE_ENFORCE` | 외부(WARP) 접속을 승인된 기기만 허용(운영 `True`) |

---

## 5. 업로드 파일(`private/`)과 Active IQ 토큰

**`private/`** (KB 첨부, 정기점검 리포트·서명본·서명) — 운영 서버의 매일 백업 `/srv/django/backups/files/private-YYYYMMDD.tar.gz`를 복사해 풉니다. 빈 서버면 폴더만 만듭니다.

```bash
cd /srv/django/config
tar -xzf /path/private-YYYYMMDD.tar.gz        # private/ 가 생긴다
mkdir -p private/kb private/inspection
```

**Active IQ 토큰** — `installbase/refresh_token` 파일에 NetApp Active IQ 포털에서 받은 Refresh Token 한 줄을 넣습니다. `access_token`은 갱신 스크립트(30분마다)가 만듭니다. 토큰은 **서버마다 따로 받고, 다른 서버에서 복사하지 않습니다**(한쪽이 갱신하면 다른 쪽 토큰이 무효가 됨).

```bash
vi installbase/refresh_token
chmod 600 installbase/refresh_token
bash installbase/refresh_token.sh && tail -1 /var/log/ib_warranty_update_log/token_refresh.log
```

---

## 6. 정적 파일·마이그레이션·소유자

```bash
cd /srv/django/config
chown -R nginx:nginx /srv/django
chmod 750 private

sudo -u nginx /srv/django/venv/bin/python manage.py check
sudo -u nginx /srv/django/venv/bin/python manage.py migrate          # 3단계 권한 안내 참고
sudo -u nginx /srv/django/venv/bin/python manage.py collectstatic --noinput
# 빈 DB로 시작했다면 관리자 계정. 첫 로그인 때 Google OTP 등록 화면이 나온다
sudo -u nginx /srv/django/venv/bin/python manage.py createsuperuser
```

---

## 7. gunicorn 서비스

```bash
cp /srv/django/config/deploy/systemd/django.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now django
systemctl status django
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8000/account/login/   # 200
```

django 서비스의 PATH는 `/srv/django/venv/bin`뿐이라, 코드에서 부르는 외부 명령은 절대 경로로 씁니다.

---

## 8. 인증서(자체 CA)

운영은 사내 자체 CA(`InstallBase Internal CA`)가 발급한 서버 인증서를 씁니다(서버 IP와 이름이 들어 있음). 기존 CA를 그대로 쓰면 사용자 PC에 이미 설치한 CA로 계속 접속됩니다. **CA 개인키는 운영 서버 밖으로 내보내지 않으므로**, 새 서버에서는 기존 CA 서버에서 서버 인증서를 발급받아 옮기거나 아래처럼 새 CA를 만듭니다(새 CA면 사용자 PC에 CA 인증서를 다시 설치해야 함).

```bash
mkdir -p /root/ib-tls /etc/pki/nginx/private && cd /root/ib-tls && chmod 700 .
openssl req -x509 -newkey rsa:4096 -nodes -days 3650 -keyout ca.key -out ca.crt -subj "/CN=InstallBase Internal CA/O=InstallBase"
openssl req -newkey rsa:2048 -nodes -keyout server.key -out server.csr -subj "/CN=<서버 IP>"
printf "subjectAltName=IP:<서버 IP>,DNS:<서버 이름>\nextendedKeyUsage=serverAuth\n" > san.ext
openssl x509 -req -in server.csr -CA ca.crt -CAkey ca.key -CAcreateserial -days 825 -extfile san.ext -out server.crt
cp server.crt ca.crt /etc/pki/nginx/ && cp server.key /etc/pki/nginx/private/ && chmod 600 /etc/pki/nginx/private/server.key
cp ca.crt /srv/django/config/static/installbase-ca.crt   # 사용자가 받아 설치하는 CA 인증서
restorecon -R /etc/pki/nginx
```

---

## 9. nginx

```bash
cd /srv/django/config
cp deploy/nginx/django.conf             /etc/nginx/conf.d/django.conf
cp docs/lab/nginx/ib-device-geo.conf    /etc/nginx/conf.d/ib-device-geo.conf
cp deploy/nginx/django_proxy.inc        /etc/nginx/django_proxy.inc
cp deploy/nginx/ib-lab-mks.inc          /etc/nginx/ib-lab-mks.inc
cp docs/lab/nginx/ib-device-check.inc   /etc/nginx/ib-device-check.inc
vi /etc/nginx/conf.d/django.conf       # <서버 이름>·<서버 IP>, 관리자 로그인 주소(/admin/login/ → ADMIN_URL)
vi /etc/nginx/conf.d/ib-device-geo.conf # <cloudflared 컨테이너 IP> (외부 접속을 안 쓰면 127.0.0.2 같은 쓰지 않는 주소)
```

`/etc/nginx/nginx.conf`에 들어 있는 기본 `server { listen 80; ... }` 블록은 주석 처리합니다(80번은 django.conf가 HTTPS로 넘김).

```bash
nginx -t && systemctl enable --now nginx
```

---

## 10. SELinux · 방화벽

```bash
# nginx가 /srv/django 파일을 읽고, gunicorn·vCenter·장비로 연결할 수 있게
semanage fcontext -a -t httpd_sys_content_t '/srv/django(/.*)?'
semanage fcontext -a -t httpd_sys_script_exec_t '/srv/django/venv/bin(/.*)?'
semanage fcontext -a -t bin_t '/srv/django/venv/bin/python3'
semanage fcontext -a -t bin_t '/srv/django/venv/bin/python3\.12'
semanage fcontext -a -t bin_t '/srv/django/venv/bin/gunicorn'
restorecon -R /srv/django
setsebool -P httpd_can_network_connect on
# LAB 물리 장비 웹(HTTPS) 중계 포트
semanage port -a -t http_port_t -p tcp 9443-9499

# 방화벽: 웹, LAB 웹 중계, LAB 원격(SSH·RDP) 중계
systemctl enable --now firewalld
firewall-cmd --permanent --add-service=http --add-service=https
firewall-cmd --permanent --add-port=9443-9499/tcp --add-port=41000-41099/tcp
firewall-cmd --reload
```

---

## 11. LAB 설정

LAB 메뉴(vCenter VM 관리·콘솔·원격, 물리 장비 접속)에 필요합니다.

```bash
# vCenter VMCA 루트 인증서: vCenter 첫 화면의 "신뢰할 수 있는 루트 CA 인증서 다운로드"(https://<vCenter IP>/certs/download.zip)에서 받은 .crt(PEM)
mkdir -p /etc/pki/ib-lab && cp <받은 루트 인증서> /etc/pki/ib-lab/vmca-root.pem

# 물리 장비 웹 중계 nginx 설정 생성기(root로 실행, Django는 이 서비스 시작만 할 수 있음)
install -m 755 /srv/django/config/installbase/lab_nginx_gen.py /usr/local/sbin/ib-lab-nginx-gen
cp /srv/django/config/deploy/systemd/ib-lab-nginx.service /etc/systemd/system/
vi /etc/systemd/system/ib-lab-nginx.service   # IB_LAB_NETWORKS·IB_LAB_DENY = local_settings.py의 LAB_RELAY_NETWORKS·LAB_RELAY_DENY
install -m 440 /srv/django/config/deploy/sudoers/ib-lab-nginx /etc/sudoers.d/ib-lab-nginx
visudo -c
mkdir -p /srv/django/lab-nginx && chown nginx:nginx /srv/django/lab-nginx && restorecon -R /srv/django/lab-nginx
systemctl daemon-reload
systemctl start ib-lab-nginx.service    # /etc/nginx/conf.d/ib-lab-web.conf 생성(장비 등록 전엔 비어 있음)
```

물리 장비와 웹 접속 IP는 LAB > 물리 장비 화면에서 등록하면 nginx 설정이 자동으로 다시 만들어집니다.

---

## 12. 정기 작업(cron)과 로그 폴더

```bash
mkdir -p /var/log/ib_warranty_update_log /srv/django/backups/db /srv/django/backups/files
chmod 777 /var/log/ib_warranty_update_log
chmod 700 /srv/django/backups/files
crontab /srv/django/config/deploy/cron/root.crontab     # 기존 root crontab이 있으면 합친다
systemctl enable --now crond
```

| 시각 | 작업 |
|---|---|
| 매 30분 | Active IQ 토큰 갱신 (`installbase/refresh_token.sh`) |
| 매 5분 | LAB vCenter 동기화 (`sync_lab_vcenter`) |
| 00:30 | 보증 기간 갱신 (`update_warranty_dates`), 오래된 로그 정리 |
| 02:15 | DB 백업 → `/srv/django/backups/db/` (14일 보관) |
| 02:25 | `private/` 백업 → `/srv/django/backups/files/` (14일 보관) |
| 05:00 | Active IQ 클러스터 동기화 (`sync_active_iq_clusters`) |
| 06:00 | Active IQ 건강 상태 동기화 (`sync_active_iq_health`) |
| 일 03:00 | 만료 세션 정리 (`clearsessions`) |

---

## 13. 외부 접속(선택)

사무실 밖(Cloudflare WARP)에서 접속하려면 cloudflared 컨테이너와 기기 승인 설정이 필요합니다. 순서는 `docs/lab/installbase-external-access-plan.md`를 따릅니다. 외부 접속은 cloudflared 컨테이너 주소로만 들어오며(`local_settings.py`의 `EXTERNAL_TUNNEL_IPS`와 `/etc/nginx/conf.d/ib-device-geo.conf`에 같은 IP), 승인된 기기(Installbase 전용 프로그램)만 통과합니다.

---

## 14. 설치 확인

```bash
systemctl is-active postgresql django nginx crond              # 모두 active
curl -sk -o /dev/null -w '%{http_code}\n' https://127.0.0.1/account/login/   # 200
sudo -u nginx /srv/django/venv/bin/python /srv/django/config/manage.py check
journalctl -u django --since '-10 min' | grep -ciE 'traceback|exception'    # 0
```

브라우저에서 `https://<서버 이름>` 접속 → 아이디·비밀번호 → Google OTP → 운영 현황 화면이 보이면 끝입니다. 이어서 확인할 것:

- 장비 상세 화면의 Active IQ 정보(토큰·동기화)
- 정기점검 > 리포트 PDF 내려받기(WeasyPrint)
- LAB > VM 목록(vCenter 계정·VMCA 인증서)

---

## 평소 운영

```bash
cd /srv/django/config
systemctl restart django                       # 코드·템플릿을 바꾼 뒤
journalctl -u django --since '-10 min'         # 오류 확인
sudo -u nginx /srv/django/venv/bin/python manage.py test   # 테스트
```

- 코드를 바꿀 때: 바꿀 파일을 `/srv/django/backups/<이름>-<시각>/`에 백업 → 복사 → `systemctl restart django` → 로그인 화면·오류 로그 확인. 되돌릴 때는 백업 파일을 같은 경로로 되돌리고 재시작합니다.
- 레포에 넣지 않는 것: `config/local_settings.py`, `installbase/access_token`·`refresh_token`, `private/`, `media/avatars/`(아바타 캐시).
