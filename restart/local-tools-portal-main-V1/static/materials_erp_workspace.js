/* Each open page owns a live frame: switching never destroys forms or scroll state. */
(() => {
  'use strict';
  const browserURL = value => window.PortalMount?.url(value) || value;
  const workspace = new URL(browserURL(document.body.dataset.workspaceUrl), location.origin);
  const root = workspace.pathname.slice(0, -'workspace'.length);
  const tablist = document.getElementById('workspace-tabs');
  const pages = document.getElementById('workspace-pages');
  const empty = document.getElementById('workspace-empty');
  const categories = [...document.querySelectorAll('.workspace-category')];
  const entries = [...document.querySelectorAll('[data-open-tab]')];
  const tabs = [];
  let active = null;
  let sequence = 0;
  const safeURL = value => {
    if (typeof value !== 'string' || !value) return null;
    try {
      const url = new URL(browserURL(value), location.href);
      if (url.origin !== location.origin || !url.pathname.startsWith(root) || url.pathname === workspace.pathname || /%2f|%5c/i.test(url.pathname)) return null;
      return url;
    } catch (_) { return null; }
  };
  const pageKey = url => {
    const key = url.pathname + '?kind=' + (url.searchParams.get('kind') || '') + '&view=' + (url.searchParams.get('view') || '') + '&create=' + (url.searchParams.get('create') === '1' ? '1' : '');
    if (url.pathname === root + 'purchase/payments/new') {
      return key + '&order_id=' + (url.searchParams.get('order_id') || '');
    }
    // Different master lists/filters must not reuse an unrelated print preview.
    if (url.pathname === root + 'print/master/0') {
      return key + '&' + new URLSearchParams(['category', 'q', 'status'].map(name => [name, url.searchParams.get(name) || '']));
    }
    return key;
  };
  let menuCloseTimer = null;
  let menuOpenTimer = null;
  const cancelMenuTimers = () => {
    if (menuCloseTimer !== null) clearTimeout(menuCloseTimer);
    if (menuOpenTimer !== null) clearTimeout(menuOpenTimer);
    menuCloseTimer = menuOpenTimer = null;
  };
  const closeMenus = () => {
    cancelMenuTimers();
    categories.forEach(category => {
      category.querySelector('button').setAttribute('aria-expanded', 'false');
      category.querySelector('section').hidden = true;
    });
  };
  const anyDirty = () => tabs.some(tab => tab.dirty);
  function activate(tab, push = true) {
    active = tab;
    if (tab?.needsRefresh && !tab.dirty) {
      tab.needsRefresh = false;
      tab.frame.src = tab.url.href;
    }
    for (const current of tabs) {
      const selected = current === tab;
      current.element.setAttribute('aria-selected', String(selected));
      current.button.tabIndex = selected ? 0 : -1;
      current.frame.hidden = !selected;
    }
    empty.hidden = tabs.length > 0;
    categories.forEach(category => category.classList.toggle('active', !!tab && [...category.querySelectorAll('a')].some(a => pageKey(new URL(a.href)) === pageKey(tab.url))));
    if (tab) tab.element.scrollIntoView({block: 'nearest', inline: 'nearest'});
    document.title = tab ? `${tab.label.textContent} - 物料 ERP` : '物料 ERP';
    if (push) {
      const url = new URL(workspace);
      if (tab) url.searchParams.set('open', tab.url.pathname + tab.url.search);
      history.replaceState(null, '', url);
    }
  }
  function markDirty(tab) {
    tab.dirty = true;
    tab.element.classList.add('dirty');
  }
  const confirmation = document.getElementById('workspace-confirm');
  function confirmDiscard(action) {
    if (confirmation.open) return Promise.resolve(false);
    document.getElementById('workspace-confirm-message').textContent = `此标签页有未保存的内容，${action}后将丢失。`;
    document.getElementById('workspace-confirm-accept').textContent = `放弃并${action}`;
    return new Promise(resolve => {
      confirmation.returnValue = '';
      confirmation.addEventListener('close', () => resolve(confirmation.returnValue === 'discard'), {once: true});
      confirmation.showModal();
      document.getElementById('workspace-confirm-cancel').focus();
    });
  }
  document.getElementById('workspace-confirm-cancel').addEventListener('click', () => confirmation.close('keep'));
  document.getElementById('workspace-confirm-accept').addEventListener('click', () => confirmation.close('discard'));
  async function close(tab) {
    if (tab.dirty && !(await confirmDiscard('关闭'))) return;
    const index = tabs.indexOf(tab);
    tabs.splice(index, 1);
    tab.frame.remove(); tab.element.remove();
    if (active === tab) activate(tabs[Math.min(index, tabs.length - 1)] || null);
  }
  function bindPage(tab) {
    let doc, url;
    try { doc = tab.frame.contentDocument; url = safeURL(tab.frame.contentWindow.location.href); } catch (_) { return; }
    if (!doc) return;
    // Clicks inside a business frame do not bubble to the workspace document.
    doc.addEventListener('pointerdown', closeMenus);
    // An expired login must leave the frame so the portal's normal login flow works.
    if (!url) {
      const target = new URL(tab.frame.contentWindow.location.href);
      if (target.origin === location.origin && /\/login\/?$/.test(target.pathname)) location.assign(target.href);
      return;
    }
    // A successful create redirects to its list. Reuse the original list tab
    // and keep its filters instead of leaving two copies of the same list.
    if (tab.url.searchParams.get('create') === '1' && url.searchParams.get('create') !== '1') {
      const list = tabs.find(item => item !== tab && pageKey(item.url) === pageKey(url));
      if (list) {
        tab.dirty = false;
        close(tab);
        if (!list.dirty) list.frame.src = list.url.href;
        activate(list);
        return;
      }
    }
    const paymentOrder = doc.querySelector('[data-payment-order-id]')?.dataset.paymentOrderId;
    if (paymentOrder) {
      for (const related of tabs) {
        if (related !== tab && (related.url.pathname === root + 'purchase/' + paymentOrder || related.url.pathname === root + 'purchase/payments')) {
          related.needsRefresh = true;
        }
      }
    }
    tab.url = url;
    doc.documentElement.classList.add('erp-embedded');
    tab.dirty = false; tab.element.classList.remove('dirty');
    const dirtyForms = new Set([...doc.querySelectorAll('form[data-has-submitted="1"]')]);
    if (doc.querySelector('[data-has-submitted="1"]')) markDirty(tab);
    const heading = doc.querySelector('h1');
    tab.label.textContent = (heading?.textContent || doc.title || '业务页面').trim().replace(/\s*-\s*物料 ERP$/, '');
    if (url.pathname.startsWith(root + 'print/')) tab.label.textContent = '打印预览 · ' + tab.label.textContent;
    tab.frame.title = tab.label.textContent;
    tab.closeButton.setAttribute('aria-label', `关闭${tab.label.textContent}`);
    if (active === tab) activate(tab);
    const changed = event => {
      const form = event.target.closest('form');
      if (form?.method.toLowerCase() === 'post') { dirtyForms.add(form); markDirty(tab); }
    };
    doc.addEventListener('input', changed);
    doc.addEventListener('change', changed);
    // Capture before the row handler detaches the button from its form.
    doc.addEventListener('click', event => {
      if (event.target.closest('[data-remove-line]')) changed(event);
    }, true);
    const approvedSubmissions = new WeakSet();
    doc.addEventListener('submit', async event => {
      const form = event.target;
      if (approvedSubmissions.delete(form) || event.defaultPrevented || form.method.toLowerCase() === 'dialog') return;
      // A query or a different action form must not silently discard a draft
      // in this tab. Submitting that draft itself remains normal.
      if (!tab.dirty || (form.method.toLowerCase() === 'post' && dirtyForms.size === 1 && dirtyForms.has(form))) return;
      event.preventDefault();
      const submitter = event.submitter;
      if (!await confirmDiscard(form.method.toLowerCase() === 'get' ? '查询' : '继续操作')) return;
      if (!tabs.includes(tab) || tab.frame.contentDocument !== doc || !form.isConnected) return;
      approvedSubmissions.add(form);
      form.requestSubmit(submitter || undefined);
      approvedSubmissions.delete(form);
    });
    doc.addEventListener('click', async event => {
      const anchor = event.target.closest('a[href]');
      if (!anchor || event.defaultPrevented || event.button || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey || anchor.hasAttribute('download')) return;
      const target = safeURL(anchor.href);
      if (!target || /\/(download|failures|template)(\/|$)|\.(xlsx|csv|pdf)$/i.test(target.pathname)) return;
      if (target.href.split('#')[0] === url.href.split('#')[0] && target.hash) return;
      // Filters, pagination and paper choices remain in the current page.
      if (pageKey(target) === pageKey(url) && anchor.target !== '_blank') {
        if (tab.dirty) {
          event.preventDefault();
          if (await confirmDiscard('跳转') && tabs.includes(tab) && tab.frame.contentDocument === doc) tab.frame.src = target.href;
        }
        return;
      }
      event.preventDefault();
      open(target.href, anchor.textContent.trim());
    });
  }
  function open(value, title = '正在打开…') {
    const url = safeURL(value);
    if (!url) return;
    const existing = tabs.find(tab => pageKey(tab.url) === pageKey(url));
    if (existing) { activate(existing); closeMenus(); return; }
    const id = ++sequence;
    const element = document.createElement('div');
    element.className = 'workspace-tab'; element.role = 'tab'; element.id = `erp-tab-${id}`;
    element.setAttribute('aria-controls', `erp-page-${id}`);
    const button = document.createElement('button'); button.className = 'workspace-tab-label';
    const label = document.createElement('span'); label.textContent = title;
    button.append(label);
    const closeButton = document.createElement('button'); closeButton.className = 'workspace-tab-close'; closeButton.textContent = '×';
    closeButton.setAttribute('aria-label', `关闭${title}`);
    element.append(button, closeButton); tablist.append(element);
    const frame = document.createElement('iframe'); frame.id = `erp-page-${id}`; frame.title = title;
    frame.setAttribute('role', 'tabpanel'); frame.setAttribute('aria-labelledby', element.id);
    const tab = {url, element, button, closeButton, label, frame, dirty: false};
    tabs.push(tab);
    button.addEventListener('click', () => activate(tab));
    closeButton.addEventListener('click', () => close(tab));
    frame.addEventListener('load', () => bindPage(tab));
    frame.src = url.href; pages.append(frame);
    activate(tab); closeMenus();
  }
  for (const category of categories) {
    const button = category.querySelector('button');
    const panel = category.querySelector('section');
    const show = () => {
      cancelMenuTimers();
      if (!panel.hidden) return;
      closeMenus(); button.setAttribute('aria-expanded', 'true');
      panel.hidden = false;
      panel.style.top = `${Math.max(10, Math.min(button.getBoundingClientRect().top, innerHeight - panel.offsetHeight - 14))}px`;
    };
    category.addEventListener('pointerenter', event => {
      if (event.pointerType !== 'mouse') return;
      cancelMenuTimers();
      // Briefly crossing another module on a diagonal must not replace the menu.
      if (panel.hidden && categories.some(item => !item.querySelector('section').hidden)) {
        menuOpenTimer = setTimeout(show, 160);
      } else show();
    });
    category.addEventListener('pointerleave', () => {
      cancelMenuTimers();
      // Allow time to cross the gutter or return after briefly leaving the panel.
      menuCloseTimer = setTimeout(closeMenus, 500);
    });
    panel.addEventListener('pointerenter', cancelMenuTimers);
    category.addEventListener('focusin', cancelMenuTimers);
    category.addEventListener('focusout', event => {
      if (!panel.hidden && !category.contains(event.relatedTarget)) closeMenus();
    });
    button.addEventListener('click', show);
    button.addEventListener('keydown', event => { if (event.key === 'ArrowRight' || event.key === 'ArrowDown') { event.preventDefault(); show(); category.querySelector('a')?.focus(); } });
  }
  for (const entry of entries) entry.addEventListener('click', event => {
    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault(); open(entry.href, entry.textContent.replace('↗', '').trim());
  });
  document.addEventListener('click', event => { if (!event.target.closest('.workspace-category')) closeMenus(); });
  document.addEventListener('keydown', event => {
    if (event.key === 'Escape') { const expanded = document.querySelector('[aria-expanded=true]'); closeMenus(); expanded?.focus(); }
  });
  tablist.addEventListener('keydown', event => {
    const index = tabs.indexOf(active);
    let next;
    if (event.key === 'ArrowRight') next = tabs[(index + 1) % tabs.length];
    if (event.key === 'ArrowLeft') next = tabs[(index - 1 + tabs.length) % tabs.length];
    if (event.key === 'Home') next = tabs[0];
    if (event.key === 'End') next = tabs.at(-1);
    if (next) { event.preventDefault(); activate(next); next.button.focus(); }
  });
  document.getElementById('workspace-refresh').addEventListener('click', async () => {
    const tab = active;
    if (tab && (!tab.dirty || await confirmDiscard('刷新'))) tab.frame.src = tab.url.href;
  });
  addEventListener('beforeunload', event => { if (anyDirty()) { event.preventDefault(); event.returnValue = ''; } });
  const requested = new URL(location.href).searchParams.get('open');
  open(safeURL(requested || '')?.href || entries[0]?.href);
})();
