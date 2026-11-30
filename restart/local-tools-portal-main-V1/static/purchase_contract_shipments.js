(() => {
  const dialog = document.getElementById('pc-filter-dialog');
  if (!dialog) return;
  const filters = JSON.parse(document.getElementById('pc-column-filters').textContent);
  const search = document.getElementById('pc-filter-search');
  const list = document.getElementById('pc-filter-values');
  const message = document.getElementById('pc-filter-message');
  const apply = document.getElementById('pc-filter-apply');
  let column = '';
  let options = [];
  let selected = new Set();
  let requestId = 0;
  const visible = () => options.filter(option => option.value.toLocaleLowerCase().includes(search.value.toLocaleLowerCase()));
  function render() {
    list.replaceChildren();
    const matches = visible();
    message.textContent = `${matches.length} 个选项，已选 ${selected.size} 个`;
    const fragment = document.createDocumentFragment();
    for (const option of matches) {
      const label = document.createElement('label');
      const checkbox = document.createElement('input');
      checkbox.type = 'checkbox';
      checkbox.checked = selected.has(option.value);
      checkbox.addEventListener('change', () => {
        if (checkbox.checked) selected.add(option.value);
        else selected.delete(option.value);
        message.textContent = `${matches.length} 个选项，已选 ${selected.size} 个`;
      });
      label.append(checkbox, document.createTextNode(`${option.value || '（空白）'} (${option.count})`));
      fragment.append(label);
    }
    list.append(fragment);
  }
  function navigate() {
    const url = new URL(location.href);
    url.searchParams.delete('page');
    if (Object.keys(filters).length) url.searchParams.set('filters', JSON.stringify(filters));
    else url.searchParams.delete('filters');
    location.assign(url);
  }
  document.querySelectorAll('[data-column]').forEach(button => {
    button.addEventListener('click', async () => {
      const currentRequest = ++requestId;
      column = button.dataset.column;
      document.getElementById('pc-filter-title').textContent = `筛选${column}`;
      search.value = '';
      options = [];
      list.replaceChildren();
      message.textContent = '正在加载选项…';
      apply.disabled = true;
      dialog.showModal();
      const url = new URL(dialog.dataset.optionsUrl, location.origin);
      url.search = location.search;
      url.searchParams.set('column', column);
      try {
        const response = await fetch(url, {headers: {'Accept': 'application/json'}});
        if (!response.ok) throw new Error('加载失败，请关闭后重试。');
        const result = await response.json();
        if (currentRequest !== requestId || !dialog.open) return;
        options = result;
        selected = new Set(filters[column] || options.map(option => option.value));
        render();
        apply.disabled = false;
        search.focus();
      } catch (error) {
        if (currentRequest === requestId) message.textContent = '加载失败，请关闭后重试。';
      }
    });
  });
  search.addEventListener('input', render);
  document.getElementById('pc-filter-all').onclick = () => {
    visible().forEach(option => selected.add(option.value));
    render();
  };
  document.getElementById('pc-filter-none').onclick = () => {
    visible().forEach(option => selected.delete(option.value));
    render();
  };
  apply.onclick = () => {
    if (options.length && options.every(option => selected.has(option.value))) delete filters[column];
    else filters[column] = [...selected];
    navigate();
  };
  document.getElementById('pc-filter-reset').onclick = () => { delete filters[column]; navigate(); };
  document.getElementById('pc-filter-close').onclick = () => dialog.close();
})();
