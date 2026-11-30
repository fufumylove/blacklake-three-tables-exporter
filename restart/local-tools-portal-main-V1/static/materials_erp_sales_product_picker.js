/* One shared catalogue dialog also serves rows added after page load. */
(() => {
  const editor = document.getElementById('sales-editor');
  const dialog = document.getElementById('sales-product-picker');
  const catalog = document.getElementById('sales-product-catalog');
  if (!editor || !dialog || !catalog) return;
  const products = JSON.parse(catalog.textContent);
  const search = dialog.querySelector('input[type=search]');
  const results = dialog.querySelector('[data-product-results]');
  const count = dialog.querySelector('[data-product-results-count]');
  let target;
  const field = (row, name) => row.querySelector(`[name^="${name}:"]`);
  function render() {
    const words = search.value.trim().toLocaleLowerCase().split(/\s+/).filter(Boolean);
    const matches = products.filter(product => words.every(word =>
      `${product.code} ${product.name} ${product.unit}`.toLocaleLowerCase().includes(word)));
    results.replaceChildren();
    count.textContent = matches.length ? `找到 ${matches.length} 项${matches.length > 100 ? '，显示前 100 项，请继续输入关键词缩小范围' : ''}` : '没有匹配的启用商品，请更换关键词；也可取消后手工填写。';
    for (const product of matches.slice(0, 100)) {
      const row = document.createElement('tr');
      for (const key of ['code', 'name', 'unit']) {
        const cell = document.createElement('td');
        cell.textContent = product[key];
        row.append(cell);
      }
      const cell = document.createElement('td');
      const button = document.createElement('button');
      button.type = 'button';
      button.textContent = '选择';
      button.setAttribute('aria-label', `选择 ${product.code} ${product.name}`);
      button.addEventListener('click', () => {
        const line = target?.closest('tr');
        if (!line?.isConnected || target.disabled) {dialog.close(); return;}
        for (const [name, key] of [['product_code', 'code'], ['product_name', 'name'], ['unit', 'unit'], ['product_id', 'id']]) {
          field(line, name).value = String(product[key]);
        }
        editor.dispatchEvent(new Event('change', {bubbles: true}));
        dialog.close();
        field(line, 'quantity').focus();
      });
      cell.append(button);
      row.append(cell);
      results.append(row);
    }
  }
  editor.addEventListener('click', event => {
    const button = event.target.closest('[data-choose-product]');
    if (!button || button.matches(':disabled')) return;
    target = button;
    search.value = '';
    render();
    dialog.showModal();
    search.focus();
  });
  // Explicit manual edits detach this temporary selection, preserving imported/custom descriptions.
  editor.addEventListener('input', event => {
    if (!/^(product_code|product_name|unit):/.test(event.target.name || '')) return;
    const selected = field(event.target.closest('tr'), 'product_id');
    if (selected) selected.value = '';
  });
  search.addEventListener('input', render);
  search.addEventListener('keydown', event => {
    if (event.key === 'Enter') {event.preventDefault(); results.querySelector('button')?.focus();}
  });
  dialog.querySelector('[data-close-product-picker]').addEventListener('click', () => dialog.close());
})();
