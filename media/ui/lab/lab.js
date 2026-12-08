// vCenter 작업(LabTask) 진행률을 2초마다 조회하다 끝나면 마지막 상태로 resolve한다
const labPoll = (taskUrl, id, tick) => new Promise((resolve) => {
  const step = () => fetch(taskUrl.replace('/0/', `/${id}/`), { headers: { Accept: 'application/json' } })
    .then((r) => r.json())
    .then((t) => { if (t.done) { resolve(t); return; } if (tick) tick(t); setTimeout(step, 2000); })
    .catch(() => setTimeout(step, 4000));
  step();
});

// LAB 인벤토리 검색: 이름·IP에 검색어가 들어간 VM·템플릿만 남긴다.
(() => {
  const find = document.getElementById('lbFind');
  if (!find) return;
  const box = document.getElementById('lbNodes');
  const nodes = box.querySelectorAll('[data-find]');
  const rows = [...box.children];
  // 리소스 풀은 처음엔 접혀 있고 더블클릭·Enter로 펼친다. 접힌 풀 아래(더 깊은 줄)는 숨긴다. 검색 중엔 접힘을 무시한다
  const fold = () => {
    const q = find.value.trim().toLowerCase();
    let cut = Infinity;
    rows.forEach((r) => {
      const d = r.dataset.depth === undefined ? -1 : +r.dataset.depth;
      if (d <= cut) cut = Infinity;
      const folded = cut !== Infinity;
      r.hidden = q ? (r.dataset.find !== undefined && !r.dataset.find.includes(q)) : folded;
      if (!folded && r.dataset.pool !== undefined && r.getAttribute('aria-expanded') !== 'true') cut = d;
    });
  };
  // 지금 보고 있는 VM이 들어 있는 풀은 펼쳐 둔다
  const cur = box.querySelector('[aria-current="page"][data-depth]');
  if (cur) {
    let d = +cur.dataset.depth;
    for (let i = rows.indexOf(cur) - 1; i >= 0 && d > 0; i -= 1) {
      const r = rows[i];
      if (r.dataset.pool !== undefined && +r.dataset.depth < d) { r.setAttribute('aria-expanded', 'true'); d = +r.dataset.depth; }
    }
  }
  const toggle = (p) => { p.setAttribute('aria-expanded', p.getAttribute('aria-expanded') === 'true' ? 'false' : 'true'); fold(); };
  box.addEventListener('dblclick', (e) => { const p = e.target.closest('[data-pool]'); if (p) { e.preventDefault(); toggle(p); } });
  box.addEventListener('keydown', (e) => {
    const p = e.target.closest('[data-pool]');
    if (p && (e.key === 'Enter' || e.key === ' ')) { e.preventDefault(); toggle(p); }
  });
  find.addEventListener('input', fold);
  fold();
})();

// VM 상세 바꾸기: 트리에서 VM을 누르면 페이지 이동 없이 오른쪽만 받아 바꾼다(뒤로 가기 지원)
const labDetail = (() => {
  const main = document.getElementById('lbMain');
  const tree = document.getElementById('lbNodes');
  if (!main || !tree) return null;
  const mark = (url) => {
    const path = new URL(url, location.href).pathname;
    tree.querySelectorAll('.lb-node').forEach((a) => {
      if (a.getAttribute('href') === path) a.setAttribute('aria-current', 'page'); else a.removeAttribute('aria-current');
    });
  };
  const load = (url, push) => {
    main.classList.add('loading');
    return fetch(url, { headers: { 'X-Lab-Partial': '1' } })
      .then((r) => { if (!r.ok) throw new Error(String(r.status)); return r.text(); })
      .then((html) => {
        main.innerHTML = html;
        const d = document.getElementById('lbDetail');
        if (d) {
          document.title = d.dataset.title;
          const keep = document.querySelector('input[name=moid]');  // 동기화 뒤 같은 VM으로 돌아오게
          if (keep) keep.value = d.dataset.moid;
          const dot = tree.querySelector(`.lb-node[href$="/${d.dataset.moid}/"] .pd`);
          if (dot) dot.className = `pd ${d.dataset.power}`;
        }
        if (push) history.pushState({ lab: 1 }, '', url);
        mark(url);
      })
      .catch(() => { location.href = url; })
      .finally(() => main.classList.remove('loading'));
  };
  tree.addEventListener('click', (e) => {
    const a = e.target.closest('a.lb-node');
    if (!a || e.button !== 0 || e.ctrlKey || e.metaKey || e.shiftKey) return;  // 새 탭 열기는 그대로 둔다
    e.preventDefault();
    if (a.getAttribute('aria-current') !== 'page') load(a.href, true);
  });
  window.addEventListener('popstate', () => load(location.href, false));
  return { reload: () => load(location.href, false), moid: () => (document.getElementById('lbDetail') || {}).dataset?.moid };
})();

// 전원 버튼: 확인 → 요청 → vCenter Task 진행률을 2초마다 조회 → 끝나면 오른쪽 상세만 다시 받는다
(() => {
  const csrfEl = document.querySelector('[name=csrfmiddlewaretoken]');
  if (!csrfEl || !document.getElementById('lbMain')) return;
  const csrf = csrfEl.value;
  const run = (box, btn) => {
    const status = box.closest('#lbDetail').querySelector('#lbStatus');
    const vm = labDetail ? labDetail.moid() : null;
    const say = (text, bad) => { if (!status.isConnected) return; status.textContent = text; status.style.color = bad ? '#FF8A80' : ''; };
    const buttons = box.querySelectorAll('[data-power]');
    const lock = (on) => buttons.forEach((b) => { if (on) { b.dataset.was = b.disabled; b.disabled = true; } else { b.disabled = b.dataset.was === 'true'; } });
    const finish = (guest, t) => {
      // 템플릿 변환·복제는 트리 자리가 바뀌므로 페이지를 다시 연다(복제는 새 템플릿으로)
      if ('reload' in btn.dataset) { location.href = location.pathname.replace(/\/vm\/[^/]+\/$/, `/vm/${t.vm_moid}/`); return; }
      // 다른 VM으로 옮겨 갔으면 그 화면은 건드리지 않는다
      if (!labDetail) { location.reload(); return; }
      if (labDetail.moid() === vm) setTimeout(() => labDetail.reload(), guest ? 4000 : 600);
    };
    const poll = (id, label) => labPoll(box.dataset.taskUrl, id, (t) => say(`${label} 진행 중 ${t.progress}%`)).then((t) => {
      if (t.state === 'error') { say(`${label} 실패: ${t.error}`, true); lock(false); return; }
      say(`${label} 완료`);
      finish(t.label.startsWith('Guest'), t);
    });
    const label = btn.textContent.trim();
    if (btn.dataset.confirm && !confirm(`${label}\n\n${btn.dataset.confirm}`)) return;
    const body = new URLSearchParams({ action: btn.dataset.power });
    if (btn.dataset.ask) {  // 복제해서 템플릿 만들기: 새 이름을 받는다(검사는 서버가 한다)
      const name = prompt(btn.dataset.ask, btn.dataset.askDefault || '');
      if (name === null || !name.trim()) return;
      body.set('name', name.trim());
    }
    lock(true); say(`${label} 요청 중…`);
    fetch(btn.dataset.url || box.dataset.url, { method: 'POST', headers: { 'X-CSRFToken': csrf, Accept: 'application/json' }, body })
      .then((r) => r.json().then((j) => ({ ok: r.ok, j })))
      .then(({ ok, j }) => { if (!ok) { say(j.error || '요청 실패', true); lock(false); return; } poll(j.id, label); })
      .catch(() => { say('서버와 통신하지 못했습니다.', true); lock(false); });
  };
  document.addEventListener('click', (e) => {
    const btn = e.target.closest('#lbPower [data-power]');
    if (btn && !btn.disabled) run(btn.closest('#lbPower'), btn);
  });
})();

// 설정 수정 패널: 열 때마다 서버가 vCenter에서 읽은 현재 값을 받아 오른쪽에 띄운다 → 적용 → 진행률 → 상세 다시 받기
(() => {
  const veil = document.getElementById('lbEdit');
  if (!veil) return;
  let opener = null;
  const panel = (inner) => `<section class="lb-slide" role="dialog" aria-modal="true" aria-label="설정 수정">${inner}</section>`;
  const close = () => {
    veil.hidden = true; veil.replaceChildren(); document.body.classList.remove('lb-noscroll');
    if (opener && opener.isConnected) opener.focus();
  };
  const bind = () => {
    const form = veil.querySelector('form');
    const first = veil.querySelector('input, select, button');
    if (first) first.focus();
    if (!form) return;
    const msg = form.querySelector('.lb-edit-msg');
    const csrf = form.querySelector('[name=csrfmiddlewaretoken]').value;
    const say = (t, bad) => { msg.textContent = t; msg.classList.toggle('bad', !!bad); };
    const post = (body) => fetch(form.action, { method: 'POST', headers: { 'X-CSRFToken': csrf, Accept: 'application/json' }, body })
      .then((r) => r.json().then((j) => ({ ok: r.ok, j })));
    const addDisk = form.querySelector('[data-new-disk]');
    if (addDisk) addDisk.addEventListener('click', () => {
      const row = form.querySelector('[data-new-disk-row]');
      const input = row.querySelector('input');
      row.hidden = false; input.disabled = false; input.focus(); addDisk.hidden = true;
    });
    form.querySelector('[data-tools]').addEventListener('click', (e) => {
      const b = e.currentTarget;
      b.disabled = true; say('마운트 요청 중…');
      post(new URLSearchParams({ action: 'tools' }))
        .then(({ ok, j }) => say(ok ? j.message : j.error, !ok))
        .catch(() => say('서버와 통신하지 못했습니다.', true))
        .finally(() => { b.disabled = false; });
    });
    form.addEventListener('input', (e) => { const el = form.querySelector(`[data-err="${e.target.name}"]`); if (el) el.textContent = ''; });
    form.addEventListener('submit', (e) => {
      e.preventDefault();
      form.querySelectorAll('[data-err]').forEach((el) => { el.textContent = ''; });
      const btn = form.querySelector('[type=submit]');
      const renamed = form.elements.name.value.trim() !== form.elements.name.defaultValue;
      btn.disabled = true; say('변경 요청 중…');
      post(new FormData(form))
        .then(({ ok, j }) => {
          if (!ok) {
            Object.entries(j.errors || {}).forEach(([k, m]) => { const el = form.querySelector(`[data-err="${k}"]`); if (el) el.textContent = m; });
            say(j.errors ? (j.errors.form || '입력 값을 확인하세요.') : (j.error || '요청이 실패했습니다.'), true);
            btn.disabled = false;
            return;
          }
          labPoll(veil.dataset.taskUrl, j.id, (t) => say(`설정 수정 진행 중 ${t.progress}%`)).then((t) => {
            if (t.state === 'error') { say(`설정 수정 실패: ${t.error}`, true); btn.disabled = false; return; }
            say('설정 수정 완료');
            // 이름이 바뀌면 왼쪽 목록도 바뀌어야 해서 페이지를 다시 연다
            setTimeout(() => { close(); if (renamed || !labDetail) location.reload(); else labDetail.reload(); }, 600);
          });
        })
        .catch(() => { say('서버와 통신하지 못했습니다.', true); btn.disabled = false; });
    });
  };
  const open = (btn) => {
    opener = btn;
    veil.innerHTML = panel('<p class="lb-slide-k">vCenter에서 현재 설정을 읽는 중…</p>');
    veil.hidden = false; document.body.classList.add('lb-noscroll');
    fetch(btn.dataset.editUrl)
      .then((r) => { if (!r.ok) throw new Error(String(r.status)); return r.text(); })
      .then((html) => { veil.innerHTML = html; bind(); })
      .catch(() => { veil.innerHTML = panel('<p class="lc-fail">서버와 통신하지 못했습니다.</p><div class="lb-slide-act"><button type="button" class="lb-btn big" data-edit-close>닫기</button></div>'); bind(); });
  };
  document.addEventListener('click', (e) => {
    const b = e.target.closest('[data-edit-url]');
    if (b && !b.disabled) { open(b); return; }
    if (!veil.hidden && (e.target === veil || e.target.closest('[data-edit-close]'))) close();
  });
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape' && !veil.hidden) close(); });
})();

// 접속 버튼 → OTP 창 → 서버 확인 → 열기 버튼(새 창은 브라우저 팝업 차단을 피하려고 사용자가 한 번 더 누른다)
(() => {
  const dlg = document.getElementById('lbOtp');
  const script = document.getElementById('lbScript');
  if (!dlg || !script) return;
  const csrf = document.querySelector('[name=csrfmiddlewaretoken]').value;
  const ask = dlg.querySelector('.lb-otp-ask'), ok = dlg.querySelector('.lb-otp-ok');
  const form = dlg.querySelector('form'), code = dlg.querySelector('#lbOtpCode'), err = dlg.querySelector('.lb-otp-err');
  const submit = form.querySelector('[type=submit]'), go = dlg.querySelector('[data-otp-go]');
  let cur = null, opener = null;
  // 화면 안 접속(iframe). 허용 시간이 끝나면 nginx가 iframe 안에서 postMessage로 알려 온다
  const embed = document.getElementById('lbEmbed');
  const wrap = document.querySelector('.lb');
  const openEmbed = (url, label, ip) => {
    // LAB 화면의 물리 장비 탭 안이면 바깥 탭 줄에 "웹 · 장비" 탭으로 띄운다(콘솔 탭과 같은 줄)
    const host = window.parent !== window && (() => { try { return window.parent.labTabs; } catch (_) { return null; } })();
    if (host) { host.web(ip, label, url); return; }
    if (!embed) { location.href = url; return; }
    embed.querySelector('[data-embed-title]').textContent = label;
    embed.querySelector('[data-embed-addr]').textContent = url;
    embed.querySelector('[data-embed-frame]').src = url;
    embed.hidden = false; wrap.classList.add('embedding');
    embed.scrollIntoView({ block: 'start' });
  };
  const closeEmbed = () => {
    if (!embed) return;
    embed.querySelector('[data-embed-frame]').src = 'about:blank';
    embed.hidden = true; wrap.classList.remove('embedding');
  };
  if (embed) embed.querySelector('[data-embed-close]').addEventListener('click', closeEmbed);
  window.addEventListener('message', (e) => {
    const from = new URL(e.origin);
    const port = Number(from.port);
    if (from.hostname !== location.hostname || port < 9443 || port > 9499 || !e.data || e.data.lab !== 'otp') return;
    closeEmbed();
    const b = document.querySelector(`[data-otp-open][data-target="${e.data.ip}"][data-mode="same"]`);
    if (b) show(b);
  });
  window.labReauth = (ip) => {  // 바깥 LAB 화면이 웹 탭의 허용 만료를 알려 올 때
    const b = document.querySelector(`[data-otp-open][data-target="${ip}"][data-mode="same"]`);
    if (b) { delete b.dataset.granted; show(b); }
  };
  const show = (btn) => {
    cur = btn; opener = btn;
    dlg.querySelectorAll('[data-otp-target]').forEach((el) => { el.textContent = btn.dataset.targetLabel; });
    dlg.querySelector('#lbOtpTitle').textContent = btn.dataset.otpTitle || { web: '웹(HTTPS) 접속 인증', remote: '원격 접속 인증' }[btn.dataset.otpOpen] || '접속 인증';
    cmdWrap.hidden = true; dlg.querySelector('.lb-addr').hidden = false; clearInterval(countdown);
    go.className = 'lb-btn big go-web';  // 웹 열기는 파랑, 원격은 아래 showRemote에서 청록
    ask.hidden = false; ok.hidden = true; err.textContent = ''; code.value = ''; submit.disabled = true;
    dlg.hidden = false; code.focus();
  };
  const close = () => { dlg.hidden = true; clearInterval(countdown); if (opener) opener.focus(); };
  const cmdWrap = dlg.querySelector('[data-otp-cmd-wrap]'), cmd = dlg.querySelector('[data-otp-cmd]');
  let countdown = null;
  dlg.querySelector('[data-otp-copy]').addEventListener('click', (e) => {
    navigator.clipboard.writeText(cmd.textContent).then(() => { e.target.textContent = '복사됨'; setTimeout(() => { e.target.textContent = '복사'; }, 1500); });
  });
  // 원격: 임시 포트가 열렸다. 설치 프로그램이 등록한 installbase-ssh:// · installbase-rdp:// 로 열거나 명령을 복사해 쓴다
  const showRemote = (j) => {
    const okText = dlg.querySelector('[data-otp-ok-text]');
    dlg.querySelector('[data-otp-ok-title]').textContent = '인증 완료 · 임시 포트 개방';
    // 연결 정보·복사용 명령은 보이지 않는다(설치 프로그램의 링크로 바로 연다)
    dlg.querySelector('.lb-addr').hidden = true;
    go.className = 'lb-btn big go-ssh';
    go.href = j.url; go.target = ''; go.textContent = j.proto === 'RDP' ? '원격 데스크톱 열기' : 'Windows Terminal에서 SSH 열기';
    let left = j.wait;
    const tick = () => { okText.textContent = left > 0 ? `${left}초 안에 연결하지 않으면 포트가 닫힙니다. 연결은 1개만 허용됩니다.` : '연결하지 않았다면 포트가 닫혔습니다. 다시 접속하려면 OTP 인증부터 하세요.'; left -= 1; if (left < 0) clearInterval(countdown); };
    clearInterval(countdown); tick(); countdown = setInterval(tick, 1000);
    ask.hidden = true; ok.hidden = false; go.focus();
  };
  document.addEventListener('click', (e) => { const b = e.target.closest('[data-otp-open]'); if (b) show(b); });
  dlg.querySelector('[data-otp-close]').addEventListener('click', close);
  dlg.addEventListener('click', (e) => { if (e.target === dlg) close(); });
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape' && !dlg.hidden) close(); });
  code.addEventListener('input', () => { code.value = code.value.replace(/\D/g, '').slice(0, 6); submit.disabled = code.value.length < 6; err.textContent = ''; });
  form.addEventListener('submit', (e) => {
    e.preventDefault();
    if (code.value.length < 6) return;
    submit.disabled = true;
    fetch(cur.dataset.otpUrl || script.dataset.otpUrl, { method: 'POST', headers: { 'X-CSRFToken': csrf, Accept: 'application/json' }, body: new URLSearchParams({ target: cur.dataset.target, token: code.value }) })
      .then((r) => r.json().then((j) => ({ ok: r.ok, j })))
      .then(({ ok: good, j }) => {
        if (!good) { err.textContent = j.error || '인증 실패'; code.value = ''; code.focus(); return; }
        if (cur.dataset.otpOpen === 'remote') { showRemote(j); return; }
        document.querySelectorAll(`[data-otp-open][data-target="${cur.dataset.target}"]`).forEach((b) => { b.dataset.granted = '1'; });
        dlg.querySelector('[data-otp-ok-title]').textContent = `인증 완료 · ${Math.round(j.minutes / 60)}시간 접속 허용`;
        dlg.querySelector('[data-otp-addr]').textContent = j.url;
        dlg.querySelector('[data-otp-ok-text]').textContent = '이 IP의 웹 관리 화면(System Manager, SP 등)이 열립니다. 장비 계정으로 로그인하세요. 허용 시간이 지나면 다시 OTP 인증이 필요합니다.';
        if (cur.dataset.mode === 'same') { close(); openEmbed(j.url, cur.dataset.targetLabel, cur.dataset.target); return; }
        go.href = j.url; go.textContent = cur.dataset.mode === 'new' ? '새 창에서 열기' : 'System Manager 열기';
        go.target = cur.dataset.mode === 'new' ? '_blank' : ''; go.rel = 'noopener';
        ask.hidden = true; ok.hidden = false; go.focus();
      })
      .catch(() => { err.textContent = '서버와 통신하지 못했습니다.'; })
      .finally(() => { submit.disabled = code.value.length < 6; });
  });
  go.addEventListener('click', (e) => {
    if (cur.dataset.otpOpen !== 'remote') { setTimeout(close, 100); return; }
    // 물리 장비 화면은 LAB 화면 안 iframe이라, iframe 안에서 installbase-ssh:// 를 열면 막힐 수 있다 → 바깥(최상위) 창에서 연다(VM과 같은 길)
    if (window.top !== window) { e.preventDefault(); try { window.top.location.href = go.href; } catch (_) { window.open(go.href, '_top'); } }
  });
  const auto = script.dataset.otpAuto;  // nginx가 허용 없음(401)으로 돌려보낸 경우 바로 OTP 창을 연다
  if (auto) { const b = document.querySelector(`[data-otp-open][data-target="${auto}"][data-mode="same"]`); if (b) { delete b.dataset.granted; show(b); } }
})();

// 콘솔 탭: 콘솔 접속 → LAB 화면 안에 VM별 콘솔 탭(iframe). 콘솔 안의 "연결 종료"는 postMessage로 탭을 닫는다
(() => {
  const bar = document.getElementById('lbConTabs'), panes = document.getElementById('lbConPanes');
  const body = document.querySelector('[data-pane-body="main"]');
  if (!bar || !panes || !body) return;
  const tabOf = (moid) => bar.querySelector(`[data-pane="${CSS.escape(moid)}"]`);
  const paneOf = (moid) => panes.querySelector(`[data-pane="${CSS.escape(moid)}"]`);
  // 위쪽 "가상 머신 · 물리 장비"도 페이지 이동 없이 바꾼다(물리 장비는 iframe 탭). 그래야 콘솔 탭이 살아 있다
  const nav = document.querySelectorAll('.lb-head .lb-tabs a');
  const tools = document.querySelector('.lb-head .lb-tools');
  let device = null;
  const devicePane = (url) => {
    if (!device) {
      device = document.createElement('div'); device.className = 'lb-dpane'; device.dataset.pane = 'device';
      const frame = document.createElement('iframe'); frame.src = url; frame.title = '물리 장비';
      frame.allow = 'clipboard-read; clipboard-write'; device.append(frame); panes.after(device);
    }
    return device;
  };
  const select = (key) => {
    bar.querySelectorAll('[role=tab]').forEach((t) => t.setAttribute('aria-selected', String(t.dataset.pane === key)));
    body.hidden = key !== 'main';
    if (device) device.hidden = key !== 'device';
    if (tools) tools.hidden = key === 'device';
    nav.forEach((a, i) => { if ((i === 1) === (key === 'device')) a.setAttribute('aria-current', 'page'); else a.removeAttribute('aria-current'); });
    panes.querySelectorAll('[data-pane]').forEach((p) => { p.hidden = p.dataset.pane !== key; });
    const frame = key !== 'main' && paneOf(key) && paneOf(key).querySelector('iframe');
    if (frame) frame.focus();
  };
  const remove = (moid) => {
    const t = tabOf(moid); if (!t) return;
    const wasOn = t.getAttribute('aria-selected') === 'true';
    t.remove(); paneOf(moid).remove();  // iframe가 사라지면 콘솔 화면의 pagehide가 연결을 끊는다
    bar.hidden = !panes.children.length;
    if (wasOn) select('main');
  };
  const open = (moid, label, url, kind = '콘솔') => {
    if (!tabOf(moid)) {
      const tab = document.createElement('button');
      tab.type = 'button'; tab.className = 'lb-ctab'; tab.setAttribute('role', 'tab'); tab.dataset.pane = moid;
      const name = document.createElement('span'); name.className = 'lb-one'; name.textContent = `${kind} · ${label}`;
      const x = document.createElement('span'); x.className = 'x'; x.setAttribute('role', 'button'); x.setAttribute('aria-label', `${label} ${kind} 닫기`); x.textContent = '×';
      tab.append(name, x); bar.append(tab);
      const pane = document.createElement('div'); pane.className = 'lb-cpane'; pane.dataset.pane = moid;
      const frame = document.createElement('iframe'); frame.src = url; frame.title = `${label} ${kind}`; frame.allow = 'fullscreen; clipboard-read; clipboard-write';
      pane.append(frame); panes.append(pane);
    }
    bar.hidden = false; select(moid);
  };
  document.addEventListener('click', (e) => {
    const top = e.target.closest('.lb-head .lb-tabs a');
    if (top && !(e.ctrlKey || e.metaKey || e.shiftKey || e.button)) {
      e.preventDefault();
      if (top === nav[1]) { devicePane(top.href); select('device'); } else select('main');
      return;
    }
    const a = e.target.closest('[data-console]');
    if (a && !(e.ctrlKey || e.metaKey || e.shiftKey || e.button)) {
      e.preventDefault();
      if (a.getAttribute('aria-disabled') !== 'true') open(a.dataset.console, a.dataset.consoleLabel, a.href);
      return;
    }
    const t = e.target.closest('#lbConTabs [role=tab]');
    if (!t) return;
    if (e.target.closest('.x')) remove(t.dataset.pane); else select(t.dataset.pane);
  });
  window.addEventListener('message', (e) => {
    if (e.origin !== location.origin || !e.data || e.data.lab !== 'console-close') return;
    remove(e.data.moid);
  });
  // 물리 장비 웹 접속 탭. 물리 장비 화면(iframe)이 OTP를 마친 뒤 부른다
  window.labTabs = { web: (ip, label, url) => open(`web-${ip}`, label, url, '웹') };
  // 웹 탭의 허용 시간이 끝나면 nginx 안내 화면이 postMessage로 알린다 → 탭을 닫고 물리 장비 화면에서 OTP를 다시 받는다
  window.addEventListener('message', (e) => {
    let from; try { from = new URL(e.origin); } catch (_) { return; }
    const port = Number(from.port);
    if (from.hostname !== location.hostname || port < 9443 || port > 9499 || !e.data || e.data.lab !== 'otp') return;
    remove(`web-${e.data.ip}`);
    if (!device) return;
    select('device');
    try { device.querySelector('iframe').contentWindow.labReauth(e.data.ip); } catch (_) { /* 물리 장비 화면이 아직 로딩 중 */ }
  });
})();
