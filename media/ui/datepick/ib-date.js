// 모든 날짜 입력칸을 flatpickr 달력으로 바꾼다. 값 형식(YYYY-MM-DD)은 그대로라 서버 쪽은 바뀌지 않는다.
(() => {
    if (!window.flatpickr) return;
    const today = () => { const d = new Date(); return new Date(d.getFullYear(), d.getMonth(), d.getDate()); };
    const live = new Set();
    const placeFixed = (inst) => {
        const box = inst.input.getBoundingClientRect(), cal = inst.calendarContainer, h = cal.offsetHeight, w = cal.offsetWidth;
        const below = box.bottom + 6 + h <= window.innerHeight || box.top < h + 6;
        Object.assign(cal.style, {position: 'fixed', right: 'auto',
            top: `${below ? box.bottom + 6 : box.top - h - 6}px`,
            left: `${Math.max(8, Math.min(box.left, window.innerWidth - w - 8))}px`});
    };
    // "10월"을 누르면 1~12월 목록을 펼쳐 바로 고른다. « »로 해를 바꾼 뒤 고를 수도 있다
    const monthGrid = (inst) => {
        const cal = inst.calendarContainer, label = cal.querySelector('.cur-month');
        const grid = document.createElement('div');
        grid.className = 'ib-fp-mgrid';
        grid.hidden = true;
        grid.innerHTML = Array.from({length: 12}, (_, m) => `<button type="button" data-m="${m}">${m + 1}월</button>`).join('');
        const ym = (d) => d && d.getFullYear() * 12 + d.getMonth();
        const mark = () => grid.querySelectorAll('button').forEach((b) => {
            const m = +b.dataset.m, key = inst.currentYear * 12 + m, min = ym(inst.config.minDate), max = ym(inst.config.maxDate);
            b.classList.toggle('on', m === inst.currentMonth);
            b.disabled = (min != null && key < min) || (max != null && key > max);
        });
        const toggle = () => { mark(); grid.hidden = !grid.hidden; label.setAttribute('aria-expanded', String(!grid.hidden)); };
        label.setAttribute('role', 'button');
        label.setAttribute('tabindex', '0');
        label.setAttribute('aria-label', '월 목록에서 고르기');
        label.addEventListener('click', toggle);
        label.addEventListener('keydown', (e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); toggle(); } });
        grid.addEventListener('click', (e) => {
            const b = e.target.closest('button[data-m]');
            if (!b || b.disabled) return;
            inst.changeMonth(+b.dataset.m - inst.currentMonth);
            grid.hidden = true;
            label.setAttribute('aria-expanded', 'false');
        });
        cal.appendChild(grid);
        inst._ibGrid = grid;
        inst._ibMark = mark;
    };
    const attach = (el) => {
        if (el._flatpickr) return;
        const dialog = el.closest('dialog');
        const fp = flatpickr(el, {
            locale: 'ko', dateFormat: 'Y-m-d', allowInput: true, disableMobile: true, monthSelectorType: 'static',
            minDate: el.min && el.min > '1900-01-01' ? el.min : null,
            maxDate: el.max && el.max < '9999-12-31' ? el.max : null,
            // 모달은 최상위 층이라 달력을 모달 안에 붙이고, 화면 기준(fixed)으로 입력칸 아래에 놓는다
            appendTo: dialog || undefined,
            onOpen: (_, __, inst) => { if (dialog) placeFixed(inst); },
            onClose: (_, __, inst) => inst._ibGrid && (inst._ibGrid.hidden = true),
            onYearChange: (_, __, inst) => inst._ibMark && inst._ibMark(),
            onReady: (_, __, inst) => {
                const foot = document.createElement('div');
                foot.className = 'ib-fp-foot';
                foot.innerHTML = '<button type="button" data-act="today">오늘</button><button type="button" data-act="clear">지우기</button>';
                foot.addEventListener('click', (e) => {
                    const act = e.target.dataset.act;
                    if (act === 'today') inst.setDate(today(), true);
                    if (act === 'clear') inst.clear();
                    if (act) inst.close();
                });
                inst.calendarContainer.appendChild(foot);
                // 연 단위 이동 버튼(« »). 달 이동(‹ ›) 바깥쪽에 둔다
                const months = inst.calendarContainer.querySelector('.flatpickr-months');
                [['prev', -1, '이전 해', 'M11 17l-5-5 5-5M18 17l-5-5 5-5'], ['next', 1, '다음 해', 'M13 7l5 5-5 5M6 7l5 5-5 5']].forEach(([side, step, label, d]) => {
                    const btn = document.createElement('button');
                    btn.type = 'button';
                    btn.className = `ib-fp-year ${side}`;
                    btn.setAttribute('aria-label', label);
                    btn.title = label;
                    btn.innerHTML = `<svg viewBox="0 0 24 24" width="16" height="16" aria-hidden="true"><path d="${d}" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/></svg>`;
                    btn.addEventListener('click', (e) => { e.stopPropagation(); inst.changeYear(inst.currentYear + step); });
                    months.appendChild(btn);
                });
                monthGrid(inst);
            },
        });
        // ESC는 달력만 닫고 모달은 그대로 둔다
        if (dialog) el.addEventListener('keydown', (e) => { if (e.key === 'Escape' && fp.isOpen) { e.preventDefault(); fp.close(); } });
        el.type = 'text';
        el.setAttribute('inputmode', 'numeric');
        el.placeholder = el.placeholder || 'YYYY-MM-DD';
        el.classList.add('ib-date');
        live.add(fp);
        return fp;
    };
    // 모달 바깥(배경)을 눌러도 열린 달력은 닫는다
    document.addEventListener('close', (e) => e.target.querySelectorAll?.('.flatpickr-input').forEach((i) => i._flatpickr?.close()), true);
    const run = () => {
        document.querySelectorAll('input[type=date]').forEach(attach);
        // 화면에서 나중에 추가되는 날짜 칸(RMA 파트 행 등)도 바꾼다
        new MutationObserver(() => {
            // 화면에서 지워진 칸의 달력은 함께 치운다
            live.forEach((fp) => { if (!fp.input.isConnected) { live.delete(fp); fp.destroy(); } });
            document.querySelectorAll('input[type=date]').forEach(attach);
        }).observe(document.body, {childList: true, subtree: true});
    };
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', run); else run();
})();
