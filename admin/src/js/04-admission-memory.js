((App)=>{
const {$,text,el,pill,dateTime,table,button,trackDirty,syncFormDirty,clearDirty,registerDiscardHandler,onLogout,bindFormSubmit,formatPlatformBadge,parseBotThreshold}=App.core;
const setButtonDisabled=(b,disabled)=>{if(App.core.setButtonDisabled)App.core.setButtonDisabled(b,disabled);else if(b)b.disabled=Boolean(disabled);};
const isFormDirty=formId=>Boolean(App.core.isFormDirty&&App.core.isFormDirty(formId));
const admMemErrorLabels={
  session_changed:'会话已被新消息或后台任务更新，请刷新后重试',
  group_not_allowlisted:'该群不在白名单中，请先添加白名单后再设置活跃度',
  invalid_platform:'不支持的社交平台标识'
};
const api=async(...a)=>{
  try{return await App.core.api(...a);}
  catch(err){
    if(err&&err.name!=='AbortError'){
      const mapped=admMemErrorLabels[String(err.message||'').trim()];
      if(mapped)throw Error(mapped);
    }
    throw err;
  }
};
const busy=(...a)=>App.core.busy(...a),notice=(...a)=>App.core.notice(...a),confirmDialog=(...a)=>App.core.confirmDialog(...a),promptDialog=(...a)=>App.core.promptDialog(...a),confirmDiscardTabChanges=(...a)=>App.core.confirmDiscardTabChanges(...a);

let lastGroupsItems=[];
let lastFilterData=null;
let groupReadGen=0,groupWriteGen=0;
const groupKey=g=>(g.platform||'onebot')+':'+g.group_id;
async function groups(){
  const read=++groupReadGen,written=groupWriteGen;
  const [items,filterData]=await Promise.all([api('groups'),api('filter')]);
  if(!App.core.token||read!==groupReadGen)return;
  // 两个 GET 期间若已保存群策略，重新获取整组数据，避免旧快照覆盖下拉框并保留其他群的更新。
  if(written!==groupWriteGen)return groups();
  lastGroupsItems=Array.isArray(items)?items:[];
  lastFilterData=filterData||null;
  const qqItems=lastGroupsItems.filter(g=>['onebot','qq'].includes(String(g.platform||'onebot').toLowerCase()));
  // GET 先于保存回执返回时，保留对应平台、群和字段的控件及其回滚处理。
  const pendingPolicies=new Map([...$('groups').querySelectorAll('select[aria-busy]')].map(s=>[s.dataset.qqPolicyKey,s]));
  table('groups',['平台 / 群号','触发策略','自由插话活跃度'],qqItems.map(g=>{
    const actKey=groupKey(g);
    const cell=el('div',undefined,'platform-cell');
    cell.append(formatPlatformBadge(g.platform),el('code',g.group_id,'code-mono'));
    const select=el('select',undefined,'table-select');
    select.dataset.qqPolicyKey=actKey+':mode';
    select.setAttribute('aria-label',g.group_id+' 触发策略');
    for(const [value,label] of Object.entries({at_only:'点名 / 回复 / 视频',smart_reply:'智能插话',muted:'静默'})){const o=el('option',label);o.value=value;select.append(o);}
    select.value=g.mode;
    select.addEventListener('change',()=>busy(select,async()=>{
      const prev=g.mode;
      try{
        await api('groups','PUT',{platform:g.platform,group_id:g.group_id,mode:select.value});
        groupWriteGen++;
        g.mode=select.value;
        const item=lastGroupsItems.find(row=>groupKey(row)===actKey);
        if(item)item.mode=select.value;
        if(g.platform==='onebot'){
          const option=[...$('sim-group').children].find(o=>String(o.value)===String(g.group_id));
          if(option)option.textContent=g.group_id+' · '+g.mode;
        }
        notice('群策略已保存');
      }catch(error){select.value=lastGroupsItems.find(row=>groupKey(row)===actKey)?.mode||prev;throw error;}
    }));
    const activity=el('select',undefined,'table-select');
    activity.dataset.qqPolicyKey=actKey+':activity';
    activity.setAttribute('aria-label',g.group_id+' 自由插话活跃度');
    for(const [value,label] of Object.entries({'':'跟随全局 '+filterData.config.reply_threshold,quiet:'安静 '+filterData.presets.quiet,natural:'自然 '+filterData.presets.natural,active:'活跃 '+filterData.presets.active})){const o=el('option',label);o.value=value;activity.append(o);}
    activity.value=filterData.config.group_activity[actKey]||'';
    activity.addEventListener('change',()=>busy(activity,async()=>{
      const prev=filterData.config.group_activity[actKey]||'';
      try{
        await api('filter/group-activity','POST',{platform:g.platform,group_id:g.group_id,preset:activity.value||null});
        groupWriteGen++;
        const saved=lastFilterData?.config?.group_activity;
        if(saved){
          if(activity.value)saved[actKey]=activity.value;
          else delete saved[actKey];
        }
        notice('群活跃度已保存并立即生效');
      }catch(error){activity.value=lastFilterData?(lastFilterData.config.group_activity[actKey]||''):prev;throw error;}
    }));
    return[cell,pendingPolicies.get(select.dataset.qqPolicyKey)||select,pendingPolicies.get(activity.dataset.qqPolicyKey)||activity];
  }),'暂无 QQ 白名单群，请先前往「准入与防互刷」添加 QQ 白名单群。');
  $('sim-group').replaceChildren(el('option','默认群策略'));
  $('sim-group').firstChild.value='';
  lastGroupsItems.filter(g=>g.platform==='onebot').forEach(g=>{const o=el('option',g.group_id+' · '+g.mode);o.value=g.group_id;$('sim-group').append(o);});
  if(tgSocialDraft)renderTelegramSocialLists();
}
$('refresh-group-policy').addEventListener('click',e=>busy(e.target,async()=>{
  await groups();
  notice('已刷新 QQ 群聊互动策略');
}));

let tgSocialState=null;
let tgSocialDraft=null;
let tgReadBase=null;
let tgReadGeneration=0,tgDiscardGeneration=0,tgWriting=false;
const TG_ID_RE=/^-?[0-9]{1,24}$/;
const TG_USER_ID_RE=/^[1-9][0-9]{0,23}$/;
const TG_CAP_LABELS={
  voice:'语音',
  voice_blob:'语音直传',
  sticker:'表情包',
  media_blob:'图片/贴图',
  emoji_like:'贴表情',
  reply_anchor:'引用回复',
  rich_card:'代码卡片',
  typing:'输入状态',
  quick_ack:'快捷确认',
  poke:'戳一戳',
  proactive_speak:'主动冒泡'
};
function normalizeTgDraft(raw){
  const src=raw&&typeof raw==='object'?raw:{};
  const groups=[...new Set((Array.isArray(src.allowed_groups)?src.allowed_groups:[]).map(v=>String(v).trim()).filter(v=>TG_ID_RE.test(v)))];
  const groupSet=new Set(groups);
  const proactive=[...new Set((Array.isArray(src.proactive_groups)?src.proactive_groups:[]).map(v=>String(v).trim()).filter(v=>groupSet.has(v)))];
  const users=[...new Set((Array.isArray(src.allowed_users)?src.allowed_users:[]).map(v=>String(v).trim()).filter(v=>TG_USER_ID_RE.test(v)))];
  const mode=src.private_mode==='owner_and_allowlist'?'owner_and_allowlist':'owner_only';
  return{
    allowed_groups:groups,
    proactive_groups:proactive,
    private_mode:mode,
    allowed_users:users,
    memory_mirror_enabled:Boolean(src.memory_mirror_enabled)
  };
}
function updateTgPrivateModeHint(){
  const mode=$('tg-private-mode').value;
  if(tgSocialState?.owner_configured===false||tgSocialState?.owner_bot_matches===false){
    const reason=tgSocialState.owner_configured?'当前 Bot 与 Owner 绑定不符。':'内核未绑定 Owner。';
    const scope=mode==='owner_and_allowlist'
      ?'保存后仅允许下方白名单用户以普通身份私聊。'
      :'保存此模式后将关闭全部私聊。保留普通联系人需选择“Owner + 白名单用户”并添加其 ID。';
    text('tg-private-mode-hint',reason+scope);
    return;
  }
  if(mode==='owner_and_allowlist'){
    text('tg-private-mode-hint','Owner 的 ID 需与插件的 TG_OWNER_USER_ID 一致，或列入下方白名单。普通白名单用户使用独立会话。');
    return;
  }
  const missing=tgSocialState?.online&&tgSocialState.plugin_contact_configured===false;
  text('tg-private-mode-hint',missing
    ?'插件未设置 TG_OWNER_USER_ID，保存此模式后将关闭全部私聊。请在插件中配置同一 Owner ID，或切换到白名单模式。'
    :'仅当插件的 TG_OWNER_USER_ID 与内核绑定的 Owner ID 一致时，Owner 才能私聊。此模式下白名单暂不生效。');
}
function syncTgListsDirty(){
  // 名单里的 ID 存在草稿中，不能只按输入框值判断是否有修改。
  const saved=normalizeTgDraft(tgSocialState?.config);
  const changed=['allowed_users','allowed_groups','proactive_groups'].some(key=>
    saved[key].length!==tgSocialDraft[key].length||saved[key].some(id=>!tgSocialDraft[key].includes(id))
  );
  syncFormDirty('tg-config-form',changed);
}
function renderTelegramSocialLists(){
  const draft=tgSocialDraft||normalizeTgDraft(null);
  const groupsBox=$('tg-groups-list');
  if(!draft.allowed_groups.length){
    groupsBox.replaceChildren(el('p','暂未授权 Telegram 群号，可在上方输入群 ID（如 -1001234567890）添加。','empty-state'));
  }else{
    const proactiveSet=new Set(draft.proactive_groups);
    // 名单编辑会重建行。保留正在保存的下拉框，让回执仍能更新原控件，并避免重复提交。
    const pendingPolicies=new Map([...groupsBox.querySelectorAll('select[aria-busy]')].map(s=>[s.dataset.tgPolicyKey,s]));
    const savedGroups=new Set(Array.isArray(tgSocialState?.config?.allowed_groups)?tgSocialState.config.allowed_groups.map(v=>String(v)):[]);
    const tgGroupMap=new Map(
      lastGroupsItems
        .filter(g=>String(g.platform||'').toLowerCase()==='telegram')
        .map(g=>[String(g.group_id),g])
    );
    groupsBox.replaceChildren(...draft.allowed_groups.map(gid=>{
      const row=el('div',undefined,'tg-item-row');
      const main=el('div',undefined,'tg-item-main');
      main.append(pill('Telegram','tg'),el('code',gid,'code-mono'));
      const controls=el('div',undefined,'tg-item-controls');
      const proLabel=el('label');
      const proCb=el('input');
      proCb.type='checkbox';
      proCb.checked=proactiveSet.has(gid);
      proCb.addEventListener('change',()=>{
        const nextSet=new Set(tgSocialDraft.proactive_groups);
        if(proCb.checked)nextSet.add(gid);else nextSet.delete(gid);
        tgSocialDraft.proactive_groups=[...nextSet].filter(id=>tgSocialDraft.allowed_groups.includes(id));
        syncTgListsDirty();
      });
      proLabel.append(proCb,'允许主动冒泡');
      controls.append(proLabel);
      const savedItem=tgGroupMap.get(gid);
      if(savedGroups.has(gid)||savedItem){
        let currentMode=savedItem?.mode||'at_only';
        const modeSel=el('select',undefined,'table-select');
        modeSel.dataset.tgPolicy='mode';
        modeSel.dataset.saveImmediately='1';
        modeSel.setAttribute('aria-label','Telegram 群 '+gid+' 触发策略');
        for(const [value,label] of Object.entries({at_only:'点名 / 回复 / 视频',smart_reply:'智能插话',muted:'静默'})){
          const o=el('option',label);o.value=value;modeSel.append(o);
        }
        modeSel.value=currentMode;
        modeSel.addEventListener('input',e=>e.stopPropagation?.());
        modeSel.addEventListener('change',e=>{
          e.stopPropagation?.();
          const prev=currentMode;
          busy(modeSel,async()=>{
            try{
              await api('groups','PUT',{platform:'telegram',group_id:gid,mode:modeSel.value});
              groupWriteGen++;
              currentMode=modeSel.value;
              const item=lastGroupsItems.find(g=>String(g.platform).toLowerCase()==='telegram'&&String(g.group_id)===gid);
              if(item)item.mode=currentMode;
              else lastGroupsItems.push({platform:'telegram',group_id:gid,mode:currentMode});
              notice('Telegram 群 '+gid+' 触发策略已保存');
            }catch(error){modeSel.value=prev;throw error;}
          });
        });

        const actKey='telegram:'+gid;
        const replyTh=lastFilterData?.config?.reply_threshold;
        const presets=lastFilterData?.presets||{};
        let currentAct=(lastFilterData?.config?.group_activity||{})[actKey]||'';
        const actSel=el('select',undefined,'table-select');
        actSel.dataset.tgPolicy='activity';
        actSel.dataset.saveImmediately='1';
        actSel.setAttribute('aria-label','Telegram 群 '+gid+' 自由插话活跃度');
        for(const [value,label] of Object.entries({
          '':'跟随全局'+(replyTh!=null?' '+replyTh:''),
          quiet:'安静'+(presets.quiet!=null?' '+presets.quiet:''),
          natural:'自然'+(presets.natural!=null?' '+presets.natural:''),
          active:'活跃'+(presets.active!=null?' '+presets.active:'')
        })){
          const o=el('option',label);o.value=value;actSel.append(o);
        }
        actSel.value=currentAct;
        actSel.addEventListener('input',e=>e.stopPropagation?.());
        actSel.addEventListener('change',e=>{
          e.stopPropagation?.();
          const prev=currentAct;
          busy(actSel,async()=>{
            try{
              await api('filter/group-activity','POST',{platform:'telegram',group_id:gid,preset:actSel.value||null});
              groupWriteGen++;
              currentAct=actSel.value;
              if(lastFilterData?.config?.group_activity){
                if(currentAct)lastFilterData.config.group_activity[actKey]=currentAct;
                else delete lastFilterData.config.group_activity[actKey];
              }
              notice('Telegram 群 '+gid+' 活跃度已保存并立即生效');
            }catch(error){actSel.value=prev;throw error;}
          });
        });
        for(const select of [modeSel,actSel]){
          select.dataset.tgPolicyKey=gid+':'+select.dataset.tgPolicy;
          controls.append(pendingPolicies.get(select.dataset.tgPolicyKey)||select);
        }
      }else{
        controls.append(el('small','保存后可调触发策略与活跃度','muted'));
      }
      main.append(controls);
      const rmBtn=el('button','删除','danger');
      rmBtn.type='button';
      rmBtn.addEventListener('click',()=>{
        tgSocialDraft.allowed_groups=tgSocialDraft.allowed_groups.filter(id=>id!==gid);
        tgSocialDraft.proactive_groups=tgSocialDraft.proactive_groups.filter(id=>id!==gid);
        renderTelegramSocialLists();
        syncTgListsDirty();
      });
      row.append(main,rmBtn);
      return row;
    }));
  }

  const usersBox=$('tg-users-list');
  if(!draft.allowed_users.length){
    usersBox.replaceChildren(el('p','暂未添加 Telegram 白名单私聊用户。','empty-state'));
  }else{
    usersBox.replaceChildren(...draft.allowed_users.map(uid=>{
      const row=el('div',undefined,'tg-item-row');
      const main=el('div',undefined,'tg-item-main');
      main.append(pill('私聊白名单','muted'),el('code',uid,'code-mono'));
      const rmBtn=el('button','删除','danger');
      rmBtn.type='button';
      rmBtn.addEventListener('click',()=>{
        tgSocialDraft.allowed_users=tgSocialDraft.allowed_users.filter(id=>id!==uid);
        renderTelegramSocialLists();
        syncTgListsDirty();
      });
      row.append(main,rmBtn);
      return row;
    }));
  }
  updateTgPrivateModeHint();
}
function showTgDraft(draft,groupInput='',userInput=''){
  tgSocialDraft=normalizeTgDraft(draft);
  $('tg-group-input').value=groupInput;
  $('tg-user-input').value=userInput;
  $('tg-private-mode').value=tgSocialDraft.private_mode;
  $('tg-memory-mirror').checked=tgSocialDraft.memory_mirror_enabled;
  renderTelegramSocialLists();
}
function resetTgDraft(){
  tgDiscardGeneration++;
  tgReadBase=null;
  showTgDraft(tgSocialState?.config);
}
function readTgDraft(){
  return normalizeTgDraft({
    ...tgSocialDraft,
    private_mode:$('tg-private-mode').value,
    memory_mirror_enabled:$('tg-memory-mirror').checked
  });
}
function captureTgEdit(){
  return {draft:readTgDraft(),discard:tgDiscardGeneration,group:$('tg-group-input').value,user:$('tg-user-input').value};
}
function tgPushWarning(reset){
  return '在线插件尚未确认生效，请'+(reset?'再次恢复默认':'重新保存')+'或让插件重连';
}
function renderTelegramSocialConfig(d,started){
  if(!d||typeof d!=='object')return;
  // 只把请求发出后用户实际改动的部分叠到服务端结果上，不能用旧名单覆盖远端新增或删除的授权。
  const current=captureTgEdit();
  const sameDraft=started?.discard===current.discard;
  const before=sameDraft?started.draft:normalizeTgDraft(tgSocialState?.config);
  const groupInput=sameDraft&&current.group===started.group?'':current.group;
  const userInput=sameDraft&&current.user===started.user?'':current.user;
  tgSocialState=d;
  showTgDraft(d.config);
  const botHandle=d.bot_username?('@'+String(d.bot_username).replace(/^@+/,'')):(d.bot_id?('Bot '+d.bot_id):'Bot 未上报');
  const isAdminSource=d.source==='admin';
  $('tg-status-pills').replaceChildren(
    d.online?pill('在线','ok'):pill('离线','warn'),
    pill(botHandle,'tg'),
    d.owner_configured===false?pill('Owner 未绑定','warn'):
      d.owner_bot_matches===true?pill('内核 Owner 已绑定','ok'):
      d.owner_bot_matches===false?pill('绑定 Bot 不匹配','warn'):pill('Owner 绑定待核对','warn'),
    pill(isAdminSource?'控制台覆盖':'环境变量',isAdminSource?'paid':'muted')
  );
  const metaParts=[
    '插件：'+(d.plugin_id||'telegram'),
    d.bot_id?('Bot ID：'+d.bot_id):'',
    d.plugin_contact_configured&&!d.owner_configured?'插件已配置本地联系人，仅有普通会话权限':'',
    d.owner_bot_matches&&d.plugin_contact_configured===false?'插件未配置本地联系人':'',
    '授权群 '+tgSocialDraft.allowed_groups.length+' 个（主动冒泡 '+tgSocialDraft.proactive_groups.length+' 个）',
    d.online&&d.pushed===false?tgPushWarning(!isAdminSource):
      d.online?'保存后将实时热推送至在线插件':'插件当前离线，保存后将于下次重连自动下发'
  ].filter(Boolean);
  text('tg-status-meta',metaParts.join(' · '));

  const caps=Array.isArray(d.capabilities)?d.capabilities.filter(Boolean):[];
  if(caps.length){
    $('tg-capabilities-row').replaceChildren(
      el('small','已启用能力：','muted'),
      ...caps.map(cap=>pill(TG_CAP_LABELS[cap]||String(cap),'free'))
    );
  }else{
    $('tg-capabilities-row').replaceChildren(el('small','已启用能力：暂未上报（插件连线后自动刷新）','muted'));
  }

  text('tg-env-defaults',JSON.stringify(d.environment||{},null,2));
  setButtonDisabled($('tg-save-config'),tgWriting);
  setButtonDisabled($('tg-reset-config'),tgWriting);
  clearDirty('tg-config-form');
  if(!started||(!groupInput&&!userInput&&JSON.stringify(current.draft)===JSON.stringify(before)))return;
  const next={...tgSocialDraft};
  for(const key of ['allowed_groups','allowed_users','proactive_groups']){
    const retained=next[key].filter(id=>!before[key].includes(id)||current.draft[key].includes(id));
    next[key]=retained.concat(current.draft[key].filter(id=>!before[key].includes(id)));
  }
  for(const key of ['private_mode','memory_mirror_enabled']){
    if(current.draft[key]!==before[key])next[key]=current.draft[key];
  }
  showTgDraft(next,groupInput,userInput);
  syncTgListsDirty();
}
async function telegramSocialConfig(){
  if(tgWriting)return;
  // 连续读取失败时，始终以第一次读取前的草稿为基准，合并这期间的新修改。
  const generation=++tgReadGeneration,started=tgReadBase??captureTgEdit();
  tgReadBase=started;
  setButtonDisabled($('tg-save-config'),true);
  setButtonDisabled($('tg-reset-config'),true);
  try{
    const d=await api('social-chat/telegram/config');
    if(!App.core.token||generation!==tgReadGeneration)return;
    renderTelegramSocialConfig(d,started);
    tgReadBase=null;
  }catch(err){
    if(err?.name==='AbortError'||!App.core.token){
      if(generation===tgReadGeneration)tgReadBase=null;
      throw err;
    }
    if(generation!==tgReadGeneration)return;
    $('tg-status-pills').replaceChildren(pill('暂不可用','muted'));
    const message='无法读取 Telegram 热配置。'+(err?.message||'后端暂未启用接口')+
      '。请点击「刷新状态」重试，当前草稿会保留。';
    text('tg-status-meta',message);
    $('tg-capabilities-row').replaceChildren();
    throw Error(message);
  }
}
function tgPendingNote(){
  return isFormDirty('tg-config-form')?'。请求期间的新修改仍未保存。':'';
}
async function writeTgConfig(method){
  const started=captureTgEdit();
  tgWriting=true;
  tgReadGeneration++;
  setButtonDisabled($('tg-refresh'),true);
  setButtonDisabled($('tg-save-config'),true);
  setButtonDisabled($('tg-reset-config'),true);
  try{
    const res=await api('social-chat/telegram/config',method,method==='PUT'?started.draft:undefined);
    renderTelegramSocialConfig(res,started);
    tgReadBase=null;
    const reset=method==='DELETE';
    const saved=reset?'后台已恢复 Telegram .env 默认配置':'Telegram 配置已保存至后台';
    const pending=res?.online===true&&!res.pushed;
    const pushed=res?.pushed?'，已实时热推送至在线插件':
      pending?'，'+tgPushWarning(reset):
      '，插件离线，将在重连时同步';
    try{
      await groups();
    }catch(err){
      if(err?.name==='AbortError'||!App.core.token)throw err;
      notice(saved+pushed+'。群策略列表刷新失败，请刷新状态'+tgPendingNote(),true);
      return;
    }
    notice(saved+pushed+tgPendingNote(),pending);
  }finally{
    tgWriting=false;
    setButtonDisabled($('tg-refresh'),false);
    setButtonDisabled($('tg-save-config'),!tgSocialState);
    setButtonDisabled($('tg-reset-config'),!tgSocialState);
  }
}
function addTgGroupFromInput(){
  if(!tgSocialDraft)tgSocialDraft=normalizeTgDraft(null);
  const gid=$('tg-group-input').value.trim();
  if(!TG_ID_RE.test(gid))throw Error('Telegram 群号须为 1–24 位数字或负数 ID（例如 -1001234567890）');
  if(tgSocialDraft.allowed_groups.includes(gid))throw Error('该 Telegram 群号已在列表中');
  if(tgSocialDraft.allowed_groups.length>=100)throw Error('授权群号最多配置 100 项');
  tgSocialDraft.allowed_groups=[...tgSocialDraft.allowed_groups,gid];
  $('tg-group-input').value='';
  renderTelegramSocialLists();
  syncTgListsDirty();
}
function addTgUserFromInput(){
  if(!tgSocialDraft)tgSocialDraft=normalizeTgDraft(null);
  const uid=$('tg-user-input').value.trim();
  if(!TG_USER_ID_RE.test(uid))throw Error('Telegram 用户 ID 须为 1–24 位正整数（不含前导零与负号）');
  if(tgSocialDraft.allowed_users.includes(uid))throw Error('该 Telegram 用户 ID 已在列表中');
  if(tgSocialDraft.allowed_users.length>=100)throw Error('白名单私聊用户最多配置 100 项');
  tgSocialDraft.allowed_users=[...tgSocialDraft.allowed_users,uid];
  $('tg-user-input').value='';
  renderTelegramSocialLists();
  syncTgListsDirty();
}
$('tg-add-group').addEventListener('click',()=>{try{addTgGroupFromInput();}catch(err){notice(err.message,true);}});
$('tg-add-user').addEventListener('click',()=>{try{addTgUserFromInput();}catch(err){notice(err.message,true);}});
$('tg-group-input').addEventListener('keydown',e=>{
  if(e.key==='Enter'){e.preventDefault();try{addTgGroupFromInput();}catch(err){notice(err.message,true);}}
});
$('tg-user-input').addEventListener('keydown',e=>{
  if(e.key==='Enter'){e.preventDefault();try{addTgUserFromInput();}catch(err){notice(err.message,true);}}
});
$('tg-private-mode').addEventListener('change',()=>{
  if(!tgSocialDraft)tgSocialDraft=normalizeTgDraft(null);
  tgSocialDraft.private_mode=$('tg-private-mode').value==='owner_and_allowlist'?'owner_and_allowlist':'owner_only';
  updateTgPrivateModeHint();
});
$('tg-memory-mirror').addEventListener('change',()=>{
  if(!tgSocialDraft)tgSocialDraft=normalizeTgDraft(null);
  tgSocialDraft.memory_mirror_enabled=$('tg-memory-mirror').checked;
});
$('tg-refresh').addEventListener('click',e=>busy(e.target,async()=>{
  if(tgReadBase){
    await Promise.all([telegramSocialConfig(),groups()]);
  }else{
    if(!(await confirmDiscardTabChanges('telegram','刷新 Telegram 配置')))return;
    if(typeof App.views.telegramTab==='function')await App.views.telegramTab();
    else await Promise.all([telegramSocialConfig(),groups()]);
  }
  const pending=tgSocialState?.online===true&&tgSocialState.pushed===false;
  notice((pending?tgPushWarning(tgSocialState.source!=='admin'):'已刷新 Telegram 渠道状态与群策略')+tgPendingNote(),pending);
}));
bindFormSubmit('tg-config-form','tg-save-config',async()=>{
  for(const [id,label] of [['tg-group-input','添加群号'],['tg-user-input','添加用户']]){
    if($(id).value.trim()){
      $(id).focus();
      throw Error('输入的 ID 尚未加入名单，请先点击「'+label+'」或清空输入框再保存。');
    }
  }
  await writeTgConfig('PUT');
});
$('tg-reset-config').addEventListener('click',e=>busy(e.target,async()=>{
  if(!(await confirmDialog('移除后台保存的 Telegram 渠道覆盖配置，恢复为环境变量（.env）默认值？',{danger:true,confirmLabel:'恢复 .env 默认'})))return;
  await writeTgConfig('DELETE');
}));

function botThresholdLabel(custom,effective){const val=Number(effective??0.85);return (val>=1?'1.00（完全屏蔽）':val.toFixed(2))+(custom!=null?' · 专属覆盖':' · 跟随全局');}
function botThresholdControl(uid,custom,effective,after){
  const wrap=el('div',undefined,'row'),inp=el('input');
  inp.type='number';inp.min='0.01';inp.max='1';inp.step='0.01';inp.value=String(custom??effective??0.85);
  inp.className='bot-th-input';inp.setAttribute('aria-label','Bot '+uid+' 阈值');
  wrap.append(inp,button('保存阈值',async()=>{const v=parseBotThreshold(inp.value);await api('bots','PUT',{user_id:uid,action:'threshold',threshold:v});await after();notice('Bot '+uid+' 回复阈值已更新为 '+v.toFixed(2));}));
  if(custom!=null)wrap.append(button('跟随全局',async()=>{await api('bots','PUT',{user_id:uid,action:'threshold',threshold:null});await after();notice('Bot '+uid+' 已恢复跟随全局阈值');}));
  else if(Number(effective)<1)wrap.append(button('设为 1.00',async()=>{await api('bots','PUT',{user_id:uid,action:'threshold',threshold:1});await after();notice('Bot '+uid+' 已设为 1.00 完全屏蔽');}));
  return wrap;
}
function formatBotCooldown(groups){
  if(!Array.isArray(groups)||!groups.length)return '无冷却';
  return groups.map(g=>g.group_id+': '+(g.used??0)+' / '+(g.max_turns??2)+'轮'+(g.is_target?' · 当前目标':' · 本群共用额度')+(g.cooldown_seconds?' · 冷却 '+g.cooldown_seconds+'s':' · 窗口剩余 '+g.window_seconds+'s')).join('；');
}
async function syncActiveAdmissionOrBots(){
  await admission();
}

let admissionState=null;
const admissionLists=[['allowed_groups','admission-groups','QQ群号'],['allowed_users','admission-users','好友 QQ']];
async function admission(opts={}){
  const [d,botRows]=await Promise.all([api('admission'),api('bots').catch(err=>{if(err?.name==='AbortError')throw err;return[];})]);
  if(!App.core.token)return;
  admissionState=d;const c=d.config;
  const botGroupsById=new Map((Array.isArray(botRows)?botRows:[]).map(b=>[String(b.user_id),Array.isArray(b.groups)?b.groups:[]]));
  $('admission-private-mode').value=c.private_mode;
  if(opts.forceThreshold||!isFormDirty('admission-bot-threshold-form')){
    $('admission-bot-threshold').value=c.bot_reply_threshold??0.85;
    clearDirty('admission-bot-threshold-form');
  }
  text('admission-source',d.source==='admin'?'当前名单来自 SQLite 后台配置':'当前名单来自本次启动时的 .env');
  text('admission-owner','Owner（固定保留）：'+(d.owner_qq_id||'尚未配置')+' · 机器人自身：'+d.onebot_self_id);
  text('admission-group-scope','群白名单仅决定群准入：该群所有非黑名单成员均可按群互动策略交流，不受私聊用户白名单限制。私聊仍单独按下方「私聊准入」的模式与好友名单判断。');
  text('admission-environment',JSON.stringify(d.environment,null,2));
  for(const [key,id,label] of admissionLists){
    table(id,[label,'操作'],c[key].map(value=>[value,button('移除',async()=>{
      if(!(await confirmDialog('确认从白名单移除 '+value+'？',{danger:true,confirmLabel:'移除'})))return;
      await api('admission/change','POST',{list:key,action:'remove',id:value});
      await admission();
      notice('名单已更新，立即生效');
    },'danger')]));
  }
  table('admission-bots',['外部 Bot QQ','当前生效阈值','专属阈值调整','群冷却','操作'],c.ignored_bot_ids.map(uid=>{
    const custom=c.bot_reply_thresholds?.[uid],effective=custom??c.bot_reply_threshold??0.85;
    return[uid,botThresholdLabel(custom,effective),botThresholdControl(uid,custom,effective,syncActiveAdmissionOrBots),formatBotCooldown(botGroupsById.get(String(uid))),button('移除',async()=>{
      if(!(await confirmDialog('确认移出外部 Bot '+uid+'？移出后将按普通成员策略处理。',{danger:true,confirmLabel:'移除'})))return;
      await api('admission/change','POST',{list:'ignored_bot_ids',action:'remove',id:uid});
      await admission();
      notice('已移除外部 Bot '+uid);
    },'danger')];
  }));
}
$('refresh-admission').addEventListener('click',e=>busy(e.target,async()=>{
  if(!(await confirmDiscardTabChanges('admission','刷新名单')))return;
  await admission({forceThreshold:true});
}));
bindFormSubmit('admission-bot-threshold-form',async()=>{const v=parseBotThreshold($('admission-bot-threshold').value);await api('bots/thresholds','PUT',{bot_reply_threshold:v});await admission({forceThreshold:true});notice('默认 Bot 回复阈值已保存为 '+v.toFixed(2));});
$('admission-bot-hardblock').addEventListener('click',e=>busy(e.target,async()=>{await api('bots/thresholds','PUT',{bot_reply_threshold:1});await admission({forceThreshold:true});notice('默认 Bot 回复阈值已设为 1.00（0 Token 完全屏蔽）');}));
for(const [form,input,key] of [['admission-groups-form','admission-group-id','allowed_groups'],['admission-users-form','admission-user-id','allowed_users'],['admission-bots-form','admission-bot-id','ignored_bot_ids']]){
  bindFormSubmit(form,async()=>{
    const id=$(input).value.trim();
    if(!/^[1-9][0-9]{0,19}$/.test(id))throw Error('请填写不含前导零的纯数字 QQ / 群号');
    if(admissionState?.config[key].includes(id))throw Error('该号码已在名单中，请勿重复添加');
    if(key!=='allowed_groups'&&[admissionState?.owner_qq_id,admissionState?.onebot_self_id].includes(id))throw Error('Owner 和机器人自身是受保护身份');
    if(key==='ignored_bot_ids'){const th=parseBotThreshold($('admission-bot-custom-threshold').value,true);await api('bots','PUT',{user_id:id,action:'add',threshold:th});$('admission-bot-custom-threshold').value='';}
    else{await api('admission/change','POST',{list:key,action:'add',id});}
    $(input).value='';
    await admission();
    notice('名单已保存，立即生效');
  });
}
$('admission-private-mode').addEventListener('change',e=>{
  const sel=e.target;
  const mode=sel.value;
  const prevMode=admissionState?.config?.private_mode||(mode==='owner_and_allowlist'?'owner_only':'owner_and_allowlist');
  busy(sel,async()=>{
    if(mode==='owner_and_allowlist'&&prevMode!=='owner_and_allowlist'){
      const ok=await confirmDialog(
        '切换为「Owner + 指定白名单好友私聊」将放宽私聊准入，白名单内的好友均可私聊机器人（仅使用公开人设与独立会话）。确定放宽私聊准入？',
        {title:'放宽私聊准入？',danger:true,confirmLabel:'确认放宽'}
      );
      if(!ok){sel.value=prevMode;return;}
    }
    try{
      const current=(await api('admission')).config;
      await api('admission','PUT',{...current,private_mode:mode});
      await admission();
      notice('私聊准入模式已更新');
    }catch(err){
      sel.value=prevMode;
      throw err;
    }
  });
});
$('reset-admission').addEventListener('click',e=>busy(e.target,async()=>{
  if(!(await confirmDialog('恢复本次启动时 .env 中的群、好友、外部 Bot 名单和回复阈值？',{danger:true,confirmLabel:'恢复默认'})))return;
  await api('admission','DELETE');await admission({forceThreshold:true});notice('已恢复 .env 初始名单，立即生效');
}));

const compressionFields={group:['messages','chars','keep','min_chars','max_messages'],private:['messages','chars','keep']};
const compressionFieldSpecs={
  messages:['条数触发线',2,500],
  chars:['字符触发线',1,64000],
  keep:['压缩后保留条数',1,499],
  min_chars:['按条数触发所需最少字符',0,64000],
  max_messages:['短消息最多暂缓条数',2,500]
};
function failCompressionField(inputId,msg){
  const node=$(inputId);
  if(inputId.startsWith('group-')||inputId.startsWith('private-')){
    const fold=$('memory-fold-legacy');
    if(fold)fold.open=true;
  }
  if(node){
    App.core.openEnclosingDetails?.(node);
    node.focus?.();
  }
  throw Error(msg);
}
async function unifiedMemory(){
  const pillsBox=$('unified-memory-pills');
  const sumEl=$('unified-memory-summary');
  const actBox=$('unified-memory-activity');
  if(!pillsBox||!sumEl||!actBox)return;
  try{
    const d=await api('memory/unified');
    if(!App.core.token)return;
    if(!d.enabled){
      pillsBox.replaceChildren(pill('本地独立 SQLite 模式','muted'));
      text('unified-memory-summary','未配置 HAKIMI_MEMORY_URL：当前运行本地 Zone 2/1/0 SQLite 模式。');
      actBox.replaceChildren();
      return;
    }
    const z=d.zones||{};
    const p=d.pipeline||{};
    const o=d.owner||{};
    pillsBox.replaceChildren(...[
      d.healthy?pill('中枢在线','ok'):pill(d.circuit_open?'熔断降级中':'暂不可达','warn'),
      z.owner?.configured?pill('Zone 2 Owner 已接入','ok'):pill('Zone 2 未配置','muted'),
      z.session?.configured?pill('Zone 1 会话已接入','ok'):pill('Zone 1 未配置','muted'),
      z.world?.configured?pill('Zone 0 世界已接入','ok'):pill('Zone 0 未配置','muted'),
      p.summarizer_backend?pill('摘要后端 '+p.summarizer_backend,'free'):null
    ].filter(Boolean));
    const retired=[];
    if(d.legacy_retired?.owner_cloud_memory)retired.push('旧云盘只读桥');
    if(d.legacy_retired?.surf_mirror)retired.push('SurfMirror 推送');
    const parts=[
      d.url?('地址：'+d.url):'',
      o.events_total!=null?('Layer 0 原话 '+o.events_total+' 条（活跃 '+(o.events_active??0)+'）'):'',
      o.episodes_count!=null?('归档批 '+o.episodes_count):'',
      o.active_entries!=null?('语义事实 '+o.active_entries+' 条'):'',
      retired.length?('已停用旧桥：'+retired.join(' / ')):''
    ].filter(Boolean);
    text('unified-memory-summary',parts.join(' · ')||'已连接统一记忆中枢');
    const acts=d.client_activity&&typeof d.client_activity==='object'?Object.entries(d.client_activity):[];
    if(acts.length){
      table('unified-memory-activity',['客户端来源','最近活跃时间','标签'],acts.map(([k,v])=>[
        el('code',k,'code-mono'),
        v?.latest_iso||dateTime(v?.latest_timestamp),
        v?.latest_tag||'—'
      ]));
    }else{
      actBox.replaceChildren();
    }
  }catch(err){
    if(err?.name==='AbortError'||!App.core.token)return;
    pillsBox.replaceChildren(pill('状态读取失败','warn'));
    text('unified-memory-summary',err?.message||'无法读取统一记忆中枢状态');
    actBox.replaceChildren();
  }
}
$('refresh-unified-memory')?.addEventListener('click',e=>busy(e.target,async()=>{await unifiedMemory();notice('已刷新统一记忆中枢状态');}));
async function compression(opts={}){
  const d=await api('compression');if(!App.core.token)return;
  const c=d.config;
  if(opts.force||!isFormDirty('compression-form')){
    $('compression-enabled').checked=c.enabled;
    $('compression-high-tokens').value=c.history_high_tokens??d.history_high_tokens_estimate;
    for(const [kind,fields] of Object.entries(compressionFields))for(const name of fields)$(kind+'-'+name).value=c[kind][name];
    clearDirty('compression-form');
  }
  text('compression-source',d.source==='admin'?'当前使用 SQLite 热配置（优先于 .env）':'当前使用启动时的 .env / 默认配置');
  text('compression-summary',d.history_strategy==='prefix_half'?'当前：追加历史，估算超过 '+(c.history_high_tokens??d.history_high_tokens_estimate)+' Token 或 '+d.history_max_bytes+' 字节时整批折半。半价双轨归档使用 medium；手动提炼只做快照，不裁切活跃历史。下列条数设置仅用于兼容模式。':'群聊：'+c.group.messages+' 条或 ≥'+c.group.chars+' 字；不足 '+c.group.min_chars+' 字且少于 '+c.group.max_messages+' 条时暂缓条数触发，保留 '+c.group.keep+' 条。私聊：'+c.private.messages+' 条或 ≥'+c.private.chars+' 字，保留 '+c.private.keep+' 条。');
}
function formatSessionMemorySummary(s){if(!s.enabled)return s.recent_count+' 条 · 记忆已关闭';if(s.dual_ready||(s.dual_entries_count??0)>0)return '热窗口 '+s.recent_count+' 条 · 双轨 '+(s.dual_entries_count??0)+' 条（'+(s.dual_chars??0)+' 字）';return '热窗口 '+s.recent_count+' 条 · 旧摘要 '+s.summary_chars+' 字';}
function flexRetryText(retry){
  if(!retry)return '';
  const when=dateTime(retry.next_retry_at);
  const schedule=retry.next_retry_at*1000>Date.now()?'下次重试 '+when:'已到重试时间 '+when+'，等待调度';
  return 'Flex 容量繁忙，等待重试 · '+retry.slices+' 段 · 第 '+retry.retry_number+' 次 · '+schedule;
}
async function sessions(){
  table('sessions',['会话','热窗口 / 长期记忆','归档状态','操作'],(await api('sessions')).map(s=>[
    el('div',[formatPlatformBadge(s.platform),el('code',s.kind+':'+s.conversation_id,'code-mono')],'platform-cell'),formatSessionMemorySummary(s),
    [flexRetryText(s.flex_retry),s.archive_unconfirmed_slices?'归档结果未确认，已暂停自动重试 · '+s.archive_unconfirmed_slices+' 段':'',
      s.archive_failed_slices?'最终失败 '+s.archive_failed_slices+' 段':''].filter(Boolean).join(' / ')||'—',
    button('查看与管理',()=>openSession(s))
  ]));
}
async function openSession(s){
  App.core.session=s;const d=await api('sessions/'+s.id);App.core.session.version=d.version;
  text('session-title',(s.platform?s.platform+' · ':'')+s.kind+':'+s.conversation_id);
  text('session-info','热窗口 '+d.recent_count+' 条 · 记忆'+(d.enabled?'开启':'关闭')+(d.dual_ready?' · 双轨已接管（有效 '+(d.dual_entries_count??0)+' 条 / '+(d.dual_chars??0)+' 字）':''));
  $('summary-text').value=d.rolling_summary;
  $('summary-text').placeholder=d.dual_ready?'当前会话已升级为下方「双轨记忆治理」，旧版单体滚动摘要已停用（此处为空属正常状态）':'暂无旧版滚动摘要';
  $('save-summary').disabled=!!d.dual_ready;$('summary-text').readOnly=!!d.dual_ready;
  await dualMemory();
  if(!$('session-dialog').open)$('session-dialog').showModal();
}
function formatCompressOutcome(v){
  if(v?.reason==='flex_capacity_busy')return 'Flex 容量繁忙，下次重试 '+dateTime(v.next_retry_at);
  if(v?.reason==='flex_capacity_exhausted')return 'Flex 归档最终失败，已用完重试';
  return '压缩结果：'+(v?.status||'ok');
}
let memoryView=null;
async function dualMemory(){
  const cur=App.core.session;
  const d=await api('sessions/'+cur.id+'/memory/search','POST',{query:$('memory-query').value});
  memoryView=d;cur.version=d.version;
  const jobNames={pending:'待提炼',attempted:'提炼中',unconfirmed:'归档结果未确认，已暂停自动重试',done:'已归档',failed:'最终失败'};
  const jobEntries=Object.entries(d.jobs||{});
  const jobText=jobEntries.length?jobEntries.map(([k,v])=>(jobNames[k]||k)+':'+v).join(' / '):'无积压切片';
  const stateText=(d.ready?'双轨已就绪':'兼容旧摘要，等待首次提炼')+' · 版本 '+d.version+' · 归档 '+jobText+(d.flex_retry?' · '+flexRetryText(d.flex_retry):'');
  const failedCount=Number(d.jobs?.failed||0);
  if(failedCount>0){
    const retryBtn=button('重试失败切片（'+failedCount+'）',async()=>{
      if(!(await confirmDialog(
        '将重新排队 '+failedCount+' 个最终失败的归档切片并立即触发一次压缩提炼（消耗记忆预算）。确定重试？',
        {title:'重试失败归档切片？',confirmLabel:'确认重试'}
      )))return;
      const v=await api('sessions/'+cur.id+'/compress','POST',{retry_failed:true},{timeout:0});
      const requeued=Number(v?.requeued_failed??0);
      notice('已重新排队 '+requeued+' 个失败切片 · '+formatCompressOutcome(v));
      await openSession(cur);
      await sessions();
    },'secondary');
    retryBtn.dataset.retryFailedSlices='1';
    $('memory-state').replaceChildren(el('span',stateText+' '),retryBtn);
  }else{
    text('memory-state',stateText);
  }
  table('memory-entries',['条目 / 类型','正文','状态','操作'],d.entries.map(v=>{
    const actions=el('div',undefined,'row');
    if(!v.deleted)actions.append(button('编辑',async()=>{
      const modalTa=$('modal-textarea');
      let value=null;
      try{
        if(modalTa){modalTa.maxLength=500;modalTa.setAttribute('maxlength','500');}
        value=await promptDialog('编辑记忆正文',{
          message:'条目：'+v.id+' / '+v.kind,
          hint:'保存后将经过 source 安全筛查并自动设为人工保护锁定（最多 500 字）。',
          defaultValue:v.text,
          multiline:true,
          maxLength:500,
          placeholder:'输入记忆正文（最多 500 字）…',
          confirmLabel:'保存修改'
        });
      }finally{
        if(modalTa){modalTa.removeAttribute('maxlength');if('maxLength' in modalTa)modalTa.maxLength=-1;}
      }
      if(value===null)return;
      if(value.length>500)throw Error('记忆正文不能超过 500 字（当前 '+value.length+' 字）');
      let expires=v.expires;
      if(v.slot==='state'){
        const nowSec=Date.now()/1000;
        const remDays=v.expires&&Number(v.expires)>nowSec
          ?Math.min(14,Math.max(1,Math.round((Number(v.expires)-nowSec)/86400)))
          :3;
        const rawDays=await promptDialog('短期状态有效天数',{
          message:'请设置此短期状态条目的有效天数（1–14 的整数）。',
          defaultValue:String(remDays),
          placeholder:'1–14',
          confirmLabel:'确定'
        });
        if(rawDays===null)return;
        const days=Number(rawDays.trim());
        if(!Number.isInteger(days)||days<1||days>14)throw Error('有效天数需为 1–14');
        expires=Date.now()/1000+days*86400;
      }
      await memoryChange(v,'edit',value,expires);
    }));
    if(!v.deleted)actions.append(button('擦除',async()=>{
      if(await confirmDialog('擦除此条记忆并保留保护墓碑？',{danger:true,confirmLabel:'擦除'})){
        await memoryChange(v,'delete');
      }
    },'danger'));
    if(v.locked)actions.append(button('解锁',async()=>{
      if(await confirmDialog('解锁后允许后续新批次提炼更新这条记忆，确定解锁？',{confirmLabel:'解锁'})){
        await memoryChange(v,'unlock');
      }
    }));
    return[v.id+' / '+v.kind,v.deleted?'已擦除':v.text,(v.deleted?'墓碑 · ':'')+(v.locked?'人工保护':'自动更新')+(v.expires?' · 到期 '+dateTime(v.expires):''),actions];
  }));
  $('memory-mirror').hidden=cur.kind!=='group';
  $('memory-mirror-enabled').checked=!!d.mirror_enabled;
  text('memory-mirror-state','最近同步 '+dateTime(d.mirror.last_success)+(d.mirror.last_error?' · '+d.mirror.last_error:''));
}
async function memoryChange(v,action,value='',expires=0){await api('sessions/'+App.core.session.id+'/memory','PUT',{id:v.id,version:memoryView.version,action,text:value,expires});await dualMemory();notice('记忆修改已生效');}
$('memory-search').addEventListener('click',e=>busy(e.target,dualMemory));
$('memory-mirror-save').addEventListener('click',e=>busy(e.target,async()=>{await api('sessions/'+App.core.session.id+'/memory/mirror','PUT',{enabled:$('memory-mirror-enabled').checked,version:memoryView.version});await dualMemory();notice('镜像开关已保存');}));
for(const direction of ['push','pull'])$('memory-'+direction).addEventListener('click',e=>busy(e.target,async()=>{
  if(direction==='pull'&&!(await confirmDialog(
    '将从云端拉取人工修订的群档案并合并回本地，可能覆盖当前本地群档案中的未锁定条目。确定继续？',
    {title:'拉取人工修订群档案？',danger:true,confirmLabel:'确认拉取'}
  )))return;
  const d=await api('sessions/'+App.core.session.id+'/memory/'+direction,'POST',undefined,{timeout:60000});
  await dualMemory();
  notice('群档案同步：'+d.status);
}));
$('refresh-sessions').addEventListener('click',e=>busy(e.target,sessions));
bindFormSubmit('compression-form',async()=>{
  const ht=Number($('compression-high-tokens').value);
  if(!Number.isInteger(ht)||ht<1000||ht>40000)failCompressionField('compression-high-tokens','热历史折半阈值须为 1000～40000 的整数');
  const c={enabled:$('compression-enabled').checked,history_high_tokens:ht};
  for(const [kind,fields] of Object.entries(compressionFields)){
    const scopeLabel=kind==='group'?'群聊':'私聊';
    c[kind]={};
    for(const name of fields){
      const [label,min,max]=compressionFieldSpecs[name];
      const v=Number($(kind+'-'+name).value);
      if(!Number.isInteger(v)||v<min||v>max)failCompressionField(kind+'-'+name,scopeLabel+'「'+label+'」须为 '+min+'～'+max+' 的整数');
      c[kind][name]=v;
    }
  }
  if(c.group.keep>=c.group.messages)failCompressionField('group-keep','群聊「压缩后保留条数」必须小于「条数触发线」');
  if(c.group.max_messages<c.group.messages)failCompressionField('group-max_messages','群聊「短消息最多暂缓条数」不能小于「条数触发线」');
  if(c.group.min_chars>c.group.chars)failCompressionField('group-min_chars','群聊「按条数触发所需最少字符」不能大于「字符触发线」');
  if(c.private.keep>=c.private.messages)failCompressionField('private-keep','私聊「压缩后保留条数」必须小于「条数触发线」');
  await api('compression','PUT',c);
  await compression({force:true});
  notice('压缩参数已保存并立即生效');
});
$('reset-compression').addEventListener('click',e=>busy(e.target,async()=>{
  if(!(await confirmDialog('移除后台覆盖值，恢复本次启动读取的 .env 压缩配置？',{danger:true,confirmLabel:'恢复默认'})))return;
  await api('compression','DELETE');await compression({force:true});notice('已恢复启动时的环境配置');
}));
$('save-summary').addEventListener('click',e=>busy(e.target,async()=>{const cur=App.core.session;await api('sessions/'+cur.id+'/summary','PUT',{text:$('summary-text').value,version:cur.version});notice('摘要已保存，旧压缩结果已失效');await openSession(cur);await sessions();}));
$('compress-session').addEventListener('click',e=>busy(e.target,async()=>{
  if(!(await confirmDialog(
    '将立即调用模型对此会话执行一次强制压缩 / 双轨提炼（消耗记忆预算）。确定继续？',
    {title:'立即压缩会话？',confirmLabel:'确认压缩'}
  )))return;
  const cur=App.core.session;
  const v=await api('sessions/'+cur.id+'/compress','POST',undefined,{timeout:0});
  notice(formatCompressOutcome(v));
  await openSession(cur);
  await sessions();
}));
$('reset-session').addEventListener('click',e=>busy(e.target,async()=>{
  if(!(await confirmDialog(
    '确定彻底重置此会话？此操作不可撤销：将清空滚动摘要和全部热消息，并一并清除双轨成员画像、编年史、冷史归档切片、关闭云端镜像开关，私聊还会关闭记忆开关。',
    {title:'彻底重置会话？',danger:true,confirmLabel:'彻底重置'}
  )))return;
  const cur=App.core.session;
  await api('sessions/'+cur.id+'/reset','POST');notice('会话已彻底重置');await openSession(cur);await sessions();
}));
$('close-dialog').addEventListener('click',()=>$('session-dialog').close());

async function patrolLimits(){
  const d=await api('patrol-limits');if(!App.core.token)return;
  $('patrol-max-subs').value=d.config.max_subscriptions;
  $('patrol-interval').value=d.config.patrol_interval_seconds;
  text('patrol-limits-source',d.source==='admin'?'当前配额来自后台 SQLite（重启保留）':'当前配额来自本次启动读取的 .env');
  for(const id of ['save-patrol-limits','reset-patrol-limits'])$(id).disabled=false;
  clearDirty('patrol-limits-form');
}
$('refresh-patrol-limits').addEventListener('click',e=>busy(e.target,async()=>{
  if(!(await confirmDiscardTabChanges('patrol','刷新配额')))return;
  await patrolLimits();
}));
bindFormSubmit('patrol-limits-form','save-patrol-limits',async()=>{const maxSubs=Number($('patrol-max-subs').value),interval=Number($('patrol-interval').value);if(!Number.isInteger(maxSubs)||maxSubs<1||maxSubs>50||!Number.isInteger(interval)||interval<900||interval>86400)throw Error('订阅上限须为 1～50，轮询间隔须为 900～86400 秒');await api('patrol-limits','PUT',{max_subscriptions:maxSubs,patrol_interval_seconds:interval});notice('巡逻配额与间隔已保存并立即生效');await Promise.all([patrolLimits(),subscriptions()]);});
$('reset-patrol-limits').addEventListener('click',e=>busy(e.target,async()=>{
  if(!(await confirmDialog('恢复本次启动读取的 .env 订阅上限与轮询间隔？',{danger:true,confirmLabel:'恢复默认'})))return;
  await api('patrol-limits','DELETE');notice('已恢复 .env 巡逻配额与间隔');await Promise.all([patrolLimits(),subscriptions()]);
}));
const subKindLabels={up:'UP 主',live:'直播间'};
async function subscriptions(){
  table('subs',['类型','ID','下次巡逻 / 状态','操作'],(await api('subscriptions')).map(s=>[
    subKindLabels[s.kind]||s.kind,s.uid,
    dateTime(s.next_poll)+(s.kind==='live'?' · '+(({0:'未开播',1:'直播中',2:'轮播'})[s.last_status]??'尚未巡逻'):' '),
    button('删除',async()=>{
      if(!(await confirmDialog('删除此 '+(subKindLabels[s.kind]||s.kind)+' 订阅（'+s.uid+'）？',{danger:true,confirmLabel:'删除'})))return;
      await api('subscriptions/'+s.kind+'/'+encodeURIComponent(s.id),'DELETE');await subscriptions();
    },'danger')
  ]));
}
$('add-sub').addEventListener('click',e=>busy(e.target,async()=>{await api('subscriptions','POST',{kind:$('sub-kind').value,uid:$('sub-uid').value.trim()});$('sub-uid').value='';await subscriptions();}));

const automationNames={
  owner_digest:'巡逻小报',world_morning_plan:'晨间排程',world_revision_plan:'日内修订',bili_watch_result:'B 站批读',dream_chapter:'梦章',
  diary_summary:'日记摘要',world_morning_seed:'晨间愿望',bili_study_note:'研学笔记',bili_draft:'动态草稿',mc_strategy:'MC 策略'
};
let automationRead=0,receiptRead=0;
trackDirty('automation-form','自动化委派');
const fillAutomation=App.core.createConfigLoader('automation-form',[],c=>{
  $('automation-enabled').checked=c.automation_bridge_enabled;
  $('automation-bili').checked=c.bili_patrol_delegate_to_automation;
  $('automation-hours').value=String(c.bili_patrol_fallback_hours);
});
async function automationStatus(){
  const read=++automationRead;
  const view=await api('automation-bridge/status');
  if(!App.core.token||read!==automationRead)return;
  const c=view.config,q=view.delegation||{};
  if(typeof c?.bili_patrol_delegate_to_automation!=='boolean'||!Number.isInteger(c.bili_patrol_fallback_hours)){
    text('automation-state','当前引擎尚未提供委派设置。');
    return;
  }
  fillAutomation(c);
  const state=!view.enabled?'自动化桥已关闭':c.bili_patrol_delegate_to_automation?'自动化桥与 B 站委派已启用':'自动化桥已启用，B 站按原流程巡逻';
  text('automation-state',[state,view.drive_configured?'已配置 Drive':'本地 API',App.core.cfgSourceLabels[c.source]].filter(Boolean).join(' · '));
  const labels={owner_digest:'待用小报',world_morning_plan:'待用排程',world_revision_plan:'日内修订',dream_chapter:'待用梦章',bili_watch_result:'待批读',needs_native_video:'待看原片',bili_expired:'已超时'};
  $('automation-queue').replaceChildren(...Object.entries(labels).map(([k,label])=>
    pill(label+' '+(q[k]??0),q[k]?(k==='bili_expired'?'warn':'ok'):'muted')));
}
async function automationReceipts(){
  const read=++receiptRead,kind=$('automation-kind').value;
  const result=await api('automation-bridge/receipts/query','POST',{limit:8,...(kind?{kind}:{})});
  if(!App.core.token||read!==receiptRead)return;
  const labels={applied:'已验收',skipped:'已略过',rejected:'已拒绝',failed:'处理失败'};
  const details={staged:'已暂存',superseded:'已有更新或已使用',watched:'已看',skipped:'跳过视频',
    needs_native_video:'转交原片分析',bili_candidate_unavailable:'候选已失效',stale_automation_item:'已过期或时间不符',
    invalid_plan_day:'排程日期不符',credential_in_memory:'疑似包含密钥',screen_failed:'筛查失败'};
  const hint=kind==='world_revision_plan'
    ?'已验收的修订会在下次复查时重新核对，清醒时默认约 15 秒后复查。'
    :'小报、晨间排程和梦章按原定时段执行。日内修订在复查行程时生效。';
  text('automation-total','共 '+result.total+' 条，显示最近 '+result.items.length+' 条。'+hint);
  table('automation-receipts',['处理时间','任务','回执','结果','条目 ID'],result.items.map(r=>[
    dateTime(r.processed_at),automationNames[r.kind]||r.kind,
    pill(labels[r.status]||r.status,({applied:'ok',rejected:'warn',failed:'err'})[r.status]),
    details[r.detail]||r.detail||'—',r.item_id
  ]),'暂无收件回执');
}
const refreshAutomation=()=>Promise.all([automationStatus(),automationReceipts()]);
$('automation-refresh').addEventListener('click',e=>busy(e.target,refreshAutomation));
$('automation-kind').addEventListener('change',()=>busy(null,automationReceipts));
bindFormSubmit('automation-form',[$('automation-save')],async()=>{
  const hours=Number($('automation-hours').value);
  if(!Number.isInteger(hours)||hours<1||hours>24)throw Error('B 站等待上限须为 1～24 的整数小时。');
  const saved=App.core.captureFormSave('automation-form');
  automationRead++;
  await api('automation-bridge/config','POST',{
    automation_bridge_enabled:$('automation-enabled').checked,
    bili_patrol_delegate_to_automation:$('automation-bili').checked,bili_patrol_fallback_hours:hours
  });
  if(!App.core.token)return;
  saved();
  notice(isFormDirty('automation-form')?'已保存提交时的设置，新修改仍待保存。':'委派设置已保存。');
  if(App.core.tab==='drive-sync')await automationStatus();
});
onLogout(()=>{
  automationRead++;receiptRead++;
  $('automation-kind').value='';$('automation-hours').value='';
  $('automation-enabled').checked=$('automation-bili').checked=false;
  for(const id of ['automation-state','automation-total','automation-queue','automation-receipts'])$(id).replaceChildren();
});

async function driveConsumers(){
  const view=await api('drive-sync');
  text('drive-connection',view.status.detail);
  const access={unconfigured:'等待配置 Drive',unauthorized:'等待归档授权',inactive:'模块未就绪'};
  table('drive-consumers',['调用模块','同步内容','当前状态','最近尝试','最近成功'],view.consumers.map(item=>{
    const result=item.in_progress?'同步中':item.last_error==='unconfirmed'?'回执待核实':
      item.last_error?'同步失败 · '+item.last_error:item.last_success?'已同步':'等待首次同步';
    return [item.title,item.usage,access[item.access]||result,dateTime(item.last_attempt),dateTime(item.last_success)];
  }));
}
const driveSync=()=>Promise.all([driveConsumers(),refreshAutomation()]);
$('refresh-drive-sync').addEventListener('click',e=>busy(e.target,driveConsumers));

async function diaries(){
  const [rows,drive]=await Promise.all([api('diaries'),api('diaries/status')]);
  text('journal-drive-status','Google Drive · '+(drive?.detail||'状态未知'));
  table('diaries',['日期','Drive 同步','操作'],rows.map(d=>[
    d.day,d.last_error?d.last_error+' · 重试 '+dateTime(d.next_attempt):d.last_success?'成功 '+dateTime(d.last_success):drive?.state==='unconfigured'?'等待配置':'待同步',
    button('预览',async()=>text('diary-preview',(await api('diaries/'+d.day)).markdown))
  ]));
}
const notebookSourceLabels={drive:'Google Drive 单文件',local:'本地快照文件'};
let notebookPinnedPreview='';
let notebookPinnedRevealed=false;
function showNotebookAvailability(enabled){
  document.querySelectorAll('[data-action="notebook"]').forEach(b=>b.disabled=!enabled||b.hasAttribute('aria-busy'));
  text('notebook-action-note',enabled?'读取 Owner 的只读快照':'只读快照未启用');
}
async function notebook(){
  const n=await api('notebook'),um=n.unified_memory||{},am=n.antigravity_memory||{};
  if(!App.core.token)return;
  showNotebookAvailability(n.enabled);
  notebookPinnedPreview='';
  notebookPinnedRevealed=false;
  const activeBridge=um.enabled?um:(!n.enabled&&am.enabled?am:null);
  if(activeBridge){
    notebookPinnedPreview=activeBridge.pinned_text||'';
    const bridgeLabel=um.enabled
      ?'统一记忆中枢 hakimi-memory 已接管（Zone 2 常青《小本本》，旧云盘桥已停用）'
      :'双端记忆桥 Antigravity_Memory 已接管（只读挂载）';
    const stateText=bridgeLabel+' · 常驻备忘 '+(activeBridge.pinned_chars??0)+' 字 · 索引切片 '+(activeBridge.indexed_chunks??0)+' 条 · 桌面活跃 '+(activeBridge.latest_iso||dateTime(activeBridge.latest_timestamp))+'（常驻备忘默认折叠遮罩）';
    const toggleBtn=el('button','','secondary');
    toggleBtn.type='button';
    toggleBtn.dataset.notebookReveal='1';
    const syncPinned=()=>{
      $('notebook-text').hidden=!notebookPinnedRevealed;
      $('notebook-text').value=notebookPinnedRevealed?(notebookPinnedPreview||'（统一记忆中枢已连接，当前未解析到常驻备忘段落）'):'';
      toggleBtn.textContent=notebookPinnedRevealed?'折叠并遮罩常驻备忘':'展开只读常驻备忘';
      toggleBtn.setAttribute('aria-expanded',String(notebookPinnedRevealed));
    };
    toggleBtn.addEventListener('click',()=>{
      notebookPinnedRevealed=!notebookPinnedRevealed;
      syncPinned();
    });
    syncPinned();
    $('notebook-state').replaceChildren(el('span',stateText+' '),toggleBtn);
    $('notebook-text').readOnly=true;$('save-notebook').disabled=true;return;
  }
  text('notebook-state',(n.enabled?'已启用':'未启用')+' · '+(notebookSourceLabels[n.source]||n.source)+' · '+(n.loaded_at?dateTime(n.loaded_at):'尚未加载')+(n.last_error?' · '+n.last_error:''));
  $('notebook-text').hidden=false;
  $('notebook-text').value=n.enabled?(n.text||''):'';
  $('notebook-text').placeholder=n.enabled?'':'旧版单文件《小本本》快照未启用';
  $('notebook-text').readOnly=!n.enabled||n.source!=='local';
  $('save-notebook').disabled=!n.enabled||n.source!=='local';
}
$('save-notebook').addEventListener('click',e=>busy(e.target,async()=>{await api('notebook','PUT',{text:$('notebook-text').value});notice('本地快照已通过筛查并保存');await notebook();}));

const archiveLogLabels={
  memory_archive_unconfirmed:'归档中断，结果未确认，已暂停自动重试',
  memory_flex_retry_scheduled:'Flex 容量繁忙，等待重试',
  memory_flex_retry_succeeded:'Flex 重试成功，已归档',
  memory_flex_retry_exhausted:'Flex 归档最终失败，已用完重试',
  upstream_media_rejected:'上游拒收图片/媒体（HTTP 400）',
  upstream_safety_rejected:'上游安全策略拒收（HTTP 400）'
};
async function logs(){
  const fmtDiag=v=>App.views.diagnosticCell?App.views.diagnosticCell(v):String(v||'');
  table('log-list',['时间','来源','事件','调用详情'],(await api('logs')).map(v=>{
    const flex503=v.code==='gemini_unavailable'&&v.provider_diagnostics?.some(a=>a.model_lane==='memory_flex'&&a.http_status===503);
    return [dateTime(v.at),v.source,archiveLogLabels[v.code]||(flex503?'Flex 容量繁忙（HTTP 503）':v.code),fmtDiag(v)];
  }));
}
$('refresh-logs').addEventListener('click',e=>busy(e.target,logs));

trackDirty('tg-config-form','Telegram 社交热配置');
registerDiscardHandler('tg-config-form',resetTgDraft);
trackDirty('admission-bot-threshold-form','默认 Bot 回复阈值');
trackDirty('compression-form','滚动压缩参数');
trackDirty('patrol-limits-form','订阅配额与轮询间隔');

onLogout(()=>{
  groupReadGen++;
  tgReadGeneration++;
  tgReadBase=null;
  admissionState=null;memoryView=null;tgSocialState=null;tgSocialDraft=null;lastGroupsItems=[];lastFilterData=null;
  notebookPinnedPreview='';notebookPinnedRevealed=false;
  $('notebook-text').hidden=false;
  for(const id of ['sub-uid','tg-group-input','tg-user-input'])$(id).value='';
  for(const id of ['groups','admission-groups','admission-users','admission-bots','sessions','memory-entries','subs','drive-consumers','diaries','log-list','tg-status-pills','tg-capabilities-row','tg-groups-list','tg-users-list','unified-memory-pills','unified-memory-activity'])$(id)?.replaceChildren();
  for(const id of ['admission-source','admission-owner','admission-group-scope','admission-environment','compression-source','compression-summary','patrol-limits-source','drive-connection','journal-drive-status','notebook-state','notebook-action-note','memory-state','memory-mirror-state','tg-status-meta','tg-private-mode-hint','unified-memory-summary'])text(id,'');
  text('tg-env-defaults','等待读取配置…');
  text('diary-preview','选择日期即可阅读日记。');
  for(const id of ['save-patrol-limits','reset-patrol-limits','tg-save-config','tg-reset-config'])$(id).disabled=true;
});

Object.defineProperties(App.views,{
  tgSocialDraft:{get:()=>tgSocialDraft,set:v=>{tgSocialDraft=v;},enumerable:true},
  tgSocialState:{get:()=>tgSocialState,set:v=>{tgSocialState=v;},enumerable:true},
  lastGroupsItems:{get:()=>lastGroupsItems,set:v=>{lastGroupsItems=v;},enumerable:true},
  lastFilterData:{get:()=>lastFilterData,set:v=>{lastFilterData=v;},enumerable:true}
});

Object.assign(App.views,{
  groups,normalizeTgDraft,renderTelegramSocialLists,resetTgDraft,renderTelegramSocialConfig,
  telegramSocialConfig,admission,unifiedMemory,compression,sessions,openSession,dualMemory,
  patrolLimits,subscriptions,driveSync,diaries,showNotebookAvailability,notebook,logs
});
})(App);
