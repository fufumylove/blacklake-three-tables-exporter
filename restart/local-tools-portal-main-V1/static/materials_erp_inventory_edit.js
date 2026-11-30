(() => {
  const rows = document.getElementById('inventory-edit-lines');
  if (!rows) return;
  const editor = document.getElementById('inventory-editor');
  const dirty = () => {
    document.getElementById('inventory-unsaved').hidden = false;
    document.querySelectorAll('[data-inventory-action] button').forEach(button => { button.disabled = true; });
  };
  editor.addEventListener('input', dirty);
  editor.addEventListener('change', dirty);
  if (editor.dataset.hasSubmitted === '1') dirty();
  document.getElementById('inventory-add-line').addEventListener('click', () => {
    if (rows.rows.length >= 500) return;
    rows.append(document.getElementById('inventory-blank-line').content.cloneNode(true));
    rows.lastElementChild.querySelector('select').focus();
    rows.dispatchEvent(new Event('input', {bubbles: true}));
  });
  rows.addEventListener('click', event => {
    const remove = event.target.closest('[data-remove-line]');
    if (!remove) return;
    if (rows.rows.length > 1) remove.closest('tr').remove();
    else rows.querySelectorAll('input,select').forEach(field => { field.value = ''; });
    rows.dispatchEvent(new Event('input', {bubbles: true}));
  });
})();
