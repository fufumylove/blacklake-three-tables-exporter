/* Section navigation stays inside the current document and never submits its form. */
(() => {
  const main = document.querySelector('.erp-main.erp-detail');
  const heading = main?.querySelector('.erp-detail-heading');
  if (!heading) return;
  const sections = Array.from(main.querySelectorAll('h2, details > summary'))
    .filter(node => !node.closest('template, dialog, [hidden]') && !node.parentElement.closest('details details'));
  const revealers = new Map();
  const nav = document.createElement('nav');
  nav.className = 'erp-detail-nav';
  nav.setAttribute('aria-label', '单据内容导航');
  sections.forEach((label, index) => {
    const title = label.textContent.trim();
    const section = label.matches('summary') ? label.parentElement : label.closest('section') || label;
    if (!section.id) section.id = `erp-detail-section-${index + 1}`;
    section.classList.add('erp-detail-target');
    const button = document.createElement('button');
    button.type = 'button';
    button.textContent = title;
    button.setAttribute('aria-controls', section.id);
    button.addEventListener('click', () => {
      if (section.matches('details')) section.open = true;
      revealers.get(section)?.();
      // Account for wrapped toolbars, embedded tabs and small-screen layout.
      const sticky = getComputedStyle(heading).position === 'sticky';
      section.style.scrollMarginTop = `${sticky ? heading.offsetHeight + 12 : 12}px`;
      section.scrollIntoView({block: 'start', behavior: 'instant'});
      const focusTarget = label.matches('summary') ? label : section;
      if (!focusTarget.hasAttribute('tabindex') && !focusTarget.matches('summary')) {
        focusTarget.tabIndex = -1;
      }
      focusTarget.focus({preventScroll: true});
    });
    nav.append(button);
    // Keep the original form and field nodes in place: collapsing never disables
    // fields or changes which form owns a line item.
    if (!section.matches('section')) return;
    const sectionHeader = Array.from(section.children).find(child => child.contains(label));
    if (!sectionHeader) return;
    sectionHeader.classList.add('erp-section-header');
    const toggle = document.createElement('button');
    toggle.type = 'button';
    toggle.className = 'erp-section-toggle';
    toggle.setAttribute('aria-label', `收起${title}`);
    toggle.setAttribute('aria-expanded', 'true');
    toggle.textContent = '▾';
    label.prepend(toggle);
    // Only explicitly named header fields appear in the folded summary. Keep
    // references to the original controls so unsaved input is shown verbatim.
    const summaryLabels = (section.dataset.summaryLabels || '').split('|').filter(Boolean);
    const summaryFields = Array.from(section.querySelectorAll('label, dt')).flatMap(field => {
      const name = Array.from(field.childNodes).filter(node => node.nodeType === Node.TEXT_NODE)
        .map(node => node.textContent).join('').trim().replace(/\s*\*$/, '');
      if (!summaryLabels.includes(name)) return [];
      const valueNode = field.matches('dt') ? field.nextElementSibling : field.querySelector('input:not([type="hidden"]), select, textarea');
      return valueNode ? [{name, valueNode}] : [];
    });
    const summary = document.createElement('span');
    summary.className = 'erp-section-summary';
    const updateSummary = () => {
      summary.replaceChildren(...summaryFields.map(({name, valueNode}) => {
        const value = valueNode.matches('select')
          ? (valueNode.value ? valueNode.selectedOptions[0]?.textContent : '')
          : (valueNode.matches('input, textarea') ? valueNode.value : valueNode.textContent);
        const item = document.createElement('span');
        item.textContent = `${name}：${value?.trim() || '未填写'}`;
        return item;
      }));
    };
    if (summaryFields.length) {
      label.append(summary);
      // Refresh after other form handlers have filled dependent fields.
      const refreshSummary = () => queueMicrotask(updateSummary);
      section.addEventListener('input', refreshSummary);
      section.addEventListener('change', refreshSummary);
    }
    const reveal = () => {
      section.classList.remove('erp-section-collapsed');
      toggle.setAttribute('aria-expanded', 'true');
      toggle.setAttribute('aria-label', `收起${title}`);
      toggle.textContent = '▾';
    };
    revealers.set(section, reveal);
    // Toolbar actions such as adding a line must reveal the resulting rows.
    sectionHeader.addEventListener('click', event => {
      const action = event.target.closest('button');
      if (action && action !== toggle) reveal();
    });
    toggle.addEventListener('click', () => {
      if (section.classList.contains('erp-section-collapsed')) return reveal();
      updateSummary();
      section.classList.add('erp-section-collapsed');
      toggle.setAttribute('aria-expanded', 'false');
      toggle.setAttribute('aria-label', `展开${title}`);
      toggle.textContent = '▸';
    });
    const grid = section.querySelector('.erp-grid-scroll');
    if (!grid || grid.closest('section') !== section || section.getAttribute('aria-label') === '关联单据') return;
    const expand = document.createElement('button');
    expand.type = 'button';
    expand.className = 'erp-lines-expand';
    expand.textContent = '展开全部行';
    expand.setAttribute('aria-expanded', 'false');
    expand.setAttribute('aria-label', `展开${title}全部行`);
    label.append(expand);
    expand.addEventListener('click', () => {
      reveal();
      const expanded = grid.classList.toggle('erp-grid-expanded');
      expand.textContent = expanded ? '恢复表格高度' : '展开全部行';
      expand.setAttribute('aria-expanded', String(expanded));
      expand.setAttribute('aria-label', expanded ? `恢复${title}表格高度` : `展开${title}全部行`);
    });
  });
  if (sections.length > 1) heading.append(nav);
  // Native form validation must be able to focus a required field even when
  // its section was folded before the user clicked the fixed Save button.
  main.addEventListener('invalid', event => {
    let section = event.target.closest('section, details');
    while (section) {
      if (section.matches('details')) section.open = true;
      revealers.get(section)?.();
      section = section.parentElement.closest('section, details');
    }
  }, true);
  window.addEventListener('beforeprint', () => revealers.forEach(reveal => reveal()));
})();
