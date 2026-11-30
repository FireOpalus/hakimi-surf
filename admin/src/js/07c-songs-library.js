((App)=>{
const {$,text,el,pill,pillRow,selectOption,button,dirtyRegistry,trackDirty,onLogout,bindFormSubmit}=App.core;
const api=(...a)=>App.core.api(...a),busy=(...a)=>App.core.busy(...a),notice=(...a)=>App.core.notice(...a),confirmDialog=(...a)=>App.core.confirmDialog(...a),confirmDiscardTabChanges=(...a)=>App.core.confirmDiscardTabChanges(...a);
const {
  songsState,defaultRvcParams,songEngineShortLabels,songEnginePillVariant,
  songAuditionStatusLabels,songErrorLabels,
  applySongRvcDefaults,syncSongLearnEngineFields,renderSongLearnGpuPolicy,
  clearSongLearnForm,showSongLearnResult,renderSongStorageDetails,
  renderSongFinderStatus,renderSongFinderResults
}=App.views;
const {
  mapSongError,formatByteSize,sanitizeSongTitleStem,revokeSongBlobs,
  formatTakeAcousticSummary,prefillSongLearn,uploadInboxAudio,uploadRefVoiceAudio,
  loadSongStorage,loadSongInbox,loadSongVoices
}=App.actions;

function clearSongPreviews(revokeAll=false){
  songsState.generation++;
  if(revokeAll){
    for(const url of songsState.blobCache.values())URL.revokeObjectURL(url);
    songsState.blobCache.clear();
  }
  $('song-list').replaceChildren();
  $('song-storage-pills').replaceChildren();
  text('song-cache-state','');
  text('song-learn-colab-hint','');
  text('song-state','');
}
function setSelectedSongFile(file){
  if(!file){songsState.selectedFile=null;text('song-file-name','未选择音频文件');return;}
  if(!/\.(?:mp3|wav|ogg|opus|m4a|flac)$/i.test(file.name)||file.size>100*1024*1024){
    songsState.selectedFile=null;text('song-file-name','未选择音频文件');
    throw Error('仅支持 mp3/wav/ogg/opus/m4a/flac，且单文件不超过 100 MiB');
  }
  songsState.selectedFile=file;
  text('song-file-name',file.name+'（'+(file.size/1048576).toFixed(2)+' MiB）');
  if(!$('song-title').value.trim()){
    const stem=sanitizeSongTitleStem(file.name);
    if(stem)$('song-title').value=stem;
  }
}
function mountSongAudio(slot,url,autoplay=false){
  const audio=document.createElement('audio');
  audio.controls=true;
  audio.autoplay=autoplay;
  audio.src=url;
  slot.replaceChildren(audio);
}
function renderSongStorageBar(d){
  const driveCount=Number(d.drive_backed_count??0);
  const cacheBytes=Number(d.cache_bytes??0);
  const cacheMax=Number(d.cache_max_bytes??30*1048576);
  const cachedCount=Number(d.cached_count??0);
  const driveOk=Boolean(d.drive_configured);
  const colabOk=Boolean(d.colab_configured);
  const ratio=cacheMax>0?cacheBytes/cacheMax:0;
  $('song-storage-pills').replaceChildren(
    pill(driveOk?'Drive 云盘已配置':'Drive 云盘未配置',driveOk?'ok':'muted'),
    pill('Drive 主存 '+driveCount+' 首',driveCount>0?'ok':'muted'),
    pill('本地热缓存 '+formatByteSize(cacheBytes)+' / '+formatByteSize(cacheMax)+'（'+cachedCount+' 首）',ratio>=0.9?'warn':cachedCount>0?'paid':'muted'),
    pill(colabOk?'Colab GPU 算力就绪':'Colab GPU 算力未配置',colabOk?'vertex':'muted')
  );
  text('song-cache-state','Drive 由歌单工坊独立直连；本地热缓存按 LRU 淘汰，纯本地上传的曲目永不淘汰；Colab GPU 仅用于学歌推理。');
  text('song-learn-colab-hint',(driveOk?'Drive 歌单主存与原曲收件箱已独立就绪；':'提示：Drive 歌单存储尚未配置，收件箱与云盘归档暂不可用；')+(colabOk?'Colab GPU 算力已就绪，默认共享分轨产出 YingMusic-SVC 与 Seed-VC 双版候选，由猫猫原声亲听自选入库并保留双版本可随时切换（亦保留 RVC 可选）。':'当前 Colab GPU Worker 尚未配置，仍可正常播放歌单、切换已存档版本、管理 Drive 收件箱或手动上传翻唱成品；如需自动学歌请在「Colab 云端算力」配置 Worker。'));
  renderSongFinderStatus(d.song_finder||{online:Boolean(d.song_finder_online)});
}
function songStoragePills(item){
  const badges=[];
  const activeEngine=String(item.active_engine||item.engine||(item.source_origin==='colab'?'rvc':'')).trim();
  if(activeEngine){
    badges.push(pill(songEngineShortLabels[activeEngine]||activeEngine,songEnginePillVariant[activeEngine]||'muted'));
  }
  const audStatus=String(item.audition_status||'none').trim();
  if(audStatus==='picked')badges.push(pill('猫猫亲挑','paid'));
  else if(audStatus==='fallback_single')badges.push(pill('单候选入库','muted'));
  else if(audStatus==='fallback_error')badges.push(pill('保底入库','warn'));
  else if(audStatus==='manual'&&Array.isArray(item.takes)&&item.takes.length>1)badges.push(pill('手动切版','free'));
  if(item.drive_backed)badges.push(pill('Drive 已存档','ok'));
  if(item.drive_full_backed)badges.push(pill('完整版已备份','vertex'));
  if(item.drive_backed){
    badges.push(item.cached_local?pill('本地热缓存','paid'):pill('云端按需拉取','muted'));
  }else{
    badges.push(pill('仅本地','muted'));
  }
  if(item.source_origin==='colab')badges.push(pill('Colab 翻唱','free'));
  return pillRow(...badges);
}
function renderSongCard(item,generation){
  const card=el('article',undefined,'song-item');
  const slot=el('div',undefined,'song-audio-slot');
  const playingHint=el('small','','song-playing-hint');
  playingHint.hidden=true;
  const activeCacheKey=item.id+':active';
  const activeEngine=String(item.active_engine||item.engine||'').trim();
  const activeEngineLabel=songEngineShortLabels[activeEngine]||activeEngine||'当前版';

  if(songsState.blobCache.has(activeCacheKey)){
    mountSongAudio(slot,songsState.blobCache.get(activeCacheKey),false);
  }else{
    const playBtn=button('试听',async()=>{
      let url=songsState.blobCache.get(activeCacheKey);
      if(!url){
        const response=await App.actions.songRequest('/'+encodeURIComponent(item.id)+'/audio');
        const blob=await response.blob();
        if(!App.core.token)return;
        url=songsState.blobCache.get(activeCacheKey);
        if(!url){
          url=URL.createObjectURL(blob);
          songsState.blobCache.set(activeCacheKey,url);
        }
      }
      if(generation===songsState.generation){
        mountSongAudio(slot,url,true);
        playingHint.hidden=true;
        playingHint.textContent='';
      }
    },'secondary');
    slot.append(playBtn);
  }

  const meta=[item.artist?('原唱：'+item.artist):'',item.tags?('标签：'+item.tags):''].filter(Boolean).join(' · ');
  const spec=((item.duration_ms||0)/1000).toFixed(1)+' 秒 · '+Math.ceil((item.byte_size||0)/1024)+' KiB';
  card.append(el('h3',item.title));
  if(meta)card.append(el('small',meta));
  card.append(el('small',spec),songStoragePills(item));

  const reviewNote=String(item.review_note||'').trim();
  if(reviewNote){
    const revBox=el('div',undefined,'song-review');
    const revHead=el('div',undefined,'song-review-head');
    const audLabel=songAuditionStatusLabels[item.audition_status]||'猫猫亲听点评';
    revHead.append(el('strong',audLabel));
    const selEng=String(item.audition_selected_engine||'').trim();
    if(selEng&&activeEngine&&selEng!==activeEngine){
      revHead.append(el('small','原猫猫亲挑：'+(songEngineShortLabels[selEng]||selEng)));
    }else if(selEng){
      revHead.append(el('small','亲听胜出：'+(songEngineShortLabels[selEng]||selEng)));
    }
    revBox.append(revHead,el('p',reviewNote));
    card.append(revBox);
  }

  card.append(slot,playingHint);

  const takes=Array.isArray(item.takes)?item.takes:[];
  if(takes.length){
    const takesBox=el('div',undefined,'song-takes');
    takesBox.append(el('small','保留候选版本（'+takes.length+'）','song-takes-title'));
    for(const tk of takes){
      if(!tk||typeof tk!=='object')continue;
      const takeKey=String(tk.key||tk.engine||'').trim();
      const eng=String(tk.engine||takeKey).trim();
      const engLabel=songEngineShortLabels[eng]||eng||takeKey||'未知版本';
      const isActive=Boolean(tk.active||(item.active_take&&takeKey&&item.active_take===takeKey));
      const row=el('div',undefined,'song-take-row'+(isActive?' active':''));
      const head=el('div',undefined,'song-take-head');
      const statusBadge=isActive
        ?pill('当前生效','ok')
        :(tk.status==='failed'
          ?pill('失败','err')
          :(tk.playable?pill('备用可切','muted'):pill(String(tk.status||'不可用'),'muted')));
      head.append(el('span',engLabel,'song-take-name'),statusBadge);
      row.append(head);

      const tkSpecParts=[];
      if(tk.duration_ms)tkSpecParts.push((Number(tk.duration_ms)/1000).toFixed(1)+'s');
      if(tk.byte_size)tkSpecParts.push(Math.ceil(Number(tk.byte_size)/1024)+' KiB');
      if(tk.drive_full_backed)tkSpecParts.push('含完整版');
      const acSummary=formatTakeAcousticSummary(tk.acoustic_metrics);
      if(acSummary)tkSpecParts.push(acSummary);
      if(tk.status==='failed'&&tk.error_code){
        tkSpecParts.push('原因：'+(songErrorLabels[tk.error_code]||tk.error_code));
      }
      if(tkSpecParts.length)row.append(el('small',tkSpecParts.join(' · '),'song-take-spec'));

      if(tk.playable&&takeKey){
        const acts=el('div',undefined,'song-take-actions');
        acts.append(button(isActive?'试听当前版':'试听此版',async()=>{
          const tkCacheKey=item.id+':take:'+takeKey;
          let url=songsState.blobCache.get(tkCacheKey);
          if(!url){
            const response=await App.actions.songRequest('/'+encodeURIComponent(item.id)+'/takes/'+encodeURIComponent(takeKey)+'/audio');
            const blob=await response.blob();
            if(!App.core.token)return;
            url=songsState.blobCache.get(tkCacheKey);
            if(!url){
              url=URL.createObjectURL(blob);
              songsState.blobCache.set(tkCacheKey,url);
            }
          }
          if(generation===songsState.generation){
            mountSongAudio(slot,url,true);
            playingHint.textContent=isActive
              ?('当前试听：'+engLabel+'（当前生效版）')
              :('正在试听备用版：'+engLabel+'（当前点唱生效版为 '+activeEngineLabel+'）');
            playingHint.hidden=false;
          }
        },'secondary'));
        if(!isActive){
          acts.append(button('设为当前',async()=>{
            try{
              await api('songs/'+encodeURIComponent(item.id)+'/takes/'+encodeURIComponent(takeKey)+'/activate','POST');
            }catch(err){
              if(err?.name==='AbortError')throw err;
              throw Error(mapSongError(err));
            }
            revokeSongBlobs(item.id,true);
            notice('已将《'+item.title+'》当前生效版本切换为 '+engLabel);
            await App.views.songs();
          },'primary'));
        }
        row.append(acts);
      }
      takesBox.append(row);
    }
    card.append(takesBox);
  }

  card.append(button('删除',async()=>{
    if(!(await confirmDialog('确认删除翻唱曲目「'+item.title+'」？歌单将立即更新。',{danger:true,confirmLabel:'删除曲目'})))return;
    await api('songs/'+encodeURIComponent(item.id),'DELETE');
    revokeSongBlobs(item.id,false);
    notice('曲目已移除，歌单立即更新');
    await App.views.songs();
  },'danger'));
  return card;
}
function renderSongList(items,generation){
  const listEl=$('song-list');
  listEl.replaceChildren();
  if(!items||!items.length){
    listEl.append(el('p','还没有录入翻唱曲目。可以通过下方「Colab 学一首新歌」或「手动上传本地翻唱成品」加入歌单。','muted'));
    return;
  }
  for(const item of items){
    listEl.append(renderSongCard(item,generation));
  }
}
async function songs(){
  songsState.generation++;
  const generation=songsState.generation;
  let storageResolved=false;
  if($('song-inbox-table')&&!$('song-inbox-table').children.length){
    $('song-inbox-table').replaceChildren(el('p','正在异步加载 Drive 收件箱…','muted'));
  }
  // Drive 存储详情、收件箱与音色列表异步并发拉取，不阻塞主歌单首屏渲染。
  const storageGenAtStart=songsState.storageGen+1;
  loadSongStorage(false,generation).then(st=>{
    if(st&&generation===songsState.generation&&songsState.storageGen===storageGenAtStart)storageResolved=true;
  }).catch(err=>{
    if(err?.name!=='AbortError'&&App.core.token&&generation===songsState.generation)return null;
  });
  loadSongInbox(false,generation).catch(err=>{
    if(err?.name!=='AbortError'&&App.core.token&&generation===songsState.generation)return 0;
  });
  loadSongVoices(false,generation).catch(err=>{
    if(err?.name!=='AbortError'&&App.core.token&&generation===songsState.generation)return null;
  });
  const d=await api('songs');
  if(!App.core.token||generation!==songsState.generation)return;
  if(!storageResolved&&songsState.storageGen===storageGenAtStart){
    const preserveInput=Boolean(dirtyRegistry.get($('song-storage-form'))?.dirty);
    renderSongStorageDetails({
      configured:Boolean(d.drive_configured),
      source:d.drive_config_source||'default',
      drive_songs_folder_id:d.drive_songs_folder_id||'',
      folders:d.drive_folders||null,
      error:d.drive_error||''
    },{preserveInput});
  }
  if(d.default_engine){
    const prevDefault=songsState.defaultEngine;
    songsState.defaultEngine=String(d.default_engine).trim()||'dual';
    if($('song-learn-engine')&&(!$('song-learn-engine').value||$('song-learn-engine').value===prevDefault)){
      $('song-learn-engine').value=songsState.defaultEngine;
    }
  }
  applySongRvcDefaults(d.rvc_defaults,!songsState.rvcParamsTouched);
  syncSongLearnEngineFields();
  const validIds=new Set((d.items||[]).map(item=>item.id));
  for(const [key,url] of [...songsState.blobCache.entries()]){
    const sid=String(key).split(':')[0];
    if(!validIds.has(sid)){URL.revokeObjectURL(url);songsState.blobCache.delete(key);}
  }
  renderSongStorageBar(d);
  renderSongLearnGpuPolicy(d.learn_gpu_policy);
  text('song-prompt-count','当前已加载到 Prompt 的有效曲目：'+(d.loaded_prompt_count??0));
  text('song-state',(d.items||[]).length+' / '+(d.max_songs??300)+' 首 · '+((d.total_bytes??0)/1048576).toFixed(2)+' / '+((d.max_library_bytes??524288000)/1048576).toFixed(0)+' MiB');
  renderSongList(d.items||[],generation);
}
$('song-refresh').addEventListener('click',e=>busy(e.target,async()=>{
  if(!(await confirmDiscardTabChanges('songs','刷新歌单')))return;
  await App.views.songs();
}));
$('song-cache-evict').addEventListener('click',e=>busy(e.target,async()=>{
  const res=await api('songs/cache/evict','POST');
  notice('已清理本地 LRU 热缓存：释放 '+(res.evicted_count??0)+' 首（'+formatByteSize(res.freed_bytes??0)+'），剩余缓存 '+formatByteSize(res.cache_bytes??0));
  await App.views.songs();
}));
for(const refreshBtnId of ['song-refresh-inbox','song-learn-refresh-inbox']){
  $(refreshBtnId).addEventListener('click',e=>busy(e.target,async()=>{
    const count=await loadSongInbox(true);
    notice('已刷新 Drive inbox 收件箱（共 '+count+' 首待学原曲）');
  }));
}
for(const voiceBtnId of ['song-learn-refresh-voices','song-learn-refresh-rvc-models']){
  $(voiceBtnId).addEventListener('click',e=>busy(e.target,async()=>{
    const res=await loadSongVoices(true);
    const rvCount=Array.isArray(res?.ref_voices)?res.ref_voices.length:0;
    const mCount=Array.isArray(res?.rvc_models)?res.rvc_models.length:0;
    notice('已刷新 Drive models/ 音色列表（参考干声 '+rvCount+' 份 · RVC 权重 '+mCount+' 套）');
  }));
}
$('song-learn-engine').addEventListener('change',()=>{
  syncSongLearnEngineFields();
});
for(const rvcId of [
  'song-learn-rvc-volume-envelope',
  'song-learn-rvc-index-rate',
  'song-learn-rvc-protect',
  'song-learn-rvc-backing-gain',
  'song-learn-rvc-skip-dereverb',
  'song-learn-rvc-skip-backing'
]){
  $(rvcId).addEventListener('input',()=>{songsState.rvcParamsTouched=true;});
  $(rvcId).addEventListener('change',()=>{songsState.rvcParamsTouched=true;});
}
$('song-ref-voice-upload').addEventListener('click',e=>busy(e.target,async()=>{
  const file=$('song-ref-voice-file').files?.[0];
  if(!file)throw Error('请先选择要上传的参考干声音频文件');
  if(file.size<=0)throw Error(songErrorLabels.invalid_ref_voice);
  if(!/\.(?:wav|flac|mp3|m4a|ogg|opus)$/i.test(file.name))throw Error(songErrorLabels.invalid_ref_voice);
  if(file.size>20*1024*1024)throw Error(songErrorLabels.song_ref_voice_too_large);
  const res=await uploadRefVoiceAudio(file);
  if(!App.core.token)return;
  $('song-ref-voice-file').value='';
  const uploadedName=String(res.name||file.name);
  songsState.pendingRefVoice={name:uploadedName,id:String(res.file_id||res.id||'')};
  await loadSongVoices(false);
  notice('已上传参考干声「'+uploadedName+'」到 Drive models/ 并自动选中');
}));
bindFormSubmit('song-storage-form','song-storage-save',async()=>{
  const folderId=$('song-drive-folder-id').value.trim();
  if(folderId.toLowerCase()==='root')throw Error(songErrorLabels.song_drive_invalid_folder_id);
  songsState.storageGen++;
  let next;
  try{next=await api('songs/storage','PUT',{drive_songs_folder_id:folderId});}
  catch(err){if(err?.name==='AbortError')throw err;throw Error(mapSongError(err));}
  if(!App.core.token)return;
  renderSongStorageDetails(next);
  await Promise.allSettled([loadSongInbox(false),loadSongVoices(false)]);
  notice('歌单 Drive 目录配置已保存并立即生效');
});
$('song-storage-reset').addEventListener('click',e=>busy(e.target,async()=>{
  if(!(await confirmDialog('移除后台覆盖值，恢复默认 Hakimi_Songs/ 云盘目录配置？',{danger:true,confirmLabel:'恢复默认配置'})))return;
  songsState.storageGen++;
  let next;
  try{next=await api('songs/storage','DELETE');}
  catch(err){if(err?.name==='AbortError')throw err;throw Error(mapSongError(err));}
  if(!App.core.token)return;
  renderSongStorageDetails(next);
  await Promise.allSettled([loadSongInbox(false),loadSongVoices(false)]);
  notice('已恢复默认歌单 Drive 目录配置');
}));
$('song-inbox-upload').addEventListener('click',e=>busy(e.target,async()=>{
  const file=$('song-inbox-file').files?.[0];
  if(!file)throw Error('请先选择要上传的原曲音频文件');
  if(file.size<=0)throw Error(songErrorLabels.invalid_song_audio);
  if(!/\.(?:mp3|wav|ogg|opus|m4a|flac)$/i.test(file.name))throw Error('仅支持 mp3/wav/ogg/opus/m4a/flac 格式的原曲音频');
  if(file.size>100*1024*1024)throw Error(songErrorLabels.song_inbox_upload_too_large);
  const res=await uploadInboxAudio(file);
  if(!App.core.token)return;
  $('song-inbox-file').value='';
  prefillSongLearn({id:res.file_id,name:res.name,size:res.size});
  await loadSongInbox(false);
  notice('已上传原曲「'+res.name+'」到 Drive inbox，可直接发起 Colab 学歌');
}));
$('song-learn-inbox').addEventListener('change',e=>{
  const fname=e.target.value.trim();
  if(fname&&!$('song-learn-title').value.trim()){
    const stem=sanitizeSongTitleStem(fname);
    if(stem)$('song-learn-title').value=stem;
  }
});
$('song-learn-clear').addEventListener('click',()=>{
  songsState.pendingLearn=null;
  clearSongLearnForm();
  $('song-learn-result').hidden=true;
  $('song-learn-result').replaceChildren();
});
bindFormSubmit('song-learn-form','song-learn-submit',async()=>{
  const title=$('song-learn-title').value.trim();
  if(!title)throw Error('请填写歌名（1～60字）');
  const pitch=Number($('song-learn-pitch').value||'0');
  if(!Number.isInteger(pitch)||pitch<-24||pitch>24)throw Error(songErrorLabels.invalid_song_pitch);
  const engine=String($('song-learn-engine')?.value||songsState.defaultEngine||'dual').trim()||'dual';
  if(!['dual','yingmusic_svc','seed_vc','rvc'].includes(engine))throw Error(songErrorLabels.invalid_song_engine);
  const sel=$('song-learn-inbox');
  const inboxFilename=sel.value.trim();
  const inboxFileId=sel.selectedOptions?.[0]?.dataset?.fileId||'';
  const autoSearch=$('song-learn-auto-search').checked;
  if(!inboxFilename&&!autoSearch)throw Error(songErrorLabels.song_source_required);
  const chosenGpu=$('song-learn-gpu').value.trim();
  const payload={
    title,
    artist:$('song-learn-artist').value.trim(),
    tags:$('song-learn-tags').value.trim(),
    pitch,
    engine,
    auto_search:autoSearch
  };
  if(chosenGpu)payload.gpu=chosenGpu;
  if(inboxFilename){
    payload.inbox_filename=inboxFilename;
    if(inboxFileId)payload.inbox_file_id=inboxFileId;
  }
  let refVoice='',modelName='';
  if(engine==='rvc'){
    const rvcDef=songsState.currentRvcDefaults;
    modelName=String($('song-learn-model')?.value||rvcDef.model_name||'hakimi').trim()||'hakimi';
    payload.model_name=modelName;
    const parseBound=(id,fb,min,max,label)=>{
      const raw=String($(id)?.value??'').trim();
      if(!raw)return fb;
      const n=Number(raw);
      if(!Number.isFinite(n)||n<min||n>max)throw Error(label+' 须在 '+min+'～'+max+' 之间');
      return n;
    };
    payload.volume_envelope=parseBound('song-learn-rvc-volume-envelope',rvcDef.volume_envelope,0,1,'volume_envelope');
    payload.index_rate=parseBound('song-learn-rvc-index-rate',rvcDef.index_rate,0,1,'index_rate');
    payload.protect=parseBound('song-learn-rvc-protect',rvcDef.protect,0,0.5,'protect');
    payload.backing_gain_db=parseBound('song-learn-rvc-backing-gain',rvcDef.backing_gain_db,-24,-6,'backing_gain_db');
    payload.skip_dereverb=$('song-learn-rvc-skip-dereverb')?Boolean($('song-learn-rvc-skip-dereverb').checked):Boolean(rvcDef.skip_dereverb);
    payload.skip_backing=$('song-learn-rvc-skip-backing')?Boolean($('song-learn-rvc-skip-backing').checked):Boolean(rvcDef.skip_backing);
  }else{
    const refSel=$('song-learn-ref-voice');
    refVoice=String(refSel?.value||'').trim();
    const refFileId=refSel?.selectedOptions?.[0]?.dataset?.fileId||'';
    if(refVoice){
      payload.ref_voice=refVoice;
      if(refFileId)payload.ref_audio_file_id=refFileId;
    }
    const rawSteps=String($('song-learn-svc-steps')?.value??'').trim();
    if(rawSteps!==''){
      const steps=Number(rawSteps);
      if(!Number.isInteger(steps)||steps<10||steps>100)throw Error('SVC 扩散推理步数 svc_steps 须为 10～100 的整数');
      payload.svc_steps=steps;
    }
  }
  let job;
  try{job=await api('songs/learn','POST',payload);}
  catch(err){if(err?.name==='AbortError')throw err;throw Error(mapSongError(err));}
  const jobId=job?.id||job?.job_id||'—';
  showSongLearnResult(job,title,inboxFilename,pitch,{engine,refVoice,modelName});
  clearSongLearnForm();
  notice('已提交学歌任务「'+title+'」（'+(songEngineShortLabels[engine]||engine)+' · 作业 '+jobId+'），可在「Colab 云端算力」查看作业进度');
  await App.views.songs();
});
$('song-file').addEventListener('change',e=>{try{setSelectedSongFile(e.target.files?.[0]||null);}catch(err){e.target.value='';notice(err.message,true);}});
$('song-clear-file').addEventListener('click',()=>{$('song-file').value='';setSelectedSongFile(null);});
$('song-dropzone').addEventListener('click',()=>$('song-file').click());
$('song-dropzone').addEventListener('keydown',e=>{if(e.key==='Enter'||e.key===' '){e.preventDefault();$('song-file').click();}});
$('song-dropzone').addEventListener('dragover',e=>{e.preventDefault();$('song-dropzone').classList.add('drag');});
$('song-dropzone').addEventListener('dragleave',()=>$('song-dropzone').classList.remove('drag'));
$('song-dropzone').addEventListener('drop',e=>{e.preventDefault();$('song-dropzone').classList.remove('drag');try{setSelectedSongFile(e.dataTransfer?.files?.[0]||null);}catch(err){notice(err.message,true);}});
bindFormSubmit('song-upload',async()=>{
  const file=songsState.selectedFile||$('song-file').files?.[0];
  if(!file)throw Error('请先选择或拖入音频文件');
  const title=$('song-title').value.trim();
  if(!title)throw Error('请填写歌名（1～60字）');
  const startSec=Number($('song-start').value||'0');
  const durSec=Number($('song-duration').value||'50');
  if(!Number.isFinite(startSec)||startSec<0||startSec>600)throw Error('起始秒数须在 0～600 之间');
  if(!Number.isFinite(durSec)||durSec<5||durSec>58)throw Error('截取时长须在 5～58 秒之间');
  await App.actions.songRequest('/upload','POST',file,{
    'X-Song-Title':encodeURIComponent(title),
    'X-Song-Artist':encodeURIComponent($('song-artist').value.trim()),
    'X-Song-Tags':encodeURIComponent($('song-tags').value.trim()),
    'X-Song-Filename':encodeURIComponent(file.name),
    'X-Song-Start':String(startSec),
    'X-Song-Duration':String(durSec),
  });
  $('song-file').value='';setSelectedSongFile(null);
  $('song-title').value='';$('song-artist').value='';$('song-tags').value='';
  notice('已上传并切片入库：'+title);
  await App.views.songs();
});

$('song-finder-clear')?.addEventListener('click',()=>{
  if($('song-finder-query'))$('song-finder-query').value='';
  if($('song-finder-artist'))$('song-finder-artist').value='';
  text('song-finder-meta','');
  $('song-finder-results')?.replaceChildren();
});
bindFormSubmit('song-finder-form',async()=>{
  const query=$('song-finder-query').value.trim();
  if(!query)throw Error('请先输入歌名或关键词');
  const artist=$('song-finder-artist').value.trim();
  const strategy=$('song-finder-strategy').value||'auto';
  let data;
  try{
    data=await api('songs/search-sources','POST',{query,artist,strategy,limit:6});
  }catch(err){
    if(err?.name==='AbortError')throw err;
    throw Error(mapSongError(err));
  }
  renderSongFinderResults(data,query,artist);
});

syncSongLearnEngineFields();
trackDirty('song-storage-form','歌单云盘目录');

onLogout(()=>{
  songsState.storageGen++;
  clearSongPreviews(true);
  songsState.selectedFile=null;
  songsState.pendingLearn=null;
  songsState.pendingRefVoice=null;
  songsState.lastStorage=null;
  songsState.defaultEngine='dual';
  songsState.rvcParamsTouched=false;
  songsState.currentRvcDefaults={...defaultRvcParams};
  clearSongLearnForm();
  $('song-learn-inbox').replaceChildren(selectOption('','不指定文件（使用下方自动检索）'));
  $('song-learn-ref-voice').replaceChildren(selectOption('','自动选用默认参考干声（hakimi_ref）'));
  $('song-learn-model').replaceChildren(selectOption('hakimi','hakimi（默认）'));
  $('song-learn-gpu').replaceChildren(selectOption('','默认 L4（自动回退 T4）'));
  $('song-learn-gpu').value='';
  $('song-ref-voice-file').value='';
  $('song-learn-result').hidden=true;
  $('song-learn-result').replaceChildren();
  $('song-drive-details').replaceChildren();
  $('song-inbox-table').replaceChildren();
  $('song-finder-pills')?.replaceChildren();
  $('song-finder-results')?.replaceChildren();
  if($('song-finder-query'))$('song-finder-query').value='';
  if($('song-finder-artist'))$('song-finder-artist').value='';
  if($('song-finder-strategy'))$('song-finder-strategy').value='auto';
  text('song-finder-status','');
  text('song-finder-meta','');
  $('song-drive-folder-id').value='';
  $('song-storage-save').disabled=true;
  $('song-storage-reset').disabled=true;
  text('song-storage-source','');
  text('song-ref-voice-hint','');
  text('song-file-name','未选择音频文件');
  text('song-prompt-count','当前已加载到 Prompt 的有效曲目：0');
});

Object.assign(App.views,{renderSongStorageBar,songStoragePills,renderSongCard,renderSongList,songs});
Object.assign(App.actions,{clearSongPreviews,setSelectedSongFile});
})(App);
