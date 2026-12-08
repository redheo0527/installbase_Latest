/* Rack information drawers and local PNG downloads. */
function createRackColumn(rack, editing) {
  const column = document.createElement('div');
  column.className = 'rack-column'; column.dataset.rackColumn = rack.id;
  const panel = document.createElement('article'); panel.className = 'rack-panel'; panel.dataset.panelRackId = rack.id;
  const header = document.createElement('div'); header.className = 'rack-panel-header';
  const heading = document.createElement('div'), title = document.createElement('h3'), description = document.createElement('p');
  title.className = 'text-xl font-black';
  if (editing) {
    const editService = document.createElement('button'); editService.type = 'button'; editService.className = 'edit-rack-service';
    editService.dataset.rackId = rack.id; editService.textContent = '수정'; editService.setAttribute('aria-label', rack.service_name + ' 서비스명 수정');
    const serviceLabel = document.createElement('span'); serviceLabel.className = 'rack-service-label'; serviceLabel.textContent = rack.service_name;
    title.append(editService, serviceLabel);
  } else {
    const serviceLabel = document.createElement('span'); serviceLabel.className = 'rack-service-label'; serviceLabel.textContent = rack.service_name;
    title.appendChild(serviceLabel);
  }
  description.className = 'rack-panel-meta text-xs text-slate-400';
  if (editing) {
    const editNumber = document.createElement('button'); editNumber.type = 'button'; editNumber.className = 'edit-rack-number';
    editNumber.dataset.rackId = rack.id; editNumber.textContent = '수정'; editNumber.setAttribute('aria-label', rack.space_number + ' 랙 번호 수정');
    const numberLabel = document.createElement('span'); numberLabel.className = 'rack-space-label'; numberLabel.textContent = rack.space_number;
    description.append(editNumber, numberLabel);
  } else {
    const numberLabel = document.createElement('span'); numberLabel.className = 'rack-space-label'; numberLabel.textContent = rack.space_number;
    description.appendChild(numberLabel);
  }
  const metadata = document.createElement('span'); metadata.textContent = `· ${rack.floor} · ${rack.rack_type}`; description.appendChild(metadata);
  heading.append(title, description);
  const height = document.createElement('span'); height.className = 'rack-height-label'; height.textContent = rack.total_u + 'U';
  if (editing) {
    const heightControl = document.createElement('div'); heightControl.className = 'rack-height-control';
    const editHeight = document.createElement('button'); editHeight.type = 'button'; editHeight.className = 'edit-rack-height';
    editHeight.dataset.rackId = rack.id; editHeight.textContent = '수정'; editHeight.setAttribute('aria-label', rack.space_number + ' 랙 높이 수정');
    heightControl.append(editHeight, height); header.append(heading, heightControl);
  } else {
    header.append(heading, height);
  }
  if (editing) {
    const remove = document.createElement('button'); remove.type = 'button'; remove.className = 'remove-rack text-sm font-bold text-rose-300';
    remove.dataset.rackId = rack.id; remove.textContent = '랙 삭제'; header.appendChild(remove);
  }
  const actions = document.createElement('div'); actions.className = 'rack-panel-actions';
  const toggle = document.createElement('button'); toggle.type = 'button'; toggle.className = 'rack-info-toggle'; toggle.textContent = '정보 펼치기';
  toggle.setAttribute('aria-expanded', 'false'); toggle.setAttribute('aria-controls', 'rack-info-' + rack.id);
  const save = document.createElement('button'); save.type = 'button'; save.className = 'rack-image-save'; save.textContent = '사진 저장';
  if (editing) {
    const previous = document.createElement('button'); previous.type = 'button'; previous.className = 'move-rack move-rack-left';
    previous.dataset.rackId = rack.id; previous.dataset.direction = '-1'; previous.textContent = '← 랙 이동'; previous.setAttribute('aria-label', rack.space_number + ' 랙을 왼쪽으로 이동');
    const next = document.createElement('button'); next.type = 'button'; next.className = 'move-rack move-rack-right';
    next.dataset.rackId = rack.id; next.dataset.direction = '1'; next.textContent = '랙 이동 →'; next.setAttribute('aria-label', rack.space_number + ' 랙을 오른쪽으로 이동');
    actions.append(previous, next);
  }
  actions.append(toggle, save);
  const grid = document.createElement('div'); grid.className = 'rack-grid'; grid.id = 'rack-grid-' + rack.id; grid.dataset.rackId = rack.id;
  const labels = document.createElement('div'), slots = document.createElement('div'); labels.className = 'rack-labels'; slots.className = 'rack-slots';
  grid.append(labels, slots); panel.append(header, actions, grid);
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg'); svg.classList.add('rack-connectors'); svg.setAttribute('aria-hidden', 'true');
  const details = document.createElement('div'); details.className = 'rack-details'; details.id = 'rack-info-' + rack.id;
  details.setAttribute('role', 'region'); details.setAttribute('aria-label', rack.space_number + ' 장비 정보');
  column.append(panel, svg, details);
  return column;
}

class RackDiagramInteractions {
  constructor(strip) {
    this.strip = strip; this.entries = new Map(); this.busy = false; this.frame = null; this.pointer = null;
    this.draggedUntil = 0;
    strip.addEventListener('pointerdown', event => { this.pointer = {x: event.clientX, y: event.clientY}; }, true);
    strip.addEventListener('pointerup', event => {
      if (this.pointer && Math.hypot(event.clientX - this.pointer.x, event.clientY - this.pointer.y) > 5) this.draggedUntil = performance.now() + 350;
      this.pointer = null;
    }, true);
    strip.addEventListener('click', event => {
      const column = event.target.closest('.rack-column');
      if (!column || this.busy) return;
      if (event.target.closest('.rack-image-save')) { this.download([column]); return; }
      if (event.target.closest('.rack-info-toggle')) { this.toggle(column); return; }
      if (event.target.closest('button, a, input, select, textarea') || !event.target.closest('.rack-panel')) return;
      if (performance.now() > this.draggedUntil) this.toggle(column);
    });
    const saveAll = document.getElementById('saveAllRackImage');
    if (saveAll) saveAll.addEventListener('click', () => this.download([...this.entries.values()].map(entry => entry.column)));
    this.observer = new ResizeObserver(() => this.schedule());
    this.strip.addEventListener('rack:layout', () => this.schedule());
    this.observer.observe(strip);
    if (document.fonts) document.fonts.ready.then(() => this.schedule());
  }

  update(grids, placements, itemFor) {
    this.entries.clear();
    // 카드 배경은 HA 쌍(컨트롤러 장비) 단위로 색을 준다. 컨트롤러는 자기 장비, Shelf는 연결된 컨트롤러를 따른다.
    const haKey = (placement, item) => item.item_type === 'asset' ? (placement.item_id ?? item.id)
      : item.item_type === 'shelf' ? (placement.controller_id ?? item.controller_id) : null;
    const haColors = new Map(), haPalette = ['#F2762E', '#2DB7A3', '#D2558F', '#C9A227', '#6F7FF5', '#5DAE5B', '#8E6CE0', '#4FA3E0'];
    for (const placement of placements) {
      const key = haKey(placement, itemFor(placement));
      if (key != null && !haColors.has(String(key))) {
        const index = haColors.size;
        haColors.set(String(key), haPalette[index] || `hsl(${(index * 137.508 + 20) % 360} 55% 58%)`);
      }
    }
    for (const {rack, grid} of grids.values()) {
      const column = grid.closest('.rack-column'), details = column.querySelector('.rack-details');
      details.replaceChildren();
      const rows = placements.filter(item => Number(item.rack_id) === Number(rack.id))
        .sort((a, b) => Number(b.start_u) - Number(a.start_u)).map(placement => {
          const item = itemFor(placement), card = document.createElement('article'); card.className = 'rack-info-card';
          card.dataset.placementId = placement.id;
          const cluster = rackClusterName(item), color = rackClusterColors.get(cluster) || '#94a3b8';
          card.style.setProperty('--card-color', color);
          const haColor = haColors.get(String(haKey(placement, item)));
          if (haColor) card.style.setProperty('--ha-color', haColor);
          const title = document.createElement('h4');
          if (placement.item_type === 'asset') title.textContent = item.cluster || item.label || 'Controller';
          else if (placement.item_type === 'shelf') title.textContent = 'Shelf';
          else title.textContent = placement.item_type === 'blank' ? (placement.note || 'Blank') : item.label || 'Blank';  // Blank는 제목이 곧 메모
          const information = item.details || [['모델', item.model], ['클러스터', cluster], ['시리얼 번호', item.serial]];
          const populatedInformation = information.filter(([, value]) => (
            value !== null && value !== undefined && String(value).trim() !== ''
          ));
          if (placement.item_type === 'shelf') {
            card.classList.add('rack-info-card-shelf');
            const table = document.createElement('table'); table.className = 'rack-shelf-info-table';
            const head = document.createElement('thead'), headRow = document.createElement('tr');
            const body = document.createElement('tbody'), valueRow = document.createElement('tr');
            for (const [label, value] of populatedInformation) {
              const th = document.createElement('th'), td = document.createElement('td');
              th.scope = 'col'; th.textContent = label;
              td.textContent = value; td.title = String(value);
              headRow.appendChild(th); valueRow.appendChild(td);
            }
            head.appendChild(headRow); body.appendChild(valueRow); table.append(head, body);
            card.append(title, table);
          } else {
            const list = document.createElement('dl');
            for (const [label, value] of populatedInformation) {
              const dt = document.createElement('dt'), dd = document.createElement('dd'); dt.textContent = label; dd.textContent = value;
              list.append(dt, dd);
            }
            card.append(title, list);
          }
          details.appendChild(card);
          return {placement, item, card, color};
        });
      if (!rows.length) {
        const empty = document.createElement('article'); empty.className = 'rack-info-card'; empty.textContent = '배치된 장비가 없습니다.'; empty.style.top = '70px'; details.appendChild(empty);
      }
      this.entries.set(String(rack.id), {rack, grid, column, rows});
    }
    const saveAll = document.getElementById('saveAllRackImage');
    if (saveAll) saveAll.hidden = this.entries.size < 2;
    this.layout();
  }

  schedule() {
    if (this.frame !== null) return;
    this.frame = requestAnimationFrame(() => { this.frame = null; this.layout(); });
  }

  layout() {
    const style = getComputedStyle(this.strip), columns = Number(style.getPropertyValue('--rack-columns')) || 4;
    const gap = parseFloat(style.columnGap) || 12;
    const maxWidth = parseFloat(style.getPropertyValue('--rack-panel-max')) || Infinity;
    const panelWidth = Math.max(100, Math.min(maxWidth, (this.strip.clientWidth - gap * (columns - 1)) / columns));
    this.strip.style.setProperty('--rack-panel-width', panelWidth + 'px');
    const entries = [...this.entries.values()].map(({column, grid, rows}) => {
      const expanded = column.classList.contains('is-expanded'), toggle = column.querySelector('.rack-info-toggle');
      toggle.setAttribute('aria-expanded', String(expanded)); toggle.textContent = expanded ? '정보 접기' : '정보 펼치기';
      return {column, grid, rows, expanded, panel: column.querySelector('.rack-panel'), svg: column.querySelector('.rack-connectors')};
    });
    // 위치 읽기를 모든 Rack에서 먼저 끝내고 나서 쓴다. 섞으면 Rack마다 배치를 다시 계산해 화면이 멈춘다.
    const plans = entries.map(({column, grid, rows, expanded, panel, svg}) => {
      let bottom = 52;
      const origin = column.getBoundingClientRect();
      const cards = [];
      for (const {placement, card, color} of rows) {
        const device = grid.querySelector(`[data-placement-id="${CSS.escape(String(placement.id))}"]`);
        if (!device) continue;
        const deviceRect = device.getBoundingClientRect(), sourceY = deviceRect.top - origin.top + deviceRect.height / 2, cardHeight = card.offsetHeight;
        const top = Math.max(52, sourceY - cardHeight / 2, bottom);
        cards.push({card, color, top, height: cardHeight, sourceX: deviceRect.right - origin.left, sourceY});
        bottom = top + cardHeight + 6;
      }
      const panelHeight = panel.offsetHeight;
      const shift = cards.length ? Math.min(cards[0].top - 52, Math.max(0, bottom - panelHeight)) : 0;
      return {column, svg, expanded, cards, shift, height: Math.max(panelHeight, expanded ? bottom - shift : 0)};
    });
    for (const {column, svg, expanded, cards, shift, height} of plans) {
      svg.replaceChildren();
      cards.forEach(({card, color, top, height: cardHeight, sourceX, sourceY}, index) => {
        const cardTop = top - shift;
        card.style.top = cardTop + 'px';
        if (!expanded) return;
        const targetX = panelWidth + 28, targetY = cardTop + cardHeight / 2;
        const path = document.createElementNS('http://www.w3.org/2000/svg', 'path');
        path.setAttribute('d', `M ${sourceX} ${sourceY} H ${sourceX + 10 + (index % 4) * 4} V ${targetY} H ${targetX}`);
        path.setAttribute('fill', 'none'); path.setAttribute('stroke', color); path.setAttribute('stroke-width', '2');
        const dot = document.createElementNS('http://www.w3.org/2000/svg', 'circle');
        dot.setAttribute('cx', sourceX); dot.setAttribute('cy', sourceY); dot.setAttribute('r', '3'); dot.setAttribute('fill', color);
        svg.append(path, dot);
      });
      column.style.height = height + 'px';
      svg.setAttribute('width', expanded ? panelWidth + 298 : panelWidth); svg.setAttribute('height', height);
    }
  }

  toggle(column) {
    column.classList.toggle('is-expanded');
    this.layout();
  }

  status(message, error = false) {
    const status = document.getElementById('rackImageStatus');
    if (status) { status.textContent = message; status.style.color = error ? '#be123c' : '#475569'; }
  }

  async download(columns) {
    if (this.busy || !columns.length) return;
    this.busy = true;
    const controls = [...document.querySelectorAll('.rack-image-save, .rack-info-toggle, #saveAllRackImage')];
    controls.forEach(button => { button.disabled = true; });
    this.status('현재 펼침 상태로 사진을 만들고 있습니다.');
    let snapshot;
    try {
      if (!window.htmlToImage) throw new Error('PNG renderer unavailable');
      // 무한 반복 애니메이션(LED 깜빡임 등)은 끝나지 않으므로 기다리지 않는다.
      await Promise.allSettled(columns.flatMap(column => column.getAnimations({subtree: true}))
        .filter(animation => animation.effect?.getTiming().iterations !== Infinity).map(animation => animation.finished));
      if (document.fonts) await document.fonts.ready;
      this.layout();
      snapshot = document.createElement('div'); snapshot.className = 'rack-export'; snapshot.setAttribute('aria-hidden', 'true');
      /* Keep the source inside the browser's paint area. Chromium may cull a node placed
         tens of thousands of pixels off-screen and return an all-white canvas. */
      snapshot.style.cssText = 'position:fixed;left:0;top:0;z-index:-2147483647;pointer-events:none;';
      const meta = JSON.parse(document.getElementById('rack-export-meta').textContent);
      const caption = document.createElement('div'); caption.className = 'rack-export-caption';
      caption.textContent = [meta.customer, meta.location, meta.service_name, '랙 실장도'].filter(Boolean).join(' · ');
      const row = document.createElement('div'); row.className = 'rack-export-row';
      const panelWidth = getComputedStyle(this.strip).getPropertyValue('--rack-panel-width');
      let width = 40 + 12 * (columns.length - 1);
      columns.forEach(column => {
        const clone = column.cloneNode(true), rect = column.getBoundingClientRect();
        clone.style.setProperty('--rack-panel-width', panelWidth);
        clone.style.width = rect.width + 'px'; clone.style.height = rect.height + 'px';
        clone.querySelectorAll('[id]').forEach(element => element.removeAttribute('id'));
        row.appendChild(clone); width += rect.width;
      });
      snapshot.style.width = Math.ceil(width) + 'px'; snapshot.append(caption, row); document.body.appendChild(snapshot);
      await Promise.all([...snapshot.querySelectorAll('img')].map(image => image.decode().catch(() => {})));
      await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
      const height = Math.ceil(snapshot.getBoundingClientRect().height), imageWidth = Math.ceil(width);
      const pixelRatio = Math.min(2, 16000 / imageWidth, 16000 / height, Math.sqrt(24000000 / (imageWidth * height)));
      const canvas = await htmlToImage.toCanvas(snapshot, {
        width: imageWidth, height, pixelRatio, backgroundColor: '#f0f4f9', skipFonts: true,
        style: {position: 'relative', left: '0', top: '0', zIndex: '0', transform: 'none'},
      });
      let hasInk = false;
      try {
        const context = canvas.getContext('2d', {willReadFrequently: true});
        const stepX = Math.max(1, Math.floor(canvas.width / 80)), stepY = Math.max(1, Math.floor(canvas.height / 80));
        for (let y = 0; y < canvas.height && !hasInk; y += stepY) for (let x = 0; x < canvas.width; x += stepX) {
          const pixel = context.getImageData(x, y, 1, 1).data;
          if (pixel[3] > 0 && (pixel[0] < 220 || pixel[1] < 220 || pixel[2] < 220)) { hasInk = true; break; }
        }
      } catch (_) { hasInk = true; }
      if (!hasInk) throw new Error('Blank PNG canvas');
      const blob = await new Promise(resolve => canvas.toBlob(resolve, 'image/png'));
      if (!blob) throw new Error('Empty PNG');
      const url = URL.createObjectURL(blob), link = document.createElement('a');
      const name = columns.length === 1 ? this.entries.get(columns[0].dataset.rackColumn).rack.space_number : '전체';
      link.download = `랙_${String(name).replace(/[\\/:*?"<>|\u0000-\u001f]/g, '_').slice(0, 80)}_실장도.png`;
      link.href = url; document.body.appendChild(link); link.click(); link.remove();
      setTimeout(() => URL.revokeObjectURL(url), 30000);
      this.status('랙 실장도 사진 다운로드를 시작했습니다.');
    } catch (error) {
      console.error('Rack image export failed:', error);
      this.status('사진을 만들지 못했습니다. 장비 이미지가 표시된 뒤 다시 시도하세요.', true);
    } finally {
      if (snapshot) snapshot.remove();
      this.busy = false; controls.forEach(button => { button.disabled = false; });
    }
  }
}

function updateRackInteractions(grids, placements, itemFor) {
  const first = grids.values().next().value;
  const strip = first ? first.grid.closest('.racks-strip') : document.querySelector('.racks-strip');
  if (!strip) return;
  if (!strip.rackInteractions) strip.rackInteractions = new RackDiagramInteractions(strip);
  strip.rackInteractions.update(grids, placements, itemFor);
}
