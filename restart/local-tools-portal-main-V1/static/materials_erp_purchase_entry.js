/* Product snapshots and exact tax-inclusive amount previews for purchase entry. */
(() => {
  const form = document.querySelector('[data-purchase-entry]');
  if (!form) return;
  const body = form.querySelector('#inventory-entry-lines');
  const field = (row, name) => row.querySelector(`[name="${name}"]`);
  const decimal = value => {
    const text = String(value).trim() || '0';
    if (!/^(?:\d+(?:\.\d*)?|\.\d+)$/.test(text) || text.length > 60) return null;
    const [whole, fraction = ''] = text.split('.');
    return {n: BigInt((whole || '0') + fraction), d: 10n ** BigInt(fraction.length)};
  };
  const rounded = (numerator, denominator) => (numerator * 2n + denominator) / (denominator * 2n);
  const format = (value, places = 2) => {
    const digits = value.toString().padStart(places + 1, '0');
    return `${digits.slice(0, -places)}.${digits.slice(-places)}`;
  };
  function productValues(row, applyDefaults = false) {
    const select = field(row, 'product_id');
    const data = JSON.parse(select.selectedOptions[0]?.dataset.product || '{}');
    row.querySelector('[data-product-name]').textContent = data.name || '';
    row.querySelector('[data-product-unit]').textContent = data.unit || '';
    if (!applyDefaults || !data.code) return;
    field(row, 'tax_price').value = data.price || '';
    const warehouse = field(row, 'warehouse');
    const option = Array.from(warehouse.options).find(item => item.dataset.warehouseId === String(data.warehouse_id));
    warehouse.value = option?.value || '';
  }
  function recalculate() {
    let total = 0n, taxTotal = 0n, valid = true;
    Array.from(body.rows).forEach((row, index) => {
      row.querySelector('[data-row-number]').textContent = index + 1;
      productValues(row);
      const quantity = decimal(field(row, 'quantity').value);
      const price = decimal(field(row, 'tax_price').value);
      const rate = decimal(field(row, 'tax_rate').value);
      const selected = Boolean(field(row, 'product_id').value);
      const rowValid = quantity && price && rate && rate.n <= 100n * rate.d;
      const outputs = ['[data-net-price]', '[data-tax-amount]', '[data-gross-amount]'];
      if (!selected || !rowValid) {
        outputs.forEach(key => { row.querySelector(key).textContent = selected ? '—' : ''; });
        if (selected) valid = false;
        return;
      }
      const gross = rounded(quantity.n * price.n * 100n, quantity.d * price.d);
      const taxDivisor = 100n * rate.d + rate.n;
      const tax = gross - rounded(gross * 100n * rate.d, taxDivisor);
      const netPrice = rounded(price.n * 100n * rate.d * 1000000n, price.d * taxDivisor);
      row.querySelector('[data-net-price]').textContent = format(netPrice, 6);
      row.querySelector('[data-tax-amount]').textContent = format(tax);
      row.querySelector('[data-gross-amount]').textContent = format(gross);
      total += gross;
      taxTotal += tax;
    });
    form.querySelectorAll('[data-order-total]').forEach(output => { output.textContent = valid ? format(total) : '—'; });
    form.querySelector('[data-total-tax]').textContent = valid ? format(taxTotal) : '—';
    form.querySelector('[data-order-currency]').textContent = form.elements.namedItem('currency').value;
  }
  form.addEventListener('input', recalculate);
  form.addEventListener('change', event => {
    if (event.target.matches('[data-purchase-product]')) productValues(event.target.closest('tr'), true);
    recalculate();
  });
  form.addEventListener('click', event => {
    if (event.target.closest('[data-remove-line], #add-inventory-line')) queueMicrotask(recalculate);
  });
  recalculate();
})();
