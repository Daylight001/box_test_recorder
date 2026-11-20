'use strict';
const $ = id => document.getElementById(id);
const token = document.querySelector('meta[name="recorder-token"]').content;
const editor = $('editor');
const dimensions = ['任务','当前箱色','问题类别','阶段','拆垛方式','码垛方式'];
let state, current, currentJob, pollId, lastScanOk = false;
let syncRequest, syncDay, lastSync, syncRevision;
const selectedPhotos = new Set();

const html = value => String(value ?? '').replace(/[&<>"']/g,ch => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch]));
const options = (values, empty=null) => (empty === null ? '' : `<option value="">${html(empty)}</option>`) + values.map(value => {
  const [key,label] = Array.isArray(value) ? value : [value,value];
  return `<option value="${html(key)}">${html(label)}</option>`;
}).join('');
const fields = name => editor.elements.namedItem(name);
const filters = () => Object.fromEntries([...document.querySelectorAll('.filter')].filter(el=>el.value).map(el=>[el.id,el.value]));
const day = () => $('day').value;
const params = extra => new URLSearchParams({day:day(), ...extra});
const localTimestamp = () => { const date = new Date(); return new Date(date.getTime()-date.getTimezoneOffset()*60000).toISOString().slice(0,19); };
const isActive = () => ['queued','running'].includes(currentJob?.state);

async function request(path, payload, upload=false) {
  const spec = payload === undefined ? {} : {method:'POST', headers:{'X-Recorder-Token':token}, body:upload ? payload : JSON.stringify(payload)};
  const response = await fetch(path,spec);
  if (!response.ok) {
    const problem = await response.json();
    throw new Error(problem.error || `HTTP ${response.status}`);
  }
  return response;
}
const api = async (path,payload,upload) => (await request(path,payload,upload)).json();

function notice(message='', error=false, where='notice') {
  const element = $(where);
  element.textContent = message;
  element.hidden = !message;
  element.classList.toggle('error',error);
}

function guard(callback, where='notice') {
  return async event => {
    try { await callback(event); }
    catch (error) { notice(error.message,true,where); }
  };
}

function selectOptions(el, list, empty=null, value=el.value) {
  el.innerHTML = options(list,empty);
  if ([...el.options].some(option=>option.value===String(value))) el.value = String(value);
}

function showView(view) {
  for (const tab of document.querySelectorAll('.tab')) {
    const active = tab.dataset.view === view;
    tab.classList.toggle('active',active);
    if (active) tab.setAttribute('aria-current','page'); else tab.removeAttribute('aria-current');
    $(`view-${tab.dataset.view}`).hidden = !active;
  }
}

function render() {
  const opt = state.options;
  $('day-info').textContent = state.phases.at(-1).name;
  $('robot-info').textContent = state.replay ? '本地历史回放' : `纪灵机器人 · ${state.robot}`;
  $('connection').classList.toggle('ready',state.replay || lastScanOk);
  $('connection-text').textContent = state.replay ? '历史回放' : lastScanOk ? '最近读取成功' : state.ssh_configured ? '已设 SSH 凭据' : '连接设置';
  $('connection').disabled = state.replay;
  $('download-note').textContent = `当天 ${state.all_totals['待确认']} 条待确认 · 当前筛选 ${state.stats['总记录']} 条`;
  const [fraction, rate] = state.all_totals['到位率'].split(' · ');
  $('kpis').innerHTML = `<div class="kpi lead"><span>放置到位率</span><strong>${html(rate)}</strong><small>${html(fraction)} 到位</small></div>`
    + ['总记录','待确认','放置错误','执行异常'].map(key=>
      `<div class="kpi"><span>${key}</span><strong>${html(state.all_totals[key])}</strong></div>`).join('');
  $('record-count').textContent = `显示 ${state.rows.length} / ${state.all_totals['总记录']} 条`;
  selectOptions($('mode'),opt.modes,'全部');
  const numbers = [...new Set([...opt.tasks.map(x=>x.number),...state.rows.map(r=>r.task_number).filter(Boolean),$('task_number').value].filter(Boolean))];
  selectOptions($('task_number'),[...numbers.filter(x=>x!=='__empty__').sort(),['__empty__','未填写']],'全部');
  selectOptions($('color'),opt.colors,'全部');
  selectOptions($('issue'),[...opt.issues,['__empty__','未填写']],'全部');
  selectOptions($('pick_method'),[...state.methods.pick_method,['__empty__','未填写']],'全部');
  selectOptions($('place_method'),[...state.methods.place_method,['__empty__','未填写']],'全部');
  selectOptions($('phase_id'),state.phases.map(x=>[x.id,x.name]),'全部');
  if (!$('destination').value) $('destination').value = state.directory;
  $('empty-records').hidden = Boolean(state.rows.length);
  $('records').innerHTML = [...state.rows].reverse().map(r=>{
    const style = r.outcome==='放置成功' ? 'pass' : r.outcome==='放置失败' ? 'fail' : r.outcome==='异常' ? 'warn' : '';
    const title = [r.issue,r.direction,r.description,r.source_warning].filter(Boolean).join(' · ');
    return `<tr data-record="${r.id}" class="record-row"><td class="seq">${r.seq}</td><td class="time" title="${html(r.occurred)}">${html(r.occurred.slice(11,19))}</td><td><b class="task">${html(r.task_number || '—')}</b></td>
      <td class="slots">${html(r.pick_slot || '—')} <span>→</span> ${html(r.place_slot || '—')}</td>
      <td>${html(r.pick_method || '—')}</td><td>${html(r.place_method || '—')}</td><td>${html(r.color)}</td>
      <td title="${html(title)}"><span class="tag ${style}">${html(r.outcome)}</span>${r.issue && r.outcome!=='待确认' ? ` <small>${html(r.issue)}</small>` : ''}</td>
      <td class="note">${html(r.pick_status)} / ${html(r.place_status)}</td><td class="note">${html(r.phase)}</td>
      <td><button class="record-link" aria-label="编辑第 ${r.seq} 条记录" title="编辑第 ${r.seq} 条记录">${r.outcome==='待确认'?'确认':'编辑'}</button></td></tr>`;
  }).join('');
  updatePhotoCount();
  renderGroups();
}

function renderGroups() {
  const groups = state.groups.filter(g=>g.dimension===$('dimension').value);
  $('stats-note').textContent = `当前范围 ${state.stats['总记录']} 条 · 到位率 ${state.stats['到位率']} · 合并后问题 ${state.stats['合并问题数']} 起`;
  $('groups').innerHTML = groups.map((g,i)=>`<tr><td>${html(g.group)}</td>${['总记录','抓取成功','已放置','放置错误','执行异常','待确认','到位率'].map(k=>`<td>${html(g[k])}</td>`).join('')}<td><button data-group="${i}">查看明细</button></td></tr>`).join('');
}

async function load() {
  if (!day()) return;
  const path = `/api/state?${params(filters())}`;
  const next = await api(path);
  if (path !== `/api/state?${params(filters())}`) return;
  state = next;
  render();
}

function groupedFilter(index) {
  const group = state.groups.filter(g=>g.dimension===$('dimension').value)[index];
  for (const [key,value] of Object.entries(group.values)) {
    const filter = $(key === 'phase' ? 'phase_id' : key);
    if (!filter) continue;
    filter.value = key === 'phase' ? (state.phases.find(p=>p.name===value)?.id ?? '') : value;
  }
}

function showMachine(row) {
  $('machine-meta').textContent = row ? [row.source ? `机器人抓／放 ${row.pick_status}／${row.place_status}` : '手工记录',
    row.task_id,row.robot_pick_code,row.robot_place_code,row.robot_message,row.source_warning].filter(Boolean).join(' · ') : '';
}

function fillEditor(payload={}) {
  const row = payload.record;
  const opt = state.options;
  const time = row?.occurred || (day()===state.now.slice(0,10) ? localTimestamp() : day()+'T12:00:00');
  const phase = [...state.phases].reverse().find(x=>x.started.slice(0,19)<=time.slice(0,19)) || state.phases[0];
  fields('occurred').value = time.slice(0,19);
  const tasks = opt.tasks.map(x=>[x.number,`${x.number} · ${x.pick} → ${x.place}${x.verified?'':'（待现场核对）'}`]);
  if (row?.task_number && !opt.tasks.some(t=>t.number===row.task_number)) tasks.push([row.task_number,row.task_number]);
  selectOptions(fields('task_number'),tasks,'其他 / 未知',row?.task_number||'');
  selectOptions(fields('phase_id'),state.phases.map(x=>[x.id,x.name]),null,row?.phase_id||phase.id);
  selectOptions(fields('color'),opt.colors,null,row?.color||'未知');
  selectOptions(fields('lower_color'),opt.colors,'未记录',row?.lower_color||'');
  selectOptions(fields('outcome'),opt.outcomes,null,row?.outcome||'待确认');
  selectOptions(fields('quality'),opt.quality,null,row?.quality||'未确认');
  selectOptions(fields('issue'),opt.issues,'未选',row?.issue||'');
  selectOptions(fields('direction'),opt.directions,'未选',row?.direction||'');
  $('pick-methods').innerHTML = options([...new Set([...opt.picks,...state.methods.pick_method])]);
  $('place-methods').innerHTML = options([...new Set([...opt.places,...state.methods.place_method])]);
  for (const key of ['pick_slot','place_slot','occupancy','pallet','actual_slot','description','notes','incident']) fields(key).value = row?.[key] || '';
  for (const [key, defaults] of [['pick_method',opt.picks],['place_method',opt.places]]) {
    selectOptions(fields(key),[...new Set([...defaults,...state.methods[key],phase[key],row?.[key]].filter(Boolean))],null,row?.[key] || phase[key]);
  }
  $('edit-title').textContent = row ? `编辑第 ${row.seq} 条记录` : '手工新增测试';
  showMachine(row);
  $('pallet-hint').textContent = row?.effective_pallet ? `当前 ${row.effective_pallet}` : '';
  $('template-warning').textContent = '';
  $('upload').value = '';
  $('photos').hidden = !row?.source;
  $('link-box').hidden = !payload.candidates?.length;
  selectOptions($('link-candidate'),(payload.candidates||[]).map(x=>[x.id,`第 ${x.seq} 条 · ${x.occurred.slice(11,19)} · ${x.task_number || '未知任务'}`]),'选择候选','');
  renderQuick();
  updateLowerReview();
  renderPhotos(payload);
}

function updateLowerReview() {
  const outcome = fields('outcome').value;
  $('lower-review').hidden = !['放置失败','异常'].includes(outcome) && !fields('issue').value && !fields('lower_color').value;
}

function renderQuick() {
  $('quick-results').innerHTML = state.options.outcomes.map(status=>`<button type="button" data-outcome="${status}" class="${fields('outcome').value===status?'selected':''}" aria-pressed="${fields('outcome').value===status}">${status}</button>`).join('');
}

function renderPhotos(payload) {
  $('record-images').innerHTML = (payload.record?.evidence||[]).map(e=>`<figure><a href="/image/${e.id}" target="_blank" rel="noopener"><img src="/image/${e.id}" alt="${html(e.label)}"></a><label><input type="checkbox" data-image="${e.id}" ${selectedPhotos.has(e.id)?'checked':''}> ${html(e.label)}</label></figure>`).join('');
  $('color-hint').textContent = payload.yellow ? `疑似黄色 · ${payload.yellow}` : '';
}

async function openRecord(id) {
  current = id;
  const payload = id ? await api(`/api/record/${id}?${params({})}`) : {};
  fillEditor(payload);
  notice('',false,'editor-notice');
  if (!$('edit-dialog').open) $('edit-dialog').showModal();
}

function updatePhotoCount() { $('selection-count').textContent = `已在当前窗口勾选 ${selectedPhotos.size} 张图片`; }
function bytes(count) { return count>=1048576 ? `${(count/1048576).toFixed(1)} MB` : `${(count/1024).toFixed(1)} KB`; }

function renderJob() {
  const job = currentJob;
  $('jobbar').hidden = !job;
  for (const id of ['download-all','download-errors','download-filtered','photos']) $(id).disabled = isActive();
  if (!job) return;
  $('jobbar').classList.toggle('failed',['failed','partial'].includes(job.state));
  $('job-name').textContent = job.name;
  $('job-detail').textContent = [job.stage, job.total>0 ? `${job.done}/${job.total} 项` : '', job.bytes?`原始文件 ${bytes(job.bytes)}`:'',
    job.downloaded?`本次传输 ${bytes(job.downloaded)}`:'',job.error_count?`${job.error_count} 项待处理`:'',job.message].filter(Boolean).join(' · ');
  $('job-path').textContent = job.path || '';
  $('job-path').title = job.path || '';
  if (job.path && job.name==='下载原始数据') $('job-path').textContent += '  （详见记录清单.csv和文件清单.csv）';
  $('zip-raw').hidden = job.name !== '下载原始数据' || !['done','partial'].includes(job.state);
  $('retry').hidden = job.name !== '下载原始数据' || !['partial','failed'].includes(job.state);
  $('dismiss-job').hidden = isActive();
}

async function startJob(path, data) {
  if (isActive()) throw new Error('已有任务正在运行');
  notice();
  currentJob = await api(path,data);
  renderJob();
  clearTimeout(pollId);
  pollId = setTimeout(guard(poll),300);
}

async function poll() {
  if (!currentJob) return;
  try { currentJob = await api(`/api/job/${currentJob.id}`); }
  catch (error) {
    if (isActive()) pollId = setTimeout(guard(poll),1500);
    throw error;
  }
  renderJob();
  if (isActive()) { pollId = setTimeout(guard(poll),600); return; }
  if (currentJob.name==='读取机器人照片') {
    if (currentJob.state==='failed') {
      if ($('edit-dialog').open) notice(currentJob.message,true,'editor-notice');
    } else if ($('edit-dialog').open && current===currentJob.params.record) {
      const payload = await api(`/api/record/${current}?${params({})}`);
      renderPhotos(payload);
      notice(currentJob.message,false,'editor-notice');
    }
  }
}

function syncStatus(text, failed=false) {
  $('sync-status').textContent = text;
  $('sync-status').classList.toggle('failed',failed);
  $('connection').classList.toggle('ready',state?.replay || lastScanOk);
  if (!state?.replay) $('connection-text').textContent = lastScanOk ? '机器人已同步' : state?.ssh_configured ? '已设 SSH 凭据' : '连接设置';
}

async function scanDay(manual=false) {
  const selectedDay = day();
  if (!selectedDay) return;
  if (syncRequest && syncDay===selectedDay) {
    if (!manual) return syncRequest;
    await syncRequest;
    if (day()!==selectedDay) return;
  }
  if (manual || !lastSync) syncStatus('正在读取机器人记录…');
  syncDay = selectedDay;
  const promise = (async()=>{
    try {
      const result = await api('/api/scan',{day:selectedDay,manual});
      if (day()!==selectedDay || syncRequest!==promise) return;
      if (!result.ok) throw new Error(result.message);
      lastScanOk = true;
      lastSync = result.checked_at;
      if (manual || syncRevision!==result.revision) {
        await load();
        if (day()!==selectedDay || syncRequest!==promise) return;
        syncRevision = result.revision;
        if ($('edit-dialog').open && current) {
          const row = state.rows.find(r=>r.id===current);
          if (row) showMachine(row);
        }
      }
      const recent = result.latest ? ` · 最新执行 ${result.latest.slice(11,19)}` : ' · 当天无机器人记录';
      syncStatus(`最近同步 ${lastSync.slice(11,19)}${recent}`);
    } catch (error) {
      if (day()!==selectedDay || syncRequest!==promise) return;
      lastScanOk = false;
      syncStatus(`${lastSync ? `上次同步 ${lastSync.slice(11,19)} · ` : ''}同步失败：${error.message}${$('auto-scan').checked ? ' · 将自动重试' : ''}`,true);
    } finally {
      if (syncRequest===promise) syncRequest = null;
    }
  })();
  syncRequest = promise;
  return promise;
}
async function startDownload(scope,selection) {
  await startJob('/api/download',{day:day(),scope,filters:selection,destination:$('destination').value});
}

async function exportFile(format) {
  const selection = filters();
  const photo = $('photo-policy').value;
  if (photo!=='default') selection.images = photo==='selected' && selectedPhotos.size ? [...selectedPhotos].join(',') : ',';
  const response = await request(`/export/${format}?${params(selection)}`);
  const blob = await response.blob();
  const link = document.createElement('a');
  link.href = URL.createObjectURL(blob);
  link.download = `搬箱测试_${day()}.${format}`;
  link.click();
  setTimeout(()=>URL.revokeObjectURL(link.href),30000);
}

function openPeriod() {
  const form = $('period-form');
  form.reset();
  $('period-title').textContent = '新建测试阶段';
  $('pick-methods').innerHTML = options([...new Set([...state.options.picks,...state.methods.pick_method])]);
  $('place-methods').innerHTML = options([...new Set([...state.options.places,...state.methods.place_method])]);
  form.elements.started.value = day()===state.now.slice(0,10) ? localTimestamp() : `${day()}T12:00:00`;
  form.elements.pick_method.value = state.phases.at(-1).pick_method;
  form.elements.place_method.value = state.phases.at(-1).place_method;
  notice('',false,'period-notice');
  $('period-dialog').showModal();
}

for (const tab of document.querySelectorAll('.tab')) tab.onclick = ()=>showView(tab.dataset.view);
for (const button of document.querySelectorAll('[data-close]')) button.onclick = ()=>$(button.dataset.close).close();
for (const button of document.querySelectorAll('[data-export]')) button.onclick = guard(()=>exportFile(button.dataset.export));
for (const field of document.querySelectorAll('.filter')) field.onchange = guard(load);
$('clear-filters').onclick = guard(async()=>{ document.querySelectorAll('.filter').forEach(el=>el.value=''); await load(); });
$('day').onchange = guard(async()=>{ $('phase_id').value=''; lastSync=null; syncRevision=null; await load(); if ($('auto-scan').checked) await scanDay(); else syncStatus('点击手动刷新读取所选日期'); });
$('connection').onclick = ()=>$('config-dialog').showModal();
$('dimension').innerHTML = options(dimensions);
$('dimension').onchange = renderGroups;
$('groups').onclick = guard(async event=>{ const group=event.target.closest('[data-group]'); if (group) { groupedFilter(Number(group.dataset.group)); await load(); showView('records'); } });
$('records').onclick = guard(async event=>{ const row=event.target.closest('[data-record]'); if (row) await openRecord(Number(row.dataset.record)); });
$('new-record').onclick = guard(()=>openRecord(null));
$('new-phase').onclick = openPeriod;
$('scan').onclick = guard(()=>scanDay(true));
$('auto-scan').onchange = guard(async()=>{
  sessionStorage.setItem('box-auto-sync',$('auto-scan').checked ? 'on' : 'off');
  if ($('auto-scan').checked) await scanDay();
});
setInterval(()=>{ if ($('auto-scan').checked && !syncRequest) void scanDay(); },1000);
document.addEventListener('visibilitychange',()=>{ if (!document.hidden && $('auto-scan').checked) void scanDay(); });
$('download-all').onclick = guard(()=>startDownload('all',{}));
$('download-errors').onclick = guard(()=>startDownload('filtered',{mode:'放置错误'}));
$('download-filtered').onclick = guard(()=>startDownload('filtered',filters()));
$('retry').onclick = guard(()=>startJob('/api/retry-download',{job:currentJob.id}));
$('zip-raw').onclick = guard(()=>startJob('/api/zip-raw',{job:currentJob.id}));
$('dismiss-job').onclick = ()=>{ currentJob=null; renderJob(); };
$('config-form').onsubmit = guard(async event=>{
  event.preventDefault();
  await api('/api/connection',{password:event.target.elements.password.value});
  event.target.reset(); $('config-dialog').close();
  $('auto-scan').checked = sessionStorage.getItem('box-auto-sync')!=='off';
  await load(); await scanDay(true);
});
$('disconnect').onclick = guard(async()=>{
  await api('/api/connection',{disconnect:true});
  $('config-form').reset(); $('config-dialog').close(); $('auto-scan').checked=false; lastScanOk=false; lastSync=null; await load(); syncStatus('等待连接机器人');
});
$('period-form').onsubmit = guard(async event=>{
  event.preventDefault();
  await api('/api/period',{day:day(),...Object.fromEntries(new FormData(event.target))});
  $('period-dialog').close(); await load();
},'period-notice');
$('editor-task').onchange = ()=>{
  const task=state.options.tasks.find(x=>x.number===fields('task_number').value);
  if (!task) return;
  fields('pick_slot').value=task.pick; fields('place_slot').value=task.place;
  $('template-warning').textContent=task.verified?'':'该模板尚需按机器人实际坐标现场核对';
};
fields('phase_id').onchange = ()=>{
  const phase=state.phases.find(x=>String(x.id)===fields('phase_id').value);
  if (phase) { fields('pick_method').value=phase.pick_method; fields('place_method').value=phase.place_method; }
};
$('quick-results').onclick = event=>{
  const status=event.target.closest('[data-outcome]')?.dataset.outcome;
  if (!status) return;
  fields('outcome').value=status;
  if (status==='放置成功') fields('quality').value='到位';
  if (status==='放置失败' && fields('quality').value!=='未放置') fields('quality').value='未到位';
  if (status==='待确认') fields('quality').value='未确认';
  renderQuick();
  updateLowerReview();
};
fields('issue').onchange = updateLowerReview;
$('record-images').onchange = event=>{
  const id=Number(event.target.dataset.image);
  if (!id) return;
  if (event.target.checked) selectedPhotos.add(id); else selectedPhotos.delete(id);
  updatePhotoCount();
};
$('link-record').onclick = guard(async()=>{
  await api('/api/link',{day:day(),manual:current,auto:$('link-candidate').value});
  await openRecord(current); await load(); notice('已关联机器人记录',false,'editor-notice');
},'editor-notice');
$('photos').onclick = guard(async()=>{
  await startJob('/api/photos',{day:day(),id:current}); notice('正在读取头摄照片',false,'editor-notice');
},'editor-notice');
editor.onsubmit = guard(async event=>{
  event.preventDefault();
  const submit=editor.querySelector('[type=submit]');
  submit.disabled=true;
  try {
    const result=await api('/api/save',{day:day(),id:current,...Object.fromEntries(new FormData(editor))});
    current=result.id;
    const failures=[];
    const attached=[];
    for (const file of $('upload').files) {
      try { await api(`/api/upload?${new URLSearchParams({id:current,name:file.name})}`,file,true); attached.push(file); }
      catch (error) { failures.push(`${file.name} · ${error.message}`); }
    }
    if (failures.length) {
      const retryFiles = new DataTransfer();
      for (const file of $('upload').files) if (!attached.includes(file)) retryFiles.items.add(file);
      const payload=await api(`/api/record/${current}?${params({})}`);
      fillEditor(payload); $('upload').files=retryFiles.files;
      throw new Error(`记录已保存。照片上传失败 ${failures.join('；')}`);
    }
    $('edit-dialog').close(); await load(); notice('测试记录已保存');
  } finally { submit.disabled=false; }
},'editor-notice');

guard(async()=>{
  const today=await api('/api/state');
  $('day').value=today.day;
  await load();
  if (state.ssh_configured || state.replay) {
    $('auto-scan').checked = sessionStorage.getItem('box-auto-sync')!=='off';
    if ($('auto-scan').checked) await scanDay();
  }
})();
