"""원격(SSH·RDP) 임시 포트 중계. 접속마다 Django가 `python -I lab_relay.py ...`로 따로 띄운다(표준 라이브러리만 쓴다).

- 범위 안의 빈 포트를 잡아 그 번호를 stdout 한 줄로 알리고 백그라운드로 넘어간다(이중 fork라 좀비가 남지 않는다).
- OTP를 통과한 PC IP에서 온 첫 연결 1개만 받아 대상 IP:포트로 잇는다. 다른 IP의 연결은 바로 끊는다.
- 정해진 시간 안에 연결이 없거나, 연결이 끝나면 프로세스가 끝난다. 기록은 stderr(= django 저널)로 남긴다.
"""
import ipaddress
import os
import random
import select
import socket
import subprocess
import sys
import time

CHUNK = 65536


class RelayError(Exception):
    pass


def open_relay(client_ip, target_ip, target_port, ports, wait):
    """중계를 띄우고 열린 포트 번호를 돌려준다. ports=(시작, 끝)."""
    for ip in (client_ip, target_ip):
        if not isinstance(ipaddress.ip_address(ip), ipaddress.IPv4Address):
            raise RelayError('IPv4 주소만 중계할 수 있습니다.')
    args = [sys.executable, '-I', os.path.abspath(__file__), client_ip, target_ip, str(int(target_port)),
            str(ports[0]), str(ports[1]), str(int(wait))]
    proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, start_new_session=True)
    try:
        line, _ = proc.communicate(timeout=10)  # 포트를 알리고 곧바로 끝난다(실제 중계는 손자 프로세스)
    except subprocess.TimeoutExpired:
        proc.kill()
        raise RelayError('중계를 시작하지 못했습니다.') from None
    port = line.decode().strip()
    if proc.returncode != 0 or not port.isdigit():
        raise RelayError('남은 중계 포트가 없습니다. 잠시 뒤 다시 시도하세요.')
    return int(port)


def _log(port, msg):
    print(f'lab_relay :{port} {msg}', file=sys.stderr, flush=True)


def _bind(lo, hi):
    candidates = list(range(lo, hi + 1))
    random.shuffle(candidates)
    for port in candidates:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.bind(('0.0.0.0', port))
        except OSError:
            s.close()
            continue
        s.listen(4)
        return s, port
    return None, None


def _accept(listener, port, client_ip, wait):
    """허용한 IP의 첫 연결. 시간이 지나면 None."""
    deadline = time.monotonic() + wait
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            return None
        listener.settimeout(left)
        try:
            conn, addr = listener.accept()
        except socket.timeout:
            return None
        if addr[0] == client_ip:
            return conn
        _log(port, f'다른 IP 연결 거부 {addr[0]}')
        conn.close()


def _pipe(a, b):
    """한쪽이 끊기면 양쪽을 닫는다."""
    total = 0
    a.settimeout(None)
    socks = (a, b)
    while True:
        readable, _, _ = select.select(socks, (), ())
        for s in readable:
            data = s.recv(CHUNK)
            if not data:
                return total
            (b if s is a else a).sendall(data)
            total += len(data)


def _serve(listener, port, client_ip, target, wait):
    conn = _accept(listener, port, client_ip, wait)
    listener.close()  # 연결은 1개만
    if conn is None:
        _log(port, f'{wait}초 동안 연결 없음 · 닫음')
        return
    try:
        upstream = socket.create_connection(target, timeout=10)
    except OSError as exc:
        _log(port, f'대상 {target[0]}:{target[1]} 연결 실패: {exc}')
        conn.close()
        return
    _log(port, f'연결 {client_ip} → {target[0]}:{target[1]}')
    started = time.monotonic()
    try:
        total = _pipe(conn, upstream)
    except OSError:
        total = -1
    finally:
        conn.close()
        upstream.close()
    _log(port, f'종료 · {int(time.monotonic() - started)}초 · {total}바이트')


def main(argv):
    client_ip, target_ip, target_port, lo, hi, wait = argv
    listener, port = _bind(int(lo), int(hi))
    if listener is None:
        return 1
    if os.fork():  # 부모는 포트만 알리고 끝난다
        print(port, flush=True)
        return 0
    os.setsid()
    devnull = os.open(os.devnull, os.O_RDWR)
    os.dup2(devnull, 0)
    os.dup2(devnull, 1)
    _serve(listener, port, client_ip, (target_ip, int(target_port)), int(wait))
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
