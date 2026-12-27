((App)=>{
const {$,text,el,pill,dateTime,table,onLogout,bindFormSubmit}=App.core;
const api=(...a)=>App.core.api(...a),busy=(...a)=>App.core.busy(...a),notice=(...a)=>App.core.notice(...a),confirmDialog=(...a)=>App.core.confirmDialog(...a);

const handsErrorLabels={
  hands_plugin_offline:'Hermes 双手远程插件当前未在线',
  hands_unavailable:'Hermes 双手服务暂不可用',
  plugin_disabled:'双手模块已关闭，请开启后再运行',
  topic_changed:'专题已更改，请刷新后重试',
  topic_paused:'专题已暂停',
  hermes_offline:'Hermes Agent 服务离线',
  hermes_unconfigured:'Hermes 双手尚未完成配置',
  plugin_disconnected:'远程插件连接已断开',
  plugin_rpc_timeout:'远程插件响应超时',
  plugin_rpc_queue_full:'远程插件请求队列已满',
  plugin_rpc_failed:'远程插件调用失败',
  rpc_method_not_found:'远程插件暂不支持该接口（请确认插件版本）',
  invalid_reply_scope:'推送目标未获授权或格式无效（须为已认证 Owner 私聊或白名单非静音群）',
  sensitive_goal_blocked:'标题或目标疑似包含敏感凭证或密钥，已拦截',
  topic_not_found:'未找到指定的周期专题',
  topic_limit_reached:'周期专题数量已达上限（最多 12 个）',
  topic_already_running:'该周期专题正在执行中',
  previous_run_active:'旧巡查还在收尾，结果不会按新设置推送。请稍后再试。',
  topic_cooldown:'该专题仍在运行冷却期内',
  task_not_found:'未找到对应的活跃工单（可能已过期或关闭）',
  task_dispatching:'工单正在派发，尚未关闭。请稍后再试',
  task_close_unconfirmed:'未确认工单是否已关闭，请刷新状态',
  task_already_running:'该工单正在执行中',
  hands_busy:'并发任务已达上限，请稍后再试'
};

const weekdayLabels=['周一','周二','周三','周四','周五','周六','周日'];
const topicStatusLabels={
  never:{label:'尚未运行',variant:'warn'},
  updated:{label:'有更新',variant:'ok'},
  no_update:{label:'无变化',variant:'muted'},
  failed:{label:'失败',variant:'err'}
};
const taskStatusLabels={
  running:{label:'执行中',variant:'paid'},
  idle:{label:'待续',variant:'ok'},
  failed:{label:'失败',variant:'err'}
};
const unconfirmedStatus={label:'结果未确认',variant:'warn'};
function handsResultText(row){
  const error=row.last_error||row.error;
  if(row.not_submitted)return '准备失败，本次任务未提交执行。'+(error?'（'+error+'）':'');
  if(row.result_unconfirmed)return '请先核对执行记录，避免重复提交。'+(error?'（'+error+'）':'');
  if(error)return '错误：'+error;
  if(row.status==='failed'||row.last_status==='failed'||row.ok===false)return '';
  return row.last_summary||row.summary||'';
}
const modeLabels={task:'工单',oneshot:'一次性',topic:'周期专题'};
const RUN_TIME_RE=/^(?:[01]\d|2[0-3]):[0-5]\d$/;
let handsStatus=null,confirmedSwitch=null,statusRead=0;
const topicSubmit=$('hands-topic-submit');
const pendingTopicRefresh=new Set();
const topicWrites=new Map();
const topicPending=key=>topicWrites.has(key)||pendingTopicRefresh.has(key);
App.core.setButtonDisabled(topicSubmit,true);
let topicDraft=0,editingTopic=null;
App.core.trackDirty('hands-topic-form','周期专题');
App.core.registerDiscardHandler('hands-topic-form',resetTopicForm);
for(const event of ['input','change']){
  $('hands-topic-form').addEventListener(event,()=>{topicDraft++;});
}

function syncRunOption(){
  const option=$('hands-topic-run-now');
  option.disabled=!handsStatus?.online||handsStatus.enabled===false||!$('hands-topic-enabled').checked;
  if(option.disabled)option.checked=false;
}

function showRunResult(label,res){
  if(res?.queued===true)notice(label+'，已加入执行队列');
  else if(res?.queued===false)notice(label+'，未入队。'+(handsErrorLabels[res.reason]||res.reason||'请刷新状态'),true);
  else notice(label+'，插件未确认是否入队，请先查看运行记录',true);
}

async function closeTask(tid,title,remove){
  const res=await api('hands/tasks/'+encodeURIComponent(tid)+'/close','POST',{delete_session:remove});
  const action=remove?'删除':'归档';
  if(res?.status!=='done'||res.reason!=='closed'){
    notice(handsErrorLabels[res?.reason]||handsErrorLabels.task_close_unconfirmed,true);
  }else if(res.details?.session_cleaned!==true||res.details.deleted!==remove){
    notice('工单「'+title+'」已关闭，未确认 Hermes 会话是否已'+action,true);
  }else{
    notice('已关闭工单「'+title+'」并'+action+'会话');
  }
  await refreshHandsStatus();
}

function mapHandsError(err){
  if(err?.name==='AbortError')return err;
  const msg=String(err?.message||'操作失败');
  const code=msg.split('（')[0].trim();
  return Error(handsErrorLabels[code]||msg);
}

function addDetailRow(dl,label,value){
  const item=el('div');
  item.append(el('dt',label),el('dd',value||'—'));
  dl.append(item);
}

function formatIntervalMinutes(minutes){
  const n=Number(minutes||0);
  if(!Number.isFinite(n)||n<=0)return '固定间隔';
  if(n%1440===0)return '每 '+(n/1440)+' 天';
  if(n%60===0)return '每 '+(n/60)+' 小时';
  return '每 '+n+' 分钟';
}

function formatTopicSchedule(topic){
  const kind=String(topic?.schedule_kind||'daily');
  if(kind==='interval')return formatIntervalMinutes(topic?.interval_minutes);
  const at=topic?.run_time||'09:00';
  if(kind==='weekly'){
    const wd=Number(topic?.weekday);
    const dayName=Number.isInteger(wd)&&wd>=0&&wd<=6?weekdayLabels[wd]:'周一';
    return '每'+dayName+' '+at;
  }
  return '每日 '+at;
}

function formatScopeLabel(scope,choices){
  const raw=String(scope||'').trim();
  if(!raw)return '';
  if(Array.isArray(choices)){
    const hit=choices.find(c=>c&&c.scope===raw);
    if(hit&&hit.label)return hit.label;
  }
  if(raw.startsWith('owner:')||raw.startsWith('boundowner:'))return 'Owner 私聊（'+raw+'）';
  return raw;
}

function formatModelTiers(tiers){
  if(!tiers||typeof tiers!=='object')return '—';
  const entries=Object.entries(tiers).filter(([,v])=>Boolean(v));
  if(!entries.length)return '—';
  return entries.map(([k,v])=>k+': '+v).join(' · ');
}

function syncScheduleFields(){
  const kind=$('hands-topic-schedule-kind').value||'daily';
  const isInterval=kind==='interval';
  const isWeekly=kind==='weekly';
  $('hands-schedule-interval-wrap').hidden=!isInterval;
  $('hands-schedule-time-wrap').hidden=isInterval;
  $('hands-schedule-weekday-wrap').hidden=!isWeekly;
  $('hands-topic-interval').disabled=!isInterval;
  $('hands-topic-interval').required=isInterval;
  $('hands-topic-run-time').disabled=isInterval;
  $('hands-topic-run-time').required=!isInterval;
  $('hands-topic-weekday').disabled=!isWeekly;
  $('hands-topic-weekday').required=isWeekly;
}

// Compare the editable configuration only. A background run changes counters
// and summaries without invalidating the user's draft.
function topicVersion(t){
  if(t?.edit_revision)return t.edit_revision;
  return t?JSON.stringify([t.title,t.goal,t.schedule_kind,t.interval_minutes,t.run_time,
    t.weekday,t.model_tier,t.reply_scope,Boolean(t.planner_owned),t.enabled!==false]):null;
}

function resetTopicForm(){
  topicDraft++;
  editingTopic=null;
  $('hands-topic-key').value='';
  $('hands-topic-title').value='';
  $('hands-topic-goal').value='';
  $('hands-topic-schedule-kind').value='daily';
  $('hands-topic-model-tier').value='standard';
  $('hands-topic-interval').value='360';
  $('hands-topic-run-time').value='09:00';
  $('hands-topic-weekday').value='0';
  $('hands-topic-scope').value='';
  $('hands-topic-enabled').checked=true;
  $('hands-topic-run-now').checked=false;
  syncRunOption();
  syncScheduleFields();
  App.core.clearDirty('hands-topic-form');
}

function fillTopicForm(topic){
  if(!topic||typeof topic!=='object')return;
  topicDraft++;
  editingTopic={key:topic.topic_key,version:topicVersion(topic)};
  $('hands-topic-key').value=String(topic.topic_key||'');
  $('hands-topic-title').value=String(topic.title||'');
  $('hands-topic-goal').value=String(topic.goal||'');
  const kind=String(topic.schedule_kind||'daily');
  $('hands-topic-schedule-kind').value=['interval','daily','weekly'].includes(kind)?kind:'daily';
  const tier=String(topic.model_tier||'standard');
  $('hands-topic-model-tier').value=['fast','standard','deep','max'].includes(tier)?tier:'standard';
  const mins=Number(topic.interval_minutes);
  $('hands-topic-interval').value=String(Number.isInteger(mins)&&mins>=60&&mins<=10080?mins:360);
  const rawTime=String(topic.run_time||'').trim();
  $('hands-topic-run-time').value=RUN_TIME_RE.test(rawTime)?rawTime:'09:00';
  const wd=Number(topic.weekday);
  $('hands-topic-weekday').value=String(Number.isInteger(wd)&&wd>=0&&wd<=6?wd:0);
  $('hands-topic-scope').value=String(topic.reply_scope||'');
  $('hands-topic-enabled').checked=topic.enabled!==false;
  $('hands-topic-run-now').checked=false;
  syncRunOption();
  syncScheduleFields();
  App.core.clearDirty('hands-topic-form');
  $('hands-topic-details').open=true;
  $('hands-topic-goal').focus();
}

async function replaceTopicDraft(topic){
  if(topicSubmit.disabled&&handsStatus?.online){
    notice('正在保存专题，请稍后再试。',true);
    return;
  }
  if(App.core.isFormDirty('hands-topic-form')){
    const draft=topicDraft;
    const ok=await confirmDialog('放弃当前周期专题中尚未保存的修改吗？',{
      danger:true,confirmLabel:'放弃修改',cancelLabel:'继续编辑'
    });
    if(!ok||draft!==topicDraft||!App.core.token)return;
  }
  if(!topic){resetTopicForm();return;}
  if(topicPending(topic.topic_key)||!handsStatus?.radar_topics?.includes(topic)){
    notice('专题列表已变化，请刷新后重新选择。',true);
    return;
  }
  fillTopicForm(topic);
}

async function writeTopic(key,...request){
  if(topicPending(key))throw Error('专题正在更新，请稍后再试。');
  const op={};
  topicWrites.set(key,op);
  try{
    return await api(...request);
  }catch(err){
    if(err?.message==='topic_changed'){
      await refreshChangedTopic(key,'专题配置已变化');
      throw Error('专题已被更改，本次操作未执行。请核对列表后重试。');
    }
    throw err;
  }finally{
    if(topicWrites.get(key)===op)topicWrites.delete(key);
  }
}

async function refreshChangedTopic(key,label){
  // The previous row may point at a different audience. Keep it read-only
  // until a subsequent status request confirms the current subscription.
  pendingTopicRefresh.add(key);
  renderHandsTopics(handsStatus);
  try{await refreshHandsStatus();}
  catch(err){
    if(err?.name==='AbortError'||!App.core.token)throw err;
    notice(label+'，但未能读取最新列表，请刷新后再操作。',true);
  }
}

function renderScopeDatalist(choices){
  const list=$('hands-topic-scope-list');
  const nodes=[];
  if(Array.isArray(choices)){
    for(const item of choices){
      if(!item||!item.scope)continue;
      const opt=el('option');
      opt.value=String(item.scope);
      if(item.label)opt.label=String(item.label);
      nodes.push(opt);
    }
  }
  list.replaceChildren(...nodes);
}

function renderHandsOverview(d){
  const isOnline=Boolean(d?.online);
  const hermesOnline=Boolean(d?.hermes_online);
  const topics=Array.isArray(d?.radar_topics)?d.radar_topics:[];
  const tasks=Array.isArray(d?.active_tasks)?d.active_tasks:[];
  const enabledTopics=topics.filter(t=>t&&t.enabled!==false).length;

  const pills=[
    isOnline?pill('插件在线','ok'):pill('插件离线','muted'),
    isOnline?(hermesOnline?pill('Hermes 在线','ok'):pill('Hermes 离线','err')):pill('Hermes 未连接','muted')
  ];
  if(isOnline&&d.enabled===false)pills.push(pill('模块已关闭','warn'));
  pills.push(d?.outbox_enabled?pill('Outbox 产物回传已开启','paid'):pill('Outbox 未挂载','muted'));
  pills.push(d?.inbox_enabled?pill('Inbox 附件直传已开启','paid'):pill('Inbox 未挂载','muted'));
  if(d?.configuration_issue)pills.push(pill('配置告警：'+d.configuration_issue,'err'));
  $('hands-status-pills').replaceChildren(...pills);

  const dl=$('hands-overview');
  dl.replaceChildren();
  addDetailRow(dl,'并发执行',isOnline?(String(d.inflight_runs??0)+' / '+String(d.max_concurrent_tasks??0)):'—');
  addDetailRow(dl,'活跃工单',isOnline?(String(tasks.length)+(d.max_active_tasks?(' / '+String(d.max_active_tasks)):'')):'—');
  addDetailRow(dl,'周期专题',isOnline?('已启用 '+enabledTopics+' / 共 '+topics.length+'（上限 12）'):'—');
  addDetailRow(dl,'执行 Provider',d?.provider||'—');
  addDetailRow(dl,'模型档位',formatModelTiers(d?.model_tiers));
  addDetailRow(dl,'默认推送目标',formatScopeLabel(d?.default_reply_scope,d?.reply_scope_choices)||'未配置默认 Owner 私聊');

  if(!isOnline){
    const reason=handsErrorLabels[d?.offline_reason]||d?.offline_reason||'未连接';
    text('hands-status-note','远程插件当前离线（'+reason+'），连线后将自动恢复专题管理与工单操作。');
  }else if(d.enabled===false){
    text('hands-status-note','双手模块已关闭。仍可保存专题配置，开启模块后才能运行。');
  }else if(!hermesOnline){
    text('hands-status-note','插件已接入总线，但底层 Hermes Agent 服务暂不可达，请检查 hermes-agent 容器状态。');
  }else{
    text('hands-status-note','Hermes 世界双手运行正常，可随时派发任务或管理周期专题雷达。');
  }
}

function renderHandsTopics(d){
  const isOnline=Boolean(d?.online);
  const topics=Array.isArray(d?.radar_topics)?d.radar_topics:[];
  const enabledCount=topics.filter(t=>t&&t.enabled!==false).length;
  text('hands-topics-count',isOnline?('已启用 '+enabledCount+' / 共 '+topics.length+'（上限 12）'):'插件离线');
  App.core.setButtonDisabled(topicSubmit,!isOnline);
  syncRunOption();
  renderScopeDatalist(d?.reply_scope_choices);

  table(
    'hands-topics-table',
    ['专题标识 / 标题','调度与下次运行','推送目标','状态与最近结果','操作'],
    topics.map(t=>{
      const key=String(t.topic_key||'');
      const title=String(t.title||key);
      const idCell=el('div',[
        el('strong',title),
        el('small',key+(t.model_tier?(' · '+t.model_tier):''),'muted')
      ],'stack-xs');

      const nextText=t.enabled===false
        ?'已暂停'
        :('下次：'+(t.next_run_at?dateTime(t.next_run_at):'待排程'));
      const schedCell=el('div',[
        el('span',formatTopicSchedule(t)),
        el('small',nextText,'muted')
      ],'stack-xs');

      const scopeText=t.planner_owned?'规划器私有待办':
        (formatScopeLabel(t.reply_scope,d?.reply_scope_choices)||'未指定推送目标');

      const statusMeta=t.result_unconfirmed?unconfirmedStatus:
        topicStatusLabels[t.last_status]||{label:String(t.last_status||'未知'),variant:'muted'};
      const statePills=el('div',undefined,'pill-row');
      statePills.append(
        t.running?pill('执行中','paid'):(t.enabled===false?pill('已暂停','muted'):pill('已启用','ok')),
        pill(statusMeta.label,statusMeta.variant)
      );
      if(t.previous_run_active)statePills.append(pill('旧巡查收尾中','warn'));
      const fails=Number(t.consecutive_failures||0);
      if(fails>0)statePills.append(pill('连续 '+fails+' 次未取得结果',fails>=5?'err':'warn'));

      const runsMeta='运行 '+Number(t.run_count||0)+' 次 · 更新 '+Number(t.update_count||0)+' 次'+
        (t.last_run_at?(' · 上次 '+dateTime(t.last_run_at)):'');
      const detailLine=handsResultText(t);
      const statusCell=el('div',[
        statePills,
        el('small',runsMeta,'muted'),
        detailLine?el('small',detailLine,'muted'):null
      ],'stack-xs');

      const editBtn=el('button','编辑','secondary');
      editBtn.type='button';
      const stale=pendingTopicRefresh.has(key)||(d.topic_preconditions&&!t.edit_revision);
      const expected=t.edit_revision?{expected_revision:t.edit_revision}:{};
      editBtn.disabled=stale||t.editable===false;
      if(t.editable===false)editBtn.title='编辑字段已隐去，无法直接修改';
      editBtn.addEventListener('click',()=>{if(!editBtn.disabled)replaceTopicDraft(t);});

      const nextEnabled=t.enabled===false;
      const toggleBtn=el('button',nextEnabled?'恢复':'暂停','secondary');
      toggleBtn.type='button';
      toggleBtn.disabled=stale||(nextEnabled&&t.editable===false);
      if(nextEnabled&&t.editable===false)toggleBtn.title='专题字段已隐去，无法恢复运行';
      toggleBtn.addEventListener('click',()=>busy(toggleBtn,async()=>{
        try{
          await writeTopic(key,'hands/topics/'+encodeURIComponent(key)+'/toggle','POST',{enabled:nextEnabled,...expected});
          const label=(nextEnabled?'已恢复':'已暂停')+'周期专题「'+title+'」';
          notice(label);
          await refreshChangedTopic(key,label);
        }catch(err){throw mapHandsError(err);}
      }));

      const runBtn=el('button',t.planner_owned?'预览运行':'立即运行','secondary');
      runBtn.type='button';
      runBtn.disabled=Boolean(t.running||t.previous_run_active)||!isOnline||d.enabled===false||stale||t.editable===false;
      if(t.previous_run_active)runBtn.title='旧巡查收尾后，请刷新状态再运行';
      if(t.editable===false)runBtn.title='专题字段已隐去，无法运行';
      runBtn.addEventListener('click',()=>busy(runBtn,async()=>{
        try{
          const params={force:true,...expected};
          if(typeof t.planner_owned==='boolean'){
            params.expected_planner_owned=t.planner_owned;
            params.expected_reply_scope=t.reply_scope||'';
          }
          const res=await writeTopic(key,'hands/topics/'+encodeURIComponent(key)+'/run','POST',params);
          showRunResult('专题「'+title+'」'+(t.planner_owned?'预览':''),res);
          await refreshHandsStatus();
        }catch(err){throw mapHandsError(err);}
      }));

      const delBtn=el('button','删除','danger');
      delBtn.type='button';
      delBtn.disabled=stale;
      delBtn.addEventListener('click',()=>busy(delBtn,async()=>{
        const ok=await confirmDialog(
          '确认删除周期专题「'+title+'」（'+key+'）？删除后将停止定时巡检。',
          {danger:true,confirmLabel:'确认删除'}
        );
        if(!ok)return;
        try{
          const extraHeaders=t.edit_revision?{'If-Match':'"'+t.edit_revision+'"'}:{};
          await writeTopic(key,'hands/topics/'+encodeURIComponent(key),'DELETE',undefined,{extraHeaders});
          const label='已删除周期专题「'+title+'」';
          notice(label);
          await refreshChangedTopic(key,label);
        }catch(err){throw mapHandsError(err);}
      }));

      const actions=el('div',[editBtn,toggleBtn,runBtn,delBtn],'row');
      return [idCell,schedCell,scopeText,statusCell,actions];
    }),
    isOnline?'暂无周期专题订阅，可展开下方表单新建。':'插件离线期间无法读取周期专题列表。'
  );
}

function renderHandsTasks(d){
  const isOnline=Boolean(d?.online);
  const tasks=Array.isArray(d?.active_tasks)?d.active_tasks:[];
  table(
    'hands-tasks-table',
    ['工单 ID / 标题','状态 / 档位','轮次与过期','推送目标','最新摘要 / 错误','操作'],
    tasks.map(tk=>{
      const tid=String(tk.task_id||'');
      const title=String(tk.title||tid);
      const idCell=el('div',[el('strong',title),el('small',tid,'muted')],'stack-xs');

      const st=tk.result_unconfirmed&&tk.status==='failed'?unconfirmedStatus:
        taskStatusLabels[tk.status]||{label:String(tk.status||'未知'),variant:'muted'};
      const tierLine=[tk.model_tier,tk.model].filter(Boolean).join(' · ');
      const stateCell=el('div',[
        pill(st.label,st.variant),
        tierLine?el('small',tierLine,'muted'):null
      ],'stack-xs');

      const turnText=String(tk.turns??0)+' 轮'+(tk.handoff_count?(' · 交接 '+tk.handoff_count):'');
      const expText='过期：'+(tk.expires_at?dateTime(tk.expires_at):'—');
      const metaCell=el('div',[el('span',turnText),el('small',expText,'muted')],'stack-xs');

      const scopeText=formatScopeLabel(tk.reply_scope,d?.reply_scope_choices)||'—';
      const summaryText=handsResultText(tk)||'—';

      const archiveBtn=el('button','归档关闭','secondary');
      archiveBtn.type='button';
      archiveBtn.addEventListener('click',()=>busy(archiveBtn,async()=>{
        const ok=await confirmDialog(
          '确认关闭并归档活跃工单「'+title+'」（'+tid+'）？',
          {confirmLabel:'确认归档'}
        );
        if(!ok)return;
        try{
          await closeTask(tid,title,false);
        }catch(err){throw mapHandsError(err);}
      }));

      const deleteBtn=el('button','删除会话','danger');
      deleteBtn.type='button';
      deleteBtn.addEventListener('click',()=>busy(deleteBtn,async()=>{
        const ok=await confirmDialog(
          '确认关闭并彻底删除工单「'+title+'」（'+tid+'）在 Hermes 侧的会话记录？此操作不可撤销。',
          {danger:true,confirmLabel:'彻底删除'}
        );
        if(!ok)return;
        try{
          await closeTask(tid,title,true);
        }catch(err){throw mapHandsError(err);}
      }));

      return [idCell,stateCell,metaCell,scopeText,summaryText,el('div',[archiveBtn,deleteBtn],'row')];
    }),
    isOnline?'当前没有活跃工单。':'插件离线期间无法读取活跃工单。'
  );
}

function renderHandsRecent(d){
  const isOnline=Boolean(d?.online);
  const recent=Array.isArray(d?.recent_completed)?d.recent_completed:[];
  table(
    'hands-recent-table',
    ['工单 / 标题','模式','状态','产物 / 模型','完成时间','摘要 / 错误'],
    recent.map(r=>{
      const tid=String(r.task_id||'');
      const title=String(r.title||tid);
      const idCell=el('div',[el('strong',title),el('small',tid,'muted')],'stack-xs');
      const modeCell=pill(modeLabels[r.mode]||String(r.mode||'task'),'muted');
      const okCell=r.result_unconfirmed?pill(unconfirmedStatus.label,unconfirmedStatus.variant):
        (r.ok?pill('成功','ok'):pill('失败','err'));
      const artCount=Array.isArray(r.artifacts)?r.artifacts.length:Number(r.artifacts_count??r.artifact_count??0);
      const artNodes=[];
      if(artCount>0)artNodes.push(pill(artCount+' 个产物','paid'));
      if(r.model)artNodes.push(el('small',r.model,'muted'));
      const artCell=artNodes.length?el('div',artNodes,'stack-xs'):'—';
      const timeText=r.finished_at?dateTime(r.finished_at):'—';
      const summaryText=handsResultText(r)||'—';
      return [idCell,modeCell,okCell,artCell,timeText,summaryText];
    }),
    isOnline?'暂无近期执行记录。':'插件离线期间无法读取近期记录。'
  );
}

function renderHandsStatus(d){
  handsStatus=d;
  renderHandsOverview(d);
  renderHandsTopics(d);
  renderHandsTasks(d);
  renderHandsRecent(d);
}

function setHandsEnabled(enabled){
  if(typeof enabled!=='boolean')return;
  confirmedSwitch={enabled};
  if(handsStatus&&enabled!==handsStatus.enabled){
    renderHandsStatus({...handsStatus,enabled});
  }
}

async function refreshHandsStatus(){
  const started=confirmedSwitch,read=++statusRead;
  const d=await api('hands/status');
  if(!App.core.token||read!==statusRead)return null;
  // A switch can finish while the status RPC is reading the task list.
  const current=started===confirmedSwitch?d:{...d,...confirmedSwitch};
  pendingTopicRefresh.clear();
  renderHandsStatus(current);
  return current;
}

async function loadHandsModule(){
  try{
    await App.actions.loadModule('hands',{handleOffline:false});
  }catch(err){
    if(err?.name==='AbortError'||!App.core.token)throw err;
    const msg=String(err?.message||'');
    if(msg.includes('模块当前未注册')||msg.includes('module_not_registered')||msg==='HTTP 404'){
      const slot=$('module-heading-switch');
      if(App.core.tab==='hands'){slot.replaceChildren();slot.hidden=true;}
      App.views.renderModuleOfflineHint?.(
        $('hands-actions'),
        'Hermes 世界双手远程插件当前未在线，暂无法读取模块动作；可前往远程插件总线检查连接状态。'
      );
      return;
    }
    throw err;
  }
}

async function handsTab(){
  await Promise.all([refreshHandsStatus(),loadHandsModule()]);
}

$('hands-topic-schedule-kind').addEventListener('change',syncScheduleFields);
$('hands-topic-enabled').addEventListener('change',syncRunOption);
$('hands-topic-reset').addEventListener('click',()=>replaceTopicDraft(null));
$('hands-refresh').addEventListener('click',e=>busy(e.currentTarget,()=>handsTab()));

bindFormSubmit('hands-topic-form',[topicSubmit],async()=>{
  const submitted=topicDraft;
  const topicKey=$('hands-topic-key').value.trim().toLowerCase();
  const title=$('hands-topic-title').value.trim();
  const goal=$('hands-topic-goal').value.trim();
  const scheduleKind=$('hands-topic-schedule-kind').value;
  const modelTier=$('hands-topic-model-tier').value;
  const replyScope=$('hands-topic-scope').value.trim();
  const enabled=Boolean($('hands-topic-enabled').checked);
  const runImmediately=enabled&&handsStatus?.enabled!==false&&Boolean($('hands-topic-run-now').checked);

  if(!/^[a-z0-9][a-z0-9_-]{1,31}$/.test(topicKey)){
    throw Error('专题标识仅支持 2–32 位小写字母、数字、下划线或连字符，且须以字母或数字开头');
  }
  if(topicWrites.has(topicKey))throw Error('专题正在更新，请稍后再试。');
  if(pendingTopicRefresh.has(topicKey)){
    throw Error('请先刷新专题列表，再保存这个专题。');
  }
  if(goal.length<2||goal.length>800){
    throw Error('监控目标长度须在 2–800 字之间');
  }

  const payload={
    topic_key:topicKey,
    title,
    goal,
    schedule_kind:scheduleKind,
    model_tier:modelTier,
    reply_scope:replyScope,
    enabled,
    run_immediately:runImmediately
  };

  if(scheduleKind==='interval'){
    const mins=Number.parseInt($('hands-topic-interval').value,10);
    if(!Number.isInteger(mins)||mins<60||mins>10080){
      throw Error('固定间隔分钟数须在 60–10080 之间');
    }
    payload.interval_minutes=mins;
  }else{
    const runTime=$('hands-topic-run-time').value.trim();
    if(!RUN_TIME_RE.test(runTime)){
      throw Error('执行时间须为 24 小时制 HH:MM（如 09:00）');
    }
    payload.run_time=runTime;
    if(scheduleKind==='weekly'){
      const wd=Number.parseInt($('hands-topic-weekday').value,10);
      if(!Number.isInteger(wd)||wd<0||wd>6){
        throw Error('请选择有效的每周星期');
      }
      payload.weekday=wd;
    }
  }

  try{
    const lookup=()=>handsStatus?.radar_topics?.find(t=>t.topic_key===topicKey);
    const current=lookup(),version=topicVersion(current);
    if(current?.editable===false)throw Error('编辑字段已隐去，不能覆盖此专题。');
    const changed=editingTopic?.key===topicKey?editingTopic.version!==version:Boolean(current);
    if(handsStatus?.topic_preconditions){
      if(current&&!current.edit_revision)throw Error('请刷新专题列表后再保存。');
      payload.expected_revision=current?.edit_revision||'missing';
    }
    const newDefault=current&&!current.reply_scope&&!replyScope&&handsStatus.default_reply_scope;
    if(changed||current?.planner_owned||newDefault){
      const scope=replyScope||handsStatus.default_reply_scope||'';
      const target=formatScopeLabel(scope,handsStatus.reply_scope_choices);
      const effect=target?'后续更新将发往「'+target+'」。':'当前没有可用的推送目标。';
      const warning=changed?(current?'专题配置已变化，保存会覆盖最新设置。':
        '专题已删除，保存会重新创建。'):'';
      const planner=current?.planner_owned?'保存后将停止写入规划器私有待办。':
        (newDefault?'此专题原来没有推送目标，保存会改用默认收件人并重置运行记录。':'');
      const schedule=enabled?'将启用自动调度。':'将暂停自动调度。';
      const ok=await confirmDialog(
        '周期专题「'+topicKey+'」'+warning+planner+schedule+effect,
        {danger:true,confirmLabel:changed?'确认保存':'更改目标并保存'}
      );
      if(!ok)return;
      if(!App.core.token||!handsStatus?.online)return;
      if(submitted!==topicDraft||topicPending(topicKey)||version!==topicVersion(lookup())){
        throw Error('草稿或专题配置已更改，请检查后再次保存。');
      }
      payload.reply_scope=scope;
    }
    const markSaved=App.core.captureFormSave('hands-topic-form',{
      consumeCheckbox:runImmediately?$('hands-topic-run-now'):null
    });
    const res=await writeTopic(topicKey,'hands/topics','POST',payload);
    const label='已保存周期专题「'+(title||topicKey)+'」';
    if(runImmediately)showRunResult(label,res);
    else if(res?.topic?.previous_run_active)notice(label+'，旧巡查结果不会按新设置推送。本次保存没有启动新巡查。',true);
    else notice(label);
    if(submitted===topicDraft){
      resetTopicForm();
      $('hands-topic-details').open=false;
    }else{
      markSaved();
      if(res?.topic?.topic_key===topicKey&&$('hands-topic-key').value.trim().toLowerCase()===topicKey){
        editingTopic={key:topicKey,version:topicVersion(res.topic)};
      }
    }
    await refreshChangedTopic(topicKey,label);
  }catch(err){
    throw mapHandsError(err);
  }
});

syncScheduleFields();

onLogout(()=>{
  handsStatus=null;
  pendingTopicRefresh.clear();
  topicWrites.clear();
  App.core.setButtonDisabled(topicSubmit,true);
  confirmedSwitch=null;
  statusRead++;
  for(const id of ['hands-status-pills','hands-overview','hands-topics-table','hands-tasks-table','hands-recent-table','hands-topic-scope-list']){
    $(id).replaceChildren();
  }
  text('hands-status-note','');
  text('hands-topics-count','');
  resetTopicForm();
  $('hands-topic-details').open=false;
});

Object.assign(App.views,{handsTab,renderHandsStatus,setHandsEnabled});
})(App);
