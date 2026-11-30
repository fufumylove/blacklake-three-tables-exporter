(() => {
  const editor = document.getElementById('sales-editor');
  if (!editor) return;
  let changed = editor.dataset.hasSubmitted === '1';
  let saving = false;
  const dirty = () => {
    changed = true;
    document.getElementById('sales-unsaved').hidden = false;
    document.querySelectorAll('[data-sales-action] button').forEach(button => { button.disabled = true; });
    document.querySelectorAll('[data-sales-saved-link]').forEach(link => {
      link.setAttribute('aria-disabled', 'true');
      link.title = '请先保存修改，再打印';
    });
  };
  editor.addEventListener('input', dirty);
  editor.addEventListener('change', dirty);
  document.querySelectorAll('[data-sales-saved-link]').forEach(link => link.addEventListener('click', event => {
    if (changed) {event.preventDefault(); event.stopPropagation();}
  }));
  // Rows marked for removal must not be blocked by unrelated required fields.
  editor.querySelectorAll('[name=remove]').forEach(box => {
    const sync = () => box.closest('tr').querySelectorAll('input[aria-label]:not([type=checkbox])').forEach(input => {input.required = !box.checked;});
    box.addEventListener('change', sync);
    sync();
  });
  editor.addEventListener('submit', () => {saving = true;});
  window.addEventListener('beforeunload', event => {
    if (changed && !saving) {event.preventDefault(); event.returnValue = '';}
  });
  if (changed) dirty();
})();
