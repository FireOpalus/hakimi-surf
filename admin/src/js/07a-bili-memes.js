((App)=>{
const {$,text,el,dateTime,table,button,trackDirty,clearDirty,onLogout,bindFormSubmit,zoneLabel,cfgSourceLabels}=App.core;
const api=(...a)=>App.core.api(...a),apiRaw=(...a)=>App.core.apiRaw(...a),busy=(...a)=>App.core.busy(...a),notice=(...a)=>App.core.notice(...a),confirmDialog=(...a)=>App.core.confirmDialog(...a),confirmDiscardTabChanges=(...a)=>App.core.confirmDiscardTabChanges(...a);

const biliRunStatusLabels={ok:'完成',done:'完成',completed:'完成',skipped:'跳过',cooldown:'风控冷却',failed:'失败',uncertain:'结果不确定'};
const biliRefreshLabels={ready:'已就绪',fresh:'当前有效（无需续期）',refreshed:'已自动续期',unconfigured:'未配置 refresh_token（建议扫码登录开启自动续期）',no_refresh_token:'未配置 refresh_token（建议扫码登录开启自动续期）',bili_cookie_expired:'Cookie 已过期，请重新扫码'};
const videoStatusLabels={succeeded:'成功',ok:'成功',done:'成功',failed:'失败',uncertain:'结果不确定',working:'处理中'};
const memeErrorLabels={
  invalid_meme_label:'表情标签无效（须为 1～24 个汉字、字母、数字、下划线或短横线）',
  invalid_meme_filename:'表情文件名无效（仅支持 jpg / png / gif / webp）',
  meme_upload_too_large:'单张表情图片超过体积上限',
  meme_image_format:'不支持的图片格式，请上传 jpg / png / gif / webp',
  meme_image_dimensions:'表情图片分辨率不合法或过大',
  invalid_meme_image:'图片文件已损坏或无法解析',
  meme_library_full:'表情包库数量或总容量已达上限',
  meme_label_exists:'同名表情已存在',
  meme_file_unavailable:'表情图片文件暂时不可用',
  meme_not_found:'未找到对应的表情包',
  meme_image_unavailable:'表情预览图暂不可用',
  compressed_meme_upload_forbidden:'表情上传不支持压缩编码，请使用原始图片直传',
  meme_image_required:'请上传有效的图片文件（jpg / png / gif / webp）',
  meme_upload_timeout:'表情图片上传超时，请稍后重试',
  'HTTP 413':'表情图片超过服务器请求体上限（413）'
};
function mapMemeError(err){
  const msg=String(err?.message||'操作失败');
  const code=msg.split('（')[0].trim();
  if(memeErrorLabels[code])return memeErrorLabels[code];
  if(code.startsWith('HTTP 413'))return memeErrorLabels['HTTP 413'];
  return msg;
}
function checkFormDirty(formId){
  if(App.core.isFormDirty)return Boolean(App.core.isFormDirty&&App.core.isFormDirty(formId));
  const form=typeof formId==='string'?$(formId):formId;
  return Boolean(form&&App.core.dirtyRegistry?.get(form)?.dirty);
}

const BILI_QR_MAX_RETRIES=3;
let biliQrTimer=null;
let biliQrKey='';
let biliQrPolling=false;
let biliQrPaused=false;
let biliQrRetries=0;

function stopBiliQr(msg=''){
  if(biliQrTimer){clearTimeout(biliQrTimer);biliQrTimer=null;}
  biliQrKey='';
  biliQrPolling=false;
  biliQrPaused=false;
  biliQrRetries=0;
  const box=$('bili-qr-box');
  if(box){box.replaceChildren();box.hidden=true;}
  const cancelBtn=$('bili-qr-cancel');
  if(cancelBtn)cancelBtn.hidden=true;
  if(msg!==null)text('bili-qr-status',msg);
}

function renderQrSvg(container,modules){
  const n=Array.isArray(modules)?modules.length:0;
  if(!n)return;
  const ns='http://www.w3.org/2000/svg',quiet=4,total=n+quiet*2;
  const svg=document.createElementNS(ns,'svg');
  svg.setAttribute('viewBox',`0 0 ${total} ${total}`);
  svg.setAttribute('role','img');
  svg.setAttribute('aria-label','B 站扫码登录二维码');
  const bg=document.createElementNS(ns,'rect');
  bg.setAttribute('width',String(total));
  bg.setAttribute('height',String(total));
  bg.setAttribute('fill','#ffffff');
  svg.appendChild(bg);
  let d='';
  for(let r=0;r<n;r++){
    const row=modules[r];
    for(let c=0;c<row.length;c++){
      if(row[c]==='1')d+=`M${c+quiet} ${r+quiet}h1v1h-1z`;
    }
  }
  const path=document.createElementNS(ns,'path');
  path.setAttribute('d',d);
  path.setAttribute('fill','#000000');
  svg.appendChild(path);
  container.replaceChildren(svg);
  container.hidden=false;
}

async function pollBiliQr(){
  if(!biliQrKey||!App.core.token||biliQrPolling)return;
  if(document.hidden){
    biliQrPaused=true;
    text('bili-qr-status','页面已切至后台，扫码轮询已暂停（切回前台自动继续）…');
    return;
  }
  biliQrPaused=false;
  biliQrPolling=true;
  const key=biliQrKey;
  try{
    const r=await api('bili-account/qr-poll','POST',{qrcode_key:key});
    if(!App.core.token||biliQrKey!==key)return;
    biliQrRetries=0;
    if(r.status==='waiting'){
      text('bili-qr-status','请使用手机 B 站 App 扫码登录…');
      biliQrTimer=setTimeout(()=>{biliQrTimer=null;biliQrPolling=false;pollBiliQr();},2500);
      return;
    }
    if(r.status==='scanned'){
      text('bili-qr-status','已扫描，请在手机 B 站上点击「确认登录」…');
      biliQrTimer=setTimeout(()=>{biliQrTimer=null;biliQrPolling=false;pollBiliQr();},2000);
      return;
    }
    if(r.status==='expired'){
      stopBiliQr('二维码已过期，请重新点击「扫码登录 B 站」。');
      return;
    }
    if(r.status==='confirmed'){
      const mask=r.account_mask?('（账号 '+r.account_mask+'）'):'';
      const rtNote=r.has_refresh_token?'，已开启自动续期并解除冷却':'，已解除冷却';
      stopBiliQr('扫码登录成功'+mask+rtNote+'。');
      notice('B 站扫码登录成功'+mask+rtNote);
      try{
        await biliAccount();
      }catch(refreshErr){
        if(refreshErr?.name!=='AbortError'){
          notice('B 站扫码登录已成功，但刷新账号状态失败：'+(refreshErr?.message||refreshErr),true);
        }
      }
      return;
    }
    stopBiliQr('扫码状态异常，请重试。');
  }catch(err){
    if(biliQrKey!==key)return;
    if(err?.name==='AbortError'){
      stopBiliQr('');
      return;
    }
    biliQrRetries++;
    if(biliQrRetries<=BILI_QR_MAX_RETRIES){
      const delayMs=Math.min(10000,2000*Math.pow(2,biliQrRetries-1));
      text('bili-qr-status','扫码轮询暂时异常，正在第 '+biliQrRetries+'/'+BILI_QR_MAX_RETRIES+' 次重试：'+(err?.message||err));
      biliQrTimer=setTimeout(()=>{biliQrTimer=null;biliQrPolling=false;pollBiliQr();},delayMs);
      return;
    }
    stopBiliQr('扫码轮询连续失败 '+BILI_QR_MAX_RETRIES+' 次：'+(err?.message||err));
  }finally{
    if(!biliQrTimer)biliQrPolling=false;
  }
}
document.addEventListener('visibilitychange',()=>{
  if(!document.hidden&&biliQrPaused&&biliQrKey&&App.core.token&&!biliQrPolling){
    biliQrPaused=false;
    pollBiliQr();
  }
});

async function biliAccount(opts={}){
  let d;
  try{
    d=await api('bili-account');
  }catch(err){
    if(err?.name!=='AbortError'&&App.core.token){
      const msg=err?.message||String(err);
      text('bili-state','B 站账号状态加载失败：'+msg);
      $('bili-runs').replaceChildren(el('p','B 站巡逻记录加载失败：'+msg,'empty-state error'));
    }
    throw err;
  }
  if(!App.core.token)return;
  const c=d.config,h=d.watch_history_counts,rf=d.cookie_refresh||{};
  if(opts.forceConfig||!checkFormDirty('bili-policy')){
    $('bili-enabled').checked=c.enabled;
    $('bili-like').checked=c.allow_like;
    $('bili-favorite').checked=c.allow_favorite;
    $('bili-folder').value=c.favorite_folder_id;
    $('bili-limit').value=c.daily_action_limit;
    clearDirty('bili-policy');
  }
  text('bili-state','账号 '+(d.account_mask||'未验证')+' · 时区 '+zoneLabel(d.timezone)+' · 配置来自 '+(cfgSourceLabels[d.source]||d.source)+' · 今日互动尝试 '+d.actions_today+' 次'+(d.uncertain_actions?' · 互动回执待核实 '+d.uncertain_actions+' 条':'')+(d.cooldown_until>Date.now()/1000?' · 冷却至 '+dateTime(d.cooldown_until):'')+(d.last_error?' · '+d.last_error:''));
  text('bili-watch-history','学习完成 '+h.done+' 条 · 处理中 '+h.processing+' 条 · 读取暂时失败 '+h.retryable+' 条'+(h.exhausted?'（其中 '+h.exhausted+' 条已达重试上限）':'')+' · 结果待核实 '+h.uncertain+' 条');
  text('bili-credential-state','凭证来源 '+(cfgSourceLabels[d.credential_source]||d.credential_source)+' · '+Object.entries(d.credentials).map(([k,v])=>k+': '+(v?'已设置（隐藏）':'未设置')).join(' · ')+' · refresh_token: '+(rf.configured?'已设置（隐藏）':'未设置'));
  const rfLabel=biliRefreshLabels[rf.status]||rf.status||'未知';
  text('bili-refresh-state','Cookie 自动续期：'+rfLabel+(rf.last_check_at?' · 上次检查 '+dateTime(rf.last_check_at):'')+(rf.last_refreshed_at?' · 上次续期 '+dateTime(rf.last_refreshed_at):''));
  table('bili-runs',['触发来源','状态','时间','原因'],d.recent_runs.map(x=>[x.slot.startsWith('life-')?'世界引擎':x.slot.startsWith('manual')?'手动':x.slot,biliRunStatusLabels[x.status]||x.status,dateTime(x.created),x.reason||'—']),'暂无最近巡逻记录。');
  await videoWatch(opts);
}
for(let n=1;n<=20;n++)$('video-watch-limit').add(new Option(n+' 次',String(n),n===3,n===3));
async function videoWatch(opts={}){
  const d=await api('bili-account/video-watch');if(!App.core.token)return;
  const c=d.config;
  if(opts.forceConfig||!checkFormDirty('video-watch-policy')){
    $('video-watch-enabled').checked=c.enabled;
    $('video-watch-seconds').value=c.max_seconds;
    $('video-watch-limit').value=String(c.daily_limit);
    clearDirty('video-watch-policy');
  }
  const remaining=c.daily_limit==='unlimited'?'不限次数':'剩余 '+d.remaining_today+' 次';
  text('video-watch-state','原片分析 '+(c.enabled?'已开启':'已关闭')+' · 配置来自 '+(cfgSourceLabels[d.source]||d.source)+' · 今日已尝试 '+d.attempts_today+' 次 · '+remaining+(d.remote_cleanup_pending?' · 远端文件待清理 '+d.remote_cleanup_pending+' 个（自动重试）':''));
  table('video-watch-attempts',['时间','视频','状态','原因'],(d.recent_attempts||[]).map(x=>[dateTime(x.created),x.bvid,videoStatusLabels[x.status]||x.status,d.reasons?.[x.reason]||x.reason||'—']),'暂无最近原片分析尝试记录。');
}
bindFormSubmit('video-watch-policy',async()=>{
  const seconds=Number($('video-watch-seconds').value),selected=$('video-watch-limit').value;
  if(!Number.isInteger(seconds)||seconds<30||seconds>Number($('video-watch-seconds').max))throw Error('视频时长须为 30～900 秒的整数');
  const dailyLimit=selected==='unlimited'?'unlimited':Number(selected);
  await api('bili-account/video-watch','PUT',{enabled:$('video-watch-enabled').checked,max_seconds:seconds,daily_limit:dailyLimit});
  notice('看片设置已保存并立即生效');await videoWatch({forceConfig:true});
});
$('video-watch-reset').addEventListener('click',e=>busy(e.target,async()=>{
  if(!(await confirmDialog('恢复 .env 中的原片分析设置？',{danger:true,confirmLabel:'恢复默认'})))return;
  await api('bili-account/video-watch','DELETE');notice('看片设置已恢复 .env 初始值');await videoWatch({forceConfig:true});
}));
$('bili-refresh').addEventListener('click',e=>busy(e.target,async()=>{
  if(!(await confirmDiscardTabChanges('bili-account','刷新 B 站账号状态')))return;
  await biliAccount({forceConfig:true});
}));
$('bili-qr-start').addEventListener('click',e=>busy(e.target,async()=>{
  stopBiliQr('正在生成 B 站登录二维码…');
  const r=await api('bili-account/qr-start','POST');
  if(!App.core.token)return;
  biliQrKey=r.qrcode_key||'';
  renderQrSvg($('bili-qr-box'),r.qr_modules);
  $('bili-qr-cancel').hidden=false;
  text('bili-qr-status','请打开手机 B 站 App 扫描二维码（'+(r.via_cn_node?'经境内家宽节点':'本机直连')+'，约 3 分钟有效）…');
  biliQrTimer=setTimeout(()=>{biliQrTimer=null;pollBiliQr();},2000);
}));
$('bili-qr-cancel').addEventListener('click',()=>stopBiliQr('已取消扫码。'));
$('bili-refresh-cookie').addEventListener('click',e=>busy(e.target,async()=>{
  notice('正在检查 B 站 Cookie 续期状态…');
  const r=await api('bili-account/refresh','POST');
  if(r.refreshed)notice('B 站 Cookie 续期成功并已生效');
  else if(r.reason==='fresh')notice('当前 B 站 Cookie 仍有效，无需续期');
  else if(r.reason==='no_refresh_token')notice('尚未配置 refresh_token，请先点击「扫码登录 B 站」开启自动续期',true);
  else notice('Cookie 续期结果：'+(r.status||r.reason||'ok'));
  await biliAccount();
}));
bindFormSubmit('bili-credentials',async()=>{
  const clearCooldown=$('bili-clear-cooldown').checked;
  await api('bili-account/credentials','POST',{sessdata:$('bili-sessdata').value.trim(),bili_jct:$('bili-jct').value.trim(),buvid3:$('bili-buvid3').value.trim(),buvid4:$('bili-buvid4').value.trim(),refresh_token:$('bili-refresh-token').value.trim(),clear_cooldown:clearCooldown});
  for(const id of ['bili-sessdata','bili-jct','bili-buvid3','bili-buvid4','bili-refresh-token'])$(id).value='';
  $('bili-clear-cooldown').checked=false;
  clearDirty('bili-credentials');
  notice(clearCooldown?'凭证已加密保存并解除 12 小时冷却':'凭证已加密保存；原有风控冷却继续有效');
  await biliAccount();
});
bindFormSubmit('bili-policy',async()=>{
  await api('bili-account','PUT',{enabled:$('bili-enabled').checked,allow_like:$('bili-like').checked,allow_favorite:$('bili-favorite').checked,favorite_folder_id:$('bili-folder').value.trim(),daily_action_limit:Number($('bili-limit').value)});
  notice('小号巡逻设置已保存');
  await biliAccount({forceConfig:true});
});
$('bili-clear').addEventListener('click',e=>busy(e.target,async()=>{
  if(!(await confirmDialog('清除保存的 B 站凭证，停止账号巡逻？',{danger:true,confirmLabel:'清除凭证'})))return;
  await api('bili-account/credentials','POST',{clear:true});for(const id of ['bili-sessdata','bili-jct','bili-buvid3','bili-buvid4','bili-refresh-token'])$(id).value='';$('bili-clear-cooldown').checked=false;clearDirty('bili-credentials');notice('已清除保存的 B 站凭证');await biliAccount();
}));
$('bili-reset').addEventListener('click',e=>busy(e.target,async()=>{
  if(!(await confirmDialog('恢复 B 站小号巡逻的 .env 初始设置？',{danger:true,confirmLabel:'恢复 .env 设置'})))return;
  await api('bili-account','DELETE');notice('小号巡逻设置已恢复 .env 初始值');await biliAccount({forceConfig:true});
}));
for(const [id,action] of [['bili-test','test'],['bili-run','run']]){
  $(id).addEventListener('click',e=>busy(e.target,async()=>{notice('正在执行，低频请求可能需要一些时间…');const r=await api('bili-account/'+action,'POST',undefined,{timeout:180000});notice('小号巡逻：'+r.status+(r.reason?' · '+r.reason:''));await biliAccount();}));
}

let memeGeneration=0;
const memeBlobCache=new Map();
let memeObserver=null;
let memeFetchQueue=[];
let memeActiveFetches=0;
const MEME_CONCURRENCY=4;
const DEFAULT_MEME_LIMITS={maxMemes:100,maxLibraryBytes:50*1024*1024,maxUploadBytes:5*1024*1024};
let memeLimits={...DEFAULT_MEME_LIMITS};
let memeCurrentCount=0;
let memeCurrentBytes=0;

function resetMemeLoader(){
  memeGeneration++;
  if(memeObserver){memeObserver.disconnect();memeObserver=null;}
  memeFetchQueue=[];
}
function clearMemePreviews(revokeAll=false){
  resetMemeLoader();
  if(revokeAll){
    for(const url of memeBlobCache.values())URL.revokeObjectURL(url);
    memeBlobCache.clear();
  }
  $('meme-list').replaceChildren();
  text('meme-state','');
}
function memeRequest(path,method='GET',body){
  return apiRaw('/admin/api/memes'+path,method,body,{
    mapError:detail=>mapMemeError({message:detail})
  });
}
function pumpMemeQueue(){
  while(memeActiveFetches<MEME_CONCURRENCY&&memeFetchQueue.length&&App.core.token){
    const task=memeFetchQueue.shift();
    if(task.generation!==memeGeneration)continue;
    if(memeBlobCache.has(task.id)){
      task.img.src=memeBlobCache.get(task.id);
      continue;
    }
    memeActiveFetches++;
    (async()=>{
      try{
        const response=await App.actions.memeRequest('/'+encodeURIComponent(task.id)+'/image');
        const blob=await response.blob();
        if(!App.core.token){return;}
        let url=memeBlobCache.get(task.id);
        if(!url){
          url=URL.createObjectURL(blob);
          memeBlobCache.set(task.id,url);
        }
        if(task.generation===memeGeneration)task.img.src=url;
      }catch(err){
        if(err?.name!=='AbortError'&&App.core.token&&task.generation===memeGeneration){
          task.card.append(el('small','预览暂不可用'));
        }
      }finally{
        memeActiveFetches--;
        pumpMemeQueue();
      }
    })();
  }
}
async function memes(){
  resetMemeLoader();
  const generation=memeGeneration;
  let d;
  try{
    d=await api('memes');
  }catch(err){
    if(err?.name!=='AbortError'&&App.core.token&&generation===memeGeneration){
      const msg=mapMemeError(err);
      text('meme-state','表情包列表加载失败：'+msg);
      $('meme-list').replaceChildren(el('p','表情包列表加载失败：'+msg,'empty-state error'));
    }
    throw err;
  }
  if(!App.core.token||generation!==memeGeneration)return;
  const items=Array.isArray(d.items)?d.items:[];
  if(Number.isFinite(Number(d.max_memes))&&Number(d.max_memes)>0)memeLimits.maxMemes=Number(d.max_memes);
  const rawLibMax=d.max_library_bytes??d.max_bytes;
  if(Number.isFinite(Number(rawLibMax))&&Number(rawLibMax)>0)memeLimits.maxLibraryBytes=Number(rawLibMax);
  if(Number.isFinite(Number(d.max_upload_bytes))&&Number(d.max_upload_bytes)>0)memeLimits.maxUploadBytes=Number(d.max_upload_bytes);
  memeCurrentCount=items.length;
  memeCurrentBytes=items.reduce((n,item)=>n+(Number(item.byte_size)||0),0);
  const validIds=new Set(items.map(item=>item.id));
  for(const [id,url] of memeBlobCache){
    if(!validIds.has(id)){URL.revokeObjectURL(url);memeBlobCache.delete(id);}
  }
  text('meme-prompt-count','当前已加载到 Prompt 的有效表情数量：'+(d.loaded_prompt_count??0));
  text('meme-state',items.length+' / '+memeLimits.maxMemes+' 张 · '+(memeCurrentBytes/1048576).toFixed(2)+' / '+(memeLimits.maxLibraryBytes/1048576).toFixed(0)+' MiB');
  const listEl=$('meme-list');
  listEl.replaceChildren();
  if(!items.length){listEl.append(el('p','还没有表情包。上传一张即可加入可选标签。','empty-state'));return;}
  const lazyTargets=new WeakMap();
  if('IntersectionObserver' in window){
    memeObserver=new IntersectionObserver(entries=>{
      for(const entry of entries){
        if(!entry.isIntersecting)continue;
        memeObserver.unobserve(entry.target);
        const task=lazyTargets.get(entry.target);
        if(task&&task.generation===memeGeneration){
          memeFetchQueue.push(task);
          pumpMemeQueue();
        }
      }
    },{rootMargin:'200px 0px'});
  }
  for(const item of items){
    const card=el('article',undefined,'meme-item'),img=el('img');
    img.alt=item.label;
    img.decoding='async';
    card.append(
      img,
      el('h3',item.label),
      el('small',item.width+' × '+item.height+' · '+Math.ceil(item.byte_size/1024)+' KiB'),
      button('删除',async()=>{
        if(!(await confirmDialog('确认删除表情「'+item.label+'」？白名单将立即更新。',{danger:true,confirmLabel:'删除表情'})))return;
        try{
          await api('memes/'+encodeURIComponent(item.id),'DELETE');
        }catch(err){
          if(err?.name==='AbortError')throw err;
          throw Error(mapMemeError(err));
        }
        const oldUrl=memeBlobCache.get(item.id);
        if(oldUrl){URL.revokeObjectURL(oldUrl);memeBlobCache.delete(item.id);}
        notice('表情已移除，白名单立即更新');
        await memes();
      },'danger')
    );
    listEl.append(card);
    if(memeBlobCache.has(item.id)){
      img.src=memeBlobCache.get(item.id);
    }else{
      const task={id:item.id,img,card,generation};
      if(memeObserver){
        lazyTargets.set(card,task);
        memeObserver.observe(card);
      }else{
        memeFetchQueue.push(task);
      }
    }
  }
  if(!memeObserver)pumpMemeQueue();
}
$('meme-refresh').addEventListener('click',e=>busy(e.target,memes));
const memeQueue=[],memeLabelOk=s=>/^[A-Za-z0-9_\-\u3400-\u4dbf\u4e00-\u9fff]{1,24}$/.test(s);
function clearMemeQueue(){
  for(const item of memeQueue)if(item.url)URL.revokeObjectURL(item.url);
  memeQueue.length=0;
  $('meme-pending').replaceChildren();
}
function renderMemeQueue(){
  const box=$('meme-pending');
  box.replaceChildren();
  memeQueue.forEach((item,idx)=>{
    const row=el('div',undefined,'meme-q-item');
    const img=el('img');
    img.alt=item.file.name;
    img.src=item.url;
    const input=el('input');
    input.maxLength=24;
    input.placeholder='标签（1～24字，如 疑惑）';
    input.value=item.label;
    input.addEventListener('input',()=>{item.label=input.value.trim();});
    const info=el('small',Math.ceil(item.file.size/1024)+' KiB · '+item.file.name);
    const del=button('移除',()=>{
      if(item.url)URL.revokeObjectURL(item.url);
      memeQueue.splice(idx,1);
      renderMemeQueue();
    },'danger');
    row.append(img,input,info,del);
    box.append(row);
  });
}
function queueMemeFiles(files){
  const batch=$('meme-batch-label').value.trim();
  const maxSingle=memeLimits.maxUploadBytes;
  let added=0,skipped=0;
  for(const file of files||[]){
    if(!/\.(?:jpe?g|png|gif|webp)$/i.test(file.name)||file.size>maxSingle){
      skipped++;
      continue;
    }
    const stem=file.name.replace(/\.[^.]+$/,'');
    const ext=(file.name.match(/\.(jpe?g|png|gif|webp)$/i)||['','jpg'])[1].toLowerCase();
    const label=memeLabelOk(batch)?batch:(memeLabelOk(stem)?stem:'');
    memeQueue.push({file,label,ext,url:URL.createObjectURL(file)});
    added++;
  }
  renderMemeQueue();
  if(skipped){
    notice('已跳过 '+skipped+' 张不支持格式或超过 '+(maxSingle/1048576).toFixed(0)+' MiB 的图片',true);
  }else if(added){
    notice('已加入待传列表：'+added+' 张，确认标签后点击批量上传');
  }
}
$('meme-file').addEventListener('change',e=>{queueMemeFiles(e.target.files);e.target.value='';});
$('meme-dropzone').addEventListener('click',()=>$('meme-file').click());
$('meme-dropzone').addEventListener('keydown',e=>{if(e.key==='Enter'||e.key===' '){e.preventDefault();$('meme-file').click();}});
$('meme-dropzone').addEventListener('dragover',e=>{e.preventDefault();$('meme-dropzone').classList.add('drag');});
$('meme-dropzone').addEventListener('dragleave',()=>$('meme-dropzone').classList.remove('drag'));
$('meme-dropzone').addEventListener('drop',e=>{e.preventDefault();$('meme-dropzone').classList.remove('drag');queueMemeFiles(e.dataTransfer?.files);});
$('meme-apply-batch').addEventListener('click',()=>{const batch=$('meme-batch-label').value.trim();if(!memeLabelOk(batch)){notice('标签须为 1～24 个汉字、字母、数字、下划线或短横线',true);return;}memeQueue.forEach(item=>{item.label=batch;});renderMemeQueue();notice('已统一填充标签：'+batch);});
$('meme-clear-queue').addEventListener('click',clearMemeQueue);
bindFormSubmit('meme-upload',async()=>{
  if(!memeQueue.length&&$('meme-file').files.length)queueMemeFiles($('meme-file').files);
  if(!memeQueue.length)throw Error('请先选择或拖入图片');
  const bad=memeQueue.find(item=>!memeLabelOk(item.label));
  if(bad)throw Error('请为「'+bad.file.name+'」填写 1～24 字有效标签（汉字/字母/数字/_/-）');
  if(memeQueue.length>memeLimits.maxMemes||memeCurrentCount+memeQueue.length>memeLimits.maxMemes){
    throw Error('待上传数量超出表情库上限（最多 '+memeLimits.maxMemes+' 张，当前已有 '+memeCurrentCount+' 张，待传 '+memeQueue.length+' 张）');
  }
  const queueBytes=memeQueue.reduce((sum,item)=>sum+(Number(item.file?.size)||0),0);
  if(queueBytes>memeLimits.maxLibraryBytes||memeCurrentBytes+queueBytes>memeLimits.maxLibraryBytes){
    throw Error('待上传总大小超出表情库上限（上限 '+(memeLimits.maxLibraryBytes/1048576).toFixed(0)+' MiB，当前 '+(memeCurrentBytes/1048576).toFixed(2)+' MiB，待传 '+(queueBytes/1048576).toFixed(2)+' MiB）');
  }
  let ok=0,failed=0,anim=0;
  const failReasons=[];
  const failedItems=[];
  try{
    while(memeQueue.length){
      const item=memeQueue.shift();
      try{
        const r=await App.actions.memeRequest('/upload/'+encodeURIComponent(item.label+'.'+item.ext),'POST',item.file);
        const d=await r.json();
        if(!App.core.token){
          if(item.url)URL.revokeObjectURL(item.url);
          return;
        }
        if(item.url)URL.revokeObjectURL(item.url);
        ok++;
        if(d?.first_frame_only)anim++;
      }catch(err){
        if(err?.name==='AbortError'){
          failedItems.push(item,...memeQueue.splice(0));
          throw err;
        }
        failed++;
        failedItems.push(item);
        if(failReasons.length<3)failReasons.push(item.file.name+'：'+mapMemeError(err));
      }
      renderMemeQueue();
    }
  }finally{
    if(failedItems.length){
      memeQueue.unshift(...failedItems);
      renderMemeQueue();
    }
    if(App.core.token){
      try{await memes();}catch(refreshErr){
        if(refreshErr?.name!=='AbortError')notice('表情包列表刷新失败：'+mapMemeError(refreshErr),true);
      }
    }
  }
  const animNote=anim?('（其中 '+anim+' 张动画保留第一帧）'):'';
  if(failed>0){
    notice('批量上传完成：成功 '+ok+' / 失败 '+failed+animNote+(failReasons.length?' · '+failReasons.join('；'):''),true);
  }else{
    notice('批量上传完成：成功 '+ok+' / 失败 0，白名单立即更新'+animNote);
  }
});

trackDirty('bili-credentials','B 站小号凭证');
trackDirty('bili-policy','小号巡逻设置');
trackDirty('video-watch-policy','原片分析设置');

onLogout(()=>{
  stopBiliQr('');
  clearMemePreviews(true);
  clearMemeQueue();
  memeLimits={...DEFAULT_MEME_LIMITS};
  memeCurrentCount=0;
  memeCurrentBytes=0;
  text('meme-prompt-count','当前已加载到 Prompt 的有效表情数量：0');
  for(const id of ['bili-state','bili-watch-history','bili-credential-state','bili-refresh-state','video-watch-state'])text(id,'');
  for(const id of ['bili-runs','video-watch-attempts'])$(id).replaceChildren();
});

Object.assign(App.views,{biliAccount,videoWatch,memes,memeErrorLabels,pollBiliQr});
Object.assign(App.actions,{memeRequest,mapMemeError,clearMemePreviews,clearMemeQueue,queueMemeFiles,renderMemeQueue,stopBiliQr});
})(App);
