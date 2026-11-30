/* Repeated manual order lines; the server validates and calculates all values. */
(() => {
  const form = document.querySelector('[data-sales-entry]');
  if (!form) return;
  const body = form.querySelector('[data-sales-lines]');
  const add = form.querySelector('[data-add-sales-line]');
  function renumber() {
    const rows = [...body.querySelectorAll('[data-sales-line]')];
    rows.forEach((row, i) => {
      row.querySelector('[data-line-number]').textContent = i + 1;
      row.querySelector('[data-remove-sales-line]').disabled = rows.length === 1;
      const select = row.querySelector('select');
      select.id = `product-${i + 1}`;
      const label = row.querySelector('label');
      label.htmlFor = select.id;
      label.textContent = `第 ${i + 1} 行商品`;
    });
    form.querySelector('[data-line-count]').textContent = `共 ${rows.length} 条商品明细`;
    add.disabled = rows.length >= 500;
  }
  add.addEventListener('click', () => {
    if (body.children.length >= 500) return;
    const row = body.firstElementChild.cloneNode(true);
    row.querySelector('select').value = '';
    row.querySelectorAll('input').forEach(input => {
      input.value = input.name === 'tax_price' ? '1' : input.name === 'tax_rate' ? '0' : '';
    });
    body.append(row);
    renumber();
    row.querySelector('select').focus();
  });
  body.addEventListener('click', event => {
    const button = event.target.closest('[data-remove-sales-line]');
    if (!button || body.children.length <= 1) return;
    const row = button.closest('[data-sales-line]');
    const next = row.nextElementSibling || row.previousElementSibling;
    row.remove();
    renumber();
    next.querySelector('select').focus();
  });
  renumber();
})();
