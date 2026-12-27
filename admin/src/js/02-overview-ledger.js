((App)=>{
const {$,text,el,pill,usd,money,dateTime,lifeFmt,table,kpiCard,trackDirty,markDirty,clearDirty,onLogout,bindFormSubmit,zoneLabel,loadJsonFileInto}=App.core;
const api=(...a)=>App.core.api(...a),busy=(...a)=>App.core.busy(...a),notice=(...a)=>App.core.notice(...a),confirmDialog=(...a)=>App.core.confirmDialog(...a),confirmDiscardTabChanges=(...a)=>App.core.confirmDiscardTabChanges(...a);

let gcpBillingState=null;
let accountBalanceState=null;
let cachedProvidersOverview=null;
let cachedGcpOverview=null;
let cachedColabOverview=null;
let cachedSystemModules=null;
let colabUnavailableReason='';
let lastOverviewDash=null;
let lastLedgerDash=null;
let cloudTrendDays=14;
let colabFetchGen=0;
let ledgerFetchGen=0,billingFetchGen=0;
let colabAutoRefreshTimer=null;
let colabLoading=false;
let overviewLightweightTicks=0;
let overviewCloudFoldInitialized=false;

function formIsDirty(formId){
  if(typeof App.core.isFormDirty==='function')return Boolean(App.core.isFormDirty(formId));
  const f=typeof formId==='string'?$(formId):formId;
  return Boolean(f&&App.core.dirtyRegistry?.get(f)?.dirty);
}

function clearColabAutoRefresh(){
  if(colabAutoRefreshTimer){clearTimeout(colabAutoRefreshTimer);colabAutoRefreshTimer=null;}
}
function isColabWorkerRefreshing(colab){
  return Boolean(colab&&(colab.worker_refreshing||colab.worker?.refreshing));
}
function colabSyncNoteText(colab){
  if(!colab||colab.configured===false)return '';
  if(isColabWorkerRefreshing(colab))return '正在后台同步最新 CU 余额…';
  if(colab.worker?.reachable===false)return colab.worker.compute_units==null?'Worker 离线，无法查询余额':'Worker 离线，显示上次获取的 CU 余额';
  if(colab.worker_cached&&colab.worker_cache_age_seconds!=null&&Number.isFinite(Number(colab.worker_cache_age_seconds))){
    const age=Math.max(0,Math.round(Number(colab.worker_cache_age_seconds)));
    return age<=1?'刚刚同步 · 缓存命中':'缓存快照（约 '+age+' 秒前）· 点击刷新可现查最新 CU 余额';
  }
  return '';
}
function setColabSyncNote(id,colab,overrideText=''){
  const node=$(id);
  if(!node)return;
  const msg=overrideText||colabSyncNoteText(colab);
  node.textContent=msg;
  node.hidden=!msg;
}
async function fetchColabOverview(force=false){
  if(force){
    try{
      return await api('colab/refresh','POST');
    }catch(err){
      if(err?.name==='AbortError'||!App.core.token)throw err;
      if(/HTTP (?:404|405)|not found/i.test(String(err?.message||'')))return api('colab');
      throw err;
    }
  }
  return api('colab');
}
function applyColabOverviewUpdate(colab,unavailReason=''){
  cachedColabOverview=colab;
  colabUnavailableReason=unavailReason;
  renderUnifiedCloudColab(colab,unavailReason);
  if(lastOverviewDash){
    renderOverviewHealth(lastOverviewDash,cachedSystemModules,colab);
    renderOverviewRoutingGcp(lastOverviewDash,cachedProvidersOverview,cachedGcpOverview,colab);
  }
  if(colab&&App.core.tab==='colab-compute'&&typeof App.views.renderColabOverview==='function'){
    App.views.renderColabOverview(colab);
  }
}
function scheduleColabFollowUp(gen){
  clearColabAutoRefresh();
  colabAutoRefreshTimer=setTimeout(()=>{
    colabAutoRefreshTimer=null;
    if(!App.core.token||document.hidden||gen!==colabFetchGen)return;
    refreshColabAsync({force:false,allowAutoRetry:false});
  },3000);
}
function refreshColabAsync({force=false,allowAutoRetry=true}={}){
  const signal=force?App.core.sessionRequests.signal:App.core.tabRequests.signal;
  const gen=++colabFetchGen;
  clearColabAutoRefresh();
  colabLoading=true;
  return fetchColabOverview(force).then(data=>{
    if(!App.core.token||signal.aborted||gen!==colabFetchGen){
      if(gen===colabFetchGen)colabLoading=false;
      return null;
    }
    colabLoading=false;
    applyColabOverviewUpdate(data,'');
    if(allowAutoRetry&&isColabWorkerRefreshing(data)){
      scheduleColabFollowUp(gen);
    }
    return data;
  }).catch(err=>{
    if(!App.core.token||signal.aborted||gen!==colabFetchGen||err?.name==='AbortError'){
      if(gen===colabFetchGen)colabLoading=false;
      return null;
    }
    colabLoading=false;
    const rawMsg=err?.message||'colab_unconfigured';
    const labels=App.views.colabErrorLabels||null;
    const reason=labels?.[rawMsg]||rawMsg;
    applyColabOverviewUpdate(null,reason);
    return null;
  });
}

const SVG_NS='http://www.w3.org/2000/svg';
function svgEl(tag,attrs={},cls=''){
  const node=document.createElementNS(SVG_NS,tag);
  if(cls)node.setAttribute('class',cls);
  for(const [k,v] of Object.entries(attrs)){
    if(v!==undefined&&v!==null)node.setAttribute(k,String(v));
  }
  return node;
}
function signedUsd(value,digits=4){
  if(value===null||value===undefined||value==='')return '—';
  const n=Number(value);
  if(!Number.isFinite(n))return '—';
  return (n>0?'+$':n<0?'-$':'$')+Math.abs(n).toFixed(digits);
}
function pctText(ratio,digits=1){
  if(ratio===null||ratio===undefined||!Number.isFinite(Number(ratio)))return '—';
  return (Number(ratio)*100).toFixed(digits)+'%';
}
function formatTtlCompact(sec){
  const n=Math.max(0,Math.round(Number(sec)||0));
  if(n<=0)return '即将释放';
  if(n<60)return n+' 秒';
  const m=Math.floor(n/60),r=n%60;
  return r?(m+' 分 '+r+' 秒'):(m+' 分钟');
}
function gcpReconcilePill(status){
  if(status==='in_sync')return pill('账单对账已对齐','ok');
  if(status==='export_lag')return pill('导出延迟正常','warn');
  if(status==='drift_detected')return pill('账单与估算存在差额','err');
  return pill('账单尚未对账','muted');
}
function resolveGcpReconciliation(gcp,dashUsage){
  if(gcp?.reconciliation&&typeof gcp.reconciliation==='object')return gcp.reconciliation;
  const bq=gcp?.bigquery||{},mon=gcp?.monitoring||{};
  const lifeEst=dashUsage?.cost_estimates?.lifetime||null;
  const localCharged=Number(lifeEst?.charged_microdollars??0)/1e6;
  const localEst=lifeEst?.estimated_microdollars!=null?Number(lifeEst.estimated_microdollars)/1e6:null;
  const useEst=localEst!=null&&Boolean(lifeEst?.complete);
  const localRef=useEst?localEst:localCharged;
  const initial=Number(bq.initial_credits_usd??gcp?.config?.initial_credits_usd??0);
  const used=Number(bq.credits_used_usd??0);
  const util=initial>0?Math.min(10,Math.max(0,used/initial)):null;
  if(!bq.synced){
    return{
      status:'not_synced',
      billing_actual_usd:null,
      billing_net_usd:null,
      billing_plus_unsettled_usd:null,
      local_estimated_usd:localEst,
      local_charged_usd:localCharged,
      local_reference_usd:localRef,
      local_reference_basis:useEst?'estimated':'charged',
      cost_delta_usd:null,
      cost_delta_after_unsettled_usd:null,
      cost_delta_ratio:null,
      credit_utilization_ratio:util,
      monitoring_status:mon.status||'not_synced',
      last_sync_at:bq.last_sync_at??null
    };
  }
  const actual=Number(bq.gross_cost_usd??0);
  const netUsd=Number(bq.net_cost_usd??0);
  const unsettled=Number(bq.unsettled_local_usd??0);
  const plusUnsettled=actual+unsettled;
  const delta=actual-localRef;
  const deltaAfter=plusUnsettled-localRef;
  const denom=Math.max(Math.abs(actual),Math.abs(localRef));
  const ratio=denom===0?0:Math.abs(delta)/denom;
  const afterDenom=Math.max(Math.abs(plusUnsettled),Math.abs(localRef));
  let status='drift_detected';
  if(Math.abs(delta)<=0.05||ratio<=0.05)status='in_sync';
  else if(delta<0&&unsettled>0&&Math.abs(deltaAfter)<=Math.max(0.05,0.1*afterDenom))status='export_lag';
  return{
    status,
    billing_actual_usd:actual,
    billing_net_usd:netUsd,
    billing_plus_unsettled_usd:plusUnsettled,
    local_estimated_usd:localEst,
    local_charged_usd:localCharged,
    local_reference_usd:localRef,
    local_reference_basis:useEst?'estimated':'charged',
    cost_delta_usd:delta,
    cost_delta_after_unsettled_usd:deltaAfter,
    cost_delta_ratio:ratio,
    credit_utilization_ratio:util,
    monitoring_status:mon.status||'not_synced',
    last_sync_at:bq.last_sync_at??null
  };
}
function normalizeColabAnalytics(colab){
  if(!colab||typeof colab!=='object')return null;
  const jobs=Array.isArray(colab.jobs)?colab.jobs:[];
  const warmSessions=Array.isArray(colab.warm_sessions)?colab.warm_sessions:(Array.isArray(colab.worker?.warm_sessions)?colab.worker.warm_sessions:[]);
  const cuTrend=Array.isArray(colab.cu_trend)?colab.cu_trend:null;
  const gpuBreakdown=Array.isArray(colab.gpu_breakdown)?colab.gpu_breakdown:null;
  const accel=colab.acceleration_stats&&typeof colab.acceleration_stats==='object'?colab.acceleration_stats:null;
  let summary=colab.summary&&typeof colab.summary==='object'?colab.summary:null;
  if(!summary){
    let succ=0,fail=0,canc=0,run=0,q=0,cuSum=0;
    for(const j of jobs){
      if(j.status==='succeeded')succ++;
      else if(j.status==='failed')fail++;
      else if(j.status==='cancelled')canc++;
      else if(j.status==='running'||j.status==='dispatching')run++;
      else if(j.status==='queued')q++;
      if(j.cu_used!=null&&Number.isFinite(Number(j.cu_used)))cuSum+=Number(j.cu_used);
    }
    const fin=succ+fail;
    summary={
      total_jobs:jobs.length,
      succeeded_jobs:succ,
      failed_jobs:fail,
      cancelled_jobs:canc,
      running_jobs:run,
      queued_jobs:q,
      success_rate:fin>0?succ/fin:null,
      total_cu_used:cuSum,
      last_14d_cu_used:null,
      last_30d_cu_used:null,
      last_14d_jobs:null,
      last_30d_jobs:null,
      derived_legacy:true
    };
  }
  return{summary,warmSessions,cuTrend,gpuBreakdown,accel};
}
function syncTrendButtons(){
  for(const [id,dVal] of [['cloud-trend-14d',14],['cloud-trend-30d',30],['colab-trend-14d',14],['colab-trend-30d',30]]){
    const btn=$(id);
    if(btn)btn.setAttribute('aria-pressed',String(cloudTrendDays===dVal));
  }
}
function renderWarmSessionsList(containerId,warmSessions,accel,isReachable,isConfigured){
  const box=$(containerId);
  if(!box)return;
  box.replaceChildren();
  if(!isConfigured){
    box.append(el('p','Colab 尚未配置 COLAB_WORKER_URL，热会话保活未启用。','warm-strip-idle'));
    return;
  }
  if(Array.isArray(warmSessions)&&warmSessions.length>0){
    for(const s of warmSessions){
      const card=el('div',undefined,'warm-card');
      const head=el('div',undefined,'warm-card-head');
      const gpuLabel=String(s.gpu||'GPU');
      const ready=Boolean(s.setup_ready);
      head.append(
        pill('热机 '+gpuLabel,'vertex'),
        pill(ready?'环境就绪':'初始化中',ready?'ok':'warn'),
        el('span',String(s.session_name||'session').slice(0,20),'code-mono')
      );
      const ttlTotal=Math.max(1,Number(s.idle_ttl_seconds||360));
      const ttlRem=Math.max(0,Number(s.remaining_ttl_seconds??0));
      const bar=el('progress');
      bar.max=100;
      bar.value=Math.min(100,Math.max(0,(ttlRem/ttlTotal)*100));
      bar.setAttribute('aria-label',gpuLabel+' 热会话剩余保活时间 '+formatTtlCompact(ttlRem));
      const meta=el('div',undefined,'warm-card-meta');
      meta.append(
        el('span','剩余 TTL '+formatTtlCompact(ttlRem)+' / '+formatTtlCompact(ttlTotal)),
        el('span','已复用 '+Number(s.reuse_count||0)+' 次')
      );
      card.append(head,bar,meta);
      box.append(card);
    }
    return;
  }
  let idleText='当前无保活中的热会话';
  if(accel&&typeof accel==='object'){
    if(accel.warm_pool_enabled){
      const allowed=Array.isArray(accel.warm_allowed_gpus)&&accel.warm_allowed_gpus.length?accel.warm_allowed_gpus.join(' / '):'L4 / T4';
      idleText+=' · 策略：'+allowed+' 完工保活 '+formatTtlCompact(accel.warm_idle_ttl_seconds||360)+'（上限 '+formatTtlCompact(accel.warm_max_ttl_seconds||900)+'，H100/A100/G4 不保活）';
    }else{
      idleText+=' · 短时热保活当前已关闭（任务结束后立即释放运行时）';
    }
  }else if(!isReachable){
    idleText+='（Worker 离线或暂不可达）';
  }else{
    idleText+='（旧版引擎暂未上报热会话池明细）';
  }
  box.append(el('p',idleText,'warm-strip-idle'));
}
function renderCuTrendChart(chartId,readoutId,noteId,trendRaw,days){
  const host=$(chartId);
  if(!host)return;
  host.replaceChildren();
  if(!Array.isArray(trendRaw)||trendRaw.length===0){
    host.append(el('p','当前引擎未返回每日 CU 消耗趋势数据（升级后端或等待作业执行后将自动绘制）。','empty-state'));
    text(readoutId,'暂无趋势数据');
    text(noteId,'已启用旧版引擎降级展示，不影响基础配额与作业队列操作。');
    return;
  }
  const points=trendRaw.slice(-days).map(raw=>({
    date:String(raw?.date||''),
    cu:Math.max(0,Number(raw?.cu_used)||0),
    jobs:Math.max(0,Number(raw?.jobs)||0),
    succeeded:Math.max(0,Number(raw?.succeeded)||0),
    failed:Math.max(0,Number(raw?.failed)||0),
    cancelled:Math.max(0,Number(raw?.cancelled)||0)
  }));
  const totalCu=points.reduce((s,p)=>s+p.cu,0);
  const totalJobs=points.reduce((s,p)=>s+p.jobs,0);
  const totalSucc=points.reduce((s,p)=>s+p.succeeded,0);
  const totalFail=points.reduce((s,p)=>s+p.failed,0);
  const maxCu=points.reduce((m,p)=>Math.max(m,p.cu),0);
  const maxJobs=points.reduce((m,p)=>Math.max(m,p.jobs),0);
  const summaryLine='近 '+points.length+' 天合计：'+totalCu.toFixed(3)+' CU · '+totalJobs+' 次作业（成功 '+totalSucc+' / 失败 '+totalFail+'）';
  text(readoutId,summaryLine);

  const W=640,H=214,padL=46,padR=38,padT=18,padB=34;
  const plotW=W-padL-padR,plotH=H-padT-padB;
  const cuTop=maxCu>0?maxCu*1.18:1;
  const jobsTop=maxJobs>0?Math.max(maxJobs,2)*1.18:4;

  const svg=svgEl('svg',{viewBox:'0 0 '+W+' '+H,role:'img','aria-label':'近 '+points.length+' 天 Colab 每日 CU 消耗与作业数趋势图'},'cloud-chart-svg');
  const gridSteps=3;
  for(let step=0;step<=gridSteps;step++){
    const ratio=step/gridSteps;
    const y=padT+plotH*(1-ratio);
    svg.append(svgEl('line',{x1:padL,y1:y.toFixed(1),x2:W-padR,y2:y.toFixed(1)},step===0?'cu-axis-line':'cu-grid'));
    const cuVal=cuTop*ratio;
    const leftLbl=svgEl('text',{x:padL-6,y:(y+3.5).toFixed(1),'text-anchor':'end'},'cu-axis-text');
    leftLbl.textContent=cuVal>=10?cuVal.toFixed(1):cuVal.toFixed(2);
    svg.append(leftLbl);
    const rightLbl=svgEl('text',{x:W-padR+6,y:(y+3.5).toFixed(1),'text-anchor':'start'},'cu-axis-right');
    rightLbl.textContent=String(Math.round(jobsTop*ratio));
    svg.append(rightLbl);
  }
  const leftUnit=svgEl('text',{x:padL-6,y:11,'text-anchor':'end'},'cu-axis-text');
  leftUnit.textContent='CU';
  const rightUnit=svgEl('text',{x:W-padR+6,y:11,'text-anchor':'start'},'cu-axis-right');
  rightUnit.textContent='作业';
  svg.append(leftUnit,rightUnit);

  const count=points.length;
  const slotW=plotW/count;
  const barW=Math.max(4,Math.min(22,slotW*0.54));
  const barNodes=[];
  const dotNodes=[];
  const lineCoords=[];
  const tickStep=count>16?5:2;

  for(let i=0;i<count;i++){
    const pt=points[i];
    const cx=padL+(i+0.5)*slotW;
    const barH=pt.cu>0?Math.max(3,(pt.cu/cuTop)*plotH):2;
    const barY=padT+plotH-barH;
    const rect=svgEl('rect',{
      x:(cx-barW/2).toFixed(1),
      y:barY.toFixed(1),
      width:barW.toFixed(1),
      height:barH.toFixed(1),
      rx:pt.cu>0?'3':'1'
    },pt.cu>0?'cu-bar':'cu-bar-zero');
    svg.append(rect);
    barNodes.push(rect);

    const jy=padT+plotH-(pt.jobs/jobsTop)*plotH;
    lineCoords.push(cx.toFixed(1)+','+jy.toFixed(1));
    if(i===0||i===count-1||i%tickStep===0){
      const tick=svgEl('text',{x:cx.toFixed(1),y:(H-12).toFixed(1),'text-anchor':'middle'},'cu-axis-text');
      tick.textContent=pt.date.length>=10?pt.date.slice(5):pt.date;
      svg.append(tick);
    }
  }
  if(maxJobs>0&&lineCoords.length>1){
    svg.append(svgEl('polyline',{points:lineCoords.join(' ')},'cu-line'));
  }
  for(let i=0;i<count;i++){
    const pt=points[i];
    const cx=padL+(i+0.5)*slotW;
    const jy=padT+plotH-(pt.jobs/jobsTop)*plotH;
    const dot=svgEl('circle',{cx:cx.toFixed(1),cy:jy.toFixed(1),r:pt.jobs>0?'3.4':'2'},'cu-dot');
    if(maxJobs===0)dot.setAttribute('opacity','0.35');
    svg.append(dot);
    dotNodes.push(dot);
  }
  const setHover=idx=>{
    for(let j=0;j<count;j++){
      const hasCu=points[j].cu>0;
      barNodes[j].setAttribute('class',j===idx?'cu-bar-active':(hasCu?'cu-bar':'cu-bar-zero'));
      dotNodes[j].setAttribute('class',j===idx?'cu-dot-active':'cu-dot');
    }
    if(idx>=0&&idx<count){
      const pt=points[idx];
      text(readoutId,pt.date+' · 消耗 '+pt.cu.toFixed(3)+' CU · 作业 '+pt.jobs+' 次（成功 '+pt.succeeded+' / 失败 '+pt.failed+(pt.cancelled?' / 取消 '+pt.cancelled:'')+'）');
    }else{
      text(readoutId,summaryLine);
    }
  };
  for(let i=0;i<count;i++){
    const pt=points[i];
    const hit=svgEl('rect',{
      x:(padL+i*slotW).toFixed(1),
      y:String(padT),
      width:slotW.toFixed(1),
      height:String(plotH),
      tabindex:'0',
      role:'button',
      'aria-label':pt.date+' 消耗 '+pt.cu.toFixed(3)+' CU，作业 '+pt.jobs+' 次'
    },'cu-hit');
    const tip=svgEl('title');
    tip.textContent=pt.date+' · '+pt.cu.toFixed(3)+' CU · '+pt.jobs+' 次作业';
    hit.append(tip);
    hit.addEventListener('mouseenter',()=>setHover(i));
    hit.addEventListener('focus',()=>setHover(i));
    hit.addEventListener('click',()=>setHover(i));
    hit.addEventListener('mouseleave',()=>setHover(-1));
    hit.addEventListener('blur',()=>setHover(-1));
    svg.append(hit);
  }
  host.append(svg);
  if(totalCu===0&&totalJobs===0){
    text(noteId,'近 '+points.length+' 天内暂无 Colab 作业与 CU 消耗记录；提交学歌或训练任务后将自动绘制趋势。');
  }else{
    text(noteId,'左轴为每日 CU 消耗（柱状），右轴为每日作业次数（折线）；周期按当前统计时区自然日聚合。');
  }
}
function renderGpuBreakdownList(containerId,breakdown){
  const box=$(containerId);
  if(!box)return;
  box.replaceChildren();
  if(!Array.isArray(breakdown)){
    box.append(el('p','当前引擎未返回按 GPU 类型的消耗分布（旧版引擎降级）。','empty-state'));
    return;
  }
  if(!breakdown.length){
    box.append(el('p','暂无按 GPU 类型归属的作业记录。','empty-state'));
    return;
  }
  const totalJobs=breakdown.reduce((s,r)=>s+Math.max(0,Number(r?.jobs)||0),0);
  const totalCu=breakdown.reduce((s,r)=>s+Math.max(0,Number(r?.cu_used)||0),0);
  for(const item of breakdown){
    const gpu=String(item?.gpu||'UNKNOWN');
    const jobs=Math.max(0,Number(item?.jobs)||0);
    const succ=Math.max(0,Number(item?.succeeded)||0);
    const fail=Math.max(0,Number(item?.failed)||0);
    const cu=Math.max(0,Number(item?.cu_used)||0);
    const share=item?.cu_share!=null&&totalCu>0?Math.min(1,Math.max(0,Number(item.cu_share)||0)):(totalJobs>0?jobs/totalJobs:0);
    const isWarmEligible=gpu==='L4'||gpu==='T4';
    const row=el('div',undefined,'cloud-meter-row');
    const head=el('div',undefined,'cloud-meter-head');
    const title=el('span',undefined,'cloud-meter-title');
    title.append(pill(gpu,isWarmEligible?'ok':'paid'),el('span',jobs+' 次作业','cloud-meter-meta'));
    head.append(title,el('span',cu.toFixed(3)+' CU · '+pctText(share),'cloud-meter-val'));
    const bar=el('progress');
    bar.max=100;
    bar.value=share*100;
    bar.dataset.tone=isWarmEligible?'ok':'vertex';
    bar.setAttribute('aria-label',gpu+' CU 占比 '+pctText(share));
    const meta=el('div','成功 '+succ+' / 失败 '+fail+(isWarmEligible?' · 支持短时热保活':' · 高价卡禁保活'),'cloud-meter-meta');
    row.append(head,bar,meta);
    box.append(row);
  }
}
function renderAccelStatsList(containerId,noteId,accel){
  const box=$(containerId);
  if(!box)return;
  box.replaceChildren();
  if(!accel||typeof accel!=='object'){
    box.append(el('p','当前引擎未上报三级加速效率指标（Drive 直传 / 热机复用 / 权重缓存）。','empty-state'));
    text(noteId,'升级 Colab Worker 与控制面后将自动汇聚方案 1+2+3 命中率。');
    return;
  }
  const metrics=[
    {label:'Drive 直传（方案 1）',hits:Number(accel.drive_direct_jobs)||0,misses:Number(accel.drive_direct_fallbacks)||0,hitText:'直传',missText:'WS 回退',tone:'ok'},
    {label:'热机复用（方案 2）',hits:Number(accel.warm_reuse_hits)||0,misses:Number(accel.warm_cold_starts)||0,hitText:'热复用',missText:'冷启动',tone:'vertex'},
    {label:'高频权重缓存（方案 3）',hits:Number(accel.cache_weight_hits)||0,misses:Number(accel.cache_weight_misses)||0,hitText:'命中',missText:'未命中',tone:'ok'},
    {label:'Venv 镜像缓存（方案 3）',hits:Number(accel.cache_venv_hits)||0,misses:Number(accel.cache_venv_misses)||0,hitText:'命中',missText:'未命中',tone:'vertex'}
  ];
  for(const m of metrics){
    const total=m.hits+m.misses;
    const rate=total>0?m.hits/total:null;
    const row=el('div',undefined,'cloud-meter-row');
    const head=el('div',undefined,'cloud-meter-head');
    head.append(el('span',m.label,'cloud-meter-title'),el('span',rate!=null?pctText(rate):'暂无样本','cloud-meter-val'));
    const bar=el('progress');
    bar.max=100;
    bar.value=rate!=null?rate*100:0;
    bar.dataset.tone=m.tone;
    bar.setAttribute('aria-label',m.label+' 命中率 '+(rate!=null?pctText(rate):'暂无样本'));
    const meta=el('div',m.hitText+' '+m.hits+' 次 · '+m.missText+' '+m.misses+' 次','cloud-meter-meta');
    row.append(head,bar,meta);
    box.append(row);
  }
  const allowed=Array.isArray(accel.warm_allowed_gpus)&&accel.warm_allowed_gpus.length?accel.warm_allowed_gpus.join('/'):'L4/T4';
  text(noteId,'已观测作业 '+Number(accel.measured_jobs||0)+' 次 · 热保活'+(accel.warm_pool_enabled?('开启（'+allowed+' · TTL '+formatTtlCompact(accel.warm_idle_ttl_seconds||360)+' · 当前活跃 '+Number(accel.warm_active_count||0)+'）'):'未开启'));
}
function renderColabAnalyticsOnPage(colab,prefix){
  const norm=normalizeColabAnalytics(colab);
  const w=colab?.worker||{};
  const isConfigured=Boolean(colab?.configured);
  const isReachable=Boolean(w.reachable);
  renderWarmSessionsList(prefix+'-warm-sessions',norm?.warmSessions||[],norm?.accel||null,isReachable,isConfigured);
  renderCuTrendChart(prefix+'-cu-chart',prefix+'-trend-readout',prefix+'-cu-chart-note',norm?.cuTrend||null,cloudTrendDays);
  renderGpuBreakdownList(prefix+'-gpu-breakdown',norm?.gpuBreakdown??null);
  renderAccelStatsList(prefix+'-accel-stats',prefix+'-accel-note',norm?.accel||null);
}
function renderUnifiedCloudGcp(gcp,bal,dashUsage){
  const c=gcp?.config||{},bq=gcp?.bigquery||{},mon=gcp?.monitoring||{};
  const rec=resolveGcpReconciliation(gcp,dashUsage);
  const bqSynced=Boolean(bq.synced);
  const initial=Number(bq.initial_credits_usd??c.initial_credits_usd??0);
  const used=Number(bq.credits_used_usd??0);
  const bqExhausted=Boolean(bq.exhausted||(c.enforce_credit_hard_stop&&bq.realtime_remaining_usd!=null&&Number(bq.realtime_remaining_usd)<=0));
  const rescuedByManual=Boolean(bqExhausted&&bal?.mode==='merged'&&!bal?.exhausted);
  const hardStopped=Boolean(bqExhausted&&!rescuedByManual);

  $('cloud-gcp-pills').replaceChildren(
    bqSynced?pill('BigQuery 已同步','ok'):(c.bigquery_enabled?pill('BigQuery 等待首次同步','warn'):pill('BigQuery 未启用','muted')),
    gcpReconcilePill(rec.status),
    monStatusPill(mon.status||rec.monitoring_status),
    hardStopped?pill('赠金硬熔断已触发','err'):rescuedByManual?pill('赠金耗尽 · 手动余额接管','warn'):c.enforce_credit_hard_stop?pill('硬熔断保护开启','warn'):pill('仅监测不硬熔断','muted')
  );
  const utilPct=initial>0?Math.min(100,Math.max(0,(used/initial)*100)):0;
  const bar=$('cloud-gcp-credit-bar');
  bar.value=bqSynced&&initial>0?utilPct:0;
  bar.dataset.level=hardStopped||utilPct>=95?'err':utilPct>=80?'warn':'normal';
  text('cloud-gcp-credit-label',initial>0?(bqSynced?(usd(used,4)+' / '+usd(initial,2)+'（已抵扣 '+utilPct.toFixed(1)+'%）'):('已配置赠金 '+usd(initial,2)+' · 尚未同步 BigQuery')):'尚未配置初始赠金总额');

  const basisLabel=rec.local_reference_basis==='estimated'?'本地已确认估算':'本地账单扣账';
  let deltaNote='等待 BigQuery 首次同步';
  let deltaVariant='';
  if(bqSynced&&rec.cost_delta_usd!=null){
    if(rec.status==='in_sync'){
      deltaNote='偏差 '+pctText(rec.cost_delta_ratio)+' · 账单实花与'+basisLabel+'一致';
      deltaVariant='ok';
    }else if(rec.status==='export_lag'){
      deltaNote='含未结算增量后差额 '+signedUsd(rec.cost_delta_after_unsettled_usd,4)+'（导出延迟正常）';
      deltaVariant='warn';
    }else{
      deltaNote='偏差 '+pctText(rec.cost_delta_ratio)+' · 请核对其他 GCP 服务或定价';
      deltaVariant='err';
    }
  }
  $('cloud-gcp-kpis').replaceChildren(
    kpiCard('GCP 赠金总额 / 已用',usd(initial,2)+' / '+usd(used,4),initial>0?('抵扣率 '+(bqSynced?pctText(used/initial):'待同步')):'在下方 BigQuery 表单配置初始赠金',''),
    kpiCard('GCP 赠金实时剩余',bqSynced?usd(bq.realtime_remaining_usd,4):'未同步',bqSynced?('已结算 '+usd(bq.settled_remaining_usd,4)+' − 本地未结算 '+usd(bq.unsettled_local_usd,6)):'点击「同步 BigQuery」拉取最新余额',hardStopped?'err':rescuedByManual?'warn':(bqSynced?'ok':'')),
    kpiCard('账单实花 vs 本地估算',(bqSynced?usd(rec.billing_actual_usd,4):'未同步')+' / '+usd(rec.local_reference_usd,4),'BigQuery 毛费用（净自付 '+(bqSynced?usd(rec.billing_net_usd,4):'—')+'）vs '+basisLabel,'accent'),
    kpiCard('账单对账差额（实花 − 估算）',bqSynced?signedUsd(rec.cost_delta_usd,4):'待同步',deltaNote,deltaVariant)
  );
  const lagSec=bq.latest_usage_end_ts?Math.max(0,Math.round(Date.now()/1000-bq.latest_usage_end_ts)):null;
  const metaParts=[
    'BigQuery 最近同步：'+dateTime(bq.last_sync_at||bq.synced_at),
    bq.latest_usage_end_ts?('账单水位：'+dateTime(bq.latest_usage_end_ts)+'（延迟约 '+Math.floor(lagSec/60)+' 分钟）'):'尚无账单水位',
    'Monitoring 最近对账：'+dateTime(mon.last_sync_at||mon.synced_at)+(mon.delta_tokens!=null?'（Token 差额 '+mon.delta_tokens+'）':'')
  ];
  if(bq.last_error)metaParts.push('BigQuery 错误：'+bq.last_error);
  if(mon.last_error)metaParts.push('Monitoring 错误：'+mon.last_error);
  text('cloud-gcp-sync-meta',metaParts.join(' · '));
  for(const id of ['cloud-sync-bq','cloud-sync-mon'])if(!$(id).hasAttribute('aria-busy'))$(id).disabled=false;
}
function renderUnifiedCloudColab(colab,unavailReason=''){
  syncTrendButtons();
  const pillsBox=$('cloud-colab-pills'),kpiBox=$('cloud-colab-kpis');
  if(!pillsBox||!kpiBox)return;
  if(!colab){
    if(colabLoading&&!unavailReason){
      setColabSyncNote('cloud-colab-sync-note',null,'正在后台同步最新 CU 余额…');
      pillsBox.replaceChildren(pill('正在同步 Colab 状态…','muted'));
      kpiBox.replaceChildren(
        kpiCard('Colab CU 余额','同步中…','正在后台同步最新 CU 余额…',''),
        kpiCard('今日作业','同步中…','非阻塞加载中',''),
        kpiCard('近 '+cloudTrendDays+' 天 CU 消耗','同步中…','非阻塞加载中',''),
        kpiCard('热会话保活','同步中…','仅 L4/T4 支持短时热保活','')
      );
      return;
    }
    setColabSyncNote('cloud-colab-sync-note',null,'');
    pillsBox.replaceChildren(...[
      pill('Colab 算力暂不可用','muted'),
      unavailReason?pill(unavailReason,'warn'):null
    ].filter(Boolean));
    kpiBox.replaceChildren(
      kpiCard('Colab CU 余额','—','Colab Worker 未配置或离线',''),
      kpiCard('今日作业','—','等待连接 Colab 控制面',''),
      kpiCard('近 '+cloudTrendDays+' 天 CU 消耗','—','暂无趋势数据',''),
      kpiCard('热会话保活','0 活跃','仅 L4/T4 支持短时热保活','')
    );
    renderColabAnalyticsOnPage(null,'cloud');
    return;
  }
  const w=colab.worker||{},c=colab.config||{},t=colab.today||{};
  const refreshing=isColabWorkerRefreshing(colab);
  setColabSyncNote('cloud-colab-sync-note',colab);
  const norm=normalizeColabAnalytics(colab);
  const sum=norm.summary;
  const warm=norm.warmSessions;
  const accel=norm.accel;
  const cuAvail=w.compute_units!=null?Number(w.compute_units):null;
  const jobsCount=Number(t.jobs_count??0);
  const todayCu=Number(t.cu_used??0);
  const windowCu=cloudTrendDays===14?(sum.last_14d_cu_used??null):(sum.last_30d_cu_used??null);
  const windowJobs=cloudTrendDays===14?(sum.last_14d_jobs??null):(sum.last_30d_jobs??null);
  const warmHead=warm[0]||null;

  pillsBox.replaceChildren(...[
    colab.configured?(w.reachable?pill('Worker 在线','ok'):refreshing?pill('正在连接 Worker…','warn'):pill('Worker 离线','err')):pill('未配置 COLAB_WORKER_URL','muted'),
    c.enabled?pill('调度开启 · 按模块自选 GPU','vertex'):pill('算力调度已暂停','warn'),
    refreshing?pill('正在后台同步最新 CU 余额…','warn'):null,
    warm.length>0?pill('热机保活中 · '+warm.length+' 会话（'+String(warmHead.gpu||'L4')+' 剩余 '+formatTtlCompact(warmHead.remaining_ttl_seconds)+'）','ok'):(accel?.warm_pool_enabled?pill('热保活待命（'+((accel.warm_allowed_gpus||['L4','T4']).join('/'))+'）','muted'):pill('热保活未启用','muted'))
  ].filter(Boolean));
  const cuNote=colab.configured===false?'尚未配置 Colab Worker':refreshing
    ?(cuAvail!=null?'正在后台同步最新 CU 余额…（当前为缓存值）':'正在后台同步最新 CU 余额…')
    :(w.reachable?'账号实时 Compute Units 余额':(w.error?('Worker 离线：'+(App.views.colabErrorLabels?.[w.error]||w.error)):'Worker 离线时暂不可查询'));
  kpiBox.replaceChildren(
    kpiCard('Colab CU 余额',cuAvail!=null?cuAvail.toFixed(2)+' CU':(refreshing?'同步中…':'未知'),cuNote,cuAvail!=null?(!w.reachable||cuAvail<2?'warn':'ok'):''),
    kpiCard('今日作业',jobsCount+' 次','累计 '+Number(sum.total_jobs??0)+' 次 · 成功率 '+(sum.success_rate!=null?pctText(sum.success_rate):'—')+(sum.derived_legacy?'（近 30 条估算）':''),''),
    kpiCard('近 '+cloudTrendDays+' 天 CU 消耗',windowCu!=null?Number(windowCu).toFixed(3)+' CU':todayCu.toFixed(2)+' CU（今日）',windowCu!=null?('近 '+cloudTrendDays+' 天 '+Number(windowJobs??0)+' 次作业 · 累计 '+Number(sum.total_cu_used??0).toFixed(3)+' CU'):'旧版引擎暂未返回周期聚合','accent'),
    kpiCard('热会话保活',warm.length>0?(warm.length+' 活跃 · '+String(warmHead.gpu||'L4')):'0 活跃',warm.length>0?('剩余 TTL '+formatTtlCompact(warmHead.remaining_ttl_seconds)+' · 复用 '+Number(warmHead.reuse_count||0)+' 次'):(accel?.warm_pool_enabled?'L4/T4 完工后短时保活':'H100/A100/G4 不保活'),warm.length>0?'ok':'')
  );
  renderColabAnalyticsOnPage(colab,'cloud');
}
function setCloudTrendDays(days){
  const next=days===30?30:14;
  if(cloudTrendDays===next)return;
  cloudTrendDays=next;
  syncTrendButtons();
  renderUnifiedCloudColab(cachedColabOverview,colabUnavailableReason);
  renderColabAnalyticsOnPage(cachedColabOverview,'colab');
}
for(const [id,dVal] of [['cloud-trend-14d',14],['cloud-trend-30d',30],['colab-trend-14d',14],['colab-trend-30d',30]]){
  $(id).addEventListener('click',()=>setCloudTrendDays(dVal));
}

function renderRestHours(r,{forceForm=false}={}){
  if(!r||!r.config)return;
  const c=r.config;
  const mode=({sleep:'定时睡眠中',day_rest:'白天小憩中',awake:'清醒中'})[r.rest_kind]||'清醒中';
  text('rest-overview-badge',mode+(c.enabled?' · '+c.rest_hours:' · 定时睡眠已关闭'));
  text('rest-hours-status',mode+(r.day_rest_until?' · 预计 '+lifeFmt(r.day_rest_until,r.timezone)+' 醒来':'')+' · 当前时间 '+r.local_time+'（'+zoneLabel(r.timezone)+'）· Owner 私聊'+(c.allow_owner_private?'照常响应':'同步休息')+' · 来源 '+(r.source==='admin'?'后台 SQLite（重启保留）':'.env 初始值'));
  if(forceForm||!formIsDirty('life-config-form')){
    $('rest-enabled').checked=Boolean(c.enabled);
    $('rest-day-enabled').checked=c.day_rest_enabled!==false;
    $('rest-owner-private').checked=Boolean(c.allow_owner_private);
    const parts=String(c.rest_hours||'23:00-08:00').split('-');
    $('rest-start').value=(parts[0]||'23:00').slice(0,5);
    $('rest-end').value=(parts[1]||'08:00').slice(0,5);
    App.views.previewWakeWindow?.();
    clearDirty('life-config-form');
  }
}

function renderOverviewHealth(d,sysMods,colab){
  const strip=$('overview-health-strip');
  if(!strip)return;
  const modMap=new Map();
  if(Array.isArray(sysMods)){
    for(const m of sysMods)if(m&&m.id)modMap.set(m.id,m);
  }

  // 1. 工作队列积压 / 失败（复用 usage.jobs）
  const rawJobs=Array.isArray(d?.usage?.jobs)?d.usage.jobs:[];
  let qBacklog=0,qFailed=0,qDone=0;
  for(const row of rawJobs){
    const st=String(row?.status||'').toLowerCase();
    const n=Math.max(0,Number(row?.n)||0);
    if(st==='pending'||st==='queued'||st==='running'||st==='claimed'||st==='retrying')qBacklog+=n;
    else if(st==='failed'||st==='error')qFailed+=n;
    else if(st==='done'||st==='completed'||st==='succeeded')qDone+=n;
  }
  const jobCard=kpiCard(
    '工作队列',
    (qBacklog||qFailed)?('积压 '+qBacklog+' / 失败 '+qFailed):'空闲（0 积压）',
    qDone>0?('已完成 '+qDone+' 项 · 失败 '+qFailed+' 项'):'暂无积压或失败任务',
    qFailed>0?'err':qBacklog>=10?'warn':'ok'
  );

  // 2. 远程插件在线数（从 system-modules 的 plugin_bus 读取）
  const pbStatus=modMap.get('plugin_bus')?.status||null;
  const pbDetail=String(pbStatus?.detail||'');
  const pbMatch=pbDetail.match(/在线\s*(\d+)\s*\/\s*已登记\s*(\d+)/);
  let pbVal='—',pbNote='等待读取插件总线状态',pbVar='';
  if(pbStatus){
    if(pbStatus.state==='error'){
      pbVal='读取失败';pbNote=pbDetail||'插件总线状态异常';pbVar='err';
    }else if(pbMatch){
      const on=Number(pbMatch[1]),reg=Number(pbMatch[2]);
      pbVal=on+' / '+reg+' 在线';
      pbNote=pbDetail;
      pbVar=reg>0&&on<reg?'warn':(reg>0?'ok':'');
    }else{
      pbVal=pbDetail||'就绪';
      pbNote='远程插件总线';
      pbVar=pbStatus.state==='ready'?'ok':'warn';
    }
  }
  const pluginCard=kpiCard('远程插件',pbVal,pbNote,pbVar);

  // 3. OneBot / 平台连接状态
  const obCode=d?.onebot||App.views.lastOnebotStatus?.onebot||null;
  const obDetail=d?.onebot_detail||App.views.lastOnebotStatus?.detail||null;
  const pdStatus=modMap.get('proactive_delivery')?.status||null;
  let platVal='—',platNote='等待平台连接状态',platVar='';
  if(obCode){
    const map={online:'OneBot 在线',reconnecting:'OneBot 重连中',http_mode:'HTTP 接入'};
    platVal=map[obCode]||'OneBot 未连接';
    platNote=obDetail?.last_heartbeat_at?('最近心跳 '+dateTime(obDetail.last_heartbeat_at)):(pdStatus?.detail||'QQ / OneBot 主通道');
    platVar=obCode==='online'||obCode==='http_mode'?'ok':'warn';
  }else if(pdStatus){
    const platName=String(pdStatus.platform||'onebot').toUpperCase();
    if(pdStatus.state==='error'){
      platVal='状态异常';platNote=pdStatus.detail||'投递模块读取失败';platVar='err';
    }else if(!pdStatus.configured){
      platVal='未配置';platNote=pdStatus.detail||'未配置主社交投递平台';platVar='';
    }else{
      platVal=pdStatus.connected?(platName+' 在线'):(platName+' 等待连接');
      platNote=pdStatus.detail||'主社交通道状态';
      platVar=pdStatus.connected?'ok':'warn';
    }
  }
  const platformCard=kpiCard('OneBot / 平台',platVal,platNote,platVar);

  // 4. event_ledger 待办 / 到点数
  const elStatus=modMap.get('event_ledger')?.status||null;
  const elDetail=String(elStatus?.detail||'');
  const elPendingMatch=elDetail.match(/待办\s*(\d+)\s*条/);
  const elDueMatch=elDetail.match(/已到点\s*(\d+)\s*条/);
  let elVal='—',elNote='等待读取跨日账本',elVar='';
  if(elStatus){
    if(elStatus.state==='error'){
      elVal='读取失败';elNote=elDetail||'跨日待办账本异常';elVar='err';
    }else if(elPendingMatch){
      const pend=Number(elPendingMatch[1]),due=elDueMatch?Number(elDueMatch[1]):0;
      elVal=pend+' 待办 / '+due+' 到点';
      elNote=elDetail;
      elVar=due>0?'warn':'ok';
    }else{
      elVal=elDetail||'待办 0 条';
      elNote='跨日待办事件账本';
      elVar='ok';
    }
  }
  const ledgerCard=kpiCard('待办账本',elVal,elNote,elVar);

  // 5. Colab 排队数 / 上限 20
  const colabMod=modMap.get('colab_compute')?.status||null;
  let cVal='—',cNote='上限 20 · 等待同步 Colab',cVar='';
  if(colab){
    if(!colab.configured){
      cVal='未配置';cNote='未配置 COLAB_WORKER_URL';cVar='';
    }else{
      const cJobs=Array.isArray(colab.jobs)?colab.jobs:[];
      const norm=normalizeColabAnalytics(colab);
      const qCount=norm?.summary?.queued_jobs!=null?Number(norm.summary.queued_jobs):cJobs.filter(j=>j?.status==='queued').length;
      const runCount=norm?.summary?.running_jobs!=null?Number(norm.summary.running_jobs):cJobs.filter(j=>j?.status==='running'||j?.status==='dispatching').length;
      cVal=qCount+' / 20 排队';
      cNote=(runCount>0?('活跃/下发中 '+runCount+' 项 · '):'当前无运行作业 · ')+(colab.worker?.reachable?'Worker 在线':'Worker 离线');
      cVar=qCount>=16?'err':(qCount>0||runCount>0?'accent':(colab.worker?.reachable?'ok':'warn'));
    }
  }else if(colabMod){
    if(colabMod.state==='unconfigured'){
      cVal='未配置';cNote=colabMod.detail||'未配置 Colab Worker';cVar='';
    }else if(colabMod.state==='error'){
      cVal='读取失败';cNote=colabMod.detail||'Colab 状态异常';cVar='err';
    }else{
      const qCount=Number(colabMod.queued_jobs??0);
      const aCount=Number(colabMod.active_jobs??0);
      cVal=qCount+' / 20 排队';
      cNote=colabMod.detail||('活跃 '+aCount+' 项 · 队列上限 20');
      cVar=qCount>=16?'err':(qCount>0||aCount>0?'accent':'ok');
    }
  }
  const colabCard=kpiCard('Colab 队列',cVal,cNote,cVar);

  strip.replaceChildren(jobCard,pluginCard,platformCard,ledgerCard,colabCard);
}

function monStatusPill(status){
  if(status==='in_sync')return pill('Monitoring 已对齐','ok');
  if(status==='normal_lag')return pill('Monitoring 1~3分钟延迟','warn');
  if(status==='drift_detected')return pill('Monitoring 存在偏差','err');
  return pill('Monitoring 未对账','muted');
}

function resolveUnifiedBalance(bal,gcp,gSummary){
  const bq=gcp?.bigquery||gSummary||null;
  const gcpSynced=Boolean(bal?.gcp_synced??bq?.synced);
  const manualCfg=Boolean(bal?.manual_configured??(bal?.set_usd!=null||(bal?.mode?['manual','merged'].includes(bal.mode):bal?.configured)));
  const mode=bal?.mode||(manualCfg&&gcpSynced?'merged':gcpSynced?'gcp':manualCfg?'manual':'none');
  const gcpSettled=bal?.gcp_settled_remaining_usd??bq?.settled_remaining_usd??null;
  const gcpUnsettled=bal?.gcp_unsettled_local_usd??bq?.unsettled_local_usd??null;
  const gcpRealtime=bal?.gcp_realtime_remaining_usd??bq?.realtime_remaining_usd??null;
  const unifiedRem=bal?.remaining_usd!=null?bal.remaining_usd:(gcpSynced&&gcpRealtime!=null?Math.max(0,Number(gcpRealtime)).toFixed(4):null);
  const manualRem=bal?.manual_remaining_usd??(manualCfg?bal?.remaining_usd:null);
  const setUsd=bal?.set_usd??null;
  const exhausted=Boolean(bal?.exhausted||(mode==='gcp'&&bq?.exhausted));
  return{mode,manualCfg,gcpSynced,unifiedRem,manualRem,setUsd,spentMicro:bal?.spent_since_set_microdollars??0,updatedAt:bal?.updated_at??null,gcpSettled,gcpUnsettled,gcpRealtime,exhausted,bq};
}

function renderOverviewRoutingGcp(d,prov,gcp,colab){
  const box=$('overview-routing-gcp'),pills=$('overview-routing-pills'),strip=$('overview-gcp-strip');
  pills.replaceChildren();strip.replaceChildren();strip.hidden=true;text('overview-gcp-note','');
  const pCfg=prov?.config||d.provider_routing||null,pCreds=prov?.credentials||null;
  const gSummary=d.budget_status?.gcp_billing||null;
  const gCfg=gcp?.config||null,bq=gcp?.bigquery||null,mon=gcp?.monitoring||null;
  const u=resolveUnifiedBalance(d.budget_status?.account_balance,gcp,gSummary);
  const colabConfigured=Boolean(colab?.configured);
  const routingActive=Boolean(pCfg&&(pCfg.vertex_enabled||pCreds?.gemini_free_configured||pCreds?.vertex_api_key_configured||pCreds?.gcp_service_account_configured));
  const gcpEnabled=Boolean(gSummary?.bigquery_enabled||gSummary?.monitoring_enabled||gSummary?.configured||gCfg?.bigquery_enabled||gCfg?.monitoring_enabled||bq?.synced);
  const balActive=u.mode!=='none';
  if(!routingActive&&!gcpEnabled&&!balActive&&!colabConfigured){box.hidden=true;return;}
  box.hidden=false;
  if(pCfg){
    pills.append(
      pCreds?.gemini_free_configured?pill('Free Tier 门卫就绪','free'):pill('Free Tier 未配（走 Paid）','muted'),
      pill((d.primary_model||'hydrogen').toUpperCase()+' · '+(pCfg.vertex_enabled?'Vertex AI':'Gemini API'),pCfg.vertex_enabled?'vertex':'paid'),
      pCreds?.gcp_service_account_configured?pill('GCP SA 已绑定','ok'):pill('GCP SA 未配置','muted')
    );
  }
  const bqView=u.bq;
  const bqActive=Boolean(gCfg?.bigquery_enabled||gSummary?.bigquery_enabled||u.gcpSynced);
  const monStatus=mon?.status||gSummary?.monitoring_status;
  if(u.mode==='merged')pills.append(pill('统一余额: GCP + 手动合并','ok'));
  else if(u.mode==='gcp')pills.append(pill('统一余额: GCP 赠金实时','ok'));
  else if(u.mode==='manual')pills.append(pill('统一余额: 手动校准','paid'));
  if(bqActive&&bqView){
    const gcpExh=Boolean(bqView.exhausted||gSummary?.exhausted||(u.gcpRealtime!=null&&Number(u.gcpRealtime)<=0&&gCfg?.enforce_credit_hard_stop));
    pills.append(u.exhausted?pill('统一余额已触及硬熔断','err'):(gcpExh&&u.mode==='merged')?pill('GCP 赠金耗尽 · 手动余额接管中','warn'):pill('BigQuery 账单同步启用中','ok'));
  }else if(u.exhausted){
    pills.append(pill('统一余额已耗尽','err'));
  }
  if(gCfg?.monitoring_enabled||gSummary?.monitoring_enabled||(monStatus&&monStatus!=='not_synced'))pills.append(monStatusPill(monStatus));
  const colabNorm=colabConfigured?normalizeColabAnalytics(colab):null;
  const colabWorker=colab?.worker||{};
  const colabRefreshing=colabConfigured&&isColabWorkerRefreshing(colab);
  const warmList=colabNorm?.warmSessions||[];
  setColabSyncNote('overview-colab-sync-note',colabConfigured?colab:null,colabRefreshing?'正在后台同步最新 CU 余额…':'');
  if(colabConfigured){
    const cuVal=colabWorker.compute_units!=null?Number(colabWorker.compute_units):null;
    pills.append(colabWorker.reachable?pill('Colab 在线'+(cuVal!=null?' · '+cuVal.toFixed(2)+' CU':''),'ok'):colabRefreshing?pill('Colab 正在后台同步…','warn'):pill('Colab Worker 离线','warn'));
    if(colabRefreshing)pills.append(pill('正在后台同步最新 CU 余额…','warn'));
    if(warmList.length>0)pills.append(pill('热机保活 '+warmList.length+' · '+String(warmList[0].gpu||'L4'),'vertex'));
  }
  if(balActive||(bqActive&&bqView)||colabConfigured){
    strip.hidden=false;
    if(balActive||(bqActive&&bqView)){
      const modeNote=u.mode==='merged'?'GCP 赠金 + 手动补充（不重复扣减本地增量）':u.mode==='gcp'?'BigQuery 已结算剩余 − 本地未结算增量':u.mode==='manual'?'手动校准余额 − 校准后消费':'等待同步或设定';
      strip.append(kpiCard('当前统一可用余额',balActive?usd(u.unifiedRem,4):'未同步',modeNote,u.exhausted?'err':(balActive?'ok':'')));
      if((u.gcpSynced||bqActive)&&bqView){
        strip.append(
          kpiCard('GCP 赠金实时余额',usd(u.gcpRealtime,4),'已结算 '+usd(u.gcpSettled,4)+' − 未结算 '+usd(u.gcpUnsettled,6),Number(u.gcpRealtime??0)<=0?'warn':'accent'),
          u.manualCfg?kpiCard('手动补充余额',usd(u.setUsd??u.manualRem,2),'合并模式下与 GCP 赠金叠加（无重复扣减）','accent'):kpiCard('初始赠金 / 已抵扣',usd(bqView.initial_credits_usd,2)+' / '+usd(bqView.credits_used_usd,4),'UNNEST(credits) 统计',''),
          kpiCard('本地未结算增量',usd(u.gcpUnsettled,6),'latest_usage_end_ts 后本地付费消耗',Number(u.gcpUnsettled||0)>0?'warn':'')
        );
        const ts=bqView.latest_usage_end_ts??gSummary?.latest_usage_end_ts;
        text('overview-gcp-note',(u.mode==='merged'?('合成口径：GCP 实时 + 手动补充 '+usd(u.setUsd??u.manualRem,2)+'（不重复扣除本地增量） · '):'')+(ts?'BigQuery 最新账单水位：'+dateTime(ts):'尚未拉取到 BigQuery 账单水位')+(d.budget_status?.hard_stop?' · 当前系统处于预算/余额熔断状态':''));
      }else if(u.manualCfg){
        strip.append(
          kpiCard('手动校准基准',usd(u.setUsd,2),'校准时间 '+dateTime(u.updatedAt),'accent'),
          kpiCard('校准后已消耗',money(u.spentMicro),'联网搜索费用不计入扣减','')
        );
        text('overview-gcp-note','当前仅启用手动校准余额；联网搜索费用不计入扣减'+(d.budget_status?.hard_stop?' · 当前系统处于预算/余额熔断状态':''));
      }
    }
    if(colabConfigured){
      const cuVal=colabWorker.compute_units!=null?Number(colabWorker.compute_units):null;
      const tToday=colab.today||{};
      const warmNote=colabRefreshing
        ?'正在后台同步最新 CU 余额…'
        :(warmList.length>0?('热机 '+String(warmList[0].gpu||'L4')+' 剩余 '+formatTtlCompact(warmList[0].remaining_ttl_seconds)):('今日 '+Number(tToday.jobs_count??0)+' 次作业 · '+Number(tToday.cu_used??0).toFixed(2)+' CU'));
      strip.append(kpiCard('Colab CU 余额',cuVal!=null?cuVal.toFixed(2)+' CU':(colabRefreshing?'同步中…':colabWorker.reachable?'未知':'离线'),warmNote,warmList.length>0?'ok':(cuVal!=null&&cuVal<2?'warn':'')));
    }
  }
  const detailsFold=$('overview-cloud-details');
  if(detailsFold){
    const isHardStop=Boolean(u.exhausted||d.budget_status?.hard_stop||d.budget_circuit_open);
    if(isHardStop||(!overviewCloudFoldInitialized&&strip.hidden))detailsFold.open=true;
    overviewCloudFoldInitialized=true;
  }
}

const laneNames={chat:'主对话',patrol:'B 站巡逻',memory:'记忆',memory_flex:'记忆 Flex',embedding:'向量嵌入',admin:'管理测试',proactive:'世界引擎与主动生成',search:'联网检索'};
const categoryNames={chat:'主对话',world_plan:'世界引擎规划',dreams:'梦境润色',minecraft:'Minecraft 游玩',qq_proactive:'主动社交（群/私信）',owner_digest:'Owner 晚间日报',screen_watch:'屏幕伴看',voice_companion:'语音伴随',proactive_other:'其他主动生成',patrol:'B 站巡逻',patrol_diary:'巡逻日记',memory:'记忆提炼',memory_flex:'记忆 Flex',embedding:'向量嵌入',admin:'管理测试',search:'联网检索'};
const percent=new Intl.NumberFormat('zh-CN',{style:'percent',maximumFractionDigits:1});
function resolveBudgetStopReasons(d,budget,balance){
  const reasons=[];
  const daily=Number(budget?.daily??0);
  const dailyLimit=budget?.daily_limit!=null?Number(budget.daily_limit):(Number(d?.daily_limit_usd||0)*1e6);
  const monthly=Number(budget?.monthly??0);
  const monthlyLimit=budget?.monthly_limit!=null?Number(budget.monthly_limit):null;
  if(d?.budget_circuit_open||budget?.circuit){
    const cd=budget?.circuit_detail;
    const extra=(cd&&cd.overrun!=null&&Number(cd.overrun)>0)
      ?('（实付 '+usd(Number(cd.amount||0)/1e6,4)+' > 预扣 '+usd(Number(cd.reserved||0)/1e6,4)+'）')
      :'';
    reasons.push('预扣超支熔断'+extra);
  }
  if(dailyLimit===0)reasons.push('日上限为 $0');
  else if(dailyLimit>0&&daily>=dailyLimit)reasons.push('达到日上限');
  if(monthlyLimit===0)reasons.push('月上限为 $0');
  else if(monthlyLimit!=null&&monthlyLimit>0&&monthly>=monthlyLimit)reasons.push('达到月上限');
  const bqExh=Boolean(balance?.bq?.exhausted||budget?.gcp_billing?.exhausted);
  if(balance?.exhausted){
    reasons.push((balance.mode==='gcp'||bqExh)?'GCP 赠金耗尽':'账户余额耗尽');
  }else if(bqExh&&balance?.mode!=='merged'){
    reasons.push('GCP 赠金耗尽');
  }
  return reasons;
}
const lanePreviewCount=6;
const laneToggle=$('toggle-lanes');
function setLanesExpanded(expanded){
  const rows=$('lane-stats').children;
  laneToggle.hidden=rows.length<=lanePreviewCount;
  expanded=expanded&&!laneToggle.hidden;
  laneToggle.setAttribute('aria-expanded',String(expanded));
  laneToggle.textContent=expanded?'收起明细':'展开全部 '+rows.length+' 项';
  for(let i=lanePreviewCount;i<rows.length;i++)rows[i].hidden=!expanded;
}
laneToggle.addEventListener('click',()=>setLanesExpanded(laneToggle.getAttribute('aria-expanded')!=='true'));

function renderLanes(lanes,total){
  const rows=[...lanes].sort((a,b)=>b.amount-a.amount||b.calls-a.calls);
  $('lanes-empty').hidden=rows.length>0;
  $('cost-breakdown').hidden=!rows.length;
  text('cost-total',rows.length?usd(total/1e6):'');
  // 环图和明细使用同一排序，零费用项目也保留对应的颜色位置。
  const slices=[];
  let offset=0;
  $('lane-stats').replaceChildren(...rows.map(item=>{
    const key=item.category||item.lane;
    const label=categoryNames[key]||laneNames[key]||key;
    const share=total>0?item.amount/total:0;
    slices.push(svgEl('circle',{
      cx:50,cy:50,r:43,pathLength:100,
      'stroke-dasharray':(share*100)+' 100','stroke-dashoffset':-offset
    },'cost-part'));
    offset+=share*100;
    const shareLabel=share>0&&share<0.001?'<0.1%':percent.format(share);
    const row=el('div',undefined,'lane cost-part');
    row.append(el('dt',label),el('dd',item.calls+' 次','lane-calls'),
      el('dd',usd(item.amount/1e6),'lane-amount'),el('dd',total>0?shareLabel:'—','lane-share'));
    return row;
  }));
  $('cost-slices').replaceChildren(...slices);
  setLanesExpanded(laneToggle.getAttribute('aria-expanded')==='true');
}

function stampDashboard(){
  const now=new Date();$('last-updated').dateTime=now.toISOString();
  text('last-updated','更新于 '+now.toLocaleTimeString('zh-CN',{timeZone:App.core.displayZone,hour12:false}));
}

async function fetchOverviewPayload(){
  try{
    return await api('global/overview');
  }catch(e){
    if(e.name==='AbortError'||!App.core.token)throw e;
    if(/HTTP (?:404|405)|not found/i.test(e.message))return api('global/dashboard');
    throw e;
  }
}

async function dashboard(initial,{lightweight=false}={}){
  const signal=App.core.tabRequests.signal;
  let d,prov=cachedProvidersOverview,gcp=cachedGcpOverview,sysMods=cachedSystemModules;
  if(lightweight){
    overviewLightweightTicks++;
    if(overviewLightweightTicks%4===0){
      refreshColabAsync({force:false,allowAutoRetry:false});
      api('system-modules').then(mods=>{
        if(!App.core.token||signal.aborted||!Array.isArray(mods))return;
        cachedSystemModules=mods;
        if(lastOverviewDash)renderOverviewHealth(lastOverviewDash,cachedSystemModules,cachedColabOverview);
      }).catch(()=>{});
    }
    d=initial??await fetchOverviewPayload();
    if(!App.core.token||signal.aborted)return;
  }else{
    overviewLightweightTicks=0;
    // Colab 算力状态独立并发拉取，绝不阻塞主总览首屏渲染。
    refreshColabAsync({force:false,allowAutoRetry:true});
    const [dashRes,provRes,gcpRes,sysRes]=await Promise.allSettled([
      initial??fetchOverviewPayload(),
      api('global/providers'),
      api('gcp-billing'),
      api('system-modules')
    ]);
    if(dashRes.status!=='fulfilled')throw dashRes.reason;
    if(!App.core.token||signal.aborted)return;
    d=dashRes.value;
    if(provRes.status==='fulfilled'){prov=provRes.value;cachedProvidersOverview=prov;}
    if(gcpRes.status==='fulfilled'){gcp=gcpRes.value;cachedGcpOverview=gcp;}
    if(sysRes.status==='fulfilled'&&Array.isArray(sysRes.value)){sysMods=sysRes.value;cachedSystemModules=sysMods;}
  }
  lastOverviewDash=d;
  App.core.displayZone=d.usage.timezone||d.usage.budget_timezone||'Asia/Shanghai';
  text('sidebar-zone',zoneLabel(App.core.displayZone));
  stampDashboard();
  renderRestHours(d.rest_hours);
  App.views.showNotebookAvailability?.(Boolean(d.notebook?.enabled));
  const usage=d.usage,lanes=usage.lanes||[];
  const breakdown=Array.isArray(usage.categories)&&usage.categories.length?usage.categories:lanes;
  const laneTotal=lanes.reduce((sum,lane)=>sum+lane.amount,0);
  const breakdownTotal=breakdown.reduce((sum,item)=>sum+item.amount,0);
  const calls=lanes.reduce((sum,lane)=>sum+lane.calls,0);
  const metric=code=>(d.metrics||[]).filter(m=>m.source==='production'&&m.code===code).reduce((sum,m)=>sum+m.n,0);
  text('stat-calls',calls.toLocaleString('zh-CN'));
  text('stat-injection',metric('prompt_injection').toLocaleString('zh-CN'));
  text('stat-noise',metric('noise_ignored').toLocaleString('zh-CN'));
  const hours=Math.floor(d.uptime_seconds/3600),minutes=Math.floor(d.uptime_seconds%3600/60);
  text('stat-uptime',hours>=24?Math.floor(hours/24)+'天 '+(hours%24)+'时':hours?hours+'时 '+minutes+'分':minutes+'分');
  const day=usage.day_local||usage.day||usage.day_utc||'';
  $('overview-day').dateTime=day;
  text('overview-day',day+' · '+zoneLabel(App.core.displayZone));
  const pipe=d.pipeline||{};
  text('pipeline-state','守门 '+(pipe.gate??0)+' / 推理 '+(pipe.generating??0));
  text('image-cache',((pipe.image_cache_bytes??0)/1048576).toFixed(1)+' MiB');
  const budget=d.budget_status||{};
  const spent=(budget.daily??laneTotal)/1e6;
  const limit=budget.daily_limit!=null?budget.daily_limit/1e6:Number(d.daily_limit_usd);
  const ratio=limit>0?spent/limit:0;
  const monthSpent=budget.monthly!=null?Number(budget.monthly)/1e6:null;
  const monthLimit=budget.monthly_limit!=null?Number(budget.monthly_limit)/1e6:null;
  const balance=resolveUnifiedBalance(budget.account_balance,gcp,budget.gcp_billing);
  const stopReasons=resolveBudgetStopReasons(d,budget,balance);
  const stopped=Boolean(d.budget_circuit_open||budget.hard_stop||balance.exhausted||stopReasons.length);
  text('budget-spend',usd(spent));
  text('budget-limit','日上限 '+usd(limit,limit>0&&limit<0.01?4:2));
  $('budget-meter').hidden=!(limit>0);
  $('budget').value=Math.min(100,ratio*100);
  $('budget').dataset.level=stopped?'stop':ratio>=0.85?'warning':'normal';
  text('budget-percent',percent.format(ratio));
  const budgetNotes=[];
  if(stopped)budgetNotes.push(stopReasons.length?('预算已熔断（'+stopReasons.join('、')+'）'):'预算已熔断');
  if(balance.mode!=='none')budgetNotes.push('统一可用余额 '+usd(balance.unifiedRem));
  text('budget-label',budgetNotes.join(' · '));
  $('budget-label').hidden=budgetNotes.length===0;
  const ovCircuitActions=$('overview-budget-circuit-actions');
  if(ovCircuitActions)ovCircuitActions.hidden=!Boolean(d.budget_circuit_open||budget.circuit);
  text('budget-left',usd(Math.max(0,limit-spent)));
  const monthText=(monthSpent!=null&&monthLimit!=null)
    ?(usd(monthSpent,monthSpent>=1?2:4)+' / '+usd(monthLimit,monthLimit>0&&monthLimit<0.01?4:2)+(monthLimit>0?'（'+percent.format(monthSpent/monthLimit)+'）':''))
    :(monthSpent!=null?usd(monthSpent):'—');
  text('budget-month',monthText);
  text('rate-label',d.minute_requests+' / '+d.minute_limit);
  renderOverviewHealth(d,sysMods,cachedColabOverview);
  renderLanes(breakdown,breakdownTotal);
  renderOverviewRoutingGcp(d,prov,gcp,cachedColabOverview);
}

function appendGrantRow(g){
  const row=el('div',undefined,'grant-row');
  const nameLabel=el('label','赠金名称匹配 (name_match)');
  const nameIn=el('input');nameIn.type='text';nameIn.maxLength=128;nameIn.placeholder='例如 GenAI App Builder Trial';nameIn.value=g?.name_match||'';
  nameLabel.append(nameIn);
  const usdLabel=el('label','初始额度 USD (initial_usd)');
  const usdIn=el('input');usdIn.type='number';usdIn.min='0';usdIn.max='1000000';usdIn.step='0.01';usdIn.value=g?.initial_usd??'';
  usdLabel.append(usdIn);
  const rm=el('button','删除','danger');rm.type='button';
  rm.addEventListener('click',()=>{row.remove();markDirty('gcp-bq-form');});
  row.append(nameLabel,usdLabel,rm);
  $('gcp-grants-list').append(row);
}
function renderGrantRows(grants){
  $('gcp-grants-list').replaceChildren();
  (grants||[]).forEach(g=>appendGrantRow(g));
}
function readGrantRows(){
  return [...$('gcp-grants-list').querySelectorAll('.grant-row')].map(row=>{
    const [name,amount]=row.querySelectorAll('input');
    return {name_match:name.value,initial_usd:amount.value};
  });
}
// 重置会移除自定义赠金。仅追加请求期间新增或修改的行，按内容逐个抵消未改动的旧行。
function restoreGrantEdits(rows,before){
  const unchanged=before.slice();
  for(const row of rows){
    const i=unchanged.findIndex(old=>old.name_match===row.name_match&&old.initial_usd===row.initial_usd);
    if(i<0)appendGrantRow(row);
    else unchanged.splice(i,1);
  }
}
function collectGrantRows(){
  const grants=[];
  for(const row of readGrantRows()){
    const name_match=row.name_match.trim();
    const initial_usd=row.initial_usd.trim();
    if(!name_match&&!initial_usd)continue;
    if(!name_match)throw Error('请填写赠金规则的 name_match');
    const val=Number(initial_usd);
    if(!Number.isFinite(val)||val<0)throw Error('赠金初始额度须为非负数');
    grants.push({name_match,initial_usd:val.toFixed(2)});
  }
  return grants;
}
function buildBqSqlPreview(tbl){
  const safe=(tbl||'project.dataset.gcp_billing_export_v1_XXXXXX').replace(/`/g,'');
  return 'SELECT\n  COALESCE(NULLIF(c.full_name, \'\'), c.name, c.id) AS credit_name,\n  ROUND(ABS(SUM(c.amount)), 4) AS used_usd\nFROM\n  `'+safe+'`,\n  UNNEST(credits) AS c\nGROUP BY\n  credit_name\nORDER BY\n  used_usd DESC;\n\nSELECT\n  ROUND(COALESCE(SUM(cost), 0), 4) AS gross_cost_usd,\n  ROUND(COALESCE(SUM(cost) + SUM((SELECT COALESCE(SUM(c.amount), 0) FROM UNNEST(credits) AS c)), 0), 4) AS net_cost_usd,\n  UNIX_SECONDS(MAX(usage_end_time)) AS latest_usage_end_ts,\n  ANY_VALUE(currency) AS currency\nFROM\n  `'+safe+'`;';
}
let grantBaseline=[];
const fillGcpBqForm=App.core.createConfigLoader('gcp-bq-form',['gcp-add-grant','gcp-save-config','gcp-reset-config'],c=>{
  $('gcp-bq-enabled').checked=Boolean(c.bigquery_enabled);
  $('gcp-hard-stop').checked=Boolean(c.enforce_credit_hard_stop);
  $('gcp-billing-project').value=c.billing_project||'';
  $('gcp-billing-table').value=c.billing_table||'';
  $('gcp-bq-location').value=c.bigquery_location||'US';
  $('gcp-initial-credits').value=c.initial_credits_usd??0;
  $('gcp-bq-interval').value=c.bigquery_sync_interval_seconds??1800;
  grantBaseline=c.credit_grants||[];
  renderGrantRows(grantBaseline);
});
const fillGcpMonForm=App.core.createConfigLoader('gcp-mon-form',['gcp-save-mon'],c=>{
  $('gcp-mon-enabled').checked=Boolean(c.monitoring_enabled);
  $('gcp-mon-project').value=c.monitoring_project||'';
  $('gcp-mon-interval').value=c.monitoring_sync_interval_seconds??300;
});
function renderGcpBillingStatus(d){
  if(!d||!d.config)return;
  gcpBillingState=d;
  cachedGcpOverview=d;
  const c=d.config,creds=d.credentials||{},bq=d.bigquery||{},mon=d.monitoring||{};
  const bqExhausted=Boolean(bq.exhausted||(c.enforce_credit_hard_stop&&bq.realtime_remaining_usd!=null&&Number(bq.realtime_remaining_usd)<=0));
  const rescuedByManual=Boolean(bqExhausted&&accountBalanceState?.mode==='merged'&&!accountBalanceState?.exhausted);
  const exhausted=Boolean(bqExhausted&&!rescuedByManual);
  $('gcp-bq-pills').replaceChildren(
    c.bigquery_enabled?pill('BigQuery 同步已启用','ok'):pill('BigQuery 自动同步关闭','muted'),
    creds.service_account_configured?pill('Service Account 已就绪 ('+(creds.service_account_source||'shared')+')','ok'):pill('缺少 Service Account','err'),
    exhausted?pill('赠金硬熔断已触发','err'):rescuedByManual?pill('赠金已耗尽（手动余额接管）','warn'):c.enforce_credit_hard_stop?pill('硬熔断保护开启','warn'):pill('仅监测不硬熔断','muted')
  );
  text('gcp-bq-status','配置来源：'+(d.source||'env')+' · 最近查询：'+dateTime(bq.last_sync_at||bq.synced_at)+(bq.full_table?' · 表 '+bq.full_table:'')+(bq.last_error?' · 最近错误：'+bq.last_error:''));
  text('gcp-sa-status',creds.service_account_configured?('已配置（来源：'+(creds.service_account_source||'shared')+' · 邮箱：'+(creds.service_account_email||'已隐藏')+' · 项目：'+(creds.service_account_project||'未指定')+'）'):'尚未配置 Service Account JSON，可在「全局模型通道」或此处上传。');

  const rtRem=bq.realtime_remaining_usd;
  $('gcp-kpi-strip').replaceChildren(
    kpiCard('初始赠金总额 (Initial)',usd(bq.initial_credits_usd??c.initial_credits_usd,2),'配置的 Credits 初始额度',''),
    kpiCard('BigQuery 已抵扣 (Credits Used)',usd(bq.credits_used_usd,4),'UNNEST(credits) 累计已结算抵扣',''),
    kpiCard('BigQuery 结算后余额',usd(bq.settled_remaining_usd,4),'Initial - Credits Used','accent'),
    kpiCard('本地未结算增量 (Unsettled)',usd(bq.unsettled_local_usd,6),'latest_usage_end_ts 后 SQLite 消费',Number(bq.unsettled_local_usd||0)>0?'warn':''),
    kpiCard('实时预估剩余余额 (Realtime)',usd(rtRem,4),exhausted?'已触及硬熔断上限':rescuedByManual?'赠金已用完，由手动补充余额接管':'Settled - Unsettled Delta',exhausted?'err':rescuedByManual?'warn':(rtRem!=null?'ok':''))
  );
  const lagSec=bq.latest_usage_end_ts?Math.max(0,Math.round(Date.now()/1000-bq.latest_usage_end_ts)):null;
  text('gcp-bq-lag-info',(bq.latest_usage_end_ts?'账单最新 usage_end_time：'+dateTime(bq.latest_usage_end_ts)+'（延迟约 '+Math.floor(lagSec/60)+' 分钟）':'尚未同步 BigQuery 明细水位')+(bq.gross_cost_usd!=null?' · 毛费用 '+usd(bq.gross_cost_usd)+' · 净费用 '+usd(bq.net_cost_usd)+' '+(bq.currency||'USD'):''));
  text('gcp-bq-sql',bq.sql_preview||buildBqSqlPreview(bq.full_table||c.billing_table));
  table('gcp-credits-table',['赠金项目 (credit_name)','已抵扣 (used_usd)','初始额度 (initial_usd)','剩余额度 (remaining_usd)'],(bq.credits||[]).map(r=>[r.credit_name||'—',usd(r.used_usd),r.initial_usd!=null?usd(r.initial_usd,2):'未绑定规则',r.remaining_usd!=null?usd(r.remaining_usd):'—']));

  const official=mon.official||{},localV=mon.local_vertex_paid||mon.local||{},localAll=mon.local_all_providers||{};
  $('gcp-mon-pills').replaceChildren(...[
    c.monitoring_enabled?pill('Monitoring 定期对账开启','ok'):pill('Monitoring 定期对账关闭','muted'),
    monStatusPill(mon.status),
    mon.drift_ratio!=null?pill('偏差率 '+(Number(mon.drift_ratio)*100).toFixed(2)+'%',mon.status==='drift_detected'?'err':'muted'):null
  ].filter(Boolean));
  text('gcp-mon-status','最近对账：'+dateTime(mon.last_sync_at||mon.synced_at)+(mon.window_start_utc?' · 对账窗口 '+mon.window_start_utc+' ~ '+(mon.window_end_utc||'now'):'')+(mon.delta_tokens!=null?' · 总 Token 差额 (本地 - 官方)：'+mon.delta_tokens:'')+(mon.last_error?' · 错误：'+mon.last_error:''));
  const cmpRows=[];
  if(mon.synced||mon.last_sync_at||mon.synced_at||official.total_tokens!=null||localV.total_tokens!=null){
    const dNum=(a,b)=>(a!=null&&b!=null)?(Number(a)-Number(b)):'—';
    cmpRows.push(
      ['GCP Cloud Monitoring 官方 (online_serving/token_count)',official.input_tokens??'—',official.output_tokens??'—',official.thought_tokens??'—',official.cached_tokens??'—',official.total_tokens??'—'],
      ['本地 SQLite · Vertex AI (vertex_paid)',localV.input_tokens??0,localV.output_tokens??0,localV.thought_tokens??0,localV.cached_tokens??0,localV.total_tokens??((localV.input_tokens||0)+(localV.output_tokens||0)+(localV.thought_tokens||0))],
      ['本地 SQLite · 全通道参考 (all_providers)',localAll.input_tokens??'—',localAll.output_tokens??'—',localAll.thought_tokens??'—',localAll.cached_tokens??'—',localAll.total_tokens??'—'],
      ['对账差额 (Local Vertex - Official)',dNum(localV.input_tokens,official.input_tokens),dNum(localV.output_tokens,official.output_tokens),dNum(localV.thought_tokens,official.thought_tokens),dNum(localV.cached_tokens,official.cached_tokens),mon.delta_tokens??dNum(localV.total_tokens,official.total_tokens)]
    );
  }
  table('gcp-mon-compare-table',['数据源 / 口径','Input Tokens','Output Tokens','Thought Tokens','Cached Tokens','Total Tokens'],cmpRows);
  const monModels=official.by_model||mon.by_model||[];
  table('gcp-mon-models-table',['模型 (model_user_id)','Input','Output','Thought','Cached','Total'],monModels.map(m=>[m.model||m.model_user_id||'unknown',m.input_tokens??0,m.output_tokens??0,m.thought_tokens??0,m.cached_tokens??0,m.total_tokens??0]));
  for(const id of ['gcp-sync-bq','gcp-sync-monitoring','gcp-save-sa','gcp-clear-sa']){
    if(!$(id).hasAttribute('aria-busy'))$(id).disabled=false;
  }
  renderUnifiedCloudGcp(d,accountBalanceState,lastLedgerDash?.usage);
}
function renderGcpBilling(d,{forceBqForm=false,forceMonForm=false}={}){
  if(!d||!d.config)return;
  renderGcpBillingStatus(d);
  fillGcpBqForm(d.config,forceBqForm);
  fillGcpMonForm(d.config,forceMonForm);
}
function collectGcpBqPayload(){
  const initial=Number($('gcp-initial-credits').value);
  const bqInt=Number($('gcp-bq-interval').value);
  if(!Number.isFinite(initial)||initial<0)throw Error('初始赠金总额须为非负数字');
  if(!Number.isInteger(bqInt)||bqInt<60)throw Error('BigQuery 同步间隔须为 ≥60 秒的整数');
  return{
    bigquery_enabled:$('gcp-bq-enabled').checked,
    billing_project:$('gcp-billing-project').value.trim(),
    billing_table:$('gcp-billing-table').value.trim(),
    bigquery_location:$('gcp-bq-location').value.trim()||'US',
    initial_credits_usd:initial.toFixed(2),
    credit_grants:collectGrantRows(),
    bigquery_sync_interval_seconds:bqInt,
    enforce_credit_hard_stop:$('gcp-hard-stop').checked
  };
}
function collectGcpMonPayload(){
  const monInt=Number($('gcp-mon-interval').value);
  if(!Number.isInteger(monInt)||monInt<60)throw Error('Monitoring 对账间隔须为 ≥60 秒的整数');
  return{
    monitoring_enabled:$('gcp-mon-enabled').checked,
    monitoring_project:$('gcp-mon-project').value.trim(),
    monitoring_sync_interval_seconds:monInt
  };
}
function renderUnifiedBalance(bal,gcp,gSummary,{forceBalanceForm=false}={}){
  const u=resolveUnifiedBalance(bal,gcp,gSummary);
  if(bal)accountBalanceState=bal;
  const modePills={
    merged:pill('合成模式 · GCP + 手动补充','ok'),
    gcp:pill('GCP 赠金实时模式','ok'),
    manual:pill('手动校准模式','paid'),
    none:pill('余额未配置','muted')
  };
  $('unified-balance-pills').replaceChildren(...[
    modePills[u.mode]||pill('模式: '+u.mode,'muted'),
    u.gcpSynced?pill('BigQuery 已同步','ok'):pill('BigQuery 未同步','muted'),
    u.manualCfg?pill('手动余额已配置','paid'):pill('手动余额未设定','muted'),
    u.exhausted?pill('统一余额已耗尽 / 触发熔断','err'):(u.mode!=='none'?pill('当前可用余额正常','ok'):null)
  ].filter(Boolean));
  $('unified-balance-strip').replaceChildren(
    kpiCard('当前统一可用余额',u.mode==='none'?'未配置':usd(u.unifiedRem,4),u.mode==='merged'?'GCP 赠金实时 + 手动补充（无重复扣减）':u.mode==='gcp'?'BigQuery 已结算 − 本地未结算增量':u.mode==='manual'?'手动校准余额 − 校准后消费':'请同步 BigQuery 或设定手动余额',u.exhausted?'err':(u.mode==='none'?'':'ok')),
    kpiCard('GCP 赠金实时余额',u.gcpSynced?usd(u.gcpRealtime,4):'未同步',u.gcpSynced?('已结算 '+usd(u.gcpSettled,4)+' − 本地未结算 '+usd(u.gcpUnsettled,6)):'配置 BigQuery 账单导出后自动核算',u.gcpSynced?(Number(u.gcpRealtime??0)<=0?'warn':'accent'):''),
    kpiCard('手动校准 / 补充余额',u.manualCfg?(u.mode==='merged'?usd(u.setUsd??u.manualRem,2):usd(u.manualRem??u.setUsd,4)):'未设定',u.manualCfg?(u.mode==='merged'?('已作为额外现金合并（不重复扣减本地增量）'):('基准 '+usd(u.setUsd,2)+' · 校准后已消耗 '+money(u.spentMicro))):'可在下方设定基础余额或补充现金',u.manualCfg?'accent':'')
  );
  const noteMap={
    merged:'合成计算口径（merged）：当前统一可用余额 = max(0, (GCP 已结算剩余 − 本地未结算增量) + 手动补充余额 '+(u.setUsd!=null?usd(u.setUsd,2):'$0.00')+')；本地未结算增量仅在 GCP 实时余额中扣除一次，绝不重复扣减，赠金耗尽时自动消耗手动补充余额。',
    gcp:'计算口径（gcp）：当前统一可用余额 = max(0, BigQuery 已结算剩余 − latest_usage_end_ts 后本地未结算增量)，不重复扣除本地增量；如需叠加额外充值现金，可在下方设置补充余额。',
    manual:'计算口径（manual）：当前未同步 GCP BigQuery 账单，按 手动校准余额 − 校准后本地付费消耗 实时计算（联网搜索不计入扣减）。',
    none:'当前未配置手动余额且未同步 GCP BigQuery 账单；可通过下方表单设置余额或配置 BigQuery 导出表。'
  };
  text('unified-balance-note',noteMap[u.mode]||noteMap.none);
  if(u.manualCfg){
    text('balance-status',u.mode==='merged'?('手动补充余额：'+usd(u.setUsd,2)+'（于 '+dateTime(u.updatedAt)+' 设定）· 合并后当前统一可用余额：'+usd(u.unifiedRem,4)+'（不重复扣除本地增量）'):('预估当前剩余余额：'+usd(u.manualRem,4)+'（上次于 '+dateTime(u.updatedAt)+' 校准为 '+usd(u.setUsd,2)+' · 校准后已消耗 '+money(u.spentMicro)+'）'));
  }else{
    text('balance-status',u.gcpSynced?'尚未设定手动校准 / 补充余额（当前由 GCP 赠金实时余额驱动）':'尚未设定当前账户余额');
  }
  for(const id of ['save-balance','clear-balance'])if(!$(id).hasAttribute('aria-busy'))$(id).disabled=false;
  if(bal)App.core.fillTrackedForm('balance-form',()=>{
    const input=$('balance-input');
    if(!u.manualCfg)input.value='';
    else if(document.activeElement!==input){
      const inputNum=u.mode==='merged'?(u.setUsd??u.manualRem):(u.manualRem??u.unifiedRem);
      if(inputNum!=null)input.value=Number(inputNum).toFixed(2);
    }
  },forceBalanceForm);
}

$('gcp-add-grant').addEventListener('click',()=>{appendGrantRow({name_match:'',initial_usd:''});markDirty('gcp-bq-form');});
// 账本、云资源、对账页共用同一套余额与 GCP 表单。新请求只替代旧的账单读取，不影响预算刷新。
function beginBillingRead(){
  const gen=++billingFetchGen,signal=App.core.tabRequests.signal;
  return ()=>Boolean(App.core.token)&&!signal.aborted&&gen===billingFetchGen;
}
async function refreshUnifiedAfterGcp(g,isCurrent){
  if(!isCurrent())return;
  // 配置和状态来自同一份快照。余额请求可能慢于另一次保存，不能让它阻挡表单更新。
  renderGcpBilling(g);
  const bal=await api('account-balance').catch(()=>accountBalanceState);
  if(!isCurrent())return;
  if(bal?.mode!==accountBalanceState?.mode||bal?.exhausted!==accountBalanceState?.exhausted){
    renderUnifiedCloudGcp(g,bal,lastLedgerDash?.usage);
  }
  if(bal)accountBalanceState=bal;
  renderUnifiedBalance(accountBalanceState,g,null);
}
// 分表单写入返回整套账单快照。若请求期间另有读写，重读合并后的配置和对账结果，不能按回包顺序覆盖。
async function writeGcp(path,method,payload,saved){
  const started=billingFetchGen;
  const response=await api(path,method,payload);
  saved?.();
  const overlap=started!==billingFetchGen;
  const isCurrent=beginBillingRead();
  if(!overlap)return refreshUnifiedAfterGcp(response,isCurrent);
  // 先保留已提交的部分，避免重读失败时用旧的整页快照撤销另一份表单或凭据状态。
  const credentials=path==='gcp-billing/credentials';
  const current=gcpBillingState||response;
  if(credentials){
    renderGcpBillingStatus({...current,credentials:response.credentials});
  }else if(method==='DELETE'){
    renderGcpBilling({...current,config:response.config,source:response.source});
  }else if(method==='PUT'){
    const config={...current.config};
    for(const key of Object.keys(payload))if(key in response.config)config[key]=response.config[key];
    renderGcpBilling({...current,config,source:response.source});
  }
  let g;
  try{g=await api('gcp-billing');}
  catch(err){
    if(err?.name==='AbortError'||!isCurrent())throw err;
    const action=credentials?'独立凭据已更新':method==='DELETE'?'账单配置已恢复默认':
      method==='PUT'?'账单配置已保存':'同步请求已完成';
    throw Error(action+'，刷新完整账单状态失败。请稍后刷新核对。');
  }
  await refreshUnifiedAfterGcp(g,isCurrent);
}
for(const id of ['cloud-sync-bq','gcp-sync-bq'])$(id).addEventListener('click',e=>busy(e.target,async()=>{
  await writeGcp('gcp-billing/sync-bigquery','POST');
  notice('BigQuery 账单同步完成');
}));
for(const id of ['cloud-sync-mon','gcp-sync-monitoring'])$(id).addEventListener('click',e=>busy(e.target,async()=>{
  await writeGcp('gcp-billing/sync-monitoring','POST');
  notice('Cloud Monitoring 对账完成');
}));
$('cloud-refresh').addEventListener('click',e=>busy(e.target,async()=>{
  if(!(await confirmDiscardTabChanges('ledger','刷新统一云资源')))return;
  const isCurrent=beginBillingRead();
  const [gcpRes,balRes,colabRes]=await Promise.allSettled([
    api('gcp-billing'),
    api('account-balance'),
    refreshColabAsync({force:true,allowAutoRetry:false})
  ]);
  if(!isCurrent())return;
  const failed=[];
  if(balRes.value)accountBalanceState=balRes.value;
  else failed.push('账户余额');
  if(gcpRes.value)renderGcpBilling(gcpRes.value);
  else{
    failed.push('GCP 账单');
    renderUnifiedCloudGcp(gcpBillingState,accountBalanceState,lastLedgerDash?.usage);
  }
  if(balRes.value||gcpRes.value)renderUnifiedBalance(accountBalanceState,gcpBillingState,null);
  // 接口异常返回 null；探测失败也可能以 HTTP 200 返回上次的 CU 余额。
  const colab=colabRes.value,skipped=colab?.configured===false;
  const syncing=isColabWorkerRefreshing(colab);
  if(!colab||(!skipped&&!syncing&&colab.worker?.reachable===false))failed.push('Colab');
  const note=skipped?'（Colab 未配置，已跳过）':syncing?'（Colab 仍在同步）':'';
  if(failed.length){
    notice((failed.length===(skipped?2:3)?'云资源刷新失败':'部分云资源刷新失败')+'：'+failed.join('、')+note+'。请稍后重试。',true);
  }else notice('已刷新统一云资源总览'+note);
}));
$('refresh-gcp-billing').addEventListener('click',e=>busy(e.target,async()=>{
  if(!(await confirmDiscardTabChanges('ledger','刷新账单状态')))return;
  const isCurrent=beginBillingRead();
  const g=await api('gcp-billing');
  await refreshUnifiedAfterGcp(g,isCurrent);
  if(isCurrent())notice('已刷新统一余额与 GCP 账单状态');
}));
async function saveGcpConfig(formId,payload,label){
  const saved=App.core.captureFormSave(formId);
  await writeGcp('gcp-billing','PUT',payload,()=>{
    saved();
    if(payload.credit_grants)grantBaseline=payload.credit_grants;
  });
  notice(label+' 配置已保存'+(formIsDirty(formId)?'，新修改尚未保存':''));
}
const saveBq=$('gcp-save-config'),saveMon=$('gcp-save-mon'),resetGcp=$('gcp-reset-config');
bindFormSubmit('gcp-bq-form',[saveBq,resetGcp],()=>saveGcpConfig('gcp-bq-form',collectGcpBqPayload(),'BigQuery'));
bindFormSubmit('gcp-mon-form',[saveMon,resetGcp],()=>saveGcpConfig('gcp-mon-form',collectGcpMonPayload(),'Cloud Monitoring'));
resetGcp.addEventListener('click',()=>busy([resetGcp,saveBq,saveMon],async()=>{
  if(!(await confirmDialog('移除后台覆盖值，恢复 .env 默认 GCP Billing 与对账配置？',{danger:true,confirmLabel:'恢复默认'})))return;
  const resetBq=App.core.captureFormReset('gcp-bq-form',{read:readGrantRows,restore:restoreGrantEdits});
  const resetMon=App.core.captureFormReset('gcp-mon-form');
  await writeGcp('gcp-billing','DELETE',undefined,()=>{resetBq();resetMon();});
  notice('已恢复 .env 默认 GCP 账单配置');
}));
const saveSa=$('gcp-save-sa'),clearSa=$('gcp-clear-sa');
$('gcp-sa-file').addEventListener('change',e=>busy(saveSa,()=>loadJsonFileInto(e.target,$('gcp-sa-json'))));
bindFormSubmit('gcp-sa-form',[saveSa,clearSa],async()=>{
  const raw=$('gcp-sa-json').value.trim();
  if(!raw)throw Error('请先粘贴或导入 Service Account JSON');
  try{const parsed=JSON.parse(raw);if(!parsed||typeof parsed!=='object'||Array.isArray(parsed))throw 0;}catch{throw Error('Service Account JSON 格式无效，请检查内容');}
  const saved=App.core.captureFormSave('gcp-sa-form',{writeOnly:true});
  await writeGcp('gcp-billing/credentials','POST',{gcp_service_account_json:raw,clear:false},saved);
  notice('独立 Service Account JSON 已加密保存');
});
clearSa.addEventListener('click',()=>busy([clearSa,saveSa],async()=>{
  if(!(await confirmDialog('清除独立覆盖的 Service Account JSON，回退共享「全局模型通道」凭据？',{danger:true,confirmLabel:'清除覆盖'})))return;
  const saved=App.core.captureFormSave('gcp-sa-form',{writeOnly:true});
  await writeGcp('gcp-billing/credentials','POST',{gcp_service_account_json:'',clear:true},saved);
  notice('已清除独立 Service Account 覆盖');
}));

function elapsedPeriodFractions(tz,nowDate=new Date()){
  try{
    const parts=new Intl.DateTimeFormat('en-GB',{
      timeZone:tz||'Asia/Shanghai',
      year:'numeric',month:'2-digit',day:'2-digit',
      hour:'2-digit',minute:'2-digit',second:'2-digit',hour12:false
    }).formatToParts(nowDate);
    const get=t=>Number(parts.find(p=>p.type===t)?.value||0);
    const hour=get('hour')===24?0:get('hour');
    const dayFrac=Math.max(0,Math.min(1,(hour*3600+get('minute')*60+get('second'))/86400));
    const y=get('year')||nowDate.getUTCFullYear();
    const m=get('month')||(nowDate.getUTCMonth()+1);
    const d=Math.max(1,get('day')||nowDate.getUTCDate());
    const daysInMonth=new Date(Date.UTC(y,m,0)).getUTCDate()||30;
    const monthFrac=Math.max(0,Math.min(1,((d-1)+dayFrac)/daysInMonth));
    return {dayFrac,monthFrac};
  }catch{
    const dayFrac=(nowDate.getHours()*3600+nowDate.getMinutes()*60+nowDate.getSeconds())/86400;
    const daysInMonth=new Date(nowDate.getFullYear(),nowDate.getMonth()+1,0).getDate()||30;
    const monthFrac=((nowDate.getDate()-1)+dayFrac)/daysInMonth;
    return {dayFrac,monthFrac};
  }
}
function formatBudgetPeriodPace(usedMicro,limitMicro,kind,fracs){
  const used=Math.max(0,Number(usedMicro)||0);
  const limit=Number(limitMicro);
  const hasLimit=Number.isFinite(limit)&&limit>0;
  const pctStr=hasLimit?percent.format(used/limit):(limit===0?(used>0?'上限 $0（已超）':'上限 $0'):'—');
  if(kind==='day'){
    if(used===0)return pctStr+' · 日末预计 $0.0000';
    if(fracs.dayFrac>=300/86400)return pctStr+' · 日末预计 '+money(used/fracs.dayFrac,4);
    return pctStr+' · 速率样本积累中';
  }
  if(kind==='month'){
    if(used===0)return pctStr+' · 月末预计 $0.0000';
    if(fracs.monthFrac>=0.02)return pctStr+' · 月末预计 '+money(used/fracs.monthFrac,4);
    return pctStr+' · 速率样本积累中';
  }
  return pctStr;
}

function fillBudgetForm(config,force=false){
  App.core.fillTrackedForm('budget-policy',()=>{
    for(const [k,id] of [['daily_usd','budget-daily'],['monthly_usd','budget-monthly'],['user_daily_usd','budget-user'],['patrol_daily_usd','budget-patrol'],['memory_daily_usd','budget-memory'],['proactive_daily_usd','budget-proactive'],['admin_daily_usd','budget-admin']])$(id).value=config[k];
  },force);
}
async function ledger({forceColabRefresh=false,refreshColab=true,forceForms=false}={}){
  // 解除熔断、手动刷新及保存后的重读可能交错。已保存的表单不再标脏，不能仅靠 dirty 防止旧快照回写。
  const gen=++ledgerFetchGen,signal=App.core.tabRequests.signal;
  const isCurrent=()=>App.core.token&&!signal.aborted&&gen===ledgerFetchGen;
  const billingCurrent=beginBillingRead();
  // Colab 算力与余额独立并发拉取，主账本返回后立刻完成整页渲染。
  if(refreshColab)refreshColabAsync({force:forceColabRefresh,allowAutoRetry:!forceColabRefresh});
  const [dashRes,polRes,gcpRes]=await Promise.allSettled([api('global/dashboard'),api('budget'),api('gcp-billing')]);
  if(!isCurrent())return;
  if(billingCurrent()&&!gcpBillingState?.config&&(!gcpRes.value?.config||dashRes.status==='rejected'||polRes.status==='rejected')){
    for(const id of ['gcp-bq-status','gcp-mon-status'])text(id,'账单配置尚未载入，请点击「刷新账单状态」重试。');
  }
  if(dashRes.status!=='fulfilled')throw dashRes.reason;
  if(polRes.status!=='fulfilled')throw polRes.reason;
  const d=dashRes.value,policy=polRes.value;
  let gcpVal=gcpRes.status==='fulfilled'?gcpRes.value:null;
  let balVal=d.budget_status?.account_balance??null;
  if(!balVal&&billingCurrent()){
    balVal=await api('account-balance').catch(err=>{
      if(err?.name==='AbortError')throw err;
      return accountBalanceState;
    });
    if(!isCurrent())return;
  }
  lastLedgerDash=d;
  if(!billingCurrent()){gcpVal=gcpBillingState;balVal=accountBalanceState;}
  if(gcpVal)gcpBillingState=gcpVal;
  if(balVal)accountBalanceState=balVal;
  const tz=usageZoneFromDash(d);
  const usage=d.usage,periods=[['today','今日 '+zoneLabel(tz)],['month','本月 '+zoneLabel(tz)],['lifetime','累计可追溯']];
  const modelLabels={hydrogen:'Hydrogen',helium:'Helium',neon:'Neon',carbon:'Carbon',memory_flex:'Hydrogen Flex',helium_flex:'Helium Flex',neon_flex:'Neon Flex',carbon_flex:'Carbon Flex',decision:'Decisions',unknown:'历史未归属（Gemini）'};
  const thinkingStatLabels={low:'low · 轻量',medium:'medium · 均衡',high:'high · 深入',xhigh:'xhigh · 最高',minimal:'minimal · 极简',none:'none · 无思考（门卫）',unknown:'历史未记录档位'};
  const fmtProv=p=>App.views.providerBadge?App.views.providerBadge(p):pill(p||'—','muted');
  table('token-ledger',['范围','API 尝试 / 有用量','输入','缓存输入','输出','思考','观测缓存 / Interactions 输入'],periods.map(([key,label])=>{const t=usage.token_usage?.[key];if(!t)return[label,'未知','未知','未知','未知','未知','未知'];const cache=t.cache_hit_ratio===null||t.cache_hit_ratio===undefined?'未知':(100*t.cache_hit_ratio).toFixed(1)+'%';return[label,t.calls+' / '+t.known_usage_calls+(t.unknown_usage_calls?'（'+t.unknown_usage_calls+' 次用量未知）':''),t.known_usage_calls?t.input_tokens:'未知',t.cache_known_calls?t.cached_tokens:'未知',t.known_usage_calls?t.output_tokens:'未知',t.thought_known_calls?t.thought_tokens:'未知',cache+(t.cache_coverage_complete===false?'（下界）':'')+' · 覆盖 '+t.cache_known_calls+'/'+t.interaction_calls+' 次 Interactions'];}));
  table('provider-ledger',['范围','API 通道','调用次数','输入','输出','思考','缓存 Token','预算扣账','已确认估算'],periods.flatMap(([key,label])=>(usage.token_usage?.[key]?.by_provider||[]).map(p=>[label,fmtProv(p.provider),p.calls,p.input_tokens??0,p.output_tokens??0,p.thought_tokens??0,p.cached_tokens??0,p.provider==='gemini_free'?'$0.000000 (Free)':money(p.charged_amount),p.estimated_amount!=null?money(p.estimated_amount):'未知'])));
  table('work-ledger',['动作','动作编号','所属任务','模型调用','已确认估算','含预留扣账'],(usage.recent_work||[]).map(w=>[
    w.kind==='legacy'?'升级前未记录归属':w.kind,w.work_id||'—',w.root_id&&w.root_id!==w.work_id?w.root_id:'—',w.calls,
    w.known_calls?money(w.estimated_microdollars)+(w.known_calls<w.calls?'（部分）':''):'未知',money(w.charged_microdollars)
  ]));
  table('cost-ledger',['范围','预算扣账（含在途 / 中断估算）','已确认账单估算','估算覆盖'],periods.map(([key,label])=>{const c=usage.cost_estimates?.[key];if(!c)return[label,'未知','未知','未知'];const diff=c.estimated_microdollars!=null&&c.charged_microdollars>c.estimated_microdollars?'（中断/在途 '+money(c.charged_microdollars-c.estimated_microdollars)+'）':'';return[label,money(c.charged_microdollars),money(c.estimated_microdollars),c.complete?'完整':c.estimated_calls+' 次已确认 / '+c.unknown_estimate_calls+' 次未知'+diff];}));
  table('model-ledger',['范围','模型','调用','输入 / 缓存 / 思考','预算扣账','已确认估算'],periods.flatMap(([key,label])=>(usage.token_usage?.[key]?.by_model||[]).map(m=>[label,modelLabels[m.model_lane]||m.model_lane,m.calls,m.model_lane==='unknown'?'未记录 / 未记录 / 未记录':m.input_tokens+' / '+m.cached_tokens+' / '+m.thought_tokens,money(m.charged_amount),m.estimated_calls?money(m.estimated_amount):'未知'])));
  table('thinking-ledger',['范围','模型','思考档位','调用','输入 / 缓存 / 输出 / 思考','预算扣账','已确认估算'],periods.flatMap(([key,label])=>(usage.token_usage?.[key]?.by_thinking||[]).map(t=>[label,modelLabels[t.model_lane]||t.model_lane,thinkingStatLabels[t.thinking_level]||t.thinking_level,t.calls,t.model_lane==='unknown'?'未记录':t.input_tokens+' / '+t.cached_tokens+' / '+t.output_tokens+' / '+t.thought_tokens,money(t.charged_amount),t.estimated_calls?money(t.estimated_amount):'未知'])));
  table('effective-cache',['范围','合资格调用','有效覆盖率'],periods.map(([key,label])=>{const t=usage.token_usage?.[key];return[label,t?.effective_cache_calls||0,t?.effective_cache_hit_ratio==null?'暂无合资格观测':(t.effective_cache_hit_ratio*100).toFixed(1)+'%'];}));
  const cacheHealth=usage.cache_health||{};
  text('cache-alert',cacheHealth.prefix_busts_today?'⚠ 今日前缀异常击穿 '+cacheHealth.prefix_busts_today+' 次，请查看安全日志及截断、配置变更时间':'今日未记录前缀异常击穿；有效覆盖率稳态目标 ≥90%');
  $('cache-alert').className=cacheHealth.prefix_busts_today?'error':'muted';
  if(cacheHealth.prefix_busts_today&&$('ledger-fold-work-cache'))$('ledger-fold-work-cache').open=true;
  const h=usage.history||{};
  text('ledger-coverage','观测记录起点 '+(h.since_utc||'尚无记录')+(h.lifetime_call_count_complete===false?' · 旧累计调用明细不完整':'')+(h.legacy_unattributed_microdollars?' · 旧累计中 '+money(h.legacy_unattributed_microdollars)+' 无可追溯用量明细':''));
  fillBudgetForm(policy.config,forceForms);
  const b=d.budget_status||{},sb=b.sub_budgets||{};
  const balResolved=resolveUnifiedBalance(balVal,gcpVal,b.gcp_billing);
  const stopReasons=resolveBudgetStopReasons(d,b,balResolved);
  const stopDesc=(b.hard_stop||d.budget_circuit_open||balResolved.exhausted)
    ?('当前暂停付费工作'+(stopReasons.length?'（'+stopReasons.join('、')+'）':''))
    :'当前允许按额度调用';
  text('budget-source','配置来自 '+policy.source+' · '+stopDesc+((b.daily_calendar_carry||b.monthly_calendar_carry)?' · 历史时区迁移保守占用（日/月）：'+money(b.daily_calendar_carry||0)+' / '+money(b.monthly_calendar_carry||0)+'，不代表新增真实花销':''));
  const resetCircuitBtn=$('reset-budget-circuit');
  if(resetCircuitBtn)resetCircuitBtn.hidden=!Boolean(d.budget_circuit_open||b.circuit);
  if(billingCurrent())renderUnifiedBalance(balVal,gcpVal,b.gcp_billing,{forceBalanceForm:forceForms});
  const fracs=elapsedPeriodFractions(tz);
  table('budget-periods',['范围','账单扣账额','上限','占比 / 预计'],[
    ['今日 '+(b.day_local||b.day||b.day_utc||''),money(b.daily),money(b.daily_limit),formatBudgetPeriodPace(b.daily,b.daily_limit,'day',fracs)],
    ['本月 '+(b.month_local||b.month||b.month_utc||''),money(b.monthly),money(b.monthly_limit),formatBudgetPeriodPace(b.monthly,b.monthly_limit,'month',fracs)],
    ['单用户今日最高',money(b.user_top_daily||0),money(b.user_daily_limit??0),formatBudgetPeriodPace(b.user_top_daily||0,b.user_daily_limit??0,'day',fracs)],
    ['B 站巡逻今日',money(sb.patrol?.used||0),money(sb.patrol?.limit??0),formatBudgetPeriodPace(sb.patrol?.used||0,sb.patrol?.limit??0,'day',fracs)],
    ['记忆提炼今日',money(sb.memory?.used||0),money(sb.memory?.limit??0),formatBudgetPeriodPace(sb.memory?.used||0,sb.memory?.limit??0,'day',fracs)],
    ['世界引擎与主动生成今日',money(sb.proactive?.used||0),money(sb.proactive?.limit??0),formatBudgetPeriodPace(sb.proactive?.used||0,sb.proactive?.limit??0,'day',fracs)],
    ['管理沙盒今日',money(sb.admin?.used||0),money(sb.admin?.limit??0),formatBudgetPeriodPace(sb.admin?.used||0,sb.admin?.limit??0,'day',fracs)]
  ]);
  if(billingCurrent()){
    if(gcpVal)renderGcpBilling(gcpVal,{forceBqForm:forceForms,forceMonForm:forceForms});
    else renderUnifiedCloudGcp(null,balVal,usage);
  }
  renderUnifiedCloudColab(cachedColabOverview,colabUnavailableReason);
}
function usageZoneFromDash(d){
  return d?.usage?.timezone||d?.usage?.budget_timezone||d?.budget_status?.timezone||'Asia/Shanghai';
}
// 保存与重置互斥，仍可编辑字段。重置直接采用 DELETE 回包，后续账本刷新可能被解除熔断等操作替代。
App.core.bindFormActions('budget-policy','reset-budget',async()=>{
  const saved=App.core.captureFormSave('budget-policy');
  await api('budget','PUT',{daily_usd:$('budget-daily').value,monthly_usd:$('budget-monthly').value,user_daily_usd:$('budget-user').value,patrol_daily_usd:$('budget-patrol').value,memory_daily_usd:$('budget-memory').value,proactive_daily_usd:$('budget-proactive').value,admin_daily_usd:$('budget-admin').value});
  saved();
  notice('全局与分项预算已保存并立即生效'+(formIsDirty('budget-policy')?'，新修改尚未保存':''));
  await ledger({refreshColab:false});
},async()=>{
  if(!(await confirmDialog('移除后台覆盖值，恢复 .env 中的全局与分项预算？',{danger:true,confirmLabel:'恢复 .env 预算'})))return;
  const reset=App.core.captureFormReset('budget-policy');
  const policy=await api('budget','DELETE');
  reset();
  fillBudgetForm(policy.config);
  notice('已恢复 .env 全局与分项预算'+(formIsDirty('budget-policy')?'，新修改尚未保存':''));
  await ledger({refreshColab:false});
});
async function resetBudgetCircuitAction(btn){
  await busy(btn,async()=>{
    if(!(await confirmDialog('确认解除当前单笔预扣超支触发的预算熔断锁？解除后将立即恢复付费调用（日/月及账户余额上限仍正常生效）。',{danger:true,confirmLabel:'解除预算熔断'})))return;
    const res=await api('budget/circuit','DELETE');
    notice(res?.cleared?'已解除预算熔断锁，日/月预算与账户余额限制仍生效':'当前未处于预算熔断状态');
    await Promise.all([
      dashboard(undefined,{lightweight:true}),
      App.core.tab==='ledger'?ledger({refreshColab:false}):null
    ]);
  });
}
if($('reset-budget-circuit'))$('reset-budget-circuit').addEventListener('click',e=>resetBudgetCircuitAction(e.target));
if($('overview-reset-budget-circuit'))$('overview-reset-budget-circuit').addEventListener('click',e=>resetBudgetCircuitAction(e.target));
App.core.bindFormActions('balance-form','clear-balance',async()=>{
  const val=Number($('balance-input').value);
  if(!Number.isFinite(val)||val<0||val>100000)throw Error('请输入 0–100000 之间的余额数字');
  const saved=App.core.captureFormSave('balance-form');
  const res=await api('account-balance','PUT',{balance_usd:$('balance-input').value});
  accountBalanceState=res;
  saved();
  const inputVal=res.mode==='merged'?(res.set_usd??res.manual_remaining_usd??res.remaining_usd):(res.manual_remaining_usd??res.remaining_usd);
  if(inputVal!=null&&!formIsDirty('balance-form')){
    $('balance-input').value=Number(inputVal).toFixed(2);
    clearDirty('balance-form');
  }
  notice(res.mode==='merged'?('手动补充余额已设为 '+usd(res.set_usd??val,2)+' · 当前统一可用余额 '+usd(res.remaining_usd,4)):('账户余额已校准为 '+usd(res.remaining_usd,4)));
  await ledger({refreshColab:false});
},async()=>{
  if(!(await confirmDialog('清除当前手动账户余额记录？',{danger:true,confirmLabel:'清除记录'})))return;
  const reset=App.core.captureFormReset('balance-form');
  const res=await api('account-balance','DELETE');
  reset();
  renderUnifiedBalance(res,gcpBillingState,null);
  notice('已清除手动账户余额记录'+(res.gcp_synced?'，当前由 GCP 赠金实时余额独立驱动':'')+(formIsDirty('balance-form')?'，新修改尚未保存':''));
  await ledger({refreshColab:false});
});
$('refresh-ledger').addEventListener('click',e=>busy(e.target,async()=>{
  if(!(await confirmDiscardTabChanges('ledger','刷新账本')))return;
  await ledger({forceColabRefresh:true});
}));

trackDirty('balance-form','手动余额校准');
trackDirty('gcp-bq-form','BigQuery 账单配置');
App.core.registerDiscardHandler('gcp-bq-form',()=>renderGrantRows(grantBaseline));
trackDirty('gcp-mon-form','Cloud Monitoring 配置');
trackDirty('gcp-sa-form','独立 Service Account');
trackDirty('budget-policy','全局与分项预算');

onLogout(()=>{
  clearColabAutoRefresh();
  colabFetchGen++;
  colabLoading=false;
  overviewLightweightTicks=0;
  overviewCloudFoldInitialized=false;
  grantBaseline=[];
  gcpBillingState=null;
  accountBalanceState=null;
  cachedProvidersOverview=null;
  cachedGcpOverview=null;
  cachedColabOverview=null;
  cachedSystemModules=null;
  colabUnavailableReason='';
  lastOverviewDash=null;
  lastLedgerDash=null;
  cloudTrendDays=14;
  syncTrendButtons();
  for(const id of ['stat-calls','stat-injection','stat-noise','stat-uptime','budget-spend','budget-left','budget-month','pipeline-state','image-cache'])text(id,'—');
  for(const id of ['overview-day','budget-limit','budget-label','budget-percent','rate-label','overview-gcp-note','overview-colab-sync-note','cloud-colab-sync-note','unified-balance-note','balance-status','gcp-bq-status','gcp-bq-lag-info','gcp-sa-status','gcp-mon-status','budget-source','ledger-coverage','cache-alert','cloud-gcp-sync-meta','cloud-cu-chart-note','cloud-accel-note','colab-cu-chart-note','colab-accel-note'])text(id,'');
  $('overview-colab-sync-note').hidden=true;
  $('cloud-colab-sync-note').hidden=true;
  if($('overview-budget-circuit-actions'))$('overview-budget-circuit-actions').hidden=true;
  if($('reset-budget-circuit'))$('reset-budget-circuit').hidden=true;
  for(const id of ['cloud-trend-readout','colab-trend-readout'])text(id,'悬停或选中柱条查看单日明细');
  text('cloud-gcp-credit-label','等待同步');
  $('cloud-gcp-credit-bar').value=0;
  delete $('cloud-gcp-credit-bar').dataset.level;
  $('overview-day').removeAttribute('datetime');
  $('budget').value=0;
  text('rest-overview-badge','作息读取中');
  $('overview-routing-gcp').hidden=true;
  $('overview-gcp-strip').hidden=true;
  text('gcp-bq-sql','配置 billing_table 后可预览查询 SQL。');
  renderLanes([],0);
  for(const id of ['overview-health-strip','overview-routing-pills','overview-gcp-strip','unified-balance-pills','unified-balance-strip','gcp-bq-pills','gcp-kpi-strip','gcp-mon-pills','gcp-grants-list','token-ledger','work-ledger','provider-ledger','cost-ledger','budget-periods','model-ledger','thinking-ledger','effective-cache','gcp-credits-table','gcp-mon-compare-table','gcp-mon-models-table','cloud-gcp-pills','cloud-gcp-kpis','cloud-colab-pills','cloud-colab-kpis','cloud-warm-sessions','cloud-cu-chart','cloud-gpu-breakdown','cloud-accel-stats','colab-warm-sessions','colab-cu-chart','colab-gpu-breakdown','colab-accel-stats'])$(id).replaceChildren();
  for(const id of ['save-balance','clear-balance','gcp-sync-bq','gcp-sync-monitoring','gcp-save-sa','gcp-clear-sa','cloud-sync-bq','cloud-sync-mon'])$(id).disabled=true;
});

Object.defineProperties(App.views,{
  cachedProvidersOverview:{get:()=>cachedProvidersOverview,set:v=>{cachedProvidersOverview=v;},enumerable:true},
  cachedColabOverview:{get:()=>cachedColabOverview,set:v=>{cachedColabOverview=v;},enumerable:true},
  cachedSystemModules:{get:()=>cachedSystemModules,set:v=>{cachedSystemModules=v;},enumerable:true},
  colabUnavailableReason:{get:()=>colabUnavailableReason,set:v=>{colabUnavailableReason=v;},enumerable:true},
  colabFetchGen:{get:()=>colabFetchGen,set:v=>{colabFetchGen=v;},enumerable:true},
  cloudTrendDays:{get:()=>cloudTrendDays,set:v=>{cloudTrendDays=v;},enumerable:true},
  gcpBillingState:{get:()=>gcpBillingState,set:v=>{gcpBillingState=v;},enumerable:true},
  accountBalanceState:{get:()=>accountBalanceState,set:v=>{accountBalanceState=v;},enumerable:true}
});

Object.assign(App.views,{
  isColabWorkerRefreshing,colabSyncNoteText,setColabSyncNote,formatTtlCompact,syncTrendButtons,
  renderWarmSessionsList,renderCuTrendChart,renderGpuBreakdownList,renderAccelStatsList,
  renderColabAnalyticsOnPage,renderUnifiedCloudGcp,renderUnifiedCloudColab,renderRestHours,
  renderOverviewHealth,resolveBudgetStopReasons,categoryNames,laneNames,formatBudgetPeriodPace,
  monStatusPill,resolveUnifiedBalance,renderOverviewRoutingGcp,stampDashboard,dashboard,
  renderGcpBillingStatus,fillGcpBqForm,fillGcpMonForm,renderGcpBilling,
  collectGcpBqPayload,collectGcpMonPayload,renderUnifiedBalance,ledger
});

Object.assign(App.actions,{
  fetchColabOverview,applyColabOverviewUpdate,scheduleColabFollowUp,refreshColabAsync,
  setCloudTrendDays,fetchOverviewPayload
});
})(App);
