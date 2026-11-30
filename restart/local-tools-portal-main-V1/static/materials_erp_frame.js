(() => {
  if (window.top !== window.self) {
    document.documentElement.classList.add('erp-embedded');
  } else if (document.currentScript.dataset.method === 'GET') {
    const value = document.currentScript.dataset.workspace;
    const workspace = new URL(window.PortalMount?.url(value) || value, location.origin);
    workspace.searchParams.set('open', location.pathname + location.search);
    location.replace(workspace.href);
  }
})();
