(() => {
  'use strict';
  const root=document.querySelector('#image-app'); if(!root)return;
  const $=s=>root.querySelector(s), form=$('#image-form'), notice=$('#image-notice');
  let config, offset=0, source=null, key=null, submitting=false, enabled=false, employees=[], historySignature=null, historyInFlight=null, submittedTask=null;
  const statuses={pending:'等待处理',processing:'正在生成',completed:'已完成',failed:'生成失败'};
  function node(tag,text){const el=document.createElement(tag);if(text!==undefined)el.textContent=text;return el;}
  function tell(text){notice.textContent=text;}
  const mountedUrl=value=>(globalThis.PortalMount?.url || (url=>url))(value);
  async function api(path,options={}){const r=await fetch(mountedUrl(root.dataset.api+path),{...options,headers:{'X-CSRF-Token':root.dataset.csrf,...options.headers}});if(r.redirected)throw Error('登录已过期，请刷新页面重新登录。');const d=await r.json();if(!r.ok)throw Error(d.message||'操作失败，请稍后重试。');return d;}
  function button(text,fn){const el=node('button',text);el.type='button';el.onclick=()=>Promise.resolve().then(fn).catch(e=>tell(e.message));return el;}
  function options(select,values,labels={}){select.replaceChildren(...values.map(v=>{const o=node('option',labels[v]||v);o.value=v;return o;}));}
  function capabilities(){const m=config.models.find(m=>m.id===form.model.value);if(!m)return;options(form.size,[...m.sizes,...(m.custom_sizes?['custom']:[])],{auto:'自动','1024x1024':'正方形 1024','1536x1024':'横版 1536×1024','1024x1536':'竖版 1024×1536','2560x1440':'2K 横版（2560×1440）','3840x2160':'4K 横版（3840×2160）','2160x3840':'4K 竖版（2160×3840）',custom:'自定义尺寸'});options(form.quality,m.qualities,{auto:'自动',low:'低',medium:'中',high:'高',xhigh:'超高',max:'最高'});options(form.n,Array.from({length:m.max_images},(_,i)=>String(i+1)));options(form.complexity,m.complexities,{default:'默认',low:'低',medium:'中',high:'高'});options(form.output_format,m.formats,Object.fromEntries(m.formats.map(x=>[x,x==='webp'?'WebP':x.toUpperCase()])));options(form.background,m.backgrounds,{auto:'自动',opaque:'不透明',transparent:'透明'});options(form.moderation,m.moderations,{auto:'自动（标准）',low:'低（仍有安全审核）'});options(form.partial_images,m.partials.map(String),{0:'无',1:'1 张过程图',2:'2 张过程图',3:'3 张过程图'});formatOptions();}
  function formatOptions(){const fmt=form.output_format.value, special=['gif','svg'].includes(fmt);$('#compression-field').hidden=!['jpeg','webp'].includes(fmt);$('#gif-fields').hidden=fmt!=='gif';form.partial_images.disabled=special;if(special)form.partial_images.value='0';form.n.disabled=fmt==='svg';if(fmt==='svg')form.n.value='1';for(const option of form.background.options)option.disabled=option.value==='transparent'&&!['png','webp'].includes(fmt);if(form.background.selectedOptions[0]?.disabled)form.background.value='auto';if(fmt==='gif')form.size.value='auto';form.size.disabled=fmt==='gif';$('#custom-size').hidden=form.size.value!=='custom';$('#format-note').textContent=fmt==='svg'?'SVG 仅文字生图、单张、不支持过程预览；需账号具有此格式权限。':fmt==='gif'?'GIF 使用自动尺寸，不支持过程预览；需账号开通 GIF 预览权限。':'生成过程预览会增加少量用量；部分任务可能直接返回最终图片。';}
  async function settings(){config=await api('api/models');const selected=form.model.value;if(!form.model.options.length){options(form.model,config.models.map(m=>m.id),Object.fromEntries(config.models.map(m=>[m.id,m.name])));capabilities();}else form.model.value=selected;$('#image-submit').disabled=!config.enabled||submitting;const q=config.quota;$('#image-quota').textContent=`剩余额度：今日 ${q.daily_remaining} / ${q.daily} 次，本月 ${q.monthly_remaining} / ${q.monthly} 次`;if(!config.enabled)tell('图片生成尚未配置或已暂停。历史图片仍可查看。');}
  function reuse(item){form.prompt.value=item.params.prompt||'';if(config.models.some(m=>m.id===item.params.model)){form.model.value=item.params.model;capabilities();if(Array.from(form.size.options).some(o=>o.value===item.params.size))form.size.value=item.params.size;else if(item.params.size){form.size.value='custom';const [w,h]=item.params.size.split('x');form.width.value=w;form.height.value=h;}form.quality.value=item.params.quality;form.n.value=item.params.n;for(const field of ['complexity','output_format','background','moderation','partial_images','output_compression','frame_count','frame_duration_ms'])if(item.params[field]!==undefined)form.elements[field].value=item.params[field];formatOptions();}key=null;form.scrollIntoView({behavior:'smooth',block:'center'});}
  const submissionStatus=node('div');
  submissionStatus.id='image-submission-status';submissionStatus.hidden=true;
  submissionStatus.setAttribute('role','status');form.append(submissionStatus);
  const connectionStatus=node('p');connectionStatus.className='image-connection';
  connectionStatus.hidden=true;connectionStatus.setAttribute('role','status');
  $('#image-history').before(connectionStatus);
  function elapsedLabel(created){
    const seconds=Math.max(0,Math.floor(Date.now()/1000-created));
    return seconds<60?`${seconds} 秒`:`${Math.floor(seconds/60)} 分 ${seconds%60} 秒`;
  }
  function updateProgress(){
    for(const el of root.querySelectorAll('[data-image-start]')){
      const seconds=Math.max(0,Date.now()/1000-Number(el.dataset.imageStart));
      el.querySelector('.image-progress-time').textContent=`已等待 ${elapsedLabel(Number(el.dataset.imageStart))}`;
      const detail=el.querySelector('.image-progress-detail');
      if(el.dataset.state==='pending')detail.textContent='任务已保存，等待后台开始处理。无需重复提交。';
      else if(el.dataset.state==='submitting')detail.textContent='正在提交描述与参考图片，请稍候…';
      else if(seconds>=180)detail.textContent='任务仍在处理中。大尺寸、高画质或多张图片可能需要更长时间，请继续等待。';
      else detail.textContent=el.dataset.hasPreview==='true'?'已收到过程图，正在继续生成最终图片。':'图片正在生成，完成后会自动显示。你可以留在这里等待，也可以稍后查看历史记录。';
    }
  }
  function progressView(item){
    const panel=node('div');panel.className='image-generation-progress';
    panel.dataset.imageStart=String(item.created);panel.dataset.state=item.state;
    panel.dataset.hasPreview=String(Boolean(item.previews?.length));
    const heading=node('div');heading.className='image-progress-heading';
    const spinner=node('span');spinner.className='image-progress-spinner';spinner.setAttribute('aria-hidden','true');
    const title=node('strong',item.state==='submitting'?'正在提交任务':item.state==='pending'?'已提交，等待处理':item.previews?.length?'正在完善图片':'正在生成图片');
    const time=node('span');time.className='image-progress-time';heading.append(spinner,title,time);
    const steps=node('ol');steps.className='image-progress-steps';steps.setAttribute('aria-label','生成阶段');
    const stage=item.state==='submitting'?0:item.state==='pending'?1:2;
    for(const [index,label] of ['提交任务','等待处理','生成图片','完成'].entries()){
      const step=node('li',label);step.className=index<stage?'is-done':index===stage?'is-current':'';
      if(index===stage)step.setAttribute('aria-current','step');steps.append(step);
    }
    const bar=node('div');bar.className='image-progress-track';bar.setAttribute('role','progressbar');
    bar.setAttribute('aria-label',title.textContent);bar.append(node('span'));
    const detail=node('p');detail.className='image-progress-detail';
    panel.append(heading,steps,bar,detail);
    if(item.state==='processing'&&!item.previews?.length){
      const canvas=node('div');canvas.className='image-progress-canvas';canvas.setAttribute('aria-hidden','true');
      canvas.append(node('span','✧'),node('span','正在绘制你的创意'));panel.append(canvas);
    }
    return panel;
  }
  function connectionLost(){
    connectionStatus.textContent='状态更新暂时中断，正在自动重连。已提交的任务无需重复提交。';
    connectionStatus.hidden=false;
  }
  function history(){
    if(historyInFlight)return historyInFlight;
    historyInFlight=loadHistory().finally(()=>{historyInFlight=null;});return historyInFlight;
  }
  async function loadHistory(){
    const scope=$('#image-scope').value, pageOffset=offset;
    const data=await api(`api/history?scope=${scope}&offset=${pageOffset}`);
    connectionStatus.hidden=true;
    if(scope!==$('#image-scope').value||pageOffset!==offset)return;
    if(submittedTask&&data.items.some(item=>item.id===submittedTask)){
      submissionStatus.hidden=true;submissionStatus.replaceChildren();submittedTask=null;
    }
    const signature=JSON.stringify({scope,offset:pageOffset,data});
    if(signature===historySignature)return;
    historySignature=signature;
    const box=$('#image-history');
    // Preserve unchanged cards and images while another task receives updates.
    const existing=new Map([...box.querySelectorAll(':scope > .image-card')].map(card=>[card.dataset.taskId,card]));
    const cards=[];
    for(const item of data.items){
      const fingerprint=JSON.stringify(item),old=existing.get(item.id);
      if(old?.dataset.fingerprint===fingerprint){cards.push(old);continue;}
      const card=node('article');card.className='image-card';card.dataset.taskId=item.id;card.dataset.fingerprint=fingerprint;
      const active=['pending','processing'].includes(item.state);
      card.append(node('strong',`${statuses[item.state]} · ${item.owner} · ${new Date(item.created*1000).toLocaleString('zh-CN')}`),node('p',`${item.params.model||''} · ${item.params.size||''}`),node('p',item.params.prompt||''));
      if(active)card.append(progressView(item));
      if(item.error){const error=node('p',item.error);error.className='image-task-error';card.append(error);}
      const references=node('section');references.className='image-references';
      references.append(node('h3',`上传原图 / 参考图（${(item.references||[]).length}）`));
      const referenceGrid=node('div');referenceGrid.className='image-grid image-reference-grid';
      if(item.references?.length){
        references.append(node('p','本次生成使用的参考图，包含上传图片或继续编辑时选用的图片。系统保存为 PNG 格式。'),referenceGrid);
      }else references.append(node('p','此记录没有保存参考图。'));
      card.append(references);
      const grid=node('div');grid.className='image-grid';
      if(item.images.length)card.append(node('h3','生成结果'));
      for(const im of [...(item.references||[]).map(p=>({...p,reference:true})),...(item.previews||[]).map(p=>({...p,partial:true})),...item.images]){
        const cell=node('div'),img=node('img');img.src=mountedUrl(im.url);img.alt=im.reference?`参考原图 ${im.index+1}`:im.partial?'生成中的过程预览':'AI 生成图片';img.loading=im.partial?'eager':'lazy';
        img.onclick=()=>{$('#image-lightbox img').alt=img.alt;$('#image-lightbox img').src=mountedUrl(im.url);$('#image-lightbox').showModal();};
        const frame=node('div');frame.className='image-result-frame';
        const loading=node('span',im.reference?'正在加载参考原图…':im.partial?'正在加载过程预览…':'图片已生成，正在加载预览…');loading.className='image-preview-loading';
        img.onload=()=>{loading.remove();frame.classList.add('is-loaded');};
        img.onerror=()=>{loading.replaceChildren(node('span','预览加载失败。'),button('重新加载',()=>{loading.textContent='正在重新加载预览…';img.src=mountedUrl(im.url+(im.url.includes('?')?'&':'?')+'retry='+Date.now());}));};
        frame.append(img,loading);cell.append(frame);
        const download=node('a',im.reference?'下载参考原图':'下载生成图');download.href=mountedUrl(im.url+(im.url.includes('?')?'&':'?')+'download=1');
        if(im.reference){cell.append(node('p',`参考原图 ${im.index+1}`),button('放大查看',()=>img.onclick()),download);referenceGrid.append(cell);continue;}
        if(im.partial){cell.className='image-partial-preview';cell.append(node('p','过程预览 · 最终图片生成后会自动替换'));grid.append(cell);continue;}
        cell.append(download);
        if(['gif','svg'].includes(item.params.output_format)){cell.append(node('p','此格式请下载后编辑。'));grid.append(cell);continue;}
        cell.append(button('继续编辑',()=>{reuse(item);source={id:item.id,index:im.index};$('#source-note').hidden=false;$('#source-note').textContent='已选择这张生成图片作为参考图。';$('#source-clear').hidden=false;}));grid.append(cell);
      }
      card.append(grid);
      const actions=node('div');actions.className='image-actions';
      actions.append(button('复用提示词 / 再次生成',()=>{reuse(item);source=null;$('#source-note').hidden=true;$('#source-clear').hidden=true;tell('已填入原参数，点击开始生成提交新任务。');}),button('复制提示词',async()=>{await navigator.clipboard.writeText(item.params.prompt);tell('提示词已复制。');}));
      if(item.can_delete&&!active)actions.append(button('删除记录',async()=>{if(!confirm('删除这条历史及关联图片？已使用额度不会返还。'))return;await api('api/tasks/'+item.id,{method:'DELETE'});await refresh();}));
      card.append(actions);cards.push(card);
    }
    const keep=new Set(cards);
    for(const child of [...box.children])if(!keep.has(child))child.remove();
    cards.forEach((card,index)=>{if(box.children[index]!==card)box.insertBefore(card,box.children[index]||null);});
    if(!cards.length)box.append(node('p','暂无图片。填写上方描述，开始第一次创作。'));
    $('#image-prev').disabled=offset===0;$('#image-next').disabled=!data.has_more;updateProgress();
  }
  async function admin(){if(!$('#quota-form'))return;const data=await api('api/admin');enabled=data.enabled;employees=data.employees;$('#image-toggle').textContent=enabled?'暂停生成':'恢复生成';const q=$('#quota-form');if(!q.user_id.options.length){options(q.user_id,employees.map(u=>String(u.id)),Object.fromEntries(employees.map(u=>[u.id,u.name])));quotaSelection();}const stats=$('#image-stats');stats.replaceChildren();for(const [name,title] of [['users','按员工'],['models','按模型'],['states','任务状态'],['daily','每日趋势'],['monthly','每月趋势']]){const section=node('section');section.append(node('h3',title));const table=node('table');const head=node('tr');for(const label of ['项目','任务数','API 请求数','估算 USD'])head.append(node('th',label));table.append(head);for(const row of data[name]){const tr=node('tr');let label=name==='users'?(employees.find(u=>u.id===row.label)?.name||row.label):row.label;if(name==='states')label=statuses[label]||label;for(const value of [label??'已删除内容',row.tasks,row.calls,row.estimated_usd==null?'未知':row.estimated_usd.toFixed(4)])tr.append(node('td',String(value)));table.append(tr);}section.append(table);stats.append(section);}}
  function quotaSelection(){const q=$('#quota-form'),u=employees.find(u=>String(u.id)===q.user_id.value);if(u){q.daily.value=u.daily;q.monthly.value=u.monthly;}}
  async function refresh(){await settings();await history();await admin();}
  form.model.onchange=capabilities;form.output_format.onchange=formatOptions;form.size.onchange=formatOptions;form.oninput=()=>{key=null;};form.images.onchange=()=>{const preview=$('#reference-preview');preview.replaceChildren();for(const f of form.images.files){const img=node('img');const url=URL.createObjectURL(f);img.src=url;img.alt=f.name;img.onload=img.onerror=()=>URL.revokeObjectURL(url);preview.append(img);}};
  form.onsubmit=async e=>{
    e.preventDefault();if(submitting)return;
    submitting=true;$('#image-submit').disabled=true;$('#image-submit').textContent='正在提交…';
    const started=Date.now()/1000;submittedTask=null;
    submissionStatus.classList.remove('image-submission-error');submissionStatus.replaceChildren(progressView({state:'submitting',created:started}));submissionStatus.hidden=false;updateProgress();
    key=key||crypto.randomUUID();
    try{
      const body=new FormData(form);body.set('n',form.n.value);body.set('size',form.size.value);body.set('partial_images',form.partial_images.value);
      if(!form.images.files.length)body.delete('images');if(source){body.set('source_id',source.id);body.set('source_index',source.index);}
      const result=await api('api/tasks',{method:'POST',headers:{'Idempotency-Key':key},body});
      submittedTask=result.id;key=null;offset=0;
      submissionStatus.replaceChildren(progressView({state:'pending',created:started}));updateProgress();
      tell('任务已提交，生成过程会在下方自动更新。');
      await history().catch(connectionLost);
      const target=[...$('#image-history').children].find(card=>card.dataset.taskId===result.id)||submissionStatus;
      target.scrollIntoView({behavior:matchMedia('(prefers-reduced-motion: reduce)').matches?'instant':'smooth',block:'start'});
    }catch(e){
      submissionStatus.replaceChildren(node('p',e.message));submissionStatus.classList.add('image-submission-error');tell(e.message);
    }finally{
      submitting=false;$('#image-submit').textContent='开始生成';await settings().catch(e=>tell(e.message));
    }
  };
  $('#source-clear').onclick=()=>{source=null;key=null;$('#source-note').hidden=true;$('#source-clear').hidden=true;};$('#image-close').onclick=()=>$('#image-lightbox').close();$('#image-refresh').onclick=()=>refresh().catch(e=>tell(e.message));$('#image-scope').onchange=()=>{offset=0;history().catch(e=>tell(e.message));};$('#image-prev').onclick=()=>{offset=Math.max(0,offset-25);history().catch(e=>tell(e.message));};$('#image-next').onclick=()=>{offset+=25;history().catch(e=>tell(e.message));};
  if($('#quota-form')){$('#quota-form').user_id.onchange=quotaSelection;$('#quota-form').onsubmit=async e=>{e.preventDefault();try{await api('api/admin',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(Object.fromEntries(new FormData(e.target)))});tell('额度已保存。');await refresh();}catch(e){tell(e.message);}};$('#image-toggle').onclick=async()=>{try{await api('api/admin',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({enabled:!enabled})});await refresh();}catch(e){tell(e.message);}};}
  refresh().then(()=>{for(const [title,prompt] of Object.entries(config.templates))$('#image-templates').append(button(title,()=>{form.prompt.value=prompt;key=null;}));}).catch(e=>tell(e.message));
  setInterval(()=>{if(!document.hidden)updateProgress();},1000);
  setInterval(()=>{if(!document.hidden&&!submitting){history().catch(connectionLost);settings().catch(()=>{});}},5000);
  document.addEventListener('visibilitychange',()=>{if(!document.hidden){updateProgress();history().catch(connectionLost);}});
})();
