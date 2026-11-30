/* Server-side column filters: conditions survive paging, queries and actions. */
(() => {
  'use strict';
  const page = document.querySelector('.ledger-page');
  const query = document.getElementById('ledger-query');
  if (!page || !query) return;
  const buttons = [...page.querySelectorAll('[data-filter-key]')];
  const panel = document.createElement('form');
  panel.className = 'ledger-column-filter-panel';
  panel.hidden = true;
  panel.setAttribute('role', 'dialog');
  panel.setAttribute('aria-label', '列筛选');
  const heading = document.createElement('strong');
  const options = document.createElement('div');
  options.className = 'ledger-filter-options';
  for (const [value, text] of [['contains', '包含'], ['not_contains', '不包含'], ['eq', '等于'], ['ne', '不等于'], ['starts', '以……开始'], ['ends', '以……结束'], ['empty', '为空'], ['not_empty', '不为空']]) {
    const label = document.createElement('label');
    const radio = document.createElement('input');
    radio.type = 'radio'; radio.name = 'operator'; radio.value = value;
    label.append(radio, document.createTextNode(text)); options.append(label);
  }
  const input = document.createElement('input');
  input.type = 'text'; input.maxLength = 160; input.setAttribute('aria-label', '筛选内容');
  const actions = document.createElement('div');
  actions.className = 'ledger-filter-actions';
  const reset = document.createElement('button');
  reset.type = 'button'; reset.textContent = '重置';
  const apply = document.createElement('button');
  apply.type = 'submit'; apply.textContent = '确定';
  actions.append(reset, apply); panel.append(heading, options, input, actions); document.body.append(panel);
  let anchor = null;
  const operator = () => options.querySelector('input:checked')?.value || 'contains';
  const updateInput = () => {
    input.disabled = ['empty', 'not_empty'].includes(operator());
    input.required = !input.disabled;
  };
  options.addEventListener('change', updateInput);
  const close = (restoreFocus = false) => {
    const previous = anchor;
    panel.hidden = true;
    anchor?.setAttribute('aria-expanded', 'false'); anchor = null;
    if (restoreFocus) previous?.focus();
  };
  const position = () => {
    if (!anchor) return;
    const rect = anchor.getBoundingClientRect();
    const width = panel.offsetWidth, height = panel.offsetHeight;
    panel.style.left = Math.max(8, Math.min(rect.left, window.innerWidth - width - 8)) + 'px';
    panel.style.top = Math.max(8, Math.min(rect.bottom + 4, window.innerHeight - height - 8)) + 'px';
  };
  for (const button of buttons) {
    button.addEventListener('click', () => {
      if (anchor === button) { close(true); return; }
      close(); anchor = button;
      const prefix = 'cf_' + button.dataset.filterKey;
      const selected = query.elements.namedItem(prefix + '_op')?.value || 'contains';
      heading.textContent = '筛选：' + button.dataset.filterLabel;
      for (const radio of options.querySelectorAll('input')) radio.checked = radio.value === selected;
      input.value = query.elements.namedItem(prefix + '_value')?.value || '';
      updateInput(); panel.hidden = false; button.setAttribute('aria-expanded', 'true');
      position(); (input.disabled ? options.querySelector('input:checked') : input).focus();
    });
  }
  const submitFilter = clear => {
    if (!anchor) return;
    const prefix = 'cf_' + anchor.dataset.filterKey;
    for (const suffix of ['_op', '_value']) query.elements.namedItem(prefix + suffix)?.remove();
    if (!clear) {
      for (const [suffix, value] of [['_op', operator()], ['_value', input.disabled ? '' : input.value.trim()]]) {
        const hidden = document.createElement('input');
        hidden.type = 'hidden'; hidden.name = prefix + suffix; hidden.value = value; query.append(hidden);
      }
    }
    const pageInput = query.elements.namedItem('page');
    if (pageInput) pageInput.value = '1';
    close(); query.requestSubmit();
  };
  panel.addEventListener('submit', event => {
    event.preventDefault();
    if (!input.disabled && !input.value.trim()) { input.focus(); return; }
    submitFilter(false);
  });
  reset.addEventListener('click', () => submitFilter(true));
  document.addEventListener('pointerdown', event => {
    if (anchor && !panel.contains(event.target) && !buttons.some(button => button.contains(event.target))) close();
  });
  document.addEventListener('keydown', event => {
    if (anchor && event.key === 'Escape') { event.preventDefault(); close(true); }
  });
  // Keep the menu attached to its header through horizontal/vertical scrolling.
  window.addEventListener('resize', position);
  document.addEventListener('scroll', position, true);
})();
