(() => {
  document.querySelectorAll('[data-purchase-supplier]').forEach(select => {
    const form = select.form;
    const name = form.elements.namedItem('supplier');
    name.addEventListener('input', () => {
      if (!select.value) return;
      select.value = '';
      select.dispatchEvent(new Event('change', { bubbles: true }));
    });
    select.addEventListener('change', () => {
      const option = select.selectedOptions[0];
      if (option?.hasAttribute('data-unavailable')) return;
      const values = JSON.parse(option?.dataset.supplierValues || '{}');
      if (select.value) name.value = values.supplier || '';
      for (const key of ['supplier_contact', 'supplier_phone', 'supplier_address', 'payment_terms']) {
        const field = form.elements.namedItem(key);
        if (field) {
          field.value = values[key] || '';
          field.dispatchEvent(new Event('input', { bubbles: true }));
        }
      }
      form.elements.namedItem('supplier_values_for').value = select.value;
      const status = form.querySelector('[data-supplier-feedback]');
      if (status) status.textContent = select.value
        ? '已带入供应商联系信息和结算条款，可按本次采购约定修改后保存。'
        : '请填写本次采购的供应商名称、联系信息和结算条款。';
    });
  });
})();
