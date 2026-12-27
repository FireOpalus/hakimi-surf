((App)=>{
const {$,text,el,pill,dateTime,lifeFmt,table,dirtyRegistry,trackDirty,updatePageDirtyBadge,onLogout,bindFormSubmit,regionName}=App.core;
const api=(...a)=>App.core.api(...a),apiRaw=(...a)=>App.core.apiRaw(...a),busy=(...a)=>App.core.busy(...a),notice=(...a)=>App.core.notice(...a),confirmDialog=(...a)=>App.core.confirmDialog(...a);

const modulePage=new Map(
  [...$('platform-nav-group').querySelectorAll('[data-module]')]
    .map(group=>[group.dataset.module,group.querySelector('[role=tab]')?.dataset.tab])
    .filter(([,tabKey])=>Boolean(tabKey))
);
const pluginPages=new Map();
let lastKnownPlugins=[];
const weatherLocationPath='life/modules/weather/location';
const weatherSources={environment:'环境默认',coordinates:'手动经纬度',city:'城市搜索',server_ip:'服务器 IP'};
let weatherCandidate=null,weatherPlaces=[],weatherLookupVersion=0,weatherSaving=false;

function updateConnection(d){
  App.views.lastOnebotStatus={onebot:d.onebot,detail:d.onebot_detail||{}};
  text('connection-label',({online:'OneBot 在线',reconnecting:'OneBot 重连中',http_mode:'HTTP 接入'})[d.onebot]||'OneBot 未连接');
  $('connection-dot').className='status-dot '+(d.onebot==='online'?'online':d.onebot==='reconnecting'?'offline':'');
  const ws=d.onebot_detail||{};
  text('ws-heartbeat',ws.last_heartbeat_at?dateTime(ws.last_heartbeat_at):'暂无心跳');
  text('ws-source',ws.source_ip||'暂无连接');
}

function formatWeatherPlace(place){
  const coordinates=[place.latitude,place.longitude].map(n=>Number(n.toFixed(5))).join(', ');
  return place.label?place.label+'（'+coordinates+'）':coordinates;
}
function showWeatherLocation(place){
  text('weather-current',place?'当前地点 · '+formatWeatherPlace(place)+' · '+weatherSources[place.source]:'尚未设置观测地点');
  $('weather-reset').hidden=!place||place.source==='environment';
  $('weather-editor').disabled=weatherSaving;
}
function setWeatherCandidate(place,message=''){
  weatherCandidate=place;
  $('weather-save').disabled=!place;
  text('weather-preview',place?'待保存 · '+formatWeatherPlace(place):message);
}
function clearWeatherLookup(){
  weatherLookupVersion++;
  weatherPlaces=[];
  $('weather-city-select').replaceChildren();
  $('weather-results').hidden=true;
  setWeatherCandidate(null);
}
function previewCoordinates(){
  const lat=$('weather-lat'),lon=$('weather-lon');
  const valid=lat.validity.valid&&lon.validity.valid;
  setWeatherCandidate(valid?{source:'coordinates',latitude:lat.valueAsNumber,longitude:lon.valueAsNumber}:null,
    lat.value||lon.value?'纬度范围为 −90 至 90，经度范围为 −180 至 180。':'');
}
function changeWeatherMethod(){
  clearWeatherLookup();
  const checked=$('weather-methods').querySelector('input:checked');
  const method=checked?checked.value:'city';
  for(const name of ['city','coordinates','server_ip'])$('weather-mode-'+name).hidden=name!==method;
  if(method==='coordinates')previewCoordinates();
}
function resetWeatherEditor(){
  for(const id of ['weather-query','weather-lat','weather-lon'])$(id).value='';
  const cityRadio=$('weather-methods').querySelector('[value=city]');
  if(cityRadio)cityRadio.checked=true;
  changeWeatherMethod();
}
async function lookupWeather(method){
  clearWeatherLookup();
  const version=weatherLookupVersion,city=method==='city';
  const queryText=$('weather-query').value.trim();
  if(city&&queryText.length<2){setWeatherCandidate(null,'请输入至少两个字符。');return;}
  setWeatherCandidate(null,city?'正在查找城市…':'正在识别服务器地点…');
  try{
    const result=await api(weatherLocationPath+(city?'/cities':'/detect'),'POST',city?{query:queryText}:undefined);
    if(version!==weatherLookupVersion)return;
    if(!city){setWeatherCandidate(result);return;}
    weatherPlaces=result.places;
    if(!weatherPlaces.length){setWeatherCandidate(null,'没有找到该城市，可换个名称或输入经纬度。');return;}
    const select=$('weather-city-select');
    select.add(new Option('请选择地点',''));
    weatherPlaces.forEach((p,i)=>select.add(new Option(formatWeatherPlace(p),String(i))));
    $('weather-results').hidden=false;
    if(weatherPlaces.length===1){select.value='0';setWeatherCandidate(weatherPlaces[0]);}
    else{setWeatherCandidate(null,'找到 '+weatherPlaces.length+' 个地点，请按地区选择。');select.focus();}
  }catch(error){
    if(error.name!=='AbortError'&&version===weatherLookupVersion)setWeatherCandidate(null,error.message);
  }
}
async function persistWeatherPlace(reset){
  if(weatherSaving||(!reset&&!weatherCandidate))return;
  if(reset&&!(await confirmDialog('恢复环境变量中的默认地点？若未配置经纬度，需要先选择地点才能查询天气。',{danger:true,confirmLabel:'恢复默认'})))return;
  weatherSaving=true;$('weather-editor').disabled=true;
  try{
    const result=await api(weatherLocationPath,reset?'DELETE':'PUT',reset?undefined:weatherCandidate);
    resetWeatherEditor();
    applyModuleDetail(result);
    notice(reset?'已恢复环境默认地点':'地点已保存，下次查询将使用此地点');
  }catch(error){if(error.name!=='AbortError')notice(error.message,true);}
  finally{weatherSaving=false;if(App.core.token)$('weather-editor').disabled=false;}
}
$('weather-methods').addEventListener('change',changeWeatherMethod);
bindFormSubmit('weather-city-form',()=>lookupWeather('city'));
$('weather-query').addEventListener('input',clearWeatherLookup);
$('weather-city-select').addEventListener('change',e=>setWeatherCandidate(weatherPlaces[e.target.value]||null));
$('weather-detect').addEventListener('click',e=>busy(e.currentTarget,()=>lookupWeather('server_ip')));
for(const id of ['weather-lat','weather-lon'])$(id).addEventListener('input',previewCoordinates);
$('weather-save').addEventListener('click',()=>persistWeatherPlace(false));
$('weather-reset').addEventListener('click',()=>persistWeatherPlace(true));

function renderModuleActions(target,actions){
  if(!actions.length){target.replaceChildren(el('p','当前模块没有注册动作。','muted'));return;}
  const modes={active:'按动作名',shadow:'对照旧路由',legacy:'仅旧路由',off:'停用'};
  table(target,['动作','发送范围','当前状态','路由方式'],actions.map(a=>{
    const control=el('select',undefined,'table-select');
    control.setAttribute('aria-label',a.name+' 路由方式');
    for(const mode of (a.compatibility?Object.keys(modes):['active','off'])){
      const option=el('option',modes[mode]);option.value=mode;control.append(option);
    }
    control.value=a.mode;
    control.addEventListener('change',()=>busy(control,async()=>{
      try{
        const result=await api('life/actions/'+encodeURIComponent(a.name),'PUT',{mode:control.value,view:'module'});
        applyModuleDetail(result);
        notice('已保存 '+a.name+' 的路由方式');
      }catch(error){control.value=a.mode;throw error;}
    }));
    return [a.name+' · '+a.description,({owner:'仅 Owner',social:'获准群 / Owner',internal:'模块内部'})[a.audience],a.available?'可用':a.reason,control];
  }));
}
function cleanupScheduleDirty(root){
  if(!root)return;
  let removed=false;
  for(const oldForm of root.querySelectorAll('section.module-schedule form')){
    if(dirtyRegistry.delete(oldForm))removed=true;
  }
  if(removed)updatePageDirtyBadge();
}
function trackSchedulePanel(panel,d){
  const form=panel?.querySelector('form');
  if(form)trackDirty(form,moduleTitle(d)+' 调度设置');
}
function moduleSchedulePanel(d){
  const panel=el('section',undefined,'module-schedule'),spec=d.scheduling;
  if(!spec)return panel;
  const fields=Object.entries(spec.fields),timers=spec.timers;
  if(!fields.length&&!timers.length)return panel;
  panel.append(el('h3','模块调度'));
  for(const t of timers){
    const when=t.next_at?dateTime(t.next_at):'暂无可执行时段';
    const cadence=t.cadence==='hourly'?'每小时整点':(t.at||'当日可发送时段结束前 15 分钟');
    panel.append(el('p',t.label+' · '+cadence+' · 下次排程 '+when,'muted'));
  }
  if(!fields.length)return panel;
  const form=el('form'),grid=el('div',undefined,'grid'),controls=[];
  for(const [key,field] of fields){
    const label=el('label'),input=el(field.enum?'select':'input');
    input.name=key;input.setAttribute('aria-label',field.title||key);
    if(field.enum){
      for(const option of field.enum)input.add(new Option(String(option),String(option)));
      input.value=String(spec.values[key]);
    }else if(field.type==='boolean'){
      input.type='checkbox';input.checked=spec.values[key];label.append(input,document.createTextNode(' '+(field.title||key)));
    }else{
      input.type=field.type==='integer'||field.type==='number'?'number':'text';
      if(input.type==='number')input.step=field.type==='integer'?'1':'any';
      if(field.minimum!==undefined)input.min=field.minimum;
      if(field.maximum!==undefined)input.max=field.maximum;
      if(field.minLength!==undefined)input.minLength=field.minLength;
      if(field.maxLength!==undefined)input.maxLength=field.maxLength;
      if(field.pattern)input.pattern=field.pattern;
      input.required=true;input.value=spec.values[key];
    }
    if(input.type!=='checkbox')label.append(document.createTextNode(field.title||key),input);
    if(field.description)label.append(el('small',field.description,'muted'));
    grid.append(label);controls.push([key,field,input]);
  }
  const path='life/modules/'+encodeURIComponent(d.id)+'/schedule';
  const buttons=el('div',undefined,'row'),save=el('button','保存模块调度','primary'),reset=el('button','恢复模块默认值','secondary');
  save.type='submit';reset.type='button';buttons.append(save,reset);form.append(grid,buttons);panel.append(form);
  App.actions.enhanceLabels?.(panel);
  const refresh=result=>{
    dirtyRegistry.delete(form);
    updatePageDirtyBadge();
    const nextPanel=moduleSchedulePanel(result);
    panel.replaceWith(nextPanel);
    trackSchedulePanel(nextPanel,result);
  };
  bindFormSubmit(form,save,async()=>{
    const values={};
    for(const [key,field,input] of controls){
      let value=input.value;
      if(field.enum)value=field.enum[input.selectedIndex];
      else if(field.type==='boolean')value=input.checked;
      else if(input.type==='number')value=input.valueAsNumber;
      if(value!==spec.values[key])values[key]=value;
    }
    if(!Object.keys(values).length){App.core.clearDirty(form);notice('当前设置已保存');return;}
    refresh(await api(path,'PUT',values));notice('模块调度设置已保存');
  });
  reset.addEventListener('click',()=>busy(reset,async()=>{
    if(!(await confirmDialog('恢复此模块的默认调度设置？',{danger:true,confirmLabel:'恢复默认'})))return;
    refresh(await api(path,'DELETE'));notice('已恢复模块调度默认值');
  }));
  return panel;
}
const switchingModules=new Set();
const moduleSwitchVersions=new Map();
const moduleTitle=m=>m.title||(modulePage.has(m.id)&&App.actions.sections?.get(modulePage.get(m.id))?.title)||m.id;
function moduleIssue(d){
  return d.configuration_issue==='weather_location_missing'?'尚未设置观测地点':d.configuration_issue||'';
}
function syncModuleSwitches(id,enabled){
  for(const input of document.querySelectorAll('input[data-module-switch]')){
    if(input.dataset.moduleSwitch!==id)continue;
    input.checked=enabled;
    input.disabled=switchingModules.has(id);
    input.closest('label').lastElementChild.textContent=enabled?'已开启':'已关闭';
  }
}
function moduleSwitch(d){
  const label=el('label',undefined,'module-switch'),input=el('input'),track=el('span',undefined,'track');
  input.type='checkbox';input.setAttribute('role','switch');input.dataset.moduleSwitch=d.id;
  input.checked=d.enabled;input.disabled=switchingModules.has(d.id);
  input.setAttribute('aria-label',moduleTitle(d)+'模块开关');track.setAttribute('aria-hidden','true');
  label.append(input,track,el('span',d.enabled?'已开启':'已关闭'));
  input.addEventListener('change',async()=>{
    const wanted=input.checked;
    if(switchingModules.has(d.id))return;
    if(!wanted){
      const ok=await confirmDialog(
        '确认关闭模块「'+moduleTitle(d)+'」？关闭聊天平台模块将取消排队中的回复与主动投递。',
        {danger:true,confirmLabel:'确认关闭'}
      );
      if(!ok){
        input.checked=true;
        syncModuleSwitches(d.id,true);
        return;
      }
      if(switchingModules.has(d.id))return;
    }
    switchingModules.add(d.id);
    syncModuleSwitches(d.id,wanted);
    let confirmed=!wanted;
    try{
      const result=await api('life/modules/'+encodeURIComponent(d.id)+'/enabled','PUT',{enabled:wanted});
      confirmed=result.enabled;
      applyModuleDetail(result);
      notice(moduleTitle(d)+(confirmed?'已开启':'已关闭'));
    }catch(error){
      if(error.name!=='AbortError'){
        notice(error.message,true);
        if(App.core.token){
          try{const current=await api('life/modules/'+encodeURIComponent(d.id));confirmed=current.enabled;applyModuleDetail(current);}catch{}
        }
      }
    }finally{
      // A slower detail GET may still carry the state before this PUT.
      moduleSwitchVersions.set(d.id,(moduleSwitchVersions.get(d.id)||0)+1);
      if(d.id==='hands'&&App.core.token)App.views.setHandsEnabled?.(confirmed);
      switchingModules.delete(d.id);syncModuleSwitches(d.id,confirmed);
    }
  });
  return label;
}
function renderModuleTools(container,d){
  cleanupScheduleDirty(container);
  container.dataset.moduleTools=d.id;
  const actions=el('div',undefined,'table'),summary=el('p',undefined,'muted');
  const weather=d.id==='weather';
  const read=el('button',weather?'查询当前天气':'读取传感器摘要','secondary');read.type='button';
  summary.setAttribute('aria-live','polite');
  read.addEventListener('click',()=>busy(read,async()=>{
    summary.textContent='';
    const result=await api('life/modules/'+encodeURIComponent(d.id)+(weather?'/current':'/sensor'));
    summary.textContent=weather?result.summary+' · '+result.source:result.summary||'暂无传感器摘要';
  }));
  read.disabled=!d.enabled||!!d.configuration_issue||(weather&&!d.actions.some(a=>a.name==='weather.read'&&a.available));
  const state=el('p',regionName(d.region)+' · '+(!d.enabled?'模块已关闭':moduleIssue(d)||(weather?'按需查询':d.proactive_paused?'主动动作已暂停':'允许调度主动动作')),'muted');
  const schedulePanel=moduleSchedulePanel(d);
  container.replaceChildren(state,schedulePanel,actions,read,summary);
  trackSchedulePanel(schedulePanel,d);
  renderModuleActions(actions,d.actions);
}
async function loadModule(id,{handleOffline=true}={}){
  const version=moduleSwitchVersions.get(id);
  const pageKey=modulePage.get(id);
  const tools=pageKey?$(pageKey+'-actions'):null;
  if(tools){
    cleanupScheduleDirty(tools);
    tools.replaceChildren();
  }
  const mcControls=App.views.mcControls||[];
  if(id==='qq_social'){
    text('connection-label','等待连接状态');$('connection-dot').className='status-dot';
    text('ws-source','—');text('ws-heartbeat','—');
  }else if(id==='bilibili_surf'){
    text('bili-module-backend','—');text('bili-module-autonomous','—');
  }else if(id==='minecraft'){
    $('mc-status-pills').replaceChildren();$('mc-overview').replaceChildren();text('life-mc-status','');
    $('mc-guard-pills').replaceChildren();$('mc-brain-stats').replaceChildren();$('mc-telemetry-details').replaceChildren();
    text('mc-plan-summary','');$('mc-build-ideas').replaceChildren();$('mc-waypoints-list').replaceChildren();$('mc-action-log').replaceChildren();
    mcControls.forEach(control=>$(control).disabled=true);
  }
  try{
    const d=await api('life/modules/'+encodeURIComponent(id));
    if(version===moduleSwitchVersions.get(id))applyModuleDetail(d);
    return d;
  }catch(err){
    if(version!==moduleSwitchVersions.get(id))return null;
    if(handleOffline&&err?.name!=='AbortError'&&App.core.token&&isModuleOfflineError(err)){
      if(pageKey&&App.core.tab===pageKey){
        const slot=$('module-heading-switch');
        slot.replaceChildren();slot.hidden=true;
      }
      if(tools){
        const label=moduleTitle({id});
        renderModuleOfflineHint(tools,'远程模块「'+label+'」当前未在线或未注册，暂无法读取动作与调度配置；可前往远程插件总线检查连接状态。');
      }
      return null;
    }
    throw err;
  }
}
function applyModuleDetail(d){
  const id=d.id,key=modulePage.get(id);
  const mcControls=App.views.mcControls||[];
  if(key){
    if(key===App.core.tab){
      const slot=$('module-heading-switch');
      if(slot.querySelector('input')?.dataset.moduleSwitch!==id)slot.replaceChildren(moduleSwitch(d));
      slot.hidden=false;
    }
    renderModuleTools($(key+'-actions'),d);
  }else{
    for(const target of document.querySelectorAll('[data-module-tools]')){
      if(target.dataset.moduleTools===id)renderModuleTools(target,d);
    }
  }
  syncModuleSwitches(id,d.enabled);
  if(id==='qq_social')updateConnection(d.status);
  if(id==='weather')showWeatherLocation(d.status.location);
  if(id==='bilibili_surf'){
    text('bili-module-backend',d.status.cn_delegate?'境内专线':d.status.backend==='remote_node'?'境内代理模式':'境外本机');
    text('bili-module-autonomous',d.status.autonomous?'已开启':'已关闭');
  }
  if(id==='minecraft'){
    App.views.renderMinecraft?.(d.status);
    for(const control of mcControls)$(control).disabled=!d.enabled;
  }
  if(id==='bilibili_surf'){
    const patrolBtn=$('bili').querySelector('[data-action="patrol"]');
    if(patrolBtn)patrolBtn.disabled=!d.enabled;
  }
}
function catalogCard(m,{page,indicator,meta,note,actionTab,actionLabel}){
  const title=moduleTitle(m),card=el('article',undefined,'module-card');
  const heading=el('div',undefined,'module-name-row'),glyph=el('span',undefined,'module-icon');
  const icon=$('catalog-icon-'+m.id)?.content.firstElementChild||$('nav-'+(page||'modules'))?.querySelector('svg')||$('nav-modules')?.querySelector('svg');
  if(icon)glyph.append(icon.cloneNode(true));
  heading.append(el('h3',title),indicator);
  const foot=el('div',undefined,'module-foot');
  foot.append(el('small',meta));
  card.append(glyph,heading);
  if(m.description)card.append(el('p',m.description));
  if(note)card.append(el('p',note,'module-state-note'));
  if(page){
    const open=el('button','打开模块 →','module-open');open.type='button';
    open.setAttribute('aria-label','打开'+title);open.dataset.openTab=page;foot.append(open);
  }else if(actionTab){
    const open=el('button',actionLabel||'前往插件总线 →','module-open');open.type='button';
    open.setAttribute('aria-label',actionLabel||('查看'+title+'连接状态'));open.dataset.openTab=actionTab;foot.append(open);
  }else{
    foot.append(el('span','后台常驻 · 无独立页面','module-open-none'));
  }
  card.append(foot);
  return card;
}
function moduleCard(m){
  const sections=App.actions.sections;
  const page=sections?.get(m.panel)?.module===m.id?m.panel:modulePage.get(m.id);
  const card=catalogCard(m,{page,indicator:moduleSwitch(m),
    meta:regionName(m.region)+' · '+m.action_count+' 项动作',note:moduleIssue(m)});
  card.dataset.moduleId=m.id;
  return card;
}
function offlinePluginCard(p){
  const id=String(p.plugin_id||'');
  const disabled=p.enabled===false;
  const page=modulePage.get(id)||null;
  const lastSeen=p.last_seen_at?('上次在线：'+dateTime(p.last_seen_at)):'尚未建立过连接';
  const desc=disabled?'该远程插件凭据已在插件总线中停用。':'远程插件当前离线，重连后将自动恢复动作与管理页。';
  const card=catalogCard(
    {id,title:p.display_name||id,description:desc},
    {
      page,
      actionTab:page?null:'plugin-bus',
      actionLabel:'前往插件总线 →',
      indicator:pill(disabled?'凭据已停用':'远程插件离线','muted'),
      meta:regionName(p.node_region||'KR')+' · '+(disabled?'已停用':'离线'),
      note:lastSeen
    }
  );
  card.classList.add('module-card-offline');
  card.dataset.moduleId=id;
  card.dataset.pluginOffline='1';
  return card;
}
function renderPrivacyTable(target,rows,path,{emptyText,savedMessage='会话隐私等级已保存',onUpdated}={}){
  if(!App.core.token)return;
  const list=Array.isArray(rows)?rows:[];
  table(target,['会话','账号','群组或用户','隐私等级'],list.map(row=>{
    const select=el('select',undefined,'table-select');
    select.setAttribute('aria-label',row.target_id+' 隐私等级');
    for(const [value,label] of [['default','默认（高隐私）'],['high','高隐私'],['low','低隐私']]){
      const option=el('option',label);option.value=value;select.append(option);
    }
    select.value=row.override_privacy;
    select.addEventListener('change',()=>busy(select,async()=>{
      try{
        const next=await api(path,'PUT',{key:row.key,privacy:select.value});
        if(onUpdated)onUpdated(next);
        else renderPrivacyTable(target,next,path,{emptyText,savedMessage,onUpdated});
        notice(savedMessage);
      }catch(error){select.value=row.override_privacy;throw error;}
    }));
    return [row.kind==='group'?'群聊':'私聊',row.platform+' / '+row.bot_id,row.target_id,select];
  }),emptyText);
}
const pluginShortcuts={
  song_finder:{
    title:'关联业务入口',
    desc:'在「猫猫歌单」页可直接使用独立找歌、待学原曲收件箱与 Colab 学歌。',
    label:'前往猫猫歌单 →',
    tab:'songs'
  },
  web_tools:{
    title:'关联业务入口',
    desc:'在「回复与联网」页可配置模型联网搜索开关、每日/每月额度与 DeepSeek 备用检索。',
    label:'前往回复与联网 →',
    tab:'reply-settings'
  },
  doc_render:{
    title:'关联业务入口',
    desc:'在「回复与联网」页可配置纯文本 / 报错日志文件阅读与群聊代码表格卡片模式。',
    label:'前往回复与联网 →',
    tab:'reply-settings'
  }
};
function registerPluginPage(m){
  if(modulePage.has(m.id))return;
  const sections=App.actions.sections;
  const tabButtons=App.actions.tabButtons;
  const finderEntries=App.actions.finderEntries;
  const tabLoaders=App.actions.tabLoaders;
  const key='plugin-'+m.id, group=el('div'), panel=el('section',undefined,'tab');
  group.dataset.module=m.id;
  const navBtn=$('nav-modules').cloneNode(true);
  navBtn.id='nav-'+key;navBtn.dataset.tab=key;navBtn.dataset.description=m.description||'';
  navBtn.setAttribute('aria-controls',key);navBtn.setAttribute('aria-selected','false');navBtn.tabIndex=-1;
  const tplIcon=$('catalog-icon-'+m.id)?.content.firstElementChild;
  if(tplIcon)navBtn.querySelector('svg')?.replaceWith(tplIcon.cloneNode(true));
  navBtn.querySelector('span').textContent=m.title||m.id;
  navBtn.addEventListener('click',()=>App.actions.navigate(key));
  group.append(navBtn);$('platform-nav-group').append(group);
  panel.id=key;panel.hidden=true;panel.setAttribute('role','tabpanel');panel.setAttribute('aria-labelledby',navBtn.id);
  const tools=el('div',undefined,'card');tools.id=key+'-actions';panel.append(tools);
  const protocols=m.chat_platforms||[],privacy=el('div',undefined,'table');
  if(protocols.length){
    const card=el('section',undefined,'card');card.append(el('h2','会话隐私'),privacy);panel.append(card);
  }
  const shortcut=pluginShortcuts[m.id];
  if(shortcut){
    const linkCard=el('section',undefined,'card');
    const linkBtn=el('button',shortcut.label,'secondary');
    linkBtn.type='button';linkBtn.dataset.openTab=shortcut.tab;
    linkCard.append(el('h2',shortcut.title),el('p',shortcut.desc,'muted'),el('div',linkBtn,'row'));
    panel.append(linkCard);
  }
  $('modules').after(panel);
  const section={button:navBtn,workspace:'modules',module:m.id,title:m.title||m.id,group:'平台模块'};
  sections.set(key,section);tabButtons.push(navBtn);modulePage.set(m.id,key);
  finderEntries.push({key,label:section.title,context:App.actions.sectionLocation(section)});
  const path='life/modules/'+encodeURIComponent(m.id)+'/privacy';
  const draw=rows=>renderPrivacyTable(privacy,rows,path);
  const readers=[()=>loadModule(m.id)];
  if(protocols.length)readers.push(()=>api(path).then(draw).catch(err=>{
    if(err?.name==='AbortError'||!App.core.token)throw err;
    if(isModuleOfflineError(err)){
      renderModuleOfflineHint(privacy,'远程插件离线期间无法读取会话隐私列表，可前往远程插件总线检查连接状态。');
      return;
    }
    throw err;
  }));
  if(m.owner_delivery){
    const card=el('section',undefined,'card'),state=el('p',undefined,'muted'),row=el('div',undefined,'row');
    state.setAttribute('aria-live','polite');
    const route='life/modules/'+encodeURIComponent(m.id)+'/owner-delivery';
    const read=async()=>{
      try{
        const d=await api(route);
        state.textContent=(d.connected?'在线':'等待连接')+' · '+(d.delivery_enabled?'允许投递':'已停用投递')+
          (d.next_digest_at?' · 下次日报 '+lifeFmt(d.next_digest_at,d.timezone):'');
      }catch(err){
        if(err?.name==='AbortError'||!App.core.token)throw err;
        if(isModuleOfflineError(err)){state.textContent='远程插件离线，暂无法读取 Owner 投递状态。';return;}
        throw err;
      }
    };
    readers.push(read);
    for(const [action,label] of [['test','发送测试私信（0 Token）'],['digest','立即生成并发送今日汇报']]){
      const actBtn=el('button',label,'secondary');actBtn.type='button';
      actBtn.addEventListener('click',()=>busy(actBtn,async()=>{
        const result=await api(route+'/'+action,'POST');
        const stages=App.views.deliveryStages||{},statuses=App.views.dmStatus||{};
        notice(stages[result.receipt?.stage]||statuses[result.delivery]||statuses[result.status]||'已处理');
        await read();
      }));row.append(actBtn);
    }
    card.append(el('h2','Owner 投递'),state,row);panel.append(card);
  }
  App.actions.enhanceLabels?.(panel);
  App.actions.foldLongHelp?.(panel);
  tabLoaders[key]=()=>Promise.all(readers.map(read=>read()));
  pluginPages.set(m.id,()=>{
    cleanupScheduleDirty(panel);
    delete tabLoaders[key];sections.delete(key);modulePage.delete(m.id);
    const btnIndex=tabButtons.indexOf(navBtn);if(btnIndex>=0)tabButtons.splice(btnIndex,1);
    const index=finderEntries.findIndex(entry=>entry.key===key);if(index>=0)finderEntries.splice(index,1);
    group.remove();panel.remove();pluginPages.delete(m.id);
  });
}
function isModuleOfflineError(err){
  const msg=String(err?.message||'');
  return msg.includes('模块当前未注册')||msg.includes('module_not_registered')||msg.includes('chat_module_not_found')||msg==='HTTP 404';
}
function renderModuleOfflineHint(container,message){
  const box=el('div',undefined,'stack-xs');
  const btn=el('button','前往远程插件总线 →','secondary');
  btn.type='button';
  btn.dataset.openTab='plugin-bus';
  box.append(el('p',message,'muted'),el('div',btn,'row'));
  container.replaceChildren(box);
}
function renderTelegramPrivacy(rows){
  if(!App.core.token)return;
  const list=Array.isArray(rows)?rows:[];
  text('tg-privacy-note',list.length
    ?'高隐私使用付费安全审核，低隐私可使用已配置的免费审核；所有会话的主模型通道跟随全局。'
    :'Telegram 插件在线，暂无已记录的 Telegram 会话（产生对话后可在此调整单会话隐私等级）。');
  renderPrivacyTable('tg-privacy-table',list,'life/modules/telegram/privacy',{
    emptyText:'暂无已记录的 Telegram 会话。',
    savedMessage:'Telegram 会话隐私等级已保存',
    onUpdated:renderTelegramPrivacy
  });
}
async function loadTelegramModule(){
  try{
    await loadModule('telegram',{handleOffline:false});
  }catch(err){
    if(err?.name==='AbortError'||!App.core.token)throw err;
    if(isModuleOfflineError(err)){
      const slot=$('module-heading-switch');
      if(App.core.tab==='telegram'){slot.replaceChildren();slot.hidden=true;}
      renderModuleOfflineHint($('telegram-actions'),'Telegram 远程插件当前未在线，暂无法读取模块动作；上方热配置仍可编辑并保存，插件重连后自动下发。');
      return;
    }
    throw err;
  }
}
async function loadTelegramPrivacy(){
  try{
    const rows=await api('life/modules/telegram/privacy');
    if(!App.core.token)return;
    renderTelegramPrivacy(rows);
  }catch(err){
    if(err?.name==='AbortError'||!App.core.token)throw err;
    if(isModuleOfflineError(err)){
      text('tg-privacy-note','Telegram 远程插件当前未在线，连线后可在此管理各会话隐私等级。');
      renderModuleOfflineHint($('tg-privacy-table'),'插件离线期间无法读取会话隐私列表，可前往远程插件总线检查连接状态。');
      return;
    }
    throw err;
  }
}
async function telegramTab(){
  await Promise.all([
    App.views.telegramSocialConfig ? App.views.telegramSocialConfig() : Promise.resolve(),
    App.views.groups ? App.views.groups() : Promise.resolve(),
    loadTelegramModule(),
    loadTelegramPrivacy()
  ]);
}
const systemStateMeta={
  error:{label:'异常',variant:'err',rank:0},
  unconfigured:{label:'未配置',variant:'warn',rank:1},
  starting:{label:'启动中',variant:'warn',rank:1},
  disabled:{label:'已关闭',variant:'muted',rank:1},
  ready:{label:'运行中',variant:'ok',rank:2}
};
function systemStateInfo(state){
  const key=String(state||'ready').toLowerCase();
  return {key,...(systemStateMeta[key]||{label:key||'常驻',variant:'muted',rank:1})};
}
function systemCard(m){
  const status=m.status||{};
  const st=systemStateInfo(status.state);
  const page=m.panel&&App.actions.sections?.has(m.panel)?m.panel:null;
  const note=[status.last_error,status.last_success&&'上次同步 '+dateTime(status.last_success)].filter(Boolean).join(' · ');
  const card=catalogCard(m,{page,indicator:pill(st.label,st.variant),meta:status.detail,note});
  card.dataset.systemModule=m.id;
  card.dataset.systemState=st.key;
  return card;
}
async function systemDirectory(){
  const catalog=$('system-catalog');
  try{
    const list=await api('system-modules');
    if(!App.core.token)return;
    App.views.cachedSystemModules=list;
    const sorted=[...list].sort((a,b)=>systemStateInfo(a?.status?.state).rank-systemStateInfo(b?.status?.state).rank);
    catalog.replaceChildren(...sorted.map(systemCard));
  }catch(error){
    if(error.name==='AbortError')throw error;
    catalog.replaceChildren(el('p','系统状态暂时无法读取，请刷新目录。','empty-state'));
  }
}
async function fetchModuleDirectoryList(background,signal){
  if(background&&typeof App.core.apiRaw==='function'){
    const r=await apiRaw('life/modules','GET',undefined,{signal});
    const value=await r.json();
    if(signal.aborted)throw new DOMException('请求已取消','AbortError');
    return value;
  }
  return api('life/modules');
}
async function fetchRemotePluginsSnapshot(background){
  if(background)return null;
  try{
    const res=await api('plugins');
    return Array.isArray(res?.plugins)?res.plugins:null;
  }catch(err){
    if(err?.name==='AbortError')throw err;
    return null;
  }
}
async function moduleDirectory({background=false}={}){
  const container=$('module-catalog');
  const reqSignal=background?App.core.sessionRequests.signal:App.core.tabRequests.signal;
  try{
    const [list,remotePlugins]=await Promise.all([
      fetchModuleDirectoryList(background,reqSignal),
      fetchRemotePluginsSnapshot(background)
    ]);
    if(!App.core.token||reqSignal.aborted)return;
    if(Array.isArray(remotePlugins))lastKnownPlugins=remotePlugins;
    const registered=new Set(list.map(m=>m.id));
    const currentTab=App.core.tab;
    let evictedPlugin=null;
    for(const [id,remove] of [...pluginPages.entries()]){
      if(!registered.has(id)){
        if(currentTab==='plugin-'+id)evictedPlugin=id;
        remove();
      }
    }
    list.forEach(registerPluginPage);
    const offlinePlugins=lastKnownPlugins.filter(p=>p&&p.plugin_id&&!registered.has(p.plugin_id)&&!p.online);
    const offlineIds=new Set(offlinePlugins.map(p=>p.plugin_id));
    for(const group of $('modules-nav').querySelectorAll('[data-module]')){
      const mid=group.dataset.module;
      group.hidden=mid!=='telegram'&&!registered.has(mid)&&!offlineIds.has(mid);
    }
    const cards=[...list.map(moduleCard),...offlinePlugins.map(offlinePluginCard)];
    container.replaceChildren(...cards);
    if(!cards.length)container.append(el('p','当前没有已安装的模块。','empty-state'));
    if(evictedPlugin&&App.core.token){
      notice('远程插件「'+evictedPlugin+'」已离线，已切换回模块目录');
      if(App.actions.sections?.has('modules')&&typeof App.actions.navigate==='function'){
        App.actions.navigate('modules',{replaceHash:true});
      }else if(typeof App.actions.selectTab==='function'){
        App.actions.selectTab('modules');
      }
    }
  }catch(error){
    if(error.name==='AbortError')throw error;
    if(!App.core.token||reqSignal.aborted||(background&&App.core.tab!=='modules'))return;
    container.replaceChildren(el('p','模块目录暂时无法读取，请点击刷新目录重试。','empty-state'));
  }
}

onLogout(()=>{
  moduleSwitchVersions.clear();
  for(const remove of pluginPages.values())remove();
  lastKnownPlugins=[];
  App.views.lastOnebotStatus=null;
  text('connection-label','等待连接状态');
  $('connection-dot').className='status-dot';
  text('ws-heartbeat','—');text('ws-source','—');
  for(const id of ['qq-actions','telegram-actions','bili-actions','minecraft-actions','weather-actions','hands-actions'])cleanupScheduleDirty($(id));
  for(const id of ['module-catalog','system-catalog','qq-actions','telegram-actions','tg-privacy-table','bili-actions','minecraft-actions','weather-actions','hands-actions','module-heading-switch'])$(id).replaceChildren();
  text('tg-privacy-note','');
  $('module-heading-switch').hidden=true;
  resetWeatherEditor();
  $('weather-editor').disabled=true;
  $('weather-reset').hidden=true;
  text('weather-current','正在读取地点…');
  for(const group of $('modules-nav').querySelectorAll('[data-module]'))group.hidden=false;
  for(const id of ['bili-module-backend','bili-module-autonomous'])text(id,'—');
});

Object.assign(App.views,{
  updateConnection,telegramTab,systemDirectory,moduleDirectory,renderTelegramPrivacy,
  systemCard,offlinePluginCard,renderPrivacyTable,renderModuleOfflineHint
});
Object.assign(App.actions,{
  modulePage,pluginPages,loadModule,applyModuleDetail,registerPluginPage,
  renderModuleActions,cleanupScheduleDirty,resetWeatherEditor,showWeatherLocation,moduleSwitch
});
})(App);
