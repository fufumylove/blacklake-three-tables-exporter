(() => {
  const editor = document.getElementById('purchase-editor');
  if (!editor) return;
  let changed = editor.dataset.hasSubmitted === '1';
  let saving = false;
  const dirty = () => {
    changed = true;
    document.getElementById('purchase-unsaved').hidden = false;
    document.querySelectorAll('[data-purchase-action] button,[data-purchase-delete]').forEach(button => { button.disabled = true; });
    document.querySelectorAll('[data-purchase-saved-link]').forEach(link => {
      link.setAttribute('aria-disabled', 'true');
      link.title = '请先保存修改';
    });
  };
  editor.addEventListener('input', dirty);
  editor.addEventListener('change', dirty);
  document.querySelectorAll('[data-purchase-saved-link]').forEach(link => link.addEventListener('click', event => {
    if (changed) { event.preventDefault(); event.stopPropagation(); }
  }));
  document.querySelectorAll('[data-purchase-action]').forEach(form => form.addEventListener('submit', event => {
    if (changed) event.preventDefault();
  }));
  editor.addEventListener('submit', event => {
    if (changed && event.submitter?.value === 'delete') { event.preventDefault(); return; }
    saving = true;
  });
  window.addEventListener('beforeunload', event => {
    if (changed && !saving) { event.preventDefault(); event.returnValue = ''; }
  });
  if (changed) dirty();
})();
