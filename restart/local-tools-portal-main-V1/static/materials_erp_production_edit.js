(() => {
  const editor = document.querySelector('[data-production-editor]');
  let changed = editor?.dataset.hasSubmitted === '1';
  let saving = false;
  const dirty = () => {
    changed = true;
    document.getElementById('production-unsaved').hidden = false;
    document.querySelectorAll('[data-production-action] button').forEach(button => { button.disabled = true; });
    document.querySelectorAll('[data-production-saved-link]').forEach(link => {
      link.setAttribute('aria-disabled', 'true');
      link.title = '请先保存修改';
    });
  };
  editor?.addEventListener('input', dirty);
  editor?.addEventListener('change', dirty);
  document.querySelectorAll('[data-production-saved-link]').forEach(link => link.addEventListener('click', event => {
    if (changed) { event.preventDefault(); event.stopPropagation(); }
  }));
  document.querySelectorAll('[data-production-action]').forEach(form => form.addEventListener('submit', event => {
    if (changed) event.preventDefault();
    else saving = true;
  }));
  editor?.addEventListener('submit', () => { saving = true; });
  const stateForm = document.querySelector('[data-production-state]');
  let reasonChanged = stateForm?.dataset.hasSubmitted === '1';
  stateForm?.addEventListener('input', () => { reasonChanged = true; });
  window.addEventListener('beforeunload', event => {
    if ((changed || reasonChanged) && !saving) { event.preventDefault(); event.returnValue = ''; }
  });
  const rows = document.getElementById('bom-edit-lines');
  const add = document.getElementById('bom-add-line');
  add?.addEventListener('click', () => {
    if (rows.rows.length >= 503) return;
    rows.append(document.getElementById('bom-blank-line').content.cloneNode(true));
    const row = rows.lastElementChild;
    const n = rows.rows.length;
    row.cells[0].textContent = n;
    row.querySelector('select').setAttribute('aria-label', `第 ${n} 行物料`);
    row.querySelector('[name=usage]').setAttribute('aria-label', `第 ${n} 行用量`);
    const remove = row.querySelector('[name=remove]');
    remove.value = n - 1;
    remove.setAttribute('aria-label', `删除第 ${n} 行`);
    row.querySelector('select').focus();
    row.dispatchEvent(new Event('input', {bubbles: true}));
    add.disabled = n >= 503;
  });
  if (add && rows.rows.length >= 503) add.disabled = true;
  if (changed) dirty();
})();
