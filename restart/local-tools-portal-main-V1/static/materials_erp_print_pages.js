/* Print-only pagination: measure the same paper width used for printing.
 * Fall back to the intact native printout if any block cannot fit one sheet. */
(() => {
  'use strict';
  const source = document.querySelector('main[data-print-height]');
  if (!source) return;
  const table = source.querySelector('table');
  const status = document.querySelector('[data-pagination-status]');
  if (!table || !table.tBodies.length) return;

  // Decimal strings stay exact even for quantities beyond Number's safe range.
  function sum(values) {
    let value = 0n, scale = 0;
    for (const text of values) {
      const match = String(text).trim().match(/^(-?)(\d+)(?:\.(\d+))?$/);
      if (!match) throw new Error('Invalid printed decimal');
      const digits = match[3] || '';
      const nextScale = Math.max(scale, digits.length);
      value *= 10n ** BigInt(nextScale - scale);
      value += BigInt((match[1] || '') + match[2] + digits) * 10n ** BigInt(nextScale - digits.length);
      scale = nextScale;
    }
    const negative = value < 0n;
    let text = (negative ? -value : value).toString().padStart(scale + 1, '0');
    if (scale) text = text.slice(0, -scale) + '.' + text.slice(-scale);
    return (negative ? '-' : '') + text;
  }
  const headers = [...table.tHead.rows[table.tHead.rows.length - 1].cells];
  const unitIndex = headers.findIndex(cell => cell.hasAttribute('data-unit'));
  const sums = headers.map((cell, index) => ({cell, index})).filter(({cell}) => cell.hasAttribute('data-sum'));
  function subtotal(rows) {
    const block = document.createElement('div');
    block.className = 'page-subtotal';
    if (!rows.length || !sums.length) return block;
    const title = document.createElement('strong');
    title.textContent = '本页小计'; block.append(title);
    for (const {cell, index} of sums) {
      const groups = new Map();
      for (const row of rows) {
        if (row.cells.length !== headers.length) continue;
        const unit = cell.dataset.sum === 'money' ? (source.dataset.printCurrency || '')
          : (unitIndex >= 0 ? row.cells[unitIndex].textContent.trim() || '未设置单位' : '');
        if (!groups.has(unit)) groups.set(unit, []);
        groups.get(unit).push(row.cells[index].textContent);
      }
      for (const [unit, values] of groups) {
        const span = document.createElement('span');
        span.textContent = `${cell.textContent.trim()} ${sum(values)}${unit ? ' ' + unit : ''}`;
        block.append(span);
      }
    }
    return block;
  }
  let pagesRoot;
  function build() {
    if (pagesRoot) pagesRoot.remove();
    source.hidden = false;
    const pages = [];
    const root = document.createElement('div');
    root.className = 'print-pages';
    root.style.setProperty('--print-height', source.dataset.printHeight);
    source.after(root);
    let current;
    const reference = table.tHead.rows[0].innerText.replace(/\s+/g, ' ').trim();
    function newPage(first = false) {
      const page = source.cloneNode(false);
      page.removeAttribute('data-print-height');
      page.className = 'print-page';
      page.removeAttribute('id');
      const content = document.createElement('div'); content.className = 'print-page-content';
      page.append(content); root.append(page);
      const footer = document.createElement('div'); footer.className = 'print-page-number'; page.append(footer);
      current = {page, content, footer, rows: [], grid: null, subtotal: null};
      pages.push(current);
      if (first) {
        for (const node of source.children) {
          if (node === table) break;
          content.append(node.cloneNode(true));
        }
      } else {
        const identity = document.createElement('p'); identity.className = 'page-continuation';
        identity.textContent = reference; content.append(identity);
      }
      return current;
    }
    function fits() {
      return current.content.getBoundingClientRect().height <= current.page.getBoundingClientRect().height - 24;
    }
    function addTable() {
      current.content.querySelector('.page-continuation')?.remove();
      const grid = table.cloneNode(false);
      for (const child of table.children) {
        if (child.tagName === 'COLGROUP' || child.tagName === 'THEAD') grid.append(child.cloneNode(true));
      }
      grid.append(document.createElement('tbody'));
      current.content.append(grid);
      current.grid = grid;
      current.subtotal = subtotal([]); current.content.append(current.subtotal);
    }
    function refreshSubtotal() {
      const next = subtotal(current.rows); current.subtotal.replaceWith(next); current.subtotal = next;
    }
    function addRow(original) {
      const row = original.cloneNode(true);
      current.grid.tBodies[0].append(row); current.rows.push(row); refreshSubtotal();
      return row;
    }
    try {
      newPage(true);
      if (!fits()) throw new Error('Header exceeds paper');
      addTable();
      for (const original of table.tBodies[0].rows) {
        const row = addRow(original);
        if (fits()) continue;
        row.remove(); current.rows.pop(); refreshSubtotal();
        if (!current.rows.length) { current.grid.remove(); current.subtotal.remove(); }
        newPage(); addTable(); addRow(original);
        if (!fits()) throw new Error('Row exceeds paper');
      }
      // Terms may flow by paragraph, but totals and signatures remain together.
      for (let node = table.nextElementSibling; node; node = node.nextElementSibling) {
        const blocks = node.classList.contains('terms') ? [...node.children].map(child => {
          const wrapper = node.cloneNode(false); wrapper.append(child.cloneNode(true)); return wrapper;
        }) : [node.cloneNode(true)];
        for (const block of blocks) {
          current.content.append(block);
          if (fits()) continue;
          block.remove(); newPage(); current.content.append(block);
          if (!fits()) throw new Error('Closing block exceeds paper');
        }
      }
      pages.forEach(({footer}, index) => { footer.textContent = `第 ${index + 1} / ${pages.length} 页`; });
      source.hidden = true;
      pagesRoot = root;
      document.body.classList.add('print-paginated');
      if (status) status.textContent = `共 ${pages.length} 页 · 按所选纸张分页，打印缩放请设为 100%。`;
    } catch (_) {
      root.remove(); pagesRoot = null; source.hidden = false;
      document.body.classList.remove('print-paginated');
      if (status) status.textContent = '内容超出单页可排版高度，已使用连续排版；不显示本页小计，请在打印窗口核对分页。';
    }
  }
  (document.fonts ? document.fonts.ready : Promise.resolve()).then(build);
  window.addEventListener('beforeprint', build);
})();
