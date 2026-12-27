((App)=>{
const {$,text,el,pill,dateTime,table,button,trackDirty,clearDirty,onLogout,bindFormSubmit,zoneLabel,cfgSourceLabels}=App.core;
const api=(...a)=>App.core.api(...a),apiRaw=(...a)=>App.core.apiRaw(...a),busy=(...a)=>App.core.busy(...a),notice=(...a)=>App.core.notice(...a),confirmDialog=(...a)=>App.core.confirmDialog(...a),promptDialog=(...a)=>App.core.promptDialog(...a),confirmDiscardTabChanges=(...a)=>App.core.confirmDiscardTabChanges(...a);

const biliRunStatusLabels={ok:'完成',done:'完成',completed:'完成',skipped:'跳过',cooldown:'风控冷却',failed:'失败',uncertain:'结果不确定'};
const biliRefreshLabels={ready:'已就绪',fresh:'当前有效（无需续期）',refreshed:'已自动续期',unconfigured:'未配置 refresh_token（建议扫码登录开启自动续期）',no_refresh_token:'未配置 refresh_token（建议扫码登录开启自动续期）',bili_cookie_expired:'Cookie 已过期，请重新扫码'};
const videoStatusLabels={succeeded:'成功',ok:'成功',done:'成功',failed:'失败',uncertain:'结果不确定',working:'处理中'};
const biliFollowStatusLabels={followed:'已关注',active:'已关注',unfollowed:'已取关',uncertain:'状态待核实'};
const biliDraftStatusLabels={pending_approval:['待审批','warn'],approved_publishing:['发布中','vertex'],published:['已发布','ok'],rejected:['已驳回','muted'],failed:['失败','err'],publish_uncertain:['状态待核实','warn']};
const biliDraftSourceLabels={patrol:'自主巡逻',admin:'管理台',owner_chat:'Owner 私聊',command:'指令创建'};
const BILI_UID_RE=/^[1-9][0-9]{0,19}$/;
const BILI_DRAFT_MAX_IMAGES=4,BILI_DRAFT_MAX_IMG_BYTES=5*1024*1024;
const memeErrorLabels={
  invalid_meme_label:'表情标签无效（须为 1～24 个汉字、字母、数字、下划线或短横线）',
  invalid_meme_filename:'表情文件名无效（仅支持 jpg / png / gif / webp）',
  meme_upload_too_large:'单张表情图片超过体积上限',
  meme_image_format:'不支持的图片格式，请上传 jpg / png / gif / webp',
  meme_image_dimensions:'表情图片分辨率不合法或过大',
  invalid_meme_image:'图片文件已损坏或无法解析',
  meme_library_full:'表情包库数量或总容量已达上限',
  meme_label_exists:'同名表情已存在',
  meme_file_unavailable:'表情图片文件暂时不可用',
  meme_not_found:'未找到对应的表情包',
  meme_image_unavailable:'表情预览图暂不可用',
  compressed_meme_upload_forbidden:'表情上传不支持压缩编码，请使用原始图片直传',
  meme_image_required:'请上传有效的图片文件（jpg / png / gif / webp）',
  meme_upload_timeout:'表情图片上传超时，请稍后重试',
  'HTTP 413':'表情图片超过服务器请求体上限（413）'
};
function mapMemeError(err){
  const msg=String(err?.message||'操作失败');
  const code=msg.split('（')[0].trim();
  if(memeErrorLabels[code])return memeErrorLabels[code];
  if(code.startsWith('HTTP 413'))return memeErrorLabels['HTTP 413'];
  return msg;
}

const BILI_QR_MAX_RETRIES=3;
let biliQrTimer=null,biliQrKey='',biliQrPolling=false,biliQrPaused=false,biliQrRetries=0;
function stopBiliQr(msg=''){
  if(biliQrTimer){clearTimeout(biliQrTimer);biliQrTimer=null;}
  biliQrKey='';biliQrPolling=false;biliQrPaused=false;biliQrRetries=0;
  const box=$('bili-qr-box');if(box){box.replaceChildren();box.hidden=true;}
  const cancelBtn=$('bili-qr-cancel');if(cancelBtn)cancelBtn.hidden=true;
  if(msg!==null)text('bili-qr-status',msg);
}
function renderQrSvg(container,modules){
  const n=Array.isArray(modules)?modules.length:0;if(!n)return;
  const ns='http://www.w3.org/2000/svg',quiet=4,total=n+quiet*2,svg=document.createElementNS(ns,'svg');
  svg.setAttribute('viewBox',`0 0 ${total} ${total}`);svg.setAttribute('role','img');svg.setAttribute('aria-label','B 站扫码登录二维码');
  const bg=document.createElementNS(ns,'rect');bg.setAttribute('width',String(total));bg.setAttribute('height',String(total));bg.setAttribute('fill','#ffffff');svg.appendChild(bg);
  let d='';
  for(let r=0;r<n;r++){const row=modules[r];for(let c=0;c<row.length;c++)if(row[c]==='1')d+=`M${c+quiet} ${r+quiet}h1v1h-1z`;}
  const path=document.createElementNS(ns,'path');path.setAttribute('d',d);path.setAttribute('fill','#000000');svg.appendChild(path);
  container.replaceChildren(svg);container.hidden=false;
}
async function pollBiliQr(){
  if(!biliQrKey||!App.core.token||biliQrPolling)return;
  if(document.hidden){biliQrPaused=true;text('bili-qr-status','页面已切至后台，扫码轮询已暂停（切回前台自动继续）…');return;}
  biliQrPaused=false;biliQrPolling=true;
  const key=biliQrKey;
  try{
    const r=await api('bili-account/qr-poll','POST',{qrcode_key:key});
    if(!App.core.token||biliQrKey!==key)return;
    biliQrRetries=0;
    if(r.status==='waiting'){text('bili-qr-status','请使用手机 B 站 App 扫码登录…');biliQrTimer=setTimeout(()=>{biliQrTimer=null;biliQrPolling=false;pollBiliQr();},2500);return;}
    if(r.status==='scanned'){text('bili-qr-status','已扫描，请在手机 B 站上点击「确认登录」…');biliQrTimer=setTimeout(()=>{biliQrTimer=null;biliQrPolling=false;pollBiliQr();},2000);return;}
    if(r.status==='expired'){stopBiliQr('二维码已过期，请重新点击「扫码登录 B 站」。');return;}
    if(r.status==='confirmed'){
      const mask=r.account_mask?('（账号 '+r.account_mask+'）'):'',rtNote=r.has_refresh_token?'，已开启自动续期并解除冷却':'，已解除冷却';
      stopBiliQr('扫码登录成功'+mask+rtNote+'。');notice('B 站扫码登录成功'+mask+rtNote);
      try{await biliAccount();}catch(refreshErr){if(refreshErr?.name!=='AbortError')notice('B 站扫码登录已成功，但刷新账号状态失败：'+(refreshErr?.message||refreshErr),true);}
      return;
    }
    stopBiliQr('扫码状态异常，请重试。');
  }catch(err){
    if(biliQrKey!==key)return;
    if(err?.name==='AbortError'){stopBiliQr('');return;}
    biliQrRetries++;
    if(biliQrRetries<=BILI_QR_MAX_RETRIES){
      const delayMs=Math.min(10000,2000*Math.pow(2,biliQrRetries-1));
      text('bili-qr-status','扫码轮询暂时异常，正在第 '+biliQrRetries+'/'+BILI_QR_MAX_RETRIES+' 次重试：'+(err?.message||err));
      biliQrTimer=setTimeout(()=>{biliQrTimer=null;biliQrPolling=false;pollBiliQr();},delayMs);
      return;
    }
    stopBiliQr('扫码轮询连续失败 '+BILI_QR_MAX_RETRIES+' 次：'+(err?.message||err));
  }finally{if(!biliQrTimer)biliQrPolling=false;}
}
document.addEventListener('visibilitychange',()=>{if(!document.hidden&&biliQrPaused&&biliQrKey&&App.core.token&&!biliQrPolling){biliQrPaused=false;pollBiliQr();}});

const BILI_BOOL_FIELDS=[
  ['bili-enabled','enabled',false],['bili-like','allow_like',false],['bili-favorite','allow_favorite',false],
  ['bili-danmaku','enable_danmaku',true],['bili-sub-replies','enable_sub_replies',true],
  ['bili-search','allow_search',true],['bili-rich-dynamics','enable_rich_dynamics',true],
  ['bili-allow-coin','allow_coin',false],['bili-allow-follow','allow_follow',false],
  ['bili-owner-dm-watch','enable_owner_dm_watch',false],['bili-owner-dm-reply','allow_owner_dm_reply',false],
  ['bili-inbox-digest','enable_inbox_digest',false],['bili-allow-draft','allow_dynamic_draft',false]
];
const BILI_INT_FIELDS=[
  ['bili-limit','daily_action_limit',1,1,2,'每日点赞与收藏上限'],
  ['bili-daily-coin-limit','daily_coin_limit',1,1,2,'每日投币上限'],
  ['bili-coin-multiply','coin_multiply',1,1,2,'单视频投币数'],
  ['bili-min-coin-reserve','min_coin_balance_reserve',10,0,500,'保底硬币余额'],
  ['bili-daily-follow-limit','daily_follow_limit',1,1,1,'每日自主关注上限'],
  ['bili-max-auto-follow','max_auto_follow_total',20,1,50,'自主关注总上限'],
  ['bili-daily-draft-limit','daily_draft_limit',2,1,5,'每日动态草稿上限']
];
function syncBiliPolicyDeps(){
  const uid=$('bili-owner-uid').value.trim(),watch=$('bili-owner-dm-watch').checked,ready=BILI_UID_RE.test(uid)&&watch;
  const replyEl=$('bili-owner-dm-reply');
  replyEl.disabled=!ready;
  if(!ready&&replyEl.checked)replyEl.checked=false;
  text('bili-owner-dm-hint',ready
    ?'已绑定 Owner UID '+uid+'，私信投喂与回复仅对该 UID 生效（绝不触碰陌生人私信）。'
    :'提示：开启「允许在 B 站私信回复 Owner」前，须填写有效数字 Owner B 站 UID 并启用「Owner B 站私信分享投喂看片」。');
}
$('bili-owner-uid').addEventListener('input',syncBiliPolicyDeps);
$('bili-owner-dm-watch').addEventListener('change',syncBiliPolicyDeps);
syncBiliPolicyDeps();
function parseBiliInt(id,fallback,min,max,label){
  const raw=String($(id).value??'').trim(),n=raw===''?fallback:Number(raw);
  if(!Number.isInteger(n)||n<min||n>max)throw Error(label+'须为 '+min+'～'+max+' 的整数');
  return n;
}
// 保存后的重读使同一接口此前的结果失效。巡逻、看片、关注和草稿互不干扰。
const biliReads=new Map();
async function readBili(path){
  const id=Symbol();
  biliReads.set(path,id);
  let result;
  try{result=await api(path);}catch(err){if(biliReads.get(path)===id)throw err;}
  return App.core.token&&biliReads.get(path)===id?result:null;
}
const fillPatrol=App.core.createConfigLoader('bili-policy',['bili-reset'],c=>{
  for(const [id,k,def] of BILI_BOOL_FIELDS)$(id).checked=def?c[k]!==false:Boolean(c[k]);
  for(const [id,k,def] of BILI_INT_FIELDS)$(id).value=String(c[k]??def);
  $('bili-folder').value=c.favorite_folder_id||'';
  $('bili-owner-uid').value=c.owner_bili_uid||'';
  syncBiliPolicyDeps();
});
async function biliAccount(opts={}){
  let d;
  try{d=await readBili('bili-account');}catch(err){
    if(err?.name!=='AbortError'&&App.core.token){
      const msg=err?.message||String(err);
      text('bili-state','B 站账号状态加载失败：'+msg);
      $('bili-runs').replaceChildren(el('p','B 站巡逻记录加载失败：'+msg,'empty-state error'));
    }
    throw err;
  }
  if(!d)return;
  const c=d.config||d.policy,h=d.watch_history_counts||{},rf=d.cookie_refresh||{};
  fillPatrol(c,opts.forceConfig);
  const coinRaw=d.coin_balance,coinVal=(coinRaw===null||coinRaw===undefined||coinRaw==='')?null:Number(coinRaw);
  const coinText=Number.isFinite(coinVal)?(coinVal+' 枚'):'未知';
  const followedCount=Number.isFinite(Number(d.auto_followed_count))?Number(d.auto_followed_count):0;
  const pendingDrafts=Number.isFinite(Number(d.pending_drafts_count))?Number(d.pending_drafts_count):0;
  text('bili-coin-balance','当前硬币余额：'+coinText);
  $('bili-summary-pills').replaceChildren(
    pill('硬币余额：'+coinText,coinVal!==null&&coinVal<(c.min_coin_balance_reserve??10)?'warn':'ok'),
    pill('自主关注：'+followedCount+' / '+(c.max_auto_follow_total??20),'muted'),
    pill('待审批草稿：'+pendingDrafts,pendingDrafts>0?'warn':'muted')
  );
  text('bili-state','账号 '+(d.account_mask||'未验证')+' · 时区 '+zoneLabel(d.timezone)+' · 配置来自 '+(cfgSourceLabels[d.source]||d.source)+' · 今日互动尝试 '+(d.actions_today??0)+' 次'+(d.uncertain_actions?' · 互动回执待核实 '+d.uncertain_actions+' 条':'')+(d.cooldown_until>Date.now()/1000?' · 冷却至 '+dateTime(d.cooldown_until):'')+(d.last_error?' · '+d.last_error:''));
  text('bili-watch-history','学习完成 '+(h.done??0)+' 条 · 处理中 '+(h.processing??0)+' 条 · 读取暂时失败 '+(h.retryable??0)+' 条'+(h.exhausted?'（其中 '+h.exhausted+' 条已达重试上限）':'')+' · 结果待核实 '+(h.uncertain??0)+' 条');
  text('bili-credential-state','凭证来源 '+(cfgSourceLabels[d.credential_source]||d.credential_source)+' · '+Object.entries(d.credentials||{}).map(([k,v])=>k+': '+(v?'已设置（隐藏）':'未设置')).join(' · ')+' · refresh_token: '+(rf.configured?'已设置（隐藏）':'未设置'));
  const rfLabel=biliRefreshLabels[rf.status]||rf.status||'未知';
  text('bili-refresh-state','Cookie 自动续期：'+rfLabel+(rf.last_check_at?' · 上次检查 '+dateTime(rf.last_check_at):'')+(rf.last_refreshed_at?' · 上次续期 '+dateTime(rf.last_refreshed_at):''));
  table('bili-runs',['触发来源','状态','时间','原因'],(d.recent_runs||[]).map(x=>[x.slot.startsWith('life-')?'世界引擎':x.slot.startsWith('manual')?'手动':x.slot,biliRunStatusLabels[x.status]||x.status,dateTime(x.created),x.reason||'—']),'暂无最近巡逻记录。');
  await videoWatch();
  await Promise.allSettled([biliFollows(),biliDrafts()]);
}
for(let n=1;n<=20;n++)$('video-watch-limit').add(new Option(n+' 次',String(n),n===3,n===3));
const fillVideoWatch=App.core.createConfigLoader('video-watch-policy',['video-watch-reset'],c=>{
  $('video-watch-enabled').checked=Boolean(c.enabled);
  $('video-watch-seconds').value=String(c.max_seconds??180);
  $('video-watch-limit').value=String(c.daily_limit??3);
  $('video-watch-prefer-nas').checked=c.prefer_nas_media!==false;
  $('video-watch-long-audio').checked=c.allow_long_audio_keyframes!==false;
  $('video-watch-audio-seconds').value=String(c.max_audio_seconds??1800);
  if($('video-watch-whisper-enabled'))$('video-watch-whisper-enabled').checked=c.colab_whisper_enabled!==false;
  if($('video-watch-whisper-max-seconds'))$('video-watch-whisper-max-seconds').value=String(c.whisper_max_seconds??3600);
  if($('video-watch-whisper-model'))$('video-watch-whisper-model').value=String(c.whisper_model||'large-v3-turbo');
});
async function videoWatch(opts={}){
  const d=await readBili('bili-account/video-watch');if(!d)return;
  const c=d.config;
  fillVideoWatch(c,opts.forceConfig);
  const nasReady=Boolean(d.nas_media_ready);
  const whisperPending=Number.isFinite(Number(d.whisper_pending_count))?Number(d.whisper_pending_count):0;
  const whisperReady=Boolean(d.whisper_ready);
  const badges=[pill(nasReady?'NAS 媒体通道就绪':'NAS 媒体通道未就绪',nasReady?'ok':'muted')];
  if(whisperPending>0)badges.push(pill('Whisper 待转写 '+whisperPending+' 条','warn'));
  else if(whisperReady)badges.push(pill('Colab Whisper 就绪','ok'));
  else if(c.colab_whisper_enabled!==false)badges.push(pill('Colab Whisper 未就绪','muted'));
  $('video-watch-nas-badge').replaceChildren(...badges);
  const remaining=c.daily_limit==='unlimited'?'不限次数':'剩余 '+(d.remaining_today??0)+' 次';
  text('video-watch-state','原片分析 '+(c.enabled?'已开启':'已关闭')+' · NAS 通道'+(nasReady?'就绪':'未就绪')+' · 配置来自 '+(cfgSourceLabels[d.source]||d.source)+' · 今日已尝试 '+(d.attempts_today??0)+' 次 · '+remaining+(whisperPending?' · Whisper 排队 '+whisperPending+' 条':'')+(d.remote_cleanup_pending?' · 远端文件待清理 '+d.remote_cleanup_pending+' 个（自动重试）':''));
  table('video-watch-attempts',['时间','视频','状态','原因'],(d.recent_attempts||[]).map(x=>[dateTime(x.created),x.bvid,videoStatusLabels[x.status]||x.status,d.reasons?.[x.reason]||x.reason||'—']),'暂无最近原片分析尝试记录。');
}
App.core.bindFormActions('video-watch-policy','video-watch-reset',async()=>{
  const seconds=parseBiliInt('video-watch-seconds',180,30,900,'原片最长时长'),audioSeconds=parseBiliInt('video-watch-audio-seconds',1800,60,3600,'纯音轨最长时长'),selected=$('video-watch-limit').value;
  const whisperMaxSeconds=$('video-watch-whisper-max-seconds')?parseBiliInt('video-watch-whisper-max-seconds',3600,900,7200,'Whisper 最长时长'):3600;
  const whisperModel=$('video-watch-whisper-model')?.value||'large-v3-turbo';
  const whisperEnabled=$('video-watch-whisper-enabled')?$('video-watch-whisper-enabled').checked:true;
  const saved=App.core.captureFormSave('video-watch-policy');
  await api('bili-account/video-watch','PUT',{enabled:$('video-watch-enabled').checked,max_seconds:seconds,daily_limit:selected==='unlimited'?'unlimited':Number(selected),prefer_nas_media:$('video-watch-prefer-nas').checked,allow_long_audio_keyframes:$('video-watch-long-audio').checked,max_audio_seconds:audioSeconds,colab_whisper_enabled:whisperEnabled,whisper_max_seconds:whisperMaxSeconds,whisper_model:whisperModel});
  saved();
  notice('看片设置已保存并立即生效');await videoWatch();
},async()=>{
  if(!(await confirmDialog('恢复 .env 中的原片分析设置？',{danger:true,confirmLabel:'恢复默认'})))return;
  const reset=App.core.captureFormReset('video-watch-policy');
  const d=await api('bili-account/video-watch','DELETE');
  reset();
  if(d.config)fillVideoWatch(d.config);
  notice('看片设置已恢复 .env 初始值');await videoWatch();
});
$('bili-refresh').addEventListener('click',e=>busy(e.target,async()=>{
  if(!(await confirmDiscardTabChanges('bili-account','刷新 B 站账号状态')))return;
  await biliAccount();
}));
$('bili-qr-start').addEventListener('click',e=>busy(e.target,async()=>{
  stopBiliQr('正在生成 B 站登录二维码…');
  const r=await api('bili-account/qr-start','POST');
  if(!App.core.token)return;
  biliQrKey=r.qrcode_key||'';renderQrSvg($('bili-qr-box'),r.qr_modules);$('bili-qr-cancel').hidden=false;
  text('bili-qr-status','请打开手机 B 站 App 扫描二维码（'+(r.via_cn_node?'经境内家宽节点':'本机直连')+'，约 3 分钟有效）…');
  biliQrTimer=setTimeout(()=>{biliQrTimer=null;pollBiliQr();},2000);
}));
$('bili-qr-cancel').addEventListener('click',()=>stopBiliQr('已取消扫码。'));
$('bili-refresh-cookie').addEventListener('click',e=>busy(e.target,async()=>{
  notice('正在检查 B 站 Cookie 续期状态…');
  const r=await api('bili-account/refresh','POST');
  if(r.refreshed)notice('B 站 Cookie 续期成功并已生效');
  else if(r.reason==='fresh')notice('当前 B 站 Cookie 仍有效，无需续期');
  else if(r.reason==='no_refresh_token')notice('尚未配置 refresh_token，请先点击「扫码登录 B 站」开启自动续期',true);
  else notice('Cookie 续期结果：'+(r.status||r.reason||'ok'));
  await biliAccount();
}));
App.core.bindFormActions('bili-credentials','bili-clear',async()=>{
  const clearCooldown=$('bili-clear-cooldown').checked;
  const saved=App.core.captureFormSave('bili-credentials',{writeOnly:true});
  await api('bili-account/credentials','POST',{sessdata:$('bili-sessdata').value.trim(),bili_jct:$('bili-jct').value.trim(),buvid3:$('bili-buvid3').value.trim(),buvid4:$('bili-buvid4').value.trim(),refresh_token:$('bili-refresh-token').value.trim(),clear_cooldown:clearCooldown});
  saved();
  notice(clearCooldown?'凭证已加密保存并解除 12 小时冷却':'凭证已加密保存；原有风控冷却继续有效');
  await biliAccount();
},async()=>{
  if(!(await confirmDialog('清除保存的 B 站凭证，停止账号巡逻？',{danger:true,confirmLabel:'清除凭证'})))return;
  const saved=App.core.captureFormSave('bili-credentials',{writeOnly:true});
  await api('bili-account/credentials','POST',{clear:true});saved();notice('已清除保存的 B 站凭证');await biliAccount();
});
App.core.bindFormActions('bili-policy','bili-reset',async()=>{
  const ownerUid=$('bili-owner-uid').value.trim();
  if(ownerUid&&!BILI_UID_RE.test(ownerUid))throw Error('Owner B 站 UID 须为 1～20 位正整数');
  if($('bili-owner-dm-reply').checked&&(!BILI_UID_RE.test(ownerUid)||!$('bili-owner-dm-watch').checked))throw Error('开启 Owner B 站私信回复前须填写 Owner UID 并启用私信投喂');
  const payload={favorite_folder_id:$('bili-folder').value.trim(),owner_bili_uid:ownerUid};
  for(const [id,k] of BILI_BOOL_FIELDS)payload[k]=$(id).checked;
  for(const [id,k,def,min,max,lbl] of BILI_INT_FIELDS)payload[k]=parseBiliInt(id,def,min,max,lbl);
  const saved=App.core.captureFormSave('bili-policy');
  await api('bili-account','PUT',payload);
  saved();
  notice('小号巡逻与全套策略已保存');
  await biliAccount();
},async()=>{
  if(!(await confirmDialog('恢复 B 站小号巡逻的 .env 初始设置？',{danger:true,confirmLabel:'恢复 .env 设置'})))return;
  const reset=App.core.captureFormReset('bili-policy',{sync:syncBiliPolicyDeps});
  const d=await api('bili-account','DELETE');
  reset();
  if(d.config||d.policy)fillPatrol(d.config||d.policy);
  notice('小号巡逻设置已恢复 .env 初始值');await biliAccount();
});
$('bili-check-inbox').addEventListener('click',e=>busy(e.target,async()=>{
  text('bili-inbox-result','正在检查 B 站私信投喂与消息中心…');
  const r=await api('bili-account/check-inbox','POST',undefined,{timeout:90000});
  if(!App.core.token)return;
  const c=r.inbox_counts||{},msg='投喂视频 '+(r.owner_dm_videos??0)+' 条 · 回复 '+(c.reply??0)+' / @ '+(c.at??0)+' / 赞 '+(c.like??0)+(r.summary?' · '+r.summary:'');
  text('bili-inbox-result',msg);notice('B 站消息检查完成：'+msg);
}));
for(const [id,action] of [['bili-test','test'],['bili-run','run']]){
  $(id).addEventListener('click',e=>busy(e.target,async()=>{notice('正在执行，低频请求可能需要一些时间…');const r=await api('bili-account/'+action,'POST',undefined,{timeout:180000});notice('小号巡逻：'+r.status+(r.reason?' · '+r.reason:''));await biliAccount();}));
}
async function biliFollows(){
  let d;
  try{d=await readBili('bili-account/follows');}catch(err){
    if(err?.name!=='AbortError'&&App.core.token)$('bili-follows-table').replaceChildren(el('p','自主关注列表加载失败：'+(err?.message||err),'empty-state error'));
    throw err;
  }
  if(!d)return;
  const items=Array.isArray(d?.items)?d.items:[],total=Number.isFinite(Number(d?.total))?Number(d.total):items.length,maxTotal=Number.isFinite(Number(d?.max_total))?Number(d.max_total):20;
  text('bili-follows-summary','已关注：'+total+' / '+maxTotal);
  table('bili-follows-table',['UP 主','MID','理由','来源 BV','时间','状态','操作'],items.map(x=>{
    const st=x.status||'followed',label=x.uname||x.mid||'—';
    const act=st==='unfollowed'?el('span','已取关','muted'):button('取消关注',async()=>{
      if(!(await confirmDialog('确认取消关注 UP 主「'+label+'」（MID: '+x.mid+'）？',{danger:true,confirmLabel:'取消关注'})))return;
      await api('bili-account/follows/'+encodeURIComponent(x.mid),'DELETE');notice('已取消关注：'+label);await biliFollows();
    },'danger');
    return [x.uname||'—',x.mid||'—',x.reason||'—',x.source_bvid||'—',dateTime(x.followed_at),pill(biliFollowStatusLabels[st]||st,st==='unfollowed'?'muted':(st==='uncertain'?'warn':'ok')),act];
  }),'暂无自主关注的 UP 主记录。');
}
$('bili-follows-refresh').addEventListener('click',e=>busy(e.target,biliFollows));

let draftGeneration=0,draftCacheItems=[],draftPickedFiles=[];
const draftBlobUrls=[];
function clearDraftPreviews(){draftGeneration++;while(draftBlobUrls.length)URL.revokeObjectURL(draftBlobUrls.pop());}
function biliDraftImageRequest(id,idx){return apiRaw('/admin/api/bili-account/drafts/'+encodeURIComponent(id)+'/image/'+idx);}
async function loadDraftThumb(id,idx,img,wrap,gen){
  try{
    const resp=await App.actions.biliDraftImageRequest(id,idx),blob=await resp.blob();
    if(!App.core.token||gen!==draftGeneration)return;
    const url=URL.createObjectURL(blob);
    if(!App.core.token||gen!==draftGeneration){URL.revokeObjectURL(url);return;}
    draftBlobUrls.push(url);img.src=url;
  }catch(err){if(err?.name!=='AbortError'&&App.core.token&&gen===draftGeneration)wrap.append(el('small','配图 #'+(idx+1)+' 加载失败'));}
}
function renderBiliDrafts(){
  clearDraftPreviews();
  const gen=draftGeneration,host=$('bili-drafts-list'),filter=$('bili-draft-filter').value||'all';
  host.replaceChildren();
  const list=filter==='all'?draftCacheItems:draftCacheItems.filter(x=>x.status===filter);
  if(!list.length){host.append(el('p',filter==='all'?'暂无 B 站动态草稿。':'当前筛选条件下没有动态草稿。','empty-state'));return;}
  for(const draft of list){
    const [stLabel,stTone]=biliDraftStatusLabels[draft.status]||[draft.status||'未知','muted'];
    const card=el('article',undefined,'bili-draft-card');card.dataset.draftId=draft.id;
    const meta=[biliDraftSourceLabels[draft.source]||draft.source||'未知来源','创建 '+dateTime(draft.created_at),draft.published_at&&('发布 '+dateTime(draft.published_at)),draft.dyn_id_str&&('动态 ID '+draft.dyn_id_str),draft.topic_hint&&('提示：'+draft.topic_hint),draft.source_ref&&('来源：'+draft.source_ref),draft.error_code&&('错误：'+draft.error_code)].filter(Boolean);
    card.append(el('div',[pill(stLabel,stTone),el('span',meta.join(' · '),'bili-draft-meta')],'bili-draft-head'));
    const isPending=draft.status==='pending_approval';
    let editor=null;
    if(isPending){editor=el('textarea',undefined,'bili-draft-editor');editor.maxLength=500;editor.value=draft.text||'';editor.setAttribute('aria-label','编辑动态草稿正文');card.append(editor);}
    else card.append(el('p',draft.text||'','bili-draft-text'));
    const imgCount=Number(draft.image_count)||0;
    if(imgCount>0){
      const thumbs=el('div',undefined,'bili-draft-thumbs');
      for(let i=0;i<imgCount;i++){const img=el('img');img.alt='草稿配图 '+(i+1);img.decoding='async';thumbs.append(img);loadDraftThumb(draft.id,i,img,thumbs,gen);}
      card.append(thumbs);
    }
    const actions=el('div',undefined,'bili-draft-actions'),ep='bili-account/drafts/'+encodeURIComponent(draft.id);
    if(isPending){
      actions.append(
        button('保存修改',async()=>{
          const nextText=editor.value.trim();if(!nextText)throw Error('动态正文不能为空');
          await api(ep,'PUT',{text:nextText});notice('动态草稿修改已保存');await biliDrafts();
        },'secondary'),
        button('批准并发布',async()=>{
          const nextText=editor.value.trim();if(!nextText)throw Error('动态正文不能为空');
          if(!(await confirmDialog('确认批准并立即发布这条 B 站动态？发布后将公开显示在 B 站动态页。',{title:'批准并发布 B 站动态',danger:true,confirmLabel:'批准并发布'})))return;
          if(nextText!==String(draft.text||''))await api(ep,'PUT',{text:nextText});
          const r=await api(ep+'/approve','POST',undefined,{timeout:180000}),st=r?.draft?.status;
          notice(st==='published'?'动态已批准并发布成功':('审批处理完成：'+(biliDraftStatusLabels[st]?.[0]||st||'已更新')),st==='failed'||st==='publish_uncertain');
          await biliDrafts();
        },'primary'),
        button('驳回',async()=>{
          const reason=await promptDialog('驳回动态草稿',{message:'可选填写驳回原因：',placeholder:'留空将直接驳回',confirmLabel:'确认驳回'});
          if(reason===null)return;
          const clean=String(reason).trim();
          await api(ep+'/reject','POST',clean?{reason:clean}:{});notice('动态草稿已驳回');await biliDrafts();
        },'secondary')
      );
    }
    if(draft.status!=='approved_publishing'){
      actions.append(button('删除',async()=>{
        if(!(await confirmDialog('确认永久删除这条动态草稿？',{danger:true,confirmLabel:'删除草稿'})))return;
        await api(ep,'DELETE');notice('动态草稿已删除');await biliDrafts();
      },'danger'));
    }
    card.append(actions);host.append(card);
  }
}
async function biliDrafts(){
  let d;
  try{d=await readBili('bili-account/drafts');}catch(err){
    if(err?.name!=='AbortError'&&App.core.token){clearDraftPreviews();$('bili-drafts-list').replaceChildren(el('p','动态草稿队列加载失败：'+(err?.message||err),'empty-state error'));}
    throw err;
  }
  if(!d)return;
  draftCacheItems=Array.isArray(d?.items)?d.items:[];
  const pending=Number.isFinite(Number(d?.pending_count))?Number(d.pending_count):draftCacheItems.filter(x=>x.status==='pending_approval').length;
  text('bili-drafts-summary','待审批：'+pending);
  renderBiliDrafts();
}
$('bili-drafts-refresh').addEventListener('click',e=>busy(e.target,biliDrafts));
$('bili-draft-filter').addEventListener('change',renderBiliDrafts);
async function fileToBase64(file){
  if(typeof file.arrayBuffer==='function'){
    const bytes=new Uint8Array(await file.arrayBuffer());let bin='';
    for(let i=0;i<bytes.length;i+=8192)bin+=String.fromCharCode(...bytes.subarray(i,i+8192));
    return btoa(bin);
  }
  return new Promise((resolve,reject)=>{
    const reader=new FileReader();
    reader.addEventListener('load',()=>{const raw=String(reader.result||''),i=raw.indexOf(',');resolve(i>=0?raw.slice(i+1):raw);});
    reader.addEventListener('error',()=>reject(Error('读取图片文件失败')));
    reader.readAsDataURL(file);
  });
}
let composerRevision=0;
$('bili-draft-compose').addEventListener('input',()=>{composerRevision++;});
function renderDraftPicked(){
  composerRevision++;
  const box=$('bili-draft-picked');box.replaceChildren();
  draftPickedFiles.forEach((f,idx)=>{box.append(el('span',[el('span',(f.name||'图片')+' · '+Math.max(1,Math.ceil((f.size||0)/1024))+' KiB'),button('移除',()=>{draftPickedFiles.splice(idx,1);renderDraftPicked();},'secondary')],'bili-draft-picked-item'));});
  App.core.syncFormDirty('bili-draft-compose',draftPickedFiles.length>0);
}
function resetDraftComposer(){
  composerRevision++;
  $('bili-draft-text').value='';$('bili-draft-topic').value='';$('bili-draft-images').value='';
  draftPickedFiles=[];
  $('bili-draft-picked').replaceChildren();
}
$('bili-draft-images').addEventListener('change',e=>{
  let skipped=0;
  for(const f of e.target.files||[]){
    if(draftPickedFiles.length>=BILI_DRAFT_MAX_IMAGES||(!/^image\/(?:jpeg|png|webp)$/i.test(f.type||'')&&!/\.(?:jpe?g|png|webp)$/i.test(f.name||''))||(f.size||0)>BILI_DRAFT_MAX_IMG_BYTES){skipped++;continue;}
    draftPickedFiles.push(f);
  }
  e.target.value='';renderDraftPicked();
  if(skipped)notice('已跳过 '+skipped+' 张超限或不支持格式的图片（最多 4 张 jpg/png/webp，单张 ≤ 5 MiB）',true);
});
$('bili-draft-clear').addEventListener('click',()=>{resetDraftComposer();clearDirty('bili-draft-compose');});
bindFormSubmit('bili-draft-compose',async()=>{
  const revision=composerRevision;
  const bodyText=$('bili-draft-text').value.trim();
  if(!bodyText)throw Error('请输入动态正文');
  if(bodyText.length>500)throw Error('动态正文不能超过 500 字');
  const topic=$('bili-draft-topic').value.trim(),images=[];
  for(const f of draftPickedFiles.slice(0,BILI_DRAFT_MAX_IMAGES)){
    const mime=/^image\/(?:jpeg|png|webp)$/i.test(f.type||'')?f.type.toLowerCase():'image/jpeg';
    images.push({data_b64:await fileToBase64(f),mime_type:mime});
    // 读图期间可能已放弃草稿、退出或开始编辑另一份，不能再提交旧内容。
    if(composerRevision!==revision){
      if(App.core.isFormDirty('bili-draft-compose'))notice('读取图片期间草稿已修改，本次未提交，请重新创建。',true);
      return;
    }
  }
  const payload={text:bodyText,...(topic?{topic_hint:topic}:{}),...(images.length?{images}:{})};
  await api('bili-account/drafts','POST',payload,{timeout:60000});
  if(composerRevision===revision){
    resetDraftComposer();clearDirty('bili-draft-compose');
  }
  notice(App.core.isFormDirty('bili-draft-compose')?'上一份动态草稿已进入待审批队列，当前修改尚未提交。':'动态草稿已创建并进入待审批队列');
  await biliDrafts();
});

let memeGeneration=0;
const memeBlobCache=new Map();
let memeObserver=null;
let memeFetchQueue=[];
let memeActiveFetches=0;
const MEME_CONCURRENCY=4;
const DEFAULT_MEME_LIMITS={maxMemes:100,maxLibraryBytes:50*1024*1024,maxUploadBytes:5*1024*1024};
let memeLimits={...DEFAULT_MEME_LIMITS};
let memeCurrentCount=0;
let memeCurrentBytes=0;

function resetMemeLoader(){
  memeGeneration++;
  if(memeObserver){memeObserver.disconnect();memeObserver=null;}
  memeFetchQueue=[];
}
function clearMemePreviews(revokeAll=false){
  resetMemeLoader();
  if(revokeAll){
    for(const url of memeBlobCache.values())URL.revokeObjectURL(url);
    memeBlobCache.clear();
  }
  $('meme-list').replaceChildren();
  text('meme-state','');
}
function memeRequest(path,method='GET',body){
  return apiRaw('/admin/api/memes'+path,method,body,{
    mapError:detail=>mapMemeError({message:detail})
  });
}
function pumpMemeQueue(){
  while(memeActiveFetches<MEME_CONCURRENCY&&memeFetchQueue.length&&App.core.token){
    const task=memeFetchQueue.shift();
    if(task.generation!==memeGeneration)continue;
    if(memeBlobCache.has(task.id)){
      task.img.src=memeBlobCache.get(task.id);
      continue;
    }
    memeActiveFetches++;
    (async()=>{
      try{
        const response=await App.actions.memeRequest('/'+encodeURIComponent(task.id)+'/image');
        const blob=await response.blob();
        if(!App.core.token){return;}
        let url=memeBlobCache.get(task.id);
        if(!url){
          url=URL.createObjectURL(blob);
          memeBlobCache.set(task.id,url);
        }
        if(task.generation===memeGeneration)task.img.src=url;
      }catch(err){
        if(err?.name!=='AbortError'&&App.core.token&&task.generation===memeGeneration){
          task.card.append(el('small','预览暂不可用'));
        }
      }finally{
        memeActiveFetches--;
        pumpMemeQueue();
      }
    })();
  }
}
async function memes(){
  resetMemeLoader();
  const generation=memeGeneration;
  let d;
  try{
    d=await api('memes');
  }catch(err){
    if(err?.name!=='AbortError'&&App.core.token&&generation===memeGeneration){
      const msg=mapMemeError(err);
      text('meme-state','表情包列表加载失败：'+msg);
      $('meme-list').replaceChildren(el('p','表情包列表加载失败：'+msg,'empty-state error'));
    }
    throw err;
  }
  if(!App.core.token||generation!==memeGeneration)return;
  const items=Array.isArray(d.items)?d.items:[];
  if(Number.isFinite(Number(d.max_memes))&&Number(d.max_memes)>0)memeLimits.maxMemes=Number(d.max_memes);
  const rawLibMax=d.max_library_bytes??d.max_bytes;
  if(Number.isFinite(Number(rawLibMax))&&Number(rawLibMax)>0)memeLimits.maxLibraryBytes=Number(rawLibMax);
  if(Number.isFinite(Number(d.max_upload_bytes))&&Number(d.max_upload_bytes)>0)memeLimits.maxUploadBytes=Number(d.max_upload_bytes);
  memeCurrentCount=items.length;
  memeCurrentBytes=items.reduce((n,item)=>n+(Number(item.byte_size)||0),0);
  const validIds=new Set(items.map(item=>item.id));
  for(const [id,url] of memeBlobCache){
    if(!validIds.has(id)){URL.revokeObjectURL(url);memeBlobCache.delete(id);}
  }
  text('meme-prompt-count','当前已加载到 Prompt 的有效表情数量：'+(d.loaded_prompt_count??0));
  text('meme-state',items.length+' / '+memeLimits.maxMemes+' 张 · '+(memeCurrentBytes/1048576).toFixed(2)+' / '+(memeLimits.maxLibraryBytes/1048576).toFixed(0)+' MiB');
  const listEl=$('meme-list');
  listEl.replaceChildren();
  if(!items.length){listEl.append(el('p','还没有表情包。上传一张即可加入可选标签。','empty-state'));return;}
  const lazyTargets=new WeakMap();
  if('IntersectionObserver' in window){
    memeObserver=new IntersectionObserver(entries=>{
      for(const entry of entries){
        if(!entry.isIntersecting)continue;
        memeObserver.unobserve(entry.target);
        const task=lazyTargets.get(entry.target);
        if(task&&task.generation===memeGeneration){
          memeFetchQueue.push(task);
          pumpMemeQueue();
        }
      }
    },{rootMargin:'200px 0px'});
  }
  for(const item of items){
    const card=el('article',undefined,'meme-item'),img=el('img');
    img.alt=item.label;
    img.decoding='async';
    card.append(
      img,
      el('h3',item.label),
      el('small',item.width+' × '+item.height+' · '+Math.ceil(item.byte_size/1024)+' KiB'),
      button('删除',async()=>{
        if(!(await confirmDialog('确认删除表情「'+item.label+'」？白名单将立即更新。',{danger:true,confirmLabel:'删除表情'})))return;
        try{
          await api('memes/'+encodeURIComponent(item.id),'DELETE');
        }catch(err){
          if(err?.name==='AbortError')throw err;
          throw Error(mapMemeError(err));
        }
        const oldUrl=memeBlobCache.get(item.id);
        if(oldUrl){URL.revokeObjectURL(oldUrl);memeBlobCache.delete(item.id);}
        notice('表情已移除，白名单立即更新');
        await memes();
      },'danger')
    );
    listEl.append(card);
    if(memeBlobCache.has(item.id)){
      img.src=memeBlobCache.get(item.id);
    }else{
      const task={id:item.id,img,card,generation};
      if(memeObserver){
        lazyTargets.set(card,task);
        memeObserver.observe(card);
      }else{
        memeFetchQueue.push(task);
      }
    }
  }
  if(!memeObserver)pumpMemeQueue();
}
$('meme-refresh').addEventListener('click',e=>busy(e.target,memes));
const memeQueue=[],memeLabelOk=s=>/^[A-Za-z0-9_\-\u3400-\u4dbf\u4e00-\u9fff]{1,24}$/.test(s);
function clearMemeQueue(){
  for(const item of memeQueue)if(item.url)URL.revokeObjectURL(item.url);
  memeQueue.length=0;
  $('meme-pending').replaceChildren();
}
function renderMemeQueue(){
  const box=$('meme-pending');
  box.replaceChildren();
  memeQueue.forEach((item,idx)=>{
    const row=el('div',undefined,'meme-q-item');
    const img=el('img');
    img.alt=item.file.name;
    img.src=item.url;
    const input=el('input');
    input.maxLength=24;
    input.placeholder='标签（1～24字，如 疑惑）';
    input.value=item.label;
    input.addEventListener('input',()=>{item.label=input.value.trim();});
    const info=el('small',Math.ceil(item.file.size/1024)+' KiB · '+item.file.name);
    const del=button('移除',()=>{
      if(item.url)URL.revokeObjectURL(item.url);
      memeQueue.splice(idx,1);
      renderMemeQueue();
    },'danger');
    row.append(img,input,info,del);
    box.append(row);
  });
}
function queueMemeFiles(files){
  const batch=$('meme-batch-label').value.trim();
  const maxSingle=memeLimits.maxUploadBytes;
  let added=0,skipped=0;
  for(const file of files||[]){
    if(!/\.(?:jpe?g|png|gif|webp)$/i.test(file.name)||file.size>maxSingle){
      skipped++;
      continue;
    }
    const stem=file.name.replace(/\.[^.]+$/,'');
    const ext=(file.name.match(/\.(jpe?g|png|gif|webp)$/i)||['','jpg'])[1].toLowerCase();
    const label=memeLabelOk(batch)?batch:(memeLabelOk(stem)?stem:'');
    memeQueue.push({file,label,ext,url:URL.createObjectURL(file)});
    added++;
  }
  renderMemeQueue();
  if(skipped){
    notice('已跳过 '+skipped+' 张不支持格式或超过 '+(maxSingle/1048576).toFixed(0)+' MiB 的图片',true);
  }else if(added){
    notice('已加入待传列表：'+added+' 张，确认标签后点击批量上传');
  }
}
$('meme-file').addEventListener('change',e=>{queueMemeFiles(e.target.files);e.target.value='';});
$('meme-dropzone').addEventListener('click',()=>$('meme-file').click());
$('meme-dropzone').addEventListener('keydown',e=>{if(e.key==='Enter'||e.key===' '){e.preventDefault();$('meme-file').click();}});
$('meme-dropzone').addEventListener('dragover',e=>{e.preventDefault();$('meme-dropzone').classList.add('drag');});
$('meme-dropzone').addEventListener('dragleave',()=>$('meme-dropzone').classList.remove('drag'));
$('meme-dropzone').addEventListener('drop',e=>{e.preventDefault();$('meme-dropzone').classList.remove('drag');queueMemeFiles(e.dataTransfer?.files);});
$('meme-apply-batch').addEventListener('click',()=>{const batch=$('meme-batch-label').value.trim();if(!memeLabelOk(batch)){notice('标签须为 1～24 个汉字、字母、数字、下划线或短横线',true);return;}memeQueue.forEach(item=>{item.label=batch;});renderMemeQueue();notice('已统一填充标签：'+batch);});
$('meme-clear-queue').addEventListener('click',clearMemeQueue);
bindFormSubmit('meme-upload',async()=>{
  if(!memeQueue.length&&$('meme-file').files.length)queueMemeFiles($('meme-file').files);
  if(!memeQueue.length)throw Error('请先选择或拖入图片');
  const bad=memeQueue.find(item=>!memeLabelOk(item.label));
  if(bad)throw Error('请为「'+bad.file.name+'」填写 1～24 字有效标签（汉字/字母/数字/_/-）');
  if(memeQueue.length>memeLimits.maxMemes||memeCurrentCount+memeQueue.length>memeLimits.maxMemes){
    throw Error('待上传数量超出表情库上限（最多 '+memeLimits.maxMemes+' 张，当前已有 '+memeCurrentCount+' 张，待传 '+memeQueue.length+' 张）');
  }
  const queueBytes=memeQueue.reduce((sum,item)=>sum+(Number(item.file?.size)||0),0);
  if(queueBytes>memeLimits.maxLibraryBytes||memeCurrentBytes+queueBytes>memeLimits.maxLibraryBytes){
    throw Error('待上传总大小超出表情库上限（上限 '+(memeLimits.maxLibraryBytes/1048576).toFixed(0)+' MiB，当前 '+(memeCurrentBytes/1048576).toFixed(2)+' MiB，待传 '+(queueBytes/1048576).toFixed(2)+' MiB）');
  }
  let ok=0,failed=0,anim=0;
  const failReasons=[];
  const failedItems=[];
  try{
    while(memeQueue.length){
      const item=memeQueue.shift();
      try{
        const r=await App.actions.memeRequest('/upload/'+encodeURIComponent(item.label+'.'+item.ext),'POST',item.file);
        const d=await r.json();
        if(!App.core.token){
          if(item.url)URL.revokeObjectURL(item.url);
          return;
        }
        if(item.url)URL.revokeObjectURL(item.url);
        ok++;
        if(d?.first_frame_only)anim++;
      }catch(err){
        if(err?.name==='AbortError'){
          failedItems.push(item,...memeQueue.splice(0));
          throw err;
        }
        failed++;
        failedItems.push(item);
        if(failReasons.length<3)failReasons.push(item.file.name+'：'+mapMemeError(err));
      }
      renderMemeQueue();
    }
  }finally{
    if(failedItems.length){
      memeQueue.unshift(...failedItems);
      renderMemeQueue();
    }
    if(App.core.token){
      try{await memes();}catch(refreshErr){
        if(refreshErr?.name!=='AbortError')notice('表情包列表刷新失败：'+mapMemeError(refreshErr),true);
      }
    }
  }
  const animNote=anim?('（其中 '+anim+' 张动画保留第一帧）'):'';
  if(failed>0){
    notice('批量上传完成：成功 '+ok+' / 失败 '+failed+animNote+(failReasons.length?' · '+failReasons.join('；'):''),true);
  }else{
    notice('批量上传完成：成功 '+ok+' / 失败 0，白名单立即更新'+animNote);
  }
});

trackDirty('bili-credentials','B 站小号凭证');
trackDirty('bili-policy','小号巡逻设置');
App.core.registerDiscardHandler('bili-policy',syncBiliPolicyDeps);
trackDirty('video-watch-policy','原片分析设置');
trackDirty('bili-draft-compose','新建动态草稿');
App.core.registerDiscardHandler('bili-draft-compose',resetDraftComposer);

onLogout(()=>{
  biliReads.clear();
  stopBiliQr('');
  clearDraftPreviews();
  draftCacheItems=[];
  resetDraftComposer();
  clearMemePreviews(true);
  clearMemeQueue();
  memeLimits={...DEFAULT_MEME_LIMITS};
  memeCurrentCount=0;
  memeCurrentBytes=0;
  text('meme-prompt-count','当前已加载到 Prompt 的有效表情数量：0');
  text('bili-coin-balance','当前硬币余额：未知');
  text('bili-follows-summary','已关注：0');
  text('bili-drafts-summary','待审批：0');
  for(const id of ['bili-state','bili-watch-history','bili-credential-state','bili-refresh-state','video-watch-state','bili-inbox-result'])text(id,'');
  for(const id of ['bili-summary-pills','video-watch-nas-badge','bili-runs','video-watch-attempts','bili-follows-table','bili-drafts-list','bili-draft-picked'])$(id).replaceChildren();
  syncBiliPolicyDeps();
});

Object.assign(App.views,{biliAccount,videoWatch,biliFollows,biliDrafts,renderBiliDrafts,biliDraftStatusLabels,memes,memeErrorLabels,pollBiliQr});
Object.assign(App.actions,{memeRequest,mapMemeError,clearMemePreviews,clearMemeQueue,queueMemeFiles,renderMemeQueue,stopBiliQr,syncBiliPolicyDeps,clearDraftPreviews,biliDraftImageRequest,fileToBase64});
})(App);
