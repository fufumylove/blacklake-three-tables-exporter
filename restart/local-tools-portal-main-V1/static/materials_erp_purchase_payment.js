(() => {
  const editor = document.getElementById('payment-editor');
  const actions = document.getElementById('payment-actions');
  if (!editor || !actions) return;
  let changed = false;
  let saving = false;
  const markChanged = () => {
    changed = true;
    actions.querySelectorAll('button').forEach(button => { button.disabled = true; });
    document.getElementById('payment-unsaved').hidden = false;
  };
  editor.addEventListener('input', markChanged);
  editor.addEventListener('change', markChanged);
  editor.addEventListener('submit', () => { saving = true; });
  actions.addEventListener('submit', event => { if (changed) event.preventDefault(); });
  if (editor.dataset.hasSubmitted === '1') markChanged();
  window.addEventListener('beforeunload', event => {
    if (changed && !saving) { event.preventDefault(); event.returnValue = ''; }
  });
})();
