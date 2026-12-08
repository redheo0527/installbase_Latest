// VM 생성 마법사: 5단계 입력 → 서버 검증·vCenter 작업 시작 → Task 진행률을 2초마다 조회
(() => {
  const form = document.getElementById('lcForm');
  if (!form) return;
  const work = document.getElementById('lcWork');
  const panes = [...form.querySelectorAll('[data-pane]')];
  const inds = [...document.querySelectorAll('[data-step-ind]')];
  const prev = form.querySelector('[data-prev]'), next = form.querySelector('[data-next]');
  const fail = document.getElementById('lcFail');
  const csrf = form.querySelector('[name=csrfmiddlewaretoken]').value;
  const STEP_OF = { mode: 1, template: 1, guest_id: 1, name: 1, host: 2, datastore: 2, folder: 2, pool: 2,
    cpu: 3, mem: 3, disk: 3, provisioning: 3, scsi: 3, iso: 3, network: 4, nic: 4 };
  const LAST = panes.length;
  let step = 1;

  const radio = (n) => form.querySelector(`[name="${n}"]:checked`);
  const value = (n) => { const el = form.elements[n]; return el instanceof RadioNodeList || el.type === 'radio' ? (radio(n) || {}).value || '' : el.value; };
  const label = (n) => {
    const el = form.elements[n];
    if (el instanceof HTMLSelectElement) return el.selectedOptions[0] ? el.selectedOptions[0].textContent.trim() : '';
    const r = radio(n);
    return r ? r.dataset.label || r.value : '';
  };
  const mode = () => value('mode');
  const show = (key, text) => document.querySelectorAll(`[data-show="${key}"]`).forEach((el) => { el.textContent = text; });
  const errEl = (n) => form.querySelector(`[data-err="${n}"]`);
  const setErr = (n, msg) => { const el = errEl(n); if (el) el.textContent = msg || ''; };

  // 방식에 맞지 않는 칸은 숨기고 끈다(끈 칸은 검증·제출에서 빠진다)
  const applyMode = () => {
    const m = mode();
    form.querySelectorAll('[data-only]').forEach((el) => {
      const on = el.dataset.only === m;
      el.hidden = !on;
      el.querySelectorAll('input, select').forEach((i) => { i.disabled = !on; });
    });
    document.querySelector('[data-mode-label]').textContent = m === 'iso' ? 'ISO로 새로 설치' : '템플릿에서 복제';
  };

  // 템플릿을 고르면 하드웨어 기본값을 템플릿 값에 맞춘다. 디스크는 템플릿보다 줄일 수 없다
  const pickNearest = (n, want) => {
    const opts = [...form.querySelectorAll(`[name="${n}"]`)];
    const hit = opts.find((o) => Number(o.value) >= want) || opts[opts.length - 1];
    hit.checked = true;
  };
  const applyTemplate = () => {
    const opt = form.elements.template && form.elements.template.selectedOptions[0];
    const disk = form.elements.disk;
    if (mode() !== 'tpl' || !opt) { disk.min = disk.dataset.min || disk.min; return; }
    disk.dataset.min = disk.dataset.min || disk.min;
    const tplDisk = Number(opt.dataset.disk) || Number(disk.dataset.min);
    pickNearest('cpu', Number(opt.dataset.cpu) || 1);
    pickNearest('mem', Number(opt.dataset.mem) || 1);
    disk.min = Math.max(Number(disk.dataset.min), tplDisk);
    if (Number(disk.value) < disk.min) disk.value = disk.min;
    const help = form.querySelector('[data-disk-help]');
    if (help) help.textContent = `템플릿 디스크 ${tplDisk} GB 이상`;
  };

  const summary = () => {
    show('name', value('name') || '이름 없음');
    show('cpu', value('cpu')); show('mem', value('mem')); show('disk', value('disk'));
    show('mode', mode() === 'iso' ? 'ISO로 새로 설치' : '템플릿에서 복제');
    show('host', label('host')); show('datastore', label('datastore')); show('network', label('network'));
  };

  const review = () => {
    const iso = mode() === 'iso';
    const rows = [
      ['방식', iso ? `ISO로 새로 설치 · ${label('guest_id')}` : `템플릿에서 복제 · ${label('template')}`],
      ['이름', value('name')], ['호스트', label('host')], ['데이터스토어', label('datastore')],
      ['폴더 · 리소스 풀', `${label('folder')} · ${label('pool')}`],
      ['vCPU / 메모리', `${value('cpu')} / ${value('mem')} GB`],
      ['디스크', iso ? `${value('disk')} GB · ${label('provisioning')} · ${label('scsi')}` : `${value('disk')} GB · 템플릿 형식`],
    ];
    if (iso) rows.push(['ISO', label('iso')]);
    rows.push(['네트워크', iso ? `${label('network')} · ${label('nic')}` : label('network')],
      ['호스트명 · IP', '부팅 후 직접 설정'], ['생성 후 전원', form.elements.power_on.checked ? '켜기' : '꺼진 상태 유지']);
    const box = document.getElementById('lcReview');
    box.replaceChildren(...rows.map(([k, v]) => {
      const row = document.createElement('div');
      const a = document.createElement('span'); a.textContent = k;
      const b = document.createElement('span'); b.textContent = v; b.className = 'mono';
      row.append(a, b);
      return row;
    }));
  };

  const go = (n, focus = true) => {
    step = n;
    panes.forEach((p) => { p.hidden = Number(p.dataset.pane) !== step; });
    inds.forEach((li) => {
      const k = Number(li.dataset.stepInd);
      li.className = k < step ? 'done' : k === step ? 'cur' : '';
      li.querySelector('.n').textContent = k < step ? '✓' : String(k);
      if (k === step) li.setAttribute('aria-current', 'step'); else li.removeAttribute('aria-current');
    });
    prev.disabled = step === 1;
    next.textContent = step === LAST ? 'VM 생성' : '다음';
    next.classList.toggle('accent', step === LAST); next.classList.toggle('lc-dark', step !== LAST);
    if (step === LAST) review();
    const h = panes[step - 1].querySelector('h2');
    if (focus && h) { h.tabIndex = -1; h.focus({ preventScroll: true }); }
  };

  // 현재 단계 칸만 브라우저 규칙(required·pattern·min/max)으로 먼저 본다. 최종 판단은 서버가 한다
  const checkStep = () => {
    let first = null;
    panes[step - 1].querySelectorAll('input, select').forEach((el) => {
      if (el.disabled || !el.name) return;
      const ok = el.checkValidity();
      if (el.type === 'radio' && !el.checked) return;  // 같은 이름 라디오는 하나만 본다
      setErr(el.name, ok ? '' : el.dataset.msg || el.validationMessage);
      if (!ok && !first) first = el;
    });
    panes[step - 1].querySelectorAll('[type=radio][required]').forEach((el) => {
      if (!el.disabled && !radio(el.name)) { setErr(el.name, el.dataset.msg || '하나를 고르세요.'); first = first || el; }
    });
    if (first) first.focus();
    return !first;
  };

  const showErrors = (errors) => {
    form.querySelectorAll('[data-err]').forEach((el) => { el.textContent = ''; });
    let to = LAST;
    Object.entries(errors).forEach(([k, msg]) => { setErr(k, msg); to = Math.min(to, STEP_OF[k] || LAST); });
    go(to);
  };

  // ── 진행 화면 ──
  const W = (k) => work.querySelector(`[data-work-${k}]`);
  const working = (on) => { work.hidden = !on; form.hidden = on; };
  const progress = (pct) => { W('bar').style.width = `${pct}%`; W('bar').parentElement.setAttribute('aria-valuenow', pct); };
  const startWork = (task, name) => {
    working(true);
    W('title').textContent = `${name} 생성 중`;
    W('step').textContent = `✓ vCenter 작업 시작 · ${task.label}`;
    W('where').textContent = `· ${label('host')} · ${label('datastore')}`;
    W('hw').textContent = `· 하드웨어 ${value('cpu')} vCPU / ${value('mem')} GB / 디스크 ${value('disk')} GB`;
    W('spin').removeAttribute('hidden'); W('error').hidden = true; W('open').hidden = true; W('retry').hidden = true;
    progress(task.progress || 0);
    work.scrollIntoView({ block: 'start' });
    poll(task.id, name);
  };
  const poll = (id, name) => {
    fetch(form.dataset.taskUrl.replace('/0/', `/${id}/`), { headers: { Accept: 'application/json' } })
      .then((r) => r.json())
      .then((t) => {
        progress(t.progress);
        if (!t.done) { W('step').textContent = `✓ vCenter 작업 진행 중 · ${t.label} ${t.progress}%`; setTimeout(() => poll(id, name), 2000); return; }
        W('spin').setAttribute('hidden', '');  // SVG에는 hidden 속성 값(프로퍼티)이 없다
        if (t.state === 'error') {
          W('title').textContent = `${name} 생성 실패`;
          W('error').textContent = t.error || 'vCenter 작업이 실패했습니다.'; W('error').hidden = false; W('retry').hidden = false;
          return;
        }
        W('title').textContent = `${name} 생성 완료`;
        W('step').textContent = `✓ vCenter 작업 완료 · ${t.label}`;
        if (t.error) { W('error').textContent = t.error; W('error').hidden = false; }  // 만들었지만 전원 켜기 실패 등
        W('open').href = form.dataset.vmUrl.replace('MOID', t.vm_moid); W('open').hidden = false; W('open').focus();
      })
      .catch(() => setTimeout(() => poll(id, name), 4000));
  };
  W('again').addEventListener('click', () => { form.elements.name.value = ''; working(false); summary(); go(1); });
  W('retry').addEventListener('click', () => { working(false); go(LAST); });

  const submit = () => {
    fail.hidden = true; next.disabled = true; next.textContent = '요청 중…';
    const name = value('name');
    fetch(form.action, { method: 'POST', headers: { 'X-CSRFToken': csrf, Accept: 'application/json' }, body: new FormData(form) })
      .then((r) => r.json().then((j) => ({ ok: r.ok, j })))
      .then(({ ok, j }) => {
        if (ok) { startWork(j, name); return; }
        if (j.errors) { showErrors(j.errors); return; }
        fail.textContent = j.error || '요청이 실패했습니다.'; fail.hidden = false;
      })
      .catch(() => { fail.textContent = '서버와 통신하지 못했습니다.'; fail.hidden = false; })
      .finally(() => { next.disabled = false; next.textContent = step === LAST ? 'VM 생성' : '다음'; });
  };

  next.addEventListener('click', () => {
    if (step === LAST) { submit(); return; }
    if (checkStep()) go(step + 1);
  });
  prev.addEventListener('click', () => { if (step > 1) go(step - 1); });
  form.addEventListener('submit', (e) => { e.preventDefault(); next.click(); });
  form.addEventListener('change', (e) => {
    if (e.target.name === 'mode') { applyMode(); applyTemplate(); }
    if (e.target.name === 'template') applyTemplate();
    summary();
  });
  // 오류 문구는 입력하는 순간 지운다. blur(change) 때 지우면 화면이 밀려 '다음' 클릭이 빗나간다
  form.addEventListener('input', (e) => { if (e.target.name) setErr(e.target.name, ''); summary(); });

  applyMode(); applyTemplate(); summary(); go(1, false);
})();
