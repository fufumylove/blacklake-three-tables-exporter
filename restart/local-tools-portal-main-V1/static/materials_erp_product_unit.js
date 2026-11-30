(() => {
  'use strict';
  document.querySelectorAll('[data-product-unit]').forEach(select => {
    const input = select.form.querySelector('[data-product-unit-text]');
    if (!input) return;
    const sync = () => {
      const option = select.selectedOptions[0];
      input.readOnly = input.dataset.unitLocked === '1' || Boolean(select.value);
      input.required = !select.value;
      if (select.value && option?.dataset.unitName !== undefined) input.value = option.dataset.unitName;
    };
    select.addEventListener('change', sync);
    sync();
  });
})();
