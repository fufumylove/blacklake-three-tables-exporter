(() => {
  'use strict';
  const $ = (id) => document.getElementById(id);
  const csrf = document.querySelector('meta[name="shared-files-csrf"]').content;
  const base = '/shared-files';
  const detailId = $('sf-app')?.dataset.detail;
  let data = null, selected = null, nameTarget = null, requestSequence = 0, previewTimer = null, listTimer = null;
  let searchTimer = null, composingSearch = false;
  const checkedIds = new Set();
  let selectionScope = "", moveIds = [], moveFolders = [], bulkBusy = false;
  const params = new URLSearchParams(location.search);
  let state = {view: params.get('view') || 'folder', folder: params.get('folder') || 'public', q: params.get('q') || '', page: Number(params.get('page')) || 1};
  const el = (tag, cls, text) => { const node = document.createElement(tag); if (cls) node.className = cls; if (text !== undefined) node.textContent = text; return node; };
  function notice(message) { const n = $('sf-notice'); n.textContent = message; n.hidden = !message; }
  function size(bytes) { return bytes < 1024 ? `${bytes} B` : bytes < 1048576 ? `${(bytes / 1024).toFixed(1)} KB` : `${(bytes / 1048576).toFixed(1)} MB`; }
  const date = (seconds) => new Date(seconds * 1000).toLocaleString('zh-CN', {month:'2-digit', day:'2-digit', hour:'2-digit', minute:'2-digit'});
  async function api(path, payload, options = {}) {
    const form = payload instanceof FormData;
    const response = await fetch((globalThis.PortalMount?.request || (value => value))(base + path), {method: payload === undefined ? 'GET' : 'POST', cache: 'no-store', credentials: 'same-origin',
      headers: payload === undefined ? {} : {'X-CSRF-Token': csrf, ...(form ? {} : {'Content-Type':'application/json'})},
      body: payload === undefined ? undefined : form ? payload : JSON.stringify(payload), ...options});
    let result;
    try { result = await response.json(); } catch { throw new Error(response.status === 413 ? '文件超过站点上传上限。' : '页面会话已过期或服务暂不可用，请刷新后重试。'); }
    if (!response.ok || !result.ok) throw new Error(result.message || '操作未完成，请重试。');
    return result;
  }
  function action(text, handler, danger = false) { const b = el('button', 'sf-text-button' + (danger ? ' sf-danger' : ''), text); b.type = 'button'; b.addEventListener('click', () => Promise.resolve(handler()).catch(e => notice(e.message))); return b; }
  function nav(text, folder, view = 'folder') { const a = el('a', 'sf-nav', text); a.href = (globalThis.PortalMount?.url || (value => value))(`${base}?${new URLSearchParams({view, ...(folder ? {folder} : {})})}`); a.dataset.view = view; if (folder) a.dataset.folder = folder; return a; }
  function navigate(view, folder = 'public') {
    clearTimeout(searchTimer);
    if (detailId) { location.href = (globalThis.PortalMount?.url || (value => value))(`${base}?${new URLSearchParams({view, folder})}`); return; }
    state = {view, folder, q:'', page:1}; $('sf-search').value = ''; syncUrl(); load().catch(e => notice(e.message));
  }
  function syncUrl(replace=false) { history[replace?'replaceState':'pushState']({}, '', `${base}?${new URLSearchParams(state)}`); }
  document.addEventListener('click', event => {
    const n = event.target.closest('[data-view]');
    if (n) { event.preventDefault(); navigate(n.dataset.view, n.dataset.folder); }
    if (event.target.closest('[data-close-dialog]')) event.target.closest('dialog').close();
  });
  window.addEventListener('popstate', () => { clearTimeout(searchTimer); const p = new URLSearchParams(location.search); state = {view:p.get('view') || 'folder', folder:p.get('folder') || 'public', q:p.get('q') || '', page:Number(p.get('page')) || 1}; if ($('sf-search')) $('sf-search').value = state.q; load().catch(e=>notice(e.message)); });
  // Re-read grants when returning after an administrator changes department roles.
  let permissionRefresh = 0;
  function refreshPermissions() {
    if (document.hidden || detailId || Date.now() - permissionRefresh < 1000) return;
    permissionRefresh = Date.now();
    load().catch(e=>notice(e.message));
  }
  window.addEventListener('focus', refreshPermissions);
  document.addEventListener('visibilitychange', refreshPermissions);
  async function load() {
    const scope = JSON.stringify(state);
    if (scope !== selectionScope) { checkedIds.clear(); selectionScope = scope; }
    const seq = ++requestSequence;
    const result = await api('/api/entries?' + new URLSearchParams(detailId ? {view:'mine'} : state));
    if (seq !== requestSequence) return;
    data = result;
    clearTimeout(listTimer);
    if(!detailId && data.items.some(n=>['queued','running'].includes(n.preview?.state))) listTimer=setTimeout(()=>load().catch(e=>notice(e.message)),4000);
    $('sf-roots').replaceChildren(...data.roots.filter(n => n.id !== 'public').map(n => nav(n.name, n.id)));
    document.querySelectorAll('[data-view]').forEach(n => n.classList.toggle('is-active', !detailId && n.dataset.view === state.view && (state.view !== 'folder' || (data.folder?.category || state.folder) === n.dataset.folder)));
    $('sf-managers-open').hidden = !data.is_admin;
    if (detailId) return;
    state.page = data.page;
    const folderMode = state.view === 'folder';
    const titles = {mine:'我上传的', shared:'分享给我', trash:'回收站'};
    $('sf-heading').textContent = state.q ? `搜索「${state.q}」` : folderMode ? data.folder.name : titles[state.view];
    $('sf-description').textContent = state.q ? '仅展示有权查看的匹配文件和文件夹。' : state.view === 'trash' ? '删除的文件保留在这里；恢复文件夹前请先恢复它的上级。' : folderMode && data.folder.category === 'public' ? '所有正式员工均可查看、上传和下载。' : folderMode && !data.folder?.can_upload ? '所有部门入口均可见，这里只显示你有权查看的内容。' : '文件默认跟随文件夹权限，创建者可按需设置查看范围。';
    $('sf-folder-actions').hidden = !folderMode || !!state.q || !data.folder?.can_upload;
    $('sf-upload-help').hidden = !folderMode || !!state.q || !data.folder?.can_upload;
    $('sf-folder-permissions').hidden = !data.folder?.can_manage || data.folder?.category === 'public';
    const folderDownload=$('sf-folder-download');
    if(data.folder?.download_url)folderDownload.href=(globalThis.PortalMount?.url || (value => value))(data.folder.download_url);else folderDownload.removeAttribute('href');
    const crumbs = $('sf-breadcrumbs'); crumbs.replaceChildren();
    for (const [i,c] of data.breadcrumbs.entries()) { if(i) crumbs.append(document.createTextNode(' / ')); const a = action(c.name,()=>navigate('folder',c.id)); crumbs.append(a); }
    for (const id of checkedIds) if (!data.items.some(n => n.id === id && n.can_manage && !n.deleted)) checkedIds.delete(id);
    $('sf-bulk').hidden = state.view === 'trash';
    const rows = data.items.map(n => {
      const row = el('tr');
      const selectCell = el('td', 'sf-select-cell');
      const check = el('input'); check.type = 'checkbox'; check.dataset.selectId = n.id;
      check.setAttribute('aria-label', `选择 ${n.name}`); check.disabled = !n.can_manage || n.deleted;
      check.checked = checkedIds.has(n.id); row.classList.toggle('is-selected', check.checked);
      check.addEventListener('change', () => { if(check.checked) checkedIds.add(n.id); else checkedIds.delete(n.id); updateSelection(); });
      selectCell.append(check);
      const nameCell = el('td'); const link = el('a','sf-name'); link.href = (globalThis.PortalMount?.url || (value => value))(n.kind === 'folder' ? `${base}?folder=${encodeURIComponent(n.id)}` : n.detail_url);
      if (n.deleted) link.removeAttribute('href');
      else if (n.kind === 'folder') link.addEventListener('click',e=>{e.preventDefault();navigate('folder',n.id);});
      const suffix = n.name.includes('.') ? n.name.split('.').pop().slice(0,6).toUpperCase() : 'FILE';
      link.append(el('span','sf-file-icon'+(n.kind==='folder'?' is-folder':''),n.kind==='folder'?'▰':suffix));
      const copy = el('span'); copy.append(el('strong','',n.name));
      copy.append(el('small','',n.category==='public'?'全员可见':n.acl.mode==='inherit'?'跟随文件夹':'自定义查看范围'));
      if(n.preview && !n.deleted){const labels={idle:'待解析',queued:'等待后台解析',running:'后台解析中',ready:'可预览',failed:'解析未完成 · 点击查看原因',unsupported:'可下载原文件'};const status=el('small','sf-file-status is-'+n.preview.state,labels[n.preview.state]||'');status.title=n.preview.message||'';copy.append(status);}
      link.append(copy); nameCell.append(link);
      const owner = el('td','',n.owner), info = el('td'); info.append(el('div','',n.kind==='folder'?'文件夹':size(n.size)),el('div','sf-muted',date(n.updated_at)));
      const buttons = el('div','sf-row-actions');
      if (n.deleted) buttons.append(action('恢复', async()=>{await api(`/api/nodes/${n.id}/restore`,{}); await load();notice('已恢复。');}));
      else {
        const download=el('a','sf-text-button',n.kind==='folder'?'下载整个文件夹':'下载'); download.href=(globalThis.PortalMount?.url || (value => value))(n.download_url);
        if(n.kind==='folder')download.title='打包为 ZIP，保留目录层级，仅包含你有权查看的内容';
        buttons.append(download);
        if (n.can_manage) {
          if(n.category!=='public') buttons.append(action('权限',()=>openPermissions(n)));
          buttons.append(action('移动',()=>openMove([n.id])),action('改名',()=>openName(n)),action('删除',async()=>{
            if(!confirm(`将「${n.name}」移入回收站？${n.kind==='folder'?'文件夹内可管理的内容也会一起移入。':''}`)) return;
            await api(`/api/nodes/${n.id}/delete`,{});await load();notice('已移入回收站，可在回收站恢复。');
          },true));
        }
      }
      const actions=el('td'); actions.append(buttons);row.append(selectCell,nameCell,owner,info,actions);return row;
    });
    $('sf-rows').replaceChildren(...rows); updateSelection(); $('sf-empty').hidden=!!rows.length;
    $('sf-count').textContent=`共 ${data.total} 项`; $('sf-page').textContent=`${data.page} / ${data.pages}`;
    $('sf-prev').disabled=data.page<=1; $('sf-next').disabled=data.page>=data.pages;
  }
  function updateSelection() {
    const eligible = (data?.items || []).filter(n => n.can_manage && !n.deleted);
    $('sf-selected-count').textContent = `已选 ${checkedIds.size} 项`;
    $('sf-select-all').checked = eligible.length > 0 && eligible.every(n => checkedIds.has(n.id));
    $('sf-select-all').indeterminate = checkedIds.size > 0 && !$('sf-select-all').checked;
    $('sf-select-all').disabled = !eligible.length || bulkBusy;
    for (const id of ['sf-bulk-move','sf-bulk-delete']) $(id).disabled = !checkedIds.size || bulkBusy;
    document.querySelectorAll('[data-select-id]').forEach(c => {
      c.checked = checkedIds.has(c.dataset.selectId); c.closest('tr').classList.toggle('is-selected', c.checked);
    });
  }
  $('sf-select-all')?.addEventListener('change', e => {
    for (const n of data.items) if(n.can_manage && !n.deleted) { if(e.target.checked) checkedIds.add(n.id); else checkedIds.delete(n.id); }
    updateSelection();
  });
  $('sf-selection-clear')?.addEventListener('click', () => { checkedIds.clear(); updateSelection(); });
  $('sf-bulk-move')?.addEventListener('click', () => openMove([...checkedIds]).catch(e => notice(e.message)));
  $('sf-bulk-delete')?.addEventListener('click', async () => {
    const ids = [...checkedIds];
    if(bulkBusy || !ids.length || !confirm(`将所选 ${ids.length} 项移入回收站？文件夹中的内容也会一起删除，可在回收站恢复。`)) return;
    bulkBusy = true; updateSelection();
    try { await api('/api/batch', {operation:'delete',ids}); checkedIds.clear(); await load(); notice('所选内容已移入回收站。'); }
    catch(e) { notice(e.message); } finally { bulkBusy = false; updateSelection(); }
  });
  function renderMoveFolders() {
    const q = $('sf-move-search').value.trim().toLocaleLowerCase();
    const previous = $('sf-move-target').value;
    const options = moveFolders.filter(n => !moveIds.includes(n.id) && n.name.toLocaleLowerCase().includes(q)).map(n => {
      const option = el('option','',n.name); option.value = n.id; return option;
    });
    const placeholder = el('option','','请选择目标文件夹'); placeholder.value = '';
    $('sf-move-target').replaceChildren(placeholder, ...options);
    if(options.some(n => n.value === previous)) $('sf-move-target').value = previous;
  }
  async function openMove(ids) {
    moveIds = ids; $('sf-move-error').textContent = ''; $('sf-move-search').value = '';
    $('sf-move-summary').textContent = `移动 ${ids.length} 项文件或文件夹`;
    $('sf-move-target').replaceChildren(); $('sf-move-submit').disabled = true;
    $('sf-move-dialog').showModal();
    try { moveFolders = (await api('/api/move-folders')).folders; renderMoveFolders(); }
    catch(e) { $('sf-move-error').textContent = e.message; }
    finally { $('sf-move-submit').disabled = false; }
  }
  $('sf-move-search')?.addEventListener('input',renderMoveFolders);
  $('sf-move-form')?.addEventListener('submit', async e => {
    e.preventDefault(); const button = $('sf-move-submit'); if(button.disabled) return; button.disabled = true;
    try {
      await api('/api/batch', {operation:'move', ids:moveIds, parent_id:$('sf-move-target').value});
      $('sf-move-dialog').close(); checkedIds.clear(); await load(); notice('移动完成，同名内容已自动编号。');
    } catch(error) { $('sf-move-error').textContent = error.message; } finally { button.disabled = false; }
  });
  function openPermissions(node) {
    if(!data) return;
    selected=node; $('sf-permission-name').textContent=node.name; $('sf-acl-error').textContent='';
    const mode=node.acl.mode; document.querySelectorAll('input[name="mode"]').forEach(r=>{r.checked=r.value===mode;r.disabled=node.is_root && r.value==='inherit';});
    const acl=mode==='inherit'?node.effective_acl:node.acl;
    $('sf-acl-all').checked=!!acl.all;
    const checkbox=(name,label,checked)=>{const l=el('label','sf-choice');const input=document.createElement('input');input.type='checkbox';input.value=String(name);input.checked=checked;l.append(input,document.createTextNode(label));return l;};
    $('sf-acl-departments').replaceChildren(...data.departments.map(d=>checkbox(d.id,d.name,acl.departments?.includes(d.id))));
    $('sf-acl-people').replaceChildren(...data.employees.map(u=>checkbox(u.id,u.name,acl.users?.includes(u.id))));
    $('sf-people-filter').value=''; $('sf-acl-options').disabled=mode==='inherit'; $('sf-permissions-dialog').showModal();
  }
  document.querySelectorAll('input[name="mode"]').forEach(r=>r.addEventListener('change',()=>{$('sf-acl-options').disabled=r.value==='inherit';}));
  $('sf-people-filter')?.addEventListener('input',()=>{const q=$('sf-people-filter').value.toLocaleLowerCase();$('sf-acl-people').querySelectorAll('label').forEach(l=>l.hidden=!l.textContent.toLocaleLowerCase().includes(q));});
  $('sf-permissions-form')?.addEventListener('submit',async e=>{
    e.preventDefault();const button=e.submitter;button.disabled=true;
    try { await api(`/api/nodes/${selected.id}/permissions`,{mode:document.querySelector('input[name="mode"]:checked').value,all:$('sf-acl-all').checked,
      departments:[...$('sf-acl-departments').querySelectorAll('input:checked')].map(n=>n.value),users:[...$('sf-acl-people').querySelectorAll('input:checked')].map(n=>Number(n.value))});
      $('sf-permissions-dialog').close();if(detailId) location.reload();else {await load();notice('查看范围已更新，新的访问请求会使用最新权限。');}
    }catch(error){$('sf-acl-error').textContent=error.message;}finally{button.disabled=false;}
  });
  $('sf-folder-permissions')?.addEventListener('click',()=>openPermissions(data.folder));
  function openName(node=null) {nameTarget=node;$('sf-name-heading').textContent=node?'重命名':'新建文件夹';$('sf-name-value').value=node?node.name:'';$('sf-name-error').textContent='';$('sf-name-dialog').showModal();$('sf-name-value').focus();}
  $('sf-new-folder')?.addEventListener('click',()=>openName());
  $('sf-name-form')?.addEventListener('submit',async e=>{e.preventDefault();e.submitter.disabled=true;try{await api(nameTarget?`/api/nodes/${nameTarget.id}/rename`:'/api/folders',{name:$('sf-name-value').value,parent_id:state.folder});$('sf-name-dialog').close();await load();}catch(err){$('sf-name-error').textContent=err.message;}finally{e.submitter.disabled=false;}});
  function searchFiles(){
    clearTimeout(searchTimer);
    if(composingSearch)return;
    state.q=$('sf-search').value.trim();state.page=1;syncUrl(true);
    load().catch(err=>notice(err.message));
  }
  function queueSearch(){
    clearTimeout(searchTimer);clearTimeout(listTimer);++requestSequence;
    if(!composingSearch)searchTimer=setTimeout(searchFiles,200);
  }
  $('sf-search')?.addEventListener('compositionstart',()=>{composingSearch=true;queueSearch();});
  $('sf-search')?.addEventListener('compositionend',()=>{composingSearch=false;queueSearch();});
  $('sf-search')?.addEventListener('input',queueSearch);
  $('sf-search')?.addEventListener('search',queueSearch);
  $('sf-search-form')?.addEventListener('submit',e=>{e.preventDefault();searchFiles();});
  for(const [id,delta] of [['sf-prev',-1],['sf-next',1]]) $(id)?.addEventListener('click',()=>{state.page+=delta;syncUrl();load().catch(e=>notice(e.message));});
  let activeUploads = 0; const uploads=[]; const uploadConcurrency=3;
  function updateUploadDismiss(){
    const count=uploads.filter(item=>item.state==='done').length;
    $('sf-upload-dismiss-tools').hidden=!count;
  }
  function dismissUpload(item){
    if(item.state!=='done')return;
    clearTimeout(item.dismissTimer);item.row.remove();
    const index=uploads.indexOf(item);if(index!==-1)uploads.splice(index,1);
    updateUploadDismiss();
  }
  $('sf-upload-dismiss-all')?.addEventListener('click',()=>{
    for(const item of [...uploads])dismissUpload(item);
  });
  function uploadFolder(batch, parts) {
    if(!parts.length)return Promise.resolve(batch.parent);
    const path=parts.join('/');
    if(batch.folders.has(path))return batch.folders.get(path);
    if(!batch.tokens.has(path))batch.tokens.set(path,crypto.randomUUID());
    const task=(async()=>{
      const parent=await uploadFolder(batch,parts.slice(0,-1));
      return (await api('/api/folders',{parent_id:parent,name:parts[parts.length-1],upload_token:batch.tokens.get(path)})).id;
    })();
    batch.folders.set(path,task);
    task.catch(()=>{if(batch.folders.get(path)===task)batch.folders.delete(path);});
    return task;
  }
  async function uploadOne(item) {
    item.state='running';item.retry.hidden=true;item.dismiss.hidden=true;item.progress.value=0;item.progress.setAttribute('aria-valuetext','等待传输');item.status.textContent='上传中…';
    if(item.batch){
      item.status.textContent='正在准备文件夹…';
      try{item.parent=await uploadFolder(item.batch,item.folders);}
      catch(error){item.state='failed';item.status.textContent=/[\u4e00-\u9fff]/.test(error.message)?error.message:'文件夹创建失败，请重试。';item.retry.hidden=false;return;}
      item.status.textContent='上传中…';
    }
    return new Promise(resolve=>{
      const xhr=new XMLHttpRequest();xhr.open('POST',(globalThis.PortalMount?.url || (value => value))(base+'/api/upload'));xhr.setRequestHeader('X-CSRF-Token',csrf);
      xhr.upload.onprogress=e=>{if(e.lengthComputable){item.progress.value=e.loaded/e.total*100;item.progress.setAttribute('aria-valuetext',`${Math.round(item.progress.value)}%`);item.status.textContent=e.loaded===e.total?'100% · 正在保存文件…':`${Math.round(item.progress.value)}% · ${size(Math.min(e.loaded,item.file.size))} / ${size(item.file.size)}`;}};
      const failed=message=>{item.state='failed';item.status.textContent='上传未成功 · '+message;item.progress.value=0;item.progress.setAttribute('aria-valuetext','上传未成功');item.retry.hidden=false;resolve();};
      xhr.onerror=()=>failed('网络中断，点击重试');xhr.ontimeout=()=>failed('上传超时，点击重试');xhr.onabort=()=>failed('上传已中断，点击重试');
      xhr.onload=()=>{let result;try{result=JSON.parse(xhr.responseText);}catch{failed(xhr.status===413?'文件超过上传上限':'登录失效或服务暂不可用');return;}
        if(xhr.status>=200&&xhr.status<300&&result.ok){item.state='done';item.progress.value=100;item.status.textContent=['queued','running','idle'].includes(result.preview?.state)?'上传完成 · 已交给后台解析，可以离开页面':result.preview?.state==='ready'?'上传完成 · 可预览':'上传完成 · 原文件可下载';item.dismiss.hidden=false;updateUploadDismiss();item.dismissTimer=setTimeout(()=>dismissUpload(item),5000);resolve();}else failed(result.message||'上传失败');};
      // Directory-picker File objects can carry the relative path as their
      // default multipart filename. The folder is already selected by parent_id.
      const form=new FormData();form.append('file',item.file,item.file.name);form.append('parent_id',item.parent);form.append('upload_token',item.token);xhr.send(form);
    });
  }
  function drain() {
    while(activeUploads<uploadConcurrency){
      const item=uploads.find(i=>i.state==='pending');if(!item)break;
      activeUploads++;
      uploadOne(item).finally(()=>{activeUploads--;drain();load().catch(e=>notice(e.message));});
    }
  }
  function queueUploads(e,folderUpload=false){
    $('sf-upload-menu').open=false;
    const chosen=[...e.target.files];e.target.value='';
    const isSystemFile=file=>file.webkitRelativePath.split('/').some(part=>part==='__MACOSX'||part.startsWith('._')||['.ds_store','thumbs.db','desktop.ini'].includes(part.toLowerCase()));
    const files=folderUpload?chosen.filter(file=>!isSystemFile(file)):chosen,skipped=chosen.length-files.length;
    if(!files.length){if(folderUpload)notice(skipped?`已跳过 ${skipped} 个系统文件，文件夹中没有需要上传的文件。`:'文件夹中没有可上传的文件，空文件夹可使用“新建文件夹”。');return;}
    const batch=folderUpload?{parent:state.folder,folders:new Map(),tokens:new Map()}:null;
    const selections=files.map(file=>({file,parts:folderUpload?file.webkitRelativePath.split('/'):[file.name]}));
    if(selections.some(({file,parts})=>(folderUpload&&parts.length<2)||parts[parts.length-1]!==file.name||parts.some(p=>!p||p==='.'||p==='..'||p.length>200||/[\\\x00-\x1f\x7f]/.test(p)))){notice('文件夹中包含无效路径或过长名称，请调整后重新选择。');return;}
    notice(skipped?`已自动跳过 ${skipped} 个系统文件，其余文件继续上传。`:'');
    for(const {file,parts} of selections){const displayName=parts.join('/'),row=el('div','sf-upload-row'),status=el('span','','等待上传'),progress=el('progress');progress.max=100;progress.value=0;progress.setAttribute('aria-label',displayName+' 上传进度');
      const item={file,parent:state.folder,batch,folders:parts.slice(0,-1),token:crypto.randomUUID(),state:'pending',status,progress,row,dismissTimer:null};
      const label=el('span','',displayName+' · '+size(file.size));const retry=action('重试',()=>{item.state='pending';drain();});retry.hidden=true;item.retry=retry;
      const dismiss=action('×',()=>dismissUpload(item));
      dismiss.classList.add('sf-upload-dismiss');dismiss.setAttribute('aria-label','关闭 '+displayName+' 的上传完成提示');dismiss.title='关闭上传完成提示';dismiss.hidden=true;item.dismiss=dismiss;
      const statusWrap=el('div','sf-upload-status');statusWrap.append(status,document.createTextNode(' '),retry);row.append(label,progress,statusWrap,dismiss);$('sf-upload-queue').append(row);uploads.push(item);}
    drain();
  }
  $('sf-upload')?.addEventListener('change',e=>queueUploads(e));
  $('sf-upload-folder')?.addEventListener('change',e=>queueUploads(e,true));
  document.addEventListener('click',e=>{if(!e.target.closest('#sf-upload-menu'))$('sf-upload-menu')?.removeAttribute('open');});
  document.addEventListener('keydown',e=>{if(e.key==='Escape')$('sf-upload-menu')?.removeAttribute('open');});
  window.addEventListener('beforeunload',event=>{if(activeUploads || uploads.some(i=>i.state==='pending')){event.preventDefault();event.returnValue='';}});
  const pin=$('sf-pin');
  pin?.addEventListener('click',async()=>{pin.disabled=true;try{const response=await fetch((globalThis.PortalMount?.request || (value => value))(pin.dataset.url),{method:'POST',headers:{'Content-Type':'application/json','X-Requested-With':'fetch'},body:JSON.stringify({catalog_key:'official:shared_files',is_pinned:pin.dataset.pinned!=='true'})});const result=await response.json();if(!result.ok)throw Error(result.error||'置顶失败');pin.dataset.pinned=String(result.is_pinned);pin.textContent=result.is_pinned?'已置顶 · 取消置顶':'置顶到我的工作台';}catch(e){notice(e.message);}finally{pin.disabled=false;}});
  let savingManagers=false;
  const managerDrafts=new Map();
  function existingManagers(department){return new Set(data.managers.filter(m=>m.department===department).map(m=>m.user_id));}
  function selectedManagers(){return new Set([...$('sf-manager-people').querySelectorAll('input:checked')].map(n=>Number(n.value)));}
  function managerChanges(department,selected){
    const existing=existingManagers(department);
    return [...new Set([...existing,...selected])].filter(id=>existing.has(id)!==selected.has(id)).map(user_id=>({department,user_id,enabled:selected.has(user_id)}));
  }
  function managerSelection(){
    const department=$('sf-manager-department').value,selected=selectedManagers();
    managerDrafts.set(department,selected);
    const changes=managerChanges(department,selected);
    $('sf-manager-selected').textContent=`已选 ${selected.size} 人`+(changes.length?` · ${changes.length} 项待保存`:'');
    $('sf-manager-submit').disabled=savingManagers||!changes.length;
  }
  function renderManagerPeople(){
    const department=$('sf-manager-department').value,existing=existingManagers(department);
    const selected=managerDrafts.get(department)||existing;
    const people=[...data.employees];
    for(const id of existing)if(!people.some(u=>u.id===id))people.push({id,name:'已停用员工（'+id+'）'});
    people.sort((a,b)=>Number(selected.has(b.id))-Number(selected.has(a.id))||a.name.localeCompare(b.name,'zh-CN'));
    $('sf-manager-people').replaceChildren(...people.map(u=>{
      const label=el('label','sf-choice'),input=el('input');input.type='checkbox';input.value=String(u.id);
      input.checked=selected.has(u.id);
      label.append(input,document.createTextNode(u.name));return label;
    }));
    filterManagerPeople();managerSelection();
  }
  function filterManagerPeople(){const q=$('sf-manager-filter').value.trim().toLocaleLowerCase();$('sf-manager-people').querySelectorAll('label').forEach(l=>l.hidden=!l.textContent.toLocaleLowerCase().includes(q));}
  function renderManagers(){
    const department=$('sf-manager-department').value;
    $('sf-manager-department').replaceChildren(...data.departments.map(d=>{const count=existingManagers(d.id).size;const o=el('option','',`${d.name}（${count} 人）`);o.value=d.id;return o;}));
    if(data.departments.some(d=>d.id===department))$('sf-manager-department').value=department;
    renderManagerPeople();
  }
  $('sf-manager-department')?.addEventListener('change',()=>{$('sf-manager-filter').value='';renderManagerPeople();$('sf-manager-error').textContent='';$('sf-manager-status').textContent='';});
  $('sf-manager-filter')?.addEventListener('input',filterManagerPeople);
  $('sf-manager-people')?.addEventListener('change',managerSelection);
  $('sf-managers-open')?.addEventListener('click',()=>{
    if(!savingManagers){
      managerDrafts.clear();$('sf-manager-filter').value='';renderManagers();
      const current=data.departments.find(d=>data.folder?.category==='dept-'+d.id);
      if(current){$('sf-manager-department').value=current.id;renderManagerPeople();}
      $('sf-manager-error').textContent='';$('sf-manager-status').textContent='';
    }
    $('sf-managers-dialog').showModal();
  });
  $('sf-manager-form')?.addEventListener('submit',async e=>{
    e.preventDefault();if(savingManagers)return;
    const department=$('sf-manager-department').value,selected=selectedManagers(),changes=managerChanges(department,selected),failed=[];
    if(!changes.length)return;
    let saved=0;savingManagers=true;$('sf-manager-error').textContent='';
    $('sf-managers-dialog').querySelectorAll('input,select,button').forEach(n=>n.disabled=true);
    try{
      for(const change of changes){
        $('sf-manager-status').textContent=`正在保存 ${saved+failed.length+1} / ${changes.length}…`;
        try{
          await api('/api/managers',change);saved++;
          data.managers=data.managers.filter(m=>m.department!==department||m.user_id!==change.user_id);
          if(change.enabled)data.managers.push({department,user_id:change.user_id});
        }catch(err){failed.push({id:change.user_id,message:/[\u4e00-\u9fff]/.test(err.message)?err.message:'网络中断或服务暂不可用，请重试。'});}
      }
      const departmentName=data.departments.find(d=>d.id===department)?.name||'';
      $('sf-manager-status').textContent=failed.length?`已保存 ${saved} 项变更。`:`${departmentName}部门管理员已保存，共 ${selected.size} 人。`;
      if(failed.length)$('sf-manager-error').textContent=`${failed.length} 项未保存，已保留选择，可重试：`+failed.map(f=>(data.employees.find(u=>u.id===f.id)?.name||'员工')+'：'+f.message).join('；');
    }finally{
      savingManagers=false;$('sf-managers-dialog').querySelectorAll('input,select,button').forEach(n=>n.disabled=false);
      managerDrafts.set(department,selected);renderManagers();
    }
  });
  let mountedPreview=false, previewCleanup=null;
  async function showPreview(status){
    $('sf-preview-message').textContent=status.message||({idle:'点击生成预览。',queued:'正在排队生成预览，可离开页面后再回来查看。',running:'正在后台解析，可离开页面继续工作。',ready:'',failed:'预览失败，请重试。'}[status.state]||'');
    $('sf-preview-retry').hidden=!['idle','failed'].includes(status.state);
    if(status.state!=='ready'||mountedPreview)return;
    mountedPreview=true;const host=$('sf-preview');host.replaceChildren();
    try {
      if(status.kind==='pdf'){const frame=el('iframe');frame.title='PDF 文件预览';frame.src=(globalThis.PortalMount?.url || (value => value))(status.url);host.append(frame);$('sf-preview-message').textContent=status.message||'可在预览区翻页和缩放；办公文件分页以转换结果为准。';}
      else if(status.kind==='image'){const img=el('img');img.alt='文件图片预览';img.src=(globalThis.PortalMount?.url || (value => value))(status.url);img.onerror=()=>{$('sf-preview-message').textContent='图片加载失败，请刷新后重试。';};host.append(img);}
      else if(status.kind==='text'){const response=await fetch((globalThis.PortalMount?.request || (value => value))(status.url),{cache:'no-store'});if(!response.ok)throw Error('文件不可读取或权限已变更。');host.append(el('pre','',await response.text()));}
      else if(['audio','video'].includes(status.kind)){const media=el(status.kind);media.controls=true;media.preload='metadata';media.src=(globalThis.PortalMount?.url || (value => value))(status.url);media.addEventListener('error',()=>{$('sf-preview-message').textContent='浏览器无法播放此编码，请下载原文件查看。';});host.append(media);}
      else {const viewer=await import((globalThis.PortalMount?.url || (value => value))('/static/shared_files_model.js?v=2'));previewCleanup=await viewer.mount(host,status.kind,status.url,message=>{$('sf-preview-message').textContent=status.message?status.message+' '+message:message;});}
    }catch(error){host.replaceChildren();mountedPreview=false;$('sf-preview-message').textContent=/[\u4e00-\u9fff]/.test(error.message)?error.message:'预览组件未能读取文件，可能格式损坏、浏览器不支持或组件加载失败。请重试，或下载原文件查看。';$('sf-preview-retry').hidden=false;}
  }
  async function pollPreview(){
    try{const result=await api(`/api/files/${detailId}/preview`);await showPreview(result);
      if(['queued','running'].includes(result.state))previewTimer=setTimeout(pollPreview,2000);
      else if(result.state==='idle'){await showPreview(await api(`/api/files/${detailId}/preview`,{}));previewTimer=setTimeout(pollPreview,1500);}
    }catch(e){previewCleanup?.();$('sf-preview').replaceChildren();$('sf-preview-message').textContent=e.message;}
  }
  $('sf-preview-retry')?.addEventListener('click',async()=>{clearTimeout(previewTimer);previewCleanup?.();previewCleanup=null;mountedPreview=false;$('sf-preview').replaceChildren();try{await api(`/api/files/${detailId}/preview`,{retry:true});await pollPreview();}catch(e){notice(e.message);}});
  $('sf-supplement-form')?.addEventListener('submit',async e=>{e.preventDefault();e.submitter.disabled=true;try{await api(`/api/files/${detailId}/supplement`,new FormData(e.target));location.reload();}catch(err){notice(err.message);e.submitter.disabled=false;}});
  $('sf-remove-supplement')?.addEventListener('click',async()=>{try{await api(`/api/files/${detailId}/supplement/remove`,{});location.reload();}catch(e){notice(e.message);}});
  window.addEventListener('pagehide',()=>{clearTimeout(previewTimer);clearTimeout(listTimer);previewCleanup?.();});
  if($('sf-app'))load().then(()=>{
    if(detailId){const node=JSON.parse($('sf-detail-data').textContent);$('sf-file-size').textContent=' · '+size(node.size);$('sf-detail-permissions')?.addEventListener('click',()=>openPermissions(node));pollPreview();}
    else $('sf-search').value=state.q;
  }).catch(e=>notice(e.message));
})();
