((App)=>{
const {$,text,el,pill,dateTime,table,kpiCard,button,trackDirty,clearDirty,onLogout,bindFormSubmit}=App.core;
const api=(...a)=>App.core.api(...a),busy=(...a)=>App.core.busy(...a),notice=(...a)=>App.core.notice(...a),confirmDialog=(...a)=>App.core.confirmDialog(...a),confirmDiscardTabChanges=(...a)=>App.core.confirmDiscardTabChanges(...a);

const colabErrorLabels={
  colab_unconfigured:'Colab Worker 尚未配置（请检查 COLAB_WORKER_URL / TOKEN）',
  colab_disabled:'Colab 云端算力调度当前已关闭',
  colab_worker_unavailable:'Colab Worker 离线或不可达',
  colab_gpu_not_allowed:'该作业类型不支持所选 GPU 型号',
  colab_daily_job_limit:'今日 Colab 作业次数已达上限',
  colab_daily_cu_budget:'今日 Colab CU 预算已耗尽',
  colab_job_limit_reached:'Colab 排队/并发作业已达上限',
  colab_invalid_job:'作业类型未注册或参数无效',
  colab_job_not_found:'未找到指定作业',
  colab_job_not_cancellable:'该作业当前状态不可取消',
  ref_voice_not_found:'Drive models/ 未找到可用参考干声',
  svc_all_engines_failed:'双引擎 SVC 推理均失败',
  invalid_song_engine:'翻唱引擎参数无效'
};
const colabJobTypeLabels={rvc_cover:'翻唱学歌 (SVC/RVC)',rvc_train:'RVC 音色训练'};
const colabEngineLabels={dual:'双引擎亲挑',yingmusic_svc:'YingMusic-SVC',seed_vc:'Seed-VC',rvc:'RVC'};
const colabJobStatusLabels={queued:'排队中',running:'运行中',succeeded:'已完成',failed:'失败',cancelled:'已取消'};
const colabJobStatusVariant={queued:'warn',running:'paid',succeeded:'ok',failed:'err',cancelled:'muted'};

function throwColabError(err){
  if(err?.name==='AbortError')throw err;
  const msg=String(err?.message||'操作失败');
  const code=msg.split('（')[0].trim();
  throw Error(colabErrorLabels[code]||msg);
}
function renderColabOverview(d){
  if(!d)return;
  App.views.cachedColabOverview=d;
  App.views.colabUnavailableReason='';
  const w=d.worker||{},c=d.config||{},t=d.today||{};
  const refreshing=typeof App.views.isColabWorkerRefreshing==='function'?App.views.isColabWorkerRefreshing(d):Boolean(d.worker_refreshing||w.refreshing);
  App.views.setColabSyncNote?.('colab-sync-note',d);
  const fmtTtl=sec=>App.views.formatTtlCompact?App.views.formatTtlCompact(sec):(sec+' 秒');
  const warmSessions=Array.isArray(d.warm_sessions)?d.warm_sessions:(Array.isArray(w.warm_sessions)?w.warm_sessions:[]);
  const warmLead=warmSessions[0]||null;
  $('colab-pills').replaceChildren(...[
    d.configured?pill('Worker 已配置','ok'):pill('未配置 COLAB_WORKER_URL','muted'),
    w.reachable?pill('Worker 在线','ok'):refreshing?pill('正在连接 Worker…','warn'):pill(d.configured?'Worker 离线':'未连接',d.configured?'err':'muted'),
    c.enabled?pill('调度开启 · 按模块自选 GPU','vertex'):pill('调度已暂停','warn'),
    refreshing?pill('正在后台同步最新 CU 余额…','warn'):null,
    ((w.active_sessions||0)>0||w.running_job_id)?pill('活跃会话 '+(w.active_sessions||0)+(w.running_job_id?' · 作业 '+String(w.running_job_id).slice(0,8):''),'paid'):pill('当前无活跃会话','muted'),
    warmLead?pill('热机保活 '+warmSessions.length+' · '+String(warmLead.gpu||'L4')+' 剩余 '+fmtTtl(warmLead.remaining_ttl_seconds),'ok'):null
  ].filter(Boolean));
  const cuAvail=w.compute_units!=null?Number(w.compute_units):null;
  const jobsCount=Number(t.jobs_count??0);
  const cuUsed=Number(t.cu_used??0);
  const cuBalanceNote=refreshing
    ?(cuAvail!=null?'正在后台同步最新 CU 余额…（当前为缓存值）':'正在后台同步最新 CU 余额…')
    :(w.reachable?'Colab 账号实时可用算力余额':'Worker 离线时暂不可查询');
  $('colab-kpi-strip').replaceChildren(
    kpiCard('Compute Units 余额',cuAvail!=null?cuAvail.toFixed(2)+' CU':(refreshing?'同步中…':'未知'),cuBalanceNote,cuAvail!=null?(cuAvail<2?'warn':'ok'):''),
    kpiCard('运行中会话 / 作业',String(w.active_sessions??0)+' 会话',w.running_job_id?'运行作业 '+String(w.running_job_id).slice(0,12):'暂无运行中作业',(w.active_sessions||0)>0?'accent':''),
    kpiCard('今日作业次数',jobsCount+' 次','不设每日次数上限 · 排队上限 20',''),
    kpiCard('今日 CU 消耗',cuUsed.toFixed(2)+' CU','不设每日 CU 上限 · 仅实时统计','')
  );
  const jobSpecs=Array.isArray(d.job_types)?d.job_types:[];
  const supportedTypes=Array.isArray(d.supported_job_types)?d.supported_job_types:(jobSpecs.length?jobSpecs.map(s=>s.job_type):(Array.isArray(w.supported_job_types)?w.supported_job_types:[]));
  const defaultTimeout=c.job_timeout_seconds??1800;
  const orphanMins=c.auto_terminate_orphan_minutes??20;
  const policyCount=jobSpecs.length||supportedTypes.length;
  text('colab-state','已注册作业：'+policyCount+' 类 · 默认单作业超时：'+defaultTimeout+' 秒 · 孤儿会话清退：'+orphanMins+' 分钟 · 队列上限 20'+(w.error?' · Worker 状态提示：'+(colabErrorLabels[w.error]||w.error):''));
  text('colab-job-types','已注册作业类型：'+(supportedTypes.length?supportedTypes.map(jt=>colabJobTypeLabels[jt]?colabJobTypeLabels[jt]+'（'+jt+'）':jt).join('、'):'暂无已注册作业类型'));

  table('colab-job-policies-table',['作业类型','所属模块','首选 GPU','回退顺序','允许卡型','单作业超时'],jobSpecs.map(spec=>{
    const jt=String(spec?.job_type||'');
    const jtLabel=colabJobTypeLabels[jt]?colabJobTypeLabels[jt]+'（'+jt+'）':(jt||'—');
    const owner=String(spec?.owner_module||'').trim();
    const defGpu=String(spec?.default_gpu||'').trim();
    const fallbacks=Array.isArray(spec?.fallback_gpus)?spec.fallback_gpus.map(g=>String(g||'').trim()).filter(Boolean):[];
    const allowed=Array.isArray(spec?.allowed_gpus)?spec.allowed_gpus.map(g=>String(g||'').trim()).filter(Boolean):[];
    const specTimeout=spec?.timeout_seconds!=null&&Number.isFinite(Number(spec.timeout_seconds))?Number(spec.timeout_seconds):defaultTimeout;
    return [
      jtLabel,
      owner?el('span',owner,'code-mono'):'—',
      defGpu?pill(defGpu,(defGpu==='L4'||defGpu==='T4')?'ok':'vertex'):'—',
      fallbacks.length?fallbacks.join(' → '):'不自动回退',
      allowed.length?allowed.join(' / '):'—',
      specTimeout+' 秒'
    ];
  }));

  $('colab-enabled').checked=Boolean(c.enabled);
  $('colab-job-timeout').value=defaultTimeout;
  $('colab-orphan-minutes').value=orphanMins;
  text('colab-config-source',(d.source==='sqlite'||d.source==='admin')?'当前配置来源：后台 SQLite 覆盖（重启保留）':'当前配置来源：默认 / 环境变量配置');
  $('colab-save').disabled=false;
  $('colab-reset').disabled=false;
  $('colab-terminate-sessions').disabled=!d.configured;
  clearDirty('colab-config-form');
  App.views.syncTrendButtons?.();
  App.views.renderColabAnalyticsOnPage?.(d,'colab');

  table('colab-jobs-table',['作业 ID','类型','目标','状态','GPU','CU 消耗','错误信息','操作'],(d.jobs||[]).map(job=>{
    const p=job.payload||{};
    const r=job.result&&typeof job.result==='object'?job.result:{};
    const target=p.title||p.model_name||p.query||p.target||p.inbox_filename||'—';
    const engReq=String(r.engine_requested||p.engine||'').trim();
    const engUsed=String(r.engine_used||'').trim();
    const cands=Array.isArray(r.candidates)?r.candidates:[];
    const targetMeta=[];
    if(engReq)targetMeta.push(colabEngineLabels[engReq]||engReq);
    if(cands.length){
      const okCount=cands.filter(c=>c&&c.status==='succeeded').length;
      targetMeta.push(okCount+'/'+cands.length+' 候选成功'+(engUsed&&engUsed!==engReq?' → '+(colabEngineLabels[engUsed]||engUsed):''));
    }else if(engUsed&&engUsed!==engReq){
      targetMeta.push('→ '+(colabEngineLabels[engUsed]||engUsed));
    }
    if(p.pitch)targetMeta.push('Pitch '+(p.pitch>0?'+'+p.pitch:p.pitch));
    const targetDisplay=target+(targetMeta.length?'（'+targetMeta.join(' · ')+'）':'');
    const gpu=job.assigned_gpu||job.preferred_gpu||'—';
    const cu=job.cu_used!=null?Number(job.cu_used).toFixed(3):'—';
    const failedCands=cands
      .filter(c=>c&&c.status==='failed')
      .map(c=>(colabEngineLabels[c.engine]||c.engine||c.key||'候选')+':'+(colabErrorLabels[c.error_code]||c.error_code||c.error||'失败'));
    const errText=[colabErrorLabels[job.error_code]||job.error_code,job.error,...failedCands].filter(Boolean).join(' · ')||'—';
    const canCancel=job.status==='queued'||job.status==='running';
    const actionNode=canCancel?button('取消',async()=>{
      if(!(await confirmDialog('确认取消 Colab 作业「'+target+'」('+(String(job.id||'').slice(0,8))+')？',{danger:true,confirmLabel:'取消作业'})))return;
      try{await api('colab/jobs/'+encodeURIComponent(job.id)+'/cancel','POST');}
      catch(err){throwColabError(err);}
      notice('已取消作业 '+String(job.id||'').slice(0,8));
      await colabCompute();
    },'danger'):el('span',job.finished_at?dateTime(job.finished_at):dateTime(job.created_at),'muted');
    return [
      el('span',String(job.id||'').slice(0,10),'code-mono'),
      colabJobTypeLabels[job.job_type]||job.job_type||'—',
      targetDisplay,
      pill(colabJobStatusLabels[job.status]||job.status||'—',colabJobStatusVariant[job.status]||'muted'),
      gpu,
      cu,
      errText,
      actionNode
    ];
  }));
}
async function colabCompute({force=false}={}){
  let d;
  try{d=await App.actions.fetchColabOverview(force);}
  catch(err){throwColabError(err);}
  if(!App.core.token)return;
  renderColabOverview(d);
  if(!force&&App.views.isColabWorkerRefreshing?.(d)){
    const nextGen=(App.views.colabFetchGen||0)+1;
    App.views.colabFetchGen=nextGen;
    App.actions.scheduleColabFollowUp?.(nextGen);
  }
}
$('refresh-colab').addEventListener('click',e=>busy(e.target,async()=>{
  if(!(await confirmDiscardTabChanges('colab-compute','刷新 Colab 状态')))return;
  await colabCompute({force:true});
  notice('已同步最新 Colab Worker 状态与 CU 余额');
}));
$('colab-refresh-jobs').addEventListener('click',e=>busy(e.target,async()=>{
  try{renderColabOverview(await App.actions.fetchColabOverview(true));}
  catch(err){throwColabError(err);}
  notice('已刷新 Colab 作业队列与实时余额');
}));
$('colab-terminate-sessions').addEventListener('click',e=>busy(e.target,async()=>{
  if(!(await confirmDialog('确认紧急清退全部活跃 Colab GPU 会话？正在运行的云端 GPU 作业将被立即中止。',{danger:true,confirmLabel:'紧急清退全部会话'})))return;
  let res;
  try{res=await api('colab/terminate-sessions','POST');}
  catch(err){throwColabError(err);}
  notice('已清退会话 '+(res?.terminated_sessions??0)+' 个 · 取消作业 '+(res?.cancelled_jobs??0)+' 个'+(res?.detail?' · '+res.detail:''));
  await colabCompute();
}));
bindFormSubmit('colab-config-form','colab-save',async()=>{
  const timeoutSec=Number($('colab-job-timeout').value);
  const orphanMins=Number($('colab-orphan-minutes').value);
  if(!Number.isInteger(timeoutSec)||timeoutSec<120||timeoutSec>7200)throw Error('默认单作业超时秒数须为 120～7200 的整数');
  if(!Number.isInteger(orphanMins)||orphanMins<5||orphanMins>120)throw Error('孤儿会话自动清退分钟数须为 5～120 的整数');
  const payload={
    enabled:$('colab-enabled').checked,
    job_timeout_seconds:timeoutSec,
    auto_terminate_orphan_minutes:orphanMins
  };
  let next;
  try{next=await api('colab','PUT',payload);}
  catch(err){throwColabError(err);}
  App.views.renderColabOverview(next);
  notice('Colab 算力配置已保存并立即生效');
});
$('colab-reset').addEventListener('click',e=>busy(e.target,async()=>{
  if(!(await confirmDialog('移除后台覆盖值，恢复默认 Colab 算力调度与防失控配置？',{danger:true,confirmLabel:'恢复默认'})))return;
  let next;
  try{next=await api('colab','DELETE');}
  catch(err){throwColabError(err);}
  App.views.renderColabOverview(next);
  notice('已恢复默认 Colab 算力配置');
}));

trackDirty('colab-config-form','Colab 算力配置');

onLogout(()=>{
  for(const id of ['colab-pills','colab-kpi-strip','colab-job-policies-table','colab-jobs-table'])$(id).replaceChildren();
  for(const id of ['colab-state','colab-job-types','colab-config-source','colab-sync-note'])text(id,'');
  $('colab-sync-note').hidden=true;
  for(const id of ['colab-terminate-sessions','colab-save','colab-reset'])$(id).disabled=true;
});

Object.assign(App.views,{colabErrorLabels,renderColabOverview,colabCompute});
Object.assign(App.actions,{throwColabError});
})(App);
