(() => {
  const body = document.querySelector('[data-entry-lines]') || document.getElementById('inventory-entry-lines');
  const add = document.querySelector('[data-add-entry-line]') || document.getElementById('add-inventory-line');
  if (!body || !add) return;
  const blank = body.rows[0].cloneNode(true);
  blank.querySelectorAll('[data-unavailable]').forEach(option => option.remove());
  blank.querySelectorAll('option').forEach(option => { option.defaultSelected = option.value === ''; });
  blank.querySelectorAll('input,select').forEach(field => { field.value = ''; field.setCustomValidity(''); });
  const maxLines = Number(body.dataset.maxLines || 500);
  const updateLimit = () => { add.disabled = body.rows.length >= maxLines; };
  updateLimit();
  add.addEventListener('click', () => {
    if (body.rows.length >= maxLines) return;
    const row = blank.cloneNode(true);
    body.appendChild(row);
    row.querySelectorAll('input,select').forEach(field => { field.value = ''; field.setCustomValidity(''); });
    updateLimit();
  });
  body.addEventListener('click', (event) => {
    const button = event.target.closest('[data-remove-line]');
    if (!button) return;
    if (body.rows.length > 1) button.closest('tr').remove();
    else button.closest('tr').querySelectorAll('input,select').forEach(field => { field.value = ''; field.setCustomValidity(''); });
    updateLimit();
  });
})();
