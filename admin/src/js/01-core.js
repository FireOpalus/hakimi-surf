const App={core:{},views:{},actions:{}};
((App)=>{
let token='',tab='overview',session=null,timer=null;
let sessionRequests=new AbortController();
let tabRequests=new AbortController();
function abortTabRequests(){
  tabRequests.abort();
  tabRequests=new AbortController();
}
function activeRequestSignal(method='GET'){
  return String(method||'GET').toUpperCase()==='GET'?tabRequests.signal:sessionRequests.signal;
}
let displayZone='Asia/Shanghai';
const zoneLabel=zone=>zone==='Asia/Shanghai'?'北京时间':zone;
const regionName=code=>({CN:'境内节点',KR:'境外节点'})[code]||code;
const cfgSourceLabels={admin:'SQLite 热配置',sqlite:'SQLite 热配置',env:'.env 默认值',none:'未配置'};
const $=id=>document.getElementById(id);
const text=(id,value)=>{$(id).textContent=String(value??'');};
const el=(tag,value,cls)=>{
  const n=document.createElement(tag);
  if(Array.isArray(value)){
    for(const child of value){
      if(child===null||child===undefined||child===false)continue;
      n.append(child instanceof Node?child:document.createTextNode(String(child)));
    }
  }else if(value instanceof Node){
    n.append(value);
  }else if(value!==undefined){
    n.textContent=String(value);
  }
  if(cls)n.className=cls;
  return n;
};
const pill=(label,variant='muted')=>el('span',label,'pill pill-'+variant);
const pillRow=(...nodes)=>{
  const d=el('div',undefined,'pill-row');
  d.append(...nodes.filter(Boolean));
  return d;
};
const selectOption=(value,label)=>{
  const option=el('option',label);
  option.value=value;
  return option;
};
function formatPlatformBadge(platform){
  const p=String(platform||'onebot').toLowerCase();
  if(p==='onebot')return pill('QQ','paid');
  if(p==='qq')return pill('QQ 官方','vertex');
  if(p==='telegram')return pill('Telegram','tg');
  if(p==='discord')return pill('Discord','vertex');
  return pill(p,'muted');
}
function parseBotThreshold(raw,optional=false){
  const s=String(raw??'').trim();
  if(!s&&optional)return null;
  const n=Number(s);
  if(!Number.isFinite(n)||n<.01||n>1)throw Error('Bot 回复阈值须为 0.01～1.00');
  return n;
}
const usd=(value,digits=4)=>{
  if(value===null||value===undefined||value==='')return '—';
  const n=Number(value);
  if(!Number.isFinite(n))return String(value);
  return (n<0?'-$':'$')+Math.abs(n).toFixed(digits);
};
function money(amount,digits=6){
  if(amount===null||amount===undefined||amount==='')return '未知';
  const n=Number(amount);
  if(!Number.isFinite(n))return String(amount);
  return usd(n/1e6,digits);
}
function dateTime(t){
  return t?new Date(t*1000).toLocaleString('zh-CN',{timeZone:displayZone,hour12:false}):'—';
}
function lifeFmt(t,tz){
  if(!t)return '—';
  try{return new Intl.DateTimeFormat('zh-CN',{timeZone:tz||'Asia/Shanghai',dateStyle:'short',timeStyle:'short'}).format(new Date(t*1000));}
  catch{return dateTime(t);}
}
function debounceFn(fn,ms=150){
  let handle=null;
  return (...args)=>{
    clearTimeout(handle);
    handle=setTimeout(()=>{handle=null;fn(...args);},ms);
  };
}

let noticeTimer=null;
const NOTICE_STACK_MAX=2;
function hideNotice(){
  clearTimeout(noticeTimer);
  noticeTimer=null;
  $('notice').hidden=true;
}
function clearNoticeStack(){
  const stack=$('notice-stack');
  if(stack)stack.replaceChildren();
}
// 新通知到来时，把仍在显示的上一条移入下方的历史栈（最多保留 2 条），避免连续操作时互相覆盖。
function stashNotice(){
  const stack=$('notice-stack');
  const previous=$('notice-text').textContent;
  if(!stack||$('notice').hidden||!previous)return;
  const failed=$('notice').className==='error';
  const item=el('div',undefined,'notice-item'+(failed?' error':''));
  const close=el('button','×','notice-close');
  close.type='button';
  close.setAttribute('aria-label','关闭通知');
  close.addEventListener('click',()=>item.remove?.());
  item.append(el('span',previous,'notice-item-text'),close);
  if(typeof stack.prepend==='function')stack.prepend(item);else stack.append(item);
  while(stack.children.length>NOTICE_STACK_MAX){
    const last=stack.lastElementChild;
    if(!last?.remove)break;
    last.remove();
  }
  if(!failed)setTimeout(()=>item.remove?.(),6000);
}
function notice(value,error=false){
  stashNotice();
  clearTimeout(noticeTimer);
  noticeTimer=null;
  const box=$('notice');
  box.setAttribute('role',error?'alert':'status');
  box.setAttribute('aria-live',error?'assertive':'polite');
  text('notice-text',value);
  box.hidden=false;
  box.className=error?'error':'';
  if(!error)noticeTimer=setTimeout(()=>{box.hidden=true;noticeTimer=null;},6000);
}
$('notice-close').addEventListener('click',hideNotice);

document.addEventListener('visibilitychange',()=>{
  document.body.classList.toggle('page-hidden',document.hidden);
});

const modalEl=$('modal-dialog');
const modalForm=$('modal-form');
const modalInput=$('modal-input');
const modalTextarea=$('modal-textarea');
const modalConfirmBtn=$('modal-confirm');
const modalCancelBtn=$('modal-cancel');
let modalResolver=null;
let modalMode='confirm';
let modalMultiline=false;
let modalLocked=false;

function closeModalWith(result){
  const resolve=modalResolver;
  modalResolver=null;
  modalLocked=false;
  if(modalEl.open)modalEl.close();
  modalInput.type='text';
  modalInput.value='';
  modalTextarea.value='';
  if(resolve)resolve(result);
}

modalForm.addEventListener('submit',e=>{
  e.preventDefault();
  if(!modalResolver)return;
  if(modalMode==='prompt'){
    closeModalWith(modalMultiline?modalTextarea.value:modalInput.value);
  }else{
    closeModalWith(true);
  }
});
modalCancelBtn.addEventListener('click',()=>closeModalWith(modalMode==='prompt'?null:false));
$('modal-close').addEventListener('click',()=>closeModalWith(modalMode==='prompt'?null:false));
modalEl.addEventListener('cancel',e=>{
  e.preventDefault();
  closeModalWith(modalMode==='prompt'?null:false);
});
modalEl.addEventListener('click',e=>{
  if(e.target===modalEl&&!modalLocked)closeModalWith(modalMode==='prompt'?null:false);
});

function openModalDialog(mode,opts={}){
  if(modalResolver)closeModalWith(modalMode==='prompt'?null:false);
  modalMode=mode;
  modalMultiline=Boolean(opts.multiline);
  modalLocked=Boolean(opts.locked);
  text('modal-title',opts.title||(mode==='prompt'?'请输入':'确认操作'));
  text('modal-message',opts.message||'');
  $('modal-message').hidden=!opts.message;
  text('modal-hint',opts.hint||'');
  $('modal-hint').hidden=!opts.hint;
  modalCancelBtn.textContent=opts.cancelLabel||'取消';
  modalConfirmBtn.textContent=opts.confirmLabel||(mode==='prompt'?'确定':'确认');
  modalConfirmBtn.className=opts.danger?'danger':'primary';

  const isPrompt=mode==='prompt';
  modalInput.type=opts.inputType||'text';
  modalInput.hidden=!isPrompt||modalMultiline;
  modalTextarea.hidden=!isPrompt||!modalMultiline;
  modalInput.disabled=modalInput.hidden;
  modalTextarea.disabled=modalTextarea.hidden;
  if(isPrompt){
    const field=modalMultiline?modalTextarea:modalInput;
    field.value=String(opts.defaultValue??'');
    field.placeholder=opts.placeholder||'';
  }
  return new Promise(resolve=>{
    modalResolver=resolve;
    modalEl.showModal();
    if(isPrompt){
      const field=modalMultiline?modalTextarea:modalInput;
      field.focus();
      field.select();
    }else{
      modalConfirmBtn.focus();
    }
  });
}

function confirmDialog(message,opts={}){
  return openModalDialog('confirm',{
    title:opts.title||'确认操作',
    message,
    hint:opts.hint||'',
    danger:Boolean(opts.danger),
    confirmLabel:opts.confirmLabel||'确认',
    cancelLabel:opts.cancelLabel||'取消'
  });
}

function promptDialog(title,opts={}){
  return openModalDialog('prompt',{
    title,
    message:opts.message||'',
    hint:opts.hint||'',
    defaultValue:opts.defaultValue??'',
    multiline:Boolean(opts.multiline),
    inputType:opts.inputType||'text',
    locked:Boolean(opts.locked),
    placeholder:opts.placeholder||'',
    confirmLabel:opts.confirmLabel||'确定',
    cancelLabel:opts.cancelLabel||'取消'
  });
}

const dirtyRegistry=new Map();
const dirtyListeners=[];
const discardHandlers=new WeakMap();
function onDirtyChange(fn){dirtyListeners.push(fn);}
function registerDiscardHandler(formOrId,fn){
  const form=typeof formOrId==='string'?$(formOrId):formOrId;
  if(!form||typeof fn!=='function')return;
  discardHandlers.set(form,fn);
}
function runDiscardHandlers(formsOrTabId){
  const forms=typeof formsOrTabId==='string'
    ?[...dirtyRegistry.values()].filter(entry=>entry.tabId===formsOrTabId).map(entry=>entry.form)
    :(Array.isArray(formsOrTabId)?formsOrTabId:[formsOrTabId]);
  for(const form of forms){
    const fn=discardHandlers.get(form);
    if(fn){try{fn(form);}catch{}}
  }
}
function openEnclosingDetails(node){
  for(let p=node?.parentElement;p;p=p.parentElement){
    if(p.tagName==='DETAILS')p.open=true;
  }
}
function updatePageDirtyBadge(){
  const dirtyLabels=[];
  for(const entry of dirtyRegistry.values()){
    if(entry.dirty&&entry.tabId===tab)dirtyLabels.push(entry.label);
  }
  for(const fn of dirtyListeners){
    try{fn(dirtyLabels);}catch{}
  }
  const badge=$('page-dirty-badge');
  if(!badge)return;
  badge.hidden=dirtyLabels.length===0;
  badge.textContent=dirtyLabels.length?('有未保存修改：'+dirtyLabels.join('、')):'有未保存修改';
}
function ensureFormDirtyBadge(form){
  const rows=form.querySelectorAll('.row');
  const host=rows.length?rows[rows.length-1]:form;
  let badge=form.querySelector('.dirty-badge[data-dirty-indicator]');
  if(!badge){
    badge=el('span','未保存','dirty-badge');
    badge.dataset.dirtyIndicator='1';
    badge.hidden=true;
    host.append(badge);
  }
  return badge;
}
function controlType(ctrl){
  return String(ctrl?.type||ctrl?.getAttribute?.('type')||'').toLowerCase();
}
function snapshotForm(form){
  if(!form||typeof form.querySelectorAll!=='function')return null;
  const controls=form.querySelectorAll('input,select,textarea');
  const parts=[];
  for(let i=0;i<controls.length;i++){
    const c=controls[i];
    const t=controlType(c);
    if(c.tagName==='INPUT'&&(t==='search'||t==='button'||t==='submit'||t==='reset'||t==='image'))continue;
    let v;
    if(t==='checkbox'||t==='radio'){
      v=Boolean(c.checked);
    }else if(c.tagName==='SELECT'&&c.multiple){
      const sel=c.selectedOptions?.length?[...c.selectedOptions]:[...(c.options||[])].filter(o=>o.selected);
      v=sel.map(o=>String(o.value??'')).join('\u001f');
    }else if(t==='file'){
      v=[...(c.files||[])].map(f=>`${f?.name||''}:${f?.size||0}:${f?.lastModified||0}`).join('\u001f');
    }else{
      v=String(c.value??'');
    }
    parts.push([i,c.id||'',c.name||'',t,v]);
  }
  return parts.length?JSON.stringify(parts):null;
}
function trackDirty(formOrId,label){
  const form=typeof formOrId==='string'?$(formOrId):formOrId;
  if(!form||dirtyRegistry.has(form))return;
  const section=form.closest('section.tab');
  const entry={
    form,
    label:label||'表单',
    tabId:section?section.id:'',
    badge:ensureFormDirtyBadge(form),
    dirty:false,
    manualDirty:false,
    baseline:snapshotForm(form)
  };
  dirtyRegistry.set(form,entry);
  const handleEdit=e=>{
    if(!token)return;
    if(e.target&&controlType(e.target)==='search')return;
    const snap=snapshotForm(entry.form);
    const isDirty=entry.manualDirty||(snap===null||entry.baseline===null?true:snap!==entry.baseline);
    entry.dirty=isDirty;
    entry.badge.hidden=!isDirty;
    if(isDirty)openEnclosingDetails(entry.form);
    updatePageDirtyBadge();
  };
  form.addEventListener('input',handleEdit);
  form.addEventListener('change',handleEdit);
}
function markDirty(formOrId){
  const form=typeof formOrId==='string'?$(formOrId):formOrId;
  const entry=dirtyRegistry.get(form);
  if(!entry)return;
  const snap=snapshotForm(entry.form);
  entry.manualDirty=snap===null||entry.baseline===null||snap===entry.baseline;
  entry.dirty=true;
  entry.badge.hidden=false;
  openEnclosingDetails(entry.form);
  updatePageDirtyBadge();
}
function clearDirty(formOrId){
  const form=typeof formOrId==='string'?$(formOrId):formOrId;
  const entry=dirtyRegistry.get(form);
  if(!entry)return;
  entry.manualDirty=false;
  entry.dirty=false;
  entry.baseline=snapshotForm(entry.form);
  entry.badge.hidden=true;
  updatePageDirtyBadge();
}
function clearTabDirty(tabId){
  for(const entry of dirtyRegistry.values()){
    if(entry.tabId===tabId){
      entry.manualDirty=false;
      entry.dirty=false;
      entry.baseline=snapshotForm(entry.form);
      entry.badge.hidden=true;
    }
  }
  updatePageDirtyBadge();
}
function clearAllDirty(){
  for(const entry of dirtyRegistry.values()){
    entry.manualDirty=false;
    entry.dirty=false;
    entry.baseline=snapshotForm(entry.form);
    entry.badge.hidden=true;
  }
  updatePageDirtyBadge();
}
function isFormDirty(formOrId){
  const form=typeof formOrId==='string'?$(formOrId):formOrId;
  return Boolean(form&&dirtyRegistry.get(form)?.dirty);
}
function hasAnyDirtyForm(){
  for(const entry of dirtyRegistry.values()){
    if(entry.dirty)return true;
  }
  return false;
}
if(typeof window!=='undefined'&&typeof window.addEventListener==='function'){
  window.addEventListener('beforeunload',e=>{
    if(token&&hasAnyDirtyForm()){
      e.preventDefault();
      e.returnValue='';
    }
  });
}
function dirtyFormsForTab(tabId){
  const labels=[];
  for(const entry of dirtyRegistry.values()){
    if(entry.dirty&&entry.tabId===tabId)labels.push(entry.label);
  }
  return labels;
}
function isTabDirty(tabId=tab){
  return dirtyFormsForTab(tabId).length>0;
}
async function confirmDiscardTabChanges(tabId=tab,actionLabel='离开当前页面'){
  const labels=dirtyFormsForTab(tabId);
  if(!labels.length)return true;
  const ok=await App.core.confirmDialog(
    '当前页面的「'+labels.join('、')+'」有尚未保存的修改。确定要'+actionLabel+'并放弃修改吗？',
    {title:'放弃未保存的修改？',danger:true,confirmLabel:'放弃修改',cancelLabel:'继续编辑'}
  );
  if(ok)clearTabDirty(tabId);
  return ok;
}

const logoutHooks=[];
function onLogout(fn){logoutHooks.push(fn);}

const DEFAULT_API_TIMEOUT_MS=30000;
let authenticating=false;
let reauthPromise=null;
function isSessionActive(){
  if(!token||authenticating)return false;
  const appEl=$('app'),loginEl=$('login');
  if(appEl?.hidden&&loginEl&&!loginEl.hidden)return false;
  return true;
}
function bindRequestSignal(baseSignal,timeoutMs){
  const rawMs=timeoutMs===0||timeoutMs===false?0:(timeoutMs===undefined||timeoutMs===null?DEFAULT_API_TIMEOUT_MS:Number(timeoutMs));
  const ms=Number.isFinite(rawMs)?rawMs:DEFAULT_API_TIMEOUT_MS;
  if(ms<=0){
    return {signal:baseSignal,timedOut:()=>false,cleanup(){}};
  }
  const controller=new AbortController();
  let didTimeout=false;
  const handleBaseAbort=()=>{
    try{controller.abort(baseSignal?.reason);}catch{controller.abort();}
  };
  if(baseSignal?.aborted){
    handleBaseAbort();
    return {signal:controller.signal,timedOut:()=>false,cleanup(){}};
  }
  if(typeof baseSignal?.addEventListener==='function'){
    baseSignal.addEventListener('abort',handleBaseAbort,{once:true});
  }
  const timerId=setTimeout(()=>{
    didTimeout=true;
    try{controller.abort(new DOMException('请求超时，请稍后重试','TimeoutError'));}
    catch{controller.abort();}
  },ms);
  return {
    signal:controller.signal,
    timedOut:()=>didTimeout,
    cleanup(){
      clearTimeout(timerId);
      if(typeof baseSignal?.removeEventListener==='function'){
        baseSignal.removeEventListener('abort',handleBaseAbort);
      }
    }
  };
}
function statusFallbackMessage(status){
  if(status===413)return '请求体超过上限';
  if(status===502||status===503||status===504)return '引擎正在重启或不可用，请稍后重试';
  return 'HTTP '+status;
}
async function verifyCandidateToken(candidate){
  const verifyReq=bindRequestSignal(sessionRequests.signal,15000);
  try{
    const headers={Authorization:'Bearer '+candidate};
    let r=await fetch('/admin/api/global/overview',{
      method:'GET',signal:verifyReq.signal,headers,
      cache:'no-store',credentials:'omit',redirect:'error'
    });
    if(r.status===404||r.status===405){
      r=await fetch('/admin/api/global/dashboard',{
        method:'GET',signal:verifyReq.signal,headers,
        cache:'no-store',credentials:'omit',redirect:'error'
      });
    }
    if(r.ok)return {ok:true};
    let detail='';
    try{detail=(await r.json())?.detail||'';}catch{}
    return {ok:false,status:r.status,detail};
  }catch(e){
    if(verifyReq.timedOut())return {ok:false,status:0,detail:'timeout'};
    if(sessionRequests.signal.aborted||e?.name==='AbortError')return {ok:false,aborted:true};
    return {ok:false,status:0,detail:e?.message||'network_error'};
  }finally{
    verifyReq.cleanup();
  }
}
function reauthenticate(failedToken){
  if(token&&failedToken&&token!==failedToken)return Promise.resolve(true);
  if(reauthPromise)return reauthPromise;
  let current=null;
  current=(async()=>{
    try{
      let hint='';
      while(true){
        const entered=await App.core.promptDialog('会话已锁定',{
          message:'管理口令已失效，请重新输入口令以继续。当前页面未保存的表单内容已保留。',
          hint,
          placeholder:'ADMIN_TOKEN',
          inputType:'password',
          confirmLabel:'解锁继续',
          cancelLabel:'退出登录',
          locked:true
        });
        if(entered===null){
          if(token)App.core.logout();
          return false;
        }
        const candidate=String(entered);
        if(!candidate.trim()){
          hint='请输入管理口令。';
          continue;
        }
        const check=await verifyCandidateToken(candidate);
        if(check.ok){
          token=candidate;
          return true;
        }
        if(check.aborted)return false;
        if(check.status===403&&check.detail==='admin_disabled'){
          if(token)App.core.logout();
          return false;
        }
        if(check.status===401){
          hint='管理口令无效，请重新输入。';
          continue;
        }
        if(check.status===429||check.detail==='login_rate_limited'){
          hint='登录尝试过于频繁，请稍后再试。';
          continue;
        }
        if(check.status===502||check.status===503||check.status===504){
          hint='引擎正在重启或不可用，请稍后重试。';
          continue;
        }
        hint=check.detail==='timeout'?'验证超时，请稍后重试。':'验证失败，请重试或点击退出登录。';
      }
    }finally{
      if(reauthPromise===current)reauthPromise=null;
    }
  })();
  reauthPromise=current;
  return current;
}

const hints={
  invalid_admin_input:'输入参数无效，请检查填写内容。',
  module_disabled:'模块已关闭，可在模块详情中开启。',
  weather_location_missing:'请先保存观测地点。',
  weather_unavailable:'天气服务暂时不可用，请稍后再查。',
  weather_stale:'天气数据已过期，请稍后再查。',
  weather_location_changed:'地点已更改，请重新查询。',
  weather_city_lookup_unavailable:'城市查询暂时不可用，可重试或输入经纬度。',
  weather_ip_lookup_unavailable:'暂时无法识别服务器地点，可重试或搜索城市。',
  module_sensor_unavailable:'暂时无法读取传感器，可稍后重试。',
  module_not_registered:'模块当前未注册，请刷新目录。',
  authentication_required:'管理口令无效，请重新输入。',
  login_rate_limited:'登录尝试过于频繁，请稍后再试。',
  admin_disabled:'管理入口已关闭。',
  protected_identity:'受保护的身份或唯一 Owner 账号不允许此操作。',
  delete_friend_onebot_only:'仅 QQ（OneBot）账号支持同时移除好友。',
  invalid_target:'目标账号格式无效，请输入纯数字 QQ 号或 平台:用户ID。',
  person_not_found:'未找到对应的统一身份档案。',
  account_not_found:'未找到对应的平台账号。',
  identity_unavailable:'统一身份服务暂未就绪。',
  drive_etag_required:'Google Drive 未返回文件 ETag 校验头，本次远端变更已安全中止，请稍后重试。',
  db_backup_too_large:'主数据库加密备份体积超过云端上传上限（32 MiB），已保留本地备份，请检查数据清理与压缩策略。',
  sessions_backup_too_large:'会话数据库压缩备份体积超过云端上传上限（32 MiB），已保留本地备份并跳过云端上传。'
};

async function api(path,method='GET',data,opts={}){
  const baseSignal=opts.signal||App.core.activeRequestSignal(method);
  const req=bindRequestSignal(baseSignal,opts.timeout);
  const sentToken=token;
  let r;
  try{
    r=await fetch('/admin/api/'+path,{
      method,signal:req.signal,
      headers:{Authorization:'Bearer '+sentToken,...(data===undefined?{}:{'Content-Type':'application/json'}),...(opts.extraHeaders||{})},
      body:data===undefined?undefined:JSON.stringify(data),
      cache:'no-store',credentials:'omit',redirect:'error'
    });
    if(req.timedOut())throw Error('请求超时，请稍后重试');
    if(baseSignal?.aborted||req.signal?.aborted)throw new DOMException('请求已取消','AbortError');
    if(!r.ok){
      let value=null;
      try{value=await r.json();}catch{}
      if(req.timedOut())throw Error('请求超时，请稍后重试');
      if(baseSignal?.aborted||req.signal?.aborted)throw new DOMException('请求已取消','AbortError');
      const detail=value&&typeof value==='object'?value.detail:'';
      if(r.status===401){
        if(!opts._retried&&isSessionActive()){
          req.cleanup();
          const ok=await reauthenticate(sentToken);
          if(ok){
            if(baseSignal?.aborted)throw new DOMException('请求已取消','AbortError');
            return api(path,method,data,{...opts,_retried:true});
          }
          if(!token)throw new DOMException('会话已退出','AbortError');
        }
      }else if(r.status===403&&(detail==='admin_disabled'||isSessionActive())){
        if(isSessionActive())App.core.logout();
      }
      const invField=(value&&typeof value==='object'&&(value.invalid_field||value.field))||r.headers?.get?.('X-Invalid-Field')||'';
      const baseMsg=(detail&&(hints[detail]||detail))||statusFallbackMessage(r.status);
      throw Error(invField&&!baseMsg.includes(invField)?(baseMsg+'（字段：'+invField+'）'):baseMsg);
    }
    let value;
    try{value=await r.json();}
    catch(e){
      if(req.timedOut())throw Error('请求超时，请稍后重试');
      if(baseSignal?.aborted||req.signal?.aborted)throw e;
      throw Error('服务器未返回有效 JSON');
    }
    if(req.timedOut())throw Error('请求超时，请稍后重试');
    if(baseSignal?.aborted||req.signal?.aborted)throw new DOMException('请求已取消','AbortError');
    return value;
  }catch(e){
    if(req.timedOut())throw Error('请求超时，请稍后重试');
    throw e;
  }finally{
    req.cleanup();
  }
}

async function apiRaw(path,method='GET',body,opts={}){
  const baseSignal=opts.signal||App.core.activeRequestSignal(method);
  const req=bindRequestSignal(baseSignal,opts.timeout===undefined?0:opts.timeout);
  const sentToken=token;
  const url=path.startsWith('/admin/api/')?path:('/admin/api/'+path);
  const contentType=opts.contentType||(body?(body.type||'application/octet-stream'):'');
  const headers={Authorization:'Bearer '+sentToken,...(contentType?{'Content-Type':contentType}:{}),...(opts.extraHeaders||{})};
  try{
    const r=await fetch(url,{method,signal:req.signal,headers,body,cache:'no-store',credentials:'omit',redirect:'error'});
    if(req.timedOut())throw Error('请求超时，请稍后重试');
    if(baseSignal?.aborted||req.signal?.aborted)throw new DOMException('请求已取消','AbortError');
    if(!r.ok){
      let detail='';
      try{detail=(await r.json())?.detail||'';}catch{}
      if(req.timedOut())throw Error('请求超时，请稍后重试');
      if(baseSignal?.aborted||req.signal?.aborted)throw new DOMException('请求已取消','AbortError');
      const replayable=!(typeof ReadableStream!=='undefined'&&body instanceof ReadableStream);
      if(r.status===401&&replayable&&!opts._retried&&isSessionActive()){
        req.cleanup();
        const ok=await reauthenticate(sentToken);
        if(ok){
          if(baseSignal?.aborted)throw new DOMException('请求已取消','AbortError');
          return apiRaw(path,method,body,{...opts,_retried:true});
        }
        if(!token)throw new DOMException('会话已退出','AbortError');
      }else if(r.status===403&&(detail==='admin_disabled'||isSessionActive())){
        if(isSessionActive())App.core.logout();
      }
      const errKey=detail||statusFallbackMessage(r.status);
      throw Error(opts.mapError?opts.mapError(errKey):errKey);
    }
    return r;
  }catch(e){
    if(req.timedOut())throw Error('请求超时，请稍后重试');
    throw e;
  }finally{
    req.cleanup();
  }
}

async function busy(btn,fn){
  if(btn){btn.disabled=true;btn.setAttribute('aria-busy','true');}
  try{await fn();}catch(e){if(e.name!=='AbortError')App.core.notice(e.message,true);}
  finally{if(btn){btn.disabled=false;btn.removeAttribute('aria-busy');}}
}

function bindFormSubmit(formOrId,btnOrHandler,maybeHandler){
  const form=typeof formOrId==='string'?$(formOrId):formOrId;
  if(!form)return null;
  const hasBtn=typeof btnOrHandler!=='function';
  const btnOrId=hasBtn?btnOrHandler:null;
  const handler=hasBtn?maybeHandler:btnOrHandler;
  if(typeof handler!=='function')return null;
  const listener=e=>{
    e.preventDefault();
    const btn=typeof btnOrId==='string'?$(btnOrId):(btnOrId||e.submitter);
    return App.core.busy(btn,()=>handler(e,form,btn));
  };
  form.addEventListener('submit',listener);
  return listener;
}

function button(label,fn,cls='secondary'){
  const b=el('button',label,cls);
  b.type='button';
  b.addEventListener('click',()=>App.core.busy(b,fn));
  return b;
}

function table(id,headers,rows,emptyText){
  const target=typeof id==='string'?$(id):id;
  const t=el('table'),thead=el('thead'),head=el('tr'),body=el('tbody');
  headers.forEach(v=>{const th=el('th',v);th.scope='col';head.append(th);});
  thead.append(head);t.append(thead,body);
  rows.forEach(values=>{
    const row=el('tr');
    values.forEach(v=>{
      const cell=el('td');
      if(v instanceof Node)cell.append(v);
      else cell.textContent=String(v??'—');
      row.append(cell);
    });
    body.append(row);
  });
  target.replaceChildren(t);
  if(!rows.length)target.append(el('p',emptyText||'还没有记录，新的动态会出现在这里。','empty-state'));
}

function kpiCard(label,value,note,variant=''){
  const card=el('div',undefined,'kpi-card'+(variant?' kpi-'+variant:''));
  card.append(el('span',label,'kpi-label'),el('strong',value,'kpi-value'));
  if(note)card.append(el('span',note,'kpi-note'));
  return card;
}

async function loadJsonFileInto(fileInput,textarea){
  const file=fileInput.files?.[0];
  if(!file)return;
  if(file.size>65536){fileInput.value='';throw Error('Service Account JSON 文件超过 64 KiB 上限');}
  const raw=await file.text();
  JSON.parse(raw);
  textarea.value=raw;
  textarea.dispatchEvent(new Event('input',{bubbles:true}));
  fileInput.value='';
  App.core.notice('已读取 JSON 文件：'+file.name);
}

function logout(){
  authenticating=false;
  sessionRequests.abort();
  sessionRequests=new AbortController();
  abortTabRequests();
  if(timer){clearInterval(timer);timer=null;}
  session=null;
  token='';
  if(modalResolver)closeModalWith(modalMode==='prompt'?null:false);
  if($('module-finder').open)$('module-finder').close();
  if($('session-dialog').open)$('session-dialog').close();
  $('token').value='';
  document.body.classList.remove('authenticated');
  $('menu-toggle').hidden=true;
  $('open-finder').hidden=true;
  $('finder-query').value='';
  $('finder-query').setAttribute('aria-expanded','false');
  $('finder-results').replaceChildren();
  $('login-error').hidden=true;
  $('token').removeAttribute('aria-invalid');
  text('login-error','');
  document.title='洁米奈星夜';
  hideNotice();
  clearNoticeStack();
  text('last-updated','尚未刷新');
  $('last-updated').removeAttribute('datetime');

  for(const form of document.querySelectorAll('#app form, #session-dialog form')){
    form.reset();
  }
  for(const input of document.querySelectorAll('#app input[type="password"], #app input[type="file"], #app input[type="search"], #app textarea, #session-dialog textarea, #session-dialog input')){
    if(input.type==='checkbox'||input.type==='radio')input.checked=false;
    else input.value='';
  }
  clearAllDirty();

  for(const hook of logoutHooks){
    try{hook();}catch{}
  }

  $('login').hidden=false;
  $('app').hidden=true;
  $('logout').hidden=true;
  if(location.hash){
    try{history.replaceState(null,'',location.pathname);}catch{}
  }
  $('token').focus();
}

Object.defineProperties(App.core,{
  token:{get:()=>token,set:v=>{token=v;},enumerable:true},
  tab:{get:()=>tab,set:v=>{tab=v;},enumerable:true},
  session:{get:()=>session,set:v=>{session=v;},enumerable:true},
  timer:{get:()=>timer,set:v=>{timer=v;},enumerable:true},
  displayZone:{get:()=>displayZone,set:v=>{displayZone=v;},enumerable:true},
  sessionRequests:{get:()=>sessionRequests,set:v=>{sessionRequests=v;},enumerable:true},
  tabRequests:{get:()=>tabRequests,set:v=>{tabRequests=v;},enumerable:true},
  authenticating:{get:()=>authenticating,set:v=>{authenticating=Boolean(v);},enumerable:true},
  reauthPending:{get:()=>Boolean(reauthPromise),enumerable:true}
});

Object.assign(App.core,{
  abortTabRequests,activeRequestSignal,zoneLabel,regionName,cfgSourceLabels,
  $,text,el,pill,pillRow,selectOption,formatPlatformBadge,parseBotThreshold,
  usd,money,dateTime,lifeFmt,debounceFn,
  hideNotice,clearNoticeStack,notice,confirmDialog,promptDialog,
  dirtyRegistry,dirtyListeners,onDirtyChange,registerDiscardHandler,runDiscardHandlers,
  openEnclosingDetails,updatePageDirtyBadge,trackDirty,markDirty,clearDirty,
  clearTabDirty,clearAllDirty,dirtyFormsForTab,isTabDirty,isFormDirty,hasAnyDirtyForm,confirmDiscardTabChanges,
  logoutHooks,onLogout,api,apiRaw,busy,bindFormSubmit,button,table,kpiCard,
  loadJsonFileInto,logout
});
})(App);
