((App)=>{
const {$,text,el,pill,dateTime,table,kpiCard,button,trackDirty,clearDirty,onLogout,bindFormSubmit}=App.core;
const api=(...a)=>App.core.api(...a),busy=(...a)=>App.core.busy(...a),notice=(...a)=>App.core.notice(...a),confirmDialog=(...a)=>App.core.confirmDialog(...a),confirmDiscardTabChanges=(...a)=>App.core.confirmDiscardTabChanges(...a);

const colabErrorLabels={
  colab_unconfigured:'Colab Worker 尚未配置（请检查 COLAB_WORKER_URL / TOKEN）',
  colab_disabled:'Colab 云端算力调度当前已关闭',
  colab_worker_unavailable:'Colab Worker 离线或不可达',
  colab_gpu_not_allowed:'该作业类型不支持所选 GPU 型号',
  colab_job_limit_reached:'Colab 排队/并发作业已达上限',
  colab_invalid_job:'作业类型未注册或参数无效',
  colab_job_not_found:'未找到指定作业',
  colab_job_not_cancellable:'该作业当前状态不可取消',
  colab_pre_dispatch_failed:'作业前置准备失败（预下发中断）',
  job_timeout:'作业执行超时已中止',
  worker_job_lost:'Worker 侧作业记录丢失（可能已重启）',
  emergency_terminated:'已被管理员紧急清退全部会话',
  drive_context_required:'缺少 Google Drive 上下文，无法执行作业',
  song_source_required:'缺少待学原曲音源，无法入队翻唱',
  ref_voice_not_found:'Drive models/ 未找到可用参考干声',
  svc_all_engines_failed:'双引擎 SVC 推理均失败',
  invalid_song_engine:'翻唱引擎参数无效',
  whisper_audio_not_found:'暂存长视频音频未找到',
  whisper_audio_sha256_mismatch:'长视频音频 SHA-256 校验失败',
  whisper_transcribe_failed:'Colab Whisper 转写执行失败'
};
const colabJobTypeLabels={rvc_cover:'翻唱学歌 (SVC/RVC)',rvc_train:'RVC 音色训练',whisper_transcribe:'长视频 Whisper 转写'};
const colabEngineLabels={dual:'双引擎亲挑',yingmusic_svc:'YingMusic-SVC',seed_vc:'Seed-VC',rvc:'RVC'};
const colabJobStatusLabels={queued:'排队中',dispatching:'下发中',running:'运行中',succeeded:'已完成',failed:'失败',cancelled:'已取消'};
const colabJobStatusVariant={queued:'warn',dispatching:'warn',running:'paid',succeeded:'ok',failed:'err',cancelled:'muted'};
const colabRequesterLabels={owner:'Owner',admin:'管理后台',song_studio:'学歌工坊',video_watch:'双轨看片引擎',system:'系统'};

let lastColabData=null;
let colabFormHydrated=false;
let colabActivePollTimer=null;
let colabActivePollInFlight=false;

function formIsDirty(formId){
  if(typeof App.core.isFormDirty==='function')return Boolean(App.core.isFormDirty(formId));
  const f=typeof formId==='string'?$(formId):formId;
  return Boolean(f&&App.core.dirtyRegistry?.get(f)?.dirty);
}
function isActiveColabStatus(status){
  return status==='queued'||status==='dispatching'||status==='running';
}
function hasActiveColabJobs(d){
  return Boolean((d?.jobs||[]).some(j=>j&&isActiveColabStatus(j.status)));
}
function stopColabActivePoll(){
  if(colabActivePollTimer){clearInterval(colabActivePollTimer);colabActivePollTimer=null;}
}
function syncColabActivePoll(d){
  if(!App.core.token||document.hidden||App.core.tab!=='colab-compute'||!hasActiveColabJobs(d)){
    stopColabActivePoll();
    return;
  }
  if(colabActivePollTimer)return;
  colabActivePollTimer=setInterval(()=>{
    if(!App.core.token||document.hidden||App.core.tab!=='colab-compute'){
      stopColabActivePoll();
      return;
    }
    if(colabActivePollInFlight)return;
    colabActivePollInFlight=true;
    (async()=>{
      try{
        const next=await App.actions.fetchColabOverview(false);
        if(!App.core.token||App.core.tab!=='colab-compute')return;
        renderColabOverview(next);
      }catch(err){
        if(err?.name!=='AbortError'&&App.core.token&&App.core.tab==='colab-compute'){
          // 后台静默失败，下个周期重试，不打断编辑
        }
      }finally{
        colabActivePollInFlight=false;
      }
    })();
  },10000);
}
function formatJobDuration(job){
  if(job?.started_at==null||!Number.isFinite(Number(job.started_at)))return '';
  const started=Number(job.started_at);
  const finished=job.finished_at!=null&&Number.isFinite(Number(job.finished_at))?Number(job.finished_at):null;
  if(finished==null&&job.status!=='running'&&job.status!=='dispatching')return '';
  const end=finished??(Date.now()/1000);
  const sec=Math.max(0,Math.round(end-started));
  if(sec<60)return sec+' 秒';
  const h=Math.floor(sec/3600),m=Math.floor((sec%3600)/60),s=sec%60;
  if(h>0)return h+' 时 '+m+' 分';
  return s?(m+' 分 '+s+' 秒'):(m+' 分');
}
function throwColabError(err){
  if(err?.name==='AbortError')throw err;
  const msg=String(err?.message||'操作失败');
  const code=msg.split('（')[0].trim();
  throw Error(colabErrorLabels[code]||msg);
}
function fillColabConfigForm(d){
  const c=d?.config||{};
  $('colab-enabled').checked=Boolean(c.enabled);
  $('colab-job-timeout').value=c.job_timeout_seconds??1800;
  $('colab-orphan-minutes').value=c.auto_terminate_orphan_minutes??20;
  clearDirty('colab-config-form');
  colabFormHydrated=true;
}
function renderColabJobsTable(jobs){
  const list=Array.isArray(jobs)?jobs:[];
  const filter=$('colab-job-status-filter')?.value||'all';
  const filtered=filter==='all'?list:filter==='active'?list.filter(j=>isActiveColabStatus(j?.status)):list.filter(j=>j?.status===filter);
  const emptyText=filter==='all'?'暂无 Colab 作业记录。':'当前筛选条件下没有 Colab 作业。';
  table('colab-jobs-table',['作业 ID','类型','发起方','目标','状态','GPU / 回退','CU 消耗','时间 / 耗时','错误信息','操作'],filtered.map(job=>{
    const p=job.payload||{};
    const r=job.result&&typeof job.result==='object'?job.result:{};
    const bvidTarget=p.bvid?(p.page&&Number(p.page)>1?(p.bvid+' P'+p.page):p.bvid):'';
    const target=p.title||bvidTarget||p.model_name||p.query||p.target||p.inbox_filename||'—';
    const engReq=String(r.engine_requested||p.engine||'').trim();
    const engUsed=String(r.engine_used||'').trim();
    const cands=Array.isArray(r.candidates)?r.candidates:[];
    const targetMeta=[];
    if(engReq)targetMeta.push(colabEngineLabels[engReq]||engReq);
    if(job.job_type==='whisper_transcribe'){
      if(p.model_size)targetMeta.push('Whisper '+p.model_size);
      if(r.segment_count!=null)targetMeta.push(r.segment_count+' 段');
    }
    if(cands.length){
      const okCount=cands.filter(c=>c&&c.status==='succeeded').length;
      targetMeta.push(okCount+'/'+cands.length+' 候选成功'+(engUsed&&engUsed!==engReq?' → '+(colabEngineLabels[engUsed]||engUsed):''));
    }else if(engUsed&&engUsed!==engReq){
      targetMeta.push('→ '+(colabEngineLabels[engUsed]||engUsed));
    }
    if(p.pitch)targetMeta.push('Pitch '+(p.pitch>0?'+'+p.pitch:p.pitch));
    const targetDisplay=target+(targetMeta.length?'（'+targetMeta.join(' · ')+'）':'');
    const requesterRaw=String(job.requester||'').trim();
    const requesterDisplay=colabRequesterLabels[requesterRaw]||requesterRaw||'—';
    const gpu=job.assigned_gpu||job.preferred_gpu||'—';
    const fallbacks=Array.isArray(job.fallback_gpus)?job.fallback_gpus.map(g=>String(g||'').trim()).filter(Boolean):[];
    const gpuNode=fallbacks.length
      ?el('div',[el('span',gpu),el('small','回退 '+fallbacks.join(' → '),'muted')],'stack-xs')
      :gpu;
    const cu=job.cu_used!=null?Number(job.cu_used).toFixed(3):'—';
    const tsLabel=job.finished_at?dateTime(job.finished_at):(job.started_at?dateTime(job.started_at):dateTime(job.created_at));
    const dur=formatJobDuration(job);
    const timeNode=dur
      ?el('div',[el('span',tsLabel),el('small','耗时 '+dur,'muted')],'stack-xs')
      :el('span',tsLabel,'muted');
    const failedCands=cands
      .filter(c=>c&&c.status==='failed')
      .map(c=>(colabEngineLabels[c.engine]||c.engine||c.key||'候选')+':'+(colabErrorLabels[c.error_code]||c.error_code||c.error||'失败'));
    const errText=[colabErrorLabels[job.error_code]||job.error_code,job.error,...failedCands].filter(Boolean).join(' · ')||'—';
    const canCancel=isActiveColabStatus(job.status);
    const actionNode=canCancel?button('取消',async()=>{
      if(!(await confirmDialog('确认取消 Colab 作业「'+target+'」('+(String(job.id||'').slice(0,8))+')？',{danger:true,confirmLabel:'取消作业'})))return;
      try{await api('colab/jobs/'+encodeURIComponent(job.id)+'/cancel','POST');}
      catch(err){throwColabError(err);}
      notice('已取消作业 '+String(job.id||'').slice(0,8));
      await colabCompute({force:false});
    },'danger'):el('span','—','muted');
    return [
      el('span',String(job.id||'').slice(0,10),'code-mono'),
      colabJobTypeLabels[job.job_type]||job.job_type||'—',
      requesterDisplay,
      targetDisplay,
      pill(colabJobStatusLabels[job.status]||job.status||'—',colabJobStatusVariant[job.status]||'muted'),
      gpuNode,
      cu,
      timeNode,
      errText,
      actionNode
    ];
  }),emptyText);
}
function renderColabStatus(d){
  if(!d)return;
  lastColabData=d;
  App.views.cachedColabOverview=d;
  App.views.colabUnavailableReason='';
  const w=d.worker||{},c=d.config||{},t=d.today||{};
  const jobs=Array.isArray(d.jobs)?d.jobs:[];
  const dispatchingJobs=jobs.filter(j=>j?.status==='dispatching');
  const runningJobs=jobs.filter(j=>j?.status==='running');
  const queuedJobs=jobs.filter(j=>j?.status==='queued');
  const activeCount=runningJobs.length+dispatchingJobs.length;
  const refreshing=typeof App.views.isColabWorkerRefreshing==='function'?App.views.isColabWorkerRefreshing(d):Boolean(d.worker_refreshing||w.refreshing);
  App.views.setColabSyncNote?.('colab-sync-note',d);
  const fmtTtl=sec=>App.views.formatTtlCompact?App.views.formatTtlCompact(sec):(sec+' 秒');
  const warmSessions=Array.isArray(d.warm_sessions)?d.warm_sessions:(Array.isArray(w.warm_sessions)?w.warm_sessions:[]);
  const warmLead=warmSessions[0]||null;
  const hasActive=(w.active_sessions||0)>0||Boolean(w.running_job_id)||activeCount>0;
  $('colab-pills').replaceChildren(...[
    d.configured?pill('Worker 已配置','ok'):pill('未配置 COLAB_WORKER_URL','muted'),
    w.reachable?pill('Worker 在线','ok'):refreshing?pill('正在连接 Worker…','warn'):pill(d.configured?'Worker 离线':'未连接',d.configured?'err':'muted'),
    c.enabled?pill('调度开启 · 按模块自选 GPU','vertex'):pill('调度已暂停','warn'),
    refreshing?pill('正在后台同步最新 CU 余额…','warn'):null,
    hasActive?pill('活跃会话 '+(w.active_sessions||0)+(w.running_job_id?' · 作业 '+String(w.running_job_id).slice(0,8):'')+(dispatchingJobs.length?' · 下发中 '+dispatchingJobs.length:''),'paid'):pill('当前无活跃会话','muted'),
    warmLead?pill('热机保活 '+warmSessions.length+' · '+String(warmLead.gpu||'L4')+' 剩余 '+fmtTtl(warmLead.remaining_ttl_seconds),'ok'):null
  ].filter(Boolean));
  const cuAvail=w.compute_units!=null?Number(w.compute_units):null;
  const jobsCount=Number(t.jobs_count??0);
  const cuUsed=Number(t.cu_used??0);
  const cuBalanceNote=refreshing
    ?(cuAvail!=null?'正在后台同步最新 CU 余额…（当前为缓存值）':'正在后台同步最新 CU 余额…')
    :(w.reachable?'Colab 账号实时可用算力余额':'Worker 离线时暂不可查询');
  const runNoteParts=[];
  if(w.running_job_id)runNoteParts.push('运行作业 '+String(w.running_job_id).slice(0,12));
  if(dispatchingJobs.length)runNoteParts.push('下发中 '+dispatchingJobs.length+' 项');
  if(!w.running_job_id&&runningJobs.length)runNoteParts.push('运行中 '+runningJobs.length+' 项');
  if(queuedJobs.length)runNoteParts.push('排队 '+queuedJobs.length+' 项');
  const runNote=runNoteParts.length?runNoteParts.join(' · '):'暂无运行中作业';
  $('colab-kpi-strip').replaceChildren(
    kpiCard('Compute Units 余额',cuAvail!=null?cuAvail.toFixed(2)+' CU':(refreshing?'同步中…':'未知'),cuBalanceNote,cuAvail!=null?(cuAvail<2?'warn':'ok'):''),
    kpiCard('运行中会话 / 作业',String(w.active_sessions??0)+' 会话'+(activeCount>0?' · '+activeCount+' 作业':''),runNote,hasActive?'accent':''),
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

  text('colab-config-source',(d.source==='sqlite'||d.source==='admin')?'当前配置来源：后台 SQLite 覆盖（重启保留）':'当前配置来源：默认 / 环境变量配置');
  $('colab-save').disabled=false;
  $('colab-reset').disabled=false;
  $('colab-terminate-sessions').disabled=!d.configured;
  App.views.syncTrendButtons?.();
  App.views.renderColabAnalyticsOnPage?.(d,'colab');
  renderColabJobsTable(jobs);
  syncColabActivePoll(d);
}
function renderColabOverview(d,{forceForm=false}={}){
  if(!d)return;
  renderColabStatus(d);
  if(forceForm||!colabFormHydrated||!formIsDirty('colab-config-form')){
    fillColabConfigForm(d);
  }
}
async function colabCompute({force=false,forceForm=false}={}){
  let d;
  try{d=await App.actions.fetchColabOverview(force);}
  catch(err){throwColabError(err);}
  if(!App.core.token)return;
  renderColabOverview(d,{forceForm});
  if(!force&&App.views.isColabWorkerRefreshing?.(d)){
    const nextGen=(App.views.colabFetchGen||0)+1;
    App.views.colabFetchGen=nextGen;
    App.actions.scheduleColabFollowUp?.(nextGen);
  }
}
$('colab-job-status-filter').addEventListener('change',()=>{
  renderColabJobsTable(lastColabData?.jobs||[]);
});
$('refresh-colab').addEventListener('click',e=>busy(e.target,async()=>{
  if(!(await confirmDiscardTabChanges('colab-compute','强制探测 Worker')))return;
  await colabCompute({force:true,forceForm:true});
  notice('已强制探测最新 Colab Worker 状态与 CU 余额');
}));
$('colab-refresh-jobs').addEventListener('click',e=>busy(e.target,async()=>{
  try{renderColabOverview(await App.actions.fetchColabOverview(false));}
  catch(err){throwColabError(err);}
  notice('已刷新 Colab 作业队列');
}));
$('colab-terminate-sessions').addEventListener('click',e=>busy(e.target,async()=>{
  if(!(await confirmDialog('确认紧急清退全部活跃 Colab GPU 会话？正在运行的云端 GPU 作业将被立即中止。',{danger:true,confirmLabel:'紧急清退全部会话'})))return;
  let res;
  try{res=await api('colab/terminate-sessions','POST');}
  catch(err){throwColabError(err);}
  notice('已清退会话 '+(res?.terminated_sessions??0)+' 个 · 取消作业 '+(res?.cancelled_jobs??0)+' 个'+(res?.detail?' · '+res.detail:''));
  await colabCompute({force:false});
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
  App.views.renderColabOverview(next,{forceForm:true});
  notice('Colab 算力配置已保存并立即生效');
});
$('colab-reset').addEventListener('click',e=>busy(e.target,async()=>{
  if(!(await confirmDialog('移除后台覆盖值，恢复默认 Colab 算力调度与防失控配置？',{danger:true,confirmLabel:'恢复默认'})))return;
  let next;
  try{next=await api('colab','DELETE');}
  catch(err){throwColabError(err);}
  App.views.renderColabOverview(next,{forceForm:true});
  notice('已恢复默认 Colab 算力配置');
}));

document.addEventListener('visibilitychange',()=>{
  if(document.hidden)stopColabActivePoll();
  else if(App.core.token&&App.core.tab==='colab-compute'&&hasActiveColabJobs(lastColabData))syncColabActivePoll(lastColabData);
});
window.addEventListener('hashchange',()=>{
  if(App.core.tab!=='colab-compute')stopColabActivePoll();
});

trackDirty('colab-config-form','Colab 算力配置');

onLogout(()=>{
  stopColabActivePoll();
  colabActivePollInFlight=false;
  lastColabData=null;
  colabFormHydrated=false;
  if($('colab-job-status-filter'))$('colab-job-status-filter').value='all';
  for(const id of ['colab-pills','colab-kpi-strip','colab-job-policies-table','colab-jobs-table'])$(id).replaceChildren();
  for(const id of ['colab-state','colab-job-types','colab-config-source','colab-sync-note'])text(id,'');
  $('colab-sync-note').hidden=true;
  for(const id of ['colab-terminate-sessions','colab-save','colab-reset'])$(id).disabled=true;
});

Object.assign(App.views,{
  colabErrorLabels,colabJobStatusLabels,colabJobStatusVariant,
  renderColabStatus,fillColabConfigForm,renderColabJobsTable,renderColabOverview,colabCompute,stopColabActivePoll
});
Object.assign(App.actions,{throwColabError});
})(App);
