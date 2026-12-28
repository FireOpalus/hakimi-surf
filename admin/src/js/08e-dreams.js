((App)=>{
const {$,el,text,pill,pillRow,dateTime,kpiCard,selectOption,setButtonDisabled}=App.core;
const api=(...args)=>App.core.api(...args),busy=(...args)=>App.core.busy(...args);
const id='dream-policy',form=$(id),limit=6;
const labels={zone0:'公开经历 · Zone 0',patrol:'公开巡逻',summary:'公开日摘要',ledger:'公开心愿与策略',group:'群活跃计数',echo:'旧梦残影',builtin:'内置意象'};
const events={mc_strategy_plan:'MC 战略计划',automation_morning_seed:'晨间生活愿望',mc_build_plan:'MC 建造灵感',self_memo:'生活待办',world_life:'世界动态',patrol:'巡逻事件'};
const kinds={daily:'日常梦',nostalgia:'怀旧梦',wish:'愿望梦',nightmare:'噩梦',absurd:'荒诞梦',serial:'连续梦',lucid:'清醒梦'};
const stages={first:'初夜',deep:'深夜',dawn:'近醒',nap:'小憩'};
const themes={architecture:'建筑',nature:'自然',sound:'声音',painting:'绘画',planting:'种植',rest:'休息'};
const choices=map=>Object.entries(map).map(([k,v])=>selectOption(k,v));
$('dream-type').replaceChildren(selectOption('','随机'),...choices(kinds));
$('dream-stage').replaceChildren(...choices(stages));
const moods={curious:'好奇',cozy:'温暖',relaxed:'放松',playful:'俏皮',creative:'灵感',pleased:'愉快'};
const verification={builtin:'内置意象',candidate:'仍在候选集',expired:'已超期',disabled:'来源已关',withdrawn:'已撤回',outside_sample:'当前样本未找到',unavailable:'暂时无法核验',legacy_match:'旧记录仅匹配到同类意象'};
const windowNote='关键词只在筛选后最新的 240 篇中查找。可缩短日期范围查找更早的梦。';
const errors={dream_cooldown:'这篇梦刚刚重温过，请在 24 小时后再试。',dream_not_found:'这篇梦已被删除或遗忘，请刷新梦册。',dream_revision_conflict:'策略已在另一处更改。请重新载入后再编辑。',invalid_date_range:'起始日不能晚于截止日。'};
let revision=null,defaults=null,filters={},offset=0,selected='',pageSeq=0,detailSeq=0,overviewSeq=0;

function policyError(message=''){
  const previous=$('dream-error').textContent;
  if(previous&&$('notice-text').textContent===previous)App.core.hideNotice();
  text('dream-error',message);
  $('dream-error').hidden=!message;
  if(message){
    App.actions.revealSectionFor(form);
    App.core.notice(message,true);
  }
}
function writePolicy(data){
  for(const key of Object.keys(defaults)){
    const c=$('dream-'+key);
    if(key==='weights'){
      for(const k of Object.keys(kinds))$('dream-weight-'+k).value=String(data.weights[k]);
    }else if(c.type==='checkbox')c.checked=data[key];
    else c.value=String(data[key]);
  }
}
function readPolicy(){
  const values={};
  for(const key of Object.keys(defaults)){
    const c=$('dream-'+key);
    if(key==='weights'){
      values.weights=Object.fromEntries(Object.keys(kinds).map(k=>[k,Number($('dream-weight-'+k).value)]));
    }else values[key]=c.type==='checkbox'?c.checked:c.type==='number'?Number(c.value):c.value;
  }
  return values;
}
App.core.trackDirty(id,'梦境策略');
const fill=App.core.createConfigLoader(id,['dream-reset'],data=>{
  revision=data.revision;
  writePolicy(data.settings);
  policyError();
});
App.core.registerDiscardHandler(id,()=>policyError());
form.addEventListener('input',()=>policyError());
for(const target of [form,$('dream-filters'),$('dream-sample')]){
  target.addEventListener('invalid',e=>{
    App.actions.revealSectionFor(target);
    const field=e.target.closest('label')?.firstChild?.textContent||'输入项';
    const message=field.trim()+'填写有误。'+e.target.validationMessage;
    if(target===form)policyError(message);
    else App.core.notice(message,true);
  },true);
}
async function loadOverview(){
  const seq=++overviewSeq;
  const data=await api('dreams/overview');
  if(seq!==overviewSeq||data.revision<revision)return;
  if(!defaults){
    defaults=data.defaults;
    for(const key of ['world','style','motif']){
      $('dream-'+key).replaceChildren(selectOption('','随机'),...data[key+'s'].map(v=>selectOption(v,v)));
    }
  }
  fill(data);
  const p=data.settings,s=data.stats;
  const mode=!p.enabled?'已暂停':p.mode==='local'?'纯本地':'可选润色';
  $('dream-stats').replaceChildren(
    kpiCard('梦册',s.total+' 篇',mode),
    kpiCard('已收藏',s.favorites+' 篇','已润色 '+s.polished+' 篇'),
    kpiCard('今日润色',s.calls+' / '+p.daily_calls+' 次','$'+s.daily_usd.toFixed(4)+' / $'+p.daily_usd),
    kpiCard('本月费用','$'+s.monthly_usd.toFixed(4),'月预算 $'+p.monthly_usd)
  );
}
App.core.bindFormActions(id,'dream-reset',async()=>{
  if(revision===null)return;
  const settings=readPolicy();
  if(!Object.keys(kinds).some(k=>k!=='serial'&&settings.weights[k]>0)){
    policyError('连续梦需要前篇，请至少给一种其他梦型设置大于零的权重。');
    return;
  }
  const saved=App.core.captureFormSave(id);
  let result;
  try{result=await api('dreams/settings','PUT',{settings,revision});}
  catch(e){
    if(e.name!=='AbortError')policyError(errors[e.message]||'策略未保存。'+e.message);
    return;
  }
  revision=result.revision;
  saved();
  policyError();
  App.core.notice(App.core.isFormDirty(id)?'已保存提交时的策略，新修改仍待保存。':'梦境策略已保存。');
  if(App.core.tab==='dreams')await refresh();
},async()=>{
  if(!defaults)return;
  writePolicy(defaults);
  App.core.syncFormDirty(id,false);
  policyError();
  App.core.notice(App.core.isFormDirty(id)?'已填入默认值，保存后生效。':'当前已是默认策略。');
});
$('dream-reload').addEventListener('click',()=>busy([$('dream-reload'),$('dream-save'),$('dream-reset')],async()=>{
  if(await App.core.confirmDiscardTabChanges('dreams','重新载入策略'))await loadOverview();
}));

function narrative(d,meta){
  return [
    pillRow(pill(meta,'paid'),pill(kinds[d.kind]),pill(stages[d.stage]),pill(d.style),pill(d.kind==='nightmare'?'醒后缓神':moods[d.mood])),
    el('p',d.world+' · 第 '+d.chapter+' 章'+(d.guest?' · 来自'+d.guest+'的客人':'')+' · '+themes[d.theme],'muted'),
    el('h3',d.title),el('p',d.body,'dream-body')
  ];
}
function showDetail(d){
  const paper=$('dream-detail');
  const actions=el('div',undefined,'row dream-actions');
  function action(label,method,suffix,body,cls='secondary'){
    const b=el('button',label,cls);
    b.type='button';
    b.addEventListener('click',()=>busy([b,...[...actions.children].filter(c=>c!==b)],async()=>{
      const remove=method==='DELETE'&&!suffix;
      if(suffix==='/share'&&!await App.core.confirmDialog('小屋将无法再读取这张梦卡，原有分享冷却保持不变。',{title:'撤回分享？',confirmLabel:'撤回'}))return;
      if(remove&&!await App.core.confirmDialog('正文、意象来源和未结束的余韵将一起移除。分享也会撤回，该时段不会重新生成。',{title:'删除这篇梦？',danger:true,confirmLabel:'删除'}))return;
      try{await api('dreams/entries/'+d.id+suffix,method,body);}
      catch(e){throw Error(errors[e.message]||e.message);}
      if(remove&&selected===d.id){
        selected='';
        paper.replaceChildren();
      }
      if(App.core.tab==='dreams')await refresh();
    }));
    actions.append(b);
    return b;
  }
  if(d.unavailable){
    paper.replaceChildren(el('p','内容校验失败，无法展示这篇梦。','error'),actions);
  }else{
    const sources=el('ul',undefined,'dream-sources');
    for(const i of d.images){
      const origin=[labels[i.origin],events[i.event],i.day].filter(Boolean).join(' · ');
      sources.append(el('li',[el('strong',i.motif),el('span',origin,'muted')]));
    }
    const freshness=d.favorite?'已收藏，暂停衰减':'重温可恢复清晰度，每 24 小时一次';
    paper.replaceChildren(...narrative(d,'虚构 · '+(d.polished?'已润色':'本地')),
      el('p',dateTime(d.created_at)+' · 清晰度 '+Math.round(100*d.clarity)+'% · '+freshness,'muted'),
      el('h4','意象来源'),sources,actions);
    const verify=el('button','核验来源','secondary');
    verify.type='button';
    verify.addEventListener('click',()=>busy([verify,...[...actions.children].filter(c=>c!==verify)],async()=>{
      const seq=detailSeq;
      let result;
      try{result=await api('dreams/entries/'+d.id+'/verify','GET',undefined,{signal:App.core.activeRequestSignal()});}
      catch(e){throw Error(errors[e.message]||e.message);}
      if(seq!==detailSeq||selected!==d.id)return;
      sources.replaceChildren(...result.items.map((item,index)=>{
        const i=d.images[index];
        const origin=[labels[i.origin],events[i.event],i.day].filter(Boolean).join(' · ');
        return el('li',[el('strong',i.motif),el('span',origin,'muted'),pill(verification[item.status]||'暂时无法核验')]);
      }));
    }));
    sources.setAttribute('aria-live','polite');
    actions.append(verify);
    action(d.favorite?'取消收藏':'收藏','PUT','/favorite',{favorite:!d.favorite},'primary');
    const minutes=Math.ceil(d.cooldown_seconds/60);
    setButtonDisabled(action(minutes?'重温还需 '+minutes+' 分钟':'重温','POST','/rewarm',{}),minutes>0);
  }
  if(d.shared)action('撤回分享','DELETE','/share');
  action('删除','DELETE','',undefined,'danger');
}
async function selectDream(entryId,focus=false){
  const seq=++detailSeq;
  selected=entryId;
  for(const b of $('dream-list').children)b.setAttribute('aria-pressed',String(b.dataset.entry===selected));
  const paper=$('dream-detail');
  text('dream-detail','正在翻开梦册…');
  try{
    const data=await api('dreams/entries/'+entryId);
    if(seq!==detailSeq)return;
    showDetail(data);
    if(focus&&window.matchMedia?.('(max-width: 760px)').matches)paper.focus();
  }catch(e){
    if(seq===detailSeq&&e.name!=='AbortError')text('dream-detail',errors[e.message]||e.message);
  }
}
async function loadPage(start){
  const seq=++pageSeq;
  const data=await api('dreams/entries/query','POST',{...filters,limit,offset:start},{signal:App.core.activeRequestSignal()});
  if(seq!==pageSeq)return;
  if(!data.items.length&&start>0)return loadPage(Math.max(0,Math.ceil(data.total/limit)-1)*limit);
  offset=start;
  text('dream-window',data.searched===undefined?windowNote:
    '已在筛选后最新的 '+data.searched+' 篇中找到 '+data.total+' 篇。'+(data.truncated?'已达 240 篇上限，可缩短日期范围继续查找。':''));
  const list=$('dream-list');
  list.replaceChildren();
  for(const d of data.items){
    const date=d.day+' · '+(d.rest_kind==='sleep'?'睡眠':'小憩');
    const b=el('button',[
      el('span',date+(d.favorite?' · 已收藏':'')+(d.shared?' · 梦卡':''),'muted'),el('strong',d.title||'内容不可用'),
      el('span',d.unavailable?'校验失败':d.world+' · '+kinds[d.kind]+' · '+stages[d.stage],'muted')
    ],'dream-entry');
    b.type='button';
    b.dataset.entry=d.id;
    b.setAttribute('aria-controls','dream-detail');
    b.addEventListener('click',()=>busy([b],()=>selectDream(d.id,true)));
    list.append(b);
  }
  setButtonDisabled($('dream-prev'),offset===0);
  setButtonDisabled($('dream-next'),offset+limit>=data.total);
  text('dream-page',data.total?(offset/limit+1)+' / '+Math.ceil(data.total/limit)+' 页':'0 篇');
  if(data.items.length){
    await selectDream(data.items.some(i=>i.id===selected)?selected:data.items[0].id);
  }else{
    detailSeq++;
    selected='';
    list.append(el('p',Object.keys(filters).length?'没有符合筛选条件的梦。':'梦册还是空的。','muted'));
    $('dream-detail').replaceChildren(el('h3','等下一场梦'),el('p','安静入睡后，第一篇短梦会出现在这里。也可以切到「试梦」，看看不同世界的故事。','muted'));
  }
}
async function refresh(){await Promise.all([loadOverview(),loadPage(offset)]);}
const paging=['dream-filter','dream-prev','dream-next','dream-refresh'].map($);
const locks=b=>[b,...paging.filter(c=>c!==b)];
App.core.bindFormSubmit('dream-filters',locks($('dream-filter')),async()=>{
  const next={},keyword=$('dream-keyword').value.trim();
  if(keyword)next.keyword=keyword;
  for(const [key,field] of [['rest_kind','kind'],['favorite','pinned'],['polished','polished'],['shared','shared'],['since','since'],['until','until']]){
    const val=$('dream-'+field).value;
    if(val)next[key]=val==='yes'?true:val==='no'?false:val;
  }
  if(next.since&&next.until&&next.since>next.until)throw Error(errors.invalid_date_range);
  filters=next;
  await loadPage(0);
});
$('dream-prev').addEventListener('click',e=>busy(locks(e.currentTarget),()=>loadPage(Math.max(0,offset-limit))));
$('dream-next').addEventListener('click',e=>busy(locks(e.currentTarget),()=>loadPage(offset+limit)));
$('dream-refresh').addEventListener('click',e=>busy(locks(e.currentTarget),refresh));
App.core.bindFormSubmit('dream-sample',[$('dream-try')],async()=>{
  const options={stage:$('dream-stage').value};
  if($('dream-type').value)options.kind=$('dream-type').value;
  for(const key of ['world','style','motif','seed']){
    const value=$('dream-'+key).value;
    if(value)options[key]=key==='seed'?Number(value):value;
  }
  const sample=await api('dreams/preview','POST',options,{signal:App.core.activeRequestSignal()});
  $('dream-result').replaceChildren(...narrative(sample,'试梦 · 未保存'));
  $('dream-result').hidden=false;
});
App.core.onLogout(()=>{
  pageSeq++;detailSeq++;overviewSeq++;
  defaults=revision=null;
  filters={};offset=0;selected='';
  text('dream-window',windowNote);
  for(const target of ['dream-filters','dream-sample','dream-policy'])$(target).reset();
  for(const target of ['dream-list','dream-detail','dream-stats','dream-page','dream-result'])$(target).replaceChildren();
  $('dream-result').hidden=true;
  policyError();
});
App.views.dreams=refresh;
})(App);
