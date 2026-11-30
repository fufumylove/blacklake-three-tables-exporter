(() => {
  let pending;
  const status = (text) => {
    const element = document.querySelector('.mail-load-status');
    if (element) { element.textContent = text; element.hidden = !text; }
  };
  document.addEventListener('input', (event) => {
    const formPanel = event.target.closest('.mail-ai-panel');
    if (formPanel) formPanel.dataset.dirty = 'true';
    if (!event.target.matches('[data-mail-search]')) return;
    const query = event.target.value.trim().toLocaleLowerCase();
    let visible = 0;
    document.querySelectorAll('[data-mail-message]').forEach(row => {
      row.hidden = !row.textContent.toLocaleLowerCase().includes(query);
      if (!row.hidden) visible++;
    });
    const empty = document.querySelector('.mail-search-empty');
    if (empty) empty.hidden = !query || visible > 0;
  });
  document.addEventListener('click', async (event) => {
    const ai = event.target.closest('[data-mail-ai]');
    if (ai) {
      const panel = document.querySelector('#mail-ai-panel');
      if (panel) { panel.open = true; panel.scrollIntoView({behavior:'smooth', block:'nearest'}); panel.querySelector('textarea')?.focus({preventScroll:true}); }
      return;
    }
    const link = event.target.closest('[data-mail-message]');
    if (!link || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    if (document.querySelector('#mail-ai-panel')?.dataset.dirty === 'true'
        && !window.confirm('回复要求尚未提交，切换邮件会清空这些内容。是否继续？')) return;
    pending?.abort();
    const controller = new AbortController();
    pending = controller;
    status('正在读取邮件…');
    try {
      const response = await fetch(link.href, {signal:controller.signal, cache:'no-store', credentials:'same-origin'});
      const html = new DOMParser().parseFromString(await response.text(), 'text/html');
      if (controller.signal.aborted) return;
      const reader = html.querySelector('.mail-reader');
      if (!response.ok || !reader || response.redirected) { location.assign(response.url || link.href); return; }
      document.querySelector('.mail-reader').replaceWith(reader);
      document.querySelector('#mail-workspace').classList.add('has-message');
      document.querySelectorAll('[data-mail-message]').forEach(row => { row.classList.remove('is-selected'); row.removeAttribute('aria-current'); });
      link.classList.add('is-selected'); link.setAttribute('aria-current','true');
      history.pushState(null, '', link.href);
      document.title = html.title;
      window.lucide?.createIcons();
      reader.querySelector('h1')?.focus({preventScroll:true});
      status('');
    } catch (error) {
      if (error.name !== 'AbortError') status('读取失败，请再次点击邮件重试。');
    }
  });
  window.addEventListener('popstate', () => location.reload());
})();
