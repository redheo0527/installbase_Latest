'use strict';
// 시안의 움직임을 서버 렌더링 페이지에 적용한다. 스크립트가 실패해도 내용은 그대로 보인다.
(() => {
  const reduced = matchMedia('(prefers-reduced-motion: reduce)').matches;
  const root = document.documentElement;
  const $ = (q, r = document) => r.querySelector(q);
  const $$ = (q, r = document) => [...r.querySelectorAll(q)];
  const store = { get(k) { try { return sessionStorage.getItem(k); } catch { return null; } }, set(k, v) { try { sessionStorage.setItem(k, v); } catch { /* 저장 불가 시 이동 모션만 생략 */ } } };
  const esc = (v) => String(v ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

  function navPill() {
    const nav = $('.ib-nav'), cur = nav && $('a[aria-current]', nav);
    if (!cur) return;
    const pill = document.createElement('span');
    pill.className = 'ib-nav-pill'; pill.setAttribute('aria-hidden', 'true');
    pill.style.transform = `translateY(${cur.offsetTop}px)`;
    nav.prepend(pill); nav.classList.add('has-pill');
    const prev = store.get('ibNavTop');
    store.set('ibNavTop', cur.offsetTop);
    if (reduced || prev === null || +prev === cur.offsetTop) return;
    pill.style.transition = 'none'; pill.style.transform = `translateY(${prev}px)`;
    void pill.offsetWidth; pill.style.transition = ''; pill.style.transform = `translateY(${cur.offsetTop}px)`;
  }

  // 장비 벽이 포인터 쪽으로 관성을 두고 기운다.
  function tilt() {
    const walls = $$('.ib-wall-in'), arts = $$('.ib-phero .art');
    if (reduced || !(walls.length + arts.length)) return;
    let raf = 0, tx = 0, ty = 0, cx = 0, cy = 0;
    const spring = () => {
      cx += (tx - cx) * 0.08; cy += (ty - cy) * 0.08;
      walls.forEach((w) => { w.style.transform = `rotateY(${-20 + cx * 9}deg) rotateX(${6 - cy * 6}deg)`; });
      arts.forEach((a) => { a.style.transform = `translateY(-50%) perspective(900px) rotateY(${-16 + cx * 10}deg) rotateX(${-cy * 5}deg) translateX(${cx * 12}px)`; });
      raf = Math.abs(tx - cx) + Math.abs(ty - cy) > 0.001 ? requestAnimationFrame(spring) : 0;
    };
    document.addEventListener('pointermove', (e) => {
      if (e.pointerType !== 'mouse') return;
      tx = e.clientX / innerWidth - 0.5; ty = e.clientY / innerHeight - 0.5;
      if (!raf) raf = requestAnimationFrame(spring);
    }, { passive: true });
  }

  function count(node) {
    const to = Number(node.nodeValue);
    if (reduced || !Number.isFinite(to) || to === 0) return;
    const t0 = performance.now();
    node.nodeValue = 0;
    (function tick(t) {
      const p = Math.min(1, (t - t0) / 640), e = 1 - (1 - p) ** 4;
      node.nodeValue = Math.round(to * e);
      if (p < 1) requestAnimationFrame(tick);
    })(t0);
  }

  // 등장: 첫 화면은 순서대로, 아래쪽은 스크롤로 들어올 때.
  function reveal() {
    const scroller = $('.ib-scroll');
    if (!scroller) return;
    const blocks = $$('.ib-hero, .ib-phero, .ib-tools, .ib-kpi, .ib-fab, .ib-g-cl > *, .ib-tabs, .ib-g-maps > *, .ib-g-work > *, .ib-fcard, .ib-tabpanel:not([hidden]) > .ib-card, .ib-page > .ib-card, .rack-cluster-legend, .rack-column, .ib-devices, .ib-savebar, .ib-swfacts');
    const rows = $$('.ib-table tbody tr[data-href], .ib-table tbody tr[data-drawer], .main-row');
    const items = [...blocks.filter((b) => !blocks.some((p) => p !== b && p.contains(b))), ...rows];
    const fold = scroller.getBoundingClientRect().bottom;
    let first = 0;
    const play = (el, delay) => {
      el.style.setProperty('--d', `${delay}ms`);
      el.classList.remove('ib-pending'); el.classList.add('ib-in');
      el.addEventListener('animationend', () => { el.classList.remove('ib-in'); el.style.removeProperty('--d'); }, { once: true });
    };
    const io = 'IntersectionObserver' in window ? new IntersectionObserver((list) => {
      let n = 0;
      list.filter((x) => x.isIntersecting).forEach((x) => { play(x.target, n++ * 40); io.unobserve(x.target); });
    }, { root: scroller, rootMargin: '0px 0px -6% 0px' }) : null;
    // 위치를 먼저 모두 읽고 나서 스타일을 쓴다. 번갈아 하면 요소마다 화면 배치를 다시 계산한다.
    const tops = items.map((el) => el.getBoundingClientRect().top);
    items.forEach((el, i) => {
      if (tops[i] < fold - 24 || !io) { play(el, Math.min(first++, 14) * (el.tagName === 'TR' ? 26 : 48)); return; }
      el.classList.add('ib-pending'); io.observe(el);
    });
    setTimeout(() => $$('.ib-pending').forEach((el) => { if (el.getBoundingClientRect().top < fold) play(el, 0); }), 2500);
    $$('.ib-bars .track i').forEach((el, i) => el.style.setProperty('--i', i));
    $$('.ib-flow').forEach((row, r) => $$('i', row).forEach((el, i) => el.style.setProperty('--i', r * 2 + i)));
    $$('.ib-kpi .val, .ib-chip b, .ib-facts dd').forEach((el) => { const n = el.firstChild; if (n?.nodeType === 3) count(n); });
  }

  // 탭 밑줄이 선택한 탭으로 미끄러진다.
  function tabs() {
    $$('.ib-tabs').forEach((bar) => {
      const ink = document.createElement('span'); ink.className = 'ib-tab-ink'; ink.setAttribute('aria-hidden', 'true');
      bar.append(ink); bar.classList.add('has-ink');
      const place = () => {
        const t = $('[aria-selected="true"]', bar);
        if (!t) return;
        ink.style.width = `${t.offsetWidth}px`; ink.style.transform = `translateX(${t.offsetLeft}px)`;
      };
      place(); document.fonts?.ready.then(place);
      bar.addEventListener('click', () => requestAnimationFrame(place));
      addEventListener('resize', place);
    });
  }

  // 이슈·RMA 행을 누르면 오른쪽에서 상세가 밀려온다.
  function drawer() {
    const rows = $$('tr[data-drawer]');
    if (!rows.length) return;
    const box = document.createElement('aside'), scrim = document.createElement('div');
    box.className = 'ib-drawer'; box.tabIndex = -1; box.setAttribute('aria-label', '상세 정보');
    scrim.className = 'ib-scrim';
    document.body.append(scrim, box);
    let open = null, back = null;
    const close = () => {
      box.classList.remove('open'); scrim.classList.remove('open');
      open?.removeAttribute('aria-selected'); open = null; back?.focus?.({ preventScroll: true });
    };
    const show = (row) => {
      const swap = !!open;
      open?.removeAttribute('aria-selected');
      open = row; row.setAttribute('aria-selected', 'true');
      box.replaceChildren($('template', row).content.cloneNode(true));
      const x = document.createElement('button');
      x.type = 'button'; x.className = 'ib-drawer-x'; x.setAttribute('aria-label', '닫기'); x.innerHTML = '<i class="fa-solid fa-xmark" aria-hidden="true"></i>';
      x.addEventListener('click', close); box.prepend(x);
      $$('.d-sec', box).forEach((s, i) => s.style.setProperty('--i', i));
      if (swap) { box.classList.remove('swap'); void box.offsetWidth; box.classList.add('swap'); }
      box.classList.add('open'); scrim.classList.add('open');
      if (!swap) { back = row.querySelector('a, button'); box.focus({ preventScroll: true }); }
    };
    document.addEventListener('click', (e) => {
      if (e.target.closest('a, button, input, select, textarea, form, .ib-drawer')) return;
      const row = e.target.closest('tr[data-drawer]');
      if (row) { if (row === open) close(); else show(row); }
    });
    scrim.addEventListener('click', close);
    document.addEventListener('keydown', (e) => { if (e.key === 'Escape' && open) close(); });
  }

  // Rack: 목록에 올리면 해당 장비가 전면도에서 튀어나온다.
  function rackLink() {
    $$('.ib-devlist li[data-placement]').forEach((li) => {
      const dev = () => $(`.rack-device[data-placement-id="${li.dataset.placement}"]`);
      li.addEventListener('pointerenter', () => dev()?.classList.add('hot'));
      li.addEventListener('pointerleave', () => dev()?.classList.remove('hot'));
    });
  }

  function start() {
    navPill(); tilt(); tabs(); drawer(); rackLink();
    const go = () => requestAnimationFrame(() => requestAnimationFrame(() => {
      reveal();
      root.classList.remove('ib-wait');
    }));
    go();
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start); else start();
})();
