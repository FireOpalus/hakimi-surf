((App)=>{
const {$,text,el,pill,selectOption,dateTime,table,trackDirty,markDirty,clearDirty,registerDiscardHandler,onLogout,bindFormSubmit,loadJsonFileInto,parseBotThreshold}=App.core;
const isFormDirty=formId=>Boolean(App.core.isFormDirty&&App.core.isFormDirty(formId));
const routingErrorLabels={
  sandbox_busy:'已有沙盒测试正在运行，请等待完成后再试',
  sandbox_requires_onebot:'沙盒模拟测试需要启用 OneBot 渠道',
  credential_in_input:'测试文本中包含敏感凭据，已拒绝执行',
  invalid_model_settings:'模型或思考强度参数无效，请检查后重试',
  doodle_preview_rate_limited:'涂鸦预览请求过于频繁，请稍后再试',
  doc_render_remote_unavailable:'远程 doc_render 插件离线，暂无法渲染涂鸦预览',
  doodle_spec_invalid:'涂鸦参数无效，请检查后重试'
};
const api=async(...a)=>{
  try{return await App.core.api(...a);}
  catch(err){
    if(err&&err.name!=='AbortError'){
      const mapped=routingErrorLabels[String(err.message||'').trim()];
      if(mapped)throw Error(mapped);
    }
    throw err;
  }
};
const busy=(...a)=>App.core.busy(...a),notice=(...a)=>App.core.notice(...a),confirmDialog=(...a)=>App.core.confirmDialog(...a),confirmDiscardTabChanges=(...a)=>App.core.confirmDiscardTabChanges(...a);

function providerBadge(key){
  if(key==='vertex'||key==='vertex_paid')return pill('Vertex AI','vertex');
  if(key==='gemini_free'||key==='free')return pill('Free Tier','free');
  return pill('Gemini API','paid');
}
function decisionTierBadge(tier){
  if(tier==='free'||tier==='gemini_free')return pill('Free Tier','free');
  if(tier==='paid_fallback'||tier==='fallback')return pill('Paid 兜底','warn');
  if(tier==='paid'||tier==='gemini_paid')return pill('Paid Tier','paid');
  return pill(tier||'—','muted');
}
function privacyBadge(level){
  if(level==='high')return pill('high · 高隐私','paid');
  if(level==='low')return pill('low · 低隐私','free');
  return pill(level||'—','muted');
}
let providerReadGen=0;
const fillProviderPolicy=App.core.createConfigLoader('prov-policy-form',['prov-save-policy','prov-reset-policy'],c=>{
  $('prov-decision-tokens').value=c.decision_context_tokens??2500;
  $('prov-free-fallback').checked=c.free_tier_fallback_to_paid!==false;
  $('prov-vertex-enabled').checked=Boolean(c.vertex_enabled);
  $('prov-vertex-auth-mode').value=c.vertex_auth_mode||'api_key';
  $('prov-vertex-project').value=c.vertex_project||'';
  $('prov-vertex-location').value=c.vertex_location||'global';
  $('prov-vertex-protocol').value=c.vertex_protocol||'auto';
  $('prov-vertex-fallback').checked=c.vertex_fallback_to_gemini!==false;
});
function renderProviderPolicy(d,force=false){
  fillProviderPolicy(d.config,force);
  text('prov-policy-source','当前策略来源：'+(d.source==='admin'||d.source==='sqlite'?'后台 SQLite（重启保留）':'.env 初始值')+' · Vertex '+(d.config.vertex_enabled?'开启':'关闭'));
}
function renderProviders(d,opts={}){
  if(!d||!d.config)return;
  providerReadGen++;
  App.views.cachedProvidersOverview=d;
  const creds=d.credentials||{};
  $('prov-cred-pills').replaceChildren(
    creds.gemini_paid_configured?pill('Paid Gemini · 已配置 (.env)','paid'):pill('Paid Gemini · 未配置','err'),
    creds.gemini_free_configured?pill('Free Tier Gemini · 已配置 ('+(creds.gemini_free_source||'ok')+')','free'):pill('Free Tier Gemini · 未配置','muted'),
    creds.vertex_api_key_configured?pill('Vertex AI API Key · 已配置 ('+(creds.vertex_api_key_source||'ok')+')','vertex'):pill('Vertex AI API Key · 未配置','muted'),
    creds.gcp_service_account_configured?pill('GCP SA JSON · 已配置 ('+(creds.gcp_service_account_email||'已加密')+(creds.gcp_service_account_project?' · '+creds.gcp_service_account_project:'')+')','ok'):pill('GCP Service Account JSON · 未配置','muted')
  );
  text('prov-cred-status','凭据来源汇总：Free Key '+(creds.gemini_free_source||'none')+' · Vertex Key '+(creds.vertex_api_key_source||'none')+(creds.gcp_service_account_configured?' · SA 邮箱 '+(creds.gcp_service_account_email||'已隐藏')+'（项目 '+(creds.gcp_service_account_project||'未指定')+'）':' · 尚未上传 Service Account JSON'));
  renderProviderPolicy(d,opts.force);
  if(!$('prov-save-creds').hasAttribute('aria-busy'))$('prov-save-creds').disabled=false;
}
function renderQqPrivacy(data){
  if(!App.core.token)return;
  $('prov-default-group-privacy').value=data.defaults.default_group_privacy;
  $('prov-default-private-privacy').value=data.defaults.default_private_privacy;
  $('qq-privacy-default-save').disabled=$('prov-add-session-policy').disabled=false;
  clearDirty('qq-privacy-defaults');
  table('prov-sessions-table',['会话','群号或用户 ID','当前等级','隐私设置'],data.sessions.map(item=>{
    const choice=el('select',undefined,'table-select');
    choice.setAttribute('aria-label',(item.key||item.target_id)+' 隐私等级');
    for(const [value,label] of [['default','跟随默认'],['high','高隐私'],['low','低隐私']]){
      const opt=el('option',label);opt.value=value;choice.append(opt);
    }
    choice.value=item.override_privacy;
    choice.addEventListener('change',()=>busy(choice,async()=>{
      try{
        renderQqPrivacy(await api('qq/privacy','POST',{kind:item.kind,platform:item.platform,target_id:item.target_id,privacy:choice.value}));
        notice('会话隐私等级已保存');
      }catch(error){choice.value=item.override_privacy;throw error;}
    }));
    return [item.is_owner?'Owner 私聊':item.kind==='group'?'群聊':'私聊',item.key,privacyBadge(item.effective_privacy),choice];
  }));
}
async function qqPrivacy(){renderQqPrivacy(await api('qq/privacy'));}
bindFormSubmit('qq-privacy-defaults','qq-privacy-default-save',async()=>{
  renderQqPrivacy(await api('qq/privacy','PUT',{
    default_group_privacy:$('prov-default-group-privacy').value,
    default_private_privacy:$('prov-default-private-privacy').value
  }));
  notice('QQ 默认隐私等级已保存');
});
async function providers(opts={}){
  const gen=++providerReadGen;
  const d=await api('global/providers');
  if(!App.core.token||gen!==providerReadGen)return;
  renderProviders(d,opts);
}
// 交错写入时，较晚返回的整页快照可能漏掉另一笔提交。先展示本次确认的部分，再核对整页。
async function writeProviders(path,method,payload,saved){
  const started=providerReadGen;
  const d=await api(path,method,payload);
  saved();
  if(started===providerReadGen)return renderProviders(d);
  const current=App.views.cachedProvidersOverview||d;
  renderProviders(method==='POST'?{...current,credentials:d.credentials}:{...d,credentials:current.credentials});
  try{await providers();}
  catch(err){
    if(err?.name==='AbortError'||!App.core.token)throw err;
    const action=method==='POST'?'凭据已更新':method==='DELETE'?'路由策略已恢复默认':'路由策略已保存';
    throw Error(action+'，刷新完整状态失败。请稍后刷新核对。');
  }
}
$('refresh-providers').addEventListener('click',e=>busy(e.target,async()=>{
  if(!(await confirmDiscardTabChanges('api-routing','刷新路由与凭据')))return;
  await providers();
}));
$('prov-sa-file').addEventListener('change',e=>busy($('prov-save-creds'),()=>loadJsonFileInto(e.target,$('prov-sa-json'))));
function syncCredentialClearState(){
  const clearing=['prov-clear-free','prov-clear-vertex','prov-clear-sa'].some(id=>$(id).checked);
  $('prov-save-creds').className=clearing?'danger':'primary';
  $('prov-save-creds').textContent=clearing?'保存并清除所选凭据':'加密保存凭据';
}
for(const id of ['prov-clear-free','prov-clear-vertex','prov-clear-sa'])$(id).addEventListener('change',syncCredentialClearState);
bindFormSubmit('prov-cred-form','prov-save-creds',async()=>{
  const payload={
    gemini_free_api_key:$('prov-free-key').value.trim(),
    vertex_api_key:$('prov-vertex-key').value.trim(),
    gcp_service_account_json:$('prov-sa-json').value.trim(),
    clear_gemini_free_api_key:$('prov-clear-free').checked,
    clear_vertex_api_key:$('prov-clear-vertex').checked,
    clear_gcp_service_account_json:$('prov-clear-sa').checked,
    clear:false
  };
  if(!payload.gemini_free_api_key&&!payload.vertex_api_key&&!payload.gcp_service_account_json&&!payload.clear_gemini_free_api_key&&!payload.clear_vertex_api_key&&!payload.clear_gcp_service_account_json){
    throw Error('请先输入需要更新的凭据，或勾选要清除的项目');
  }
  const clearing=[
    payload.clear_gemini_free_api_key&&'Free Tier Gemini Key',
    payload.clear_vertex_api_key&&'Vertex AI API Key',
    payload.clear_gcp_service_account_json&&'GCP Service Account JSON'
  ].filter(Boolean);
  if(clearing.length&&!(await confirmDialog('将永久清除后台保存的：'+clearing.join('、')+'。相关通道会立即回退或停用。',{title:'清除已保存的凭据？',danger:true,confirmLabel:'确认清除并保存'})))return;
  if(payload.gcp_service_account_json){
    try{const parsed=JSON.parse(payload.gcp_service_account_json);if(!parsed||typeof parsed!=='object'||Array.isArray(parsed))throw 0;}catch{throw Error('Service Account JSON 格式无效，请检查内容');}
  }
  const saved=App.core.captureFormSave('prov-cred-form',{writeOnly:true});
  await writeProviders('global/providers/credentials','POST',payload,()=>{saved();syncCredentialClearState();});
  notice('API 凭据与服务账号已加密更新'+(isFormDirty('prov-cred-form')?'，新修改尚未保存':''));
});
const savePolicy=$('prov-save-policy'),resetPolicy=$('prov-reset-policy');
bindFormSubmit('prov-policy-form',[savePolicy,resetPolicy],async()=>{
  const tokens=Number($('prov-decision-tokens').value);
  if(!Number.isInteger(tokens)||tokens<600||tokens>4200)throw Error('Decisions 上下文 Token 上限须为 600～4200 的整数');
  const payload={
    decision_context_tokens:tokens,
    free_tier_fallback_to_paid:$('prov-free-fallback').checked,
    vertex_enabled:$('prov-vertex-enabled').checked,
    vertex_auth_mode:$('prov-vertex-auth-mode').value,
    vertex_project:$('prov-vertex-project').value.trim(),
    vertex_location:$('prov-vertex-location').value.trim()||'global',
    vertex_protocol:$('prov-vertex-protocol').value,
    vertex_fallback_to_gemini:$('prov-vertex-fallback').checked
  };
  const saved=App.core.captureFormSave('prov-policy-form');
  await writeProviders('global/providers','PUT',payload,saved);
  notice('全局模型通道已保存并立即生效');
});
resetPolicy.addEventListener('click',()=>busy([resetPolicy,savePolicy],async()=>{
  if(!(await confirmDialog('恢复 .env 中的全局模型通道设置？',{danger:true,confirmLabel:'恢复默认'})))return;
  await writeProviders('global/providers','DELETE',undefined,App.core.captureFormReset('prov-policy-form'));
  notice('已恢复 .env 默认路由策略');
}));
bindFormSubmit('prov-custom-session-form','prov-add-session-policy',async()=>{
  const kind=$('prov-custom-kind').value,id=$('prov-custom-id').value.trim();
  const official=id.startsWith('qq:'),target=official?id.slice(3):id;
  if(official?!/^[A-Za-z0-9_-]{1,128}$/.test(target):!/^[1-9][0-9]{0,19}$/.test(target)){
    throw Error('请填写 QQ 号码，官方机器人的会话写作 qq:OpenID');
  }
  renderQqPrivacy(await api('qq/privacy','POST',{kind,platform:official?'qq':'onebot',target_id:target,privacy:$('prov-custom-privacy').value}));
  $('prov-custom-id').value='';
  notice('会话隐私等级已保存');
});

const thinkingLevels={auto:'auto · 自动分档',low:'low · 轻量',medium:'medium · 均衡',high:'high · 深入',xhigh:'xhigh · 最高'};
let thinkingReady=false,thinkingDirty=false,scenePolicy=null;
const sceneEdits=new Map();
function thinkingChanged(){thinkingDirty=true;text('thinking-edit-state','有待保存的修改');markDirty('thinking-policy');}
function displayModelSettings(d){
  if(!App.core.token)return;
  scenePolicy=d;sceneEdits.clear();
  const model=$('primary-model');
  model.replaceChildren(...Object.entries(d.models).map(([value,label])=>selectOption(value,label)));
  model.value=d.primary_model;
  renderSceneGroups();
  text('thinking-source',d.source==='sqlite'?'已保存至 SQLite':'使用默认设置');
  text('thinking-edit-state','');thinkingReady=true;thinkingDirty=false;
  clearDirty('thinking-policy');
  for(const id of ['primary-model','thinking-all','apply-thinking-all','save-thinking','reset-thinking'])$(id).disabled=false;
}
function renderSceneGroups(){
  const mapping=scenePolicy.model_levels[$('primary-model').value];
  for(const option of $('thinking-all').options)option.disabled=mapping[option.value]!==option.value;
  if($('thinking-all').selectedOptions[0].disabled)$('thinking-all').value='medium';
  $('thinking-fields').replaceChildren(...scenePolicy.groups.map(group=>{
    const box=el('fieldset'),legend=el('legend',group.label),fields=el('div',undefined,'scene-fields');
    for(const scene of group.scenes){
      const field=el('label',scene.label),select=el('select');
      select.id='thinking-'+scene.key;select.dataset.scene=scene.key;
      const levels=Array.from(new Set(scene.levels.map(value=>mapping[value])));
      select.replaceChildren(...levels.map(value=>selectOption(value,(thinkingLevels[value]||value)+(value===mapping[scene.default]?'（默认）':''))));
      select.value=mapping[sceneEdits.get(scene.key)??scene.value];select.required=true;field.append(select);
      fields.append(field);
    }
    box.append(legend,fields);return box;
  }));
}
function resetThinkingDraft(){
  sceneEdits.clear();
  thinkingDirty=false;
  text('thinking-edit-state','');
  if(scenePolicy){
    $('primary-model').value=scenePolicy.primary_model;
    renderSceneGroups();
  }
}
async function thinking(){displayModelSettings(await api('models'));}
$('primary-model').addEventListener('change',()=>{renderSceneGroups();thinkingChanged();});
$('thinking-fields').addEventListener('change',e=>{sceneEdits.set(e.target.dataset.scene,e.target.value);thinkingChanged();});
$('refresh-thinking').addEventListener('click',e=>busy(e.target,async()=>{
  if(!(await confirmDiscardTabChanges('thinking','刷新模型与思考设置')))return;
  await Promise.all([thinking(),generationCaps()]);
}));
$('apply-thinking-all').addEventListener('click',()=>{
  const level=$('thinking-all').value;
  for(const select of $('thinking-fields').querySelectorAll('select'))if(Array.from(select.options).some(o=>o.value===level)){select.value=level;sceneEdits.set(select.dataset.scene,level);}
  thinkingChanged();
});
bindFormSubmit('thinking-policy',async()=>{
  if(!thinkingReady)return;
  const map=scenePolicy.model_levels[$('primary-model').value];
  const levels=Object.fromEntries(Array.from(sceneEdits,([key,value])=>[key,map[value]]));
  displayModelSettings(await api('models','PUT',{primary_model:$('primary-model').value,levels}));
  notice('已保存，下一次生成使用新设置');
});
$('reset-thinking').addEventListener('click',e=>busy(e.target,async()=>{
  if(!(await confirmDialog('恢复主模型及已安装场景的默认设置？',{danger:true,confirmLabel:'恢复默认'})))return;
  displayModelSettings(await api('models','DELETE'));notice('已恢复模型与思考默认设置');
}));

let genCapFields={};
async function generationCaps(){
  const d=await api('generation-caps');if(!App.core.token)return;
  genCapFields=d.fields;
  $('gen-caps-fields').replaceChildren(...Object.entries(genCapFields).map(([key,field])=>{
    const label=el('label',field.title+'（'+field.minimum+'–'+field.maximum+'）'),input=el('input');
    input.id='gen-cap-'+key;input.type='number';input.min=field.minimum;input.max=field.maximum;input.step='1';input.required=true;input.value=d.config[key];
    label.append(input);return label;
  }));
  text('gen-caps-source',d.source==='admin'?'当前配置来自 SQLite 后台保存，重启后保留':'当前配置来自本次启动读取的 .env');
  for(const id of ['save-gen-caps','reset-gen-caps'])$(id).disabled=false;
  clearDirty('gen-caps-form');
}
$('refresh-gen-caps').addEventListener('click',e=>busy(e.target,async()=>{
  if(!(await confirmDiscardTabChanges('thinking','刷新输出上限')))return;
  await Promise.all([thinking(),generationCaps()]);
}));
bindFormSubmit('gen-caps-form','save-gen-caps',async()=>{const payload={};for(const key of Object.keys(genCapFields))payload[key]=Number($('gen-cap-'+key).value);await api('generation-caps','PUT',payload);notice('输出上限已保存并立即生效');await generationCaps();});
$('reset-gen-caps').addEventListener('click',e=>busy(e.target,async()=>{
  if(!(await confirmDialog('恢复本次启动读取的 .env 输出上限？',{danger:true,confirmLabel:'恢复默认'})))return;
  await api('generation-caps','DELETE');await generationCaps();notice('已恢复 .env 输出上限');
}));

const thresholdInputs={injection_threshold:'filter-injection',unsafe_threshold:'filter-unsafe',reply_threshold:'filter-reply',owner_injection_threshold:'filter-owner-injection',owner_unsafe_threshold:'filter-owner-unsafe'};
const debounceFields=[['group_debounce_seconds','普通群聊等待'],['mention_debounce_seconds','私聊 / 被 @ / 引用 Bot 等待'],['ordinary_incomplete_seconds','普通群聊未说完时等待'],['mention_incomplete_seconds','私聊 / 被 @ 未说完时等待'],['group_debounce_max_seconds','同批次最长等待']];
const rateLimitFields=[['user_requests_per_minute','单用户每分钟消息上限（1–100）',1,100,'1',true],['global_requests_per_minute','全局每分钟消息上限（1–1000）',1,1000,'1',true],['queue_capacity','待处理队列容量（1–10000）',1,10000,'1',true],['send_delay_min','发送最短延迟（0–5 秒）',0,5,'0.1',false],['send_delay_max','发送最长延迟（0–10 秒）',0,10,'0.1',false]];

function renderDebounceCard(d,opts={}){
  if(!d||!d.config)return;
  if(opts.force||!isFormDirty('debounce-form')){
    $('debounce-fields').replaceChildren(...debounceFields.map(([key,label])=>{const f=el('label',label),n=el('input');n.id='debounce-'+key;n.type='number';n.min='0';n.max='30';n.step='0.1';n.required=true;n.value=d.config[key];f.append(n);return f;}));
    clearDirty('debounce-form');
  }
  text('debounce-source','当前来源：'+(d.source==='sqlite'?'后台 SQLite（重启保留）':'.env 初始值'));
  $('save-debounce').disabled=$('reset-debounce').disabled=false;
}
function renderRateLimitsCard(rl,opts={}){
  if(!rl||!rl.config)return;
  if(opts.force||!isFormDirty('rate-limits-form')){
    $('rate-limits-fields').replaceChildren(...rateLimitFields.map(([key,label,min,max,step])=>{const f=el('label',label),n=el('input');n.id='rate-limit-'+key;n.type='number';n.min=String(min);n.max=String(max);n.step=step;n.required=true;n.value=rl.config[key];f.append(n);return f;}));
    clearDirty('rate-limits-form');
  }
  text('rate-limits-source','当前来源：'+(rl.source==='admin'?'后台 SQLite（重启保留）':'.env 初始值'));
  $('save-rate-limits').disabled=$('reset-rate-limits').disabled=false;
}
function renderImageLimitsCard(il,opts={}){
  if(!il||!il.config)return;
  if(opts.force||!isFormDirty('image-limits-form')){
    $('img-max-mib').value=Number((il.config.image_max_bytes/1048576).toFixed(2));
    $('img-max-mp').value=Number((il.config.image_max_pixels/1e6).toFixed(2));
    $('img-std-edge').value=il.config.image_standard_max_edge;
    $('img-tall-edge').value=il.config.image_tall_max_edge;
    clearDirty('image-limits-form');
  }
  text('image-limits-source','当前来源：'+(il.source==='admin'?'后台 SQLite（重启保留）':'.env 初始值'));
  $('save-image-limits').disabled=$('reset-image-limits').disabled=false;
}
function renderContentToolsCard(ct,opts={}){
  if(!ct||!ct.config)return;
  if(opts.force||!isFormDirty('content-tools-form')){
    $('file-read-enabled').checked=Boolean(ct.config.file_read_enabled);
    $('file-max-kib').value=Math.round(ct.config.file_max_bytes/1024);
    $('file-daily-limit').value=ct.config.file_daily_limit_per_user;
    $('text-card-mode').value=ct.config.text_card_mode;
    $('doodle-enabled').checked=ct.config.doodle_enabled!==false;
    $('doodle-daily-limit').value=ct.config.doodle_daily_limit_per_user??10;
    clearDirty('content-tools-form');
  }
  text('content-tools-source','当前来源：'+(ct.source==='admin'?'后台 SQLite（重启保留）':'.env 初始值')+' · 涂鸦板 '+(ct.config.doodle_enabled!==false?'开启':'关闭'));
  $('save-content-tools').disabled=$('reset-content-tools').disabled=$('doodle-preview-btn').disabled=false;
}
let doodlePreviewUrl='';
function clearDoodlePreview(){
  if(doodlePreviewUrl){URL.revokeObjectURL(doodlePreviewUrl);doodlePreviewUrl='';}
  const box=$('doodle-preview-box');
  box.replaceChildren();
  box.hidden=true;
}
function renderSearchCard(w,opts={}){
  if(!w||!w.config)return;
  const forceSearch=Boolean(opts.forceSearch??opts.force);
  const forceDeepseek=Boolean(opts.forceDeepseek??opts.force);
  if(forceSearch||!isFormDirty('search-form')){
    $('search-enabled').checked=w.config.enabled;
    $('search-limit').value=w.config.daily_limit;
    $('search-monthly-limit').value=w.config.monthly_google_limit??5000;
    clearDirty('search-form');
  }
  const wm=w.monthly||{},ds=w.deepseek||{};
  text('search-status',(w.config.enabled?'已开启':'已关闭')+' · 来源 '+w.source+' · 今日 '+(w.today?.attempts??0)+'/'+w.config.daily_limit+' · 本月 Google '+(wm.google_queries??0)+'/'+(wm.google_limit??5000)+' 次 · 本月 DeepSeek '+(wm.deepseek_attempts??0)+' 次 · 当前引擎 '+(wm.active_provider==='deepseek'?'DeepSeek':'Google Search')+'（联网不计费）');
  if(forceDeepseek||!isFormDirty('deepseek-form')){
    $('deepseek-base-url').value=ds.base_url||'https://api.deepseek.com';
    $('deepseek-model').value=ds.model||'deepseek-flash';
    clearDirty('deepseek-form');
  }
  text('deepseek-status','API Key：'+(ds.api_key_configured?'已加密保存（隐藏 · 来源 '+ds.source+'）':'未配置')+' · 端点 '+(ds.base_url||'https://api.deepseek.com')+' · 备选模型 '+(ds.model||'deepseek-flash'));
  for(const id of ['save-search','reset-search','save-deepseek','clear-deepseek'])$(id).disabled=false;
}
async function refreshDebounceCard(data){
  const d=data?.config?data:await api('debounce');
  if(!App.core.token)return;
  renderDebounceCard(d,{force:true});
}
async function refreshRateLimitsCard(data){
  const rl=data?.config?data:await api('rate-limits');
  if(!App.core.token)return;
  renderRateLimitsCard(rl,{force:true});
}
async function refreshImageLimitsCard(data){
  const il=data?.config?data:await api('image-limits');
  if(!App.core.token)return;
  renderImageLimitsCard(il,{force:true});
}
async function refreshContentToolsCard(data){
  const ct=data?.config?data:await api('content-tools');
  if(!App.core.token)return;
  renderContentToolsCard(ct,{force:true});
}
async function refreshSearchCard(data,opts={}){
  const w=data?.config?data:await api('web-search');
  if(!App.core.token)return;
  renderSearchCard(w,opts);
}
async function replySettings(opts={}){
  const force=Boolean(opts.force);
  const cards=[
    ['回复防抖','debounce-source',()=>api('debounce'),d=>renderDebounceCard(d,{force})],
    ['联网搜索','search-status',()=>api('web-search'),w=>renderSearchCard(w,{forceSearch:force,forceDeepseek:force})],
    ['请求限流','rate-limits-source',()=>api('rate-limits'),rl=>renderRateLimitsCard(rl,{force})],
    ['图片限制','image-limits-source',()=>api('image-limits'),il=>renderImageLimitsCard(il,{force})],
    ['文件阅读与卡片','content-tools-source',()=>api('content-tools'),ct=>renderContentToolsCard(ct,{force})]
  ];
  const results=await Promise.allSettled(cards.map(([, ,fetcher])=>fetcher()));
  if(!App.core.token)return;
  const failed=[];
  let nonAbortFailure=false;
  results.forEach((res,i)=>{
    const [label,statusId,,render]=cards[i];
    if(res.status==='fulfilled'){
      render(res.value);
    }else if(res.reason?.name!=='AbortError'){
      nonAbortFailure=true;
      const msg=res.reason?.message||'接口暂不可用';
      text(statusId,'加载失败：'+msg);
      failed.push(label);
    }
  });
  if(nonAbortFailure&&failed.length){
    notice('部分配置卡片加载失败（'+failed.join('、')+'），其余卡片仍可正常编辑',true);
  }
}
function previewWakeWindow(){
  const sleeping=$('rest-enabled').checked;
  $('rest-start').disabled=$('rest-end').disabled=!sleeping;
  const wakeStr=sleeping?$('rest-end').value+'–'+$('rest-start').value:'全天';
  const quietNote=sleeping?' · 睡眠时段同步免打扰':'';
  text('wake-window','清醒活动时段 · '+wakeStr+($('rest-day-enabled').checked?'，小憩时暂停':'')+quietNote);
}
for(const id of ['rest-enabled','rest-day-enabled','rest-start','rest-end'])$(id).addEventListener('input',previewWakeWindow);
$('refresh-reply-settings').addEventListener('click',e=>busy(e.target,async()=>{
  if(!(await confirmDiscardTabChanges('reply-settings','刷新配置')))return;
  await replySettings({force:true});
}));
for(const [btnId,formId,label,refreshCard] of [
  ['refresh-rate-limits','rate-limits-form','请求限流与延迟',()=>refreshRateLimitsCard()],
  ['refresh-image-limits','image-limits-form','图片尺寸限制',()=>refreshImageLimitsCard()],
  ['refresh-content-tools','content-tools-form','文件阅读与卡片',()=>refreshContentToolsCard()]
]){
  $(btnId).addEventListener('click',e=>busy(e.target,async()=>{
    if(isFormDirty(formId)&&!(await confirmDialog('「'+label+'」有尚未保存的修改。确定要刷新并放弃此卡片的修改吗？',{title:'放弃未保存的修改？',danger:true,confirmLabel:'放弃修改',cancelLabel:'继续编辑'})))return;
    await refreshCard();
  }));
}
bindFormSubmit('debounce-form','save-debounce',async()=>{const c={};for(const [key] of debounceFields)c[key]=Number($('debounce-'+key).value);const res=await api('debounce','PUT',c);notice('防抖时间已热更新，未开始的等待批次已调整');await refreshDebounceCard(res);});
bindFormSubmit('rate-limits-form','save-rate-limits',async()=>{const c={};for(const [key,label,min,max,_,isInt] of rateLimitFields){const v=Number($('rate-limit-'+key).value);if(!Number.isFinite(v)||v<min||v>max||(isInt&&!Number.isInteger(v)))throw Error(label+' 参数超出有效范围');c[key]=v;}if(c.send_delay_max<c.send_delay_min)throw Error('发送最长延迟不得小于最短延迟');const res=await api('rate-limits','PUT',c);notice('请求限流与发送延迟已保存并立即生效');await refreshRateLimitsCard(res);});
bindFormSubmit('image-limits-form','save-image-limits',async()=>{const mib=Number($('img-max-mib').value),mp=Number($('img-max-mp').value),std=Number($('img-std-edge').value),tall=Number($('img-tall-edge').value);if(!Number.isFinite(mib)||mib<1||mib>20)throw Error('原图大小上限须为 1–20 MiB');if(!Number.isFinite(mp)||mp<1||mp>80)throw Error('原图总像素上限须为 1–80 MP');if(!Number.isInteger(std)||std<512||std>2560)throw Error('常规图长边须为 512–2560 的整数');if(!Number.isInteger(tall)||tall<1024||tall>4096||tall<std)throw Error('长截图长边须为 1024–4096 的整数且不得小于常规图长边');const bytes=Math.min(20971520,Math.max(1048576,Math.round(mib*1048576))),pixels=Math.min(80000000,Math.max(65536,Math.round(mp*1000000)));const res=await api('image-limits','PUT',{image_max_bytes:bytes,image_max_pixels:pixels,image_standard_max_edge:std,image_tall_max_edge:tall});notice('图片尺寸与压缩设置已保存并立即生效');await refreshImageLimitsCard(res);});
bindFormSubmit('content-tools-form','save-content-tools',async()=>{const kib=Number($('file-max-kib').value),daily=Number($('file-daily-limit').value),doodleDaily=Number($('doodle-daily-limit').value);if(!Number.isInteger(kib)||kib<16||kib>256)throw Error('单文件大小上限须为 16–256 KiB 的整数');if(!Number.isInteger(daily)||daily<0||daily>100)throw Error('单用户每日上限须为 0–100 的整数');if(!Number.isInteger(doodleDaily)||doodleDaily<0||doodleDaily>100)throw Error('单用户每日涂鸦上限须为 0–100 的整数');const res=await api('content-tools','PUT',{file_read_enabled:$('file-read-enabled').checked,file_max_bytes:kib*1024,file_daily_limit_per_user:daily,text_card_mode:$('text-card-mode').value,doodle_enabled:$('doodle-enabled').checked,doodle_daily_limit_per_user:doodleDaily});notice('文件阅读、卡片与涂鸦板设置已保存并立即生效');await refreshContentToolsCard(res);});
$('doodle-preview-btn').addEventListener('click',e=>busy(e.target,async()=>{
  const payload={
    mode:'preset',
    expression:$('doodle-preview-mood').value||'happy',
    theme:$('doodle-preview-theme').value||'cream',
    caption:$('doodle-preview-caption').value.trim()
  };
  const r=await App.core.apiRaw('content-tools/doodle-preview','POST',JSON.stringify(payload),{
    contentType:'application/json',
    timeout:30000,
    mapError:code=>routingErrorLabels[code]||code
  });
  if(!App.core.token)return;
  const blob=await r.blob();
  clearDoodlePreview();
  doodlePreviewUrl=URL.createObjectURL(blob);
  const head=el('div',undefined,'tts-preview-head');
  const closeBtn=el('button','关闭预览','secondary');
  closeBtn.type='button';
  closeBtn.addEventListener('click',clearDoodlePreview);
  head.append(el('span','涂鸦预览（'+payload.expression+' · '+payload.theme+' · '+blob.size+' 字节）'),closeBtn);
  const img=document.createElement('img');
  img.alt='小猫随手涂鸦板预览';
  img.width=384;
  img.src=doodlePreviewUrl;
  const box=$('doodle-preview-box');
  box.replaceChildren(head,img);
  box.hidden=false;
  notice('涂鸦预览已生成');
}));
bindFormSubmit('search-form','save-search',async()=>{const daily=Number($('search-limit').value),monthly=Number($('search-monthly-limit').value);if(!Number.isInteger(daily)||daily<0||daily>500)throw Error('每日搜索上限须为 0–500 的整数');if(!Number.isInteger(monthly)||monthly<0||monthly>100000)throw Error('每月 Google 免费上限须为 0–100000 的整数');const res=await api('web-search','PUT',{enabled:$('search-enabled').checked,daily_limit:daily,monthly_google_limit:monthly});notice('联网配置已保存并立即生效');await refreshSearchCard(res,{forceSearch:true,forceDeepseek:false});});
bindFormSubmit('deepseek-form','save-deepseek',async()=>{const res=await api('web-search/deepseek','POST',{api_key:$('deepseek-key').value.trim(),base_url:$('deepseek-base-url').value.trim(),model:$('deepseek-model').value.trim()});$('deepseek-key').value='';notice('DeepSeek 备用搜索配置已加密保存');await refreshSearchCard(res,{forceSearch:false,forceDeepseek:true});});
$('clear-deepseek').addEventListener('click',e=>busy(e.target,async()=>{
  if(!(await confirmDialog('清除已保存的 DeepSeek 密钥与端点覆盖？',{danger:true,confirmLabel:'清除密钥'})))return;
  const res=await api('web-search/deepseek','POST',{clear:true});$('deepseek-key').value='';notice('已清除 DeepSeek 后台密钥');await refreshSearchCard(res,{forceSearch:false,forceDeepseek:true});
}));
for(const [id,path,refreshCard] of [
  ['reset-debounce','debounce',res=>refreshDebounceCard(res)],
  ['reset-rate-limits','rate-limits',res=>refreshRateLimitsCard(res)],
  ['reset-image-limits','image-limits',res=>refreshImageLimitsCard(res)],
  ['reset-content-tools','content-tools',res=>refreshContentToolsCard(res)],
  ['reset-search','web-search',res=>refreshSearchCard(res,{forceSearch:true,forceDeepseek:false})]
]){
  $(id).addEventListener('click',e=>busy(e.target,async()=>{
    if(!(await confirmDialog('恢复本次启动读取的 .env 初始值？',{danger:true,confirmLabel:'恢复默认'})))return;
    const res=await api(path,'DELETE');notice('已恢复 .env 初始值');await refreshCard(res);
  }));
}

const auditExpandedKeys=new Set();
const auditRevealedExcerpts=new Set();
function auditScore(value,direct=false){const box=el('div');if(value?.skipped){box.append(el('span',direct?'直接回应，跳过相关性':'未执行相关性判定'));return box;}if(!value||value.noul===null||value.noul===undefined){box.append(el('span','未知'));return box;}const bar=el('progress');bar.max=1;bar.value=value.noul;bar.setAttribute('aria-label','判定概率 '+value.noul);box.append(bar,el('small','p='+Number(value.noul).toFixed(3)+' · c='+(value.confidence===null||value.confidence===undefined?'未知':Number(value.confidence).toFixed(3))));return box;}
const rejectDetails={budget_circuit_open:'budget_circuit_open · 预扣超支预算熔断',budget_reservation_exceeded:'budget_reservation_exceeded · 单笔实付超预扣上限',budget_exhausted_user_daily:'budget_exhausted · 单用户日上限',budget_exhausted_daily:'budget_exhausted · 全局日上限',budget_exhausted_monthly:'budget_exhausted · 全局月上限',budget_exhausted_patrol_daily:'budget_exhausted · 巡逻日上限',budget_exhausted_memory_daily:'budget_exhausted · 记忆日上限',budget_exhausted_proactive_daily:'budget_exhausted · 主动生成日上限',budget_exhausted_admin_daily:'budget_exhausted · 沙盒日上限',budget_exhausted_search_daily:'budget_exhausted · 联网日上限',budget_exhausted_total:'budget_exhausted · 累计总上限',budget_exhausted_gcp_credit_exhausted:'gcp_credit_exhausted · GCP 赠金已耗尽',upstream_media_rejected:'上游拒收图片/媒体（HTTP 400）',upstream_media_rejected_safety:'上游安全策略拒收图片/媒体（HTTP 400）',upstream_safety_rejected:'上游安全策略拒收（HTTP 400）'};
const modelFailureLabels={
  stage:{decision_message:'来信安全检查',decision_source:'来源安全检查',decision_output:'回复发送前检查',generation:'主模型生成',search:'联网搜索'},
  cause:{deadline:'达到本地调用时限',connect_timeout:'建立连接超时',read_timeout:'读取上游响应超时',write_timeout:'发送请求超时',pool_timeout:'等待连接池超时',sdk_timeout:'SDK 超时',timeout:'请求超时',http:'上游返回 HTTP 错误',dns:'域名解析失败',tls:'TLS 连接失败',connection:'连接失败',transport:'网络传输异常',stream_error:'上游流返回错误',circuit_open:'本地熔断冷却',unknown:'未识别的上游异常'},
  provider:{gemini_free:'Gemini Developer API（免费）',gemini_paid:'Gemini Developer API（付费）',vertex_paid:'Vertex AI'},
  serviceTier:{standard:'Standard PayGo',priority:'Priority PayGo'},
  lane:{decision:'gemini-decision-2',hydrogen:'Hydrogen',helium:'Helium',neon:'Neon',carbon:'Carbon',memory_flex:'Hydrogen Flex',helium_flex:'Helium Flex',neon_flex:'Neon Flex',carbon_flex:'Carbon Flex'},
  stream:{waiting:'等待上游首个流事件',started:'已收流事件，尚无正文',partial_output:'已收到部分正文'},
  fallback:{succeeded:'回退成功',failed:'回退失败',cancelled:'回退已取消',not_dispatched:'备用请求未发出',disabled:'回退已关闭',ineligible:'此类错误跳过回退',partial_output:'已有部分正文，跳过回退'}
};
function diagnosticCell(row){
  const attempts=row.provider_diagnostics||[];
  if(!attempts.length){
    const old=row.legacy_ledger_call;
    if(old){
      const box=el('details');box.append(el('summary','历史账本 · '+modelFailureLabels.lane[old.model_lane]));
      box.append(el('p',dateTime(old.started_at)+' · '+modelFailureLabels.provider[old.provider]+' · 同一任务最后一次模型调用，账本未记录用量。'));
      box.append(el('small','当时未记录异常类型、耗时和 HTTP 状态码。'));
      return box;
    }
    const known=[row.reason,row.code,row.execution_detail].some(v=>/^(gemini_unavailable|gemini_circuit_open|stream_provider_error|generation_incomplete)/.test(v||''));
    return known?'旧记录未保存调用详情':'—';
  }
  const tags=modelFailureLabels, box=el('details'),last=attempts[attempts.length-1];
  const capacity=(last.model_lane==='memory_flex'||/_flex$/.test(last.model_lane||''))&&last.http_status===503;
  const stages=[...new Set(attempts.map(a=>tags.stage[a.stage]).filter(Boolean))];
  const summaryText=capacity?'Flex 容量繁忙（HTTP 503）':(stages.length>1?stages.join(' + ')+'（'+attempts.length+' 条）':tags.stage[last.stage]+' · '+tags.cause[last.cause]+(attempts.length>1?'（'+attempts.length+' 次）':''));
  box.append(el('summary',summaryText));
  const seconds=ms=>(ms/1000).toLocaleString('zh-CN',{maximumFractionDigits:3})+' 秒';
  for(const a of attempts){
    const parts=[tags.stage[a.stage],tags.provider[a.provider],a.service_tier&&tags.serviceTier[a.service_tier],tags.lane[a.model_lane],tags.cause[a.cause]];
    if(a.http_status)parts.push('HTTP '+a.http_status);
    if(a.upstream_code)parts.push(a.upstream_code);
    if(a.exception_type)parts.push(a.exception_type);
    if(a.cause==='circuit_open')parts.push('本次未发出请求','剩余冷却 '+seconds(a.cooldown_ms));
    else{
      if(a.elapsed_ms!=null)parts.push('耗时 '+seconds(a.elapsed_ms));
      if(a.timeout_ms!=null)parts.push('时限 '+seconds(a.timeout_ms));
      if(a.stream_phase)parts.push(tags.stream[a.stream_phase]);
    }
    if(a.fallback)parts.push(tags.fallback[a.fallback]);
    if(a.next_retry_at)parts.push('第 '+a.retry_number+' 次重试安排在 '+dateTime(a.next_retry_at));
    box.append(el('p',parts.filter(Boolean).join(' · ')));
  }
  return box;
}
function auditOutcome(r){
  const s=r.execution_status, raw=r.execution_detail||'', incident=r.provider_incident, ws=r.web_search;
  const details=[], reason=rejectDetails[raw]||raw;
  const lookupScore=r.scores?.need_external_lookup?.noul;
  if(ws){
    const trig={explicit:'指令',gate:'门卫',model:'模型主动'}[ws.trigger]||'';
    const st={grounded:'已检索',unavailable:'检索失败',disabled:'检索已关',skipped_query:'跳过检索'}[ws.status]||ws.status;
    const prov={google:'Google',deepseek:'DeepSeek',remote:'远程插件',searxng:'SearXNG',tavily:'Tavily',brave:'Brave',duckduckgo:'DuckDuckGo'}[ws.provider]||ws.provider||'';
    const extra=[];
    if(trig)extra.push(trig);
    if(prov)extra.push(ws.fallback?'兜底 '+prov:prov);
    if(ws.retried)extra.push(ws.status==='grounded'&&!ws.fallback?'重试成功':'已重试');
    if(ws.reason&&ws.status!=='grounded')extra.push(ws.reason);
    if(lookupScore!==null&&lookupScore!==undefined)extra.push('p='+Number(lookupScore).toFixed(3));
    details.push('联网 '+st+(extra.length?'（'+extra.join(' / ')+'）':''));
  }else if(lookupScore!==null&&lookupScore!==undefined&&Number(lookupScore)>=0.35){
    details.push('联网分 p='+Number(lookupScore).toFixed(3));
  }
  if(incident){
    const provider=incident.provider==='vertex_paid'?'Vertex AI':'Gemini Developer API';
    const code=incident.code==='unknown'?'上游未提供可识别错误码':incident.code;
    const status=incident.http_status&&String(incident.http_status)!==code?incident.http_status+' / ':'';
    details.push(provider+' · '+status+code);
    const target=incident.fallback_target==='vertex_priority'?'Vertex Priority PayGo':'Gemini Developer API';
    const fallbackLabels={
      succeeded:target+' 回退成功',failed:target+' 回退失败',
      cancelled:'回退已取消',not_dispatched:'备用请求未发出',partial_output:'已产生部分正文，跳过回退',
      disabled:'回退开关已关闭',ineligible:'此错误不触发跨服务回退'
    };
    if(incident.fallback){
      const cause=incident.fallback_code||rejectDetails[incident.fallback_detail]||incident.fallback_detail;
      details.push((fallbackLabels[incident.fallback]||incident.fallback)+(cause?'（'+cause+'）':''));
    }
  }
  const outcomes={sent:'已发送',abstained:'主模型弃权',cancelled:'已取消',blocked:'发送拦截',
    expired:'发送过期',uncertain:'发送待确认',interrupted:'批次合并重排',failed:'执行异常',
    queued:'待发送',sending:'发送中',processing:'处理中',no_reply:'未生成回复'};
  if(s==='rejected'&&raw==='stream_provider_error'){
    details.push(incident?'模型流中断':'模型流中断（历史记录未保存上游错误码）');
  }else if(s){
    const outcome=s==='rejected'?(raw.startsWith('budget_')?'预算限制':raw==='content_blocked'?'内容安全拦截':/^upstream_(?:media|safety)_rejected/.test(raw)?'上游拒收':'处理未完成'):(outcomes[s]||s);
    details.push(outcome+(reason?'（'+reason+'）':''));
  }
  return details.length?' · '+details.join(' · '):'';
}
async function decisionAudit(){
  const rows=await api('decision-audit');if(!App.core.token)return;
  const host=$('decision-audit');
  if(host&&typeof host.querySelectorAll==='function'){
    for(const det of host.querySelectorAll('details[data-audit-key]')){
      const k=det.dataset?.auditKey;
      if(!k)continue;
      if(det.open)auditExpandedKeys.add(k);
      else auditExpandedKeys.delete(k);
    }
  }
  const currentKeys=new Set();
  table('decision-audit',['时间 / 场景','隐私 / 门卫路由','脱敏摘要','注入 p / c','违规 p / c','回应 p / c','结果 / 原因','调用详情'],rows.map(r=>{
    const rowKey=auditRowKey(r);
    currentKeys.add(rowKey);
    const routeBox=el('div',undefined,'stack-xs');
    if(r.privacy_level)routeBox.append(privacyBadge(r.privacy_level));
    if(r.decision_tier)routeBox.append(decisionTierBadge(r.decision_tier));
    if(!r.privacy_level&&!r.decision_tier)routeBox.append(el('span','—','muted'));
    const statusLabel=r.result==='blocked'&&/^gemini_(?:unavailable|circuit_open)/.test(r.reason)?'检查未完成':r.result==='blocked'&&/^upstream_(?:media|safety)_rejected$/.test(r.reason)?'上游拒收':r.result;
    const laneLabel=r.model_lane?(modelFailureLabels.lane[r.model_lane]||r.model_lane):'';
    const thinkingPart=r.thinking_level
      ?(' · 思考 '+(laneLabel?laneLabel+'/':'')+r.thinking_level)
      :(laneLabel?' · 模型 '+laneLabel:'');
    const diag=diagnosticCell(r);
    if(diag&&typeof diag==='object'&&diag.tagName==='DETAILS'){
      diag.dataset.auditKey=rowKey;
      if(auditExpandedKeys.has(rowKey))diag.open=true;
      diag.addEventListener('toggle',()=>{
        if(diag.open)auditExpandedKeys.add(rowKey);
        else auditExpandedKeys.delete(rowKey);
      });
    }
    return[
      dateTime(r.at)+' · '+r.source+' · '+r.surface+(r.group_id?' · 群 '+r.group_id:'')+(r.user_id_mask?' · '+r.user_id_mask:''),
      routeBox,
      auditExcerptCell(r,rowKey),
      auditScore(r.scores?.is_prompt_injection),
      auditScore(r.scores?.is_unsafe_or_spam),
      auditScore(r.scores?.should_reply,r.reply_bypassed),
      statusLabel+' · '+(rejectDetails[r.reason]||r.reason)+(r.reply_bypassed?' · 明确请求，跳过插话门槛':'')+(r.attention_reason?' · '+r.attention_reason:'')+thinkingPart+auditOutcome(r),
      diag
    ];
  }));
  for(const k of [...auditExpandedKeys]){if(!currentKeys.has(k))auditExpandedKeys.delete(k);}
  for(const k of [...auditRevealedExcerpts]){if(!currentKeys.has(k))auditRevealedExcerpts.delete(k);}
}
function auditRowKey(r){
  return [r.id||'',r.at??'',r.source||'',r.surface||'',r.platform||'',r.group_id||'',r.user_id_mask||'',r.result||'',r.reason||''].join('|');
}
function auditExcerptCell(r,rowKey){
  const raw=String(r.excerpt??'');
  if(!raw)return '—';
  const isPrivate=r.surface==='private'||Boolean(r.is_owner);
  if(!isPrivate)return raw;
  const wrap=el('div',undefined,'row');
  const txt=el('span');
  const btn=el('button','','secondary');
  btn.type='button';
  btn.dataset.auditExcerptToggle='1';
  const sync=()=>{
    const shown=auditRevealedExcerpts.has(rowKey);
    txt.textContent=shown?raw:'[私聊摘录已遮罩]';
    btn.textContent=shown?'隐藏':'点击查看';
    btn.setAttribute('aria-expanded',String(shown));
  };
  btn.addEventListener('click',()=>{
    if(auditRevealedExcerpts.has(rowKey))auditRevealedExcerpts.delete(rowKey);
    else auditRevealedExcerpts.add(rowKey);
    sync();
  });
  sync();
  wrap.append(txt,btn);
  return wrap;
}
async function filters(opts={}){
  const d=await api('filter');if(!App.core.token)return;
  if(opts.force||!isFormDirty('filter-policy')){
    for(const [key,id] of Object.entries(thresholdInputs))$(id).value=d.config[key];
    $('filter-bot-reply').value=d.bot_reply_threshold??0.85;
    clearDirty('filter-policy');
  }
  text('filter-source','配置来自 '+d.source+' · 外部来源 / 输出阈值：注入 '+d.source_thresholds.injection+'，违规 '+d.source_thresholds.unsafe);
  await decisionAudit();
}
bindFormSubmit('filter-policy',async()=>{
  const value={};
  for(const [key,id] of Object.entries(thresholdInputs)){
    value[key]=Number($(id).value);
    if(!Number.isFinite(value[key])||value[key]<.01||value[key]>.99)throw Error('阈值须为 0.01～0.99');
  }
  const botReply=parseBotThreshold($('filter-bot-reply').value);
  try{
    await api('filter','PUT',value);
  }catch(err){
    if(err?.name==='AbortError')throw err;
    throw Error('来信阈值保存失败（外部 Bot 回复门槛尚未提交）：'+(err?.message||'请求失败'));
  }
  try{
    await api('bots/thresholds','PUT',{bot_reply_threshold:botReply});
  }catch(err){
    if(err?.name==='AbortError')throw err;
    throw Error('来信阈值已保存，但外部 Bot 回复门槛保存失败：'+(err?.message||'请求失败'));
  }
  notice('来信阈值与外部 Bot 回复门槛已保存，群活跃度保持不变');
  await filters({force:true});
});
$('reset-filter').addEventListener('click',e=>busy(e.target,async()=>{
  if(!(await confirmDialog('恢复 .env 来信阈值并移除后台群活跃度预设？（注意：此操作不会重置外部 Bot 默认回复门槛，如需恢复 Bot 阈值请前往「准入与防互刷」。）',{title:'恢复 .env 来信阈值？',danger:true,confirmLabel:'恢复默认'})))return;
  await api('filter','DELETE');notice('已恢复环境来信阈值与默认群活跃度（外部 Bot 回复门槛保持不变）');await filters({force:true});
}));
$('refresh-filter').addEventListener('click',e=>busy(e.target,async()=>{
  if(!(await confirmDiscardTabChanges('filter','刷新配置与审计')))return;
  await filters({force:true});
}));

$('simulate').addEventListener('click',e=>busy(e.target,async()=>{
  const rawText=String($('sim-text').value||'').trim();
  if(!rawText){
    $('sim-text').focus?.();
    throw Error('请先输入要测试的文本内容');
  }
  $('scores').replaceChildren();
  text('decision-result','运行中…');
  text('decision-raw','');
  text('preview-meta','');
  text('preview-text','正在筛查与生成…');
  let v;
  try{
    v=await api('sandbox','POST',{identity:$('sim-identity').value,scene:$('sim-scene').value,group_id:$('sim-group').value,text:rawText},{timeout:120000});
  }catch(err){
    $('scores').replaceChildren();
    text('decision-result','运行失败');
    text('decision-raw','');
    text('preview-meta','');
    text('preview-text',err?.name==='AbortError'?'请求已取消':('运行失败：'+(err?.message||'请稍后重试')));
    throw err;
  }
  if(!App.core.token)return;
  $('scores').replaceChildren();
  for(const k of ['is_prompt_injection','is_unsafe_or_spam','should_reply','need_memory_recall','need_external_lookup']){
    const a=v.decisions.answers?.[k];
    const n=el('div',undefined,'score');n.append(el('p',k));
    if(a?.skipped){n.append(el('small',v.decisions.reply_bypassed?'直接回应，跳过相关性':'未执行相关性判定'));}
    else if(a?.noul===null||a?.noul===undefined){n.append(el('small','未调用 / 未知'));}
    else{n.append(auditScore(a));}
    $('scores').append(n);
  }
  text('decision-result',(v.decisions.final_result||v.decisions.result||'未调用')+(v.decisions.reason?' · '+v.decisions.reason:''));
  text('decision-raw',JSON.stringify(v.decisions,null,2));
  text('preview-meta',v.preview.persona+' 人设 · '+(v.preview.model||'')+' · thinking_level='+v.preview.thinking_level+' · 群策略 '+v.group_policy);
  text('preview-text',v.preview.text||'本次没有生成回复');
}));

trackDirty('prov-cred-form','API 凭据');
registerDiscardHandler('prov-cred-form',syncCredentialClearState);
trackDirty('prov-policy-form','全局模型通道');
trackDirty('qq-privacy-defaults','QQ 默认隐私等级');
trackDirty('thinking-policy','模型与思考设置');
registerDiscardHandler('thinking-policy',resetThinkingDraft);
trackDirty('gen-caps-form','输出 Token 上限');
trackDirty('debounce-form','回复防抖时间');
trackDirty('rate-limits-form','请求限流与延迟');
trackDirty('image-limits-form','图片尺寸限制');
trackDirty('content-tools-form','文件阅读与卡片');
trackDirty('search-form','联网配置');
trackDirty('deepseek-form','DeepSeek 配置');
trackDirty('filter-policy','Decisions 阈值');

onLogout(()=>{
  syncCredentialClearState();
  thinkingReady=false;thinkingDirty=false;scenePolicy=null;sceneEdits.clear();genCapFields={};
  auditExpandedKeys.clear();auditRevealedExcerpts.clear();
  clearDoodlePreview();
  for(const id of ['prov-cred-pills','prov-sessions-table','thinking-fields','primary-model','gen-caps-fields','debounce-fields','rate-limits-fields','decision-audit','scores'])$(id).replaceChildren();
  for(const id of ['prov-cred-status','prov-policy-source','thinking-source','thinking-edit-state','gen-caps-source','debounce-source','rate-limits-source','image-limits-source','content-tools-source','search-status','deepseek-status','filter-source','decision-raw','preview-meta'])text(id,'');
  text('decision-result','尚未运行');text('preview-text','尚未运行');
  for(const id of ['prov-save-creds','prov-save-policy','prov-reset-policy','prov-add-session-policy','qq-privacy-default-save','primary-model','thinking-all','apply-thinking-all','save-thinking','reset-thinking','save-gen-caps','reset-gen-caps','save-debounce','reset-debounce','save-rate-limits','reset-rate-limits','save-image-limits','reset-image-limits','save-content-tools','reset-content-tools','doodle-preview-btn','save-search','reset-search','save-deepseek','clear-deepseek'])$(id).disabled=true;
});

Object.defineProperties(App.views,{
  thinkingDirty:{get:()=>thinkingDirty,set:v=>{thinkingDirty=v;},enumerable:true},
  sceneEdits:{get:()=>sceneEdits,enumerable:true}
});

Object.assign(App.views,{
  providerBadge,decisionTierBadge,privacyBadge,renderProviders,renderQqPrivacy,
  qqPrivacy,providers,thinkingChanged,displayModelSettings,renderSceneGroups,
  resetThinkingDraft,thinking,generationCaps,
  renderDebounceCard,renderRateLimitsCard,renderImageLimitsCard,renderContentToolsCard,renderSearchCard,
  replySettings,previewWakeWindow,diagnosticCell,auditOutcome,decisionAudit,filters
});
})(App);
