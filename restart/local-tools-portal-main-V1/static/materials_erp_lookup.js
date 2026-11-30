/* Search existing select options; the original control owns values and business events. */
(() => {
  const dialog = document.getElementById('erp-lookup');
  if (!dialog || typeof dialog.showModal !== 'function') return;
  const search = dialog.querySelector('[data-lookup-query]');
  const title = dialog.querySelector('[data-lookup-title]');
  const current = dialog.querySelector('[data-lookup-current]');
  const count = dialog.querySelector('[data-lookup-count]');
  const results = dialog.querySelector('[data-lookup-results]');
  const selector = 'select[data-erp-lookup]';
  let target, trigger;
  let inlineInput, inlineSelect, matches = [], active = -1;
  const popup = document.createElement('div');
  popup.id = 'erp-inline-matches';
  popup.className = 'erp-inline-matches';
  popup.setAttribute('role', 'listbox');
  popup.hidden = true;
  document.body.append(popup);
  function closeMatches() {
    popup.hidden = true;
    inlineInput?.setAttribute('aria-expanded', 'false');
    inlineInput?.removeAttribute('aria-activedescendant');
    active = -1;
  }
  function chooseOption(select, option) {
    if (!select?.isConnected || select.matches(':disabled') || !select.contains(option) || !available(option, select)) return;
    if (select.value !== option.value) {
      select.value = option.value;
      select.dispatchEvent(new Event('input', {bubbles: true}));
      select.dispatchEvent(new Event('change', {bubbles: true}));
    }
    const input = select.parentElement.querySelector('[data-inline-lookup]');
    if (input?.hasAttribute('data-free-lookup')) {
      input.value = option.dataset.lookupText || option.value;
      input.dispatchEvent(new Event('input', {bubbles: true}));
    } else if (input?.hasAttribute('data-compact-lookup')) {
      input.value = option.value ? (option.dataset.lookupText || option.textContent.trim()) : '';
      input.setCustomValidity('');
    } else if (input && !input.hasAttribute('data-lookup-value')) input.value = '';
  }
  function renderMatches(input, showAll = false) {
    inlineInput = input;
    inlineSelect = input.parentElement.querySelector(selector);
    if (!inlineSelect || inlineSelect.matches(':disabled')) { closeMatches(); return; }
    const words = showAll ? [] : input.value.trim().toLocaleLowerCase().split(/\s+/).filter(Boolean);
    matches = Array.from(inlineSelect.options).filter(option => (option.value || input.closest('.product-form-section')) && available(option, inlineSelect) &&
      words.every(word => option.textContent.toLocaleLowerCase().includes(word)));
    popup.replaceChildren();
    const productField = input.closest('.product-form-section');
    (productField ? input.parentElement : document.body).append(popup);
    const supplierList = inlineSelect.hasAttribute('data-purchase-supplier');
    popup.classList.toggle('erp-inline-suppliers', supplierList);
    popup.setAttribute('aria-label', supplierList ? '供应商列表' : '匹配资料');
    if (supplierList) {
      const header = document.createElement('div');
      header.className = 'erp-inline-columns erp-inline-header';
      header.setAttribute('aria-hidden', 'true');
      for (const heading of ['供应商编码', '供应商名称']) {
        const cell = document.createElement('span');
        cell.textContent = heading;
        header.append(cell);
      }
      popup.append(header);
    }
    active = -1;
    input.removeAttribute('aria-activedescendant');
    for (const [index, option] of matches.slice(0, 50).entries()) {
      const item = document.createElement('div');
      item.id = `erp-inline-match-${index}`;
      item.setAttribute('role', 'option');
      item.setAttribute('aria-selected', 'false');
      if (supplierList) {
        item.className = 'erp-inline-columns';
        for (const text of [option.dataset.lookupCode || '', option.dataset.lookupName || option.textContent.trim()]) {
          const cell = document.createElement('span');
          cell.textContent = text;
          item.append(cell);
        }
      } else {
        item.textContent = option.textContent.trim();
      }
      item.addEventListener('mousedown', event => event.preventDefault());
      item.addEventListener('click', event => {
        event.preventDefault();
        chooseOption(inlineSelect, option);
        closeMatches();
        input.focus();
      });
      popup.append(item);
    }
    const hint = document.createElement('div');
    hint.className = 'erp-inline-hint';
    hint.textContent = matches.length ? (matches.length > 50 ? '显示前 50 项，请继续输入缩小范围' : (supplierList ? '选择已有供应商，也可直接手工填写名称' : '点击候选项或用方向键、回车选择')) : (input.hasAttribute('data-lookup-value') ? (input.hasAttribute('data-free-lookup') ? '没有匹配单位，可直接手工填写' : '没有匹配资料，可直接使用填写的供应商名称') : '没有匹配资料，请修改编码或名称');
    popup.append(hint);
    popup.hidden = false;
    input.setAttribute('aria-expanded', 'true');
    if (productField) {
      for (const key of ['width', 'left', 'maxHeight', 'top', 'bottom']) popup.style[key] = '';
      return;
    }
    const rect = input.getBoundingClientRect();
    const width = Math.min(Math.max(rect.width, 320), window.innerWidth - 16);
    popup.style.width = `${width}px`;
    popup.style.left = `${Math.max(8, Math.min(rect.left, window.innerWidth - width - 8))}px`;
    const below = window.innerHeight - rect.bottom - 8;
    const above = below < 180 && rect.top > below;
    popup.style.maxHeight = `${Math.max(60, Math.min(280, above ? rect.top - 8 : below))}px`;
    popup.style.top = above ? 'auto' : `${rect.bottom + 2}px`;
    popup.style.bottom = above ? `${window.innerHeight - rect.top + 2}px` : 'auto';
  }
  const label = select => select.getAttribute('aria-label') || select.dataset.erpLookup ||
    Array.from(select.labels || []).map(item => Array.from(item.childNodes)
      .filter(node => node.nodeType === Node.TEXT_NODE).map(node => node.textContent).join(''))
      .join(' ').trim() || '资料';
  function enhance(root) {
    const selects = [...(root.matches?.(selector) ? [root] : []), ...root.querySelectorAll(selector)];
    for (const select of selects) {
      // Keep an implicit label's name stable when adding a second interactive control.
      if (!select.hasAttribute('aria-label') && select.closest('label')) select.setAttribute('aria-label', label(select));
      let wrapper = select.parentElement;
      if (!wrapper.matches('[data-lookup-control]')) {
        wrapper = document.createElement('span');
        wrapper.dataset.lookupControl = '';
        wrapper.className = 'erp-lookup-control';
        select.before(wrapper);
        wrapper.append(select);
        const button = document.createElement('button');
        button.type = 'button';
        button.dataset.openLookup = '';
        button.textContent = '查找';
        button.setAttribute('aria-haspopup', 'dialog');
        wrapper.append(button);
      }
      const button = wrapper.querySelector('[data-open-lookup]');
      const productField = select.closest('.product-form-section');
      if (productField) { select.hidden = true; if (button) button.hidden = true; }
      let input = wrapper.querySelector('[data-inline-lookup]');
      if (!input) {
        input = document.createElement('input');
        input.type = 'text';
        input.dataset.inlineLookup = '';
        input.autocomplete = 'off';
        input.placeholder = '输入编码或名称匹配';
        wrapper.prepend(input);
      }
      if (select.closest('[data-purchase-entry], .product-form-section') && !input.hasAttribute('data-lookup-value')) {
        select.hidden = true;
        if (!input.hasAttribute('data-compact-lookup')) {
          input.dataset.compactLookup = '';
          const refresh = () => {
            const option = select.selectedOptions[0];
            input.value = select.value && option ? (option.dataset.lookupText || option.textContent.trim()) : '';
            input.setCustomValidity('');
          };
          refresh();
          if (productField) {
            input.placeholder = select.options[0]?.textContent.trim() || '输入编码或名称匹配';
            input.required = select.required;
            select.addEventListener('invalid', event => { event.preventDefault(); input.focus(); input.reportValidity(); });
            select.addEventListener('change', refresh);
            select.addEventListener('erp:lookup-refresh', refresh);
          }
        }
      }
      if (!input.hasAttribute('role')) {
        input.setAttribute('role', 'combobox');
        input.setAttribute('aria-autocomplete', 'list');
        input.setAttribute('aria-controls', popup.id);
        input.setAttribute('aria-expanded', 'false');
      }
      const inputLabel = input.hasAttribute('data-lookup-value') ? label(select) : `输入匹配${label(select)}`;
      if (input.getAttribute('aria-label') !== inputLabel) input.setAttribute('aria-label', inputLabel);
      input.disabled = select.matches(':disabled');
      const name = `查找${label(select)}`;
      if (button && button.getAttribute('aria-label') !== name) button.setAttribute('aria-label', name);
      if (button && button.disabled !== select.matches(':disabled')) button.disabled = select.matches(':disabled');
    }
  }
  function available(option, select = target) {
    return !option.disabled && !option.hidden && !option.parentElement?.matches('optgroup:disabled, optgroup[hidden]') &&
      !option.hasAttribute('data-unavailable') && !(select.required && option.value === '');
  }
  function render() {
    const words = search.value.trim().toLocaleLowerCase().split(/\s+/).filter(Boolean);
    const options = Array.from(target.options).filter(option => available(option) &&
      words.every(word => option.textContent.toLocaleLowerCase().includes(word)));
    count.textContent = options.length ? `找到 ${options.length} 项${options.length > 100 ? '，显示前 100 项，请输入更多关键词' : ''}` : '没有匹配项，请更换关键词。';
    results.replaceChildren();
    for (const option of options.slice(0, 100)) {
      const row = document.createElement('tr');
      const text = document.createElement('td');
      text.textContent = option.textContent;
      const action = document.createElement('td');
      const choose = document.createElement('button');
      choose.type = 'button';
      choose.textContent = option.selected ? '当前选择' : '选择';
      choose.setAttribute('aria-label', `选择 ${option.textContent.trim()}`);
      if (option.selected) row.className = 'erp-lookup-selected';
      choose.addEventListener('click', () => {
        if (!target?.isConnected || target.matches(':disabled') || !target.contains(option) || !available(option)) {
          dialog.close(); return;
        }
        chooseOption(target, option);
        dialog.close();
      });
      action.append(choose);
      row.append(text, action);
      results.append(row);
    }
  }
  document.addEventListener('click', event => {
    const button = event.target.closest('[data-open-lookup]');
    if (!button) return;
    const select = button.parentElement.querySelector(selector);
    if (!select || select.matches(':disabled')) return;
    // A search button can be inside an implicit label; don't activate its select as well.
    event.preventDefault();
    closeMatches();
    target = select;
    trigger = button;
    title.textContent = `选择${label(select)}`;
    current.textContent = `当前：${select.selectedOptions[0]?.textContent.trim() || '未选择'}`;
    search.value = '';
    render();
    dialog.showModal();
    search.focus();
  });
  const supplierInput = input => input.matches('[data-inline-lookup][data-lookup-value]') &&
    input.parentElement.querySelector('select[data-purchase-supplier]');
  document.addEventListener('focusin', event => {
    if (supplierInput(event.target) || event.target.matches('[data-compact-lookup], [data-free-lookup]')) renderMatches(event.target, true);
  });
  document.addEventListener('click', event => {
    if ((supplierInput(event.target) || event.target.matches('[data-compact-lookup], [data-free-lookup]')) && popup.hidden) renderMatches(event.target, true);
  });
  document.addEventListener('input', event => {
    const input = event.target;
    if (input.matches('[data-compact-lookup]')) {
      const select = input.parentElement.querySelector(selector);
      const typed = input.value;
      select.value = '';
      select.dispatchEvent(new Event('change', {bubbles: true}));
      input.value = typed;
      input.setCustomValidity(input.value.trim() ? '请从候选资料中选择' : '');
    }
    if (input.matches('[data-inline-lookup]')) renderMatches(input);
  });
  document.addEventListener('keydown', event => {
    if (!event.target.matches('[data-inline-lookup]') || event.isComposing) return;
    if (event.key === 'Escape') { closeMatches(); return; }
    if (!['ArrowDown', 'ArrowUp', 'Enter'].includes(event.key)) return;
    event.preventDefault();
    if (popup.hidden && event.key === 'Enter') return;
    if (popup.hidden) renderMatches(event.target);
    const items = popup.querySelectorAll('[role="option"]');
    if (!items.length) return;
    if (event.key === 'Enter') {
      if ((supplierInput(event.target) || event.target.hasAttribute('data-free-lookup')) && active < 0) { closeMatches(); return; }
      chooseOption(inlineSelect, matches[Math.max(active, 0)]);
      closeMatches();
      return;
    }
    active = active < 0 ? (event.key === 'ArrowDown' ? 0 : items.length - 1) :
      (active + (event.key === 'ArrowDown' ? 1 : -1) + items.length) % items.length;
    items.forEach((item, index) => item.setAttribute('aria-selected', String(index === active)));
    inlineInput.setAttribute('aria-activedescendant', items[active].id);
    items[active].scrollIntoView({block: 'nearest'});
  });
  document.addEventListener('focusout', event => {
    if (event.target.matches('[data-inline-lookup]')) closeMatches();
  });
  document.addEventListener('pointerdown', event => {
    if (!popup.contains(event.target) && event.target !== inlineInput) closeMatches();
  });
  window.addEventListener('resize', closeMatches);
  document.addEventListener('scroll', event => {
    if (!inlineInput?.closest('.product-form-section') && !popup.contains(event.target)) closeMatches();
  }, true);
  dialog.querySelector('[data-close-lookup]').addEventListener('click', () => dialog.close());
  dialog.addEventListener('close', () => { if (trigger?.isConnected) trigger.focus(); });
  search.addEventListener('input', render);
  search.addEventListener('keydown', event => {
    if (event.key === 'Enter') { event.preventDefault(); results.querySelector('button')?.focus(); }
  });
  enhance(document);
  new MutationObserver(records => {
    for (const record of records) {
      if (record.type === 'childList') {
        for (const node of record.addedNodes) if (node.nodeType === Node.ELEMENT_NODE) enhance(node);
      } else if (record.target.matches('select, fieldset, label')) {
        enhance(record.target.matches('label') ? record.target.parentElement : record.target);
      }
    }
  }).observe(document.body, {subtree: true, childList: true, attributes: true, attributeFilter: ['disabled', 'aria-label', 'id', 'for']});
})();
