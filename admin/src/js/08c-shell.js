((App)=>{
const {$,text,el,hideNotice,updatePageDirtyBadge,isTabDirty,runDiscardHandlers,abortTabRequests,onLogout,bindFormSubmit}=App.core;
const api=(...a)=>App.core.api(...a),busy=(...a)=>App.core.busy(...a),notice=(...a)=>App.core.notice(...a),confirmDiscardTabChanges=(...a)=>App.core.confirmDiscardTabChanges(...a);

const tabLoaders={
  overview:(...a)=>App.views.dashboard(...a),
  ledger:(...a)=>App.views.ledger(...a),
  'api-routing':()=>App.views.providers(),
  'reply-settings':()=>App.views.replySettings(),
  thinking:()=>Promise.all([App.views.thinking(),App.views.generationCaps()]),
  filter:()=>App.views.filters(),
  admission:()=>App.views.admission(),
  modules:()=>Promise.all([App.views.moduleDirectory(),App.views.systemDirectory()]),
  journal:()=>App.views.diaries(),
  'drive-sync':()=>App.views.driveSync(),
  'event-ledger':()=>App.views.eventLedger(),
  'voice-companion':()=>App.views.voiceCompanion(),
  'screen-watch':()=>App.views.screenWatch(),
  'colab-compute':(...a)=>App.views.colabCompute(...a),
  'identity-center':()=>App.views.identityCenter(),
  'plugin-bus':()=>App.views.pluginBus(),
  qq:()=>Promise.all([App.actions.loadModule('qq_social'),App.views.qqPrivacy(),App.views.longnick()]),
  telegram:()=>App.views.telegramTab(),
  bili:()=>App.actions.loadModule('bilibili_surf'),
  weather:()=>App.actions.loadModule('weather'),
  minecraft:()=>App.actions.loadModule('minecraft'),
  hands:()=>App.views.handsTab(),
  'group-policy':()=>App.views.groups(),
  memory:()=>Promise.all([App.views.unifiedMemory(),App.views.sessions(),App.views.compression()]),
  'bili-account':()=>App.views.biliAccount(),
  community:async()=>{
    const [moderation,profiles]=await Promise.allSettled([App.views.community(),App.views.affection()]);
    if(moderation.status==='rejected')throw moderation.reason;
    if(profiles.status==='rejected'&&profiles.reason.name!=='AbortError')notice('好感度接口暂不可用：'+profiles.reason.message,true);
  },
  memes:()=>App.views.memes(),
  songs:()=>App.views.songs(),
  proactive:()=>App.views.proactive(),
  life:()=>App.views.life(),
  patrol:()=>Promise.all([App.views.patrolLimits(),App.views.subscriptions()]),
  notebook:()=>App.views.notebook(),
  logs:()=>App.views.logs(),
  sandbox:()=>App.views.groups()
};
function refreshTab(key=App.core.tab){return tabLoaders[key]();}

const tabButtons=[...$('sidebar').querySelectorAll('[role=tab]')];
const workspaceNames={core:'主控台',modules:'功能模块'};
const lastTab={core:'overview',modules:'modules'};
const sections=new Map(tabButtons.map(btn=>{
  const platform=btn.closest('[data-module]'),group=btn.closest('.nav-group');
  return [btn.dataset.tab,{
    workspace:btn.closest('nav').dataset.workspace,module:platform?.dataset.module,
    button:btn,title:btn.querySelector('span').textContent,
    group:(platform?.querySelector('[role=tab] span')||group.querySelector('.nav-group-label'))?.textContent
  }];
}));
const sectionLocation=section=>[workspaceNames[section.workspace],section.group].filter(Boolean).join(' / ');

function syncHash(key,replace=false){
  const desired='#'+key;
  if(location.hash===desired)return;
  try{
    if(replace)history.replaceState({tab:key},'',desired);
    else history.pushState({tab:key},'',desired);
  }catch{}
}

function selectTab(key){
  const section=sections.get(key);
  if(!section)return;
  App.core.tab=key;
  const workspace=section.workspace;
  lastTab[workspace]=key;
  $('core-nav').hidden=workspace!=='core';
  $('modules-nav').hidden=workspace!=='modules';
  for(const b of $('workspace-switch').querySelectorAll('button')){
    b.setAttribute('aria-pressed',String(b.dataset.workspaceTarget===workspace));
  }
  text('drawer-title',workspaceNames[workspace]);
  for(const [id,{button:tabBtn,module}] of sections){
    if(tabBtn.hasAttribute('data-subpage'))tabBtn.hidden=module!==section.module;
    const active=id===key;
    $(id).hidden=!active;tabBtn.setAttribute('aria-selected',String(active));tabBtn.tabIndex=active?0:-1;
  }
  text('page-title',section.title);
  const headingSwitch=$('module-heading-switch');
  const modPage=App.actions.modulePage;
  if(modPage?.get(headingSwitch.querySelector('input')?.dataset.moduleSwitch)!==key){
    headingSwitch.replaceChildren();headingSwitch.hidden=true;
  }
  text('page-kicker',sectionLocation(section));
  if(workspace==='modules'&&key!=='modules'){
    const crumb=(label,targetKey)=>{
      const b=el('button',label,'crumb-link');b.type='button';b.dataset.openTab=targetKey;return b;
    };
    const kicker=$('page-kicker');
    kicker.replaceChildren(crumb('模块目录','modules'));
    if(section.button.hasAttribute('data-subpage')){
      const parent=modPage?.get(section.module);
      if(parent&&sections.has(parent))kicker.append(' / ',crumb(sections.get(parent).title,parent));
    }
  }
  $('last-updated').hidden=key!=='overview';
  $('refresh-module').hidden=!section.module||section.button.hasAttribute('data-subpage');
  text('page-description',section.button.dataset.description);
  $('page-description').hidden=key==='overview';
  $('overview-day').hidden=$('overview-tools').hidden=key!=='overview';
  updatePageDirtyBadge();
  document.title=section.title+' · 洁米奈星夜';
  window.scrollTo({top:0,behavior:'instant'});
}

const panelLoads=new WeakMap();
// 已成功加载过的面板再次进入时保留旧数据直接显示（仅在刷新期间锁定交互），不再整页变暗。
const loadedPanels=new Set();
let activeLoads=0;
function trackLoad(promise){
  activeLoads++;$('load-bar').classList.add('active');
  return promise.finally(()=>{
    activeLoads=Math.max(0,activeLoads-1);
    if(!activeLoads)$('load-bar').classList.remove('active');
  });
}
let lastVisit=0;
let navPromptPending=false;
const POLL_BASE_MS=15000;
const POLL_MAX_MS=300000;
let pollInFlight=false;
let pollFailures=0;
let pollSkipTicks=0;
let lastPollError='';
function resetPollState(){
  pollFailures=0;
  pollSkipTicks=0;
  lastPollError='';
}
function runPollTick({immediate=false}={}){
  if(document.hidden||!App.core.token||pollInFlight||App.core.reauthPending)return;
  const t=App.core.tab;
  const panel=$(t);
  if(panel&&panelLoads.has(panel))return;
  const read=t==='overview'?()=>App.views.dashboard(undefined,{lightweight:true}):t==='filter'?()=>App.views.decisionAudit():t==='logs'?()=>App.views.logs():null;
  if(!read)return;
  if(!immediate&&pollSkipTicks>0){
    pollSkipTicks--;
    return;
  }
  pollInFlight=true;
  (async()=>{
    try{
      await read();
      resetPollState();
    }catch(err){
      if(err?.name==='AbortError'||!App.core.token)return;
      pollFailures++;
      const backoffMs=Math.min(POLL_MAX_MS,POLL_BASE_MS*Math.pow(2,pollFailures));
      pollSkipTicks=Math.max(0,Math.round(backoffMs/POLL_BASE_MS)-1);
      const msg=err?.message||String(err);
      if(msg!==lastPollError){
        lastPollError=msg;
        notice(msg,true);
      }
    }finally{
      pollInFlight=false;
    }
  })();
}
document.addEventListener('visibilitychange',()=>{
  if(!document.hidden&&App.core.token)runPollTick({immediate:true});
});
onLogout(()=>{
  loadedPanels.clear();
  pollInFlight=false;
  resetPollState();
});
function scrollToHeading(panel,heading){
  App.actions.revealSectionFor?.(heading);
  if(heading.closest('[hidden]'))return;
  for(let parent=heading.parentElement;parent&&parent!==panel;parent=parent.parentElement){
    if(parent.tagName==='DETAILS')parent.open=true;
  }
  heading.focus({preventScroll:true});
  heading.scrollIntoView({block:'start'});
}
async function navigate(key,{focusContent=false,heading=null,fromHash=false,replaceHash=false}={}){
  if(!App.core.token||!sections.has(key))return;
  const sameTab=key===App.core.tab;
  const panel=$(key);
  if(sameTab&&loadedPanels.has(key)&&heading){
    App.actions.closeNavigation();
    scrollToHeading(panel,heading);
    return;
  }
  if(isTabDirty(App.core.tab)){
    if(navPromptPending)return;
    navPromptPending=true;
    const prevTab=App.core.tab;
    let ok=false;
    try{ok=await confirmDiscardTabChanges(prevTab,sameTab?'重新载入当前页面':'切换页面');}
    finally{navPromptPending=false;}
    if(!ok){
      if(fromHash&&!sameTab)App.actions.syncHash(App.core.tab,false);
      return;
    }
    runDiscardHandlers(prevTab);
  }
  const visit=++lastVisit;
  const drawerOpen=$('sidebar').classList.contains('open');
  App.actions.closeNavigation();
  const changed=key!==App.core.tab;
  if(changed){
    abortTabRequests();
    resetPollState();
  }
  App.actions.selectTab(key);
  if(!fromHash&&(changed||replaceHash||location.hash!=='#'+key)){
    App.actions.syncHash(key,replaceHash||!changed);
  }
  if(drawerOpen||focusContent)$('page-title').focus({preventScroll:true});
  const reqSignal=App.core.tabRequests.signal;
  let entry=panelLoads.get(panel);
  if(!entry||entry.signal.aborted){
    panel.inert=true;panel.setAttribute('aria-busy','true');
    if(loadedPanels.has(key))panel.dataset.refreshing='1';
    const promise=trackLoad(App.actions.refreshTab(key).then(()=>{
      if(!reqSignal.aborted)loadedPanels.add(key);
    })).finally(()=>{
      if(panelLoads.get(panel)?.promise===promise){
        panel.inert=false;panel.removeAttribute('aria-busy');delete panel.dataset.refreshing;panelLoads.delete(panel);
      }
    });
    entry={promise,signal:reqSignal};
    panelLoads.set(panel,entry);
  }
  try{await entry.promise;}
  catch(e){if(visit===lastVisit&&App.core.token&&e?.name!=='AbortError')notice(e.message,true);return;}
  if(!heading||visit!==lastVisit||!App.core.token)return;
  scrollToHeading(panel,heading);
}

function handleHashRoute(){
  if(!App.core.token)return;
  const key=location.hash.replace(/^#/,'');
  if(!key||key===App.core.tab||!sections.has(key))return;
  navigate(key,{fromHash:true});
}
window.addEventListener('hashchange',handleHashRoute);
window.addEventListener('popstate',handleHashRoute);

bindFormSubmit('login-form',async()=>{
  $('login-error').hidden=true;$('token').removeAttribute('aria-invalid');
  App.core.token=$('token').value;$('token').value='';
  const hashKey=location.hash.replace(/^#/,'');
  const isPluginDeepLink=Boolean(hashKey&&!sections.has(hashKey)&&hashKey.startsWith('plugin-'));
  const hasHashTarget=Boolean(hashKey&&hashKey!=='overview'&&(sections.has(hashKey)||isPluginDeepLink));
  let first=null;
  try{
    App.core.authenticating=true;
    first=await App.actions.fetchOverviewPayload();
    await App.views.dashboard(first,{lightweight:hasHashTarget});
  }catch(err){
    if(err.name==='AbortError')return;
    App.core.token='';text('login-error',err.message);$('login-error').hidden=false;
    $('token').setAttribute('aria-invalid','true');$('token').focus();return;
  }finally{
    App.core.authenticating=false;
  }
  if(!App.core.token)return;
  $('login').hidden=true;$('app').hidden=false;hideNotice();
  for(const id of ['logout','open-finder','menu-toggle','workspace-switch'])$(id).hidden=false;
  document.body.classList.add('authenticated');
  if(isPluginDeepLink&&typeof App.views.moduleDirectory==='function'){
    try{await App.views.moduleDirectory({background:true});}catch{}
    if(!App.core.token)return;
  }
  const resolvedHashTarget=Boolean(hashKey&&hashKey!=='overview'&&sections.has(hashKey));
  if(resolvedHashTarget){
    App.actions.selectTab('overview');
    navigate(hashKey,{fromHash:true,focusContent:true});
    if(!isPluginDeepLink&&hashKey!=='modules'&&typeof App.views.moduleDirectory==='function'){
      App.views.moduleDirectory({background:true}).catch(()=>{});
    }
  }else{
    loadedPanels.add('overview');
    App.actions.selectTab('overview');
    App.actions.syncHash('overview',true);
    $('page-title').focus({preventScroll:true});
    if(hasHashTarget){
      App.views.dashboard(first).catch(err=>{if(err?.name!=='AbortError'&&App.core.token)notice(err.message,true);});
    }
    if(!isPluginDeepLink&&typeof App.views.moduleDirectory==='function'){
      App.views.moduleDirectory({background:true}).catch(()=>{});
    }
  }
  if(App.core.timer){clearInterval(App.core.timer);App.core.timer=null;}
  pollInFlight=false;
  resetPollState();
  App.core.timer=setInterval(()=>runPollTick(),POLL_BASE_MS);
});
$('logout').addEventListener('click',()=>App.core.logout());

const narrowLayout=typeof window.matchMedia==='function'?window.matchMedia('(max-width:900px)'):{matches:false};
function closeNavigation(){
  $('sidebar').classList.remove('open');$('nav-scrim').hidden=true;
  $('menu-toggle').setAttribute('aria-expanded','false');document.body.classList.remove('nav-open');
  $('sidebar').inert=Boolean(narrowLayout?.matches);
  tabButtons.forEach(b=>b.tabIndex=b.dataset.tab===App.core.tab?0:-1);
}
function openNavigation(){
  $('sidebar').inert=false;$('sidebar').classList.add('open');$('nav-scrim').hidden=false;
  $('menu-toggle').setAttribute('aria-expanded','true');document.body.classList.add('nav-open');
  $('nav-'+App.core.tab)?.focus();
}
function dismissNavigation(){closeNavigation();$('menu-toggle').focus();}
$('menu-toggle').addEventListener('click',()=>$('sidebar').classList.contains('open')?dismissNavigation():openNavigation());
$('drawer-close').addEventListener('click',dismissNavigation);
$('nav-scrim').addEventListener('click',dismissNavigation);
$('sidebar').addEventListener('keydown',e=>{
  if(!$('sidebar').classList.contains('open'))return;
  if(e.key==='Escape'){e.preventDefault();dismissNavigation();}
  if(e.key==='Tab'){
    e.preventDefault();
    const current=tabButtons.find(b=>b.tabIndex===0)||$('nav-'+App.core.tab);
    (document.activeElement===$('drawer-close')?current:$('drawer-close')).focus();
  }
});
$('sidebar').addEventListener('keydown',e=>{
  if(!['ArrowDown','ArrowUp','Home','End'].includes(e.key))return;
  const visible=tabButtons.filter(b=>!b.closest('[hidden]'));
  const index=visible.indexOf(document.activeElement);
  if(index<0)return;
  e.preventDefault();
  const last=visible.length-1;
  const next=e.key==='Home'?0:e.key==='End'?last:(index+(e.key==='ArrowDown'?1:-1)+visible.length)%visible.length;
  visible.forEach((b,i)=>b.tabIndex=i===next?0:-1);visible[next].focus();
});
narrowLayout?.addEventListener?.('change',closeNavigation);
closeNavigation();

const finder=$('module-finder'),query=$('finder-query'),resultList=$('finder-results');
const finderEntries=[];
for(const [key,section] of sections){
  const locationText=sectionLocation(section);
  finderEntries.push({key,label:section.title,context:locationText});
  for(const heading of $(key).querySelectorAll('.card h2, .card h3')){
    const label=heading.textContent.trim();
    if(!label||label===section.title)continue;
    heading.tabIndex=-1;
    finderEntries.push({key,label,context:locationText+' / '+section.title,heading});
  }
}
let matches=[],activeResult=0;
function markResult(index,scroll=false){
  activeResult=index;
  [...resultList.children].forEach((item,i)=>item.setAttribute('aria-selected',String(i===index)));
  const option=resultList.children[index];
  if(option){
    query.setAttribute('aria-activedescendant',option.id);
    if(scroll)option.scrollIntoView({block:'nearest'});
  }else query.removeAttribute('aria-activedescendant');
}
function filterFinder(){
  const normalize=s=>s.normalize('NFKC').toLocaleLowerCase().replace(/\s+/g,'');
  const term=normalize(query.value);
  matches=finderEntries.filter(item=>{
    if(sections.get(item.key).button.closest('[data-module][hidden]'))return false;
    if(!term)return !item.heading;
    if(item.heading?.closest('[hidden]:not(.tab)'))return false;
    return normalize([item.label,item.context,item.key].join(' ')).includes(term);
  });
  if(term){
    const rank=item=>normalize(item.label)===term?0:normalize(item.label).startsWith(term)?1:normalize(item.label).includes(term)?2:3;
    matches.sort((a,b)=>rank(a)-rank(b));
  }
  resultList.replaceChildren(...matches.map((item,i)=>{
    const option=el('div',undefined,'finder-option');
    option.id='finder-option-'+i;option.dataset.result=String(i);option.setAttribute('role','option');
    option.append(el('strong',item.label),el('small',item.context));
    return option;
  }));
  resultList.scrollTop=0;$('finder-empty').hidden=matches.length>0;query.setAttribute('aria-expanded',String(matches.length>0));markResult(0);
}
function openFinder(){
  if(!App.core.token||$('app').hidden||$('session-dialog').open||$('modal-dialog').open)return;
  if(!finder.open){
    closeNavigation();query.value='';filterFinder();finder.showModal();
  }
  query.focus();
}
function chooseResult(index){
  const item=matches[index];if(!item)return;
  finder.close();navigate(item.key,{focusContent:true,heading:item.heading});
}
$('open-finder').addEventListener('click',openFinder);
$('finder-close').addEventListener('click',()=>finder.close());
finder.addEventListener('keydown',e=>{
  if(e.key==='Escape'&&!e.isComposing){e.preventDefault();finder.close();}
});
finder.addEventListener('close',()=>{
  if(finder.open)return;
  query.value='';matches=[];resultList.replaceChildren();query.removeAttribute('aria-activedescendant');query.setAttribute('aria-expanded','false');
});
query.addEventListener('input',filterFinder);
query.addEventListener('keydown',e=>{
  if(e.isComposing||!matches.length)return;
  if(e.key==='Enter'){e.preventDefault();chooseResult(activeResult);}
  if(e.key==='ArrowDown'||e.key==='ArrowUp'){
    e.preventDefault();markResult((activeResult+(e.key==='ArrowDown'?1:-1)+matches.length)%matches.length,true);
  }
});
resultList.addEventListener('click',e=>{
  const option=e.target.closest('[data-result]');if(option)chooseResult(Number(option.dataset.result));
});
if(typeof navigator!=='undefined'&&/Mac|iPhone|iPad/i.test(navigator.platform||''))text('finder-shortcut','⌘ K');
document.addEventListener('keydown',e=>{
  if(App.core.token&&!e.isComposing&&(e.ctrlKey||e.metaKey)&&e.key.toLowerCase()==='k'&&!$('session-dialog').open&&!$('modal-dialog').open){
    e.preventDefault();openFinder();
  }
});
function setTheme(dark){
  document.documentElement.dataset.theme=dark?'dark':'light';
  $('theme-toggle').setAttribute('aria-pressed',String(dark));
  $('theme-toggle').setAttribute('aria-label',dark?'切换浅色主题':'切换深色主题');
}
// 主题已由 <head> 预载脚本在首帧前写入 data-theme，这里只同步按钮状态。
setTheme(document.documentElement.dataset.theme==='dark');
$('theme-toggle').addEventListener('click',()=>{const dark=document.documentElement.dataset.theme!=='dark';setTheme(dark);try{localStorage.setItem('hakimi-theme',dark?'dark':'light');}catch{}});

tabButtons.forEach(tabBtn=>tabBtn.addEventListener('click',()=>navigate(tabBtn.dataset.tab)));
$('workspace-switch').addEventListener('click',e=>{
  const btn=e.target.closest('[data-workspace-target]');
  if(btn)navigate(lastTab[btn.dataset.workspaceTarget],{focusContent:true});
});
$('app').addEventListener('click',e=>{
  const btn=e.target.closest('[data-open-tab]');
  if(btn)navigate(btn.dataset.openTab,{focusContent:true});
});
$('reload-modules').addEventListener('click',()=>navigate('modules'));
$('refresh-module').addEventListener('click',async()=>{
  const curTab=App.core.tab;
  if(!(await confirmDiscardTabChanges(curTab,'刷新模块状态')))return;
  runDiscardHandlers(curTab);
  await navigate(curTab);
});
function handleDataActionClick(b){
  return busy(b,async()=>{
    const confirmMsg=b.dataset?.confirm||b.getAttribute?.('data-confirm')||'';
    if(confirmMsg){
      const danger=(b.dataset?.confirmDanger||b.getAttribute?.('data-confirm-danger')||'')==='1';
      if(!(await App.core.confirmDialog(confirmMsg,{danger})))return;
    }
    const targetTab=App.core.tab;
    notice('正在执行，请稍候…');
    const v=await api('actions/'+b.dataset.action,'POST',undefined,{timeout:0});
    notice(v.note||v.status||'快照已刷新');
    if(App.core.token&&App.core.tab===targetTab){
      await App.actions.refreshTab(targetTab);
    }
  });
}
document.querySelectorAll('[data-action]').forEach(b=>b.addEventListener('click',()=>handleDataActionClick(b)));
$('refresh').addEventListener('click',e=>busy(e.currentTarget,async()=>{await App.views.dashboard();resetPollState();}));

onLogout(()=>{
  closeNavigation();
  lastTab.core='overview';lastTab.modules='modules';
  $('workspace-switch').hidden=true;
});

Object.assign(App.actions,{
  tabLoaders,refreshTab,tabButtons,sections,finderEntries,sectionLocation,
  syncHash,selectTab,navigate,closeNavigation,openNavigation,openFinder
});
})(App);
