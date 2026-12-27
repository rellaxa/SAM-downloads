const $ = id => document.getElementById(id);
let appState = null;
let busy = false;
const pages = {
  overview:['Browse','Monitor Twitch, Kick, VK Video Live and W.TV, recording video and chat.'],
  channels:['Channels','Add Twitch, Kick, VK Video Live and W.TV channels, choose quality and configure automatic recording.'],
  library:['Archives','Recorded Twitch, Kick, VK Video Live and W.TV streams, video, chat and metadata.'],
  settings:['Settings','Application paths, archive directory and monitoring options.']
};
function esc(s){return String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));}
async function api(url, options={}){
  const response=await fetch(url,{headers:{'Content-Type':'application/json'},...options});
  const data=await response.json().catch(()=>({}));
  if(!response.ok) throw new Error(data.error||`HTTP ${response.status}`);
  return data;
}
function toast(message,error=false){const el=$('toast');el.textContent=message;el.classList.toggle('error',error);el.classList.add('show');clearTimeout(toast.timer);toast.timer=setTimeout(()=>el.classList.remove('show'),3800);}
function gotoPage(name){const wasSettings=$('page-settings').classList.contains('active');document.querySelectorAll('.page').forEach(x=>x.classList.toggle('active',x.id===`page-${name}`));document.querySelectorAll('.nav button').forEach(x=>x.classList.toggle('active',x.dataset.page===name));$('pageTitle').textContent=pages[name][0];$('pageSubtitle').textContent=pages[name][1];if(name==='settings'&&!wasSettings)fillSettings();}
document.querySelectorAll('.nav button').forEach(b=>b.addEventListener('click',()=>gotoPage(b.dataset.page)));
document.querySelectorAll('[data-goto]').forEach(b=>b.addEventListener('click',()=>gotoPage(b.dataset.goto)));
let channelSortDirection = 1;
const liveCardAnimationSeen = { channelTableWrap: new Set(), channelTableFull: new Set() };
const channelStatusRank = {recording:0,stopping:0,live:1,checking:2,offline:2,waiting:4,error:5,idle:6};
function channelStatusKey(row){
  if(row.stopping || row.status==='stopping') return 'stopping';
  if(row.recording || row.status==='recording') return 'recording';
  return row.status || 'idle';
}
function sortChannelRows(rows){
  return rows.slice().sort((a,b)=>{
    const rankA=channelStatusRank[channelStatusKey(a)]??7;
    const rankB=channelStatusRank[channelStatusKey(b)]??7;
    const difference=(rankA-rankB)*channelSortDirection;
    return difference || String(a.name||'').localeCompare(String(b.name||''));
  });
}

function fhdBadgeMarkup(){
  return '<span class="fhd-resolution-badge" title="Full HD · 1920×1080">FHD</span>';
}
function renderLiveDetail(value){
  const safe=esc(value||'');
  return safe.replace(/1920\s*[x×]\s*1080/gi,fhdBadgeMarkup());
}
function statusBadge(row){let key=channelStatusKey(row);const labels={recording:'RECORDING',stopping:'STOPPING',live:'LIVE',offline:'OFFLINE',checking:'CHECKING',error:'ERROR',idle:'NOT CHECKED',waiting:'WAITING'};return `<span class="status ${key}"><span class="dot ${key==='recording'||key==='live'?'green':key==='checking'||key==='waiting'||key==='stopping'?'yellow':key==='error'?'red':''}"></span>${labels[key]||key.toUpperCase()}</span>`;}
function canonicalQualityValue(value){
  const quality=String(value||'').trim();
  if(!quality||quality.toLowerCase()==='worst')return 'best';
  if(quality.toLowerCase()==='best')return 'best';
  const match=quality.match(/^(\d{2,4})p?(?:\d{2,3})?$/i);
  return match?`${Number(match[1])}p`:quality;
}
function formatQualityLabel(value){
  const canonical=canonicalQualityValue(value);
  return canonical.toLowerCase()==='best'?'Best':canonical;
}
function sortAvailableQualities(qualities){
  const unique=[],seen=new Set();
  (qualities||[]).forEach(raw=>{
    const value=String(raw).trim();
    if(!value||value.toLowerCase()==='worst')return;
    const canonical=canonicalQualityValue(value);
    const key=canonical.toLowerCase();
    if(!seen.has(key)){seen.add(key);unique.push(canonical);}
  });
  return unique.sort((a,b)=>{
    const al=a.toLowerCase(),bl=b.toLowerCase();
    if(al==='best')return bl==='best'?0:-1;
    if(bl==='best')return 1;
    const ap=Number((a.match(/^(\d{2,4})p$/i)||[])[1]||0);
    const bp=Number((b.match(/^(\d{2,4})p$/i)||[])[1]||0);
    if(ap&&bp)return bp-ap;
    if(ap)return -1;
    if(bp)return 1;
    return a.localeCompare(b);
  });
}
function resolveVisibleQuality(requested,available){
  const value=String(requested||'best').trim();
  if(value.toLowerCase()==='worst')return 'best';
  if(value==='best'||available.includes(value))return value;
  const match=value.match(/^(\d{2,4})(?:p(\d{2,3})?)?$/i);
  if(!match)return null;
  const wantedHeight=Number(match[1]),wantedFps=Number(match[2]||0);
  const parsed=available.map(name=>{const m=String(name).match(/^(\d{2,4})(?:p(\d{2,3})?)?$/i);return m?{name,height:Number(m[1]),fps:Number(m[2]||0)}:null;}).filter(Boolean);
  const same=parsed.filter(x=>x.height===wantedHeight);
  if(same.length){
    if(wantedFps){const exact=same.find(x=>x.fps===wantedFps);if(exact)return exact.name;}
    else {const plain=same.find(x=>x.fps===0);if(plain)return plain.name;}
    return same.sort((a,b)=>b.fps-a.fps)[0].name;
  }
  const lower=parsed.filter(x=>x.height<=wantedHeight).sort((a,b)=>b.height-a.height||b.fps-a.fps);
  return lower.length?lower[0].name:null;
}
function qualityOptionsForChannel(row){
  const saved=String(row.quality||'best');
  const rawAvailable=Array.isArray(row.qualities)?row.qualities:[];
  const available=sortAvailableQualities(rawAvailable);
  const live=!!(row.is_live||row.recording||row.status==='live');
  if(live&&rawAvailable.length){
    const effective=resolveVisibleQuality(saved,available);
    const choices=['best',...available.filter(x=>x.toLowerCase()!=='best')];
    let html=choices.map(q=>`<option value="${esc(q)}" ${q===(effective||saved)?'selected':''}>${esc(formatQualityLabel(q))}</option>`).join('');
    if(!effective&&!choices.includes(saved))html+=`<option value="${esc(saved)}" selected disabled>${esc(formatQualityLabel(saved))} · unavailable</option>`;
    const title=effective&&effective!==saved?`Saved preference ${saved} is not available. Recording will use ${effective}.`:'Only qualities currently exposed by this live stream are listed.';
    return {html,title,disabled:false};
  }
  const offlineSaved=canonicalQualityValue(saved);
  const choices=['best'];
  if(offlineSaved!=='best')choices.push(offlineSaved);
  const html=choices.map(q=>`<option value="${esc(q)}" ${q===offlineSaved?'selected':''}>${q==='best'?formatQualityLabel(q):`${esc(formatQualityLabel(q))} · saved preference`}</option>`).join('');
  return {html,title:'Actual stream qualities will appear here after the channel is detected LIVE. The saved preference is retained while the stream is offline or not yet checked.',disabled:true};
}
function renderChannels(targetId,rows){
  const el=$(targetId);
  const activeElement=document.activeElement;
  if(activeElement && activeElement.matches && activeElement.matches('.quality-select') && el.contains(activeElement)){
    // Do not rebuild this table while its native quality menu is focused/open.
    // The periodic 3-second refresh would otherwise destroy the select element.
    el.dataset.pendingQualityRefresh='1';
    return;
  }
  const platforms=[
    {key:'twitch',label:'TWITCH',host:'twitch.tv',icon:'<img class="platform-favicon" decoding="async" referrerpolicy="no-referrer" src="https://www.twitch.tv/favicon.ico" alt="" onerror="this.style.display=&quot;none&quot;;this.nextElementSibling.style.display=&quot;grid&quot;"><span class="favicon-fallback">T</span>'},
    {key:'kick',label:'KICK',host:'kick.com',icon:'<img class="platform-favicon" decoding="async" referrerpolicy="no-referrer" src="https://kick.com/favicon.ico" alt="" onerror="this.style.display=&quot;none&quot;;this.nextElementSibling.style.display=&quot;grid&quot;"><span class="favicon-fallback">K</span>'},
    {key:'vk',label:'VK VIDEO LIVE',host:'live.vkvideo.ru',icon:'<img class="platform-favicon" decoding="async" referrerpolicy="no-referrer" src="https://live.vkvideo.ru/favicon.ico" alt="" onerror="this.style.display=&quot;none&quot;;this.nextElementSibling.style.display=&quot;grid&quot;"><span class="favicon-fallback vk">VK</span>'},
    {key:'wtv',label:'W.TV',host:'w.tv',icon:'<img class="platform-favicon" decoding="async" referrerpolicy="no-referrer" src="https://w.tv/favicon.ico" alt="" onerror="this.style.display=&quot;none&quot;;this.nextElementSibling.style.display=&quot;grid&quot;"><span class="favicon-fallback">W</span>'}
  ];
  const body=platforms.map(platform=>{
    const groupRows=sortChannelRows(rows.filter(row=>(row.platform||'kick')===platform.key));
    const count=groupRows.length;
    const divider=`<tr class="platform-divider"><td colspan="5"><span class="platform-label">${platform.icon}<span>${platform.label}</span></span><span class="platform-count">${count} ${count===1?'channel':'channels'}</span></td></tr>`;
    if(!count) return `${divider}<tr><td colspan="5" class="platform-empty">No ${platform.label} channels yet.</td></tr>`;
    return divider+groupRows.map(r=>{
      const ref=r.ref||`${platform.key}:${r.name}`;
      const checkedAt=r.last_checked?new Date(r.last_checked):null;
      const checkedClock=checkedAt?checkedAt.toLocaleTimeString('en-GB',{hour:'2-digit',minute:'2-digit'}):'--:--';
      const checkedTitle=checkedAt?`Checked: ${checkedAt.toLocaleString('en-GB')}`:'Waiting for check';
      return `<tr>
        <td class="channel-cell"><div class="channel-identity">${r.avatar_url?`<img class="streamer-avatar" src="${esc(r.avatar_url)}" alt="" loading="lazy" decoding="async" referrerpolicy="no-referrer" onerror="this.style.display='none';this.nextElementSibling.style.display='grid'">`:''}<span class="streamer-avatar-fallback" style="${r.avatar_url?'':'display:grid'}">${esc(String(r.name||'?').slice(0,1).toUpperCase())}</span><a class="channel-name channel-name-link" title="Open ${esc(r.name)} on ${platform.label}" href="https://${platform.host}/${encodeURIComponent(r.name)}" target="_blank" rel="noreferrer">${esc(r.name)}</a></div></td>
        <td class="status-cell"><div class="status-line">${statusBadge(r)}<span class="status-detail small muted" title="${esc(checkedTitle)}" aria-label="${esc(checkedTitle)}">${checkedClock}</span></div>${r.last_error?`<span class="status-detail small" title="${esc(r.last_error)}" style="color:#ff9da5">${esc(r.last_error)}</span>`:''}</td>
        <td class="quality-cell">${(()=>{const q=qualityOptionsForChannel(r);return `<select class="quality-select" data-quality="${esc(ref)}" title="${esc(q.title)}" ${q.disabled?'disabled':''}>${q.html}</select>`;})()}</td>
        <td><div class="channel-toggles"><label class="auto-toggle auto-toggle-auto"><input type="checkbox" data-auto="${esc(ref)}" ${r.auto_record?'checked':''}><span class="toggle-track" aria-hidden="true"></span><span class="toggle-label">Auto</span></label></div></td>
        <td><div class="row-actions"><span class="primary-action-slot">${r.recording?`<button class="action-button stop-action" data-stop="${esc(ref)}" title="Stop the current recording"><span class="stop-glyph" aria-hidden="true"><svg viewBox="0 0 20 20"><rect x="6" y="6" width="8" height="8" rx="1.4" fill="currentColor"/></svg></span><span>STOP</span></button>`:r.stopping?`<span class="status stopping">⏳ Stopping…</span>`:(r.is_live||r.status==='live')?`<button class="action-button record-action" data-start="${esc(ref)}" title="Start recording"><span class="rec-mark" aria-hidden="true"></span><span>REC</span></button>`:''}</span><span class="utility-actions"><button class="action-button remove-action" data-remove="${esc(ref)}" title="Remove channel" aria-label="Remove channel"><svg class="action-icon" viewBox="0 0 20 20" fill="none" aria-hidden="true"><path d="M4.6 6h10.8M8 6V4.2h4V6m-5.8 0 .7 10h6.2l.7-10M8.5 8.5v5M11.5 8.5v5" stroke="currentColor" stroke-width="1.55" stroke-linecap="round" stroke-linejoin="round"/></svg></button></span></div></td>
      </tr>`;
    }).join('');
  }).join('');
  el.innerHTML=`<div class="table-wrap"><table class="channel-table"><colgroup><col class="col-channel"><col class="col-status"><col class="col-quality"><col class="col-auto"><col class="col-actions"></colgroup><thead><tr><th class="channel-heading">Channel</th><th class="status-heading"><span class="status-heading-control"><button type="button" class="status-sort" aria-label="Sort by status"><span class="status-sort-label">Status</span><svg class="sort-arrow ${channelSortDirection===1?'':'desc'}" viewBox="0 0 16 16" aria-hidden="true"><path d="M3.5 6l4.5 4 4.5-4" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/></svg></button></span></th><th class="quality-heading">Quality</th><th>Auto record</th><th class="actions-heading"><span class="actions-heading-label">Actions</span></th></tr></thead><tbody>${body}</tbody></table></div>`;
  el.querySelector('.status-sort')?.addEventListener('click',()=>{
    channelSortDirection*=-1;
    if(appState){renderChannels('channelTableWrap',appState.channels);renderChannels('channelTableFull',appState.channels);}
  });
  el.querySelectorAll('[data-quality]').forEach(x=>{
    x.addEventListener('change',()=>updateChannel(x.dataset.quality,{quality:x.value}));
    x.addEventListener('blur',()=>{
      if(el.dataset.pendingQualityRefresh==='1'){
        delete el.dataset.pendingQualityRefresh;
        requestAnimationFrame(()=>{if(appState)renderChannels(targetId,appState.channels||[]);});
      }
    });
  });
  el.querySelectorAll('[data-auto]').forEach(x=>x.addEventListener('change',()=>updateChannel(x.dataset.auto,{auto_record:x.checked})));
  el.querySelectorAll('[data-start]').forEach(x=>x.addEventListener('click',()=>recordAction(x.dataset.start,'start')));
  el.querySelectorAll('[data-stop]').forEach(x=>x.addEventListener('click',()=>recordAction(x.dataset.stop,'stop')));
  el.querySelectorAll('[data-remove]').forEach(x=>x.addEventListener('click',()=>removeChannel(x.dataset.remove)));
}
async function updateChannel(name,payload){
  try{
    const result=await api(`/api/channels/${encodeURIComponent(name)}`,{method:'POST',body:JSON.stringify(payload)});
    if(Object.prototype.hasOwnProperty.call(payload,'auto_record')){
      if(payload.auto_record){
        toast(result.monitoring_started?'Auto record enabled. Monitoring started; checking the stream now.':'Auto record enabled. An immediate channel check has been queued.');
      }else{
        toast('Auto record disabled.');
      }
    }
    await refresh();
  }catch(e){toast(e.message,true);}
}
async function recordAction(name,action){try{const result=await api(`/api/channels/${encodeURIComponent(name)}/${action}`,{method:'POST',body:'{}'});toast(result.message||'Done');await refresh();}catch(e){toast(e.message,true);}}
async function removeChannel(name){if(!confirm(`Remove ${name} from the monitoring list? Existing archives will be kept.`))return;try{await api(`/api/channels/${encodeURIComponent(name)}`,{method:'DELETE'});toast(`Channel ${name} was removed from the list.`);await refresh();}catch(e){toast(e.message,true);}}
function mergeDuration(seconds){const value=Math.max(0,Math.floor(Number(seconds)||0));const h=Math.floor(value/3600),m=Math.floor((value%3600)/60),s=value%60;return h?`${h}:${String(m).padStart(2,'0')}:${String(s).padStart(2,'0')}`:`${m}:${String(s).padStart(2,'0')}`;}
function openMergeModal(){ $('mergeModal').classList.add('open'); }
function closeMergeModal(){ $('mergeModal').classList.remove('open'); }
async function findMergeGroups(){
  const button=$('findMergeGroups');if(!button)return;button.disabled=true;button.innerHTML='<span class="merge-trigger-icon" aria-hidden="true">…</span><span>Searching</span>';
  try{
    const result=await api('/api/archive/merge-suggestions',{method:'POST',body:'{}'});
    const groups=result.groups||[];const host=$('mergeSuggestionsList');
    if(!groups.length){host.innerHTML='<div class="empty"><strong>No matching groups found</strong>Completed MP4 recordings with the same channel, title and date, and no more than two hours between parts, will appear here.</div>';}
    else host.innerHTML=groups.map((g,index)=>`<section class="merge-group" data-merge-group-index="${index}" style="border:1px solid #303c4a;border-radius:11px;padding:13px;margin:10px 0;background:#111820">
      <div style="display:flex;justify-content:space-between;gap:12px;align-items:flex-start"><div><b>${esc(g.title)}</b><div class="small muted">${esc(g.platform)} · ${esc(g.channel)} · ${esc(g.date)}</div></div><span class="status recording">${g.parts.length} PARTS</span></div>
      <div style="display:grid;gap:7px;margin-top:12px">${g.parts.map((part,i)=>`<label class="checkbox-line" style="align-items:flex-start;padding:8px 9px;border-radius:8px;background:#1a222c"><input type="checkbox" data-merge-key="${esc(part.key)}" checked style="margin-top:2px;flex:0 0 16px"><span style="min-width:0;flex:1"><b>Part ${i+1}</b> · ${esc(part.folder)}<span class="small muted" style="display:block">${esc(part.duration)} · ${esc(part.video_size||'')} · ${Number(part.messages||0).toLocaleString('en-US')} messages</span></span></label>`).join('')}</div>
      <div style="display:flex;justify-content:space-between;align-items:center;gap:10px;margin-top:12px"><span class="small muted">Total video: ${mergeDuration(g.total_duration_seconds)}</span><button class="primary" data-merge-group="${index}">Merge this group</button></div>
    </section>`).join('');
    openMergeModal();
  }catch(e){toast(e.message,true);}finally{const currentButton=$('findMergeGroups');if(currentButton){currentButton.disabled=false;currentButton.innerHTML='<span class="merge-trigger-icon" aria-hidden="true">⇄</span><span>Merge</span>';}}
}
$('closeMergeModal').addEventListener('click',closeMergeModal);
$('mergeModal').addEventListener('click',e=>{if(e.target===$('mergeModal'))closeMergeModal();});
$('mergeSuggestionsList').addEventListener('click',async e=>{
  const button=e.target.closest('[data-merge-group]');if(!button)return;
  const group=button.closest('.merge-group');const keys=[...group.querySelectorAll('[data-merge-key]:checked')].map(x=>x.dataset.mergeKey);
  if(keys.length<2){toast('Select at least two recording parts.',true);return;}
  button.disabled=true;button.textContent='Merging…';
  try{const result=await api('/api/archive/merge',{method:'POST',body:JSON.stringify({keys})});closeMergeModal();toast(result.message||'Recordings merged.');await refresh();}
  catch(err){button.disabled=false;button.textContent='Merge this group';toast(err.message,true);}
});

function createSavedRecordingsHeading(){
  const heading=document.createElement('div');heading.className='archive-group-heading';
  const label=document.createElement('span');label.textContent='SAVED RECORDINGS';
  const button=document.createElement('button');button.type='button';button.id='findMergeGroups';
  button.className='archive-merge-trigger';button.title='Find recordings that may belong to one stream';
  button.innerHTML='<span class="merge-trigger-icon" aria-hidden="true">⇄</span><span>Merge</span>';
  button.addEventListener('click',findMergeGroups);
  heading.append(label,button);return heading;
}
function renderArchives(targetId,items){
  const el=$(targetId);
  const previousSavedScrollTop=targetId==='recentArchives'?(el.querySelector('.archive-group-saved .archive-group-items')?.scrollTop||0):0;
  if(!items.length){
    if(targetId!=='recentArchives'){el.innerHTML='<div class="empty"><strong>No saved archives yet</strong>Completed recordings will appear here.</div>';return;}
    el.replaceChildren();
    const group=document.createElement('div');group.className='archive-group archive-group-saved';
    const heading=createSavedRecordingsHeading();
    const list=document.createElement('div');list.className='archive-group-items';
    list.innerHTML='<div class="empty"><strong>No saved archives yet</strong>Completed recordings will appear here.</div>' ;
    group.append(heading,list);el.append(group);return;
  }
  el.innerHTML=items.map(a=>{
    const platform=a.platform||'kick';
    const platformMeta={
      kick:{label:'Kick',src:'https://kick.com/favicon.ico',fallback:'K'},
      twitch:{label:'Twitch',src:'https://www.twitch.tv/favicon.ico',fallback:'T'},
      wtv:{label:'W.TV',src:'https://w.tv/favicon.ico',fallback:'W'},
      vk:{label:'VK Video Live',src:'https://live.vkvideo.ru/favicon.ico',fallback:'VK'}
    }[platform]||{label:'Kick',src:'https://kick.com/favicon.ico',fallback:'K'};
    const platformIcon=`<span class="archive-platform-mark" title="${esc(platformMeta.label)}"><img class="archive-platform-icon" src="${platformMeta.src}" alt="" loading="lazy" decoding="async" referrerpolicy="no-referrer" onerror="this.style.display='none';this.nextElementSibling.style.display='grid'"><span class="archive-platform-fallback ${platform==='vk'?'vk':''}">${platformMeta.fallback}</span></span>`;
    const avatarUrl=String(a.avatar_url||'').trim();
    const avatarInitial=esc(String(a.channel||'?').trim().slice(0,1).toUpperCase()||'?');
    const active=!!(a.recording||a.stopping);
    const archiveAvatarVisual=`<div class="archive-avatar-wrap">${avatarUrl?`<img class="archive-avatar" src="${esc(avatarUrl)}" alt="" loading="lazy" decoding="async" referrerpolicy="no-referrer" onerror="this.style.display='none';this.nextElementSibling.style.display='grid'"><span class="archive-avatar-fallback">${avatarInitial}</span>`:`<span class="archive-avatar-fallback" style="display:grid">${avatarInitial}</span>`}</div>`;
    const archiveAvatar=a.stream_url
      ? `<a class="archive-avatar-link" href="${esc(a.stream_url)}" target="_blank" rel="noopener noreferrer" title="Open ${esc(a.channel)} on ${esc(platformMeta.label)}" aria-label="Open ${esc(a.channel)} on ${esc(platformMeta.label)}">${archiveAvatarVisual}<span class="avatar-link-mark" aria-hidden="true">↗</span></a>`
      : archiveAvatarVisual;
    const title=a.title||'Stream title unavailable';
    const hasPlayable=a.video_name==='video.mp4';
    const isTs=a.video_name==='video.ts';
    const playIcon=`<svg viewBox="0 0 20 20" aria-hidden="true"><path d="M7 4.8v10.4c0 .6.65.96 1.17.64l8-5.2a.76.76 0 0 0 0-1.28l-8-5.2A.76.76 0 0 0 7 4.8Z" fill="currentColor"/></svg>`;
    const resolutionIcon=`<svg viewBox="0 0 18 18" aria-hidden="true"><rect x="2" y="3" width="14" height="9.5" rx="1.7" fill="none" stroke="currentColor" stroke-width="1.45"/><path d="M6.5 15h5M9 12.8V15" fill="none" stroke="currentColor" stroke-width="1.35" stroke-linecap="round"/></svg>`;
    const folderIcon=`<svg viewBox="0 0 20 20" fill="none" aria-hidden="true"><path d="M2.8 6a1.7 1.7 0 0 1 1.7-1.7h4l1.7 1.8h5.3A1.7 1.7 0 0 1 17.2 7.8v6.3a1.7 1.7 0 0 1-1.7 1.7H4.5a1.7 1.7 0 0 1-1.7-1.7V6Z" stroke="currentColor" stroke-width="1.5" stroke-linejoin="round"/><path d="M2.9 8.1h14" stroke="currentColor" stroke-width="1.5"/></svg>`;
    const trashIcon=`<svg viewBox="0 0 20 20" fill="none" aria-hidden="true"><path d="M4.6 6h10.8M8 6V4.2h4V6m-5.8 0 .7 10h6.2l.7-10M8.5 8.5v5M11.5 8.5v5" stroke="currentColor" stroke-width="1.55" stroke-linecap="round" stroke-linejoin="round"/></svg>`;
    const stopIcon=`<svg viewBox="0 0 20 20" aria-hidden="true"><rect x="5.5" y="5.5" width="9" height="9" rx="1.5" fill="currentColor"/></svg>`;
    // Prefer the measured output dimensions. A requested "best" profile does not
    // imply FHD: the selected rendition can still be 720p or lower.
    const actualHeight=Number(a.height)||0;
    const requestedHeightMatch=String(a.quality||'').match(/(\d{3,4})p/i);
    const qualityHeight=actualHeight || (requestedHeightMatch?Number(requestedHeightMatch[1]):0);
    const qualityLabel=qualityHeight>=2160?'4K':qualityHeight>=1440?'2K':qualityHeight>=1080?'FHD':qualityHeight>=720?'HD':'';
    const resolutionMark=qualityLabel?`<span class="play-resolution" title="${qualityLabel} resolution">${resolutionIcon}<b>${qualityLabel}</b></span>`:'';
    const mainAction=active
      ? (a.live_ready
        ? `<button class="archive-action play-action" data-live-play="${esc(a.key)}" title="Play the local DVR: seek backwards or return to live">${playIcon}<span>Play</span>${resolutionMark}</button>`
        : `<button class="archive-action play-action" disabled title="DVR is preparing: waiting for the first HLS segment">${playIcon}<span>Preparing</span>${resolutionMark}</button>`)
      : hasPlayable
        ? `<button class="archive-action play-action" data-play="${esc(a.key)}" title="Play this recording">${playIcon}<span>Play</span>${resolutionMark}</button>`
        : isTs&&a.completed&&Number(a.video_size_bytes||0)>=1048576
          ? `<button class="archive-action remux-action" data-remux="${esc(a.key)}" title="Create an MP4 copy without re-encoding">⇄<span>Create MP4</span></button>`
          : `<button class="archive-action play-action" disabled title="Video is not available yet">${playIcon}<span>${a.completed?'No video':'Preparing'}</span></button>`;
    const stopAction=active
      ? (a.stopping
        ? `<button class="archive-action archive-stop-action" disabled title="Recording is stopping">${stopIcon}<span>Stopping</span></button>`
        : `<button class="archive-action archive-stop-action" data-live-stop="${esc(a.channel_ref||'')}" title="Stop this recording">${stopIcon}<span>Stop</span></button>`)
      : '';
    const sourceAction=`<button class="archive-action folder-action" data-source="${esc(a.key)}" title="Open the recording folder in File Explorer">${folderIcon}<span>Folder</span></button>`;
    const deleteAction=active
      ? ''
      : `<button class="archive-action delete-action archive-delete" data-delete="${esc(a.key)}" title="Delete archive without an additional confirmation">${trashIcon}<span>Delete</span></button>`;
    const duration=active?formatDuration(a.elapsed_seconds||0):a.duration?formatDuration(a.duration):'';
    const videoSize=esc(a.video_size||a.size||'0 B');
    const messageCount=`${Number(a.messages||0).toLocaleString('en-US')} messages`;
    const started=formatArchiveDate(a.started);
    const liveDetails=`<div class="archive-meta">${videoSize} · ${messageCount} · ${started}</div>`;
    const durationMarkup=duration
      ? `<span class="archive-live-duration ${active?'':'completed-duration'}" title="${active?'Recording duration':'Video duration'}">${duration}</span>`
      : '';
    return `<div class="archive-card ${active?'archive-active':''}">
      ${archiveAvatar}
      <div class="archive-info">
        <div class="archive-title-line"><div class="archive-title" title="${esc(title)}">${esc(title)}</div>${durationMarkup}</div>
        <div class="archive-subtitle ${active?'archive-subtitle-active':''}">
          <div class="archive-subtitle-main">${platformIcon}<b>${esc(a.channel)}</b></div>
          ${active?`<span class="archive-live-status ${a.stopping?'stopping':''}">${a.stopping?'STOPPING':'● LIVE · RECORDING'}</span>`:''}
        </div>
        ${liveDetails}
      </div>
      <div class="archive-actions">${mainAction}${sourceAction}${stopAction}${deleteAction}</div>
    </div>`;
  }).join('');
  if(targetId==='recentArchives'){
    const activeCards=[...el.querySelectorAll('.archive-card.archive-active')];
    const savedCards=[...el.querySelectorAll('.archive-card:not(.archive-active)')];
    el.replaceChildren();
    const addGroup=(cards,label,kind)=>{
      if(!cards.length&&kind!=='saved')return;
      const group=document.createElement('div');group.className=`archive-group archive-group-${kind}`;
      const heading=kind==='saved'?createSavedRecordingsHeading():document.createElement('div');
      if(kind!=='saved'){heading.className='archive-group-heading';heading.textContent=label;}
      if(kind==='saved'){
        const items=document.createElement('div');items.className='archive-group-items';
        if(cards.length)items.append(...cards);
        else items.innerHTML='<div class="empty"><strong>No saved archives yet</strong>Completed recordings will appear here.</div>';
        items.scrollTop=previousSavedScrollTop;
        group.append(heading,items);
      }else group.append(heading,...cards);
      el.append(group);
    };
    addGroup(activeCards,'LIVE RECORDINGS','live');
    addGroup(savedCards,'SAVED RECORDINGS','saved');
    const savedList=el.querySelector('.archive-group-saved .archive-group-items');
    if(savedList)savedList.scrollTop=previousSavedScrollTop;
  }
  el.querySelectorAll('[data-play]').forEach(b=>b.addEventListener('click',()=>window.open(`/player?archive=${encodeURIComponent(b.dataset.play)}`,'_blank')));
  el.querySelectorAll('[data-live-play]').forEach(b=>b.addEventListener('click',()=>window.open(`/player?live=${encodeURIComponent(b.dataset.livePlay)}`,'_blank')));
  el.querySelectorAll('[data-live-stop]').forEach(b=>b.addEventListener('click',()=>recordAction(b.dataset.liveStop,'stop')));
  el.querySelectorAll('[data-source]').forEach(b=>b.addEventListener('click',async()=>{
    b.disabled=true;
    try{const result=await api(`/api/archive/${encodeURIComponent(b.dataset.source)}/open-source`,{method:'POST',body:'{}'});toast(result.message||'Opening recording folder.');}
    catch(e){toast(e.message,true);}
    finally{b.disabled=false;}
  }));
  el.querySelectorAll('[data-remux]').forEach(b=>b.addEventListener('click',async()=>{b.disabled=true;b.textContent='Creating…';try{const result=await api(`/api/archive/${encodeURIComponent(b.dataset.remux)}/remux`,{method:'POST',body:'{}'});toast(result.message);await refresh();}catch(e){b.disabled=false;b.textContent='⇄ Create MP4';toast(e.message,true);}}));
  el.querySelectorAll('[data-delete]').forEach(b=>b.addEventListener('click',async()=>{const key=b.dataset.delete;b.disabled=true;try{const result=await api(`/api/archive/${encodeURIComponent(key)}`,{method:'DELETE'});toast(result.message||'Archive deleted.');await refresh();}catch(e){b.disabled=false;toast(e.message,true);}}));
}
function formatArchiveDate(value){if(!value)return 'Date unknown';const d=new Date(value);if(Number.isNaN(d.getTime()))return 'Date unknown';const pad=n=>String(n).padStart(2,'0');return `${pad(d.getDate())}.${pad(d.getMonth()+1)}.${String(d.getFullYear()).slice(-2)}`;}
function formatDuration(s){s=Math.max(0,Math.floor(Number(s)||0));return `${Math.floor(s/3600).toString().padStart(2,'0')}:${Math.floor(s%3600/60).toString().padStart(2,'0')}:${(s%60).toString().padStart(2,'0')}`;}
function formatBytes(value){let n=Math.max(0,Number(value)||0);if(n<1024)return `${Math.round(n)} B`;const units=['KB','MB','GB','TB'];let i=-1;do{n/=1024;i++;}while(n>=1024&&i<units.length-1);return `${n.toFixed(n>=100?0:n>=10?1:2)} ${units[i]}`;}
function renderDisk(disk){
  const badge=$('diskStatusBadge'),free=$('diskFreeValue'),total=$('diskTotalValue'),path=$('diskPath'),bar=$('diskUsedBar'),usage=$('diskUsageText'),volume=$('diskVolume'),note=$('diskNote');
  const meter=bar?.parentElement;
  if(disk?.ok){
    const level=disk.level||'good';
    free.textContent=`${disk.free} free`;total.textContent=`of ${disk.total}`;
    path.textContent=`Archive folder: ${disk.archive_root||'—'}`;
    badge.textContent=disk.label||'Storage available';badge.className=`health-badge ${level}`;
    bar.style.width=`${Math.max(0,Math.min(100,Number(disk.used_percent)||0))}%`;bar.className=`disk-fill ${level==='warning'?'warn':level==='critical'?'critical':''}`;
    usage.textContent=`${disk.used_percent}% used`;volume.textContent=disk.volume||'';
    note.textContent=disk.note||'Read-only storage monitor. Recording will not be stopped automatically.';
    meter?.setAttribute('aria-valuenow',String(disk.used_percent||0));
  }else{
    free.textContent='Unavailable';total.textContent='';path.textContent=`Archive folder: ${disk?.archive_root||'—'}`;
    badge.textContent='Disk info unavailable';badge.className='health-badge warn';bar.style.width='0%';bar.className='disk-fill';
    usage.textContent=disk?.error||'Could not read free space';volume.textContent='';note.textContent=disk?.note||'Disk monitoring is read-only.';
    meter?.setAttribute('aria-valuenow','0');
  }
}
function renderTools(targetId,tools){const names={streamlink:'Streamlink',chat_downloader:'Chat Downloader',chrome:'Google Chrome',ffmpeg:'FFmpeg',ffprobe:'FFprobe'};$(targetId).innerHTML=Object.entries(tools).map(([k,v])=>`<div class="tool-row"><div><div class="tool-name">${names[k]||k}</div><div class="tool-path">${esc(v.path||'Path not set')}</div></div>${v.ok?'<span class="status recording">FOUND</span>':'<span class="status error">NOT FOUND</span>'}</div>`).join('');}
function renderLogs(lines){$('logList').innerHTML=lines.length?lines.slice().reverse().map(x=>`<div class="log-line"><b>${esc(x.channel)}</b> ${esc(x.line)}</div>`).join(''):'<div class="empty">No recent activity.</div>';}
const logDisclosure=$('logDisclosure');const logPanelBody=$('logPanelBody');logDisclosure.addEventListener('click',()=>{const expanded=logDisclosure.getAttribute('aria-expanded')==='true';logDisclosure.setAttribute('aria-expanded',String(!expanded));logPanelBody.hidden=expanded;});
function renderReyohohoTest(result){
  const out=$('reyoTestResult');
  const details=$('reyoAttemptDetails');
  if(!result){
    out.textContent='Click “Save & test server” to check the selected server without relying on a live Twitch channel. This checks host reachability only, not Twitch HLS or video quality.';
    out.style.color='var(--muted)';details.innerHTML='';return;
  }
  const selected=result.selected_proxy||$('sReyoProxy').value;
  if(!result.ok){
    out.textContent=`Primary server ${selected} could not be reached. ${result.error||'No DNS/TLS/HTTP response was received.'} Automatic failover to the other ReYohoho servers remains enabled for actual Twitch HLS requests.`;
    out.style.color='#ff9aa5';
  }else{
    out.textContent=`Primary server ${selected} is reachable over HTTPS (HTTP ${result.http_status}). Other ReYohoho servers will be tried automatically if this one fails during recording. This check does not validate the Twitch token, HLS access or available quality; those are checked during Twitch LIVE detection and again when recording starts.`;
    out.style.color='#72e0b3';
  }
  details.innerHTML=(result.attempts||[]).map(x=>`<div class="small muted">${esc(x.proxy)} · ${x.ok?'Host responded':`Failed: ${esc(x.reason||'Unknown error')}`}${x.reason&&x.ok?` · ${esc(x.reason)}`:''}</div>`).join('');
}
function fillSettings(){if(!appState)return;const s=appState.settings;$('sArchiveRoot').value=s.archive_root||'';$('sStreamlink').value=s.streamlink_path||'';$('sChat').value=s.chat_downloader_path||'';$('sChrome').value=s.chrome_path||'';$('sFfmpeg').value=s.ffmpeg_path||'';$('sFfprobe').value=s.ffprobe_path||'';$('sPoll').value=s.poll_seconds||45;$('sMaxRecord').value=s.max_parallel_recordings||2;$('sMaxChecks').value=s.max_parallel_checks||3;$('sQuality').value=canonicalQualityValue(s.default_quality||'best');$('sRemux').checked=!!s.auto_remux_mp4;$('sReyoProxy').value=s.reyohoho_proxy||'proxy5';$('sReyoConsent').checked=!!s.reyohoho_consent&&!!s.reyohoho_enabled;$('saveReyohoho').textContent=$('sReyoConsent').checked?'Save & test server':'Save & disable';$('reyoTokenStatus').textContent=s.reyohoho_token_set?(s.reyohoho_enabled?'Token saved · ReYohoho enabled':'Token saved · ReYohoho disabled'):'No token saved';$('sReyoToken').placeholder=s.reyohoho_token_set?'Token already saved; leave blank to keep it':'Paste Twitch auth-token';renderReyohohoTest(s.reyohoho_last_test);renderTools('settingsTools',appState.tools);}
async function refresh(){if(busy)return;busy=true;try{appState=await api('/api/state');const rows=appState.channels;const live=rows.filter(x=>x.is_live||x.recording||x.status==='live').length;const rec=rows.filter(x=>x.recording).length;const archives=appState.archives||[];$('channelCountStat').textContent=rows.length;$('liveCountStat').textContent=live;$('recordingCountStat').textContent=rec;$('archiveCountStat').textContent=archives.length+(archives.length>=100?'+':'');
  const mon=$('monitorState');mon.innerHTML=appState.monitoring?'<span class="dot green"></span>Monitoring is active':'<span class="dot"></span>Monitoring is off';const monitorButton=$('monitorToggle');monitorButton.classList.toggle('is-running',appState.monitoring);monitorButton.querySelector('.monitor-toggle-icon').textContent=appState.monitoring?'■':'▶';monitorButton.querySelector('.monitor-toggle-label').textContent=appState.monitoring?'Stop monitoring':'Start monitoring';mon.classList.toggle('is-running',appState.monitoring);
  renderDisk(appState.disk);renderChannels('channelTableWrap',rows);renderChannels('channelTableFull',rows);renderArchives('recentArchives',archives);renderArchives('allArchives',filterArchives(archives));renderLogs(appState.logs||[]);if($('page-settings').classList.contains('active'))renderTools('settingsTools',appState.tools);
} catch(e){toast(e.message,true);}finally{busy=false;}}
function filterArchives(items){const q=$('archiveSearch').value.trim().toLowerCase();return q?items.filter(a=>[a.channel,a.folder,a.title,a.category,a.platform,a.platform_label].some(v=>String(v||'').toLowerCase().includes(q))):items;}
$('archiveSearch').addEventListener('input',()=>{if(appState)renderArchives('allArchives',filterArchives(appState.archives||[]));});
$('refreshBtn').addEventListener('click',refresh);
$('addChannel').addEventListener('click',async()=>{const name=$('newChannel').value.trim();const platform=$('newPlatform').value;const quality=$('newQuality').value;if(!name){toast('Enter a channel name.',true);return;}try{await api('/api/channels',{method:'POST',body:JSON.stringify({platform,name,quality,auto_record:false})});$('newChannel').value='';toast(`${({twitch:'Twitch',kick:'Kick',vk:'VK Video Live',wtv:'W.TV'}[platform]||'Kick')} channel added. Enable Auto record if needed.`);await refresh();}catch(e){toast(e.message,true);}});
$('newPlatform').addEventListener('change',()=>{$('newChannel').placeholder=({kick:'name or https://kick.com/channel',twitch:'name or https://twitch.tv/channel',wtv:'name or https://w.tv/channel',vk:'name or https://live.vkvideo.ru/channel'}[$('newPlatform').value]||'channel name');});
$('newChannel').addEventListener('keydown',e=>{if(e.key==='Enter')$('addChannel').click();});
$('monitorToggle').addEventListener('click',async()=>{try{await api('/api/monitoring',{method:'POST',body:JSON.stringify({enabled:!appState?.monitoring})});await refresh();}catch(e){toast(e.message,true);}});
$('scanBtn').addEventListener('click',async()=>{try{await api('/api/scan',{method:'POST',body:'{}'});toast('Check queued. Results will appear after Streamlink responds.');}catch(e){toast(e.message,true);}});
document.querySelectorAll('[data-browse]').forEach(button=>button.addEventListener('click',async()=>{
  const field=button.dataset.browse;
  const oldText=button.textContent;
  button.disabled=true;button.textContent='Opening…';
  try{
    const result=await api('/api/browse',{method:'POST',body:JSON.stringify({field})});
    if(result.cancelled)return;
    const inputByField={archive_root:'sArchiveRoot',streamlink_path:'sStreamlink',chat_downloader_path:'sChat',chrome_path:'sChrome',ffmpeg_path:'sFfmpeg',ffprobe_path:'sFfprobe'};
    const input=$(inputByField[field]);
    if(input){input.value=result.path;input.dispatchEvent(new Event('input',{bubbles:true}));}
    toast('Path selected. Click “Save settings” to apply it.');
  }catch(e){toast(e.message,true);}
  finally{button.disabled=false;button.textContent=oldText;}
}));
$('saveSettings').addEventListener('click',async()=>{const payload={archive_root:$('sArchiveRoot').value,streamlink_path:$('sStreamlink').value,chat_downloader_path:$('sChat').value,chrome_path:$('sChrome').value,ffmpeg_path:$('sFfmpeg').value,ffprobe_path:$('sFfprobe').value,poll_seconds:Number($('sPoll').value),max_parallel_recordings:Number($('sMaxRecord').value),max_parallel_checks:Number($('sMaxChecks').value),default_quality:$('sQuality').value,auto_remux_mp4:$('sRemux').checked};try{await api('/api/settings',{method:'POST',body:JSON.stringify(payload)});toast('General settings saved.');await refresh();}catch(e){toast(e.message,true);}});
$('saveReyohoho').addEventListener('click',async()=>{
  const button=$('saveReyohoho');
  const out=$('reyoTestResult');
  const consent=$('sReyoConsent').checked;
  const payload={reyohoho_enabled:consent,reyohoho_consent:consent,reyohoho_proxy:$('sReyoProxy').value};
  const token=$('sReyoToken').value.trim();
  if(token)payload.reyohoho_token=token;
  button.disabled=true;button.textContent='Saving…';out.style.color='var(--muted)';
  try{
    await api('/api/settings',{method:'POST',body:JSON.stringify(payload)});
    $('sReyoToken').value='';
    if(!consent){
      $('reyoTokenStatus').textContent='ReYohoho disabled';
      out.textContent='Integration disabled. The saved token was not deleted.';
      $('reyoAttemptDetails').innerHTML='';toast('ReYohoho disabled.');await refresh();return;
    }
    $('reyoTokenStatus').textContent='Token saved · ReYohoho enabled';
    out.textContent='Settings saved. Checking selected server reachability…';
    $('reyoAttemptDetails').innerHTML='';
    try{
      const result=await api('/api/reyohoho/test',{method:'POST',body:'{}'});
      renderReyohohoTest(result);
      toast(result.ok?'Primary ReYohoho server is reachable.':'Primary ReYohoho server could not be reached.',!result.ok);
    }catch(e){
      renderReyohohoTest({ok:false,selected_proxy:$('sReyoProxy').value,error:e.message,attempts:[]});
      toast('Settings saved, but the selected ReYohoho server could not be reached.',true);
    }
    await refresh();
  }catch(e){out.textContent=e.message;out.style.color='#ff9aa5';toast(e.message,true);}
  finally{button.disabled=false;button.textContent=consent?'Save & test server':'Save & disable';}
});
$('sReyoConsent').addEventListener('change',()=>{$('saveReyohoho').textContent=$('sReyoConsent').checked?'Save & test server':'Save & disable';});
$('sReyoProxy').addEventListener('change',()=>{renderReyohohoTest(null);});
$('clearReyoToken').addEventListener('click',async()=>{if(!confirm('Delete the saved Twitch auth-token and disable ReYohoho?'))return;try{await api('/api/settings',{method:'POST',body:JSON.stringify({clear_reyohoho_token:true})});$('sReyoToken').value='';$('sReyoConsent').checked=false;$('reyoTokenStatus').textContent='No token saved';$('reyoTestResult').textContent='Token deleted. ReYohoho disabled.';$('reyoAttemptDetails').innerHTML='';toast('Token deleted. ReYohoho disabled.');await refresh();}catch(e){toast(e.message,true);}});
refresh();setInterval(refresh,3000);
