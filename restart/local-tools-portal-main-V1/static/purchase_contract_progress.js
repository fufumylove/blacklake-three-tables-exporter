(() => {
  const dialog = document.querySelector('.pc-progress-dialog');
  if (!dialog || typeof dialog.showModal !== 'function') return;
  const panel = dialog.querySelector('[data-progress-content]');
  let request;
  dialog.addEventListener('close', () => request?.abort());
  document.addEventListener('click', async (event) => {
    const link = event.target.closest('a[data-contract-progress]');
    if (!link || event.defaultPrevented || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    request?.abort();
    const controller = new AbortController();
    request = controller;
    panel.textContent = '正在读取合同流程…';
    dialog.showModal();
    dialog.scrollTop = 0;
    try {
      const result = await fetch(link.href, {
        headers: {'X-Contract-View': 'timeline'},
        signal: controller.signal
      });
      if (!result.ok) throw new Error();
      const doc = new DOMParser().parseFromString(await result.text(), 'text/html');
      const sheet = doc.querySelector('[data-contract-timeline]');
      if (!sheet) throw new Error();
      if (!controller.signal.aborted) panel.replaceChildren(sheet);
    } catch {
      if (controller.signal.aborted) return;
      const retry = document.createElement('a');
      retry.href = link.href;
      retry.className = 'pc-action';
      retry.textContent = '重新打开合同流程';
      panel.replaceChildren('暂时无法读取。', retry);
    }
  });
})();
