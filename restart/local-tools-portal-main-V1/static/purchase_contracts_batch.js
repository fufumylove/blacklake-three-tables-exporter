(() => {
  const form = document.getElementById('pc-batch-form');
  if (!form) return;
  const rows = [...form.querySelectorAll('[data-batch-row]')];
  const all = document.getElementById('pc-batch-all');
  const button = document.getElementById('pc-batch-submit');
  const count = document.getElementById('pc-batch-count');
  function update() {
    let selected = 0;
    rows.forEach(row => {
      const checked = row.querySelector('input[name="supplier"]').checked;
      row.classList.toggle('pc-batch-selected', checked);
      if (checked) selected++;
    });
    all.checked = rows.length > 0 && selected === rows.length;
    all.indeterminate = selected > 0 && selected < rows.length;
    all.disabled = rows.length === 0;
    count.textContent = `已选 ${selected} / ${rows.length} 家供应商，将生成 ${selected} 份合同`;
    button.disabled = selected === 0;
  }
  all.addEventListener('change', () => {
    rows.forEach(row => { row.querySelector('input[name="supplier"]').checked = all.checked; });
    update();
  });
  rows.forEach(row => row.querySelector('input[name="supplier"]').addEventListener('change', update));
  form.addEventListener('submit', event => {
    if (form.dataset.submitting) { event.preventDefault(); return; }
    form.dataset.submitting = 'true';
    button.disabled = true;
    button.textContent = '正在生成，请稍候…';
  });
  window.addEventListener('pageshow', () => {
    delete form.dataset.submitting;
    button.textContent = '生成所选供应商合同';
    update();
  });
  update();
})();
