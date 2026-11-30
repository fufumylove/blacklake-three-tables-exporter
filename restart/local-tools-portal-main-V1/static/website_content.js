(() => {
  'use strict';
  const config = JSON.parse(document.getElementById('content-config').textContent);
  const editor = document.getElementById('editor');
  const list = document.getElementById('list');
  let state, body, tab = 'products', selected, dirty = false, busy = false;
  let mode = 'gallery', galleryScroll = 0;
  const mount = value => globalThis.PortalMount?.url(value) || value;
  const previewBase = ['127.0.0.1', 'localhost'].includes(location.hostname) && location.port === '8876'
    ? 'http://127.0.0.1:4219/content-preview' : 'https://orientgrow.com/content-preview';
  document.getElementById('preview-link').href = previewBase + '/';
  const originalImage = value => value.startsWith('/tools/website-content/public/images/')
    ? mount(`${config.base}/images/${value.split('/').pop()}`) : previewBase + value;
  const node = (tag, text, className) => {
    const element = document.createElement(tag);
    if (text !== undefined) element.textContent = text;
    if (className) element.className = className;
    return element;
  };
  function notice(text, error = false) {
    const element = document.getElementById('notice');
    element.textContent = text;
    element.className = error ? 'error' : '';
  }
  function changed() {
    dirty = true;
    notice('有未保存修改。保存草稿后可以 Apply。');
  }
  async function api(path, payload, form) {
    const options = payload || form ? {method: 'POST', headers: {'X-CSRF-Token': config.csrf}} : {};
    if (form) options.body = form;
    else if (payload) {
      options.headers['Content-Type'] = 'application/json';
      options.body = JSON.stringify(payload);
    }
    const response = await fetch(mount(`${config.base}${path}`), options);
    if (!response.headers.get('content-type')?.includes('application/json')) throw new Error('登录已过期或请求被拒绝，请重新登录后刷新。');
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || `请求失败 ${response.status}`);
    return data;
  }
  function uploadImage(form, report) {
    return new Promise((resolve, reject) => {
      const xhr = new XMLHttpRequest();
      xhr.open('POST', mount(`${config.base}/api/images`));
      xhr.setRequestHeader('X-CSRF-Token', config.csrf);
      xhr.timeout = 180000;
      xhr.upload.onprogress = event => {
        const percent = event.lengthComputable ? Math.min(100, Math.round(event.loaded / event.total * 100)) : null;
        report(percent === 100 ? '图片已传输，服务器正在处理，请稍候…' : `正在上传${percent === null ? '…' : ` ${percent}%`}`, percent === 100 ? null : percent);
      };
      xhr.upload.onload = () => report('图片已传输，服务器正在处理，请稍候…', null);
      xhr.onerror = () => reject(new Error('上传连接中断，请重试。尚未替换当前图片。'));
      xhr.ontimeout = () => reject(new Error('等待上传结果超时，尚未替换当前图片；可在图片历史中检查后重试。'));
      xhr.onabort = () => reject(new Error('上传已取消，尚未替换当前图片。'));
      xhr.onload = () => {
        let result;
        try { result = JSON.parse(xhr.responseText); } catch { reject(new Error('上传失败，登录可能已过期，请重新登录后刷新。')); return; }
        if (xhr.status < 200 || xhr.status >= 300 || !result.url) reject(new Error(result.error || `上传失败 ${xhr.status}`));
        else resolve(result);
      };
      xhr.send(form);
    });
  }
  async function checkImage(url) {
    const image = new Image(); image.src = originalImage(url);
    let timer;
    try { await Promise.race([image.decode(), new Promise((_, reject) => { timer = setTimeout(() => reject(new Error('图片预览加载超时')), 30000); })]); }
    finally { clearTimeout(timer); }
  }
  function downloadButton(getValue, label) {
    const button = node('button', '下载图片', 'download-image');
    button.type = 'button'; button.setAttribute('aria-label', `下载图片 · ${label}`);
    button.onclick = async event => {
      event.stopPropagation();
      const value = getValue();
      if (!value) { notice('此位置使用默认图片，请在关联产品的展示图处下载。'); return; }
      button.disabled = true; button.textContent = '正在准备下载…';
      try {
        const response = await fetch(originalImage(value), {signal: AbortSignal.timeout(60000)});
        if (!response.ok || !response.headers.get('content-type')?.startsWith('image/')) throw new Error('图片下载失败或登录已过期，请刷新后重试。');
        const blob = await response.blob();
        const url = URL.createObjectURL(blob);
        const link = node('a'); link.href = url;
        const extension = value.split('/').pop().split('?')[0].split('.').pop();
        const filename = label.replace(/\.[a-z0-9]{2,5}$/i, '').replace(/[\\/:*?"<>|\x00-\x1f]/g, '_').slice(0,120) || '图片';
        link.download = `${filename}.${extension}`;
        document.body.append(link); link.click(); link.remove();
        setTimeout(() => URL.revokeObjectURL(url), 60000);
        notice('图片已交给浏览器下载，可在浏览器下载列表查看。');
      } catch (error) { notice(error.name === 'TimeoutError' ? '下载等待超时，请重试。' : error.message, true); }
      finally { button.disabled = false; button.textContent = '下载图片'; }
    };
    return button;
  }
  const canonicalProduct = id => state?.productAliases?.[id] || id;
  function syncProductAliases() {
    for (const [alias, target] of Object.entries(state.productAliases || {})) {
      body.products[alias] = {...structuredClone(body.products[target]), number: body.products[alias].number};
    }
  }
  function locations(id) {
    return Object.entries(body.slots).filter(([,slot]) => slot.variants.some(key => canonicalProduct(key) === canonicalProduct(id))).map(([key]) => key);
  }
  function slotTitle(key) { const slot = body.slots[key]; return `${slot.group}${slot.order}`; }
  function title(id) { return `${body.products[id].name.zh} · ${body.products[id].number || id}`; }
  function choose(key, nextTab = tab) {
    selected = nextTab === 'products' ? canonicalProduct(key) : key;
    tab = nextTab;
    const url = new URL(location.href);
    url.searchParams.delete('product');
    url.searchParams.delete('slot');
    if (selected && tab === 'products') url.searchParams.set('product', selected);
    if (selected && tab === 'slots') url.searchParams.set('slot', selected);
    window.history.replaceState(null, '', url);
    renderList();
    renderEditor();
  }
  function renderList() {
    if (!body) return;
    if (mode === 'gallery') return;
    document.querySelectorAll('[data-tab]').forEach(button => button.classList.toggle('active', button.dataset.tab === tab));
    list.replaceChildren();
    const query = document.getElementById('search').value.toLowerCase();
    if (['history', 'versions'].includes(tab)) return;
    let count = 0;
    for (const [key, value] of Object.entries(body[tab])) {
      if (tab === 'products' && canonicalProduct(key) !== key) continue;
      let label = key, subtitle = '';
      if (tab === 'products') { label = value.name.zh || value.name.en; subtitle = `${value.number} · ${locations(key).map(slotTitle).join(' / ')}`; }
      if (tab === 'slots') { label = slotTitle(key); subtitle = value.variants.map(id => body.products[id].name.zh).join(' / '); }
      if (tab === 'assets') { label = key.split('/').pop(); subtitle = (body.assetUsage[key] || []).join(' / ') || key; }
      if (!`${key} ${label} ${subtitle} ${JSON.stringify(value)}`.toLowerCase().includes(query)) continue;
      count++;
      const button = node('button', label, 'list-item');
      button.append(node('small', subtitle));
      button.onclick = () => choose(key);
      button.setAttribute('aria-pressed', String(selected === key));
      list.append(button);
    }
    document.getElementById('count').textContent = `${count} 项`;
  }
  function field(parent, label, value, update, multiline = false) {
    const wrapper = node('label', label);
    const input = node(multiline ? 'textarea' : 'input');
    input.value = value;
    input.oninput = () => { update(input.value); changed(); };
    wrapper.append(input);
    parent.append(wrapper);
    return input;
  }
  function pair(parent, label, value) {
    const row = node('div', undefined, 'pair');
    for (const language of ['zh', 'en']) field(row, `${label} · ${language === 'zh' ? '中文' : 'English'}`, value[language], text => value[language] = text, label === '简介');
    parent.append(row);
  }
  function imageField(parent, label, value, update, allowBlank = false, context = {}) {
    const row = node('div', undefined, 'panel image-row');
    const preview = node('img');
    preview.className = 'image';
    preview.alt = label;
    const controls = node('div', undefined, 'image-fields');
    const show = text => {
      preview.hidden = !text;
      if (text) preview.src = originalImage(body.assets[text] || text);
      else preview.removeAttribute('src');
    };
    show(value);
    const input = field(controls, label, value, text => { update(text); show(text); });
    input.setAttribute('list', 'image-options');
    controls.append(downloadButton(() => body.assets[input.value] || input.value, label));
    const uploadLabel = node('label', '上传替换图片（PNG / JPEG / WebP，最多 15 MB）');
    const upload = node('input');
    upload.type = 'file'; upload.accept = 'image/png,image/jpeg,image/webp';
    const progressBox = node('div', undefined, 'upload-progress'); progressBox.hidden = true;
    const progressText = node('p'); progressText.setAttribute('role', 'status');
    const progress = node('progress'); progress.max = 100; progress.setAttribute('aria-label', `${label}上传进度`);
    progressBox.append(progressText, progress); controls.append(progressBox);
    function report(text, percent = null, error = false) {
      progressBox.hidden = false; progressText.textContent = text;
      progressBox.classList.toggle('error', error);
      if (percent === null) progress.removeAttribute('value'); else progress.value = percent;
      notice(`${label}：${text}`, error);
    }
    async function replaceImage(url, uploaded = false) {
      report('正在检查图片并替换…');
      try { await checkImage(url); }
      catch { throw new Error(uploaded ? '上传已保留到图片历史，但预览加载失败，当前图片未替换。请从历史重新使用。' : '图片加载失败，当前图片未替换，请重试。'); }
      update(url); input.value = url; show(url); changed();
      report(`${uploaded ? '上传及' : ''}替换完成，请保存草稿，再 Apply 到预览站。`, 100);
      if (history.open) await showImages();
    }
    upload.onchange = async () => {
      const file = upload.files[0]; if (!file) return;
      await action(async () => {
        try {
          if (file.size > 15 * 1024 * 1024) throw new Error('图片超过 15 MB，请缩小后重新上传。');
          report('正在上传 0%', 0);
          const form = new FormData(); form.append('file', file);
          form.append('context', JSON.stringify(context)); form.append('previous', input.value);
          const result = await uploadImage(form, report);
          await replaceImage(result.url, true);
        } catch (error) { report(error.message, 0, true); }
        finally { upload.value = ''; }
      });
    };
    uploadLabel.append(upload); controls.append(uploadLabel);
    if (allowBlank) { const clear = node('button', '使用默认图片'); clear.onclick = () => {update(''); input.value = ''; show(''); changed();}; controls.append(clear); }
    const history = node('details', undefined, 'image-history');
    history.append(node('summary', '图片历史 · 找回原图 / 重新使用'));
    history.append(node('p', '每次上传都会保留。选用历史图片后，请保存草稿，再 Apply。', 'muted'));
    const scopeLabel = node('label', '历史范围'); const scope = node('select');
    for (const [value, text] of [['field', '此图片位置的历史'], ['all', '全部上传图片']]) {
      const option = node('option', text); option.value = value; scope.append(option);
    }
    scopeLabel.append(scope); history.append(scopeLabel);
    const images = node('div', undefined, 'image-history-grid'); history.append(images);
    let requestId = 0;
    async function showImages() {
      const id = ++requestId;
      images.replaceChildren(node('p', '正在加载历史图片…'));
      try {
        const data = await api(`/api/image-history?context=${encodeURIComponent(JSON.stringify(context))}&all=${scope.value === 'all' ? '1' : '0'}`);
        if (id !== requestId || !images.isConnected) return;
        images.replaceChildren();
        if (!data.items.length) images.append(node('p', '暂无历史图片。上传后会自动保留。'));
        for (const entry of data.items) {
          const card = node('div', undefined, 'history-image-card');
          const image = node('img'); image.src = originalImage(entry.url); image.alt = entry.filename || '历史图片'; image.loading = 'lazy';
          const link = node('a'); link.href = originalImage(entry.url); link.target = '_blank'; link.rel = 'noopener'; link.title = '打开查看原图'; link.append(image);
          card.append(link, node('small', entry.filename || (entry.revision ? `使用于版本 ${entry.revision}` : entry.source === 'previous' ? '替换前的图片' : '初始图片')),
            node('small', [entry.actor, entry.created && new Date(entry.created).toLocaleString()].filter(Boolean).join(' · ')));
          const use = node('button', entry.url === input.value ? '当前图片' : '使用这张图片');
          use.onclick = () => action(async () => { try { await replaceImage(entry.url); } catch (error) { report(error.message, 0, true); } });
          card.append(use, downloadButton(() => entry.url, entry.filename || entry.url.split('/').pop())); images.append(card);
        }
      } catch (error) { if (id === requestId) images.replaceChildren(node('p', error.message)); }
    }
    history.ontoggle = () => { if (history.open) showImages(); };
    scope.onchange = showImages;
    controls.append(history);
    row.append(preview, controls); parent.append(row);
  }
  function batchGalleryUpload(parent, item, context, cover) {
    const label = node('label', '批量上传详情图片（每张最多 15 MB，图库最多 30 张）');
    const input = node('input');
    input.type = 'file';
    input.multiple = true;
    input.accept = 'image/png,image/jpeg,image/webp';
    label.append(input);
    parent.append(label);
    input.onchange = () => action(async () => {
      const files = Array.from(input.files);
      input.value = '';
      if (!files.length) return;
      if (item.images.length + files.length > 30) throw new Error('本次选择超过图库上限，当前还可添加 ' + (30 - item.images.length) + ' 张。');
      const errors = [];
      let added = 0, duplicates = 0;
      for (const [i, file] of files.entries()) {
        const status = file.name + '（' + (i + 1) + '/' + files.length + '）';
        try {
          if (file.size > 15 * 1024 * 1024) throw new Error('超过 15 MB');
          const form = new FormData();
          form.append('file', file);
          form.append('context', JSON.stringify(context));
          notice('正在上传 ' + status);
          const {url} = await uploadImage(form, message => notice(status + ' ' + message));
          if (item.images.includes(url) || cover === url) { duplicates++; continue; }
          item.images.push(url);
          added++;
          changed();
        } catch (error) { errors.push(file.name + '：' + error.message); }
      }
      renderEditor();
      const summary = [added + ' 张已添加', duplicates && duplicates + ' 张重复图片已跳过',
        added && '保存草稿后可 Apply', errors.length && '可重新选择失败的图片：' + errors.join('、')];
      notice(summary.filter(Boolean).join('。'), errors.length > 0);
    });
  }
  function captionFields(parent, item, position, label) {
    const row = node('div', undefined, 'pair');
    for (const lang of ['zh', 'en']) {
      field(row, label + '说明 · ' + (lang === 'zh' ? '中文' : 'English'),
        item.imageCaptions?.[position]?.[lang] || '', text => {
          const captions = item.imageCaptions ||= {};
          const caption = captions[position] ||= {zh: '', en: ''};
          caption[lang] = text;
          if (!caption.zh && !caption.en) delete captions[position];
        });
    }
    parent.append(row);
  }
  function removeGalleryImage(item, index) {
    item.images.splice(index, 1);
    const captions = item.imageCaptions || {};
    for (let pos = index + 1; pos <= item.images.length; pos++) {
      if (captions[pos + 1]) captions[pos] = captions[pos + 1];
      else delete captions[pos];
    }
    delete captions[item.images.length + 1];
  }
  function familyFor(id) {
    return state.catalogFamilies?.find(family => family.variants.includes(id) ||
      family.variants.some((_, i) => id === `catalog-${family.key}-v${i + 1}`));
  }
  function linkedStyle(id) {
    const button = node('button', `编辑 ${title(id)}`);
    const image = node('img');
    const photo = body.products[id].image;
    if (photo) image.src = originalImage(body.assets[photo] || photo);
    else image.hidden = true;
    image.alt = ''; image.width = 48; image.height = 48; image.style.objectFit = 'contain';
    button.prepend(image); button.onclick = () => choose(id, 'products');
    return button;
  }
  function emptyStyle(family, index) {
    if (!family) return node('span', `款式 ${index + 1} · 待补充`, 'muted');
    const first = family.variants.find(id => body.products[id]);
    const name = first && body.products[first].name.zh;
    const link = node('a', [name, `款式 ${index + 1} · 待补图`].filter(Boolean).join(' · '));
    const url = new URL(location.pathname, location.origin);
    url.searchParams.set('product', `catalog-${family.key}-v${index + 1}`);
    link.href = url.href; link.target = '_blank'; link.rel = 'noopener';
    return link;
  }
  function renderFields(parent, kind, key) {
    if (kind === 'assets') {
      parent.append(node('h2', key.split('/').pop()), node('p', key));
      parent.append(node('p', (body.assetUsage[key] || []).join(' / ') || '官网页面图片'));
      imageField(parent, '替换该资源的所有引用位置', body.assets[key], value => body.assets[key] = value, false, {kind, key, field: 'value'});
      return;
    }
    const item = body[kind][key];
    if (kind === 'products') {
      parent.append(node('h2', item.name.zh), node('p', `产品编号 ${item.number || '未提供'} · ${key}`, 'muted'));
      const links = node('div', undefined, 'locations');
      for (const slotKey of locations(key)) { const button = node('button', slotTitle(slotKey)); button.onclick = () => choose(slotKey, 'slots'); links.append(button); }
      parent.append(node('p', '此产品共用资料适用于以下全部位置及产品详情页，修改后统一生效。'), links);
      const family = familyFor(key);
      const mainId = family?.variants.find(id => body.products[id]);
      if (mainId && mainId !== key) {
        parent.append(node('p', '系列详情页的标题、简介、尺寸、材质和特点取自首款。当前配色单独维护颜色、货号和首图。详情图库及其图注由全系列共用。', 'muted'), linkedStyle(mainId));
      }
      if (family && !locations(key).some(slot => family.slots.includes(slot))) {
        parent.append(node('h3', '关联产品与配色'));
        const row = node('div', undefined, 'selected-products');
        family.variants.forEach((id, i) => row.append(id ? linkedStyle(id) : emptyStyle(family, i)));
        parent.append(row);
      }
      const aliases = Object.entries(state.productAliases || {}).filter(([, target]) => target === key).map(([alias]) => alias);
      if (aliases.length) parent.append(node('p', '已合并同一产品的重复记录；原入口继续有效，历史图片保留在图片历史中。', 'muted'));
      if (key.startsWith('catalog-')) {
        field(parent, '款式货号', item.number, value => item.number = value);
        parent.append(node('p', '已带入系列的共用资料，请确认款式名称并上传本款展示图。详情图库留空时，这张展示图也会作为详情页主图。'));
      }
      pair(parent, '产品名称', item.name); pair(parent, '简介', item.intro);
      pair(parent, 'Colour / Print 颜色／印花', item.colourPrint);
      parent.append(node('h3', 'Materials 材质'));
      const parts = item.materials;
      function materialFields(part, index) {
        pair(parent, '材质 · 部位（可选）', part.label);
        pair(parent, '材质', part.value);
        const remove = node('button', '移除此项材质');
        remove.onclick = () => { parts.splice(index, 1); changed(); renderEditor(); };
        parent.append(remove);
      }
      parts.forEach(materialFields);
      const addMaterial = node('button', '添加材质');
      addMaterial.onclick = () => {
        parts.push({label: {zh: '', en: ''}, value: {zh: '', en: ''}});
        changed(); renderEditor();
      };
      parent.append(addMaterial);
      pair(parent, 'Capacity 容量', item.capacity); pair(parent, 'Dimension 尺寸', item.dimensions);
      if (!item.image) parent.append(node('p', '此款展示图待补充。', 'muted'));
      imageField(parent, '产品共用展示图', item.image, value => item.image = value, false, {kind, key, field: 'image'});
      captionFields(parent, item, 'cover', '首图');
      parent.append(node('p', '产品库、首页配色和详情页首图共用这张图片。', 'muted'));
      const gallery = family ? family.editGallery : item;
      const context = {kind: family ? 'familyGalleries' : kind, key: family?.key || key, field: 'images'};
      parent.append(node('h3', family ? '系列共用详情图库' : '详情图库'));
      if (family) parent.append(node('p', '从任一配色修改这里的图片和图注，Apply 后会同步到本系列全部配色。', 'muted'));
      batchGalleryUpload(parent, gallery, context, item.image);
      gallery.images.forEach((value, index) => {
        imageField(parent, `详情图片 ${index + 1}`, value, image => gallery.images[index] = image, false, context);
        captionFields(parent, gallery, String(index + 1), '详情图片 ' + (index + 1));
        if (family || gallery.images.length > 1 || key.startsWith('catalog-')) {
          const remove = node('button', '移除此图');
          remove.onclick = () => {removeGalleryImage(gallery, index); changed(); renderEditor();};
          parent.append(remove);
        }
      });
      const add = node('button', '添加详情图片');
      add.disabled = gallery.images.length >= 30;
      add.onclick = () => {gallery.images.push(family ? '' : item.image); changed(); renderEditor();};
      parent.append(add);
      parent.append(node('h3', 'Description 标签'), node('p', '按产品实际信息选择，预览站显示对应的中英文说明。'));
      const tags = node('div', undefined, 'tags');
      const featureGroups = new Map();
      for (const [key, feature] of Object.entries(body.features)) {
        const signature = JSON.stringify([feature.label?.zh, feature.label?.en, feature.copy?.zh, feature.copy?.en]);
        if (!featureGroups.has(signature)) featureGroups.set(signature, {feature, keys: []});
        featureGroups.get(signature).keys.push(key);
      }
      for (const {feature, keys} of featureGroups.values()) {
        const label = node('label');
        const check = node('input');
        check.type = 'checkbox';
        check.checked = keys.some(key => item.features.includes(key));
        check.onchange = () => {
          item.features = item.features.filter(id => !keys.includes(id));
          if (check.checked) item.features.push(keys[0]);
          changed();
        };
        label.append(check, document.createTextNode(`${feature.label?.zh || keys[0]} / ${feature.label?.en || ''}`));
        label.title = [feature.copy?.zh, feature.copy?.en].filter(Boolean).join('\n');
        tags.append(label);
      }
      parent.append(tags);
    } else {
      parent.append(node('h2', slotTitle(key)), node('p', `栏目 ${item.group} · 位置标识 ${item.sourceId}`));
      const order = field(parent, '显示顺序（同栏目内不可重复）', item.order, value => item.order = Number(value)); order.type = 'number'; order.min = '1';
      pair(parent, '此位置标题（留空使用产品名称）', item.name);
      parent.append(node('h3', '关联产品与配色'));
      const variants = node('div', undefined, 'selected-products');
      function appendLinkedProduct(id) {
        variants.append(linkedStyle(id));
        const remove = node('button', '移除'); remove.onclick = () => { item.variants = item.variants.filter(value => value !== id); if (!item.variants.includes(item.defaultVariant)) item.defaultVariant = item.variants[0] || ''; changed(); renderEditor(); }; variants.append(remove);
      }
      const family = state.catalogFamilies?.find(entry => entry.slots.includes(key));
      const linked = item.variants.filter(id => !family || !id.startsWith('catalog-'));
      for (let i = 0; i < 4; i++) {
        const custom = family && `catalog-${family.key}-v${i + 1}`;
        const id = custom && item.variants.includes(custom) ? custom : linked.shift();
        if (id) appendLinkedProduct(id);
        else variants.append(emptyStyle(family, i));
      }
      parent.append(variants);
      const label = node('label', '默认显示产品 / 配色'); const select = node('select');
      for (const id of item.variants) { const option = node('option', title(id)); option.value = id; select.append(option); }
      select.value = item.defaultVariant; select.onchange = () => {item.defaultVariant = select.value; changed();}; label.append(select); parent.append(label);
      const picker = node('div', undefined, 'product-search-picker');
      const addLabel = node('label', '搜索并添加关联产品'); const search = node('input');
      search.type = 'search'; search.placeholder = '输入产品名、编号或英文名'; search.autocomplete = 'off';
      addLabel.append(search); picker.append(addLabel);
      const hint = node('p', '', 'muted'); hint.setAttribute('role', 'status'); picker.append(hint);
      const results = node('div', undefined, 'product-search-results'); picker.append(results);
      function searchProducts(message = '') {
        results.replaceChildren();
        const words = search.value.trim().toLocaleLowerCase().split(/\s+/).filter(Boolean);
        if (!words.length) { hint.textContent = '输入关键词查找产品，已关联的产品不会重复显示。'; return; }
        const matches = Object.entries(body.products).filter(([id, product]) => {
          const text = `${id} ${product.number || ''} ${product.name.zh} ${product.name.en}`.toLocaleLowerCase();
          return !id.startsWith('catalog-') && canonicalProduct(id) === id && !item.variants.some(key => canonicalProduct(key) === id) && words.every(word => text.includes(word));
        });
        hint.textContent = message + (matches.length ? `找到 ${matches.length} 个产品${matches.length > 20 ? '，先显示前 20 个，请补充关键词缩小范围' : '，点击即可添加'}。` : '没有匹配的未关联产品，请换个关键词。');
        for (const [id, product] of matches.slice(0, 20)) {
          const add = node('button', undefined, 'product-search-result'); add.type = 'button';
          const photo = product.image || product.images[0];
          if (photo) { const image = node('img'); image.src = originalImage(body.assets[photo] || photo); image.alt = ''; image.loading = 'lazy'; add.append(image); }
          const text = node('span'); text.append(node('strong', title(id)), node('small', product.name.en));
          add.append(text, node('span', '＋ 添加')); add.setAttribute('aria-label', `添加 ${title(id)}`);
          add.onclick = () => {
            if (item.variants.includes(id)) return;
            item.variants.push(id);
            const option = node('option', title(id)); option.value = id; select.append(option);
            if (!item.defaultVariant) { item.defaultVariant = id; select.value = id; }
            changed(); renderEditor();
          };
          results.append(add);
        }
      }
      search.oninput = () => searchProducts();
      search.onkeydown = event => {
        if (event.key === 'ArrowDown' && results.firstElementChild) { event.preventDefault(); results.firstElementChild.focus(); }
      };
      searchProducts(); if (item.variants.length < 4) parent.append(picker);

      imageField(parent, '此位置场景图', item.sceneImage, value => item.sceneImage = value, true, {kind, key, field: 'sceneImage'});
    }
  }
  function productImages(id, product) {
    const shared = state.galleriesByProduct.get(canonicalProduct(id));
    return [product.image, ...(shared?.images || product.images)].filter(Boolean);
  }
  function matchingAsset(value, key) {
    return Boolean(value) && (value === key || value === body.assets[key]);
  }
  function relatedContent(kind, key) {
    const products = new Set();
    const slots = new Set();
    if (kind === 'products') products.add(canonicalProduct(key));
    if (kind === 'slots') slots.add(key);
    if (kind === 'assets') {
      for (const [id, product] of Object.entries(body.products)) {
        if (productImages(id, product).some(value => matchingAsset(value, key))) products.add(canonicalProduct(id));
      }
      for (const [id, slot] of Object.entries(body.slots)) {
        if ([slot.image, slot.sceneImage].some(value => matchingAsset(value, key))) slots.add(id);
      }
    }
    for (const id of slots) {
      for (const product of body.slots[id].variants) products.add(canonicalProduct(product));
    }
    for (const id of products) {
      for (const position of locations(id)) slots.add(position);
    }
    return {products: [...products], slots: [...slots]};
  }
  function galleryEntries() {
    const covered = new Set(state.productAssets || []);
    const entries = [];
    const orderedSlots = Object.values(body.slots).sort((a, b) => {
      const groupA = a.group === 'bestsellers' ? '' : a.group;
      const groupB = b.group === 'bestsellers' ? '' : b.group;
      return groupA.localeCompare(groupB) || a.order - b.order;
    });
    const orderedProducts = new Set([
      ...orderedSlots.map(slot => slot.defaultVariant),
      ...orderedSlots.flatMap(slot => slot.variants),
      ...Object.keys(body.products),
    ].map(canonicalProduct));
    for (const key of orderedProducts) {
      const product = body.products[key];
      for (const image of productImages(key, product)) covered.add(image);
      entries.push({kind: 'products', key, name: product.name.zh || product.name.en || key,
        image: body.assets[product.image] || product.image || product.images[0],
        subtitle: product.number, positions: locations(key)});
    }
    for (const [key, image] of Object.entries(body.assets)) {
      if (covered.has(key) || covered.has(image)) continue;
      const related = relatedContent('assets', key);
      entries.push({kind: 'assets', key, name: key.split('/').pop(), image,
        subtitle: (body.assetUsage[key] || []).join(' / '), positions: related.slots});
    }
    return entries;
  }
  function renderGallery() {
    const query = document.getElementById('search').value.trim().toLowerCase();
    const filter = document.getElementById('gallery-filter').value;
    const entries = galleryEntries().filter(entry => {
      const text = [entry.key, entry.name, entry.subtitle, ...entry.positions.map(slotTitle),
        JSON.stringify(body[entry.kind][entry.key])].join(' ').toLowerCase();
      return (filter === 'all' || entry.kind === filter) && text.includes(query);
    });
    document.getElementById('count').textContent = `${entries.length} 项`;
    const grid = node('div', undefined, 'content-grid');
    for (const entry of entries) {
      const card = node('button', undefined, 'content-card');
      card.type = 'button';
      const thumbnail = node('img');
      thumbnail.alt = entry.name;
      thumbnail.loading = 'lazy';
      thumbnail.decoding = 'async';
      if (entry.image) thumbnail.src = originalImage(entry.image);
      const caption = node('div', undefined, 'card-caption');
      caption.append(node('strong', entry.name));
      if (entry.subtitle) caption.append(node('small', entry.subtitle));
      if (entry.positions.length) {
        const positions = node('div', undefined, 'card-positions');
        for (const key of entry.positions.slice(0, 3)) positions.append(node('span', slotTitle(key)));
        if (entry.positions.length > 3) positions.append(node('span', `+${entry.positions.length - 3}`));
        caption.append(positions);
      }
      card.append(thumbnail, caption);
      card.onclick = () => {
        galleryScroll = window.scrollY;
        choose(entry.key, entry.kind);
        editor.scrollIntoView({block: 'start'});
      };
      const tile = node('div', undefined, 'gallery-tile');
      tile.append(card, downloadButton(() => entry.image, entry.name));
      grid.append(tile);
    }
    editor.append(grid);
    if (!entries.length) editor.append(node('p', '没有找到匹配的内容，请调整搜索或内容范围。'));
  }
  function detailSection(title, open = false) {
    const section = node('details', undefined, 'detail-section');
    section.open = open;
    section.append(node('summary', title));
    const content = node('div', undefined, 'section-content');
    section.append(content);
    editor.append(section);
    return content;
  }
  function renderEditor() {
    if (!body) return;
    editor.replaceChildren();
    const workspace = document.querySelector('.workspace');
    workspace.classList.toggle('gallery-mode', mode === 'gallery');
    document.querySelector('.gallery-filter').hidden = mode !== 'gallery';
    document.querySelectorAll('[data-mode]').forEach(button => {
      button.setAttribute('aria-pressed', String(button.dataset.mode === mode));
    });
    const detail = Boolean(selected && body[tab]?.[selected]);
    if (mode === 'gallery' && (detail || ['history', 'versions'].includes(tab))) {
      const back = node('button', '← 返回图库', 'back-gallery');
      back.onclick = () => { choose(null, 'products'); window.scrollTo(0, galleryScroll); };
      editor.append(back);
    }
    if (tab === 'versions') { renderVersions(); return; }
    if (tab === 'history') {
      document.getElementById('count').textContent = '';
      editor.append(node('h2', '发布记录'));
      for (const entry of state.history) editor.append(node('p', `版本 ${entry.revision} · ${entry.actor} · ${new Date(entry.created).toLocaleString()}`, 'record'));
      if (!state.history.length) editor.append(node('p', '尚无后台发布记录。'));
      return;
    }
    if (!detail) {
      if (mode === 'gallery') renderGallery();
      else editor.append(node('p', '从列表选择需要编辑的内容。'));
      return;
    }
    const datalist = node('datalist');
    datalist.id = 'image-options';
    for (const key of Object.keys(body.assets)) {
      const option = node('option'); option.value = key; datalist.append(option);
    }
    editor.append(datalist);
    const related = relatedContent(tab, selected);
    if (tab === 'assets') renderFields(editor, 'assets', selected);
    for (const id of related.products) {
      const product = body.products[id];
      const section = detailSection(`产品资料与图片 · ${product.name.zh || product.name.en}`, (tab === 'products' && id === selected) || (tab === 'assets' && related.products.length === 1));
      const link = node('a', '查看预览站产品详情 ↗', 'product-preview-link');
      link.href = `${previewBase}/zh/products/${encodeURIComponent(id)}/`;
      link.target = '_blank'; link.rel = 'noopener'; section.append(link);
      renderFields(section, 'products', id);
    }
    for (const key of related.slots) {
      const section = detailSection(`展示位置 · ${slotTitle(key)}`, tab === 'slots' && key === selected);
      renderFields(section, 'slots', key);
    }
  }

  async function inspectVersion(id) {
    if (dirty) throw new Error('请先保存当前修改，再查看并回滚。这样本次修改也会保留在版本历史中。');
    const detail = await api(`/api/versions/${id}`);
    if (detail.current !== state.id) throw new Error('草稿已由其他人更新，请刷新后重新核对。');
    const dialog = node('dialog', undefined, 'version-dialog');
    const heading = node('h2', `恢复内容版本 ${id}`); heading.id = 'version-dialog-title';
    dialog.setAttribute('aria-labelledby', heading.id);
    dialog.append(heading, node('p', `对比当前草稿版本 ${state.id}。恢复范围包括全部产品资料、图片、Description 标签与展示位置。`));
    for (const [kind, label] of [['products', '产品资料'], ['slots', '展示位置'], ['assets', '页面图片'], ['familyGalleries', '系列详情图库']]) {
      const keys = detail.changes[kind];
      dialog.append(node('h3', `${label}：${keys.length} 项不同`));
      if (keys.length) dialog.append(node('p', keys.slice(0, 12).map(key => kind === 'products' && body.products[key] ? title(key) : key).join('、') + (keys.length > 12 ? '…' : '')));
    }
    dialog.append(node('p', '恢复会生成新的草稿版本，当前记录和图片全部保留。核对后点击 Apply，预览站才会更新。', 'muted'));
    const actions = node('div', undefined, 'actions');
    const cancel = node('button', '取消'); cancel.onclick = () => dialog.close();
    const restore = node('button', '恢复此版本为草稿', 'primary');
    restore.onclick = () => action(async () => {
      restore.disabled = true;
      try {
        const result = await api('/api/restore', {source: id, revision: state.id});
        dialog.close(); await load();
        notice(`已从版本 ${id} 恢复为草稿版本 ${result.revision}。核对后点击 Apply 到预览站。`);
      } finally { restore.disabled = false; }
    });
    actions.append(cancel, restore); dialog.append(actions);
    dialog.onclose = () => dialog.remove(); document.body.append(dialog); dialog.showModal();
  }
  function renderVersions() {
    document.getElementById('count').textContent = '';
    editor.append(node('h2', '版本历史与回滚'), node('p', '每次保存都会保留整套内容快照；回滚生成新草稿，历史版本和上传图片不会被删除。'));
    const records = node('div', undefined, 'version-records'); editor.append(records);
    const more = node('button', '加载更多版本'); editor.append(more);
    let before = null;
    async function page() {
      more.disabled = true;
      try {
        const data = await api('/api/versions' + (before ? `?before=${before}` : ''));
        if (!records.isConnected) return;
        for (const entry of data.items) {
          const record = node('section', undefined, 'panel version-record');
          const tags = [entry.id === data.draft && '当前草稿', entry.id === data.published && '预览站正在使用', entry.was_published && '曾发布', entry.source_revision && `从版本 ${entry.source_revision} 回滚`].filter(Boolean);
          record.append(node('h3', `版本 ${entry.id}${tags.length ? ' · ' + tags.join(' / ') : ''}`), node('p', `${entry.actor} · ${new Date(entry.created).toLocaleString()}`));
          const inspect = node('button', '查看差异并回滚'); inspect.onclick = () => action(() => inspectVersion(entry.id));
          record.append(inspect); records.append(record);
        }
        before = data.next; more.hidden = !before;
      } catch (error) { notice(error.message, true); }
      finally { more.disabled = false; }
    }
    more.onclick = page; page();
  }

  async function load() {
    const product = new URLSearchParams(window.location.search).get('product');
    state = await api('/api/draft' + (product ? '?' + new URLSearchParams({product}) : '')); body = state.body; dirty = false;
    state.galleriesByProduct = new Map();
    for (const family of state.catalogFamilies) {
      family.editGallery = structuredClone(family.gallery);
      for (const id of family.variants.filter(Boolean)) state.galleriesByProduct.set(id, family.editGallery);
    }
    if (state.newVariant) {
      state.newVariantKey = product;
      body.products[product] = structuredClone(state.newVariant);
    }
    notice(`草稿版本 ${state.id} · 已发布版本 ${state.published || '尚未发布'} · ${state.actor}`);
    renderList(); renderEditor();
  }
  async function action(callback) {
    if (busy) { notice('正在处理，请等待完成后再操作。'); return; }
    busy = true;
    document.querySelector('.workspace').inert = true;
    document.querySelector('.content-toolbar').inert = true;
    document.getElementById('save').disabled = document.getElementById('apply').disabled = true;
    try { await callback(); } catch (error) { notice(error.message, true); }
    finally { document.querySelector('.content-toolbar').inert = false; document.querySelector('.workspace').inert = false; busy = false; document.getElementById('save').disabled = document.getElementById('apply').disabled = false; }
  }
  document.getElementById('save').onclick = () => action(async () => {
    syncProductAliases();
    notice('正在保存草稿，请稍候…');
    const payload = structuredClone(body);
    for (const family of state.catalogFamilies) {
      if (JSON.stringify(family.editGallery) !== JSON.stringify(family.gallery)) {
        payload.familyGalleries[family.key] = family.editGallery;
      }
    }
    const requested = state.newVariantKey;
    if (state.newVariant && JSON.stringify(payload.products[requested]) === JSON.stringify(state.newVariant)) {
      delete payload.products[requested];
    }
    await api('/api/save', {body: payload, revision: state.id});
    await load(); notice(`已保存草稿版本 ${state.id}，可以 Apply 到预览站。`);
    renderList();
    if (mode === 'gallery' && !selected) renderEditor();
  });
  document.getElementById('apply').onclick = () => action(async () => {
    if (dirty) throw new Error('请先保存并核对草稿，再 Apply。');
    if (!confirm(`将草稿版本 ${state.id} 发布到 Orientgrow 预览站？`)) return;
    const revision = state.id;
    notice(`正在发布版本 ${revision}，请稍候…`);
    await api('/api/apply', {revision});
    const published = await api('/public');
    if (published.revision !== revision) throw new Error('发布请求已提交，但版本核对未通过，请刷新后检查发布记录。');
    await load();
    document.getElementById('preview-link').href = `${previewBase}/?revision=${revision}`;
    notice(`版本 ${revision} 已发布并核对完成。请点击“查看预览站”或刷新已打开的预览页面；`);
  });
  document.getElementById('search').oninput = () => {
    renderList();
    if (mode === 'gallery') {selected = null; tab = 'products'; renderEditor();}
  };
  document.getElementById('gallery-filter').onchange = () => {selected = null; tab = 'products'; renderEditor();};
  document.querySelectorAll('[data-mode]').forEach(button => button.onclick = () => {
    mode = button.dataset.mode; selected = null; tab = 'products'; renderList(); renderEditor();
  });
  document.getElementById('versions').onclick = () => {tab = 'versions'; selected = null; renderList(); renderEditor();};
  document.getElementById('history').onclick = () => {tab = 'history'; selected = null; renderList(); renderEditor();};
  document.querySelectorAll('[data-tab]').forEach(button => button.onclick = () => {tab = button.dataset.tab; selected = null; renderList(); renderEditor();});
  window.addEventListener('beforeunload', event => {if (dirty || busy) {event.preventDefault(); event.returnValue = '';}});
  document.getElementById('save').disabled = document.getElementById('apply').disabled = true;
  load().then(() => {
    const params = new URLSearchParams(window.location.search);
    const slot = params.get('slot');
    const product = params.get('product');
    if (slot && Object.hasOwn(body.slots, slot)) choose(slot, 'slots');
    else if (product && Object.hasOwn(body.products, product)) choose(product, 'products');
    else if (slot || product) notice('当前草稿中找不到链接指定的记录。', true);
    document.getElementById('save').disabled = document.getElementById('apply').disabled = false;
  }).catch(error => notice(error.message, true));
})();
