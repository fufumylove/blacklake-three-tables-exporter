(() => {
  'use strict';
  const page = document.querySelector('.ledger-page');
  if (!page) return;
  let selected = null;
  const controls = [...page.querySelectorAll('.ledger-select')];
  const bulkURL = page.dataset.bulkUrl;
  const selectAll = page.querySelector('#ledger-select-all');
  const picked = () => controls.filter(checkbox => checkbox.checked);
  const eligibleStatus = action => ['approve', 'delete'].includes(action) ? '未审核' : '已审核';
  let busy = false;
  const result = page.querySelector('#ledger-bulk-result');
  const resultKey = 'erp-bulk-result:' + page.dataset.selectionUser + ':' + location.pathname;
  const showResult = text => { if (result) { result.textContent = text; result.hidden = false; } };
  if (bulkURL) {
    try { const message = sessionStorage.getItem(resultKey); sessionStorage.removeItem(resultKey); if (message) showResult(message); } catch (_) {}
  }
  const updateSelection = () => {
    const selection = bulkURL ? picked() : (selected ? [selected] : []);
    selected = selection.length === 1 ? selection[0] : null;
    page.querySelector('#ledger-selected-count').textContent = String(selection.length);
    if (selectAll) {
      selectAll.textContent = controls.length && selection.length === controls.length ? '取消全选' : '全选本页';
      selectAll.disabled = busy || !controls.length;
    }
    for (const checkbox of controls) {
      if (!bulkURL) checkbox.checked = checkbox === selected;
      checkbox.disabled = busy;
      checkbox.closest('tbody').classList.toggle('is-selected', checkbox.checked);
    }
    for (const button of page.querySelectorAll('[data-ledger-action]')) {
      button.disabled = busy || !selection.some(checkbox => checkbox.dataset.status === eligibleStatus(button.dataset.ledgerAction));
    }
    for (const link of page.querySelectorAll('[data-ledger-link]')) {
      const allowed = !busy && selected && (link.dataset.ledgerLink !== 'print' || selected.dataset.status !== '已删除');
      link.setAttribute('aria-disabled', String(!allowed));
      if (allowed) link.href = selected.dataset[link.dataset.ledgerLink]; else link.removeAttribute('href');
    }
  };
  controls.forEach(checkbox => checkbox.addEventListener('change', () => { selected = checkbox.checked ? checkbox : null; updateSelection(); }));
  selectAll?.addEventListener('click', () => {
    const checked = picked().length !== controls.length;
    controls.forEach(checkbox => { checkbox.checked = checked; });
    updateSelection();
  });
  page.querySelectorAll('[data-ledger-action]').forEach(button => button.addEventListener('click', async () => {
    if (button.disabled || busy) return;
    if (bulkURL && picked().length > 1) {
      const action = button.dataset.ledgerAction;
      const targets = picked().filter(checkbox => checkbox.dataset.status === eligibleStatus(action));
      const skipped = picked().length - targets.length;
      const label = {approve: '审核', reverse: '反审核', delete: '删除整单'}[action];
      if (!targets.length || !window.confirm(`确认${label} ${targets.length} 张订单？` + (skipped ? `\n另外 ${skipped} 张状态不符合，本次不处理。` : '') + (action === 'delete' ? '\n订单及全部明细将移入回收站，可恢复。' : ''))) return;
      const data = new FormData();
      data.set('csrf_token', page.dataset.csrfToken);
      data.set('action', action);
      targets.forEach(checkbox => {
        data.append('order_id', checkbox.dataset.id);
        data.set('revision_' + checkbox.dataset.id, checkbox.dataset.revision);
      });
      busy = true; updateSelection(); showResult(`正在${label} ${targets.length} 张订单…`);
      try {
        const response = await fetch(bulkURL, {method: 'POST', body: data, credentials: 'same-origin', headers: {'Accept': 'application/json'}});
        if (!response.ok || response.redirected) throw new Error('请求未完成，请刷新确认订单状态及登录状态后再操作。');
        const report = await response.json();
        if (!Array.isArray(report.succeeded) || !Array.isArray(report.failed)) throw new Error('返回结果异常，请刷新确认订单状态后再操作。');
        const names = new Map(targets.map(checkbox => [Number(checkbox.dataset.id), checkbox.dataset.orderNo]));
        const message = `${label}完成：成功 ${report.succeeded.length} 张，失败 ${report.failed.length} 张` + (skipped ? `，未处理 ${skipped} 张` : '') + '。' + report.failed.map(item => `\n${names.get(item.id) || item.id}：${item.error}`).join('');
        try { sessionStorage.setItem(resultKey, message); } catch (_) { window.alert(message); }
        location.reload();
      } catch (error) {
        showResult(error instanceof TypeError ? '连接中断，部分订单可能已处理，请刷新确认订单状态后再操作。' : error.message);
        busy = false; updateSelection();
      }
      return;
    }
    if (!selected) return;
    if (button.dataset.ledgerAction === 'delete') {
      const form = document.getElementById('ledger-delete-' + selected.dataset.id);
      if (form && window.confirm('确认删除销售订单「' + form.dataset.orderNo + '」整单？订单及全部明细将移入回收站，可在回收站恢复。')) {
        form.requestSubmit();
      }
      return;
    }
    if (button.dataset.ledgerAction === 'shortage') {
      const form = page.querySelector('#ledger-shortage');
      form.elements.task_id.value = selected.dataset.id;
      form.requestSubmit();
      return;
    }
    const form = document.getElementById('ledger-approval-' + selected.dataset.id);
    form.requestSubmit(form.querySelector('[data-submit="' + button.dataset.ledgerAction + '"]'));
  }));
  updateSelection();
  page.querySelector('#ledger-filter-toggle')?.addEventListener('click', e => {
    const target = page.querySelector('#ledger-advanced');
    target.hidden = !target.hidden;
    e.currentTarget.setAttribute('aria-expanded', String(!target.hidden));
  });
  page.querySelector('[name=page_size]')?.addEventListener('change', () => {
    page.querySelector('[name=page]').value = '1';
    page.querySelector('#ledger-query').requestSubmit();
  });
  page.querySelector('#ledger-category-search')?.addEventListener('input', e => {
    for (const link of page.querySelectorAll('.ledger-categories nav a')) link.hidden = !link.textContent.toLowerCase().includes(e.target.value.toLowerCase());
  });
  page.querySelector('#ledger-export')?.addEventListener('click', () => {
    const table = page.querySelector('#ledger-table');
    const headers = [...table.querySelectorAll('thead th')];
    // Utility columns can be moved anywhere; never exclude by position.
    const exported = headers.map((th, index) => ({th, index})).filter(({th}) => !th.matches('.ledger-check, .ledger-rowno'));
    const output = [exported.map(({th}) => th.textContent.trim())];
    for (const body of table.querySelectorAll('tbody.ledger-document')) {
      const occupied = [];
      for (const tr of body.rows) {
        let pos = 0;
        const values = [];
        for (const cell of tr.cells) {
          while (occupied[pos]?.remaining) { values[pos] = occupied[pos].value; occupied[pos].remaining--; pos++; }
          values[pos] = cell.textContent.trim();
          if (cell.rowSpan > 1) occupied[pos] = {value:values[pos],remaining:cell.rowSpan - 1};
          pos++;
        }
        while (pos < table.tHead.rows[0].cells.length) {
          if (occupied[pos]?.remaining) {values[pos] = occupied[pos].value; occupied[pos].remaining--;}
          pos++;
        }
        output.push(exported.map(({index}) => values[index]));
      }
    }
    const csv = output.map(row => row.map(value => {
      const text = String(value ?? '');
      return '"' + (/^[=+\-@\t\r]/.test(text) ? "'" + text : text).replaceAll('"','""') + '"';
    }).join(',')).join('\r\n');
    const url = URL.createObjectURL(new Blob(['\ufeff' + csv],{type:'text/csv;charset=utf-8'}));
    const a = document.createElement('a'); a.href = url; a.download = page.querySelector('h1').textContent + '-本页.csv'; a.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  });
})();
