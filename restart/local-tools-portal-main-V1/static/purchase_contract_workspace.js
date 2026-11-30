(() => {
  'use strict';
  if (window.lucide) window.lucide.createIcons();
  const viewToggle = document.querySelector('[data-contract-view-toggle]');
  const collection = document.querySelector('[data-contract-collection]');
  if (viewToggle && collection) {
    const storageKey = 'purchase-contracts-view';
    const setView = view => {
      collection.classList.toggle('pc-list-view', view === 'list');
      viewToggle.querySelectorAll('[data-contract-view]').forEach(button => {
        button.setAttribute('aria-pressed', String(button.dataset.contractView === view));
      });
    };
    let saved = 'grid';
    try { if (localStorage.getItem(storageKey) === 'list') saved = 'list'; } catch (_) { /* Storage may be disabled. */ }
    setView(saved);
    viewToggle.hidden = false;
    viewToggle.querySelectorAll('[data-contract-view]').forEach(button => {
      button.addEventListener('click', () => {
        const view = button.dataset.contractView;
        setView(view);
        try { localStorage.setItem(storageKey, view); } catch (_) { /* Switching still works without storage. */ }
      });
    });
  }
  const search = document.querySelector('[data-inbox-search]');
  if (search) search.addEventListener('input', () => {
    const query = search.value.trim().toLocaleLowerCase();
    let visible = 0;
    document.querySelectorAll('.pc-inbox [data-contract-card]').forEach(card => {
      card.hidden = !card.dataset.search.toLocaleLowerCase().includes(query);
      if (!card.hidden) visible++;
    });
    document.querySelector('[data-inbox-empty]').hidden = visible !== 0;
  });
  document.querySelectorAll('[data-document-tab]').forEach(tab => {
    tab.addEventListener('click', () => {
      document.querySelectorAll('[data-document-tab]').forEach(item => item.classList.toggle('is-active', item === tab));
      const download = document.querySelector('[data-document-download]');
      const open = document.querySelector('[data-document-open]');
      if (download) download.href = tab.dataset.download;
      if (open) open.href = tab.href;
    });
  });
})();
