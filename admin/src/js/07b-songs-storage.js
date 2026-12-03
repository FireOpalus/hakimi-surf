((App)=>{
const {$,text,el,pill,pillRow,selectOption,dateTime,table,button,dirtyRegistry,clearDirty,cfgSourceLabels}=App.core;
const api=(...a)=>App.core.api(...a),apiRaw=(...a)=>App.core.apiRaw(...a),notice=(...a)=>App.core.notice(...a),promptDialog=(...a)=>App.core.promptDialog(...a);

const defaultRvcParams={model_name:'hakimi',volume_envelope:0.25,skip_dereverb:false,index_rate:0.15,protect:0.42,backing_gain_db:-14,skip_backing:true};
const SONG_BLOB_CACHE_MAX=12,SONG_PAGE_SIZE=50;
const defaultSongLimits={maxUploadBytes:100*1024*1024,maxDurationSeconds:58,maxSongs:300,maxLibraryBytes:500*1024*1024,availableEngines:['dual','yingmusic_svc','seed_vc','rvc']};
const songsState={
  generation:0,storageGen:0,selectedFile:null,pendingLearn:null,pendingRefVoice:null,
  lastStorage:null,lastItems:[],pageLimit:SONG_PAGE_SIZE,activeAudio:null,activeUploads:new Set(),
  defaultEngine:'dual',...defaultSongLimits,rvcParamsTouched:false,
  currentRvcDefaults:{...defaultRvcParams},blobCache:new Map()
};

const songEngineLabels={dual:'双引擎猫猫亲挑（YingMusic-SVC + Seed-VC）',yingmusic_svc:'YingMusic-SVC',seed_vc:'Seed-VC',rvc:'经典 RVC',local:'本地上传'};
const songEngineShortLabels={dual:'双引擎亲挑',yingmusic_svc:'YingMusic-SVC',seed_vc:'Seed-VC',rvc:'RVC',local:'本地上传'};
const songEnginePillVariant={yingmusic_svc:'vertex',seed_vc:'ok',rvc:'free',dual:'paid',local:'muted'};
const songAuditionStatusLabels={picked:'猫猫原声亲听自选',fallback_single:'单候选自动入库',fallback_error:'亲听降级保底入库',manual:'手动指定版本',none:''};
const songPitchHints={
  dual:'双引擎模式：YingMusic-SVC 固定 0 半音防与伴奏走调；Seed-VC 按上方 Pitch 移调（默认 0），双版均存档保留并由猫猫原声亲听自选。',
  yingmusic_svc:'YingMusic-SVC 严格锁定 0 半音防与伴奏走调（此模式下忽略非 0 Pitch 移调）。',
  seed_vc:'Seed-VC 按上方 Pitch 移调（-24～24，默认 0），已关闭自动移调防走调。',
  rvc:'经典 RVC 模式：按上方 Pitch 移调（-24～24，默认 0），需 Drive models/ 下存在对应 .pth 与 .index 权重。'
};

const songErrorLabels={
  invalid_song_title:'歌名格式无效（支持 1～60 字多语种文字、数字与常见标点，不可含 / \\ < > " 等特殊符号）',
  invalid_song_meta:'原唱或标签元数据格式无效',
  invalid_song_pitch:'升降调 Pitch 须为 -24～24 之间的整数',
  invalid_song_engine:'翻唱引擎参数无效（仅支持 dual / yingmusic_svc / seed_vc / rvc）',
  invalid_song_take:'候选版本标识无效',
  invalid_ref_voice:'参考干声文件名或格式无效（支持 wav/flac/mp3/m4a/ogg/opus）',
  song_take_not_found:'未找到该曲目的指定候选版本',
  ref_voice_not_found:'Drive models/ 目录中未找到可用参考干声（未提交 Colab 作业），请先上传参考干声',
  model_not_found:'Drive models/ 目录中未找到指定的 RVC 音色权重（未提交 Colab 作业）',
  song_take_unavailable:'该候选版本暂不可用或尚未生成可播放音频',
  song_ref_voice_too_large:'上传参考干声超过 20 MiB 上限',
  svc_all_engines_failed:'双引擎 SVC 推理均失败，请前往「Colab 云端算力」查看作业详情',
  invalid_drive_file_id:'Drive 原曲文件 ID 格式无效',
  song_source_required:'请选择 Drive inbox 原曲文件，或勾选「未指定文件时自动检索官方原版」',
  invalid_song_audio:'音频文件无效或不受支持',
  song_title_exists:'歌名已存在，请更换歌名或先删除旧曲目',
  song_already_exists:'相同音频切片已在歌单中',
  song_library_full:'歌单曲目数或总容量已达上限',
  song_drive_not_configured:'Google Drive Hakimi_Songs/ 云盘尚未配置（请检查凭据或目录设置）',
  song_drive_unavailable:'Google Drive 云盘暂时不可达，请稍后重试',
  song_drive_invalid_file:'Drive 原曲文件无效或不在 Hakimi_Songs/ 目录内',
  song_drive_not_found:'Drive Hakimi_Songs/inbox/ 中未找到指定的原曲文件（未提交 Colab 作业）',
  song_drive_invalid_folder_id:'Drive 歌曲根目录 ID 格式无效（禁止填写 root）',
  song_inbox_upload_too_large:'上传原曲超过 100 MiB 上限',
  song_inbox_upload_timeout:'原曲上传超时，请稍后重试',
  compressed_song_upload_forbidden:'原曲上传不支持压缩编码，请使用原始音频直传',
  drive_context_required:'缺少 Drive 短期授权上下文，请先检查歌单云盘配置',
  source_not_found:'独立找歌未检索到干净官方原曲（未提交 Colab 作业），可手动上传音频到收件箱或私聊发送原曲',
  song_finder_remote_unavailable:'独立音源检索插件（song_finder）当前离线或不可用（未提交 Colab 作业），请检查插件状态或手动上传原曲到收件箱',
  all_providers_in_cooldown:'独立找歌源触发风控正在冷却中（未提交 Colab 作业），请稍后重试或手动上传原曲到收件箱',
  invalid_query:'检索关键词、策略或候选标识无效，请检查后重试',
  duration_out_of_range:'候选音频时长超出允许范围（60～600 秒）',
  ssrf_blocked:'上游资源地址未通过安全域名白名单校验',
  transcode_failed:'原曲转码封装失败，请尝试其他候选或手动上传',
  download_too_large:'检索到的原曲超过体积上限（未提交 Colab 作业），请手动压缩后上传到收件箱',
  colab_unconfigured:'Colab 云端算力 Worker 尚未配置，请先在「Colab 云端算力」检查配置',
  colab_disabled:'Colab 云端算力调度当前已关闭，请先开启后再试',
  colab_worker_unavailable:'Colab Worker 当前离线或不可达，请稍后重试',
  colab_worker_timeout:'Colab GPU Worker 响应超时，请稍后重试',
  colab_gpu_not_allowed:'翻唱作业（SVC/RVC）暂不支持该 GPU 型号（已排除不兼容卡型）',
  colab_daily_job_limit:'今日 Colab 作业次数已达上限',
  colab_daily_cu_budget:'今日 Colab CU 预算已耗尽',
  colab_job_limit_reached:'Colab 排队/并发作业已达上限',
  colab_daily_limit_reached:'今日 Colab 作业次数或 CU 预算已达上限',
  colab_inbox_upload_too_large:'上传原曲超过 100 MiB 上限',
  colab_drive_invalid_file:'原曲文件名无效或不在 Hakimi_Songs/ 目录内',
  colab_drive_not_configured:'Google Drive Hakimi_Songs/ 目录尚未初始化或未配置',
  song_upload_too_large:'上传音频超过体积上限',
  song_upload_timeout:'音频上传超时，请检查网络后重试',
  song_ref_voice_upload_timeout:'参考干声上传超时，请稍后重试',
  invalid_song_clip:'音频裁剪起始秒数或时长参数无效',
  invalid_content_length:'上传请求体长度（Content-Length）无效',
  song_drive_file_too_large:'Drive 云盘原曲文件超过体积上限',
  song_drive_file_outside_scope:'目标文件不在 Hakimi_Songs/ 允许目录范围内',
  song_audio_unavailable:'曲目音频暂时不可用（本地与 Drive 均未能读取）',
  song_not_found:'未找到对应的翻唱曲目',
  song_audio_required:'请先选择有效的音频文件',
  'HTTP 413':'上传文件超过服务器请求体上限（413）'
};
const songStorageSourceLabels={
  sqlite:'后台 SQLite 覆盖（重启保留）',admin:'后台 SQLite 覆盖（重启保留）',
  legacy_sqlite:'旧 Colab SQLite 配置兼容迁移',env:'环境变量默认配置',
  legacy_env:'环境变量兼容配置（COLAB_DRIVE_SONGS_FOLDER_ID）',
  default:'默认配置（My Drive 自动查找 Hakimi_Songs）',auto:'默认配置（My Drive 自动查找 Hakimi_Songs）',none:'未配置'
};
function mapSongError(err){
  const msg=String(err?.message||'操作失败');
  const code=msg.split('（')[0].trim();
  if(songErrorLabels[code])return songErrorLabels[code];
  if(code.startsWith('HTTP 413'))return songErrorLabels['HTTP 413'];
  return msg;
}
function checkFormDirty(formId){
  if(App.core.isFormDirty)return Boolean(App.core.isFormDirty&&App.core.isFormDirty(formId));
  const form=typeof formId==='string'?$(formId):formId;
  return Boolean(form&&dirtyRegistry.get(form)?.dirty);
}
function normalizeSongMime(file){
  const t=String(file?.type||'').split(';')[0].trim().toLowerCase();
  return /^audio\/(?:mpeg|mp3|wav|x-wav|wave|ogg|opus|mp4|x-m4a|flac)$/.test(t)?t:'application/octet-stream';
}
function sanitizeUploadFilename(name){
  let s=String(name||'audio.mp3').replace(/[\x00-\x1f/\\]+/g,'_').trim();
  while(s.includes('..'))s=s.replace(/\.\./g,'_');
  return s||'audio.mp3';
}
function formatByteSize(bytes){
  const n=Number(bytes||0);
  if(!Number.isFinite(n)||n<=0)return '0 B';
  return n>=1048576?(n/1048576).toFixed(2)+' MiB':n>=1024?Math.ceil(n/1024)+' KiB':n+' B';
}
function formatInboxTime(v){
  if(!v)return '—';
  if(typeof v==='number')return dateTime(v);
  const parsed=Date.parse(String(v));
  return Number.isFinite(parsed)?new Date(parsed).toLocaleString('zh-CN',{timeZone:App.core.displayZone,hour12:false}):String(v);
}
function sanitizeSongTitleStem(filename){
  const stem=String(filename||'').replace(/\.[^.]+$/,'');
  return stem.replace(/[^\p{L}\p{M}\p{N}\s_\-'’‘&!?！？,，.。、~～+:：·・—–()（）\[\]【】「」『』@#%*=♡♥★☆♪♫]/gu,' ').replace(/\s+/g,' ').trim().slice(0,60).trim();
}
function getCachedSongBlob(key){
  if(!songsState.blobCache.has(key))return '';
  const url=songsState.blobCache.get(key);
  songsState.blobCache.delete(key);songsState.blobCache.set(key,url);
  return url;
}
function putCachedSongBlob(key,url){
  if(songsState.blobCache.has(key)){
    const prev=songsState.blobCache.get(key);
    if(prev&&prev!==url)URL.revokeObjectURL(prev);
    songsState.blobCache.delete(key);
  }
  songsState.blobCache.set(key,url);
  while(songsState.blobCache.size>SONG_BLOB_CACHE_MAX){
    const oldestKey=songsState.blobCache.keys().next().value;
    const oldestUrl=songsState.blobCache.get(oldestKey);
    songsState.blobCache.delete(oldestKey);
    if(oldestUrl)URL.revokeObjectURL(oldestUrl);
  }
  return url;
}
function revokeSongBlobs(songId,onlyActive=false){
  const prefix=String(songId||'')+':',activePrefix=prefix+'active';
  for(const [key,url] of [...songsState.blobCache.entries()]){
    if(onlyActive?(key===songId||key===activePrefix||key.startsWith(activePrefix+':')):(key===songId||key.startsWith(prefix))){
      URL.revokeObjectURL(url);songsState.blobCache.delete(key);
    }
  }
}
function formatTakeAcousticSummary(metrics){
  if(!metrics||typeof metrics!=='object')return '';
  const parts=[];
  const mean=Number(metrics.chorus_mean_db);
  if(Number.isFinite(mean))parts.push('高潮 '+mean.toFixed(1)+' dB');
  const dyn=Number(metrics.chorus_dynamic_range_db);
  if(Number.isFinite(dyn))parts.push('动态差 '+dyn.toFixed(1)+' dB');
  if(metrics.clipped_peak_flag)parts.push('削波提示');
  return parts.join(' · ');
}
function applySongRvcDefaults(defaults,force=false){
  const src=defaults&&typeof defaults==='object'?defaults:{};
  const numOr=(v,fb)=>{const n=Number(v);return Number.isFinite(n)?n:fb;};
  songsState.currentRvcDefaults={
    model_name:String(src.model_name||defaultRvcParams.model_name).trim()||'hakimi',
    volume_envelope:numOr(src.volume_envelope,defaultRvcParams.volume_envelope),
    skip_dereverb:typeof src.skip_dereverb==='boolean'?src.skip_dereverb:defaultRvcParams.skip_dereverb,
    index_rate:numOr(src.index_rate,defaultRvcParams.index_rate),
    protect:numOr(src.protect,defaultRvcParams.protect),
    backing_gain_db:numOr(src.backing_gain_db,defaultRvcParams.backing_gain_db),
    skip_backing:typeof src.skip_backing==='boolean'?src.skip_backing:defaultRvcParams.skip_backing
  };
  const d=songsState.currentRvcDefaults;
  if($('song-learn-rvc-defaults-hint')){
    text('song-learn-rvc-defaults-hint','当前普适默认值：volume_envelope '+d.volume_envelope+' · skip_dereverb '+(d.skip_dereverb?'开启':'关闭（启用去混响）')+' · index_rate '+d.index_rate+' · protect '+d.protect+' · backing_gain_db '+d.backing_gain_db+' dB · skip_backing '+(d.skip_backing?'开启':'关闭'));
  }
  if(force){
    if($('song-learn-rvc-volume-envelope'))$('song-learn-rvc-volume-envelope').value=String(d.volume_envelope);
    if($('song-learn-rvc-index-rate'))$('song-learn-rvc-index-rate').value=String(d.index_rate);
    if($('song-learn-rvc-protect'))$('song-learn-rvc-protect').value=String(d.protect);
    if($('song-learn-rvc-backing-gain'))$('song-learn-rvc-backing-gain').value=String(d.backing_gain_db);
    if($('song-learn-rvc-skip-dereverb'))$('song-learn-rvc-skip-dereverb').checked=Boolean(d.skip_dereverb);
    if($('song-learn-rvc-skip-backing'))$('song-learn-rvc-skip-backing').checked=Boolean(d.skip_backing);
  }
}
function syncSongLearnEngineFields(){
  const engine=String($('song-learn-engine')?.value||songsState.defaultEngine||'dual').trim()||'dual';
  const isRvc=engine==='rvc';
  const svcBox=$('song-learn-svc-fields');
  const rvcBox=$('song-learn-rvc-fields');
  if(svcBox){
    svcBox.hidden=isRvc;
    for(const node of (svcBox.querySelectorAll?.('input,select')||[]))node.disabled=isRvc;
  }
  if(rvcBox){
    rvcBox.hidden=!isRvc;
    for(const node of (rvcBox.querySelectorAll?.('input,select')||[]))node.disabled=!isRvc;
  }
  if($('song-learn-pitch-hint')){
    text('song-learn-pitch-hint',songPitchHints[engine]||songPitchHints.dual);
  }
}
function renderSongVoices(data,errMsg=''){
  const d=data&&typeof data==='object'?data:{};
  const refVoices=Array.isArray(d.ref_voices)?d.ref_voices:[];
  const rvcModels=Array.isArray(d.rvc_models)?d.rvc_models:[];
  const defRef=String(d.default_ref_voice||'').trim();

  const refSel=$('song-learn-ref-voice');
  if(refSel){
    const prev=songsState.pendingRefVoice?songsState.pendingRefVoice.name:refSel.value;
    const firstLabel=defRef?('自动选用默认参考干声（'+defRef+'）'):(errMsg?'自动选用默认参考干声（models/ 暂不可读）':'自动选用默认参考干声（hakimi_ref）');
    const opts=[selectOption('',firstLabel)];
    for(const v of refVoices){
      const name=String(v?.name||'').trim();
      if(!name)continue;
      const label=name+(v.default?'（默认）':'')+(v.size!=null?' · '+formatByteSize(v.size):'');
      const opt=selectOption(name,label);
      opt.dataset.fileId=String(v.id||'');
      opts.push(opt);
    }
    if(prev&&!opts.some(o=>o.value===prev)){
      const extra=selectOption(prev,prev+'（已选）');
      extra.dataset.fileId=String(songsState.pendingRefVoice?.id||'');
      opts.push(extra);
    }
    refSel.replaceChildren(...opts);
    refSel.value=prev||'';
  }
  if(songsState.pendingRefVoice)songsState.pendingRefVoice=null;

  if($('song-ref-voice-hint')){
    if(errMsg){
      text('song-ref-voice-hint','Drive models/ 参考干声列表暂不可读：'+errMsg);
    }else if(refVoices.length){
      text('song-ref-voice-hint','已在 Drive models/ 检测到 '+refVoices.length+' 份参考干声'+(defRef?'（默认：'+defRef+'）':'')+'；Zero-shot SVC 将自动规整至 ≤ 24 秒 44.1 kHz 单声道。');
    }else{
      text('song-ref-voice-hint','Drive models/ 暂未检测到参考干声，可在此直接上传 15～30 秒清晰猫猫干声（wav/flac/mp3/m4a/ogg/opus，≤ 20 MiB）。');
    }
  }

  const modelSel=$('song-learn-model');
  if(modelSel){
    const prevModel=modelSel.value||songsState.currentRvcDefaults.model_name||'hakimi';
    const mOpts=[];
    for(const m of rvcModels){
      const name=String(m?.name||'').trim();
      if(!name)continue;
      const label=name+(m.has_index===false?'（缺 .index）':'');
      mOpts.push(selectOption(name,label));
    }
    if(!mOpts.length)mOpts.push(selectOption('hakimi','hakimi（默认）'));
    modelSel.replaceChildren(...mOpts);
    modelSel.value=mOpts.some(o=>o.value===prevModel)?prevModel:mOpts[0].value;
  }
}
const defaultLearnGpuPolicy={default_gpu:'L4',fallback_gpus:['A100','G4','H100','T4'],allowed_gpus:['L4','A100','G4','H100','T4']};
function renderSongLearnGpuPolicy(policy){
  const sel=$('song-learn-gpu');
  if(!sel)return;
  const prev=sel.value;
  const p=policy&&typeof policy==='object'?policy:defaultLearnGpuPolicy;
  const defaultGpu=String(p.default_gpu||defaultLearnGpuPolicy.default_gpu).trim()||'L4';
  const fallbacks=Array.isArray(p.fallback_gpus)?p.fallback_gpus.map(g=>String(g||'').trim()).filter(Boolean):defaultLearnGpuPolicy.fallback_gpus;
  const rawAllowed=Array.isArray(p.allowed_gpus)&&p.allowed_gpus.length?p.allowed_gpus:defaultLearnGpuPolicy.allowed_gpus;
  const allowed=[];
  for(const item of rawAllowed){
    const gpu=String(item||'').trim();
    if(gpu&&!allowed.includes(gpu))allowed.push(gpu);
  }
  const defaultLabel=fallbacks.length?('默认 '+defaultGpu+'（自动回退 '+fallbacks.join(' / ')+'）'):('默认 '+defaultGpu+'（不自动回退）');
  const opts=[selectOption('',defaultLabel),...allowed.map(gpu=>selectOption(gpu,gpu))];
  sel.replaceChildren(...opts);
  sel.value=prev&&allowed.includes(prev)?prev:'';
}
function clearSongLearnForm(){
  for(const id of ['song-learn-title','song-learn-artist','song-learn-tags','song-learn-inbox','song-learn-gpu','song-learn-ref-voice','song-learn-svc-steps'])if($(id))$(id).value='';
  $('song-learn-pitch').value='0';
  $('song-learn-auto-search').checked=true;
  if($('song-learn-engine'))$('song-learn-engine').value=songsState.defaultEngine||'dual';
  if($('song-learn-model'))$('song-learn-model').value=songsState.currentRvcDefaults.model_name||'hakimi';
  songsState.rvcParamsTouched=false;
  applySongRvcDefaults(songsState.currentRvcDefaults,true);
  syncSongLearnEngineFields();
}
function showSongLearnResult(job,title,inboxFilename,pitch,opts={}){
  const jobId=job?.id||job?.job_id||'—';
  const status=job?.status||'queued';
  const prefGpu=String(job?.preferred_gpu||job?.assigned_gpu||'').trim();
  const engine=String(job?.engine||job?.payload?.engine||opts.engine||songsState.defaultEngine||'dual').trim()||'dual';
  const engineShort=songEngineShortLabels[engine]||engine;
  const engineFull=songEngineLabels[engine]||engine;
  const box=$('song-learn-result');
  const head=el('div',undefined,'sub-card-head');
  head.append(...[
    el('h3','已提交学歌作业：'+title),
    pill('状态：'+status,'ok'),
    pill('引擎：'+engineShort,songEnginePillVariant[engine]||'muted'),
    prefGpu?pill('首选 GPU：'+prefGpu,'vertex'):null
  ].filter(Boolean));
  const detailParts=[
    '作业 ID：'+jobId,
    '引擎：'+engineFull,
    prefGpu?('首选 GPU：'+prefGpu):'',
    engine==='rvc'?(opts.modelName?'RVC 权重：'+opts.modelName:''):(opts.refVoice?'参考干声：'+opts.refVoice:'参考干声：自动默认'),
    inboxFilename?('原曲来源：Drive inbox / '+inboxFilename):'自动检索官方原版',
    engine==='yingmusic_svc'?'移调：固定 0 半音':'升降调：'+(pitch>0?'+'+pitch:String(pitch))
  ].filter(Boolean);
  const info=el('p',detailParts.join(' · '),'muted');
  const actions=el('div',undefined,'row');
  const jumpBtn=el('button','前往 Colab 云端算力查看队列 →','secondary');
  jumpBtn.type='button';
  jumpBtn.dataset.openTab='colab-compute';
  actions.append(jumpBtn);
  box.replaceChildren(head,info,actions);
  box.hidden=false;
}
function prefillSongLearn(item){
  const name=String(item?.name||'');
  const title=String(item?.title||'').trim()||sanitizeSongTitleStem(name);
  songsState.pendingLearn={title,inboxFilename:name,inboxFileId:String(item?.id||''),autoSearch:false};
  if(title)$('song-learn-title').value=title;
  const sel=$('song-learn-inbox');
  if(name){
    if(![...sel.options].some(o=>o.value===name)){
      const opt=selectOption(name,name+(item?.size!=null?' ('+formatByteSize(item.size)+')':''));
      opt.dataset.fileId=String(item?.id||'');
      sel.append(opt);
    }
    sel.value=name;
    $('song-learn-auto-search').checked=false;
  }
}
function songRequest(path,method='GET',body,extraHeaders={}){
  return apiRaw('/admin/api/songs'+path,method,body,{
    contentType:body?normalizeSongMime(body):undefined,
    extraHeaders,
    mapError:detail=>mapSongError({message:detail})
  });
}
function uploadSongAudio(url,file,opts={}){
  const contentType=normalizeSongMime(file);
  const extraHeaders=opts.extraHeaders||{};
  if(typeof XMLHttpRequest!=='function'){
    return (async()=>{
      const r=await apiRaw(url,'POST',file,{
        signal:App.core.sessionRequests.signal,
        contentType,
        extraHeaders,
        mapError:detail=>mapSongError({message:detail})
      });
      let data=null;
      try{data=await r.json();}catch{}
      if(App.core.sessionRequests.signal.aborted)throw new DOMException('请求已取消','AbortError');
      if(!data)throw Error('服务器未返回有效 JSON');
      return data;
    })();
  }
  return new Promise((resolve,reject)=>{
    const xhr=new XMLHttpRequest(),startedAt=Date.now(),sig=App.core.sessionRequests?.signal;
    const abortXhr=()=>{try{xhr.abort();}catch{}};
    const cleanup=()=>{songsState.activeUploads.delete(xhr);sig?.removeEventListener?.('abort',abortXhr);};
    songsState.activeUploads.add(xhr);
    sig?.addEventListener?.('abort',abortXhr,{once:true});
    if(typeof opts.registerAbort==='function')opts.registerAbort(abortXhr);
    xhr.open('POST',url,true);
    xhr.withCredentials=false;
    xhr.setRequestHeader('Authorization','Bearer '+App.core.token);
    xhr.setRequestHeader('Content-Type',contentType);
    for(const [k,v] of Object.entries(extraHeaders))xhr.setRequestHeader(k,String(v));
    if(xhr.upload){
      xhr.upload.onprogress=e=>{
        if(typeof opts.reportProgress!=='function')return;
        const loaded=Number(e?.loaded||0);
        const total=Number(e?.total||file?.size||0);
        const pct=total>0?Math.min(100,Math.round((loaded/total)*100)):0;
        const elapsed=Math.max(0.05,(Date.now()-startedAt)/1000);
        opts.reportProgress({loaded,total,pct,speedBps:loaded/elapsed});
      };
    }
    xhr.onload=()=>{
      cleanup();
      let data=null;
      try{data=JSON.parse(xhr.responseText||'');}catch{}
      if(xhr.status<200||xhr.status>=300){
        if(xhr.status===403)App.core.logout();
        const detail=data?.detail||(xhr.status===401?'管理口令已失效，请重新验证会话':('HTTP '+xhr.status));
        reject(Error(mapSongError({message:detail})));
        return;
      }
      if(!data){reject(Error('服务器未返回有效 JSON'));return;}
      resolve(data);
    };
    xhr.onerror=()=>{cleanup();reject(Error('网络错误，上传失败'));};
    xhr.onabort=()=>{cleanup();reject(new DOMException('上传已取消','AbortError'));};
    xhr.ontimeout=()=>{cleanup();reject(Error(mapSongError({message:'song_upload_timeout'})));};
    xhr.send(file);
  });
}
function uploadSongDriveAudio(url,file,opts={}){
  const safeName=sanitizeUploadFilename(file?.name);
  return uploadSongAudio(url,file,{
    ...opts,
    extraHeaders:{'X-Drive-Filename':encodeURIComponent(safeName),...(opts.extraHeaders||{})}
  });
}
function uploadInboxAudio(file,opts={}){return uploadSongDriveAudio('/admin/api/songs/inbox',file,opts);}
function uploadRefVoiceAudio(file,opts={}){return uploadSongDriveAudio('/admin/api/songs/ref-voices',file,opts);}
function uploadManualSongAudio(file,headers,opts={}){
  return uploadSongAudio('/admin/api/songs/upload',file,{...opts,extraHeaders:headers});
}
function renderSongStorageDetails(storage,opts={}){
  const st=storage&&typeof storage==='object'?storage:{};
  const configured=Boolean(st.configured);
  const src=String(st.source||'default');
  const folderId=String(st.drive_songs_folder_id||'');
  const folders=st.folders&&typeof st.folders==='object'?st.folders:null;
  const err=String(st.error||'');
  songsState.lastStorage={configured,source:src,drive_songs_folder_id:folderId,folders,error:err};

  const srcLabel=songStorageSourceLabels[src]||cfgSourceLabels[src]||src;
  const statusLabel=configured?'Google Drive 已独立接管（不依赖 Colab Worker）':'Google Drive 尚未配置';
  text('song-storage-source',statusLabel+' · 配置来源：'+srcLabel+(err?' · 提示：'+mapSongError({message:err}):''));

  const rows=[
    ['配置来源',srcLabel],
    ['配置歌曲根目录 ID (drive_songs_folder_id)',folderId||'未覆写（跟随默认配置）']
  ];
  if(folders){
    for(const [k,label] of [['root','Hakimi_Songs/ (root)'],['models','models/'],['songs','songs/'],['inbox','inbox/']]){
      rows.push([label,folders[k]||'未就绪']);
    }
  }else{
    rows.push(['Drive Hakimi_Songs/ 目录状态',configured?(err?'目录读取异常：'+mapSongError({message:err}):'凭据已就绪，点击「重新探测」或「刷新收件箱」探测目录 ID'):'尚未配置 Google Drive OAuth 凭据']);
  }
  $('song-drive-details').replaceChildren(...rows.map(([k,v])=>{
    const row=el('div');row.append(el('dt',k),el('dd',v));return row;
  }));

  if(!opts.preserveInput){
    $('song-drive-folder-id').value=folderId;
    clearDirty('song-storage-form');
  }
  $('song-storage-save').disabled=false;
  if($('song-storage-probe'))$('song-storage-probe').disabled=false;
  $('song-storage-reset').disabled=false;
}
function renderSongInboxSelect(items,errMsg=''){
  const sel=$('song-learn-inbox');
  const prev=songsState.pendingLearn?songsState.pendingLearn.inboxFilename:sel.value;
  const emptyHint=errMsg?'不指定文件（Drive inbox 暂不可读）':'不指定文件（Drive inbox 暂无原曲）';
  const first=selectOption('',items.length?'不指定文件（使用下方自动检索）':emptyHint);
  const opts=[first];
  for(const item of items){
    const name=String(item?.name||'').trim();
    if(!name)continue;
    const label=name+(item.size!=null?' ('+formatByteSize(item.size)+')':'');
    const opt=selectOption(name,label);
    opt.dataset.fileId=String(item.id||'');
    opts.push(opt);
  }
  if(prev&&!opts.some(o=>o.value===prev)){
    const fallback=selectOption(prev,prev+'（已预填）');
    fallback.dataset.fileId=songsState.pendingLearn?.inboxFileId||'';
    opts.push(fallback);
  }
  sel.replaceChildren(...opts);
  if(prev)sel.value=prev;
  if(songsState.pendingLearn){
    if(songsState.pendingLearn.title)$('song-learn-title').value=songsState.pendingLearn.title;
    $('song-learn-auto-search').checked=Boolean(songsState.pendingLearn.autoSearch);
    songsState.pendingLearn=null;
  }
}
function renderSongInboxTable(items,errMsg=''){
  if(errMsg){
    $('song-inbox-table').replaceChildren(el('p','Drive inbox 暂不可读：'+errMsg,'empty-state'));
    return;
  }
  table('song-inbox-table',['文件名','大小','修改时间','操作'],(items||[]).map(item=>{
    const ops=el('div',undefined,'row');
    ops.append(
      button('填入学歌',()=>{
        prefillSongLearn(item);
        songsState.pendingLearn=null;
        const heading=$('song-learn-heading');
        App.actions.revealSectionFor?.(heading);
        if(heading){
          heading.tabIndex=-1;
          heading.focus({preventScroll:true});
          heading.scrollIntoView({block:'start'});
        }
        notice('已将「'+(item.name||'')+'」填入下方学歌表单');
      },'secondary'),
      button('直接学歌',async()=>{
        const title=await promptDialog('直接发起 Colab 学歌',{
          message:'原曲文件：'+item.name+'（默认双引擎猫猫亲挑 · Pitch = 0）',
          hint:'请确认或修改入库歌名（1～60字，提交后将执行双引擎共享分轨翻唱并由猫猫亲听自选）：',
          defaultValue:sanitizeSongTitleStem(item.name),
          placeholder:'输入歌名（1～60字）',
          confirmLabel:'立即提交作业'
        });
        if(title===null)return;
        const clean=title.trim();
        if(!clean)throw Error('请填写歌名（1～60字）');
        const eng=songsState.defaultEngine||'dual';
        let job;
        try{
          job=await api('songs/learn','POST',{
            title:clean,
            inbox_filename:item.name,
            inbox_file_id:item.id||'',
            pitch:0,
            engine:eng,
            auto_search:false
          },{timeout:300000});
        }catch(err){
          if(err?.name==='AbortError')throw err;
          throw Error(mapSongError(err));
        }
        showSongLearnResult(job,clean,item.name,0,{engine:eng});
        notice('已发起学歌作业「'+clean+'」（'+(job?.id||job?.job_id||'queued')+'），可在「Colab 云端算力」查看进度');
      },'primary')
    );
    return [
      item.name||'—',
      item.size!=null?formatByteSize(item.size):'—',
      formatInboxTime(item.modified_time),
      ops
    ];
  }),'Drive inbox 暂无待学原曲，可在上方检索候选原曲或上传本地音频。');
}
async function loadSongStorage(strict=false,expectedGen=null,force=false){
  const storageGen=++songsState.storageGen;
  try{
    const st=force?await api('songs/storage/refresh','POST'):await api('songs/storage');
    if(!App.core.token||storageGen!==songsState.storageGen||(expectedGen!==null&&expectedGen!==songsState.generation))return null;
    const preserveInput=(expectedGen!==null||force)&&checkFormDirty('song-storage-form');
    renderSongStorageDetails(st,{preserveInput});
    return st;
  }catch(err){
    if(err?.name==='AbortError')throw err;
    if(storageGen!==songsState.storageGen||(expectedGen!==null&&expectedGen!==songsState.generation))return null;
    if(strict){
      const mapped=mapSongError(err);
      text('song-storage-source','Drive 目录探测失败：'+mapped);
      throw Error(mapped);
    }
    return null;
  }
}
async function loadSongInbox(strict=false,expectedGen=null,force=false){
  let items=[],errMsg='';
  try{
    const res=force?await api('songs/inbox/refresh','POST'):await api('songs/inbox');
    if(!App.core.token||(expectedGen!==null&&expectedGen!==songsState.generation))return 0;
    items=Array.isArray(res)?res:(Array.isArray(res?.items)?res.items:[]);
    if(res&&res.folders&&typeof res.folders==='object'&&songsState.lastStorage&&!songsState.lastStorage.folders){
      renderSongStorageDetails({...songsState.lastStorage,folders:res.folders},{preserveInput:true});
    }
  }catch(err){
    if(err?.name==='AbortError')throw err;
    if(expectedGen!==null&&expectedGen!==songsState.generation)return 0;
    errMsg=mapSongError(err);
    if(strict){
      renderSongInboxTable([],errMsg);
      renderSongInboxSelect([],errMsg);
      throw Error(errMsg);
    }
  }
  if(!App.core.token||(expectedGen!==null&&expectedGen!==songsState.generation))return 0;
  renderSongInboxTable(items,errMsg);
  renderSongInboxSelect(items,errMsg);
  return items.length;
}
async function loadSongVoices(strict=false,expectedGen=null,force=false){
  let data=null,errMsg='';
  try{
    data=force?await api('songs/voices/refresh','POST'):await api('songs/voices');
    if(!App.core.token||(expectedGen!==null&&expectedGen!==songsState.generation))return null;
  }catch(err){
    if(err?.name==='AbortError')throw err;
    if(expectedGen!==null&&expectedGen!==songsState.generation)return null;
    errMsg=mapSongError(err);
    if(strict){
      renderSongVoices(null,errMsg);
      throw Error(errMsg);
    }
  }
  if(!App.core.token||(expectedGen!==null&&expectedGen!==songsState.generation))return null;
  renderSongVoices(data,errMsg);
  return data;
}
const songFinderProviderLabels={bilibili_public:'B 站公开源',youtube:'YouTube'};
function formatSongDurationSec(sec){
  const n=Math.max(0,Math.round(Number(sec||0)));
  return Math.floor(n/60)+':'+String(n%60).padStart(2,'0');
}
function renderSongFinderStatus(sf){
  const box=$('song-finder-pills');
  if(!box)return;
  const isOnline=Boolean(sf?.online);
  const region=String(sf?.node_region||'').trim();
  const order=Array.isArray(sf?.provider_order)?sf.provider_order:[];
  const providers=(sf&&typeof sf.providers==='object'&&sf.providers)?sf.providers:{};
  const badges=[];
  badges.push(pill(isOnline?('独立找歌在线'+(region?' · '+region:'')):'独立找歌离线',isOnline?'ok':'warn'));
  const shownOrder=order.length?order:Object.keys(providers);
  const detailParts=[];
  for(const pname of shownOrder){
    const label=songFinderProviderLabels[pname]||pname;
    const pinfo=providers[pname];
    if(pinfo&&pinfo.cooling_down){
      const rem=Number(pinfo.cooldown_remaining_sec||0);
      const err=String(pinfo.last_error||'风控').trim();
      badges.push(pill(label+' 冷却 '+rem+'s','warn'));
      detailParts.push(label+'：冷却中（剩余 '+rem+'s，原因 '+err+'）');
    }else if(isOnline){
      badges.push(pill(label+' 就绪','free'));
      detailParts.push(label+'：就绪');
    }
  }
  box.replaceChildren(...badges);
  if(!isOnline){
    text('song-finder-status','独立音源检索插件（song_finder）当前离线，可手动上传原曲到收件箱或检查插件连接状态。');
  }else{
    const regionLabel=region==='CN'?'境内节点（CN）':region==='KR'?'境外节点（KR）':'在线';
    text('song-finder-status','独立音源检索器运行于 '+regionLabel+(detailParts.length?' · '+detailParts.join('；'):''));
  }
}
function renderSongFinderResults(data,queryTitle,queryArtist){
  const list=$('song-finder-results');
  if(!list)return;
  if(data?.song_finder)renderSongFinderStatus(data.song_finder);
  const cands=Array.isArray(data?.candidates)?data.candidates:[];
  const skipped=(data&&typeof data.skipped_providers==='object'&&data.skipped_providers)?data.skipped_providers:{};
  const skipParts=Object.entries(skipped).map(([k,v])=>(songFinderProviderLabels[k]||k)+'：'+String(v));
  const used=String(data?.provider_used||'').trim();
  const metaParts=[];
  if(used)metaParts.push('命中来源：'+(songFinderProviderLabels[used]||used));
  metaParts.push('共 '+cands.length+' 条干净候选');
  if(skipParts.length)metaParts.push('跳过/异常：'+skipParts.join('；'));
  text('song-finder-meta',metaParts.join(' · '));
  if(!cands.length){
    list.replaceChildren(el('p','未检索到符合条件的干净原曲候选；可换关键词/作者，或手动上传原曲到收件箱。','muted'));
    return;
  }
  const rows=cands.map(item=>{
    const provLabel=songFinderProviderLabels[item.provider]||item.provider||'未知';
    const cleanTitle=String(queryTitle||item.title||'').trim().slice(0,60);
    const cleanArtist=String(queryArtist||item.uploader||'').trim().slice(0,40);
    const fetchOne=async fillAfter=>{
      const res=await api('songs/fetch-to-inbox','POST',{
        query:String(queryTitle||item.title||'').trim(),
        title:cleanTitle,
        artist:cleanArtist,
        candidate_id:String(item.candidate_id||''),
        strategy:'auto'
      },{timeout:300000});
      if(res?.song_finder)renderSongFinderStatus(res.song_finder);
      const savedName=String(res?.name||'');
      const savedId=String(res?.file_id||res?.id||'');
      const chosenTitle=cleanTitle||sanitizeSongTitleStem(savedName);
      if(fillAfter&&savedName){
        prefillSongLearn({id:savedId,name:savedName,size:res?.size,title:chosenTitle});
        if(cleanArtist)$('song-learn-artist').value=cleanArtist;
      }
      await loadSongInbox(false);
      if(!App.core.token)return;
      if(fillAfter&&savedName){
        songsState.pendingLearn=null;
        if(chosenTitle)$('song-learn-title').value=chosenTitle;
        if(cleanArtist)$('song-learn-artist').value=cleanArtist;
        $('song-learn-auto-search').checked=false;
        const heading=$('song-learn-heading');
        App.actions.revealSectionFor?.(heading);
        heading?.scrollIntoView({behavior:'smooth',block:'start'});
        notice('已下载原曲「'+savedName+'」到收件箱并填入学歌表单（尚未消费 Colab 算力）');
      }else{
        notice('已下载原曲「'+savedName+'」（'+formatByteSize(res?.size||0)+'）到 Drive inbox/');
      }
    };
    const dlBtn=button('下载到收件箱',async()=>{
      try{await fetchOne(false);}
      catch(err){if(err?.name==='AbortError')throw err;throw Error(mapSongError(err));}
    },'secondary');
    const fillBtn=button('下载并填入学歌',async()=>{
      try{await fetchOne(true);}
      catch(err){if(err?.name==='AbortError')throw err;throw Error(mapSongError(err));}
    },'primary');
    const row=el('div',undefined,'song-finder-item');
    const info=el('div');
    const metaRow=pillRow(
      pill(provLabel,item.provider==='bilibili_public'?'ok':'free'),
      pill('时长 '+formatSongDurationSec(item.duration_sec),'muted'),
      pill('评分 '+Number(item.score||0).toFixed(1),'muted'),
      el('small','UP/作者：'+String(item.uploader||'—'),'muted')
    );
    info.append(el('strong',String(item.title||'未命名候选')),metaRow);
    const acts=el('div',undefined,'row');
    acts.append(dlBtn,fillBtn);
    row.append(info,acts);
    return row;
  });
  list.replaceChildren(...rows);
}

Object.defineProperties(App.views,{
  songGeneration:{get:()=>songsState.generation,set:v=>{songsState.generation=v;},enumerable:true}
});

Object.assign(App.views,{
  songsState,defaultRvcParams,defaultSongLimits,SONG_BLOB_CACHE_MAX,SONG_PAGE_SIZE,
  songEngineLabels,songEngineShortLabels,songEnginePillVariant,
  songAuditionStatusLabels,songPitchHints,songErrorLabels,songStorageSourceLabels,
  defaultLearnGpuPolicy,songFinderProviderLabels,
  applySongRvcDefaults,syncSongLearnEngineFields,renderSongVoices,renderSongLearnGpuPolicy,
  clearSongLearnForm,showSongLearnResult,renderSongStorageDetails,renderSongInboxSelect,
  renderSongInboxTable,renderSongFinderStatus,renderSongFinderResults
});

Object.assign(App.actions,{
  mapSongError,normalizeSongMime,sanitizeUploadFilename,formatByteSize,formatInboxTime,
  sanitizeSongTitleStem,getCachedSongBlob,putCachedSongBlob,revokeSongBlobs,
  formatTakeAcousticSummary,formatSongDurationSec,prefillSongLearn,songRequest,
  uploadSongAudio,uploadSongDriveAudio,uploadInboxAudio,uploadRefVoiceAudio,uploadManualSongAudio,
  loadSongStorage,loadSongInbox,loadSongVoices
});
})(App);
