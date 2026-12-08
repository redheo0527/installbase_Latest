'use strict';
(() => {
  const $ = (s, r = document) => r.querySelector(s);
  const $$ = (s, r = document) => [...r.querySelectorAll(s)];
  const esc = (v) => String(v ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const host = $('#ibFabric'), src = $('#ibFabricData');
  if (!host || !src) return;
  const D = JSON.parse(src.textContent);
  // 스토리지 스위치 화면: 클러스터마다 상세 구성도 데이터가 있어, 고른 클러스터 것을 D에 덮어써 그린다
  const G = D.groups; let grp = 0;
  if (G) Object.assign(D, G[0]);
  // 스위치 연결 화면도 AFX는 노드 1대씩 나눈다 (HA 쌍이어도 섀시가 따로). 노드 2 정보가 없으면 하나만.
  (D.clusters || []).forEach((c) => { c.sets = c.sets.flatMap((s) => (!s.afx ? [s] : [1, 2].filter((n) => n === 1 || s.sn[1] || s.n[1] !== 'Node 2').map((n) => ({
    ...s, single: true, node: n, n: [s.n[n - 1], ''], short: [s.short[n - 1], ''], sn: [s.sn[n - 1], ''], conn: s.conn.filter((r) => r[0] === n).map((r) => [1, ...r.slice(1)]),
  })))); });
  let ha = 0, sets = [], cl = 0;

  const nodeNo = (s, n) => (s.no[0] == null ? n + 1 : s.no[0] === s.no[1] ? s.no[0] + n : s.no[n] ?? s.no[0] + n);
  // One link is one controller port wired to one switch port. Until the port map is entered the switch end stays "?".
  function links(rows, expected, pre, i, one) {
    const base = rows.length ? rows.map((r) => ({ n: r[0] - 1, port: r[1], m: r[2] - 1, sw: r[3] }))
      : (one ? [0] : [0, 1]).flatMap((n) => expected.map((port, x) => ({ n, port, m: x % 2, sw: null })));
    return base.map((l, x) => ({ ...l, ha: i, key: `${pre}${i}-${x}`, color: pre + l.m }));
  }
  const cports = (s) => (s.cports.length ? s.cports : ['?', '?']);
  const fports = (s) => Array(s.fpn || 2).fill('?');
  const stDot = (l) => `<i class="pt st ${l.color} ${l.sw == null ? 'todo' : ''}" data-k="${l.key}" data-ha="${l.ha}" data-c="${l.color}" title="${esc(l.tip || l.port)}${D.afx && l.color[0] === 'm' ? (/^e1/.test(l.port) ? ' · HA' : ' · Cluster') : ''}">${esc(l.port)}</i>`;
  const swDot = (l) => `<i class="pt sw ${l.color} ${l.sw == null ? 'todo' : ''}" data-k="${l.key}" data-ha="${l.ha}" title="포트 ${l.sw ?? '미입력'}">${l.sw ?? '?'}</i>`;
  const swDots = (rows, m) => `<div class="sw-ports">${rows.filter((l) => l.m === m).sort((a, b) => (a.sw ?? 0) - (b.sw ?? 0)).map(swDot).join('')}</div>`;
  const key = (a, b) => `<i class="${a}"></i>${b}`;
  const own = (rows, i, n) => rows.filter((l) => l.ha === i && l.n === n).map(stDot).join('');
  const pts = (rows, i, low, one) => `<span class="ha-pts ${low ? 'low' : ''}">${(one ? [0] : [0, 1]).map((n) => `<span>${own(rows, i, n)}</span>`).join('')}</span>`;
  // 스토리지 스위치: 컨트롤러 → 스위치, 스위치 → Shelf. 포트맵이 없으면 A/B 한 줄씩 "?"로 둔다
  const blank = (ns) => ns.flatMap((n) => [0, 1].map((m) => ({ n, port: '?', m, sw: null })));
  const ctlLinks = (s, i) => (s.sconn.length ? s.sconn.map((r) => ({ n: r[0] - 1, port: r[1], m: r[2] - 1, sw: r[3] })).sort((a, b) => a.n - b.n || a.m - b.m) : blank(s.single ? [0] : [0, 1]))
    .map((l, x) => ({ ...l, ha: i, key: `s${i}-${x}`, color: 's' + l.m }));
  const span = (ps) => ps.sort((a, b) => a - b).reduce((o, p) => { const r = o.at(-1); if (r && p === r[1] + 1) r[1] = p; else o.push([p, p]); return o; }, [])
    .map(([a, b]) => (a === b ? `${a}` : `${a}-${b}`)).join(',');
  function shelfLinks(h, j) {
    const g = new Map();
    h.conn.forEach(([port, m, p]) => { const mod = port.includes('-') ? port.split('-')[0] : port; const k = `${mod}|${m}`; if (!g.has(k)) g.set(k, { port: mod, m: m - 1, ps: [], names: [] }); g.get(k).ps.push(p); g.get(k).names.push(port); });
    // 스위치 #1 쪽 점을 왼쪽에 모아 선이 덜 엇갈리게 한다
    const rows = g.size ? [...g.values()].map((x) => ({ port: x.port, m: x.m, sw: span(x.ps), tip: x.names.join(', ') })).sort((a, b) => a.m - b.m || a.port.localeCompare(b.port)) : blank([0]);
    return rows.map((l, x) => ({ ...l, n: 0, ha: D.afx ? 'all' : h.set, sh: j, key: `h${j}-${x}`, color: 's' + l.m }));
  }

  // 2노드 Switchless: 두 컨트롤러의 클러스터 포트가 서로 직접 물린다.
  function switchlessPanel(s) {
    const ports = s.cports.slice(0, 4), wires = (ports.length ? ports : [null, null]).map((p, i) => `<div class="w w${i % 2}">${p ? `<b>${esc(p)}</b>` : ''}<svg viewBox="0 0 100 8" preserveAspectRatio="none" aria-hidden="true"><line x1="0" y1="4" x2="100" y2="4" vector-effect="non-scaling-stroke"/></svg>${p ? `<b>${esc(p)}</b>` : ''}</div>`).join('');
    const node = (n) => `<div class="sless-node ${s.bad.includes(n + 1) ? 'bad' : ''}"><i></i><b>Node ${nodeNo(s, n)}</b><span>${esc(s.names[n]) || '—'}</span></div>`;
    return `<div class="sless">${s.img ? `<img class="sless-img" src="${s.img}" alt="${esc(s.model)} 전면">` : ''}<div class="sless-tx"><h3>Switchless 클러스터</h3><p>외부 스위치 없이 두 노드를 직접 연결한 구성입니다.</p></div><div class="sless-dia">${node(0)}<div class="sless-wires">${wires}</div>${node(1)}</div></div>`;
  }

  function clusterView() {
    // AFX는 HA 쌍이어도 노드마다 섀시가 따로라, 구성도에서만 노드 1대짜리 컨트롤러로 나눠 그린다 (노드 2 정보가 있을 때)
    const perNode = (s) => [1, 2].filter((n) => n === 1 || s.names[1] || s.no[1] != null).map((n) => {
      const mine = (rows) => rows.filter((r) => r[0] === n).map((r) => [1, ...r.slice(1)]);
      return { ...s, single: true, no: [s.no[n - 1], null], names: [s.names[n - 1], ''], conn: mine(s.conn), fconn: mine(s.fconn), sconn: mine(s.sconn), bad: s.bad.includes(n) ? [1] : [] };
    });
    sets = D.afx ? D.sets.flatMap((s) => (s.single ? [s] : perNode(s))) : D.sets; ha = Math.max(sets.findIndex((s) => s.pk === D.current), 0);
    const sw = D.csw, fp = D.fsw, ss = D.ssw, mixed = new Set(sets.map((s) => s.model)).size > 1;
    const sDown = ss ? sets.flatMap((s, i) => (s.sconn ? ctlLinks(s, i) : [])) : [];
    const shelves = ss ? D.shelves || [] : [], sh = shelves.flatMap(shelfLinks);
    const low = [...(fp ? sets.flatMap((s, i) => (s.fp ? links(s.fconn, fports(s), 'f', i) : [])) : []), ...sDown];
    const nodes = sets.reduce((t, s) => t + (s.single ? 1 : 2), 0), allSingle = sets.every((s) => s.single);
    const up = sw ? sets.flatMap((s, i) => links(s.conn, cports(s), 'm', i, s.single)) : [];
    const down = low;
    const card = (x, cls, rows, i) => `<a class="fab-switch ${cls} m${i}" href="/clusterswitch/${x.id}/connections/">${cls === 'fp' ? swDots(rows, i) : ''}${x.img[i] ? `<img src="${x.img[i]}" alt="${esc(x.models[i])}">` : ''}<div><b>${esc(x.names[i])}</b><span class="mono">${esc(x.sn[i])}</span></div>${cls === 'cl' ? swDots(rows, i) : ''}</a>`;
    // 포트 점이 많으면 스위치 카드를 그만큼 넓힌다 (점 22px + 간격 2px, 카드 안쪽 여백 22px)
    const wide = (...sets) => { const n = Math.max(0, ...sets.flatMap((rows) => [0, 1].map((m) => rows.filter((l) => l.m === m).length))); return n * 24 + 22 > 480 ? ` style="--sww:${n * 24 + 22}px"` : ''; };
    const row = (x, cls, cap, rows) => `<div class="fab-sw ${cls}"${wide(rows)}><p class="fab-cap">${cap}</p>${card(x, cls, rows, 0)}<span class="isl">ISL</span>${card(x, cls, rows, 1)}</div>`;
    const tiles = sets.map((s, i) => `<button type="button" class="ha" data-ha="${i}" data-pk="${s.pk}" aria-pressed="${i === ha}">${sw ? pts(up, i, false, s.single) : ''}
      <span class="ha-nn ${s.single ? 'one' : ''}">${(s.single ? [0] : [0, 1]).map((n) => `<em class="${s.bad.includes(n + 1) ? 'bad' : ''}">N${nodeNo(s, n)}</em>`).join('')}</span>
      ${s.img ? `<img src="${s.img}" alt="">` : ''}<b title="${esc(s.names[0])}">${s.single ? esc(s.names[0] || `Node ${i + 1}`) : `HA ${i + 1}`}</b><small>${esc(mixed ? s.model : s.where || s.model)}</small>${fp ? `<small>${esc(s.month)}</small>` : ''}${down.some((l) => l.ha === i) ? pts(down, i, true, s.single) : ''}</button>`).join('');
    const sCard = (i) => `<a class="fab-switch ss m${i}" href="/clusterswitch/${ss.id}/connections/">${swDots(sDown, i)}${ss.img[i] ? `<img src="${ss.img[i]}" alt="${esc(ss.models[i])}">` : ''}<div><b>${esc(ss.names[i])}</b><span class="mono">${esc(ss.sn[i])}</span></div>${swDots(sh, i)}</a>`;
    const shelfTiles = shelves.map((h, j) => `<div class="shelf" data-ha="${h.set}"><span class="ha-pts"><span>${sh.filter((l) => l.sh === j).map(stDot).join('')}</span></span>${h.img ? `<img src="${h.img}" alt="">` : ''}<b>Shelf ${esc(h.id)}</b><small>${esc(h.model)}</small></div>`).join('');
    const ssRow = ss ? `<div class="fab-sw ss"${wide(sDown, sh)}><p class="fab-cap">Storage 스위치</p>${sCard(0)}<span class="isl"></span>${sCard(1)}</div>${shelves.length ? `<div class="fab-shelves" style="--n:${shelves.length}">${shelfTiles}</div>` : '<p class="fab-none">스토리지 스위치에 연결할 Shelf가 등록되지 않았습니다.</p>'}` : '';
    const phases = []; sets.forEach((s) => { if (phases.at(-1)?.date === s.date) phases.at(-1).n++; else phases.push({ date: s.date, m: s.month, n: 1 }); });
    const steps = phases.map((p, i) => `<span style="grid-column:span ${p.n}"><b>${esc(p.m)}</b> ${i ? `+${p.n} HA` : '초기'}</span>`).join('');
    const pending = [...up, ...down, ...sh].some((l) => l.sw == null);
    host.innerHTML = `<section class="card fabric" id="fabric">${G && G.length > 1 ? `<div class="sw-chips">${G.map((c, i) => `<button type="button" class="chip" data-grp="${i}" aria-pressed="${i === grp}"><i style="background:var(--c${i % 6})"></i>${esc(c.name)}</button>`).join('')}</div>` : ''}<div class="card-head"><h2>${G ? esc(D.name) : '클러스터 구성'} <em>${nodes}노드${allSingle ? '' : ` · HA ${sets.length}`}</em></h2>${sw || fp || ss ? `<span class="fab-key">${sw ? key('m0', 'Cluster A') + key('m1', 'Cluster B') : ''}${fp ? key('f0', 'Fabric Pool A') + key('f1', 'Fabric Pool B') : ''}${ss ? key('s0', 'Storage A') + key('s1', 'Storage B') : ''}${pending ? key('todo', '포트 미입력') : ''}</span>` : ''}</div>
      ${sw ? row(sw, 'cl', 'Cluster 스위치', up) : D.switchless ? switchlessPanel(sets[0]) : G ? '' : '<p class="fab-none">등록된 클러스터 스위치가 없습니다.</p>'}${sw || fp || ss ? '<svg class="fab-lines" id="lines" aria-hidden="true"></svg>' : ''}
      ${D.switchless && !fp && !ss ? '' : `<div class="fab-ha ${sw ? '' : 'solo'}" style="--n:${sets.length}">${tiles}</div>`}${fp || ss || D.switchless ? '' : `<div class="fab-phase" style="--n:${sets.length}">${steps}</div>`}${fp ? row(fp, 'fp', 'Fabric Pool 스위치', down.filter((l) => l.color[0] === 'f')) : ''}${ssRow}</section>`;
  }

  function owners() {
    const out = {};
    D.clusters.forEach((c, x) => c.sets.forEach((s, y) => s.conn.forEach(([n, ctrl, m, p]) => { out[`${m}:${p}`] = { cl: x, set: y, name: s.n[n - 1], ctrl }; })));
    return out;
  }
  function switchView(keep) {
    const C = D.clusters[cl]; sets = C?.sets ?? []; if (!keep) ha = 0;
    const pre = D.fp ? 'f' : 'm', own_ = owners(), L = sets.flatMap((s, i) => links(s.conn, D.fp ? fports(s) : cports(s), pre, i, s.single));
    const cols = Math.ceil(D.ports / 2), zones = [];
    for (let c = 0; c < cols; c++) { const p = c * 2 + 1, z = D.isl.includes(p) ? 'ISL' : 'Zone ' + D.zones[p - 1]; if (zones.at(-1)?.z === z) zones.at(-1).n++; else zones.push({ z, n: 1 }); }
    const panel = (m) => `<div class="swpanel ${pre}${m}"><div class="sw-top"><b>Switch #${m + 1}</b><span>${esc(D.names[m])}</span></div>${D.img[m] ? `<img src="${D.img[m]}" alt="${esc(D.models[m])}">` : ''}
      <div class="ports" style="--c:${cols}">${Array.from({ length: D.ports }, (_, i) => i + 1).map((p) => { const o = own_[`${m + 1}:${p}`], isl = D.isl.includes(p), cur = o && o.cl === cl;
        return `<button type="button" class="pc ${o ? 'used' : ''} ${isl ? 'isl' : ''} ${cur ? 'cur' : ''} ${cur && o.set === ha ? 'sel' : ''}" ${o ? `data-port="${m + 1}:${p}" style="--pc:var(--c${o.cl % 6})"` : 'tabindex="-1"'} title="포트 ${p}${o ? ` · ${esc(o.name)} ${esc(o.ctrl)}` : isl ? ' · ISL' : ' · 비어 있음'}">${p}</button>`; }).join('')}</div>
      ${D.zones.some((z) => z > 1) ? `<div class="zones" style="--c:${cols}">${zones.map((z) => `<span style="grid-column:span ${z.n}">${z.z}</span>`).join('')}</div>` : ''}${swDots(L, m)}</div>`;
    const tiles = sets.map((s, i) => `<button type="button" class="ha" data-ha="${i}" aria-pressed="${i === ha}">${pts(L, i, false, s.single)}<span class="ha-nn ${s.single ? 'one' : ''}">${(s.single ? [0] : [0, 1]).map((n) => `<em>${esc(s.short[n].split(/[-_]/).at(-1))}</em>`).join('')}</span>${s.img ? `<img src="${s.img}" alt="">` : ''}<b>HA ${s.ha}${s.node ? ` · N${s.node}` : ''}</b><small>${esc(s.model)}</small></button>`).join('');
    host.innerHTML = `<section class="card fabric" id="fabric"><div class="card-head"><h2>연결 구성</h2><span>${D.fp ? 'Fabric Pool' : 'Cluster'} 스위치 · ISL ${D.isl.join(' / ')}</span></div>
      ${D.clusters.length ? `<div class="sw-chips">${D.clusters.map((c, i) => `<button type="button" class="chip" data-cl="${i}" aria-pressed="${i === cl}"><i style="background:var(--c${i % 6})"></i>${esc(c.name)} <b>${c.sets.reduce((t, s) => t + (s.single ? 1 : 2), 0)}노드</b></button>`).join('')}</div>` : ''}
      <div class="sw-panels">${panel(0)}<span class="isl">ISL</span>${panel(1)}</div>${sets.length ? `<svg class="fab-lines" id="lines" aria-hidden="true"></svg><div class="fab-ha" style="--n:${sets.length}">${tiles}</div>` : '<p class="fab-none">연결된 스토리지가 없습니다.</p>'}<div id="fabPane"></div></section>`;
    pane();
  }
  function pane() {
    const box = $('#fabPane'), s = sets[ha]; if (!box || !s) return;
    const rows = (s.single ? [0] : [0, 1]).flatMap((n) => { const c = s.conn.filter((r) => r[0] === n + 1); return c.length ? c.map((r) => [n, r[1], r[2], r[3]]) : [[n]]; });
    box.innerHTML = `<div class="fab-pane"><div class="card-head"><h2>HA ${s.ha}${s.node ? ` · Node ${s.node}` : ''}<em>${esc(s.model)}</em></h2><a class="lnk" href="/installbase/${s.pk}/">${esc(D.clusters[cl].name)}</a></div><table><thead><tr><th>노드</th><th>시리얼</th><th>컨트롤러 포트</th><th>스위치</th><th>포트</th></tr></thead><tbody>${rows.map(([n, ctrl, m, p]) => `<tr><td>${esc(s.n[n])}</td><td class="mono">${esc(s.sn[n])}</td><td>${ctrl ? `<b class="ctl m${m - 1}">${esc(ctrl)}</b>` : '<span class="todo-tag">미입력</span>'}</td><td>${m ? esc(D.names[m - 1]) : '—'}</td><td>${p ?? '—'}</td></tr>`).join('')}</tbody></table></div>`;
  }

  function draw() {
    const f = $('#fabric'), svg = $('#lines');
    if (!f || !svg || getComputedStyle(svg).display === 'none') return;
    const box = svg.getBoundingClientRect();
    svg.setAttribute('viewBox', `0 0 ${box.width} ${box.height}`);
    svg.innerHTML = $$('.pt.st', f).map((d) => {
      const t = $(`.pt.sw[data-k="${d.dataset.k}"]`, f);
      if (!t) return '';
      const a = t.getBoundingClientRect(), b = d.getBoundingClientRect(), above = a.top < b.top;
      const x0 = a.left - box.left + a.width / 2, y0 = (above ? a.bottom : a.top) - box.top;
      const x1 = b.left - box.left + b.width / 2, y1 = (above ? b.top : b.bottom) - box.top, h = (y1 - y0) * .55;
      return `<path class="${d.dataset.c} ${d.classList.contains('todo') ? 'todo' : ''}" data-ha="${d.dataset.ha}" d="M${x0.toFixed(1)} ${y0.toFixed(1)}C${x0.toFixed(1)} ${(y0 + h).toFixed(1)} ${x1.toFixed(1)} ${(y1 - h).toFixed(1)} ${x1.toFixed(1)} ${y1.toFixed(1)}"/>`;
    }).join('');
    mark();
  }
  function mark(hover) {
    $$('#lines path, #fabric .pt').forEach((p) => { const on = p.dataset.ha === 'all' || +p.dataset.ha === ha; p.classList.toggle('on', on); p.classList.toggle('near', +p.dataset.ha === hover && !on); });
  }
  function pick(i) {
    ha = i;
    $$('#fabric .ha').forEach((b) => b.setAttribute('aria-pressed', +b.dataset.ha === i));
    mark();
    if (D.sets) window.ibSelectSet?.(sets[i].pk);
    else { const own_ = owners(); $$('.pc.cur').forEach((b) => b.classList.toggle('sel', own_[b.dataset.port]?.set === i)); pane(); }
  }

  const start = () => { (D.sets ? clusterView : switchView)(); draw(); };
  host.addEventListener('click', (e) => {
    const g = e.target.closest('[data-grp]');
    if (g) { grp = +g.dataset.grp; Object.assign(D, G[grp]); clusterView(); draw(); return; }
    const chip = e.target.closest('[data-cl]');
    if (chip) { cl = +chip.dataset.cl; switchView(); draw(); return; }
    const port = e.target.closest('[data-port]');
    if (port) { const o = owners()[port.dataset.port]; if (o.cl !== cl) { cl = o.cl; ha = o.set; switchView(true); draw(); } else pick(o.set); return; }
    const t = e.target.closest('.ha');
    if (t) pick(+t.dataset.ha);
  });
  host.addEventListener('pointerover', (e) => { const t = e.target.closest?.('.ha'); mark(t ? +t.dataset.ha : undefined); });
  new ResizeObserver(draw).observe(host);
  (document.fonts?.ready ?? Promise.resolve()).then(draw);
  start();
})();
