(() => {
  const form = document.getElementById('bank-merge-form');
  if (!form) return;
  const fileInput = document.getElementById('bank-workbook');
  const inspectButton = document.getElementById('bank-inspect');
  const exportButton = document.getElementById('bank-export');
  const selection = document.getElementById('bank-selection');
  const sheetList = document.getElementById('bank-sheets');
  const status = document.getElementById('bank-status');
  const blankChoice = document.getElementById('bank-blank-choice');
  const blankPolicy = document.getElementById('bank-blank-policy');
  let digest = '';
  let reports = [];
  let busy = false;
  let generation = 0;

  function message(text, error = false) {
    status.textContent = text;
    status.dataset.error = String(error);
  }
  function refresh() {
    const selected = [...sheetList.querySelectorAll('input:checked')];
    const hasBlanks = selected.some(input => reports[Number(input.dataset.index)].blank_projects.length);
    blankChoice.hidden = !hasBlanks;
    blankPolicy.required = hasBlanks;
    document.getElementById('bank-selected-count').textContent = `已选择 ${selected.length} 个工作表`;
    exportButton.disabled = busy || !digest || !selected.length || (hasBlanks && !blankPolicy.value);
    inspectButton.disabled = busy;
  }
  function reset() {
    generation += 1;
    digest = '';
    reports = [];
    sheetList.replaceChildren();
    selection.hidden = true;
    blankPolicy.value = '';
    message('');
    refresh();
  }
  function displaySheets() {
    sheetList.replaceChildren();
    reports.forEach((report, index) => {
      const card = document.createElement('div');
      card.className = 'bank-sheet';
      const label = document.createElement('label');
      const checkbox = document.createElement('input');
      checkbox.type = 'checkbox';
      checkbox.name = 'sheets';
      checkbox.value = report.name;
      checkbox.dataset.index = String(index);
      checkbox.disabled = !report.eligible;
      checkbox.addEventListener('change', refresh);
      const title = document.createElement('span');
      title.textContent = report.name;
      label.append(checkbox, title);
      card.append(label);
      const description = document.createElement('p');
      description.textContent = report.eligible ? `${report.kind === 'personal' ? '个人模板 · 按名称和项目汇总' : '银行模板 · 按项目汇总'} · ${report.row_count} 条明细` : report.reason;
      card.append(description);
      if (report.blank_projects.length) {
        const details = document.createElement('details');
        details.open = true;
        const summary = document.createElement('summary');
        summary.textContent = `${report.blank_projects.length} 行项目为空，请核对位置`;
        const list = document.createElement('ul');
        report.blank_projects.forEach(row => {
          const item = document.createElement('li');
          item.textContent = report.kind === 'personal'
            ? `第 ${row.row} 行 · ${row.name} · 金额 ${row.amount}`
            : `第 ${row.row} 行 · 汇入 ${row.incoming} · 汇出 ${row.outgoing}`;
          list.append(item);
        });
        details.append(summary, list);
        card.append(details);
      }
      if (report.skipped_rows.length) {
        const note = document.createElement('p');
        note.textContent = `已排除合计或日期和名称均为空的行 ${report.skipped_rows.join('、')}`;
        card.append(note);
      }
      sheetList.append(card);
    });
    selection.hidden = false;
    refresh();
  }
  async function post(data) {
    const response = await fetch(form.action, {method: 'POST', body: data, credentials: 'same-origin'});
    if (response.redirected || response.headers.get('content-type')?.includes('text/html')) {
      throw new Error('登录状态已变化，请刷新页面并重新上传。');
    }
    if (!response.ok) {
      let text = '处理失败，请重试。';
      try { text = (await response.json()).error || text; } catch (_) { /* Preserve the fallback. */ }
      throw new Error(text);
    }
    return response;
  }
  fileInput.addEventListener('change', reset);
  blankPolicy.addEventListener('change', refresh);
  document.getElementById('bank-select-all').addEventListener('click', () => {
    sheetList.querySelectorAll('input:not(:disabled)').forEach(input => { input.checked = true; });
    refresh();
  });
  document.getElementById('bank-select-none').addEventListener('click', () => {
    sheetList.querySelectorAll('input').forEach(input => { input.checked = false; });
    refresh();
  });
  inspectButton.addEventListener('click', async () => {
    if (!fileInput.files.length) { message('请先选择银行账文件。', true); return; }
    reset();
    const currentGeneration = generation;
    busy = true;
    refresh();
    message('正在读取工作表…');
    const data = new FormData();
    data.append('workbook', fileInput.files[0]);
    data.append('action', 'inspect');
    try {
      const result = await (await post(data)).json();
      if (generation !== currentGeneration) return;
      digest = result.digest;
      reports = result.sheets;
      displaySheets();
      message('请勾选需要合并的工作表。');
    } catch (error) {
      if (generation === currentGeneration) message(error.message, true);
    } finally { busy = false; refresh(); }
  });
  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (exportButton.disabled || !form.reportValidity()) return;
    const currentGeneration = generation;
    const data = new FormData(form);
    data.append('action', 'export');
    data.append('digest', digest);
    busy = true;
    fileInput.disabled = true;
    refresh();
    message('正在合并所选工作表…');
    try {
      const blob = await (await post(data)).blob();
      if (generation !== currentGeneration) return;
      const link = document.createElement('a');
      const url = URL.createObjectURL(blob);
      link.href = url;
      link.download = '银行账项目合并.xlsx';
      document.body.append(link);
      link.click();
      link.remove();
      setTimeout(() => URL.revokeObjectURL(url), 60000);
      message('汇总完成，文件已开始下载。');
    } catch (error) { message(error.message, true); }
    finally { busy = false; fileInput.disabled = false; refresh(); }
  });
})();
