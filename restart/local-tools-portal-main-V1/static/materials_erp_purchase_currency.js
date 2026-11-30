(() => {
  document.querySelectorAll('[data-purchase-currency]').forEach(select => {
    select.addEventListener('change', () => {
      const option = select.selectedOptions[0];
      if (option?.hasAttribute('data-unavailable')) return;
      const field = select.form.elements.namedItem('currency');
      if (select.value) field.value = option.dataset.currencyCode;
      field.readOnly = Boolean(select.value);
      field.dispatchEvent(new Event('input', { bubbles: true }));
      const status = select.form.querySelector('[data-currency-feedback]');
      if (status) status.textContent = '币别已切换，金额不会自动换算，请核对各行单价后保存。';
    });
  });
})();
