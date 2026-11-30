/* Personal column layouts for the sales ledger, including merged document cells. */
(() => {
  'use strict';
  for (const table of document.querySelectorAll('table[data-column-layout]')) {
    const page = table.closest('.ledger-page');
    const scroller = table.closest('.ledger-scroll');
    const headers = [...table.tHead.rows[0].cells];
    const keys = headers.map(cell => cell.dataset.columnKey);
    if (keys.some(key => !key) || new Set(keys).size !== keys.length) continue;
    const defaults = Object.fromEntries(headers.map(th => [th.dataset.columnKey,
      Math.max(th.classList.contains('ledger-check') ? 48 : 64, Math.min(600, Math.ceil(th.getBoundingClientRect().width)))]));
    const minWidth = key => key === 'select' ? 40 : 64;
    const clamp = (key, width) => Math.round(Math.max(minWidth(key), Math.min(1200, width)));
    const user = table.dataset.columnUser;
    const storageKey = /^\d+$/.test(user || '') ? 'erp-columns:v1:' + user + ':' + table.dataset.columnLayout : null;
    let order = [...keys];
    let widths = {...defaults};
    try {
      const saved = storageKey && JSON.parse(localStorage.getItem(storageKey));
      if (saved && Array.isArray(saved.order)) {
        order = [...new Set(saved.order.filter(key => keys.includes(key)))];
        order.push(...keys.filter(key => !order.includes(key)));
      }
      for (const key of keys) {
        const width = saved?.widths?.[key];
        if (typeof width === 'number' && Number.isFinite(width)) widths[key] = clamp(key, width);
      }
    } catch (_) { /* Missing, damaged or blocked storage must not disable the list. */ }

    // Record each physical cell's logical column BEFORE moving any cells.
    // Merged cells belong to the first row; subsequent rows skip occupied slots.
    const rows = [];
    for (const body of table.querySelectorAll('tbody.ledger-document')) {
      const occupiedUntil = [];
      [...body.rows].forEach((row, rowIndex) => {
        let index = 0;
        for (const cell of row.cells) {
          while (occupiedUntil[index] > rowIndex) index++;
          cell.dataset.columnKey = keys[index];
          occupiedUntil[index] = rowIndex + cell.rowSpan;
          if (!cell.title && cell.textContent.trim()) cell.title = cell.textContent.trim();
          index++;
        }
        rows.push(row);
      });
    }
    const colgroup = document.createElement('colgroup');
    const columns = Object.fromEntries(keys.map(key => [key, document.createElement('col')]));
    table.insertBefore(colgroup, table.tHead);
    table.classList.add('ledger-custom-columns');
    const hint = page.querySelector('[data-column-hint]');
    const instructions = '拖动表头换序，拖动右边界调宽；设置自动保存在当前浏览器';
    if (hint) { hint.textContent = instructions; hint.title = instructions; }
    const save = () => {
      if (!storageKey) return;
      try { localStorage.setItem(storageKey, JSON.stringify({order, widths})); }
      catch (_) { if (hint) hint.textContent = '浏览器未允许保存列设置，本次页面仍可调整'; }
    };
    const resize = () => {
      for (const key of keys) {
        columns[key].style.width = widths[key] + 'px';
        headers.find(th => th.dataset.columnKey === key).querySelector('.ledger-column-resize')?.setAttribute('aria-valuenow', String(widths[key]));
      }
      table.style.width = order.reduce((sum, key) => sum + widths[key], 0) + 'px';
    };
    const arrange = () => {
      const rank = new Map(order.map((key, index) => [key, index]));
      table.tHead.rows[0].append(...[...headers].sort((a, b) => rank.get(a.dataset.columnKey) - rank.get(b.dataset.columnKey)));
      colgroup.append(...order.map(key => columns[key]));
      for (const row of rows) row.append(...[...row.cells].sort((a, b) => rank.get(a.dataset.columnKey) - rank.get(b.dataset.columnKey)));
      resize();
    };
    let gesture = null;
    let frame = 0;
    const clearTarget = () => headers.forEach(th => th.classList.remove('is-column-before', 'is-column-after'));
    const targetAt = x => {
      const bounds = scroller.getBoundingClientRect();
      x = Math.max(bounds.left + 1, Math.min(bounds.right - 1, x));
      return [...table.tHead.rows[0].cells].find(th => {
        const rect = th.getBoundingClientRect();
        return x >= rect.left && x < rect.right;
      });
    };
    const markTarget = () => {
      clearTarget();
      const target = targetAt(gesture.x);
      gesture.target = target;
      if (!target || target === gesture.header) return;
      const rect = target.getBoundingClientRect();
      gesture.after = gesture.x > rect.left + rect.width / 2;
      target.classList.add(gesture.after ? 'is-column-after' : 'is-column-before');
    };
    const autoScroll = () => {
      if (!gesture || !gesture.moved || gesture.resize) return;
      const rect = scroller.getBoundingClientRect();
      const direction = gesture.x < rect.left + 28 ? -1 : gesture.x > rect.right - 28 ? 1 : 0;
      if (direction) { scroller.scrollLeft += direction * 10; markTarget(); }
      frame = requestAnimationFrame(autoScroll);
    };
    const finish = (cancelled = false) => {
      if (!gesture) return;
      const current = gesture;
      gesture = null;
      cancelAnimationFrame(frame);
      clearTarget();
      table.classList.remove('is-column-dragging', 'is-column-resizing');
      current.header.classList.remove('is-column-source');
      if (table.hasPointerCapture?.(current.pointerId)) table.releasePointerCapture(current.pointerId);
      if (cancelled) {
        widths[current.key] = current.width;
        resize();
        return;
      }
      if (current.moved && !current.resize && current.target && current.target !== current.header) {
        order = order.filter(key => key !== current.key);
        order.splice(order.indexOf(current.target.dataset.columnKey) + (current.after ? 1 : 0), 0, current.key);
        arrange();
      }
      if (current.moved) save();
    };
    for (const th of headers) {
      const key = th.dataset.columnKey;
      const label = th.textContent.trim();
      th.tabIndex = 0;
      th.title = label + '：拖动换序，或按 Alt + 左右方向键移动';
      const handle = document.createElement('span');
      handle.className = 'ledger-column-resize';
      handle.tabIndex = 0;
      handle.setAttribute('role', 'separator');
      handle.setAttribute('aria-orientation', 'vertical');
      handle.setAttribute('aria-label', '调整' + label + '列宽');
      handle.setAttribute('aria-valuemin', String(minWidth(key)));
      handle.setAttribute('aria-valuemax', '1200');
      handle.title = '拖动调整列宽，也可使用左右方向键';
      th.append(handle);
      th.addEventListener('dragstart', event => event.preventDefault());
      th.addEventListener('pointerdown', event => {
        if (event.button !== 0 || gesture || event.target.closest('button')) return;
        event.preventDefault();
        gesture = {header: th, key, pointerId: event.pointerId, start: event.clientX, x: event.clientX,
          width: widths[key], resize: event.target === handle, moved: false};
        table.setPointerCapture(event.pointerId);
      });
      th.addEventListener('keydown', event => {
        if (!['ArrowLeft', 'ArrowRight'].includes(event.key)) return;
        const direction = event.key === 'ArrowLeft' ? -1 : 1;
        if (event.target === handle) {
          event.preventDefault();
          widths[key] = clamp(key, widths[key] + direction * (event.shiftKey ? 50 : 10));
          resize(); save();
        } else if (event.altKey) {
          event.preventDefault();
          const index = order.indexOf(key);
          const next = Math.max(0, Math.min(order.length - 1, index + direction));
          [order[index], order[next]] = [order[next], order[index]];
          arrange(); save(); th.focus();
        }
      });
    }
    table.addEventListener('pointermove', event => {
      if (!gesture || event.pointerId !== gesture.pointerId) return;
      gesture.x = event.clientX;
      if (!gesture.moved && Math.abs(gesture.x - gesture.start) < 4) return;
      if (!gesture.moved) {
        gesture.moved = true;
        table.classList.add(gesture.resize ? 'is-column-resizing' : 'is-column-dragging');
        gesture.header.classList.add('is-column-source');
        if (!gesture.resize) frame = requestAnimationFrame(autoScroll);
      }
      if (gesture.resize) {
        widths[gesture.key] = clamp(gesture.key, gesture.width + gesture.x - gesture.start);
        resize();
      } else markTarget();
    });
    table.addEventListener('pointerup', event => { if (event.pointerId === gesture?.pointerId) finish(); });
    table.addEventListener('pointercancel', () => finish(true));
    table.addEventListener('lostpointercapture', () => finish(true));
    window.addEventListener('blur', () => finish(true));
    window.addEventListener('keydown', event => { if (event.key === 'Escape') finish(true); });
    const reset = page.querySelector('[data-column-reset]');
    if (reset) {
      reset.hidden = false;
      reset.addEventListener('click', () => {
        finish(true); order = [...keys]; widths = {...defaults}; arrange(); scroller.scrollLeft = 0;
        save();
      });
    }
    arrange();
  }
})();
