(() => {
  const dialog = document.querySelector('#contract-amendment-dialog');
  const trigger = document.querySelector('[data-amendment-open]');
  if (dialog && trigger) {
    trigger.addEventListener('click', () => dialog.showModal());
    dialog.querySelector('[data-amendment-close]').addEventListener('click', () => dialog.close());
    dialog.addEventListener('close', () => {
      const url = new URL(window.location.href);
      url.searchParams.delete('amendment');
      history.replaceState(null, '', url);
      trigger.focus();
    });
    if (dialog.dataset.autoOpen === 'true') dialog.showModal();
  }
  const kind = document.querySelector('#am-kind');
  if (!kind) return;
  function update() {
    document.querySelectorAll('[data-kinds]').forEach(group => {
      const enabled = group.dataset.kinds.split(' ').includes(kind.value);
      group.hidden = !enabled;
      group.querySelectorAll('input,select,textarea,button').forEach(input => { input.disabled = !enabled; });
    });
  }
  kind.addEventListener('change', update); update();
})();
