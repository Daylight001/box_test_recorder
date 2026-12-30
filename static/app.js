'use strict';
const $ = id => document.getElementById(id);
const token = document.querySelector('meta[name="recorder-token"]').content;
const shared = document.body.dataset.mode === 'shared';
const packedTime = shared ? new Intl.DateTimeFormat('zh-CN', {
  year:'numeric', month:'2-digit', day:'2-digit', hour:'2-digit', minute:'2-digit', second:'2-digit', hourCycle:'h23',
}) : null;
const editor = $('editor');
const editDialog = $('edit-dialog');
const photoTypes = {'image/png':'png','image/jpeg':'jpg','image/webp':'webp'};
const pendingPhotos = [];
let lowerHint = {}, lowerRequest = 0;
let robotErrorPrefill = false;
let methodHints = {}, methodRequest = 0;
let nextPastedPhoto = 1;
let savingRecord = false;
let editorRobotProfile;
const dimensions = ['取箱 → 放箱','当前箱色','问题类别','阶段','拆垛方式','码垛方式'];
let state, current, recordRevision, candidateRevisions = new Map(), pollId, lastScanOk = false;
let loadVersion = 0;
let jobs = [], jobPollVersion = 0, queueAvailable = true;
const handledPhotos = new Set();
const dismissedJobs = new Set(JSON.parse(sessionStorage.getItem('box-dismissed-jobs') || '[]'));
let jobRequestPending = false;
let syncRequest, syncDay, lastSync, syncRevision;
let perceptionKey;
const photoFlags = new Map();
const removedFieldPhotos = new Set();
let robotEvidenceItems = [];
let robotEvidenceLoading = false;
let robotEvidenceSelected = new Set();
let robotEvidenceCategories = new Set();
let robotEvidenceTimer, robotEvidenceRequest = 0;

const html = value => String(value ?? '').replace(/[&<>"']/g,ch => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch]));
const outcomeLabel = value => ({'放置成功':'放置到位','放置失败':'放置未到位','放置错误':'放置未到位',
  '机器人放置失败':'机器人日志：放置失败','机器人抓放失败':'机器人日志：抓取或放置失败'}[value] ?? value);
const options = (values, empty=null) => (empty === null ? '' : `<option value="">${html(empty)}</option>`) + values.map(value => {
  const [key,label] = Array.isArray(value) ? value : [value,value];
  return `<option value="${html(key)}">${html(label)}</option>`;
}).join('');
const fields = name => editor.elements.namedItem(name);
const usageLabels = {formal:'正式测试', debug:'调试', legacy:'历史排除，待核实'};
const directionLabel = value => ({'前':'向前','后':'向后','左':'向左','右':'向右'}[value] || value || '');
const recordIssueLabel = row => [row.issue, row.direction ? directionLabel(row.direction) : ''].filter(Boolean).join(' · ');
const filters = () => Object.fromEntries([...document.querySelectorAll('.filter')].filter(el=>el.value).map(el=>[el.id,el.value]));
const phaseFilters = () => {
  const mode = $('phase_scope').value;
  if (mode==='single') return {phase_scope:mode,phase_start_id:$('phase_single_id').value};
  if (mode==='range') return {phase_scope:mode,phase_start_id:$('phase_start_id').value,phase_end_id:$('phase_end_id').value};
  if (mode==='after') return {phase_scope:mode,time_start:$('scope_time_start').value};
  if (mode==='time_range') return {phase_scope:mode,time_start:$('scope_time_start').value,time_end:$('scope_time_end').value};
  return {phase_scope:'all'};
};
const currentQuery = () => ({...filters(),...phaseFilters()});
const day = () => $('day').value;
const params = extra => new URLSearchParams({day:day(), ...extra});
const localTimestamp = () => { const date = new Date(); return new Date(date.getTime()-date.getTimezoneOffset()*60000).toISOString().slice(0,19); };
const jobActive = job => ['queued','running','pausing','cancelling'].includes(job.state);
const isActive = () => jobs.some(jobActive);

async function request(path, payload, upload=false) {
  if (state?.server_robot) {
    const url = new URL(path, location.origin);
    url.searchParams.set('robot_profile', state.profile);
    path = url.pathname + url.search;
  }
  const spec = payload === undefined ? {} : {method:'POST', headers:{'X-Recorder-Token':token}, body:upload ? payload : JSON.stringify(payload)};
  const response = await fetch(path,spec);
  if (!response.ok) {
    if (shared && response.status === 401) {
      location.replace('/');
      throw new Error('登录已失效，请重新登录');
    }
    const problem = await response.json().catch(()=>({}));
    const error = new Error(problem.error || `HTTP ${response.status}`);
    error.status = response.status;
    throw error;
  }
  return response;
}
const api = async (path,payload,upload) => (await request(path,payload,upload)).json();

let noticeTimer = null;
function notice(message='', error=false, where='notice') {
  const element = $(where);
  element.textContent = message;
  element.hidden = !message;
  element.classList.toggle('error',error);
  if (where === 'notice') {
    clearTimeout(noticeTimer);
    const toast = Boolean(message && !error);
    element.classList.toggle('toast', toast);
    if (toast) {
      noticeTimer = setTimeout(()=>{
        if (element.textContent === message && !element.classList.contains('error')) {
          element.hidden = true;
          element.classList.remove('toast');
        }
      }, 3200);
    }
  }
}

function logTone(status) {
  if (!status || status === '未记录' || status === '未知') return 'pend';
  if (/成功|success/i.test(status)) return 'ok';
  if (/失败|中断|fail/i.test(status)) return 'fail';
  return 'warn';
}

function logStatusHtml(pick, place) {
  return `<span class="log-status"><span class="log-seg ${logTone(pick)}"><i class="log-dot" aria-hidden="true"></i>${html(pick)}</span><span class="log-sep">/</span><span class="log-seg ${logTone(place)}"><i class="log-dot" aria-hidden="true"></i>${html(place)}</span></span>`;
}

function syncFilterIndicators() {
  const currentMode = $('mode').value;
  for (const btn of document.querySelectorAll('[data-quick-mode]')) {
    btn.classList.toggle('active', btn.dataset.quickMode === currentMode);
  }
  const advancedIds = ['mode','route','color','issue','pick_method','place_method'];
  const advancedCount = advancedIds.filter(id => $(id)?.value).length;
  const badge = $('active-filter-count');
  if (badge) {
    badge.textContent = String(advancedCount);
    badge.hidden = advancedCount === 0;
  }
  const totalActive = [...document.querySelectorAll('.filter')].filter(el => el.value).length + ($('phase_scope').value !== 'all' ? 1 : 0);
  $('clear-filters').hidden = totalActive === 0;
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

let viewName = 'records';
let catalog, catalogRequest = 0, folder, folderRequest = 0, reportRequest = 0;
const chosenSources = new Set();

let lastScanFailed = false;
let lastScanError = '';

function updateConnectionUi() {
  const btn = $('connection');
  const textEl = $('connection-text');
  const banner = $('connection-banner');
  const bannerText = $('connection-banner-text');
  const retryBtn = $('banner-retry');
  const connectBtn = $('banner-connect');
  const syncEl = $('sync-status');
  if (!state) return;
  let mode = 'disconnected';
  if (state.replay) {
    mode = 'replay';
  } else if (state.server_robot) {
    mode = state.sync?.ok ? 'ready' : state.sync ? 'error' : state.connection?.selected ? 'connecting' : 'disconnected';
  } else if (lastScanOk) {
    mode = 'ready';
  } else if (lastScanFailed) {
    mode = 'error';
  } else if (state.ssh_configured) {
    mode = 'connecting';
  } else {
    mode = 'disconnected';
  }
  btn.classList.toggle('ready', mode === 'ready' || mode === 'replay');
  btn.classList.toggle('state-disconnected', mode === 'disconnected');
  btn.classList.toggle('state-error', mode === 'error');
  btn.classList.toggle('state-connecting', mode === 'connecting');
  btn.disabled = state.replay;
  const host = state.robot || state.connection?.host || '';
  if (mode === 'replay') {
    textEl.textContent = '历史回放';
  } else if (state.server_robot) {
    textEl.textContent = mode === 'ready' ? `${host || '服务器'} · 已同步` : mode === 'error' ? '服务器同步异常' : 'SSH 连接设置';
  } else if (mode === 'ready') {
    textEl.textContent = host ? `${host} · 已同步` : '机器人已同步';
  } else if (mode === 'error') {
    textEl.textContent = '连接异常 · 点击处理';
  } else if (mode === 'connecting') {
    textEl.textContent = host ? `${host} · 待同步` : '已设凭据 · 待同步';
  } else {
    textEl.textContent = '未连接机器人 · 点击连接';
  }

  syncEl.classList.toggle('is-live', mode === 'ready');
  syncEl.classList.toggle('is-warn', mode === 'disconnected' || mode === 'connecting');
  syncEl.classList.toggle('failed', mode === 'error');

  const showBanner = !state.replay && viewName !== 'exports' && (mode === 'disconnected' || mode === 'error');
  banner.hidden = !showBanner;
  banner.classList.toggle('is-error', mode === 'error');
  if (showBanner) {
    if (mode === 'disconnected') {
      bannerText.textContent = `当前未连接机器人${host ? `（${host}）` : ''}，下方展示的是本机历史记录，不会自动同步新测试。`;
      retryBtn.hidden = true;
      connectBtn.hidden = shared && !state.can_manage_robot;
      connectBtn.textContent = '立即连接机器人';
    } else {
      const detail = state.server_robot ? (state.sync?.message || '请检查服务器连接配置') : (lastScanError || '请检查网络与账号密码');
      bannerText.textContent = `机器人同步异常：${detail}`;
      retryBtn.hidden = state.server_robot || !state.ssh_configured;
      connectBtn.hidden = shared && !state.can_manage_robot;
      connectBtn.textContent = '检查连接设置';
    }
  }
}

function showView(view) {
  viewName = view;
  for (const id of ['daybar','kpis','main-filters','kpi-scope-note']) $(id).hidden = view==='exports';
  for (const tab of document.querySelectorAll('.tab')) {
    const active = tab.dataset.view === view;
    tab.classList.toggle('active',active);
    if (active) tab.setAttribute('aria-current','page'); else tab.removeAttribute('aria-current');
    $(`view-${tab.dataset.view}`).hidden = !active;
  }
  updateConnectionUi();
  placeJobbar();
  if (view==='exports' && state) openDelivery();
}

function render() {
  const opt = state.options;
  const scopeMode = $('phase_scope').value || 'all';
  const previousStart = scopeMode==='single' ? $('phase_single_id').value : $('phase_start_id').value;
  const previousEnd = $('phase_end_id').value;
  $('day-info').textContent = state.phases.at(-1).name;
  $('robot-info').textContent = shared ? state.robot : state.replay ? '本地历史回放' : `机器人 ${state.robot}`;
  if (shared) {
    $('account-controls').hidden = false;
    $('active-account').textContent = state.user;
    const status = state.sync?.ok ? `集中同步 · ${state.sync.count} 项` : state.sync ? `服务器同步失败${state.sync.message ? ` · ${state.sync.message}` : ''}` : '等待服务器同步此日期';
    $('sync-status').textContent = status + (state.sync?.last_success ? ` · 最近成功 ${state.sync.last_success.replace('T',' ')}` : '');
    $('sync-status').classList.toggle('failed', !!state.sync && !state.sync.ok);
    $('delivery-robot').textContent = state.robot;
  }
  $('connection').hidden = shared && !state.can_manage_robot;
  updateConnectionUi();
  $('delivery-robot').textContent = shared ? state.robot : state.replay ? '本地历史回放' : `当前机器人 ${state.robot}`;
  if (catalog && catalog.profile !== state.profile) {
    clearCatalog();
    $('remote-day-options').innerHTML = options([], '选择机器人日期');
  }
  $('record_usage').disabled = !opt.record_usage;
  const scopeTotals = state.scope_totals || state.all_totals;
  const rateParts = scopeTotals['到位率'].split(' · ');
  const rate = rateParts[1] || scopeTotals['到位率'];
  const judged = Number(scopeTotals['放置成功'] || 0) + Number(scopeTotals['放置失败'] || 0);
  const ratePct = judged ? Math.round((Number(scopeTotals['放置成功'] || 0) / judged) * 10000) / 100 : 0;
  $('kpi-scope-note').textContent = `统计范围：${state.stage_scope_label || '全部阶段'}（变更统计范围会影响下方概况，明细筛选仅影响表格）`;
  $('kpis').innerHTML = `<div class="kpi lead"><span>正式测试放置到位率</span><strong>${html(rate)}</strong><small title="只算正式测试中已判定到位或未到位的记录">${judged ? `${scopeTotals['放置成功']} / ${judged} 判定` : '暂无已判定记录'}</small><meter class="kpi-meter" min="0" max="100" value="${ratePct}" aria-label="正式测试放置到位率"></meter></div>`
    + ['总记录','纳入统计','不计入统计','待确认','放置成功','放置失败',
      opt.record_usage ? '执行异常合计' : '执行异常'].map(key=>{
      const val = Number(scopeTotals[key] || 0);
      const groupStart = key === '待确认' ? ' kpi-group-start' : '';
      const tone = val === 0 ? ' kpi-zero'
        : key === '放置成功' ? ' kpi-ok'
        : key === '放置失败' ? ' kpi-fail'
        : key.startsWith('执行异常') ? ' kpi-warn'
        : key === '待确认' ? ' kpi-pend' : '';
      if (key==='不计入统计') {
        const stats = scopeTotals;
        const breakdown = opt.record_usage
          ? ` title="${html(`调试 ${stats['调试记录']} 条 · 历史排除待核实 ${stats['历史排除']} 条`)}"` : '';
        return `<div class="kpi${tone}"${breakdown}><span>未纳入正式</span><strong>${html(stats[key])}</strong></div>`;
      }
      const label = key === '纳入统计' ? '正式测试' : key === '执行异常合计' ? '执行异常' : outcomeLabel(key);
      return `<div class="kpi${groupStart}${tone}"><span>${html(label)}</span><strong>${html(scopeTotals[key])}</strong></div>`;
    }).join('');
  $('record-count').textContent = `显示 ${state.rows.length} / ${scopeTotals['总记录']} 条`;
  selectOptions($('mode'),opt.modes.filter(mode=>mode!=='放置错误').map(mode=>[mode,outcomeLabel(mode)]),'全部');
  selectOptions($('task_number'),[...opt.task_numbers,['__empty__','未填写']],'全部');
  selectOptions($('route'),opt.routes,'全部');
  selectOptions($('color'),opt.colors,'全部');
  selectOptions($('issue'),[...new Set([...opt.failure_reasons,...opt.issues]),['__empty__','未填写']],'全部');
  selectOptions($('pick_method'),[...state.methods.pick_method,['__empty__','未填写']],'全部');
  selectOptions($('place_method'),[...state.methods.place_method,['__empty__','未填写']],'全部');
  const phaseOptions = state.phases.map(x=>[x.id,`${x.started.slice(11,19)} · ${x.name}`]);
  selectOptions($('phase_single_id'),phaseOptions,null,previousStart || state.phases[0]?.id);
  selectOptions($('phase_start_id'),phaseOptions,null,previousStart || state.phases[0]?.id);
  selectOptions($('phase_end_id'),phaseOptions,null,previousEnd || state.phases.at(-1)?.id);
  $('phase_scope').value = scopeMode;
  $('phase-single-wrap').hidden = scopeMode!=='single';
  $('phase-start-wrap').hidden = scopeMode!=='range';
  $('phase-end-wrap').hidden = scopeMode!=='range';
  $('time-start-wrap').hidden = scopeMode!=='after' && scopeMode!=='time_range';
  $('time-end-wrap').hidden = scopeMode!=='time_range';
  $('time-start-caption').textContent = scopeMode==='after' ? '起始' : '开始';
  if (!$('destination').value) $('destination').value = state.directory;
  $('empty-records').hidden = Boolean(state.rows.length);
  const palletflow = state.connection.data_format === 'palletflow';
  $('empty-records').textContent = palletflow && !state.all_totals['总记录']
    ? '当天没有已同步的作业执行记录。可展开下方查看当天感知目录。'
    : '当前范围没有记录。读取机器人记录，或手工新增一次测试。';
  $('perception-panel').hidden = !palletflow;
  const key = palletflow ? `${state.profile}/${state.day}` : null;
  if (key !== perceptionKey) {
    perceptionKey = key;
    $('perception-status').textContent = '';
    $('perception-rows').replaceChildren();
    if (key && $('perception-panel').open) void loadPerception();
  }
  $('records').innerHTML = [...state.rows].reverse().map(r=>{
    const style = r.outcome==='放置成功' ? 'pass' : r.outcome==='放置失败' ? 'fail' : r.outcome==='执行异常' ? 'warn' : '';
    const pending = r.outcome === '待确认';
    const title = [r.issue,r.direction,r.description,r.source_warning].filter(Boolean).join(' · ');
    return `<tr data-record="${r.id}" class="record-row${pending ? ' is-pending' : ''}"><td class="seq">${r.seq}</td><td class="time" title="${html(r.occurred)}">${html(r.occurred.slice(11,19))}</td><td><span class="task">${html(r.task_number || '—')}</span></td>
      <td class="slots">${html(r.pick_slot || '—')} <span>→</span> ${html(r.place_slot || '—')}</td>
      <td>${html(r.pick_method || '—')}</td><td>${html(r.place_method || '—')}</td><td>${html(r.color)}</td>
      <td title="${html(title)}"><span class="tag ${style}">${html(outcomeLabel(r.outcome))}</span>${r.excluded ? ` <span class="tag tag-usage">${html(usageLabels[r.record_usage] || usageLabels.legacy)}</span>` : ''}${recordIssueLabel(r) && !pending ? ` <small>${html(recordIssueLabel(r))}</small>` : ''}</td>
      <td>${logStatusHtml(r.pick_status, r.place_status)}</td><td class="note">${html(r.phase)}</td>
      <td><button type="button" class="record-link${pending ? ' is-confirm' : ''}" aria-label="编辑第 ${r.seq} 条记录" title="编辑第 ${r.seq} 条记录">${pending ? '确认' : '编辑'}</button></td></tr>`;
  }).join('');
  syncFilterIndicators();
  renderGroups();
}

function renderGroups() {
  const groups = state.groups.filter(g=>g.dimension===$('dimension').value);
  $('stats-note').textContent = `当前范围 ${state.stats['总记录']} 条 · 正式测试 ${state.stats['纳入统计']} 条 · 正式测试放置到位率 ${state.stats['到位率']}`;
  $('groups').innerHTML = groups.map((g,i)=>{
    const pctMatch = /([\d.]+)%/.exec(String(g['到位率'] || ''));
    const pct = pctMatch ? Number(pctMatch[1]) : 0;
    return `<tr><td>${html(g.group)}</td>${['总记录','抓取成功','已放置','放置错误','执行异常','待确认'].map(k=>`<td class="num">${html(g[k])}</td>`).join('')}<td class="num"><span class="rate-cell">${html(g['到位率'])}${pctMatch ? `<meter class="rate-meter" min="0" max="100" value="${pct}" aria-label="到位率"></meter>` : ''}</span></td><td><button type="button" data-group="${i}">查看明细</button></td></tr>`;
  }).join('');
}

async function load() {
  if (!day()) return;
  const version = ++loadVersion;
  const path = `/api/state?${params(currentQuery())}`;
  const next = await api(path);
  if (version!==loadVersion || path !== `/api/state?${params(currentQuery())}`) return;
  const switched = next.server_robot && state && state.profile!==next.profile;
  state = next;
  if (switched) {
    ++jobPollVersion;
    jobs = [];
    clearCatalog();
    void guard(restoreJob)();
  }
  render();
}

function groupedFilter(index) {
  const group = state.groups.filter(g=>g.dimension===$('dimension').value)[index];
  $('record_usage').value = 'formal';
  for (const [key,value] of Object.entries(group.values)) {
    const filter = $(key === 'phase' ? 'phase_single_id' : key);
    if (!filter) continue;
    if (key==='phase') {
      $('phase_scope').value = 'single';
      filter.value = state.phases.find(p=>p.name===value)?.id ?? '';
      continue;
    }
    filter.value = value;
  }
}

function showMachine(row) {
  const log = row?.robot_message || '';
  $('machine-log').open = false;
  $('machine-log').hidden = !log;
  $('machine-log-preview').textContent = log;
  $('machine-log-full').textContent = log;
  if (!row?.source) {
    $('machine-meta').textContent = row ? '手工记录' : '';
    return;
  }
  const grab = `抓取${row.pick_status}${row.robot_pick_code ? `（${row.robot_pick_code}）` : ''}`;
  const place = `放置${row.place_status}${row.robot_place_code ? `（${row.robot_place_code}）` : ''}`;
  const source = [row.source, row.task_id && `任务 ${row.task_id}`,
    row.source_time && `JSON 开始 ${row.source_time.slice(11,19)}`].filter(Boolean).join(' · ');
  $('machine-meta').textContent = [`机器人日志状态：${grab}／${place}`, `源记录：${source}`, row.source_warning].filter(Boolean).join('\n');
}

function fillEditor(payload={}) {
  const row = payload.record;
  const loggedFailure = ['失败','中断'].includes(row?.pick_status) || ['失败','中断'].includes(row?.place_status);
  const explicitFailureText = /步骤失败|\btimeout\b|timed out|exceeded its deadline|0x010E0011|超时|手动停止|执行已中断|执行已停止|站位动作已收到停止请求|0x010E0023|the call was canceled|底盘任务执行失败|底盘任务已取消|现场感知失败|layer1\s+occupancy\s+failed|持箱复核失败|放箱复核失败|目标下方未检测到支撑箱|STATION-PICK-EMPTY|STATION-POST_PROCESS|STATION-PLACE-MOTION|(?:place|pick|transit|nav|retreat|advance)_[a-z0-9_]+:/i.test(row?.robot_message || '');
  robotErrorPrefill = Boolean(row?.source && !row.edited && row.outcome==='执行异常' && (loggedFailure || explicitFailureText));
  recordRevision = row?.revision;
  candidateRevisions = new Map((payload.candidates || []).map(row=>[String(row.id), row.revision]));
  const audit = $('record-editor-audit');
  audit.hidden = !shared || !row?.updated_at;
  audit.textContent = row?.updated_at ? `录入：${row.created_by || '—'} · 修改：${row.updated_by || '—'} · ${new Date(row.updated_at).toLocaleString()}` : '';
  $('reload-conflict').hidden = true;
  const opt = state.options;
  const time = row?.occurred || (day()===state.now.slice(0,10) ? localTimestamp() : day()+'T12:00:00');
  const phase = [...state.phases].reverse().find(x=>x.started.slice(0,19)<=time.slice(0,19)) || state.phases[0];
  fields('occurred').value = time.slice(0,19);
  fields('occurred').readOnly = Boolean(row?.source);
  $('time-source').textContent = row?.source ? '来自机器人执行目录' : '';
  const missingRobotSlots = Boolean(row?.source) && (!row.pick_slot || !row.place_slot);
  $('record-details').open = !row?.source || missingRobotSlots;
  $('missing-robot-slots').hidden = !missingRobotSlots;
  fields('task_number').value = row?.task_number || '';
  const legacyUsage = (row?.record_usage || (row?.excluded ? 'legacy' : 'formal'))==='legacy';
  $('debug-control').hidden = legacyUsage;
  $('debug-record').checked = row?.record_usage==='debug';
  $('debug-record').disabled = !opt.record_usage;
  $('legacy-usage-control').hidden = !legacyUsage;
  $('legacy-usage').value = 'legacy';
  $('legacy-usage').disabled = !opt.record_usage;
  selectOptions(fields('phase_id'),state.phases.map(x=>[x.id,x.name]),null,row?.phase_id||phase.id);
  currentColorHint = payload.color_hint || null;
  const savedColor = row?.color && row.color !== '未知' ? row.color : '';
  const recommendedColor = currentColorHint?.color && opt.colors.includes(currentColorHint.color) ? currentColorHint.color : '';
  const initialColor = savedColor || recommendedColor || row?.color || '未知';
  const colorSelect = fields('color');
  colorSelect.dataset.savedColor = savedColor;
  selectOptions(colorSelect,[...opt.colors,['__custom__','添加新颜色…']],null,initialColor);
  fields('color_custom').value='';
  updateCustomColor();
  lowerRequest++;
  lowerHint = row?.lower_hint || {};
  selectOptions(fields('lower_color'),opt.colors,'自动推断',row?.lower_color||'');
  selectOptions(fields('outcome'),opt.outcomes,null,row?.outcome||'待确认');
  const issue = row?.outcome==='执行异常' ? row.issue : '';
  selectOptions(fields('issue'),[...new Set([...opt.issues,...(issue && issue!=='放偏' ? [issue] : [])])],
    '未选',issue==='放偏' ? '' : issue);
  fields('issue').dataset.original = issue==='放偏' ? issue : '';
  $('legacy-exception-note').hidden = issue!=='放偏';
  const failure = row?.outcome==='放置失败' ? row.issue : '';
  const legacyFailure = failure && !opt.failure_reasons.includes(failure) ? failure : '';
  selectOptions(fields('failure_reason'),opt.failure_reasons,'未选',legacyFailure ? '其他' : failure);
  fields('failure_reason').dataset.original = legacyFailure;
  $('legacy-failure-note').hidden = !legacyFailure;
  $('legacy-failure-note').textContent = legacyFailure ? `原失败原因：${legacyFailure}` : '';

  selectOptions(fields('direction'),opt.directions,'未选',row?.direction||'');
  $('pick-methods').innerHTML = options([...new Set([...opt.picks,...state.methods.pick_method])]);
  $('place-methods').innerHTML = options([...new Set([...opt.places,...state.methods.place_method])]);
  for (const key of ['pick_slot','place_slot','description','notes']) fields(key).value = row?.[key] || '';
  methodRequest++;
  methodHints = {};
  for (const [side, defaults] of [['pick',opt.picks],['place',opt.places]]) {
    const key = `${side}_method`;
    const select = fields(key);
    const logged = row?.[`robot_${key}`];
    const saved = row?.edited ? row[key] : '';
    const choices = [...new Set([...defaults,...state.methods[key],phase[key],row?.[key]].filter(Boolean))];
    delete select.dataset.userSelected;
    selectOptions(select,[['__auto__','自动推荐'], ...choices], '未填写', saved || (row?.edited ? '' : '__auto__'));
    if (logged) methodHints[side] = {method:logged, source:'log'};
  }
  renderMethodHints();
  $('edit-title').textContent = row ? `编辑第 ${row.seq} 条记录` : '手工新增测试';
  showMachine(row);
  $('photos').hidden = !row;
  $('robot-evidence').hidden = !row;
  $('photos').disabled = !row?.source;
  $('robot-evidence').disabled = !row?.source;
  $('link-box').hidden = !payload.candidates?.length;
  selectOptions($('link-candidate'),(payload.candidates||[]).map(x=>[x.id,`第 ${x.seq} 条 · ${x.occurred.slice(11,19)} · ${x.task_number || '未知任务'}`]),'选择候选','');
  renderQuick();
  updateLowerReview();
  renderPhotos(payload);
}

function updateLowerReview() {
  const outcome = fields('outcome').value;
  const placementFailed = outcome === '放置失败';
  $('failure-reason-field').hidden = !placementFailed;
  $('direction-field').hidden = !placementFailed;
  fields('direction').disabled = !placementFailed;
  $('exception-type-field').hidden = outcome!=='执行异常';
  $('robot-error-prefill').hidden = !robotErrorPrefill || outcome!=='执行异常';
  $('exception-fields').hidden = !['放置失败','执行异常'].includes(outcome) && !fields('description').value;
  const select = fields('lower_color');
  const slot = fields('place_slot').value.trim();
  const validSlot = /^[1-9]\d{0,2}-[1-9]\d{0,2}-[1-9]\d{0,2}$/.test(slot);
  const firstLayer = validSlot && slot.endsWith('-1');
  const inferred = lowerHint.status === 'inferred';
  $('lower-review').hidden = !validSlot && !select.value;
  select.hidden = select.disabled = firstLayer;
  select.options[0].textContent = inferred ? `自动推断（${lowerHint.color}）` : '自动推断';
  const source = inferred
    ? `自动推断为${lowerHint.color}，依据第 ${lowerHint.seq} 条${lowerHint.task ? `（任务 ${lowerHint.task}）` : ''}放在 ${lowerHint.slot} 的记录。`
    : '推断失败，请手动选择';
  $('lower-color-note').textContent = firstLayer ? '首层，无下层箱子。'
    : `${select.value ? '已选手动颜色，保存后优先使用。' : ''}${source}`;
}

async function refreshLowerHint() {
  const ticket = ++lowerRequest;
  lowerHint = {};
  updateLowerReview();
  const slot = fields('place_slot').value.trim();
  const occurred = fields('occurred').value;
  if (!/^[1-9]\d{0,2}-[1-9]\d{0,2}-[1-9]\d{0,2}$/.test(slot) || slot.endsWith('-1') || !occurred) return;
  try {
    const next = await api('/api/lower-color',{day:day(),profile:state.profile,id:current,place_slot:slot,
                                           occurred,phase_id:fields('phase_id').value});
    if (ticket!==lowerRequest || !editDialog.open) return;
    lowerHint = next;
    updateLowerReview();
  } catch (error) {
    if (ticket===lowerRequest && editDialog.open) $('lower-color-note').textContent = `查询失败，可手工填写。${error.message}`;
  }
}

function renderMethodHints() {
  const phase = state.phases.find(item=>String(item.id)===fields('phase_id').value);
  for (const side of ['pick','place']) {
    const key = `${side}_method`;
    const select = fields(key);
    const automatic = select.querySelector('[value="__auto__"]');
    const hint = methodHints[side] || {};
    const logged = hint.source==='log' && hint.method;
    if (logged && (select.value==='__auto__' || (!select.value && !select.dataset.userSelected))) {
      select.value = logged;
    }
    automatic.hidden = Boolean(logged);
    automatic.textContent = hint.method ? `自动推荐（${hint.method}）` : hint.reason ? '暂无推荐' : '自动推荐';
    const fallback = phase?.[key] ? `阶段默认供参考为「${phase[key]}」。` : '';
    let note = hint.reason ? `${hint.reason}，可手动选择。${fallback}` : '正在读取推荐…';
    if (logged) {
      note = select.value===logged ? '来自机器人日志' : `机器人日志：${logged}`;
    } else if (hint.method) {
      const suggestion = select.value==='__auto__' ? '' : `建议「${hint.method}」 · `;
      note = `${suggestion}按格位推断 · ${hint.reason}`;
    }
    $(`${side}-method-note`).textContent = note;
  }
}

async function refreshMethodHints() {
  const ticket = ++methodRequest;
  methodHints = Object.fromEntries(Object.entries(methodHints).filter(([, hint])=>hint.source==='log'));
  renderMethodHints();
  const values = {day:day(), profile:state.profile, id:current};
  for (const key of ['pick_slot','place_slot','occurred','phase_id']) values[key] = fields(key).value.trim();
  try {
    const hints = values.occurred && values.phase_id ? await api('/api/method-hints',values) : {};
    if (ticket!==methodRequest || !editDialog.open || state.profile!==values.profile) return;
    const unavailable = {reason: '请先核对记录时间和测试阶段'};
    methodHints = {pick: hints.pick || methodHints.pick || unavailable,
                   place: hints.place || methodHints.place || unavailable};
  } catch (error) {
    if (ticket!==methodRequest || !editDialog.open || state.profile!==values.profile) return;
    const unavailable = {reason:'读取建议失败'};
    methodHints = {pick: methodHints.pick || unavailable, place: methodHints.place || unavailable};
  }
  renderMethodHints();
}

let currentColorHint = null;
function updateColorNote() {
  const note = $('color-note');
  if (!note) return;
  const select = fields('color');
  const val = select.value;
  const hint = currentColorHint;
  if (hint?.color) {
    if (val === hint.color) {
      const saved = select.dataset.savedColor || '';
      note.textContent = saved
        ? (hint.message || `与机器人视觉推荐一致（${hint.color}）`)
        : `${hint.message || `自动推荐（${hint.color}）`}（可手动修改）`;
    } else if (val === '__custom__') {
      note.textContent = `自定义颜色（机器人视觉推荐：${hint.color}）`;
    } else {
      note.textContent = `已手动选择（机器人视觉推荐：${hint.color}）`;
    }
  } else if (hint?.message) {
    note.textContent = hint.message;
  } else {
    note.textContent = '';
  }
}

function updateCustomColor() {
  const enabled = fields('color').value === '__custom__';
  $('custom-color').hidden = !enabled;
  fields('color_custom').required = enabled;
  updateColorNote();
}

const outcomeTips = {
  '待确认': '现场结果还没核实',
  '放置成功': '箱子已放下，位置符合要求',
  '放置失败': '箱子已放下，位置不符合要求，例如箱子放偏',
  '执行异常': '抓取失败、手动停止、机器人报错等，导致本次无法正常完成放置',
};

function renderQuick() {
  const results = $('quick-results');
  if (!results.childElementCount) {
    results.innerHTML = state.options.outcomes.map((status,index)=>`
      <div class="outcome-choice">
        <button type="button" data-outcome="${html(status)}" aria-describedby="outcome-tip-${index}">${html(outcomeLabel(status))}</button>
        <span class="outcome-tip" id="outcome-tip-${index}" role="tooltip">${html(outcomeTips[status])}</span>
      </div>`).join('');
  }
  const selected = fields('outcome').value;
  for (const button of results.querySelectorAll('button[data-outcome]')) {
    const pressed = button.dataset.outcome === selected;
    button.classList.toggle('selected',pressed);
    button.setAttribute('aria-pressed',String(pressed));
  }
}

function renderPhotos(payload) {
  const robot = state.server_robot ? `?${new URLSearchParams({robot_profile:state.profile})}` : '';
  $('record-images').innerHTML = (payload.record?.evidence || []).map(photo => {
    const url = `/image/${photo.id}${robot}`;
    const pending = removedFieldPhotos.has(photo.id);
    const controls = photo.kind === '现场'
      ? `<div class="field-photo-actions"><small data-photo-status role="status">${pending ? '待移除（保存后生效）' : '现场照片默认附带'}</small>
          <button type="button" data-remove-field-photo="${photo.id}" ${savingRecord ? 'disabled' : ''}>${pending ? '撤销移除' : '移除'}</button></div>`
      : `<label><input type="checkbox" data-image="${photo.id}" ${(photoFlags.get(photo.id) ?? photo.export_selected) ? 'checked' : ''}> 随报告导出</label>`;
    return `<figure class="${pending ? 'photo-pending-removal' : ''}"><a href="${url}" target="_blank" rel="noopener"><img src="${url}" alt="${html(photo.label)}"></a>
      <figcaption>${html(photo.label)}</figcaption>${controls}</figure>`;
  }).join('');
  const hint = payload.color_hint;
  if (hint && (hint.color || hint.message)) {
    currentColorHint = hint;
    const colorSelect = fields('color');
    if (hint.color && !colorSelect.dataset.savedColor && colorSelect.value === '未知' && state.options.colors.includes(hint.color)) {
      colorSelect.value = hint.color;
    }
    updateColorNote();
  }
  $('color-hint').textContent = hint?.source === 'palletflow' ? '' : (hint?.color ? `疑似${hint.color} · ${hint.message}` : hint?.message || '');
}

async function openRecord(id) {
  const profile = state.profile;
  const payload = id ? await api(`/api/record/${id}?${params({})}`) : {};
  if (profile!==state.profile) return;
  if (!editDialog.open || current !== id) clearPendingPhotos();
  current = id;
  editorRobotProfile = profile;
  photoFlags.clear();
  removedFieldPhotos.clear();
  fillEditor(payload);
  notice('',false,'editor-notice');
  if (!editDialog.open) editDialog.showModal();
  void refreshMethodHints();
}

function bytes(count) { return count>=1048576 ? `${(count/1048576).toFixed(1)} MB` : `${(count/1024).toFixed(1)} KB`; }

function remainingTime(seconds) {
  const minutes = Math.ceil(seconds / 60);
  return seconds < 60 ? '不到 1 分钟' : minutes < 60 ? `约 ${minutes} 分钟` : `约 ${Math.floor(minutes/60)} 小时 ${minutes%60} 分钟`;
}

function placeJobbar() {
  if (!shared) return;
  const bar = $('jobbar');
  if (viewName==='exports' && $('raw-download').open) {
    if (bar.parentElement !== $('raw-job-area')) $('raw-job-area').append(bar);
  } else if (bar.parentElement === $('raw-job-area')) {
    $('notice').before(bar);
  }
}

function renderJob() {
  $('photos').disabled = jobRequestPending || (!queueAvailable && isActive()) || jobs.some(job=>job.name==='读取抓取箱体照片' && jobActive(job));
  updateDownloadButton();
  const visible = jobs.filter(job=>jobActive(job) || !dismissedJobs.has(job.id));
  if (shared) visible.reverse();
  const bar = $('jobbar');
  bar.hidden = !visible.length;
  const focused = bar.contains(document.activeElement) ? document.activeElement.dataset : null;
  bar.innerHTML = visible.map(job=>{
    const {day, scope, filters, record, destination, start, end, selected_count} = job.params;
    const state = job.state;
    const download = job.name === '下载原始数据';
    const range = {all:'全天全部', selected:'手动勾选', timed:'时段全部', filtered:filters?.mode || '筛选记录'}[scope];
    const timeRange = start || end ? `${start || '00:00'}–${end || '23:59'}` : '';
    const title = [job.name, day, outcomeLabel(range), timeRange, selected_count != null && `${selected_count} 条记录`, record && `记录 ID ${record}`].filter(Boolean).join(' · ');
    const packedAt = shared && job.archive?.packed_at;
    const finished = packedAt ? new Date(packedAt) : null;
    const timestamp = finished && Number.isFinite(finished.getTime())
      ? `<span class="job-packed" title="按浏览器本地时区显示">打包完成：<time datetime="${finished.toISOString()}">${html(packedTime.format(finished))}</time></span>` : '';
    const status = {queued:'排队中', running:'运行中', pausing:'正在暂停', paused:'已暂停', cancelling:'正在取消', cancelled:'已取消', done:'已完成', partial:'部分完成', failed:'失败'}[state];
    const progress = job.total ? `${job.done}/${job.total} 项` : job.stage==='计算文件数和大小' ? `已发现 ${job.found || 0} 个文件` : '';
    const byteProgress = download && job.bytes > 0 && Number.isFinite(job.processed_bytes);
    const moving = state==='running' && byteProgress && job.stage==='下载原始文件' && job.speed > 0;
    const remaining = moving && !job.error_count && job.processed_bytes < job.bytes
      ? `预计剩余 ${remainingTime((job.bytes-job.processed_bytes)/job.speed)}` : '';
    const detail = [status, job.priority && state==='queued' && '优先排队',
      job.resume_after_priority && state==='queued' && '等待优先任务结束后续传', job.stage, progress,
      byteProgress && `${bytes(job.processed_bytes)} / ${bytes(job.bytes)}`,
      !byteProgress && job.downloaded && `本次传输 ${bytes(job.downloaded)}`,
      moving && `${bytes(job.speed)}/s`, remaining, job.error_count && `${job.error_count} 项待处理`, job.message].filter(Boolean).join(' · ');
    const button = (action,label)=>`<button type="button" data-job="${html(job.id)}" data-action="${action}" ${jobRequestPending?'disabled':''}>${label}</button>`;
    const actions = [];
    if (!shared && queueAvailable && download && state==='queued' && !job.priority && Number.isFinite(jobs.find(other=>other.state==='running' && other.name==='下载原始数据')?.speed)) actions.push(button('priority','优先下载'));
    if (queueAvailable && download && ['queued','running'].includes(state)) actions.push(button('pause','暂停'));
    if (download && ['paused','partial','failed'].includes(state)) actions.push(button('resume',state==='paused'?'继续':'重试补传'));
    if (queueAvailable && download && ['queued','running','pausing','paused','partial','failed'].includes(state)) actions.push(button('cancel','取消下载'));
    if (!shared && download && job.path && !jobActive(job)) actions.push(button('open','打开下载目录'));
    if (shared && job.archive && ['done','partial'].includes(state)) {
      actions.push(`<a class="job-download" data-job="${html(job.id)}" data-action="download" href="${html(job.archive.url)}" download>下载${state==='partial'?'部分 ': ' '}ZIP</a>`);
    }
    if (!jobActive(job) && state!=='paused') actions.push(button('dismiss','关闭'));
    return `<div class="job ${['failed','partial'].includes(state)?'failed':''}">
      <div><strong>${html(title)}</strong>${timestamp}<div class="muted">${html(detail)}</div><div class="path">${html(job.path || destination)}</div>
      ${jobActive(job) && state!=='queued' ? `<progress aria-label="${html(title)}进度" ${byteProgress ? `max="${job.bytes}" value="${job.processed_bytes}"` : job.total ? `max="${job.total}" value="${job.done}"` : ''}></progress>` : ''}</div>
      <div class="actions">${actions.join('')}</div></div>`;
  }).join('');
  if (focused) [...bar.querySelectorAll('[data-job]')].find(b=>b.dataset.job===focused.job && b.dataset.action===focused.action)?.focus({preventScroll:true});
}

async function restoreJob() {
  const version = ++jobPollVersion;
  clearTimeout(pollId);
  try {
    let result;
    let available = true;
    try {
      result = await api('/api/jobs');
    } catch (error) {
      if (error.status !== 404) throw error;
      // The running service may still be finishing a download on the previous version.
      available = false;
      const {job} = await api('/api/jobs/latest');
      result = {jobs:job ? [job] : []};
    }
    if (version !== jobPollVersion) return;
    queueAvailable = available;
    jobs = result.jobs;
    renderJob();
    for (const job of jobs) {
      if (job.name !== '读取抓取箱体照片' || jobActive(job) || handledPhotos.has(job.id)) continue;
      handledPhotos.add(job.id);
      if (!$('edit-dialog').open || current !== job.params.record || state?.profile !== job.params.profile || day() !== job.params.day) continue;
      if (job.state === 'done') {
        const payload = await api(`/api/record/${current}?${params({})}`);
        if (!$('edit-dialog').open || current !== job.params.record || state?.profile !== job.params.profile || day() !== job.params.day) continue;
        renderPhotos(payload);
      }
      notice(job.message,job.state!=='done','editor-notice');
    }
  } finally {
    if (version === jobPollVersion) pollId = setTimeout(guard(restoreJob),isActive()?700:2500);
  }
}

async function startJob(path, data) {
  if (jobRequestPending) return;
  notice();
  const inline = shared && path === '/api/download';
  if (inline) notice('正在提交打包任务…',false,'raw-job-notice');
  jobRequestPending = true;
  renderJob();
  try {
    const submitted = await api(path,data);
    if (inline) {
      jobs = [...jobs.filter(job=>job.id!==submitted.id), submitted];
      renderJob();
      notice('打包任务已提交。完成后点击下方「下载 ZIP」，文件才会保存到本机。',false,'raw-job-notice');
      if ($('jobbar').parentElement === $('raw-job-area')) $('jobbar').firstElementChild?.scrollIntoView({block:'nearest'});
    }
    try { await restoreJob(); }
    catch (error) {
      if (!inline) throw error;
      notice(`任务已提交，暂时无法更新进度：${error.message}`,true,'raw-job-notice');
    }
  } finally {
    jobRequestPending = false;
    renderJob();
  }
}

function syncStatus(text, failed=false) {
  $('sync-status').textContent = text;
  lastScanFailed = failed;
  updateConnectionUi();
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
      lastScanFailed = false;
      lastScanError = '';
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
      const recent = result.latest ? ` · 最新执行 ${result.latest.slice(11,19)}` : state.connection.data_format === 'palletflow' ? ' · 当天未找到作业执行记录' : ' · 当天无机器人记录';
      syncStatus(`最近同步 ${lastSync.slice(11,19)}${recent}`);
    } catch (error) {
      if (day()!==selectedDay || syncRequest!==promise) return;
      lastScanOk = false;
      lastScanError = error.message || '';
      syncStatus(`${lastSync ? `上次同步 ${lastSync.slice(11,19)} · ` : ''}同步失败：${error.message}${$('auto-scan').checked ? ' · 将自动重试' : ''}`,true);
    } finally {
      if (syncRequest===promise) syncRequest = null;
    }
  })();
  syncRequest = promise;
  return promise;
}
const downloadOutcomes = {failures:'放置失败',anomalies:'执行异常'};
const rawScope = () => document.querySelector('[name="raw-scope"]:checked').value;
const rawTypeLabels = {
  'perc-grasp':'抓取感知','grasp-selection':'抓取选框','hold-verification':'持箱复核',
  'perc-place':'放置感知','place-selection':'放置选框','place-verification':'放箱复核',
  'wrist_capture':'手腕快拍','wrist_ibvs':'手腕微调'
};
const rawDataTypes = () => document.querySelector('[name="raw-type-mode"]:checked').value==='custom'
  ? [...document.querySelectorAll('[name="raw-type"]:checked')].map(input=>input.value) : null;
const reportMode = () => document.querySelector('[name="report-format"]:checked').value;
const materialPresets = {xlsx:['xlsx'],csv:['csv'],pdf:['pdf'],zip:['xlsx','csv','pdf','photos','portable']};
const materialDescriptions = {xlsx:'测试明细、统计汇总和异常明细。',csv:'测试明细，便于脚本读取和跨日合并。',
  pdf:'适合直接阅读和分享，可附报告照片。',zip:'包含 Excel、CSV、PDF、现场照片、已标记导出的机器人照片及可导入数据。',custom:'按需选择文件；多项打包成一个 ZIP。'};
let optionalPortable = false;
function materialParts() {
  const mode = reportMode();
  const files = mode==='custom' ? [...document.querySelectorAll('[name="material-part"]:checked')].map(input=>input.value) : materialPresets[mode];
  return mode!=='zip' && optionalPortable ? [...files,'portable'] : files;
}
const outcomeModes = {'放置未到位':'放置错误','执行异常':'执行异常','待确认':'待确认'};
const formatNames = {xlsx:'Excel',csv:'CSV',pdf:'PDF',zip:'测试资料包 ZIP'};
const timeFilter = () => [$('remote-start').value,$('remote-end').value];
const invalidTime = () => { const [start,end] = timeFilter(); return Boolean(start && end && start>end); };

function clearCatalog() {
  catalogRequest++;
  catalog = null;
  chosenSources.clear();
  renderCatalog();
}

function openDelivery() {
  if (!$('remote-day').value) $('remote-day').value = day();
  if (!$('report-day').value) $('report-day').value = day();
  if (!$('report-end').value) $('report-end').value = $('report-day').value;
  void refreshDeliverySources().then(updateReport).catch(error=>notice(error.message,true,'delivery-import-note'));
  if (state.server_robot && state.connection.selected && $('raw-download').open && !catalog) void loadCatalog();
}

const PERCEPTION_STAGES = {
  'perc-grasp': '抓取感知',
  'grasp-selection': '抓取选框',
  'hold-verification': '持箱复核',
  'perc-place': '放置感知',
  'place-selection': '放置选框',
  'place-verification': '放箱复核',
  'wrist_ibvs': '手腕微调',
  'wrist_capture': '手腕快拍',
};

function perceptionTime(folder) {
  let m = /^(\d{2})-(\d{2})-(\d{2})-/.exec(folder);
  if (m) return `${m[1]}:${m[2]}:${m[3]}`;
  m = /^(\d{2})(\d{2})(\d{2})_/.exec(folder);
  if (m) return `${m[1]}:${m[2]}:${m[3]}`;
  m = /^\d{8}-(\d{2})(\d{2})(\d{2})-/.exec(folder);
  if (m) return `${m[1]}:${m[2]}:${m[3]}`;
  return folder.slice(0, 8);
}

async function loadPerception() {
  const key = perceptionKey;
  if (!key || !$('perception-panel').open) return;
  const status = $('perception-status');
  status.textContent = '正在读取当天的全部视觉感知与复核归档目录…';
  try {
    const result = await api('/api/download-catalog',{day:state.day,profile:state.profile});
    if (key !== perceptionKey) return;
    const attempts = result.perception || [];
    const counts = new Map();
    for (const row of attempts) counts.set(row.stage, (counts.get(row.stage) || 0) + 1);
    const parts = Object.entries(PERCEPTION_STAGES)
      .filter(([stage]) => counts.get(stage))
      .map(([stage, label]) => `${label} ${counts.get(stage)}`);
    for (const [stage, count] of counts.entries()) {
      if (!PERCEPTION_STAGES[stage]) parts.push(`${stage} ${count}`);
    }
    status.textContent = parts.length
      ? `${parts.join(' · ')}（共 ${attempts.length} 个目录）。每个目录记录一次感知/复核归档，独立于作业统计。`
      : '当天暂无视觉感知与复核归档目录。';
    $('perception-rows').innerHTML = [...attempts]
      .sort((a,b)=>perceptionTime(b.folder).localeCompare(perceptionTime(a.folder)) || b.path.localeCompare(a.path))
      .map(row=>`<tr><td>${html(perceptionTime(row.folder))}</td><td>${html(PERCEPTION_STAGES[row.stage] || row.stage)}</td><td>${html(row.path)}</td></tr>`).join('');
  } catch (error) {
    if (key===perceptionKey) status.textContent = error.message;
  }
}

$('perception-panel').ontoggle = loadPerception;
$('perception-download').onclick = () => {
  $('remote-day').value = day();
  clearCatalog();
  showView('exports');
  if ($('raw-download').open) void loadCatalog();
  else $('raw-download').open = true;
  $('raw-download').scrollIntoView({block:'nearest'});
};

async function loadCatalog() {
  const selectedDay = $('remote-day').value;
  if (!selectedDay) return;
  const profile = state.profile;
  const ticket = ++catalogRequest;
  const button = $('load-catalog');
  button.disabled = true;
  $('catalog-note').textContent = '正在读取日期和执行目录…';
  try {
    const result = await api('/api/download-catalog',{day:selectedDay,profile});
    if (ticket!==catalogRequest || selectedDay!==$('remote-day').value || result.profile!==state.profile) return;
    catalog = result;
    const available = new Set(result.records.map(row=>row.source));
    for (const name of chosenSources) if (!available.has(name)) chosenSources.delete(name);
    selectOptions($('remote-day-options'),result.dates,'选择机器人日期',selectedDay);
    renderCatalog();
  } catch (error) {
    if (ticket!==catalogRequest) return;
    catalog = null;
    renderCatalog();
    $('catalog-note').textContent = error.message;
  } finally {
    if (ticket===catalogRequest) button.disabled = false;
  }
}

function visibleCatalog() {
  const [start,end] = timeFilter();
  const scope = rawScope();
  return invalidTime() ? [] : (catalog?.records || []).filter(row=>{
    const time = row.occurred.slice(11,16);
    return (!start || time>=start) && (!end || time<=end) && (!downloadOutcomes[scope] || row.outcome===downloadOutcomes[scope]);
  });
}

function updateDownloadButton() {
  const scope = rawScope();
  const rows = visibleCatalog();
  const types = rawDataTypes();
  const availableTypes = new Set((catalog?.perception || []).map(item=>item.stage));
  const typeAllowed = types===null || (types.length>0 && types.some(type=>availableTypes.has(type)));
  const wholeDay = scope==='all' && !timeFilter().some(Boolean) && catalog?.dates.includes(catalog.day);
  const unlinked = unlinkedDownloadCount();
  const selected = rows.filter(row=>chosenSources.has(row.source));
  const allowed = scope==='selected' ? selected.length : wholeDay || rows.length || unlinked;
  $('start-download').disabled = Boolean(jobRequestPending || (!queueAvailable && isActive()) || !catalog || !allowed || !typeAllowed);
  const count = scope==='selected' ? selected.length : rows.length;
  if (shared) {
    $('start-download').textContent = types ? (wholeDay ? '打包全天已选类型' : '打包所选原始数据') : wholeDay ? '打包全天原始数据' : downloadOutcomes[scope] ? `打包${outcomeLabel(downloadOutcomes[scope])}记录` : '打包所选原始数据';
    return;
  }
  $('start-download').textContent = queueAvailable && isActive() ? '加入下载队列' : types && wholeDay ? '下载全天已选类型' : wholeDay ? '下载全天原始数据' : downloadOutcomes[scope] ? `下载${outcomeLabel(downloadOutcomes[scope])}` : count ? `下载 ${count} 条` : '开始下载';
}

function unlinkedDownloadCount() {
  if (invalidTime()) return 0;
  const [start,end] = timeFilter();
  const times = catalog?.unlinked_times[downloadOutcomes[rawScope()]] || [];
  return times.filter(time=>(!start || time>=start) && (!end || time<=end)).length;
}

function renderCatalog() {
  const rows = visibleCatalog();
  const types = rawDataTypes();
  $('raw-type-fieldset').hidden = !catalog?.palletflow;
  $('raw-type-options').hidden = types===null;
  const selectable = rawScope()==='selected';
  $('catalog-note').textContent = catalog ? `机器人有 ${catalog.dates.length} 个日期目录 · 本日 ${catalog.records.length} 条${catalog.palletflow ? '已同步作业' : '执行目录'}` : '选择日期后读取机器人目录。';
  const outcome = downloadOutcomes[rawScope()];
  const unlinked = unlinkedDownloadCount();
  const missing = unlinked ? ` 另有 ${unlinked} 条仅有本地记录，随清单保存。` : '';
  $('scope-note').textContent = invalidTime() ? '起始时间不能晚于结束时间。' : selectable ? '勾选要下载的记录。时间留空可查看全天。' : outcome ? `按现场结果「${outcome}」筛选。${missing}` : catalog?.palletflow ? (timeFilter().some(Boolean) ? '按作业开始时间筛选，只下载作业明确关联的目录。' : '全部类型时包含当天全部归档目录，包括未关联数据。') : timeFilter().some(Boolean) ? '下载时间范围内的完整执行目录，含结束时间所在分钟。' : '时间留空时，下载日期目录内的全部原始文件。';
  if (catalog?.palletflow && (selectable || outcome)) $('scope-note').textContent += ' 未关联的作业会列入清单。';
  if (catalog?.palletflow) {
    const availableTypes = new Set((catalog.perception || []).map(item=>item.stage));
    const summary = types===null ? '全部类型（包含未关联目录）' : types.map(type=>`${rawTypeLabels[type]}（${type}）`).join('、') || '尚未选择';
    const missingTypes = types?.filter(type=>!availableTypes.has(type)) || [];
    $('scope-note').textContent += ` 本次下载：${summary}。` + (missingTypes.length ? `当天无数据：${missingTypes.map(type=>rawTypeLabels[type]).join('、')}。` : '');
  }
  $('catalog-empty').hidden = Boolean(rows.length);
  $('catalog-empty').textContent = catalog ? '当前范围没有匹配的执行目录。' : '加载后在这里预览当天的执行目录。';
  $('catalog-rows').innerHTML = rows.map(row=>`<tr><td><input type="checkbox" value="${html(row.source)}" aria-label="勾选 ${html(row.occurred.slice(11,19))} ${html(row.pick_slot)} 到 ${html(row.place_slot)}" ${selectable?'':'disabled'} ${selectable && chosenSources.has(row.source)?'checked':''}></td><td class="time">${html(row.occurred.slice(11,19))}</td><td title="${html(row.source)}">${row.task_number?`<strong>${html(row.task_number)}</strong>　`:''}${html(row.pick_slot)} → ${html(row.place_slot)}</td><td><span class="tag ${row.outcome==='放置失败'?'fail':row.outcome==='执行异常'?'warn':row.outcome==='放置成功'?'pass':''}">${html(outcomeLabel(row.outcome))}</span></td></tr>`).join('');
  const select = $('select-visible');
  const selected = selectable ? rows.filter(row=>chosenSources.has(row.source)).length : 0;
  select.disabled = !selectable || !rows.length;
  select.checked = Boolean(selected && selected===rows.length);
  select.indeterminate = Boolean(selected && selected<rows.length);
  updateDownloadButton();
}

async function startDownload() {
  const scope = rawScope();
  const [start,end] = timeFilter();
  if (!catalog || invalidTime()) return;
  const data = {day:catalog.day,profile:catalog.profile,start,end};
  const types = rawDataTypes();
  if (types!==null) data.data_types = types;
  if (!shared) data.destination = $('destination').value;
  const rows = visibleCatalog();
  if (downloadOutcomes[scope]) Object.assign(data,{scope:'filtered',filters:{mode:downloadOutcomes[scope]}});
  else if (scope==='selected' || start || end) Object.assign(data,{scope:scope==='selected'?'selected':'timed',sources:rows.filter(row=>scope!=='selected' || chosenSources.has(row.source)).map(row=>row.source)});
  else data.scope = 'all';
  await startJob('/api/download',data);
}

async function pickFolder(path) {
  const ticket = ++folderRequest;
  notice('正在读取本机目录…',false,'folder-notice');
  try {
    const result = await api('/api/download-folders',{path});
    if (ticket!==folderRequest) return;
    folder = result;
    $('folder-path').textContent = folder.path || '此电脑';
    $('folder-up').disabled = !folder.parent;
    $('use-folder').disabled = !folder.path;
    $('folder-list').innerHTML = folder.folders.map((item,index)=>`<button data-folder="${index}" type="button">${html(item.name)}</button>`).join('');
    notice(folder.folders.length?'':'当前没有子目录。',false,'folder-notice');
  } catch (error) {
    if (ticket===folderRequest) notice(error.message,true,'folder-notice');
  }
}

function reportFilters() {
  const scope = $('report-scope').value;
  const source = $('delivery-source').value;
  const query = scope==='errors' ? {mode:'放置错误'} : scope==='anomalies' ? {mode:'执行异常'}
    : scope==='filtered' && !source ? filters() : {};
  if (scope==='filtered' && !source && $('phase_scope').value!=='all') {
    const selection = phaseFilters();
    if (selection.phase_scope==='single') query.phase_id = selection.phase_start_id;
    else if (selection.phase_scope==='range') {
      const first = state.phases.findIndex(p=>String(p.id)===selection.phase_start_id);
      const last = state.phases.findIndex(p=>String(p.id)===selection.phase_end_id);
      if (first < 0 || last < first) throw new Error('请先选择正确的阶段区间');
      query.phase_ids = state.phases.slice(first,last+1).map(p=>p.id).join(',');
    } else if (selection.phase_scope==='after') {
      if (selection.time_start) query.time_start = selection.time_start;
    } else if (selection.phase_scope==='time_range') {
      if (selection.time_start && selection.time_end && selection.time_start > selection.time_end) {
        throw new Error('开始时间不能晚于结束时间');
      }
      if (selection.time_start) query.time_start = selection.time_start;
      if (selection.time_end) query.time_end = selection.time_end;
    }
  }
  if ($('report-omit-debug').checked) query.omit_debug = '1';
  if (source || $('report-day').value!==day() || $('report-end').value!==day()) {
    delete query.phase_id;
    delete query.phase_ids;
    delete query.time_start;
    delete query.time_end;
  }
  return query;
}

const deliveryQuery = () => new URLSearchParams({day:$('report-day').value,end:$('report-end').value,
  dataset:$('delivery-source').value,...reportFilters()});

async function refreshDeliverySources(selected = $('delivery-source').value) {
  const {sources} = await api('/api/delivery-sources');
  const labels = sources.map(s=>[s.id,`${s.label} · ${s.id.slice(0,6)}`]);
  selectOptions($('delivery-source'), [['','本机测试台账'],...labels], null,selected);
}

async function renderReceived(query, ticket) {
  const display = $('received-records');
  const dataset = query.get('dataset');
  display.hidden = !dataset;
  if (!dataset) return;
  const result = $('received-outcome').value;
  const usage = $('received-usage').value;
  if (result && $('report-scope').value==='all' && result!=='放置到位') query.set('mode',outcomeModes[result]);
  if ($('report-scope').value==='all' && result==='放置到位') query.set('mode','放置成功');
  if (usage) query.set('record_usage',usage);
  const {stats,rows} = await api(`/api/delivery-records?${query}`);
  if (ticket!==reportRequest) return;
  $('received-summary').textContent = `当前查看 ${stats['总记录']} 条 · 正式放置到位率 ${stats['到位率']} · 执行异常 ${stats['执行异常合计']} 条`;
  $('received-rows').innerHTML = rows.map(r=>`<tr><td>${html(r.occurred.slice(0,19).replace('T',' '))}<br><small>原序号 ${html(r.seq)} · 任务 ${html(r.task_number || '—')}</small></td>
    <td>${html(r.pick_slot || '—')} → ${html(r.place_slot || '—')}<br><small>${html(r.phase)} · ${html(r.color)}／${html(r.lower_report)}</small></td>
    <td>${html(outcomeLabel(r.outcome))}<br><small>${html(usageLabels[r.record_usage])}${recordIssueLabel(r) ? ` · ${html(recordIssueLabel(r))}` : ''}</small></td>
    <td><details><summary>查看详情${r.evidence.length ? ` · ${r.evidence.length} 张照片` : ''}</summary><p>${html(r.robot_message || '无机器人日志')}</p>
    <p>${html(r.pick_method)} · ${html(r.place_method)} · ${html(r.pick_status)}／${html(r.place_status)}</p>
    ${r.description ? `<p>说明：${html(r.description)}</p>` : ''}${r.notes ? `<p>备注：${html(r.notes)}</p>` : ''}
    ${r.source ? `<p>源记录：${html(r.source)}</p>` : ''}${r.evidence.map(photo=>`<a href="/image/${photo.id}?${html(new URLSearchParams({dataset,...(state.server_robot?{robot_profile:state.profile}:{})}))}" target="_blank" rel="noopener">${html(photo.label || '查看照片')}</a>`).join(' · ')}</details></td></tr>`).join('')
    || '<tr><td colspan="4">没有匹配的记录。</td></tr>';
}

async function updateReport() {
  const parts = materialParts();
  const source = $('delivery-source').value;
  const button = $('report-export');
  const ticket = ++reportRequest;
  const summary = $('report-summary');
  const mode = reportMode();
  const complete = mode==='zip';
  $('material-parts').hidden = mode!=='custom';
  $('material-format-note').textContent = materialDescriptions[mode];
  $('report-photos').hidden = complete || !parts.some(p=>p==='pdf' || p==='photos');
  $('material-portable').checked = complete || optionalPortable;
  $('material-portable').disabled = complete;
  $('material-portable-note').textContent = complete
    ? '测试资料包固定包含可导入数据，收到 ZIP 的同事可直接导入。'
    : '勾选后导出 ZIP，同事可在工具里加载、筛选和统计。';
  $('delivery-label-wrap').hidden = !parts.includes('portable') || !!source;
  const photoPolicy = $('photo-policy');
  photoPolicy.querySelector('[value="all"]').hidden = mode!=='custom';
  if (mode!=='custom' && photoPolicy.value==='all') photoPolicy.value = 'default';
  $('received-outcome').disabled = $('report-scope').value!=='all';
  const filteredOption = $('report-scope').querySelector('[value="filtered"]');
  filteredOption.disabled = !!source;
  if (source && $('report-scope').value==='filtered') $('report-scope').value = 'all';
  const single = parts.length===1 && ['xlsx','pdf','csv'].includes(parts[0]);
  button.textContent = complete ? '导出测试资料包' : single ? `导出 ${formatNames[parts[0]]}` : '导出测试资料 ZIP';
  button.disabled = true;
  $('received-records').hidden = true;
  if (!$('report-day').value || !$('report-end').value) { summary.textContent = '请选择开始和结束日期。'; return; }
  summary.textContent = '正在核对记录…';
  try {
    const query = deliveryQuery();
    const {stats,photos} = await api(`/api/delivery-preview?${photoQuery(new URLSearchParams(query))}`);
    if (ticket!==reportRequest) return;
    button.disabled = !parts.length || !stats['总记录'];
    summary.textContent = `范围内 ${stats['总记录']} 条 · 正式测试 ${stats['纳入统计']} 条 · 调试 ${stats['调试记录']} 条 · 历史排除待核实 ${stats['历史排除']} 条`;
    if (parts.some(part=>part==='pdf' || part==='photos') && photos) {
      summary.textContent += ` · 附带 ${photos.field} 张现场照片、${photos.robot} 张机器人照片`;
    }
    await renderReceived(query,ticket);
  } catch (error) {
    if (ticket===reportRequest) summary.textContent = error.message;
  }
}

function photoQuery(query) {
  const mode = reportMode();
  const policy = mode==='zip' ? 'default' : $('photo-policy').value;
  if (mode==='custom' && policy==='all') query.set('all_photos','1');
  if (policy==='none') query.set('images',',');
  return query;
}

async function exportFile() {
  const parts = materialParts();
  const query = deliveryQuery();
  query.set('parts',parts.join(','));
  const source = $('delivery-source');
  const label = source.value ? source.selectedOptions[0].textContent.replace(/ · [a-f0-9]{6}$/,'') : $('delivery-label').value;
  query.set('label',label);
  photoQuery(query);
  const button = $('report-export');
  button.disabled = true;
  try {
    const response = await request(`/export/materials?${query}`);
    const name = /filename\*=UTF-8''([^;]+)/i.exec(response.headers.get('Content-Disposition') || '');
    const link = document.createElement('a');
    link.href = URL.createObjectURL(await response.blob());
    link.download = name ? decodeURIComponent(name[1]) : '搬箱测试资料';
    link.click();
    setTimeout(()=>URL.revokeObjectURL(link.href),1000);
  } finally { void updateReport(); }
}

let pendingDelivery = null;
async function inspectDelivery() {
  const input = $('delivery-file');
  const file = input.files[0];
  if (!file) return;
  input.value = '';
  if (file.size>64*1024*1024) throw new Error('交接包超过 64 MiB，请分批导出');
  notice('正在校验交接包…',false,'delivery-import-note');
  const r = await api('/api/import-delivery',file,true);
  pendingDelivery = {file,r};
  $('delivery-review-source').textContent = `${r.label} · ${r.days[0]}${r.days.length>1 ? ` 至 ${r.days.at(-1)}` : ''}`;
  $('delivery-review-counts').textContent = `共 ${r.total} 条记录、${r.photos} 张照片 · 新增 ${r.new} · 重复 ${r.duplicates} · 冲突 ${r.conflicts}`;
  $('delivery-review-overlap').textContent = r.overlap ? `${r.overlap} 条的执行目录与当前本机台账相同；两边仍分开统计。` : '';
  $('delivery-review-conflicts').innerHTML = r.examples.map(text=>`<li>${html(text)}</li>`).join('');
  $('delivery-review').returnValue = '';
  $('delivery-review').showModal();
  notice('',false,'delivery-import-note');
}

async function finishDelivery() {
  const pending = pendingDelivery;
  pendingDelivery = null;
  if (!pending || $('delivery-review').returnValue!=='confirm') return;
  const r = await api(`/api/import-delivery?${new URLSearchParams({confirm:pending.r.token})}`,pending.file,true);
  await refreshDeliverySources(r.origin);
  $('report-day').value = r.days[0];
  $('report-end').value = r.days.at(-1);
  $('report-scope').value = 'all';
  $('report-omit-debug').checked = false;
  $('received-outcome').value = $('received-usage').value = '';
  await updateReport();
  notice(`导入完成：新增 ${r.new} 条，重复 ${r.duplicates} 条，冲突 ${r.conflicts} 条未覆盖。`,false,'delivery-import-note');
}

function initialSlotsText(slots, phase) {
  if (!Array.isArray(slots) || !slots.length) return '空盘';
  const rows = Number(phase.tray_rows) || 3;
  const cols = Number(phase.tray_cols) || 3;
  const layers = Math.max(...slots.map(slot=>Number(String(slot).split('-').at(-1)) || 0));
  const full = new Set(slots).size === rows * cols * layers
    && Array.from({length:rows},(_,r)=>r+1).every(row=>Array.from({length:cols},(_,c)=>c+1)
      .every(col=>Array.from({length:layers},(_,z)=>z+1).every(layer=>slots.includes(`${row}-${col}-${layer}`))));
  return full ? `${rows}×${cols}×${layers}` : slots.join(', ');
}

function openPeriod(phase=null) {
  const form = $('period-form');
  form.reset();
  const lastPhase = state.phases.at(-1);
  const rowsVal = phase?.tray_rows ?? lastPhase.tray_rows ?? 3;
  const colsVal = phase?.tray_cols ?? lastPhase.tray_cols ?? 3;
  const hasInitial = Boolean(phase?.initial_slots);
  const defaultFullPick = `${rowsVal}×${colsVal}×4`;
  form.elements.phase_id.value = phase?.id || '';
  form.elements.tray_rows.value = rowsVal;
  form.elements.tray_cols.value = colsVal;
  const isDefault = Boolean(phase && state.phases[0] && String(phase.id) === String(state.phases[0].id));
  $('phase-edit-note').hidden = !phase;
  $('phase-edit-note').textContent = isDefault
    ? '修改阶段名称会更新关联记录显示的阶段名；默认阶段生效时间固定为 00:00:00 且不可删除。'
    : '修改阶段名称会更新关联记录显示的阶段名；修改生效时间不会自动调整已有记录的阶段归属。';
  $('phase-save').textContent = phase ? '保存修改' : '保存';
  $('period-title').textContent = isDefault ? '编辑默认阶段' : phase ? '编辑测试阶段' : '新建测试阶段';
  $('pick-methods').innerHTML = options([...new Set([...state.options.picks,...state.methods.pick_method])]);
  $('place-methods').innerHTML = options([...new Set([...state.options.places,...state.methods.place_method])]);
  form.elements.started.value = phase ? phase.started.slice(0,19)
    : day()===state.now.slice(0,10) ? localTimestamp() : `${day()}T12:00:00`;
  form.elements.started.readOnly = isDefault;
  form.elements.name.value = phase?.name || '';
  form.elements.pick_method.value = phase?.pick_method || lastPhase.pick_method;
  form.elements.place_method.value = phase?.place_method || lastPhase.place_method;
  form.elements.conditions.value = phase?.conditions || '';
  let layout = {};
  try { layout = hasInitial ? JSON.parse(phase.initial_slots) : {}; } catch {}
  form.elements.infer_methods.checked = hasInitial;
  form.elements.initial_pick.value = hasInitial ? initialSlotsText(layout.pick,phase) : defaultFullPick;
  form.elements.initial_place.value = hasInitial ? initialSlotsText(layout.place,phase) : '空盘';
  form.elements.initial_pick.dataset.suggested = hasInitial ? '__preserve_existing_layout__' : defaultFullPick;
  $('phase-advanced').open = hasInitial;
  renderInitialSlots();
  notice('',false,'period-notice');
  $('period-dialog').showModal();
}

function renderPhaseHelp() {
  $('phase-help-list').innerHTML = state.phases.map((phase,index)=>`<div>
    <time>${html(phase.started.slice(11,19))}</time>
    <div><strong>${html(phase.name)}</strong><small>${html(phase.pick_method)} / ${html(phase.place_method)} · ${html(phase.tray_rows ?? 3)} 行 × ${html(phase.tray_cols ?? 3)} 列</small>
      <small>${html(phase.record_count || 0)} 条关联记录${phase.conditions?` · ${html(phase.conditions)}`:''}</small></div>
    <div class="phase-actions">${index===0
      ? `<span class="muted">默认</span><button type="button" data-phase-action="edit" data-phase-id="${phase.id}">编辑</button>`
      : `<button type="button" data-phase-action="edit" data-phase-id="${phase.id}">编辑</button><button type="button" class="phase-delete" data-phase-action="delete" data-phase-id="${phase.id}">删除</button>`}</div>
  </div>`).join('');
  notice('',false,'phase-help-notice');
}

async function deletePhase(phase) {
  if (Number(phase.record_count) > 0) {
    const form = $('phase-delete-form');
    form.reset();
    form.elements.phase_id.value = phase.id;
    const other = state.phases.filter(item=>item.id!==phase.id);
    selectOptions(form.elements.replacement_phase_id,other.map(item=>[item.id,item.name]),null,
      other[Math.max(0,state.phases.findIndex(item=>item.id===phase.id)-1)]?.id);
    $('phase-delete-summary').textContent = `「${phase.name}」已关联 ${phase.record_count} 条记录。选择目标阶段后删除原阶段，记录和照片都会保留。`;
    notice('',false,'phase-delete-notice');
    $('phase-delete-dialog').showModal();
    return;
  }
  if (!window.confirm(`确定删除阶段「${phase.name}」吗？此阶段没有关联测试记录。`)) return;
  await api('/api/period/delete',{day:day(),profile:state.profile,phase_id:phase.id});
  await load();
  renderPhaseHelp();
  notice('阶段已删除。',false,'phase-help-notice');
}

for (const tab of document.querySelectorAll('.tab')) tab.onclick = ()=>showView(tab.dataset.view);
for (const button of document.querySelectorAll('[data-close]')) button.onclick = ()=>$(button.dataset.close).close();
$('banner-connect').onclick = ()=>$('connection').click();
$('banner-retry').onclick = guard(()=>scanDay(true));
for (const field of document.querySelectorAll('.filter')) field.onchange = guard(load);
function syncScopeInputs() {
  const scopeMode = $('phase_scope').value || 'all';
  $('phase-single-wrap').hidden = scopeMode!=='single';
  $('phase-start-wrap').hidden = scopeMode!=='range';
  $('phase-end-wrap').hidden = scopeMode!=='range';
  $('time-start-wrap').hidden = scopeMode!=='after' && scopeMode!=='time_range';
  $('time-end-wrap').hidden = scopeMode!=='time_range';
  $('time-start-caption').textContent = scopeMode==='after' ? '起始' : '开始';
}
$('phase_scope').onchange = guard(async()=>{
  syncScopeInputs();
  const mode = $('phase_scope').value;
  if ((mode==='after' || mode==='time_range') && !$('scope_time_start').value) {
    $('scope_time_start').focus();
  }
  await load();
});
for (const id of ['phase_single_id','phase_start_id','phase_end_id','scope_time_start','scope_time_end']) $(id).onchange = guard(load);
$('clear-filters').onclick = guard(async()=>{ document.querySelectorAll('.filter').forEach(el=>el.value=''); $('phase_scope').value='all'; $('scope_time_start').value=''; $('scope_time_end').value=''; syncScopeInputs(); await load(); });
$('quick-mode-tabs').onclick = guard(async event => {
  const btn = event.target.closest('[data-quick-mode]');
  if (!btn) return;
  $('mode').value = btn.dataset.quickMode;
  await load();
});
$('more-filters-toggle').onclick = () => {
  const panel = $('more-filters-panel');
  const open = panel.hidden;
  panel.hidden = !open;
  $('more-filters-toggle').setAttribute('aria-expanded', String(open));
};
(function initDensity() {
  const saved = localStorage.getItem('box-table-density') || 'comfortable';
  const apply = mode => {
    document.body.dataset.density = mode;
    const btn = $('density-toggle');
    if (btn) {
      btn.setAttribute('aria-pressed', String(mode === 'compact'));
      btn.textContent = mode === 'compact' ? '舒适视图' : '紧凑视图';
    }
  };
  apply(saved);
  $('density-toggle').onclick = () => {
    const next = document.body.dataset.density === 'compact' ? 'comfortable' : 'compact';
    localStorage.setItem('box-table-density', next);
    apply(next);
  };
})();
$('day').onchange = guard(async()=>{ $('phase_scope').value='all'; $('scope_time_start').value=''; $('scope_time_end').value=''; syncScopeInputs(); lastSync=null; syncRevision=null; await load();
  if (state.server_robot) { if (state.connection.selected) await api('/api/scan',{day:day()}); }
  else if (!shared && $('auto-scan').checked) await scanDay();
  else if (!shared) syncStatus('点击手动刷新读取所选日期'); });
const connectionPresets = {
  palletflow: {
    user: 'test',
    port: 22,
    data_format: 'palletflow',
    scan_mode: 'ssh',
    root: '/ssd/upper-manager/data/vision_io/palletflow',
  },
  legacy: {
    user: 'fiveages',
    port: 22,
    data_format: 'legacy',
    scan_mode: 'ssh',
    root: '/home/fiveages/Project/FiveAges/upper-manager/modules/grasp_and_place/execution_records',
  },
};

function updateConnectionSummary(form, verified=null, externalDirs=null) {
  const box = $('connection-summary');
  if (!box) return;
  const fmt = form.elements.data_format.value === 'palletflow' ? '新版 PalletFlow' : '旧版执行记录';
  const root = form.elements.root.value.trim();
  const port = form.elements.port.value || '22';
  const scan = form.elements.data_format.value === 'palletflow' ? 'SSH' : (form.elements.scan_mode.value === 'sftp' ? 'SFTP' : 'SSH');
  box.classList.toggle('is-ok', Boolean(verified && root));
  box.classList.toggle('is-warn', !root);
  if (!root) {
    box.innerHTML = '尚未设置数据目录：填好 <strong>IP、账号、密码</strong> 后点 <strong>「测试并自动识别」</strong>，工具会自动找到格式和目录。';
    return;
  }
  const activeTag = verified?.active_service ? '<span class="probe-badge">在役服务</span>' : '';
  const prefix = verified ? `已通过连接测试${verified.latest_day ? `（最近数据 ${html(verified.latest_day)}）` : ''} · ` : '当前配置：';
  const extNote = externalDirs?.length
    ? `<br><small class="muted">另检测到外置目录：${externalDirs.map(d=>`${html(d.label)} <code>${html(d.path)}</code>`).join('；')}</small>`
    : '';
  box.innerHTML = `${prefix}<strong>${html(fmt)}</strong>（${html(scan)} · 端口 ${html(port)}）${activeTag}<br><code>${html(root)}</code>${extNote}`;
}

function clearProbeCandidates() {
  const box = $('probe-candidates');
  if (box) { box.hidden = true; box.replaceChildren(); }
}

function fillConnection(profile) {
  const form = $('config-form');
  for (const key of ['host','port','user','root']) form.elements[key].value = profile[key];
  form.elements.data_format.value = profile.data_format || 'palletflow';
  form.elements.scan_mode.value = profile.scan_mode || 'ssh';
  updateScanModes(form);
  form.elements.password.value = '';
  form.elements.remember.checked = profile.remembered;
  form.elements.password.placeholder = state.server_robot ? '留空使用服务器专用密钥或本次运行已验证的密码' : profile.remembered ? '留空沿用已保存密码' : '留空使用本机 SSH 密钥';
  clearProbeCandidates();
  updateConnectionSummary(form);
}

function updateScanModes(form) {
  const palletflow = form.elements.data_format.value === 'palletflow';
  form.elements.scan_mode.options[1].disabled = palletflow;
  if (palletflow) form.elements.scan_mode.value = 'ssh';
  if ($('scan-mode-wrap')) $('scan-mode-wrap').hidden = palletflow || shared;
  if ($('palletflow-scan-note')) $('palletflow-scan-note').hidden = !palletflow || shared;
  form.elements.root.placeholder = palletflow
    ? '例如 /ssd/upper-manager/data/vision_io/palletflow…'
    : '例如 /home/fiveages/Project/FiveAges/upper-manager/modules/grasp_and_place/execution_records…';
  updateConnectionSummary(form);
}
$('config-form').elements.data_format.onchange = event => updateScanModes(event.target.form);
for (const name of ['port','root','scan_mode']) {
  $('config-form').elements[name].addEventListener('input', event => updateConnectionSummary(event.target.form));
  $('config-form').elements[name].addEventListener('change', event => updateConnectionSummary(event.target.form));
}

const emptyConnection = {host:'',port:22,user:'',root:'',data_format:'palletflow',scan_mode:'ssh',remembered:false};
const connectionLabel = profile => `${profile.user}@${profile.host}:${profile.port} · ${profile.root}`;
const selectedConnection = () => state.connection.profiles.find(p=>p.key===$('connection-history').value);

function renderConnectionHistory(key) {
  selectOptions($('connection-history'),state.connection.profiles.map(p=>[p.key,connectionLabel(p)]),'新建连接',key);
  const profile = selectedConnection();
  fillConnection(profile || emptyConnection);
  $('delete-connection').disabled = !profile;
}

$('connection').onclick = ()=>{
  renderConnectionHistory(state.connection.selected ? state.profile : '');
  if (!state.connection.selected && !state.connection.profiles.length) fillConnection(state.connection);
  $('remember-label').hidden = !state.connection.can_remember;
  $('server-connection-help').hidden = !state.server_robot;
  $('test-server-connection').hidden = !state.server_robot;
  $('probe-connection').hidden = !!state.server_robot;
  $('connection-presets').hidden = !!state.server_robot;
  $('delete-connection').hidden = !!state.server_robot;
  $('disconnect').hidden = !!state.server_robot;
  $('connection-advanced').open = Boolean(state.server_robot);
  $('config-form').querySelector('[type=submit]').textContent = state.server_robot ? '保存并切换' : '保存并同步';
  if (isActive()) notice('下载或读图完成后即可切换机器人',false,'connection-notice');
  else notice(state.connection.warning,false,'connection-notice');
  $('config-dialog').showModal();
};
$('connection-history').onchange = ()=>{
  const profile = selectedConnection();
  fillConnection(profile || emptyConnection);
  $('delete-connection').disabled = !profile;
};
$('connection-presets').onclick = event => {
  const btn = event.target.closest('[data-preset]');
  if (!btn) return;
  const preset = connectionPresets[btn.dataset.preset];
  if (!preset) return;
  const form = $('config-form');
  $('connection-history').value = '';
  $('delete-connection').disabled = true;
  if (!form.elements.user.value.trim() || ['test','fiveages'].includes(form.elements.user.value.trim())) {
    form.elements.user.value = preset.user;
  }
  form.elements.port.value = preset.port;
  form.elements.data_format.value = preset.data_format;
  form.elements.scan_mode.value = preset.scan_mode;
  form.elements.root.value = preset.root;
  updateScanModes(form);
  clearProbeCandidates();
  notice('已套用模板：请填写机器人 IP 和密码后，点击「测试并自动识别」或「保存并同步」。', false, 'connection-notice');
  form.elements.host.focus();
};

function renderProbeCandidates(candidates, externalDirs=null) {
  const box = $('probe-candidates');
  if (!candidates || candidates.length <= 1) {
    clearProbeCandidates();
    return;
  }
  const currentRoot = $('config-form').elements.root.value.trim();
  box.innerHTML = `<small class="muted">检测到 ${candidates.length} 个可用目录，点选要使用的目录：</small>`
    + candidates.map((item, idx)=>`<button type="button" class="probe-candidate${item.root===currentRoot?' selected':''}" data-probe-index="${idx}">
      <strong>${item.data_format==='palletflow'?'新版 PalletFlow':'旧版执行记录'}${item.active_service?'<span class="probe-badge">在役服务</span>':''}${item.latest_day?` · 最近数据 ${html(item.latest_day)}`:' · 暂无日期数据'}</strong>
      <small>${html(item.root)}</small>
    </button>`).join('');
  box.hidden = false;
  box._items = candidates;
  box._external = externalDirs;
}

$('probe-candidates').onclick = event => {
  const btn = event.target.closest('[data-probe-index]');
  if (!btn) return;
  const box = $('probe-candidates');
  const item = box._items?.[Number(btn.dataset.probeIndex)];
  if (!item) return;
  const form = $('config-form');
  form.elements.data_format.value = item.data_format;
  form.elements.scan_mode.value = item.scan_mode || 'ssh';
  form.elements.root.value = item.root;
  updateScanModes(form);
  updateConnectionSummary(form, item, box._external);
  renderProbeCandidates(box._items, box._external);
};

$('probe-connection').onclick = guard(async()=>{
  const form = $('config-form');
  const host = form.elements.host.value.trim();
  const user = form.elements.user.value.trim();
  const port = Number(form.elements.port.value || 22);
  const typedRoot = form.elements.root.value.trim();
  if (!host || !user) {
    if (!host) form.elements.host.focus(); else form.elements.user.focus();
    throw new Error('请先填写机器人 IP 和 SSH 账号');
  }
  const btn = $('probe-connection');
  const submit = form.querySelector('[type=submit]');
  btn.disabled = true;
  submit.disabled = true;
  btn.textContent = '正在检测…';
  clearProbeCandidates();
  notice('正在连接机器人并自动识别运行服务与数据目录…', false, 'connection-notice');
  try {
    const result = await api('/api/connection-probe', {
      host, user, port,
      password: form.elements.password.value,
      root: typedRoot,
      target_profile: $('connection-history').value,
    });
    const extDirs = result.external_dirs || [];
    if (typedRoot && result.current_valid && result.current_candidate) {
      // Case 2: user explicitly provided a valid directory on the robot -> keep it.
      const kept = result.current_candidate;
      form.elements.data_format.value = kept.data_format;
      form.elements.scan_mode.value = kept.scan_mode || 'ssh';
      form.elements.root.value = kept.root;
      updateScanModes(form);
      updateConnectionSummary(form, kept, extDirs);
      renderProbeCandidates(result.candidates, extDirs);
      const otherNote = result.candidates.length > 1 ? '（下方也列出了其他可用目录，按需点选切换）' : '';
      notice(`连接成功！当前填写的目录有效，已保留为「${kept.data_format==='palletflow'?'新版 PalletFlow':'旧版执行记录'}」${otherNote}。`, false, 'connection-notice');
    } else if (result.recommended) {
      // Case 1 (empty) or Case 3 (invalid manual path) -> adopt recommended directory.
      const rec = result.recommended;
      form.elements.data_format.value = rec.data_format;
      form.elements.scan_mode.value = rec.scan_mode || 'ssh';
      form.elements.root.value = rec.root;
      updateScanModes(form);
      updateConnectionSummary(form, rec, extDirs);
      renderProbeCandidates(result.candidates, extDirs);
      const fmtLabel = rec.data_format === 'palletflow' ? '新版 PalletFlow' : '旧版执行记录';
      const roleLabel = rec.active_service ? '在役服务目录' : '推荐目录';
      if (typedRoot && !result.current_valid) {
        notice(`原目录 ${typedRoot} 在该机器人上不存在，已自动切换为${roleLabel}「${fmtLabel}」：${rec.root}。点「保存并同步」即可使用。`, false, 'connection-notice');
      } else {
        notice(`连接成功！已自动识别为${roleLabel}「${fmtLabel}」，点「保存并同步」即可开始使用。`, false, 'connection-notice');
      }
    } else {
      $('connection-advanced').open = true;
      updateConnectionSummary(form, null, extDirs);
      notice(typedRoot
        ? `SSH 连接成功，但目录 ${typedRoot} 不存在，且未在机器人上自动找到数据目录。请在下方「高级设置」中核对并手动填写。`
        : 'SSH 连接成功，但未在机器人上自动找到测试数据目录。请在下方「高级设置」中手动填写执行记录父目录。', true, 'connection-notice');
    }
  } finally {
    btn.disabled = false;
    submit.disabled = false;
    btn.textContent = '测试并自动识别';
  }
}, 'connection-notice');

async function serverConnection(action) {
  const form = $('config-form');
  if (!form.reportValidity()) return;
  const {host,port,user,root,password,data_format} = Object.fromEntries(new FormData(form));
  const existing = selectedConnection();
  if (existing && data_format !== (existing.data_format || 'legacy')) {
    notice('更换数据格式请先选择「新建连接」。',true,'connection-notice');
    return;
  }
  if (action==='save' && existing && (host.trim()!==existing.host || Number(port)!==existing.port || root.trim()!==existing.root) &&
      !window.confirm('更新已有连接会沿用同一份机器人台账。请确认这是同一台机器人；如果是另一台，请回去选择「新建连接」。')) return;
  const buttons = [$('test-server-connection'), form.querySelector('[type=submit]'), $('connection-history')];
  buttons.forEach(button=>{button.disabled=true;});
  notice(data_format==='palletflow' ? '正在检查作业、站点日志和感知目录…' : '正在检查 SFTP 执行目录…',false,'connection-notice');
  try {
    const outcome = await api(`/api/server-connection/${action}`,{host,port,user,root,password,data_format,target_profile:$('connection-history').value,day:day()});
    if (action === 'test') {
      notice('测试成功，尚未切换。点击「保存并切换」正式启用。',false,'connection-notice');
      return;
    }
    form.elements.password.value = '';
    if (outcome.profile!==state.profile) ++jobPollVersion;
    $('config-dialog').close();
    document.querySelectorAll('.filter').forEach(el=>el.value='');
    clearCatalog();
    await load();
    if (viewName==='exports') openDelivery();
    notice('机器人连接已切换；服务器正在集中同步。');
  } finally {
    buttons.forEach(button=>{button.disabled=false;});
  }
}
$('test-server-connection').onclick = guard(()=>serverConnection('test'),'connection-notice');
$('config-dialog').addEventListener('close',()=>{ $('config-form').elements.password.value=''; });
$('dimension').innerHTML = options(dimensions);
$('dimension').onchange = renderGroups;
$('groups').onclick = guard(async event=>{ const group=event.target.closest('[data-group]'); if (group) { groupedFilter(Number(group.dataset.group)); await load(); showView('records'); } });
$('records').onclick = guard(async event=>{ const row=event.target.closest('[data-record]'); if (row) await openRecord(Number(row.dataset.record)); });
$('new-record').onclick = guard(()=>openRecord(null));
$('new-phase').onclick = ()=>openPeriod();
$('scan').onclick = guard(()=>scanDay(true));
$('auto-scan').onchange = guard(async()=>{
  sessionStorage.setItem('box-auto-sync',$('auto-scan').checked ? 'on' : 'off');
  if ($('auto-scan').checked) await scanDay();
});
setInterval(()=>{ if ($('auto-scan').checked && !syncRequest) void scanDay(); },1000);
document.addEventListener('visibilitychange',()=>{ if (!document.hidden && $('auto-scan').checked) void scanDay(); });
$('load-catalog').onclick = loadCatalog;
$('remote-day').onchange = ()=>{ clearCatalog(); $('load-catalog').disabled=false; if ($('remote-day').value) void loadCatalog(); };
$('remote-day-options').onchange = ()=>{ if ($('remote-day-options').value) { $('remote-day').value=$('remote-day-options').value; $('remote-day').onchange(); } };
for (const radio of document.querySelectorAll('[name="raw-scope"]')) radio.onchange = renderCatalog;
for (const radio of document.querySelectorAll('[name="raw-type-mode"]')) radio.onchange = renderCatalog;
for (const input of document.querySelectorAll('[name="raw-type"]')) input.onchange = renderCatalog;
$('raw-type-select-all').onclick = ()=>{ for (const input of document.querySelectorAll('[name="raw-type"]')) input.checked=true; renderCatalog(); };
$('raw-type-clear').onclick = ()=>{ for (const input of document.querySelectorAll('[name="raw-type"]')) input.checked=false; renderCatalog(); };
for (const id of ['remote-start','remote-end']) $(id).onchange = renderCatalog;
$('clear-time').onclick = ()=>{ $('remote-start').value=$('remote-end').value=''; renderCatalog(); };
$('catalog-rows').onchange = event=>{
  if (event.target.checked) chosenSources.add(event.target.value);
  else chosenSources.delete(event.target.value);
  const selected = visibleCatalog().filter(row=>chosenSources.has(row.source)).length;
  $('select-visible').checked = Boolean(selected && selected===visibleCatalog().length);
  $('select-visible').indeterminate = Boolean(selected && selected<visibleCatalog().length);
  updateDownloadButton();
};
$('select-visible').onchange = ()=>{
  for (const row of visibleCatalog()) {
    if ($('select-visible').checked) chosenSources.add(row.source);
    else chosenSources.delete(row.source);
  }
  renderCatalog();
};
$('start-download').onclick = guard(startDownload,shared?'raw-job-notice':'notice');
$('choose-folder').onclick = guard(async()=>{
  const button = $('choose-folder');
  const initial = $('destination').value || state.directory;
  button.disabled = true;
  button.textContent = '等待选择文件夹…';
  try {
    const result = await api('/api/download-native-folder',{path:initial});
    if (result.path) $('destination').value = result.path;
    if (result.unavailable) {
      folder=null; $('folder-path').textContent=''; $('folder-list').replaceChildren();
      $('folder-up').disabled=$('use-folder').disabled=true;
      $('folder-dialog').showModal();
      await pickFolder(initial);
      if (!folder) await pickFolder('');
    }
  } finally {
    button.disabled = false;
    button.textContent = '选择文件夹';
  }
});
$('folder-up').onclick = ()=>{ if (folder?.parent) void pickFolder(folder.parent); };
$('folder-list').onclick = event=>{ const target=event.target.closest('[data-folder]'); if (target) void pickFolder(folder.folders[Number(target.dataset.folder)].path); };
$('use-folder').onclick = ()=>{ $('destination').value=folder.path; $('folder-dialog').close(); };
for (const id of ['report-end','report-scope','report-omit-debug','delivery-source','received-outcome','received-usage','photo-policy']) $(id).onchange = updateReport;
$('report-day').onchange = () => {
  if (!$('report-end').value || $('report-end').value < $('report-day').value) $('report-end').value = $('report-day').value;
  void updateReport();
};
for (const input of document.querySelectorAll('[name="report-format"], [name="material-part"]')) input.onchange = updateReport;
$('material-portable').onchange = event => {
  optionalPortable = event.target.checked;
  void updateReport();
};
$('report-export').onclick = guard(exportFile,'delivery-import-note');
$('import-delivery').onclick = () => $('delivery-file').click();
$('delivery-file').onchange = guard(inspectDelivery,'delivery-import-note');
$('delivery-review').onclose = guard(finishDelivery,'delivery-import-note');
$('raw-download').ontoggle = () => { placeJobbar(); if ($('raw-download').open && !catalog && (state?.replay || state?.ssh_configured || (state?.server_robot && state.connection.selected))) void loadCatalog(); };
$('phase-help').onclick = ()=>{
  renderPhaseHelp();
  $('phase-help-dialog').showModal();
};
$('phase-help-list').onclick = guard(async event=>{
  const button = event.target.closest('button[data-phase-action]');
  if (!button) return;
  const phase = state.phases.find(item=>String(item.id)===button.dataset.phaseId);
  if (!phase) return;
  if (button.dataset.phaseAction==='edit') {
    $('phase-help-dialog').close();
    openPeriod(phase);
  } else if (button.dataset.phaseAction==='delete') {
    if (phase===state.phases[0]) return;
    await deletePhase(phase);
  }
},'phase-help-notice');
$('phase-delete-form').onsubmit = guard(async event=>{
  event.preventDefault();
  const form = event.target;
  const result = await api('/api/period/delete',{day:day(),profile:state.profile,
    phase_id:form.elements.phase_id.value,replacement_phase_id:form.elements.replacement_phase_id.value});
  $('phase-delete-dialog').close();
  await load();
  renderPhaseHelp();
  notice(`阶段已删除，${result.reassigned} 条记录已转入所选阶段；记录和照片保留。`,false,'phase-help-notice');
},'phase-delete-notice');
$('jobbar').onclick = guard(async event=>{
  const button = event.target.closest('button[data-job]');
  if (!button || jobRequestPending) return;
  const {job, action} = button.dataset;
  if (action === 'dismiss') {
    dismissedJobs.add(job);
    sessionStorage.setItem('box-dismissed-jobs',JSON.stringify([...dismissedJobs].slice(-50)));
    renderJob();
  } else if (action === 'open') {
    await api('/api/open-download-folder',{job});
  } else if (action !== 'cancel' || window.confirm('取消此下载任务？已下载的文件会保留。')) {
    const legacyRetry = !queueAvailable && action === 'resume';
    await startJob(legacyRetry ? '/api/retry-download' : '/api/download-control',{job,action});
  }
});
$('config-form').addEventListener('invalid', event => {
  if ($('connection-advanced').contains(event.target)) $('connection-advanced').open = true;
}, true);
$('config-form').onsubmit = guard(async event=>{
  event.preventDefault();
  if (state.server_robot) {
    if (!$('config-form').elements.root.value.trim()) {
      $('connection-advanced').open = true;
      $('config-form').elements.root.focus();
      throw new Error('请填写执行记录父目录');
    }
    return serverConnection('save');
  }
  if (isActive()) throw new Error('请等下载或读图结束后再切换机器人');
  const form = event.target;
  const submit = form.querySelector('[type=submit]');
  submit.disabled = true;
  const auto = $('auto-scan');
  const wasEnabled = auto.checked;
  auto.checked = false;
  try {
    if (!form.elements.root.value.trim()) {
      notice('正在自动识别机器人数据格式与目录…', false, 'connection-notice');
      const probed = await api('/api/connection-probe', {
        host: form.elements.host.value.trim(),
        user: form.elements.user.value.trim(),
        port: Number(form.elements.port.value || 22),
        password: form.elements.password.value,
        root: '',
        target_profile: $('connection-history').value,
      });
      if (!probed.recommended) {
        $('connection-advanced').open = true;
        form.elements.root.focus();
        throw new Error('SSH 连接成功，但未自动找到数据目录，请在「高级设置」中手动填写执行记录父目录');
      }
      form.elements.data_format.value = probed.recommended.data_format;
      form.elements.scan_mode.value = probed.recommended.scan_mode || 'ssh';
      form.elements.root.value = probed.recommended.root;
      updateScanModes(form);
      updateConnectionSummary(form, probed.recommended);
    }
    if (syncRequest) await syncRequest;
    const entries=Object.fromEntries(new FormData(form));
    await api('/api/connection',{...entries,remember:form.elements.remember.checked});
    form.reset(); $('config-dialog').close();
    lastSync=null; syncRevision=null; lastScanOk=false; photoFlags.clear(); renderJob();
    document.querySelectorAll('.filter').forEach(el=>el.value='');
    auto.checked = sessionStorage.getItem('box-auto-sync')!=='off';
    await load(); await scanDay(true);
    if (viewName==='exports') { if ($('raw-download').open) void loadCatalog(); void updateReport(); }
  } catch (error) {
    auto.checked = wasEnabled;
    throw error;
  } finally { submit.disabled=false; }
},'connection-notice');
$('delete-connection').onclick = guard(async()=>{
  const profile = selectedConnection();
  if (!profile) return;
  const current = state.connection.selected && profile.key === state.profile;
  if (current && (isActive() || jobRequestPending)) throw new Error('请等下载或读图结束后再删除当前连接');
  if (!window.confirm(`删除所选连接？\n${connectionLabel(profile)}${current ? '\n当前连接将断开。' : ''}\n已保存的密码会一并清除。测试记录、照片和下载文件会保留。`)) return;
  const auto = $('auto-scan');
  const wasEnabled = auto.checked;
  const dialog = $('config-form');
  const controls = [$('delete-connection'), $('connection-history'), $('disconnect'), dialog.querySelector('[type=submit]')];
  for (const control of controls) control.disabled = true;
  if (current) auto.checked = false;
  try {
    if (current && syncRequest) await syncRequest;
    const result = await api('/api/connection',{delete_profile:profile.key});
    state.connection = result.connection;
    renderConnectionHistory('');
    if (result.disconnected) {
      lastScanOk=false; lastSync=null; syncRevision=null;
      photoFlags.clear();
      document.querySelectorAll('.filter').forEach(el=>el.value='');
      await load();
      syncStatus('等待连接机器人');
      if (viewName==='exports') { if ($('raw-download').open) void loadCatalog(); void updateReport(); }
    } else if (current) {
      auto.checked = wasEnabled;
    }
    notice('已删除所选连接',false,'connection-notice');
  } catch (error) {
    if (current && state.connection.selected) auto.checked = wasEnabled;
    throw error;
  } finally {
    for (const control of controls) control.disabled = false;
    $('delete-connection').disabled = !selectedConnection();
  }
},'connection-notice');
$('disconnect').onclick = guard(async()=>{
  $('auto-scan').checked=false;
  if (syncRequest) await syncRequest;
  await api('/api/connection',{disconnect:true});
  $('config-form').reset(); $('config-dialog').close(); lastScanOk=false; lastSync=null; syncRevision=null;
  await load(); syncStatus('等待连接机器人');
},'connection-notice');
function updatePhaseAdvancedUi() {
  const form = $('period-form');
  const enabled = form.elements.infer_methods.checked;
  const rows = Number(form.elements.tray_rows.value) || 3;
  const cols = Number(form.elements.tray_cols.value) || 3;
  const pickVal = form.elements.initial_pick.value.trim();
  const placeVal = form.elements.initial_place.value.trim();
  const summary = $('phase-advanced-summary');
  if (summary) {
    summary.textContent = enabled
      ? `${rows}×${cols} 托盘 · 已启用自定义摆盘推断（拆垛 ${pickVal || '未填'} / 码垛 ${placeVal || '空盘'}）`
      : `${rows}×${cols} 托盘 · 不影响同步与统计，可不改`;
  }
  const warn = $('initial-slots-warn');
  if (warn) {
    const emptyPick = enabled && (!pickVal || pickVal === '空盘');
    warn.hidden = !emptyPick;
    warn.textContent = emptyPick
      ? '提示：拆垛托盘初始填为「空盘」时，系统会认为拆垛盘上原本没有箱子，导致抓箱推断报冲突。若是常规满盘测试，请直接取消勾选上方推断开关，或点击「标准满盘拆 → 空盘码」。'
      : '';
  }
}
function renderInitialSlots() {
  const form = $('period-form');
  const enabled = form.elements.infer_methods.checked;
  $('initial-slots').hidden = !enabled;
  for (const key of ['initial_pick','initial_place']) form.elements[key].disabled = !enabled;
  const initialPick = form.elements.initial_pick;
  const {tray_rows, tray_cols} = form.elements;
  if (tray_rows.validity.valid && tray_cols.validity.valid && initialPick.value === initialPick.dataset.suggested) {
    initialPick.value = initialPick.dataset.suggested = `${tray_rows.value}×${tray_cols.value}×4`;
  }
  updatePhaseAdvancedUi();
}
for (const key of ['infer_methods','tray_rows','tray_cols']) {
  $('period-form').elements[key].onchange = renderInitialSlots;
}
for (const key of ['tray_rows','tray_cols','initial_pick','initial_place']) {
  $('period-form').elements[key].oninput = updatePhaseAdvancedUi;
}
for (const chip of document.querySelectorAll('[data-layout-preset]')) {
  chip.onclick = () => {
    const form = $('period-form');
    const rows = Number(form.elements.tray_rows.value) || 3;
    const cols = Number(form.elements.tray_cols.value) || 3;
    if (chip.dataset.layoutPreset === 'standard') {
      const full = `${rows}×${cols}×4`;
      form.elements.initial_pick.value = full;
      form.elements.initial_pick.dataset.suggested = full;
      form.elements.initial_place.value = '空盘';
    } else if (chip.dataset.layoutPreset === 'partial') {
      form.elements.initial_pick.value = '1-1-1, 1-2-1, 2-1-1';
      form.elements.initial_pick.dataset.suggested = '__custom__';
      form.elements.initial_place.value = '空盘';
      form.elements.initial_pick.focus();
    }
    updatePhaseAdvancedUi();
  };
}
$('period-form').onsubmit = guard(async event=>{
  event.preventDefault();
  const values = Object.fromEntries(new FormData(event.target));
  const path = values.phase_id ? '/api/period/update' : '/api/period';
  await api(path,{day:day(),profile:state.profile,...values});
  $('period-dialog').close(); await load();
},'period-notice');
fields('phase_id').onchange = fields('place_slot').onchange = fields('occurred').onchange = ()=>{
  void refreshLowerHint();
  void refreshMethodHints();
};
fields('pick_slot').onchange = refreshMethodHints;
fields('pick_method').onchange = fields('place_method').onchange = event=>{
  event.currentTarget.dataset.userSelected = 'true';
  renderMethodHints();
};
fields('lower_color').onchange = updateLowerReview;
$('quick-results').onclick = event=>{
  const status=event.target.closest('[data-outcome]')?.dataset.outcome;
  if (!status) return;
  fields('outcome').value=status;
  if (status==='放置失败' && !fields('failure_reason').value) {
    fields('failure_reason').value = state.options.failure_reasons[0] || '放偏';
  }
  renderQuick();
  updateLowerReview();
};
fields('issue').onchange = ()=>{
  fields('issue').dataset.original = '';
  $('legacy-exception-note').hidden = true;
};
fields('failure_reason').onchange = ()=>{
  fields('failure_reason').dataset.original = '';
  $('legacy-failure-note').hidden = true;
};
fields('color').onchange = ()=>{ updateCustomColor(); if (! $('custom-color').hidden) fields('color_custom').focus(); };
$('record-images').onclick = event => {
  const button = event.target.closest('[data-remove-field-photo]');
  if (!button || savingRecord) return;
  const id = Number(button.dataset.removeFieldPhoto);
  const pending = !removedFieldPhotos.delete(id);
  if (pending) removedFieldPhotos.add(id);
  const figure = button.closest('figure');
  figure.classList.toggle('photo-pending-removal', pending);
  figure.querySelector('[data-photo-status]').textContent = pending ? '待移除（保存后生效）' : '现场照片默认附带';
  button.textContent = pending ? '撤销移除' : '移除';
};
$('record-images').onchange = event=>{
  const id=Number(event.target.dataset.image);
  if (!id) return;
  photoFlags.set(id,event.target.checked);
};
$('link-record').onclick = guard(async()=>{
  const auto = $('link-candidate').value;
  try {
    await api('/api/link',{day:day(),profile:state.profile,manual:current,auto,revision:recordRevision,auto_revision:candidateRevisions.get(auto)});
  } catch (error) {
    if (error.status === 409) $('reload-conflict').hidden = false;
    throw error;
  }
  await openRecord(current); await load(); notice('已关联机器人记录',false,'editor-notice');
},'editor-notice');
$('photos').onclick = guard(async()=>{
  notice('已加入读图队列',false,'editor-notice');
  await startJob('/api/photos',{day:day(),profile:state.profile,id:current});
},'editor-notice');

function evidenceSelection() {
  return [...robotEvidenceSelected];
}

let robotEvidenceVisible = [];
let robotEvidenceFocused = 0;

function evidenceImageUrl(item) {
  return `/robot-image?${new URLSearchParams({day:day(),id:current,path:item.path,profile:state.profile,
    ...(state.server_robot ? {robot_profile:state.profile} : {}), ...(item.nearby ? {nearby:'1'} : {})})}`;
}

function renderEvidencePreview() {
  const pane = $('robot-evidence-preview');
  const item = robotEvidenceVisible[robotEvidenceFocused];
  for (const card of $('robot-evidence-list').querySelectorAll('.evidence-card')) {
    card.classList.toggle('focused', Number(card.dataset.evidenceIndex) === robotEvidenceFocused);
  }
  if (!item) {
    pane.innerHTML = '<div class="evidence-preview-empty muted">点击任意缩略图在此查看大图，支持键盘 ← / → 切换。</div>';
    return;
  }
  const url = evidenceImageUrl(item);
  const checked = robotEvidenceSelected.has(item.path);
  pane.innerHTML = `<div class="evidence-preview-stage"><img src="${html(url)}" alt="${html(item.name)}"></div>
    <div class="evidence-preview-meta">
      <strong>${html(item.category_label)}${item.nearby ? ' · 待核对（仅预览）' : ''}</strong>
      <code>${html(item.name)}</code>
      <span class="muted">${html(item.attempt || '')} · 第 ${robotEvidenceFocused + 1} / ${robotEvidenceVisible.length} 张</span>
    </div>
    <div class="evidence-preview-actions">
      <div class="actions">
        <button type="button" data-preview-step="-1" ${robotEvidenceFocused <= 0 ? 'disabled' : ''}>← 上一张</button>
        <button type="button" data-preview-step="1" ${robotEvidenceFocused >= robotEvidenceVisible.length - 1 ? 'disabled' : ''}>下一张 →</button>
        ${item.nearby ? '' : `<button type="button" data-preview-toggle="${html(item.path)}" class="${checked ? 'primary' : ''}">${checked ? '已勾选' : '勾选此图'}</button>`}
      </div>
      <a href="${html(url)}" target="_blank" rel="noopener">新标签页打开原图</a>
    </div>`;
}

function renderEvidenceCatalog(items) {
  robotEvidenceItems = items || [];
  renderEvidenceCategories();
  const keyword = $('robot-evidence-filter').value.trim().toLowerCase();
  const visible = robotEvidenceItems.filter(item=>(!robotEvidenceCategories.size || robotEvidenceCategories.has(item.category))
    && (!keyword || `${item.name} ${item.path}`.toLowerCase().includes(keyword)));
  robotEvidenceVisible = visible;
  if (robotEvidenceFocused >= visible.length) robotEvidenceFocused = Math.max(0, visible.length - 1);
  const list = $('robot-evidence-list');
  list.innerHTML = visible.length ? visible.map((item,index)=>{
    const url = evidenceImageUrl(item);
    return `<article class="evidence-card${robotEvidenceSelected.has(item.path)?' selected':''}${index===robotEvidenceFocused?' focused':''}" data-evidence-category="${html(item.category)}" data-evidence-index="${index}">
      <label><input type="checkbox" data-evidence-path="${html(item.path)}" ${robotEvidenceSelected.has(item.path)?'checked':''} ${item.nearby?'disabled':''}><span>${html(item.category_label)}${item.nearby?' · 待核对':''}</span></label>
      <img src="${html(url)}" alt="${html(item.name)}" loading="lazy">
      <small>${html(item.name)}<br>${html(item.attempt)}</small>
    </article>`;
  }).join('') : `<p class="muted">${robotEvidenceItems.length ? '没有匹配文件名的图片。' : '当前测试没有找到可读取的机器人图片。'}</p>`;
  $('robot-evidence-count').textContent = `候选 ${robotEvidenceItems.length} 张 · 显示 ${visible.length} 张 · 已选 ${robotEvidenceSelected.size} 张`;
  renderEvidencePreview();
}

function renderEvidenceCategories() {
  const labels = new Map();
  for (const item of robotEvidenceItems) labels.set(item.category,item.category_label);
  const order = [
    ['perc-grasp','抓取感知'],['grasp-selection','抓取选框'],['hold-verification','持箱复核'],['perc-place','放置感知'],
    ['place-selection','放置选框'],['place-verification','放箱复核'],['pallet-corners','托盘角点'],['pallet-pattern','托盘纹理'],
  ];
  const counts = new Map(), nearby = new Map();
  for (const item of robotEvidenceItems) {
    const group = item.nearby ? nearby : counts;
    group.set(item.category,(group.get(item.category) || 0) + 1);
  }
  $('robot-evidence-categories').innerHTML = order.map(([category,defaultLabel])=>{
    const count = counts.get(category) || 0;
    const label = labels.get(category) || defaultLabel;
    return `<button type="button" class="evidence-category-filter ${robotEvidenceCategories.has(category)?'selected':''}" data-evidence-category-filter="${html(category)}" ${count || nearby.get(category)?'':'disabled'}>${html(label)}<small>${html(category)} · 已关联 ${count} 张${nearby.get(category) ? ` · 待核对 ${nearby.get(category)} 张` : ''}</small></button>`;
  }).join('');
}

function refreshEvidenceCount() {
  for (const input of $('robot-evidence-list').querySelectorAll('input[data-evidence-path]')) {
    input.closest('.evidence-card').classList.toggle('selected',input.checked);
  }
  $('robot-evidence-count').textContent = `候选 ${robotEvidenceItems.length} 张，当前显示 ${$('robot-evidence-list').querySelectorAll('.evidence-card').length} 张，已选 ${robotEvidenceSelected.size} 张`;
}

async function loadEvidenceCatalog(quiet=false) {
  if (quiet && robotEvidenceLoading) return;
  robotEvidenceLoading = true;
  const includeNearby = $('robot-evidence-nearby').checked;
  const ticket = ++robotEvidenceRequest;
  if (!quiet) $('robot-evidence-count').textContent = '正在刷新图片目录…';
  try {
    const result = await api('/api/robot-evidence-catalog',{day:day(),profile:state.profile,id:current,nearby:includeNearby});
    if (ticket!==robotEvidenceRequest || !$('robot-evidence-dialog').open) return;
    renderEvidenceCatalog([...result.items, ...(result.nearby || []).map(item=>({...item,nearby:true}))]);
  } catch (error) {
    if (!quiet) notice(error.message,true,'robot-evidence-notice');
  } finally {
    if (ticket===robotEvidenceRequest) robotEvidenceLoading = false;
  }
}

$('robot-evidence').onclick = guard(async()=>{
  robotEvidenceSelected = new Set();
  robotEvidenceCategories = new Set();
  $('robot-evidence-filter').value = '';
  $('robot-evidence-nearby').checked = false;
  renderEvidenceCatalog([]);
  notice('',false,'robot-evidence-notice');
  $('robot-evidence-dialog').showModal();
  await loadEvidenceCatalog();
  if (!$('robot-evidence-dialog').open) return;
  clearInterval(robotEvidenceTimer);
  robotEvidenceTimer = setInterval(()=>{
    if ($('robot-evidence-auto').checked && $('robot-evidence-dialog').open) void loadEvidenceCatalog(true);
  },2500);
},'editor-notice');
$('robot-evidence-list').onchange = event=>{
  const input = event.target.closest('input[data-evidence-path]');
  if (!input) return;
  if (input.checked) robotEvidenceSelected.add(input.dataset.evidencePath);
  else robotEvidenceSelected.delete(input.dataset.evidencePath);
  refreshEvidenceCount();
  renderEvidencePreview();
};
$('robot-evidence-list').onclick = event=>{
  const card = event.target.closest('.evidence-card');
  if (!card) return;
  robotEvidenceFocused = Number(card.dataset.evidenceIndex) || 0;
  renderEvidencePreview();
};
$('robot-evidence-preview').onclick = event=>{
  const stepBtn = event.target.closest('[data-preview-step]');
  if (stepBtn) {
    const next = robotEvidenceFocused + Number(stepBtn.dataset.previewStep);
    if (next >= 0 && next < robotEvidenceVisible.length) {
      robotEvidenceFocused = next;
      renderEvidencePreview();
    }
    return;
  }
  const toggleBtn = event.target.closest('[data-preview-toggle]');
  if (toggleBtn) {
    const path = toggleBtn.dataset.previewToggle;
    if (robotEvidenceSelected.has(path)) robotEvidenceSelected.delete(path);
    else robotEvidenceSelected.add(path);
    const box = $('robot-evidence-list').querySelector(`input[data-evidence-path="${CSS.escape(path)}"]`);
    if (box) box.checked = robotEvidenceSelected.has(path);
    refreshEvidenceCount();
    renderEvidencePreview();
  }
};
$('robot-evidence-dialog').addEventListener('keydown', event=>{
  if (event.target.matches('input[type="search"], textarea')) return;
  if (event.key === 'ArrowRight' && robotEvidenceFocused < robotEvidenceVisible.length - 1) {
    event.preventDefault();
    robotEvidenceFocused += 1;
    renderEvidencePreview();
  } else if (event.key === 'ArrowLeft' && robotEvidenceFocused > 0) {
    event.preventDefault();
    robotEvidenceFocused -= 1;
    renderEvidencePreview();
  } else if (event.key === ' ' && !event.target.matches('button, input, a')) {
    const item = robotEvidenceVisible[robotEvidenceFocused];
    if (item && !item.nearby) {
      event.preventDefault();
      if (robotEvidenceSelected.has(item.path)) robotEvidenceSelected.delete(item.path);
      else robotEvidenceSelected.add(item.path);
      const box = $('robot-evidence-list').querySelector(`input[data-evidence-path="${CSS.escape(item.path)}"]`);
      if (box) box.checked = robotEvidenceSelected.has(item.path);
      refreshEvidenceCount();
      renderEvidencePreview();
    }
  } else if (event.key === 'Enter' && !event.target.matches('button, a') && robotEvidenceSelected.size) {
    event.preventDefault();
    $('robot-evidence-save').click();
  }
});
$('robot-evidence-filter').oninput = ()=>renderEvidenceCatalog(robotEvidenceItems);
$('robot-evidence-categories').onclick = event=>{
  const button = event.target.closest('[data-evidence-category-filter]');
  if (!button) return;
  const category = button.dataset.evidenceCategoryFilter;
  if (robotEvidenceCategories.has(category)) robotEvidenceCategories.delete(category);
  else robotEvidenceCategories.add(category);
  renderEvidenceCatalog(robotEvidenceItems);
};
$('robot-evidence-nearby').onchange = ()=>{
  robotEvidenceCategories.clear();
  if (!$('robot-evidence-nearby').checked) renderEvidenceCatalog(robotEvidenceItems.filter(item=>!item.nearby));
  void loadEvidenceCatalog();
};
$('robot-evidence-refresh').onclick = guard(()=>loadEvidenceCatalog(),'robot-evidence-notice');
$('robot-evidence-dialog').addEventListener('close',()=>{
  clearInterval(robotEvidenceTimer);
  ++robotEvidenceRequest;
  robotEvidenceLoading = false;
});
$('robot-evidence-save').onclick = guard(async()=>{
  const paths = evidenceSelection();
  if (!paths.length) throw new Error('请至少选择一张机器人图片');
  const result = await api('/api/robot-evidence',{day:day(),profile:state.profile,id:current,paths});
  $('robot-evidence-dialog').close();
  const payload = await api(`/api/record/${current}?${params({})}`);
  renderPhotos(payload);
  notice(`已加入 ${result.saved} 张机器人排查图片`,false,'editor-notice');
},'robot-evidence-notice');
function photoFeedback(message='', error=false) {
  const feedback = $('photo-feedback');
  feedback.textContent = message;
  feedback.hidden = !message;
  feedback.classList.toggle('photo-error',error);
}

function renderPendingPhotos() {
  const list = $('pending-photos');
  list.hidden = !pendingPhotos.length;
  list.innerHTML = pendingPhotos.map(({file,preview},index)=>
    `<li><img src="${html(preview)}" alt=""><span>${html(file.name)}</span><button type="button" data-remove-photo="${index}" aria-label="移除 ${html(file.name)}" ${savingRecord?'disabled':''}>移除</button></li>`).join('');
}

function removePendingPhoto(index) {
  const [photo] = pendingPhotos.splice(index,1);
  if (photo) URL.revokeObjectURL(photo.preview);
}

function clearPendingPhotos() {
  while (pendingPhotos.length) removePendingPhoto(pendingPhotos.length-1);
  nextPastedPhoto = 1;
  $('upload').value = '';
  photoFeedback();
  renderPendingPhotos();
}

function addPhotos(files, pasted=false) {
  const failures=[];
  let added=0;
  for (const file of files) {
    const mime = file.type || (/\.png$/i.test(file.name) ? 'image/png' : /\.jpe?g$/i.test(file.name) ? 'image/jpeg' : /\.webp$/i.test(file.name) ? 'image/webp' : '');
    const extension = photoTypes[mime];
    if (!extension || !file.size || file.size>15000000) {
      failures.push(`${file.name || '图片'}须为不超过 15 MB 的 PNG、JPG 或 WebP`);
      continue;
    }
    const attachment = pasted ? new File([file],`剪贴板图片_${localTimestamp().replace(/[:T]/g,'-')}_${nextPastedPhoto++}.${extension}`,{type:mime}) : file;
    pendingPhotos.push({file:attachment,preview:URL.createObjectURL(attachment)});
    added++;
  }
  renderPendingPhotos();
  const message = added ? `已添加 ${added} 张，保存记录时上传。` : '';
  photoFeedback([message,...failures].filter(Boolean).join(' '),Boolean(failures.length));
}

$('upload').onchange = event=>{
  if (!savingRecord) addPhotos(event.target.files);
  event.target.value = '';
};
$('pending-photos').onclick = event=>{
  const remove = event.target.closest('[data-remove-photo]');
  if (!remove || savingRecord) return;
  removePendingPhoto(Number(remove.dataset.removePhoto));
  renderPendingPhotos();
  photoFeedback(pendingPhotos.length ? `还有 ${pendingPhotos.length} 张待保存。` : '');
};
editDialog.addEventListener('paste',event=>{
  if (!editDialog.open || !event.clipboardData) return;
  const clipboard = event.clipboardData;
  const files = [...clipboard.files].filter(file=>file.type.startsWith('image/') || /\.(png|jpe?g|webp)$/i.test(file.name));
  if (!files.length) {
    for (const item of clipboard.items) {
      if (item.kind !== 'file' || !item.type.startsWith('image/')) continue;
      const file = item.getAsFile();
      if (file) files.push(file);
    }
  }
  if (!files.length) return;
  event.preventDefault();
  if (!savingRecord) addPhotos(files,true);
});
editDialog.addEventListener('close',()=>{
  if (!editDialog.open) {
    clearPendingPhotos();
    removedFieldPhotos.clear();
  }
});
editDialog.addEventListener('cancel',event=>{ if (savingRecord) event.preventDefault(); });

editor.onsubmit = guard(async event=>{
  event.preventDefault();
  if (savingRecord) return;
  if (state.server_robot && state.profile!==editorRobotProfile) throw new Error('机器人连接已切换；请保留草稿内容并重新打开该记录');
  const submit=editor.querySelector('[type=submit]');
  const close=editor.querySelector('[data-close]');
  const profile = state.profile;
  savingRecord=true;
  submit.disabled=close.disabled=$('upload').disabled=true;
  for (const button of $('record-images').querySelectorAll('[data-remove-field-photo]')) button.disabled = true;
  renderPendingPhotos();
  try {
    const values=Object.fromEntries(new FormData(editor));
    for (const side of ['pick','place']) {
      const key = `${side}_method`;
      if (values[key]==='__auto__') {
        values[`auto_${key}`] = true;
        values[key] = '';
      }
    }
    if (state.options.record_usage) {
      values.record_usage = $('legacy-usage-control').hidden
        ? ($('debug-record').checked ? 'debug' : 'formal') : $('legacy-usage').value;
    }
    if (values.outcome==='放置失败') {
      values.issue = fields('failure_reason').dataset.original || values.failure_reason;
    } else if (values.outcome==='执行异常') values.issue ||= fields('issue').dataset.original;
    else values.issue = '';

    if (values.color==='__custom__') {
      values.color=values.color_custom.trim();
      if (!values.color) throw new Error('请填写新增颜色的名称');
    }
    values.photo_flags = Object.fromEntries(photoFlags);
    values.remove_photos = [...removedFieldPhotos];
    const result=await api('/api/save',{day:day(),id:current,profile,...values,revision:recordRevision});
    current=result.id;
    for (const button of $('record-images').querySelectorAll('[data-remove-field-photo]')) {
      if (removedFieldPhotos.has(Number(button.dataset.removeFieldPhoto))) button.closest('figure').remove();
    }
    removedFieldPhotos.clear();
    const failures=[];
    for (const [index,{file}] of [...pendingPhotos].entries()) {
      try { await api(`/api/upload?${new URLSearchParams({id:current,name:file.name,profile})}`,file,true); }
      catch (error) { failures.push(`${file.name} · ${error.message}`); pendingPhotos[index].failed = true; }
    }
    for (let index=pendingPhotos.length-1; index>=0; index--) {
      if (!pendingPhotos[index].failed) removePendingPhoto(index);
      else delete pendingPhotos[index].failed;
    }
    if (failures.length) {
      const payload=await api(`/api/record/${current}?${params({})}`);
      fillEditor(payload);
      void refreshMethodHints();
      photoFeedback(`还有 ${pendingPhotos.length} 张未上传，可重试或移除。`,true);
      throw new Error(`记录已保存。照片上传失败 ${failures.join('；')}`);
    }
    editDialog.close(); await load(); notice('测试记录已保存');
  } catch (error) {
    if (error.status === 409) $('reload-conflict').hidden = false;
    throw error;
  } finally {
    savingRecord=false;
    submit.disabled=close.disabled=$('upload').disabled=false;
    for (const button of $('record-images').querySelectorAll('[data-remove-field-photo]')) button.disabled = false;
    renderPendingPhotos();
  }
},'editor-notice');

guard(async()=>{
  const today=await api('/api/state');
  $('day').value=today.day;
  await guard(restoreJob)();
  await load();
  if (!shared && (state.ssh_configured || state.replay)) {
    $('auto-scan').checked = sessionStorage.getItem('box-auto-sync')!=='off';
    if ($('auto-scan').checked) await scanDay();
  }
})();


if (shared) {
  $('raw-mode-help').textContent = '服务器准备 ZIP；下载由浏览器保存到本机';
  $('signout').onclick = guard(async()=>{
    await api('/api/logout', {});
    sessionStorage.removeItem('box-dismissed-jobs');
    location.replace('/');
  });
  $('reload-conflict').onclick = guard(async()=>{
    if (!window.confirm('重新读取会放弃本窗口未保存的输入和待上传照片，是否继续？')) return;
    await openRecord(current);
    clearPendingPhotos();
    renderPendingPhotos();
  }, 'editor-notice');
  let reloading = false;
  setInterval(guard(async()=>{
    if (!state || reloading || document.hidden || document.querySelector('dialog[open]')) return;
    reloading = true;
    try { await load(); } finally { reloading = false; }
  }), 4000);
}
