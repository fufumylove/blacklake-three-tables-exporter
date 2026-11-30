(() => {
  document.querySelectorAll('[data-product-category]').forEach(select => {
    const code = select.form.elements.code;
    const hint = select.form.querySelector('[data-product-code-hint]');
    let sequence = 0;
    const sync = async () => {
      if (select.dataset.new !== '1') return;
      const request = ++sequence;
      code.value = '';
      code.readOnly = select.value !== 'CP';
      code.required = select.value === 'CP';
      hint.textContent = select.value === 'CP' ? '请手工填写成品编码' : '选择类别后自动顺延；保存时核对最新编号';
      if (!select.value || select.value === 'CP') return;
      try {
        const url = new URL(select.dataset.codeUrl, location.href);
        url.searchParams.set('category_code', select.value);
        const response = await fetch(url);
        if (!response.ok) throw new Error();
        const data = await response.json();
        if (request === sequence) code.value = data.code;
      } catch (_) {
        if (request === sequence) hint.textContent = '编号预览暂不可用，保存时将自动生成';
      }
    };
    select.addEventListener('change', sync);
    if (select.dataset.new === '1') {
      if (select.value === 'CP') { code.readOnly = false; code.required = true; }
      else if (select.value) sync();
    }
  });
  document.querySelectorAll('[data-product-image]').forEach(input => {
    const preview = input.parentElement.querySelector('img');
    let url;
    input.addEventListener('change', () => {
      if (url) URL.revokeObjectURL(url);
      input.setCustomValidity('');
      const file = input.files[0];
      if (!file) return;
      if (file.size > 5 * 1024 * 1024) { input.setCustomValidity('商品图片不能超过5MB'); input.reportValidity(); return; }
      url = URL.createObjectURL(file); preview.src = url; preview.hidden = false;
    });
  });
})();
(() => {
  document.querySelectorAll('[data-multi-unit]').forEach(toggle => {
    const form = toggle.form;
    const panel = form.querySelector('[data-multi-unit-fields]');
    const baseInput = form.querySelector('[data-product-unit-text]');
    const defaults = [...form.querySelectorAll('[data-default-unit]')];
    const sync = () => {
      const base = baseInput.value.trim();
      form.querySelectorAll('[data-base-unit]').forEach(el => { el.textContent = base || '基本单位'; });
      panel.hidden = !toggle.checked;
      panel.querySelectorAll('input, select').forEach(input => { input.disabled = !toggle.checked; });
      const names = [base, ...[...form.querySelectorAll('[data-alt-unit]')].map(el => el.value.trim())].filter(Boolean);
      defaults.forEach(select => {
        const selected = select.value || select.dataset.selected || '';
        select.replaceChildren(new Option('基本计量单位' + (base ? '（' + base + '）' : ''), ''));
        [...new Set(names)].forEach(name => select.add(new Option(name, name)));
        select.value = names.includes(selected) ? selected : '';
        select.dataset.selected = '';
        select.dispatchEvent(new Event('erp:lookup-refresh')); 
      });
    };
    toggle.addEventListener('change', sync);
    baseInput.addEventListener('input', sync);
    form.querySelector('[data-product-unit]').addEventListener('change', () => setTimeout(sync, 0));
    form.querySelectorAll('[data-alt-unit]').forEach(input => input.addEventListener('input', sync));
    sync();
  });
})();
