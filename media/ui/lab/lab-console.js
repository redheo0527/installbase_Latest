// 웹 콘솔: OTP → 서버가 vCenter에서 일회용 WebMKS 티켓을 받아 wss 주소를 준다 → WMKS로 연결. 재연결도 OTP부터 다시
(() => {
  const script = document.getElementById('lnScript');
  // LAB 화면의 콘솔 탭(iframe) 안이면 "연결 종료"·뒤로는 탭을 닫는다
  const embedded = window.parent !== window;
  if (embedded) {
    document.querySelectorAll('[data-end]').forEach((a) => a.addEventListener('click', (e) => {
      e.preventDefault();
      window.parent.postMessage({ lab: 'console-close', moid: script.dataset.moid }, location.origin);
    }));
  }
  if (script.hasAttribute('data-refused')) return;
  const $id = (id) => document.getElementById(id);
  const state = $id('lnState'), msg = $id('lnMsg'), last = $id('lnLast'), clock = $id('lnTime');
  const btn = (k) => document.querySelector(`[data-${k}]`);
  const dlg = $id('lbOtp');
  const form = dlg.querySelector('form'), code = dlg.querySelector('#lbOtpCode'), err = dlg.querySelector('.lb-otp-err');
  const submit = form.querySelector('[type=submit]');
  const csrf = document.querySelector('[name=csrfmiddlewaretoken]').value;
  let wmks = null, started = 0, timer = null;

  const setState = (key, label) => { state.dataset.state = key; state.querySelector('[data-state-label]').textContent = label; };
  const say = (title, sub) => {
    msg.replaceChildren();
    const b = document.createElement('b'); b.textContent = title; msg.append(b);
    if (sub) { const s = document.createElement('span'); s.textContent = sub; msg.append(s); }
    msg.hidden = false;
  };
  const live = (on) => { btn('cad').disabled = !on; btn('full').disabled = !on; };
  const tick = () => {
    const s = Math.floor((Date.now() - started) / 1000);
    clock.textContent = [s / 3600, (s % 3600) / 60, s % 60].map((n) => String(Math.floor(n)).padStart(2, '0')).join(':');
  };

  const onState = (e, data) => {
    const c = WMKS.CONST.ConnectionState;
    if (data.state === c.CONNECTED) {
      setState('on', '연결됨'); msg.hidden = true; live(true);
      started = Date.now(); clearInterval(timer); timer = setInterval(tick, 1000); tick();
    } else if (data.state === c.CONNECTING) {
      setState('wait', '연결 중'); say('콘솔에 연결하는 중');
    } else {
      setState('off', '연결 끊김'); live(false); clearInterval(timer);
      say('콘솔 연결이 끊겼습니다', '다시 접속하려면 재연결을 누르고 OTP를 입력하세요');
    }
  };
  const connect = (url) => {
    if (!wmks) {
      wmks = WMKS.createWMKS('lnScreen', { rescale: true, changeResolution: false, position: WMKS.CONST.Position.CENTER, keyboardLayoutId: 'en-US' })
        .register(WMKS.CONST.Events.CONNECTION_STATE_CHANGE, onState)
        .register(WMKS.CONST.Events.ERROR, () => { last.textContent = '콘솔 연결 오류'; });
    }
    wmks.connect(url);
  };

  // OTP 창 (lab.css의 lb-overlay · lb-dialog 모양을 그대로 쓴다)
  const showOtp = () => {
    dlg.querySelectorAll('[data-otp-target]').forEach((el) => { el.textContent = script.dataset.target; });
    dlg.querySelector('#lbOtpTitle').textContent = '콘솔 접속 인증';
    err.textContent = ''; code.value = ''; submit.disabled = true;
    dlg.hidden = false; code.focus();
  };
  const closeOtp = () => { dlg.hidden = true; btn('reconnect').focus(); };
  dlg.querySelector('[data-otp-close]').addEventListener('click', closeOtp);
  dlg.addEventListener('click', (e) => { if (e.target === dlg) closeOtp(); });
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape' && !dlg.hidden) closeOtp(); });
  code.addEventListener('input', () => { code.value = code.value.replace(/\D/g, '').slice(0, 6); submit.disabled = code.value.length < 6; err.textContent = ''; });
  form.addEventListener('submit', (e) => {
    e.preventDefault();
    if (code.value.length < 6) return;
    submit.disabled = true;
    fetch(script.dataset.ticketUrl, { method: 'POST', headers: { 'X-CSRFToken': csrf, Accept: 'application/json' }, body: new URLSearchParams({ token: code.value }) })
      .then((r) => r.json().then((j) => ({ ok: r.ok, j })))
      .then(({ ok, j }) => {
        if (!ok) { err.textContent = j.error || '인증 실패'; code.value = ''; code.focus(); return; }
        dlg.hidden = true;
        connect(j.url);
      })
      .catch(() => { err.textContent = '서버와 통신하지 못했습니다.'; })
      .finally(() => { submit.disabled = code.value.length < 6; });
  });

  btn('reconnect').addEventListener('click', () => {
    if (wmks && wmks.getConnectionState() !== WMKS.CONST.ConnectionState.DISCONNECTED) wmks.disconnect();
    setState('wait', '재연결 대기'); say('새 콘솔 티켓으로 다시 연결합니다', '재연결도 OTP 인증 후 진행됩니다');
    showOtp();
  });
  btn('cad').addEventListener('click', () => { wmks.sendCAD(); last.textContent = 'Ctrl+Alt+Del 전송됨'; });
  btn('full').addEventListener('click', () => { if (wmks.canFullScreen()) wmks.enterFullScreen(); });
  window.addEventListener('pagehide', () => { if (wmks) wmks.disconnect(); });
  // 탭을 오가면 iframe 크기가 0 ↔ 화면 크기로 바뀐다. 다시 보일 때 화면 배율을 맞춘다
  window.addEventListener('resize', () => { if (wmks && wmks.getConnectionState() === WMKS.CONST.ConnectionState.CONNECTED) wmks.updateScreen(); });

  showOtp();
})();
