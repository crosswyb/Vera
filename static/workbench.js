/* Meeting research workbench. All meeting and source content stays plain text. */
(() => {
  'use strict';

  const $ = (id) => document.getElementById(id);
  const systemTheme = window.matchMedia('(prefers-color-scheme: dark)');
  const themeValues = new Set(['system', 'light', 'dark']);
  let themePreference = window.__ZSJH_THEME_PREFERENCE__;
  if (!themeValues.has(themePreference)) {
    try { themePreference = localStorage.getItem('wb_theme'); } catch { /* Browser storage may be unavailable. */ }
  }
  if (!themeValues.has(themePreference)) themePreference = 'system';
  function applyTheme(value = themePreference) {
    themePreference = themeValues.has(value) ? value : 'system';
    document.documentElement.dataset.theme = themePreference === 'system' ? (systemTheme.matches ? 'dark' : 'light') : themePreference;
    $('theme-preference').value = themePreference;
  }
  applyTheme();
  systemTheme.addEventListener('change', () => applyTheme());
  window.addEventListener('storage', event => { if (event.key === 'wb_theme' && !nativeAvailable()) applyTheme(event.newValue); });
  const layoutValues = new Set(['a', 'b']);
  let layoutPreference = window.__ZSJH_LAYOUT_PREFERENCE__;
  if (!layoutValues.has(layoutPreference)) {
    try { layoutPreference = localStorage.getItem('wb_layout'); } catch { /* Visual preferences also work without browser storage. */ }
  }
  if (!layoutValues.has(layoutPreference)) layoutPreference = 'a';
  const densityValues = new Set(['comfortable', 'compact']);
  let densityPreference = window.__ZSJH_DENSITY_PREFERENCE__;
  if (!densityValues.has(densityPreference)) {
    try { densityPreference = localStorage.getItem('wb_density'); } catch { /* Optional visual preference. */ }
  }
  function applyDensity(value = densityPreference, persist = false) {
    densityPreference = densityValues.has(value) ? value : 'comfortable';
    document.documentElement.dataset.density = densityPreference;
    $('density-preference').value = densityPreference;
    if (persist) {
      try { localStorage.setItem('wb_density', densityPreference); } catch { /* In-memory preference remains active. */ }
      if (nativeAvailable()) postNative({action:'setDensityPreference', densityPreference});
      text($('density-status'), densityPreference === 'compact' ? '已切换为紧凑密度' : '已切换为舒适密度');
    }
  }
  function syncMeetingPanels() {
    const grid = $('work-grid');
    const reading = grid.dataset.mobilePanel === 'results';
    const searching = grid.dataset.leftPane === 'search';
    const searchDetail = searching && reading;
    const wide = wideMeeting();
    const triple = layoutPreference === 'b' && window.matchMedia('(min-width:1201px)').matches;
    grid.dataset.layoutMode = searchDetail ? 'search-detail' : triple ? 'triple' : wide ? reading ? 'reading' : 'overview' : 'single';
    $('questions-panel').hidden = (reading && !wide) || searchDetail;
    $('results-panel').hidden = searchDetail ? false : !(reading || triple);
    const searchPanel = $('meeting-search-panel');
    if (searchPanel) searchPanel.hidden = !searching;
  }
  function applyLayout(value = layoutPreference, persist = false) {
    layoutPreference = layoutValues.has(value) ? value : 'a';
    document.documentElement.dataset.layout = layoutPreference;
    for (const button of document.querySelectorAll('.layout-switch [data-layout]')) {
      button.setAttribute('aria-pressed', String(button.dataset.layout === layoutPreference));
    }
    $('layout-preference').value = layoutPreference;
    syncMeetingPanels();
    if (persist) {
      try { localStorage.setItem('wb_layout', layoutPreference); } catch { /* Native preferences are persisted by the host. */ }
      if (nativeAvailable()) nativePost('setLayoutPreference', null, null, null, null, layoutPreference);
      text($('layout-status'), layoutPreference === 'b' ? '已切换为全景布局' : '已切换为静阅布局');
    }
  }
  window.addEventListener('storage', event => { if (event.key === 'wb_layout' && !nativeAvailable()) applyLayout(event.newValue); });
  const state = {
    token: '', authGeneration: 0, home: null, snapshot: null, meetingId: '', selectedQuestionId: '',
    request: null, selection: 0, detailTab: 'answer', dialogQuestion: null, queryQuestion: null,
    artifactCache: new Map(), artifactRequests: new Map(), detailSignature: '',
    transcriptSignature: '', questionSignature: '', activitySignature: '', noticeTimer: null,
    pendingButtons: new Set(), route: 'meetings', filter: 'all', queueFilter: 'all', descending: true,
    search: '', librarySignature: '', recentIds: [], homeRequest: null,
    native: window.__ZSJH_NATIVE__ || null, switchTarget: null, endTarget: '', importTarget: '', importFileID: '', nativeFileError: '', importRetry: null, importResume: false, permissionTarget: '',
    serviceSettings: null, settingsRequest: null, settingsBusy: false, settingsDirty: false,
    storageSettings: null, storageRequest: null, storageRefreshPending: false, storageError: '',
    clearModelKey: false, clearSearchKey: false, manageTarget: null, deletionReady: false,
    snapshotReceivedAt: 0, serverOffset: 0, transcriptHistory: null, transcriptNavigationSequence: 0, returnNote: null,
    searchReturn: false, snapshotEtag: '', homeEtag: '', lastSnapshotPollAt: 0,
    fastRefreshTimer: null, refreshQueued: false,
  };
  const meetingSearch = {timer: null, controller: null, sequence: 0, previousFocus: null, full: null, preview: null};
  let workbenchReady = false;
  let pendingRecordingMeetingId = '';
  applyLayout();
  applyDensity();
  window.addEventListener('storage', event => { if (event.key === 'wb_density' && !nativeAvailable()) applyDensity(event.newValue); });
  const feishu = window.createFeishuSettings({api, state, $, element, text, safeURL});
  const speech = window.createSpeechSettings({api, state, $, text, nativeAvailable, postNative, time, audioTime, renderRuntime:renderSpeechRuntime});
  const memory = window.createWorkbenchMemory({api, state, $, element, text, date, transcriptStamp, notice,
    locateCitation: locateAskCitation, openTranscriptSource, openSummarySource, openManualResearch: openManualQuestion, openPreference,
    openPermissions: mid => { if (mid) void selectMeeting(mid, '', 'answer', true, openPermissions); },
    refreshMeeting:refreshNow, setRoute});
  const questionStates = {
    candidate: '待确认', queued: '等待研究', running: '正在研究', completed: '任务完成',
    insufficient: '研究结束·证据不足', failed: '任务失败', cancelled: '已取消',
    superseded: '已被新版本替代', outcome_unknown: '请求结果未知', paused: '已暂停',
    waiting_dependency: '等待前置资料',
    needs_query: '待补检索词', needs_review: '依据已更正·待复核', backlog: '队列已满·待整理',
  };
  const evidenceStates = {supported: '有来源支持', mixed: '有条件结论', insufficient: '证据不足', model_explanation: '模型解释·未核验', meeting_context: '来自本场发言'};
  const meetingResolutionLabels = {answered: '会上已答复', partial: '会上有部分答复', follow_up: '会上安排了跟进', missing: '仍需核对'};
  const stages = {searching: '搜索资料', reading: '读取原文', synthesizing: '整理回答', publishing: '保存文档', queued: '等待执行', detecting: '问题识别', research_unavailable: '研究服务暂不可用', budget_exhausted: '本次请求额度已用完', invalid_evidence_or_contract: '返回资料未通过校验', context_invalid: '原话精修后引文已变化，请重试', outcome_unknown: '请求结果未知，请确认后重试'};
  const captureStates = {idle: '未连接', disconnected: '未连接', ready: '音频已就绪', listening: '正在收听', running: '正在采音', capturing: '正在采音', paused: '收听已暂停', stopped: '采音已停止', error: '音频异常', gap: '采音存在缺口', level: '收到音频电平', status: '组件状态更新', unavailable: '音频不可用', bridge: '知了桥接', not_connected: '未连接'};
  const meetingStates = {active: '会议进行中', running: '会议进行中', open: '会议进行中', paused: '会议已暂停', ended: '会议已结束', stopped: '已全部停止', expired: '数据已到期清理', created: '会议已创建', deleting: '正在删除', delete_failed: '删除未完成'};
  const sources = {system: '电脑声音', microphone: '麦克风', mic: '麦克风', file: '音频文件', manual: '文字补充', synthetic: '合成讨论', cicada: '知了转写'};
  const audioInputs = {
    system: {label: '电脑声音', sources: ['system'], help: '仅收听电脑上播放的声音。'},
    microphone: {label: '麦克风', sources: ['microphone'], help: '直接对着系统当前输入设备讲话。'},
    both: {label: '电脑声音＋麦克风', sources: ['system', 'microphone'], help: '同时收听会议播放和你的发言。建议戴耳机，避免外放声音被重复收录。'},
  };
  const activeStates = new Set(['candidate', 'queued', 'running', 'paused', 'waiting_dependency', 'needs_review', 'needs_query', 'backlog']);
  const retryStates = new Set(['failed', 'insufficient', 'cancelled', 'outcome_unknown', 'paused']);

  function text(node, value) {
    const next = value === undefined || value === null ? '' : String(value);
    if (node.textContent !== next) node.textContent = next;
  }
  function element(tag, className, value) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (value !== undefined) text(node, value);
    return node;
  }
  function icon(name, className = '') {
    const node = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    if (className) node.setAttribute('class', className);
    node.setAttribute('aria-hidden', 'true');
    const use = document.createElementNS('http://www.w3.org/2000/svg', 'use');
    use.setAttribute('href', `#i-${name}`);
    node.append(use);
    return node;
  }
  function empty(container, value) { container.replaceChildren(element('p', 'empty-state', value)); }
  function readable(value) {
    if (typeof value === 'string') return value;
    if (value && typeof value === 'object') return value.text || value.message || value.reason || value.title || JSON.stringify(value);
    return value === null || value === undefined ? '' : String(value);
  }
  function date(value) {
    if (value === undefined || value === null || value === '') return null;
    const result = new Date(typeof value === 'number' ? value * (value < 1e12 ? 1000 : 1) : value);
    return Number.isNaN(result.getTime()) ? null : result;
  }
  function retracted(segment) { return segment.type === 'transcript.retracted'; }
  function segmentSource(segment) {
    if (state.snapshot?.meeting?.mode === 'demo') return '示例发言';
    if (segment.capture_epoch === 'manual') return '文字补充';
    const source = sources[segment.source] || segment.source || '转写';
    const provider = speech.label(segment.provider);
    return provider ? `${source} · ${provider}` : source;
  }
  function audioTime(ms = 0) { const seconds = Math.floor(ms / 1000); return `${Math.floor(seconds / 3600) ? Math.floor(seconds / 3600) + ':' : ''}${String(Math.floor(seconds / 60) % 60).padStart(2,'0')}:${String(seconds % 60).padStart(2,'0')}`; }
  function segmentTime(segment) {
    if (segment.source === 'system' || segment.source === 'microphone') {
      return segment.occurred_at || segment.received_at;
    }
    return segment.received_at || segment.occurred_at;
  }
  function transcriptStamp(segment) {
    return segment.source === 'file' ? audioTime(segment.audio_start_ms) : time(segmentTime(segment));
  }
  function time(value, full = false) {
    const result = date(value);
    return result ? result.toLocaleString('zh-CN', full ? {month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false} : {hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false}) : '时间未知';
  }
  function safeURL(value) {
    try {
      const url = new URL(value);
      return ['https:', 'http:'].includes(url.protocol) && !url.username && !url.password ? url : null;
    } catch { return null; }
  }
  function sourceLink(source, label) {
    const url = safeURL(source.url);
    if (!url) return element('span', '', label);
    const link = element('a', '', label);
    link.href = url.href;
    link.target = '_blank';
    link.rel = 'noopener noreferrer';
    return link;
  }
  function notice(message, error = false) {
    clearTimeout(state.noticeTimer);
    text($('notice'), message);
    $('notice').dataset.error = String(error);
    $('notice').hidden = false;
    state.noticeTimer = setTimeout(() => { $('notice').hidden = true; }, error ? 12000 : 5000);
  }
  function nativeAvailable() { return Boolean(window.webkit?.messageHandlers?.workbench); }
  function meetingFolderId() {
    const meeting = state.snapshot?.meeting;
    return nativeAvailable() && meeting?.directory && meeting.id === state.meetingId ? meeting.id : null;
  }
  function openMeetingFolder() {
    const id = meetingFolderId();
    if (id) nativePost('openOutput', id);
  }
  function postNative(message) {
    if (!nativeAvailable()) { notice('请在真实交互桌面 App 中使用本机功能。', true); return false; }
    window.webkit.messageHandlers.workbench.postMessage(message);
    return true;
  }
  function nativePost(action, meetingId, fileId, audioSource, themePreference, layoutPreference) {
    return postNative({action, ...(meetingId ? {meetingId} : {}), ...(fileId ? {fileId} : {}), ...(audioSource ? {audioSource} : {}), ...(themePreference ? {themePreference} : {}), ...(layoutPreference ? {layoutPreference} : {})});
  }
  async function stopCaptureAndWait() {
    const bound = state.native?.meetingId;
    if (!bound) return;
    const isFile = state.native?.inputKind === 'audio_file';
    return await new Promise((resolve, reject) => {
      const cleanup = () => { window.removeEventListener('zsjh-native-state', changed); clearTimeout(timeout); };
      const changed = ({detail}) => {
        if (!detail) return;
        if (detail.captureFinishMeetingId === bound && detail.captureFinish === 'failed') {
          cleanup(); reject(new Error(detail.status || '未能确认转写和录音已保存。会议尚未结束。')); return;
        }
        if (detail.meetingId) return;
        if (['complete', 'with_gaps', 'no_audio'].includes(detail.captureFinish) && detail.captureFinishMeetingId === bound) {
          cleanup(); resolve(detail.captureFinish); return;
        }
        // The file worker uses the import endpoint to persist its final state.
        if (isFile) {
          cleanup();
          api(`/live/v2/meetings/${encodeURIComponent(bound)}/snapshot`).then(({meeting}) => {
            if (['completed','cancelled','failed','interrupted'].includes(meeting?.audio_import?.state)) resolve(meeting.audio_import.state);
            else reject(new Error('未能确认文件转写已保存。会议尚未结束。'));
          }, reject);
        }
      };
      const timeout = setTimeout(() => { cleanup(); reject(new Error('音频仍在收尾，请稍后重试。会议尚未结束。')); }, 14000);
      window.addEventListener('zsjh-native-state', changed);
      if (state.native?.canStop) nativePost('stopCapture', bound);
      else nativePost('requestState');
    });
  }
  function calendarDate(value) {
    return date(value)?.toLocaleString('zh-CN', {month:'2-digit', day:'2-digit', hour:'2-digit', minute:'2-digit', hour12:false}) || '—';
  }
  function meetingClock(seconds) {
    const total = Math.max(0, Math.floor(seconds || 0));
    const h = Math.floor(total / 3600);
    const m = Math.floor(total / 60) % 60;
    const s = total % 60;
    return `${h ? `${h}:` : ''}${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`;
  }
  function meetingDurationText(seconds, exact = false) {
    const total = Math.max(0, Math.floor(seconds || 0));
    const h = Math.floor(total / 3600);
    const m = Math.floor(total / 60) % 60;
    const s = total % 60;
    if (h > 0) {
      if (exact) return s > 0 ? `${h} 小时 ${m} 分 ${s} 秒` : m > 0 ? `${h} 小时 ${m} 分` : `${h} 小时`;
      return m > 0 ? `${h} 小时 ${m} 分` : `${h} 小时`;
    }
    if (m > 0) return s ? `${m} 分 ${s} 秒` : `${m} 分钟`;
    return `${s} 秒`;
  }
  function meetingRecordingDurationSeconds(meeting) {
    const byEpoch = new Map();
    for (const r of meeting?.recordings || []) {
      if (!Number.isFinite(r?.duration_ms) || r.duration_ms <= 0) continue;
      const key = r.epoch || r.id || byEpoch.size;
      byEpoch.set(key, Math.max(byEpoch.get(key) || 0, r.duration_ms));
    }
    let totalMs = 0;
    for (const ms of byEpoch.values()) totalMs += ms;
    return totalMs > 0 ? totalMs / 1000 : null;
  }
  function meetingDurationInfo(meeting, nowSeconds = (Date.now() - state.serverOffset) / 1000) {
    if (!meeting) return null;
    if (meeting.input_kind === 'audio_file') {
      const ms = meeting.audio_import?.duration_ms
        || meeting.audio_retranscription?.duration_ms
        || (meeting.recordings || []).find(r => r.source === 'file' && r.duration_ms > 0)?.duration_ms
        || 0;
      if (!Number.isFinite(ms) || ms <= 0) return null;
      const seconds = ms / 1000;
      return {
        kind: 'audio', live: false, seconds,
        label: `音频时长 ${meetingDurationText(seconds)}`,
        exactLabel: `音频时长 ${meetingDurationText(seconds, true)}`,
      };
    }
    if (meeting.state === 'active') {
      if (typeof meeting.created_at !== 'number' || !Number.isFinite(meeting.created_at)) return null;
      const seconds = Math.max(0, nowSeconds - meeting.created_at);
      const clock = meetingClock(seconds);
      return {kind: 'live', live: true, seconds, label: `已进行 ${clock}`, exactLabel: `已进行 ${clock}`};
    }
    if (typeof meeting.created_at === 'number' && typeof meeting.ended_at === 'number'
        && Number.isFinite(meeting.created_at) && Number.isFinite(meeting.ended_at)
        && meeting.ended_at >= meeting.created_at) {
      const seconds = meeting.ended_at - meeting.created_at;
      return {
        kind: 'ended', live: false, seconds,
        label: `时长 ${meetingDurationText(seconds)}`,
        exactLabel: `总时长 ${meetingDurationText(seconds, true)}`,
      };
    }
    const recorded = meetingRecordingDurationSeconds(meeting);
    if (recorded !== null) {
      return {
        kind: 'recorded', live: false, seconds: recorded,
        label: `录音时长 ${meetingDurationText(recorded)}`,
        exactLabel: `录音时长 ${meetingDurationText(recorded, true)}`,
      };
    }
    return null;
  }
  function libraryCurrentMetaText(active) {
    const info = meetingDurationInfo(active);
    return [
      active.input_kind === 'audio_file' ? '音频导入' : active.mode === 'demo' ? '示例会议' : '会议进行中',
      info?.label || '',
      `${active.question_count ?? 0} 个查证问题`,
      `${active.document_count ?? 0} 份文件`,
    ].filter(Boolean).join(' · ');
  }
  function meetingHash() {
    const detail = $('work-grid').dataset.mobilePanel === 'results' && state.selectedQuestionId;
    const left = $('work-grid').dataset.leftPane;
    return `#meeting/${encodeURIComponent(state.meetingId)}${detail ? `?question=${encodeURIComponent(state.selectedQuestionId)}&tab=${state.detailTab}` : ['files','summary'].includes(left) ? `?view=${left}` : ''}`;
  }
  const preferenceTabs = [...document.querySelectorAll('.prefs-tabs [role="tab"]')];
  const settingsSaveToolbar = $('settings-save-toolbar');
  const settingsSaveGroups = [...settingsSaveToolbar.querySelectorAll('[data-save-preference]')];
  let preference = 'start';
  function settingsHash() { return preference === 'start' ? '#settings' : `#settings/${preference}`; }
  function selectPreference(key, focus = false) {
    const owner = state.home?.member?.role === 'owner';
    const ownerTabs = ['feishu', 'output', 'memory'];
    const selected = preferenceTabs.find(tab => tab.id === 'prefs-tab-' + key && (owner || !ownerTabs.includes(key))) || preferenceTabs[0];
    preference = selected.id.slice('prefs-tab-'.length);
    for (const group of settingsSaveGroups) group.hidden = group.dataset.savePreference !== preference;
    settingsSaveToolbar.hidden = settingsSaveGroups.every(group => group.hidden);
    for (const tab of preferenceTabs) {
      const on = tab === selected;
      tab.hidden = !owner && ownerTabs.some(key => tab.id === 'prefs-tab-' + key);
      tab.setAttribute('aria-selected', String(on)); tab.tabIndex = on ? 0 : -1;
      $(tab.getAttribute('aria-controls')).hidden = !on;
    }
    document.querySelector('[data-pref-step="sync"]').hidden = !owner;
    if (focus) selected.focus();
    if (preference === 'audio' && state.route === 'settings' && nativeAvailable()) nativePost('checkQwenModel');
    if (preference === 'feishu' && state.route === 'settings') feishu.open();
    if (preference === 'output' && state.route === 'settings') memory.openOutput();
    if (preference === 'memory' && state.route === 'settings') memory.openSettings();
  }
  for (const tab of preferenceTabs) {
    tab.addEventListener('click', () => openPreference(tab.id.slice('prefs-tab-'.length)));
    tab.addEventListener('keydown', event => {
      const visible = preferenceTabs.filter(item => !item.hidden), n = visible.length, i = visible.indexOf(tab);
      const index = {ArrowLeft:(i+n-1)%n, ArrowRight:(i+1)%n, Home:0, End:n-1}[event.key];
      if (index === undefined) return;
      event.preventDefault(); openPreference(visible[index].id.slice('prefs-tab-'.length));
    });
  }
  function openPreference(key) {
    if (state.route !== 'settings') {
      preference = key;
      setRoute('settings');
      $('prefs-tab-' + preference).focus();
      return;
    }
    selectPreference(key, true);
    const hash = settingsHash();
    if (location.hash !== hash) {
      history.pushState(null, '', hash);
      $('main').scrollTop = 0;
    }
  }
  document.querySelectorAll('[data-pref-go]').forEach(button => button.addEventListener('click', () => {
    openPreference(button.dataset.prefGo);
    if (button.dataset.prefStep === 'search') $('service-search-provider').focus();
  }));
  function setRoute(route, updateHistory = true, askEntry = null) {
    closeMeetingSearch();
    if (route === 'vera' && state.home?.member?.role !== 'owner') route = 'meetings';
    if (route !== state.route) {
      memory.closeAsk();
      state.transcriptNavigationSequence += 1;
      if (state.route === 'materials') {
        closeMaterialReading();
        materialShelf.request?.abort();
        materialShelf.requestKey = '';
      }
    }
    state.route = ['meetings', 'materials', 'meeting', 'vera', 'guide', 'settings'].includes(route) ? route : 'meetings';
    $('workspace').dataset.route = state.route;
    $('workspace').dataset.mobileNav = 'closed';
    $('toggle-navigation').setAttribute('aria-expanded', 'false');
    for (const name of ['library', 'materials', 'meeting', 'vera', 'guide', 'settings']) $(name + '-view').hidden = (name === 'library' ? 'meetings' : name) !== state.route;
    for (const button of document.querySelectorAll('button[data-route]')) {
      if (button.hasAttribute('data-owner-view')) button.hidden = state.home?.member?.role !== 'owner';
      if (button.dataset.route === state.route) button.setAttribute('aria-current', 'page');
      else button.removeAttribute('aria-current');
    }
    $('back-library').hidden = !['meeting','vera','settings'].includes(state.route);
    text($('breadcrumb'), state.route === 'meeting' ? state.snapshot?.meeting?.title || '会议' : {meetings:'工作区', materials:'工作区', vera:'Vera', guide:'如何使用', settings:'设置'}[state.route]);
    const searchLabel = state.route === 'meeting' ? '搜索本场发言或问题' : state.route === 'materials' ? '搜索资料标题或会议名称' : '搜索会议';
    $('library-search').placeholder = searchLabel;
    $('library-search').value = state.route === 'meeting' ? '' : state.route === 'materials' ? materialShelf.search : state.search;
    text($('library-search-label'), searchLabel);
    renderLibrary();
    renderNativeRecovery();
    renderSettings();
    if (state.route === 'settings') { loadServiceSettings(); loadStorageSettings(); selectPreference(preference); }
    if (updateHistory) {
      const hash = state.route === 'settings' ? settingsHash() : state.route === 'meeting' ? meetingHash() : `#${state.route}`;
      if (location.hash !== hash) history.pushState(null, '', hash);
    }
    if (state.route === 'vera') memory.enter(askEntry);
    $('main').scrollTop = 0;
  }
  async function readRoute() {
    const [path, query = ''] = location.hash.slice(1).split('?');
    if (path.startsWith('meeting/')) {
      let id;
      try { id = decodeURIComponent(path.slice(8)); } catch { setRoute('meetings'); return; }
      const params = new URLSearchParams(query);
      if ((state.home?.meetings || []).some((m) => m.id === id)) {
        const opened = await selectMeeting(id, params.get('question') || '', ['sources','document'].includes(params.get('tab')) ? params.get('tab') : 'answer', false);
        if (opened && ['files','summary'].includes(params.get('view'))) setMeetingTab(params.get('view'), false);
        return;
      }
      notice('这场会议已不可访问或已清理。', true);
    }
    if (path === 'vera' || path.startsWith('vera/')) {
      const id = path.startsWith('vera/') ? path.slice(5) : '';
      setRoute('vera', false, {sessionId:/^[a-f0-9]{32}$/.test(id) ? id : null});
      return;
    }
    if (path === 'memory' || path === 'settings' || path.startsWith('settings/')) {
      preference = path === 'memory' ? 'memory' : path.slice('settings/'.length) || 'start';
      setRoute('settings', false);
      const hash = settingsHash();
      if (location.hash !== hash) history.replaceState(null, '', hash);
      return;
    }
    setRoute(path, false);
  }
  function renderRecent() {
    const meetings = state.home?.meetings || [];
    const current = meetings.find(m => m.id === state.native?.meetingId) || (state.snapshot?.meeting?.state === 'active' ? state.snapshot.meeting : null);
    const recording = state.native?.backgroundRecording;
    const showRecording = Boolean(recording?.meetingId && (state.route !== 'meeting' || state.meetingId !== recording.meetingId));
    const rows = state.recentIds.filter(id => id !== current?.id && id !== recording?.meetingId).map(id => meetings.find(m => m.id === id)).filter(Boolean).slice(0, 4);
    const list = $('recent-meetings');
    const signature = JSON.stringify(rows.map(m => [m.id, m.title]));
    if (list.dataset.signature !== signature) {
      list.dataset.signature = signature;
      list.replaceChildren(...rows.map(meeting => {
        const button = element('button', 'recent-link');
        button.dataset.meetingId = meeting.id;
        button.title = meeting.title;
        button.setAttribute('aria-label', meeting.title);
        button.append(icon('file'), element('span', '', meeting.title));
        return button;
      }));
    }
    document.querySelector('.recent-section').hidden = !rows.length;
    $('current-meeting-nav').hidden = !current || (showRecording && current.id === recording.meetingId);
    $('return-meeting').dataset.meetingId = current?.id || '';
    text($('current-meeting-name'), current?.title || '');
    $('return-meeting').title = current ? `返回会议：${current.title}` : '';
    $('return-meeting').setAttribute('aria-label', $('return-meeting').title);
    $('background-recording-nav').hidden = !showRecording;
    const recordingButton = $('background-recording-status');
    recordingButton.dataset.meetingId = recording?.meetingId || '';
    if (showRecording) {
      const meeting = meetings.find(m => m.id === recording.meetingId);
      const title = meeting?.title || '当前会议';
      const details = [recording.status || captureStates[recording.captureState], recording.elapsed].filter(Boolean);
      text($('background-recording-label'), title);
      text($('background-recording-detail'), details.join(' · '));
      recordingButton.title = `查看后台录音：${title}`;
      recordingButton.setAttribute('aria-label', recordingButton.title);
    }
    for (const button of document.querySelectorAll('.app-sidebar [data-meeting-id]')) {
      if (state.route === 'meeting' && button.dataset.meetingId === state.meetingId) button.setAttribute('aria-current','page');
      else button.removeAttribute('aria-current');
    }
  }
  function closeMeetingSearch(restoreFocus = false) {
    clearTimeout(meetingSearch.timer);
    meetingSearch.controller?.abort();
    meetingSearch.sequence += 1;
    const panel = $('meeting-search-popover');
    if (panel.matches(':popover-open')) panel.hidePopover();
    if (restoreFocus) {
      const previous = meetingSearch.previousFocus;
      const usable = previous?.isConnected && previous !== document.body && previous !== document.documentElement
        && previous !== $('library-search') && !panel.contains(previous);
      $('library-search').blur();
      if (usable) previous.focus({preventScroll: true});
      if (!usable || document.activeElement !== previous) $('main').focus({preventScroll: true});
    }
  }
  function closeMeetingSearchFromOutside(event) {
    if (!event.target.closest('.global-search, #meeting-search-popover')) closeMeetingSearch();
  }
  function positionMeetingSearch() {
    const bounds = document.querySelector('.global-search').getBoundingClientRect();
    const panel = $('meeting-search-popover');
    const width = Math.min(520, window.innerWidth - 24);
    panel.style.width = `${width}px`;
    panel.style.left = `${Math.max(12, Math.min(bounds.left, window.innerWidth - width - 12))}px`;
    panel.style.top = `${bounds.bottom + 6}px`;
    panel.style.maxHeight = `${Math.max(120, window.innerHeight - bounds.bottom - 22)}px`;
  }
  function searchExcerpt(value, query) {
    const node = element('span', 'meeting-search-excerpt');
    const index = value.toLocaleLowerCase().indexOf(query.toLocaleLowerCase());
    const start = Math.max(0, index - 24);
    const end = Math.min(value.length, Math.max(index + query.length + 60, start + 100));
    if (start) node.append(document.createTextNode('…'));
    node.append(document.createTextNode(value.slice(start, Math.max(start, index))));
    if (index >= 0) node.append(element('mark', '', value.slice(index, index + query.length)));
    node.append(document.createTextNode(value.slice(index >= 0 ? index + query.length : start, end)));
    if (end < value.length) node.append(document.createTextNode('…'));
    return node;
  }
  async function locateSearchSegment(segment, mid, exactRevision = false) {
    const sequence = ++state.transcriptNavigationSequence;
    const history = state.transcriptHistory;
    const current = () => state.route === 'meeting' && mid === state.meetingId && state.snapshot
      && sequence === state.transcriptNavigationSequence && history === state.transcriptHistory;
    const find = () => [...$('transcript-list').children].find(row => row.dataset.segmentId === segment.segment_id);
    if (!current()) return;
    $('follow-transcript').checked = false;
    state.searchReturn = false;
    setMeetingTab('transcript');
    if (exactRevision || !find()) {
      const page = await api(`/live/v2/meetings/${encodeURIComponent(mid)}/segments?before=${segment.event_seq + 1}`);
      if (!current()) return;
      const found = page.segments.find(row => row.segment_id === segment.segment_id);
      if (!found || page.revision_epoch !== state.snapshot.transcript_page.revision_epoch
          || exactRevision && (found.revision !== segment.revision || retracted(found))) {
        notice(exactRevision ? '这条引用的发言已更正、撤回或暂时无法定位。' : '这段发言已更新，请重新搜索。', true);
        return;
      }
      state.transcriptHistory = {epoch: page.revision_epoch, rows: new Map(page.segments.map(row => [row.segment_id, row])), page, focused: true, loading: false};
      renderTranscripts(state.snapshot.segments, true);
    }
    const row = find();
    if (row) {
      row.tabIndex = -1;
      row.focus({preventScroll: true});
      row.scrollIntoView({block: 'center'});
    }
  }
  async function locateAskCitation(citation, showDispute = true) {
    if (showDispute && citation.transcript_disputed) return openTranscriptSource(citation);
    const mid = citation.meeting_id;
    const locate = () => {
      memory.closeAsk();
      return locateSearchSegment(citation, mid, true);
    };
    if (mid !== state.meetingId || state.route !== 'meeting') {
      await selectMeeting(mid, '', 'answer', true, locate);
    } else {
      await locate();
    }
  }
  async function openTranscriptSource(ref) {
    if (!ref?.meeting_id || !ref?.segment_id) return;
    const url = `/live/v2/meetings/${encodeURIComponent(ref.meeting_id)}/transcript/${encodeURIComponent(ref.segment_id)}`;
    const source = await api(url);
    const dialog = $('transcript-source-dialog');
    const field = $('transcript-source-text');
    const form = $('transcript-source-form');
    const report = $('transcript-source-status');
    const edit = $('transcript-source-edit');
    const play = $('transcript-source-play');
    text($('transcript-source-context'), [source.title, transcriptStamp(source)].filter(Boolean).join(' · '));
    text(report, source.transcript_disputed ? '这段录音的转写有分歧，相关结论已暂停使用。' : '');
    field.value = source.text;
    field.readOnly = true;
    $('transcript-source-save').hidden = true;
    edit.hidden = !source.can_correct;
    edit.onclick = () => {
      field.readOnly = false;
      edit.hidden = true;
      $('transcript-source-save').hidden = false;
      field.focus();
    };
    play.hidden = !source.recording_id || !nativeAvailable();
    play.onclick = () => postNative({action:'playTranscriptSource', meetingId:ref.meeting_id,
      segmentId:ref.segment_id, revision:source.revision});
    $('transcript-source-locate').onclick = () => {
      dialog.close();
      void locateAskCitation({...ref, ...source}, false).catch(error => notice(error.message, true));
    };
    form.onsubmit = event => {
      event.preventDefault();
      if (field.readOnly) return;
      void perform($('transcript-source-save'), async () => {
        try {
          await api(url, {method:'PUT', body:{expected_revision:source.revision, text:field.value.trim()}});
          dialog.close();
          if (state.route === 'settings') await memory.openBusinessMemory();
          if (state.meetingId === ref.meeting_id) await refreshNow();
          notice('已更正原话，Vera 将重新核对相关内容。');
        } catch (error) { text(report, error.message); }
      });
    };
    dialog.showModal();
  }
  let summaryRevisionSession = null;
  const summarySections = {topics:'讨论要点', decisions:'明确决定', actions:'后续行动', open_questions:'未决问题'};
  function summaryRevisionURL(meetingId, anchor) {
    const base = `/live/v2/meetings/${encodeURIComponent(meetingId)}/summary-revisions`;
    return anchor ? `${base}/${encodeURIComponent(anchor)}` : base;
  }
  function summarySessionCurrent(session) {
    return summaryRevisionSession === session && $('summary-revision-dialog').open
      && state.authGeneration === session.authGeneration;
  }
  function tokenizeSummaryDiff(value) {
    return String(value || '').match(/[A-Za-z0-9]+(?:[._-][A-Za-z0-9]+)*|\s+|[\u4e00-\u9fff]|./g) || [];
  }
  function computeSummaryDiff(oldText, newText) {
    if (oldText === newText) return [{op:'eq', text:oldText}];
    const a = tokenizeSummaryDiff(oldText);
    const b = tokenizeSummaryDiff(newText);
    let start = 0;
    while (start < a.length && start < b.length && a[start] === b[start]) start += 1;
    let endA = a.length - 1;
    let endB = b.length - 1;
    while (endA >= start && endB >= start && a[endA] === b[endB]) { endA -= 1; endB -= 1; }
    const prefix = a.slice(0, start).map(token => ({op:'eq', text:token}));
    const suffix = a.slice(endA + 1).map(token => ({op:'eq', text:token}));
    const midA = a.slice(start, endA + 1);
    const midB = b.slice(start, endB + 1);
    const m = midA.length;
    const n = midB.length;
    const dp = Array.from({length: m + 1}, () => new Uint16Array(n + 1));
    for (let i = m - 1; i >= 0; i -= 1) {
      for (let j = n - 1; j >= 0; j -= 1) {
        dp[i][j] = midA[i] === midB[j] ? dp[i + 1][j + 1] + 1 : Math.max(dp[i + 1][j], dp[i][j + 1]);
      }
    }
    const midOps = [];
    let i = 0;
    let j = 0;
    while (i < m && j < n) {
      if (midA[i] === midB[j]) { midOps.push({op:'eq', text:midA[i]}); i += 1; j += 1; }
      else if (dp[i + 1][j] >= dp[i][j + 1]) { midOps.push({op:'del', text:midA[i]}); i += 1; }
      else { midOps.push({op:'ins', text:midB[j]}); j += 1; }
    }
    while (i < m) { midOps.push({op:'del', text:midA[i]}); i += 1; }
    while (j < n) { midOps.push({op:'ins', text:midB[j]}); j += 1; }
    const merged = [];
    for (const part of [...prefix, ...midOps, ...suffix]) {
      const prev = merged[merged.length - 1];
      if (prev && prev.op === part.op) prev.text += part.text;
      else merged.push({...part});
    }
    return merged;
  }
  function renderSummaryDiff(container, oldText, newText) {
    container.replaceChildren();
    if (oldText.trim() === newText.trim()) {
      container.append(element('span', 'muted', '尚未改动。直接在上方输入框修改需要调整的字词即可。'));
      return;
    }
    for (const part of computeSummaryDiff(oldText, newText)) {
      if (part.op === 'del') container.append(element('del', '', part.text));
      else if (part.op === 'ins') container.append(element('ins', '', part.text));
      else container.append(document.createTextNode(part.text));
    }
  }
  function syncSummaryRevisionDiff() {
    const session = summaryRevisionSession;
    if (!session?.editing) return;
    const row = session.options.get($('summary-revision-select').value);
    const field = $('summary-revision-text');
    const existing = row && typeof row.current_basis === 'boolean';
    const staleExisting = existing && !row.current_basis;
    const diffWrap = $('summary-revision-diff-wrap');
    const restore = $('summary-revision-restore');
    if (!row || staleExisting) {
      diffWrap.hidden = true;
      $('summary-revision-diff').replaceChildren();
      text($('summary-revision-diff-status'), '');
      restore.hidden = true;
      restore.disabled = true;
      $('summary-revision-save').disabled = true;
      return;
    }
    const baseline = row.text || '';
    const current = field.value;
    const changed = current.trim() !== baseline.trim();
    diffWrap.hidden = false;
    renderSummaryDiff($('summary-revision-diff'), baseline, current);
    text($('summary-revision-diff-status'), changed ? '已改动' : '未改动');
    restore.hidden = false;
    restore.disabled = session.busy || current === baseline;
    $('summary-revision-save').disabled = session.busy || field.readOnly || !current.trim() || !changed;
  }
  function syncSummaryRevisionSelection() {
    const session = summaryRevisionSession;
    if (!session?.editing) return;
    const select = $('summary-revision-select');
    const row = session.options.get(select.value);
    const field = $('summary-revision-text');
    const existing = row && typeof row.current_basis === 'boolean';
    const staleExisting = Boolean(existing && !row.current_basis);
    select.disabled = session.busy || !session.options.size;
    $('summary-revision-field').hidden = !row;
    text($('summary-revision-context'), !row
      ? (session.busy ? '正在读取纪要…' : '当前没有可修订的纪要段落。')
      : (staleExisting ? '原话已更正。这段旧修订已暂停使用，可在这里撤回。' : ''));
    field.value = row ? row.text : '';
    field.readOnly = Boolean(session.busy || staleExisting);
    $('summary-revision-withdraw').hidden = !existing;
    $('summary-revision-withdraw').disabled = session.busy;
    syncSummaryRevisionDiff();
  }
  function showSummaryRevision(session) {
    summaryRevisionSession = session;
    $('summary-revision-choice').hidden = !session.editing;
    $('summary-revision-field').hidden = true;
    $('summary-revision-diff-wrap').hidden = true;
    $('summary-revision-diff').replaceChildren();
    text($('summary-revision-diff-status'), '');
    $('summary-revision-restore').hidden = true;
    $('summary-revision-save').hidden = !session.editing;
    $('summary-revision-withdraw').hidden = true;
    text($('summary-revision-title'), session.editing ? '修订纪要' : '纪要修订');
    text($('summary-revision-context'), '');
    text($('summary-revision-error'), '');
    $('summary-revision-dialog').showModal();
  }
  async function loadSummaryRevisionOptions(session, selected) {
    session.busy = true;
    syncSummaryRevisionSelection();
    try {
      const data = await api(summaryRevisionURL(session.meetingId));
      if (!summarySessionCurrent(session)) return;
      session.version = data.summary_version;
      session.options = new Map([...data.revisions, ...data.points].map(row => [row.anchor, row]));
      const select = $('summary-revision-select');
      select.replaceChildren(...[...session.options.values()].map(row => {
        const label = typeof row.current_basis === 'boolean' ? '已修订' : summarySections[row.section];
        const excerpt = row.text.length > 58 ? row.text.slice(0, 58) + '…' : row.text;
        const option = element('option', '', `${label} · ${excerpt}`);
        option.value = row.anchor;
        return option;
      }));
      if (session.options.has(selected)) select.value = selected;
    } catch (error) {
      if (summarySessionCurrent(session)) text($('summary-revision-error'), error.message);
    } finally {
      session.busy = false;
      if (summarySessionCurrent(session)) syncSummaryRevisionSelection();
    }
  }
  async function openSummaryRevisionEditor() {
    if ($('summary-revision-dialog').open || !state.meetingId) return;
    const session = {meetingId:state.meetingId, authGeneration:state.authGeneration, editing:true, options:new Map()};
    $('summary-revision-select').replaceChildren();
    showSummaryRevision(session);
    await loadSummaryRevisionOptions(session);
  }
  async function openSummarySource(ref) {
    if ($('summary-revision-dialog').open) return;
    const session = {meetingId:ref.meeting_id, authGeneration:state.authGeneration, editing:false};
    const source = await api(`${summaryRevisionURL(ref.meeting_id, ref.summary_anchor)}?revision=${encodeURIComponent(ref.revision)}`);
    if (state.authGeneration !== session.authGeneration || $('summary-revision-dialog').open) return;
    showSummaryRevision(session);
    text($('summary-revision-context'), source.text);
  }
  async function saveSummaryRevision(withdraw) {
    const session = summaryRevisionSession;
    if (!session?.editing || session.busy || !summarySessionCurrent(session)) return;
    const row = session.options.get($('summary-revision-select').value);
    if (!row || withdraw && typeof row.current_basis !== 'boolean') return;
    const field = $('summary-revision-text');
    const revised = field.value.trim();
    const errorMessage = $('summary-revision-error');
    if (!withdraw && (!revised || field.readOnly)) {
      text(errorMessage, '请填写修订内容。');
      return;
    }
    if (!withdraw && revised === (row.text || '').trim()) {
      text(errorMessage, '尚未改动，请修改后再保存。');
      return;
    }
    session.busy = true;
    text(errorMessage, '');
    for (const id of ['summary-revision-save','summary-revision-withdraw','summary-revision-restore','summary-revision-select']) $(id).disabled = true;
    field.readOnly = true;
    try {
      await api(summaryRevisionURL(session.meetingId, row.anchor), {
        method:withdraw ? 'DELETE' : 'PUT',
        body:withdraw ? {expected_revision:row.revision}
          : {expected_revision:row.revision, summary_version:session.version, text:revised},
      });
      if (!summarySessionCurrent(session)) return;
      $('summary-revision-dialog').close();
      notice(withdraw ? '已撤回纪要修订。' : '已保存纪要修订。');
    } catch (error) {
      if (summarySessionCurrent(session)) {
        session.busy = false;
        syncSummaryRevisionSelection();
        field.value = revised;
        syncSummaryRevisionDiff();
        text(errorMessage, error.message);
      }
    }
  }
  $('summary-revision-open').addEventListener('click', openSummaryRevisionEditor);
  $('summary-revision-select').addEventListener('change', () => {
    text($('summary-revision-error'), '');
    syncSummaryRevisionSelection();
  });
  $('summary-revision-text').addEventListener('input', () => {
    text($('summary-revision-error'), '');
    syncSummaryRevisionDiff();
  });
  $('summary-revision-restore').addEventListener('click', () => {
    const session = summaryRevisionSession;
    if (!session?.editing || session.busy || !summarySessionCurrent(session)) return;
    const row = session.options.get($('summary-revision-select').value);
    if (!row) return;
    const field = $('summary-revision-text');
    field.value = row.text || '';
    text($('summary-revision-error'), '');
    syncSummaryRevisionDiff();
    field.focus();
  });
  $('summary-revision-form').addEventListener('submit', event => {
    event.preventDefault();
    void saveSummaryRevision(false);
  });
  $('summary-revision-withdraw').addEventListener('click', () => void saveSummaryRevision(true));
  $('summary-revision-dialog').addEventListener('close', () => {
    if ($('summary-revision-dialog').open) return;
    summaryRevisionSession = null;
    $('summary-revision-select').replaceChildren();
    $('summary-revision-text').value = '';
    $('summary-revision-diff-wrap').hidden = true;
    $('summary-revision-diff').replaceChildren();
    text($('summary-revision-diff-status'), '');
    $('summary-revision-restore').hidden = true;
    text($('summary-revision-context'), '');
  });
  function fullSearchFromResult(query, result) {
    return {query, segments: [...result.segments], questions: [...result.questions],
      segmentOffset: result.segments.length, questionOffset: result.questions.length,
      segmentTotal: result.segment_total ?? result.segments.length,
      questionTotal: result.question_total ?? result.questions.length,
      moreSegments: Boolean(result.more_segments), moreQuestions: Boolean(result.more_questions),
      filter: 'all', loading: false};
  }
  function searchResultButton(row, query, mid, full = false) {
    const button = element('button', full ? 'meeting-search-full-hit' : 'meeting-search-hit');
    button.type = 'button';
    if (full) button.append(element('span', 'meeting-search-full-kind', row.segment_id ? '转写' : '查证问题'));
    button.append(searchExcerpt(row.text || row.title, query), element('span', full ? 'meeting-search-full-meta' : 'meeting-search-meta',
      row.segment_id ? `${sources[row.source] || '发言'} · ${time(segmentTime(row))}` : questionStates[row.state] || row.state));
    button.addEventListener('click', () => perform(button, async () => {
      if (row.segment_id) {
        closeMeetingSearch();
        await locateSearchSegment(row, mid);
      } else if (mid === state.meetingId) {
        state.searchReturn = full;
        closeMeetingSearch();
        await selectMeeting(mid, row.id);
        $('question-title').tabIndex = -1;
        $('question-title').focus({preventScroll: true});
      }
    }));
    return button;
  }
  function renderFullMeetingSearch() {
    const full = meetingSearch.full;
    if (!full) return;
    text($('meeting-search-query'), `搜索“${full.query}”`);
    for (const button of $('meeting-search-filters').querySelectorAll('button')) {
      const filter = button.dataset.searchFilter;
      const count = filter === 'segments' ? full.segmentTotal : filter === 'questions' ? full.questionTotal : full.segmentTotal + full.questionTotal;
      text(button.querySelector('span'), count);
      button.setAttribute('aria-pressed', String(filter === full.filter));
    }
    const groups = full.filter === 'segments' ? [['转写', full.segments, full.moreSegments]]
      : full.filter === 'questions' ? [['查证问题', full.questions, full.moreQuestions]]
      : [['转写', full.segments, full.moreSegments], ['查证问题', full.questions, full.moreQuestions]];
    const list = $('meeting-search-full-list');
    list.replaceChildren();
    let loaded = 0;
    for (const [label, rows] of groups) {
      if (!rows.length) continue;
      loaded += rows.length;
      const section = element('section', 'meeting-search-full-group');
      section.append(element('h3', '', label));
      for (const row of rows) section.append(searchResultButton(row, full.query, state.meetingId, true));
      list.append(section);
    }
    if (!loaded) empty(list, '本场没有匹配结果，可以换个关键词。');
    const loadedCount = full.filter === 'segments' ? full.segments.length : full.filter === 'questions' ? full.questions.length : full.segments.length + full.questions.length;
    const total = full.filter === 'segments' ? full.segmentTotal : full.filter === 'questions' ? full.questionTotal : full.segmentTotal + full.questionTotal;
    text($('meeting-search-count'), total ? `已加载 ${loadedCount} / ${total} 条结果` : '没有匹配结果');
    const more = full.filter === 'segments' ? full.moreSegments : full.filter === 'questions' ? full.moreQuestions : full.moreSegments || full.moreQuestions;
    $('meeting-search-load-more').hidden = !more;
    $('meeting-search-load-more').disabled = full.loading;
    text($('meeting-search-full-status'), full.loading ? '正在加载更多结果…' : total ? '结果来自本场会议的全部已保存转写和查证问题。' : '');
  }
  async function loadMoreMeetingSearch() {
    const full = meetingSearch.full;
    if (!full || full.loading) return;
    const more = full.filter === 'segments' ? full.moreSegments : full.filter === 'questions' ? full.moreQuestions : full.moreSegments || full.moreQuestions;
    if (!more) return;
    full.loading = true;
    renderFullMeetingSearch();
    try {
      const result = await api(`/live/v2/meetings/${encodeURIComponent(state.meetingId)}/search?q=${encodeURIComponent(full.query)}&segment_offset=${full.segmentOffset}&question_offset=${full.questionOffset}`);
      if (meetingSearch.full !== full) return;
      full.segments.push(...result.segments);
      full.questions.push(...result.questions);
      full.segmentOffset += result.segments.length;
      full.questionOffset += result.questions.length;
      full.segmentTotal = result.segment_total ?? full.segmentTotal;
      full.questionTotal = result.question_total ?? full.questionTotal;
      full.moreSegments = Boolean(result.more_segments);
      full.moreQuestions = Boolean(result.more_questions);
    } catch (error) {
      if (meetingSearch.full === full) notice(error.message, true);
    } finally {
      if (meetingSearch.full === full) { full.loading = false; renderFullMeetingSearch(); }
    }
  }
  async function openFullMeetingSearch() {
    const query = $('library-search').value.trim();
    if (!query || state.route !== 'meeting' || !state.snapshot) return;
    closeMeetingSearch();
    const preview = meetingSearch.preview;
    if (preview?.query === query) meetingSearch.full = fullSearchFromResult(query, preview.result);
    else {
      try {
        const result = await api(`/live/v2/meetings/${encodeURIComponent(state.meetingId)}/search?q=${encodeURIComponent(query)}`);
        meetingSearch.full = fullSearchFromResult(query, result);
      } catch (error) { notice(error.message, true); return; }
    }
    state.searchReturn = false;
    setMeetingTab('search', false);
    renderFullMeetingSearch();
    $('meeting-search-heading').focus({preventScroll: true});
  }
  async function runMeetingSearch() {
    meetingSearch.controller?.abort();
    const sequence = ++meetingSearch.sequence;
    const query = $('library-search').value.trim();
    const mid = state.meetingId;
    const container = $('meeting-search-results');
    container.replaceChildren();
    if (!query) { text($('meeting-search-status'), '输入关键词，查找本场发言或问题。'); return; }
    text($('meeting-search-status'), '正在搜索本场会议…');
    const controller = new AbortController();
    meetingSearch.controller = controller;
    try {
      const result = await api(`/live/v2/meetings/${encodeURIComponent(mid)}/search?q=${encodeURIComponent(query)}`, {signal: controller.signal});
      if (sequence !== meetingSearch.sequence || mid !== state.meetingId || state.route !== 'meeting') return;
      meetingSearch.preview = {query, result};
      if (meetingSearch.full && meetingSearch.full.query !== query) meetingSearch.full = fullSearchFromResult(query, result);
      const groups = [['发言', result.segments, result.more_segments], ['查证问题', result.questions, result.more_questions]];
      let count = 0;
      for (const [label, rows, more] of groups) {
        if (!rows.length) continue;
        count += rows.length;
        const section = element('section', 'meeting-search-group');
        section.append(element('h2', '', `${label} · ${more ? '最近 ' : ''}${rows.length}${more ? ' 条' : ''}`));
        for (const row of rows) section.append(searchResultButton(row, query, mid));
        container.append(section);
      }
      text($('meeting-search-status'), count ? `本场找到 ${count}${result.more_segments || result.more_questions ? ' 条以上' : ' 条'}匹配结果` : '本场没有匹配结果，可以换个关键词。');
      if (meetingSearch.full?.query === query) renderFullMeetingSearch();
    } catch (error) {
      if (error.name !== 'AbortError' && sequence === meetingSearch.sequence) text($('meeting-search-status'), `搜索未完成：${error.message}`);
    }
  }
  function openMeetingSearch() {
    if (state.route !== 'meeting' || !state.snapshot) return;
    const panel = $('meeting-search-popover');
    positionMeetingSearch();
    if (!panel.matches(':popover-open')) panel.showPopover();
    meetingSearch.controller?.abort();
    meetingSearch.sequence += 1;
    clearTimeout(meetingSearch.timer);
    $('meeting-search-results').replaceChildren();
    text($('meeting-search-status'), $('library-search').value.trim() ? '正在搜索本场会议…' : '输入关键词，查找本场发言或问题。');
    meetingSearch.preview = null;
    meetingSearch.timer = setTimeout(runMeetingSearch, 180);
  }
  const materialShelf = {
    search:'', scope:null, beforeSearch:null, id:'', limit:40, reading:false, listScroll:0,
    requestKey:'', request:null, content:null, raw:false, signature:''
  };
  const narrowMaterials = matchMedia('(max-width: 740px)');
  const documentLabels = {saved:'已保存', pending:'待保存', save_failed:'保存失败', conflict:'保留人工修改'};
  const materialDate = new Intl.DateTimeFormat('zh-CN', {month:'numeric', day:'numeric'});
  const materialTime = new Intl.DateTimeFormat('zh-CN', {hour:'2-digit', minute:'2-digit', hour12:false});
  const materialMonth = new Intl.DateTimeFormat('zh-CN', {year:'numeric', month:'long'});
  function formatMaterialDate(value, format = materialDate) {
    const parsed = date(value);
    return parsed ? format.format(parsed) : '—';
  }

  // Format the blocks emitted by artifact_writer. Text nodes keep both generated and edited documents inert.
  function renderMaterialBody() {
    const target = $('material-preview-body');
    const content = materialShelf.content;
    target.replaceChildren();
    if (content === null) return;
    if (!content.trim()) { target.append(element('p', '', '文档内容为空。')); return; }
    if (materialShelf.raw) { target.append(element('pre', '', content)); return; }

    let block = null;
    let code = null;
    let fence = '';
    let firstContent = true;
    for (const line of content.split(/\r?\n/)) {
      if (code) {
        if (line.trim().startsWith(fence)) { code = null; fence = ''; }
        else code.append(document.createTextNode(line + '\n'));
        continue;
      }
      const fenceStart = line.trim().match(/^(\x60{3,}|~{3,})/);
      const heading = line.match(/^(#{1,6})\s+(.+)$/);
      const item = line.match(/^([-+*]|\d+[.)])\s+(.+)$/);
      const quote = line.match(/^\s*>\s?(.*)$/);
      if (!line.trim()) { block = null; continue; }
      if (firstContent && heading?.[1] === '#' && heading[2].trim() === $('material-preview-title').textContent.trim()) {
        firstContent = false;
        continue;
      }
      firstContent = false;
      if (fenceStart) {
        fence = fenceStart[1];
        code = element('code');
        const pre = element('pre');
        pre.append(code);
        target.append(pre);
        block = null;
      } else if (heading) {
        target.append(element(heading[1].length <= 2 ? 'h4' : 'h5', '', heading[2]));
        block = null;
      } else if (item) {
        const tag = /^\d/.test(item[1]) ? 'ol' : 'ul';
        if (block?.localName !== tag) {
          block = element(tag);
          if (tag === 'ol') block.start = Number.parseInt(item[1], 10);
          target.append(block);
        }
        block.append(element('li', '', item[2]));
      } else if (quote && (block?.localName === 'ol' || block?.localName === 'ul') && line.startsWith(' ')) {
        block.lastElementChild.append(element('blockquote', '', quote[1]));
      } else if (quote) {
        if (block?.localName !== 'blockquote') { block = element('blockquote'); target.append(block); }
        else block.append(document.createTextNode('\n'));
        block.append(document.createTextNode(quote[1]));
      } else if (/^\s+/.test(line) && (block?.localName === 'ol' || block?.localName === 'ul')) {
        block.lastElementChild.append(document.createTextNode('\n' + line.trim()));
      } else {
        if (block?.localName !== 'p') { block = element('p'); target.append(block); }
        else block.append(document.createTextNode('\n'));
        block.append(document.createTextNode(line));
      }
    }
  }

  function previewLibraryMaterial(record, force = false, meetingTitle = '') {
    const key = record ? JSON.stringify([record.id, record.title, record.version, record.state, record.basis_stale]) : '';
    text($('material-context'), record && meetingTitle ? meetingTitle + ' · ' + calendarDate(record.created_at) : '');
    if (!force && materialShelf.requestKey === key && (key || $('material-preview-title').textContent)) return;
    materialShelf.request?.abort();
    materialShelf.request = null;
    materialShelf.requestKey = key;
    materialShelf.content = null;
    if (!force) materialShelf.raw = false;
    $('material-source').hidden = true;
    $('material-open').hidden = !record;
    $('material-reload').hidden = true;
    $('material-scroll').scrollTop = 0;
    renderMaterialBody();
    text($('material-preview-title'), record ? record.title || '未命名资料' : '请选择一份资料');
    text($('material-preview-state'), record ? '正在读取文档…' : '');
    if (!record) return;

    const controller = new AbortController();
    const token = state.token;
    materialShelf.request = controller;
    const current = () => materialShelf.request === controller && state.token === token && state.route === 'materials';
    api('/live/v2/artifacts/' + encodeURIComponent(record.id), {signal:controller.signal}).then(result => {
      if (!current()) return;
      const file = result.document || record;
      const labels = ['第 ' + record.version + ' 版', documentLabels[file.state] || file.state || '状态未知'];
      if (file.basis_stale) labels.push('依据已更正，仅供历史参考');
      if (file.externally_modified) labels.push('显示磁盘中的人工修改');
      if (file.on_disk === false && file.state === 'saved') labels.push('磁盘文件不存在，显示登记内容');
      text($('material-preview-state'), labels.join(' · '));
      materialShelf.content = result.content || '';
      updateMaterialSource();
      $('material-reload').hidden = false;
    }).catch(error => {
      if (!current() || controller.signal.aborted) return;
      text($('material-preview-state'), '未能读取文档：' + error.message);
      $('material-reload').hidden = false;
    });
  }

  function updateMaterialSource() {
    $('material-source').hidden = materialShelf.content === null;
    text($('material-source'), materialShelf.raw ? '查看阅读版' : '查看 Markdown');
    renderMaterialBody();
  }

  function materialMatch(label, query, className) {
    const node = element('span', className);
    const index = query ? label.toLocaleLowerCase().indexOf(query) : -1;
    if (index < 0) { text(node, label); return node; }
    node.append(document.createTextNode(label.slice(0, index)),
      element('mark', '', label.slice(index, index + query.length)),
      document.createTextNode(label.slice(index + query.length)));
    return node;
  }

  function renderMaterialCatalog(groups, count, query) {
    const catalog = $('materials-catalog');
    const picker = $('materials-scope');
    const scroll = catalog.scrollTop;
    const focused = catalog.contains(document.activeElement) ? document.activeElement.dataset.materialScope : null;
    function scopeButton(id, title, total, meeting = null) {
      const button = element('button', 'materials-meeting-row');
      button.type = 'button';
      button.dataset.materialScope = id;
      button.title = title;
      button.setAttribute('aria-pressed', String(materialShelf.scope === id));
      const tally = (meeting ? formatMaterialDate(meeting.created_at) + ' · ' : '') + total + ' 份';
      button.append(icon(meeting ? 'folder' : 'file'), materialMatch(title, query, 'materials-meeting-name'),
        element('span', 'materials-tally', tally));
      return button;
    }
    const allTitle = query ? '全部搜索结果' : '全部资料';
    const allButton = scopeButton('', allTitle, count);
    const options = [new Option(allTitle, '')];
    const content = [allButton];
    let month = '';
    let list = null;
    for (const {meeting, count:total} of groups) {
      const label = formatMaterialDate(meeting.created_at, materialMonth);
      if (label !== month) {
        month = label;
        list = element('ul', 'materials-rows');
        content.push(element('h3', 'materials-month', label), list);
      }
      const title = meeting.title || '未命名会议';
      const item = element('li');
      item.append(scopeButton(meeting.id, title, total, meeting));
      list.append(item);
      options.push(new Option(title, meeting.id));
    }
    catalog.replaceChildren(...content);
    catalog.scrollTop = scroll;
    if (focused !== null) [...catalog.querySelectorAll('button')].find(node => node.dataset.materialScope === focused)?.focus({preventScroll:true});
    picker.replaceChildren(...options);
    picker.value = materialShelf.scope;
    text($('materials-meeting-count'), groups.length + ' 场');
  }

  function renderMaterials() {
    if (!state.home) return;
    const meetings = state.home.meetings || [];
    const records = state.home.materials || [];
    const meetingIndex = new Map(meetings.map(meeting => [meeting.id, meeting]));
    const query = materialShelf.search.trim().toLocaleLowerCase();
    const selectedMeeting = $('materials-meeting-filter').value;
    const selectedStatus = $('materials-status').value;
    const descending = $('materials-sort').value === 'new';
    const filtered = records.filter(record => {
      const meeting = meetingIndex.get(record.meeting_id);
      if (query && ![record.title, meeting?.title].some(value => (value || '').toLocaleLowerCase().includes(query))) return false;
      if (selectedMeeting === 'active' && meeting?.state !== 'active') return false;
      if (selectedMeeting === 'ended' && meeting?.state === 'active') return false;
      if (selectedMeeting === 'import' && meeting?.input_kind !== 'audio_file') return false;
      if (selectedStatus === 'saved') return record.state === 'saved';
      if (selectedStatus === 'stale') return record.basis_stale;
      if (selectedStatus === 'trouble') return ['save_failed', 'conflict'].includes(record.state);
      return true;
    });
    const counts = new Map();
    for (const record of filtered) counts.set(record.meeting_id, (counts.get(record.meeting_id) || 0) + 1);
    const groups = meetings.filter(meeting => counts.has(meeting.id))
      .sort((a, b) => b.created_at - a.created_at)
      .map(meeting => ({meeting, count:counts.get(meeting.id)}));
    const firstVisit = materialShelf.scope === null;
    if (firstVisit) materialShelf.scope = groups[0]?.meeting.id || '';
    if (materialShelf.scope && !counts.has(materialShelf.scope)) materialShelf.scope = '';
    const scopedMeeting = meetingIndex.get(materialShelf.scope);
    const rows = filtered.filter(record => !materialShelf.scope || record.meeting_id === materialShelf.scope)
      .sort((a, b) => (a.created_at - b.created_at) * (descending ? -1 : 1));
    const visible = rows.slice(0, materialShelf.limit);
    if (firstVisit && !query && !narrowMaterials.matches) materialShelf.id = visible[0]?.id || '';
    const selected = visible.find(record => record.id === materialShelf.id);
    if (!selected) { materialShelf.id = ''; materialShelf.reading = false; }
    $('materials-view').dataset.reading = String(materialShelf.reading);
    const signature = JSON.stringify([records.length, counts.size, materialShelf.scope, materialShelf.id, query, selectedMeeting,
      selectedStatus, descending, visible, rows.length, groups.map(({meeting, count}) => [meeting.id, meeting.title, meeting.created_at, count])]);
    if (signature !== materialShelf.signature) {
      materialShelf.signature = signature;
      text($('materials-total'), countsForLibrary(records) + ' 场会议 · ' + records.length + ' 份资料');
      renderMaterialCatalog(groups, filtered.length, query);
      text($('materials-scope-title'), scopedMeeting?.title || (query ? '全部搜索结果' : '全部会议的资料'));
      text($('materials-count'), rows.length + ' 份资料' + (scopedMeeting ? ' · ' + formatMaterialDate(scopedMeeting.created_at) : ''));
      renderMaterialRows(visible, rows.length, meetingIndex, query, Boolean(records.length));
    }
    previewLibraryMaterial(selected, false, meetingIndex.get(selected?.meeting_id)?.title);
  }

  function countsForLibrary(records) {
    return new Set(records.map(record => record.meeting_id)).size;
  }

  function renderMaterialRows(visible, total, meetingIndex, query, hasRecords) {
    const list = $('materials-list');
    const scroll = list.scrollTop;
    const focused = list.contains(document.activeElement) ? document.activeElement.dataset.materialId : null;
    const content = [];
    if (visible.length) {
      const entries = element('ul', 'materials-rows');
      for (const record of visible) {
        const item = element('li');
        const button = element('button', 'materials-file');
        button.type = 'button';
        button.dataset.materialId = record.id;
        button.setAttribute('aria-current', String(record.id === materialShelf.id));
        button.setAttribute('aria-controls', 'material-preview');
        const name = element('span', 'materials-file-name');
        name.append(materialMatch(record.title || '未命名资料', query, 'materials-file-title'));
        const meeting = meetingIndex.get(record.meeting_id);
        if (!materialShelf.scope) name.append(materialMatch(meeting?.title || '未命名会议', query, 'materials-file-context'));
        const meta = element('span', 'materials-file-meta');
        const when = element('time', '', formatMaterialDate(record.created_at, materialShelf.scope ? materialTime : materialDate));
        const created = date(record.created_at);
        if (created) when.dateTime = created.toISOString();
        meta.append(when);
        if (record.state !== 'saved') {
          const status = element('span', 'materials-file-status', documentLabels[record.state] || record.state || '状态未知');
          status.dataset.state = record.state;
          meta.append(status);
        }
        if (record.basis_stale) meta.append(element('span', 'materials-file-status', '待复核'));
        button.append(icon('file'), name, meta);
        item.append(button);
        entries.append(item);
      }
      content.push(entries);
      if (visible.length < total) {
        const more = element('button', 'text-button materials-more', '再显示 ' + Math.min(40, total - visible.length) + ' 份');
        more.type = 'button';
        more.id = 'materials-more';
        content.push(more);
      }
    } else {
      const message = element('div', 'materials-empty');
      message.append(element('h3', '', hasRecords ? '没有匹配的资料' : '资料会在这里汇集'),
        element('p', '', hasRecords ? '试试其他关键词，或清除筛选。' : '从会议里的「查证问题」生成的资料会出现在这里。'));
      if (hasRecords) {
        const reset = element('button', 'text-button', '清除搜索和筛选');
        reset.type = 'button';
        reset.id = 'materials-reset';
        message.append(reset);
      }
      content.push(message);
    }
    list.replaceChildren(...content);
    list.scrollTop = scroll;
    if (focused) [...list.querySelectorAll('[data-material-id]')].find(node => node.dataset.materialId === focused)?.focus({preventScroll:true});
  }

  function searchMaterials(value) {
    let restore = null;
    if (!materialShelf.search.trim() && value.trim()) {
      materialShelf.beforeSearch = {
        scope:materialShelf.scope, id:materialShelf.id, limit:materialShelf.limit, raw:materialShelf.raw,
        listScroll:$('materials-list').scrollTop, catalogScroll:$('materials-catalog').scrollTop
      };
      materialShelf.scope = '';
      materialShelf.id = '';
      $('materials-catalog').scrollTop = 0;
    } else if (materialShelf.search.trim() && !value.trim()) {
      restore = materialShelf.beforeSearch;
      materialShelf.beforeSearch = null;
      if (restore) { materialShelf.scope = restore.scope; materialShelf.id = restore.id; }
    }
    materialShelf.search = value;
    materialShelf.reading = false;
    materialShelf.limit = restore?.limit || 40;
    $('materials-list').scrollTop = 0;
    renderMaterials();
    if (restore) {
      materialShelf.raw = restore.raw;
      updateMaterialSource();
      $('materials-list').scrollTop = restore.listScroll;
      $('materials-catalog').scrollTop = restore.catalogScroll;
    }
  }

  function switchMaterialScope(scope) {
    if (scope === materialShelf.scope) return;
    materialShelf.scope = scope;
    materialShelf.limit = 40;
    $('materials-list').scrollTop = 0;
    renderMaterials();
  }

  function closeMaterialReading(focus = false) {
    const wasReading = materialShelf.reading;
    materialShelf.reading = false;
    $('materials-view').dataset.reading = 'false';
    if (wasReading) $('materials-list').scrollTop = materialShelf.listScroll;
    if (focus) ($('materials-list').querySelector('[aria-current="true"]') || $('materials-list')).focus({preventScroll:true});
  }
  function renderLibrary() {
    const home = state.home;
    if (!home) return;
    if (state.route === 'materials') { renderMaterials(); renderRecent(); return; }
    const canManage = home.member?.role === 'owner';
    $('meeting-actions-column').hidden = !canManage;
    document.querySelector('.library-column-head').classList.toggle('has-meeting-actions', canManage);
    const meetings = home.meetings || [];
    const query = state.search.trim().toLocaleLowerCase();
    const rows = meetings.filter(meeting => {
      if (query && !(meeting.title || '').toLocaleLowerCase().includes(query)) return false;
      if (state.filter === 'import' && meeting.input_kind !== 'audio_file') return false;
      if (state.filter === 'active' && meeting.state !== 'active') return false;
      if (state.filter === 'ended' && meeting.state === 'active') return false;
      return true;
    }).sort((a, b) => ((a.updated_at || a.created_at) - (b.updated_at || b.created_at)) * (state.descending ? -1 : 1));
    text($('library-description'), `${meetings.length} 场会议 · ${meetings.filter(m => m.state === 'active').length} 场进行中`);
    text($('library-sort'), `最近更新 ${state.descending ? '↓' : '↑'}`);
    $('welcome-strip').hidden = Boolean(query) || home.project?.data_scope !== 'synthetic';
    const active = state.route === 'meetings' && !query && ['all','active'].includes(state.filter) && (meetings.find(m => m.state === 'active' && m.id === state.native?.meetingId) || meetings.find(m => m.state === 'active' && m.id === state.meetingId) || meetings.find(m => m.state === 'active'));
    $('library-current').hidden = !active;
    if (active) {
      text($('library-current-title'), active.title || '未命名会议');
      text($('library-current-meta'), libraryCurrentMetaText(active));
      $('library-resume').dataset.meetingId = active.id;
    }
    const signature = JSON.stringify([state.route, state.filter, state.search, state.descending, canManage, rows]);
    if (signature !== state.librarySignature) {
      state.librarySignature = signature;
      const list = $('library-list');
      const focused = list.contains(document.activeElement) ? document.activeElement.dataset.rowId : null;
      list.replaceChildren(...rows.map(row => {
        const wrap = element('div', canManage ? 'library-entry meeting-entry' : 'library-entry'); wrap.setAttribute('role', 'listitem');
        const button = element('button', 'library-row');
        button.dataset.rowId = row.id;
        button.dataset.meetingId = row.id;
        button.title = row.title || '未命名';
        const name = element('span', 'library-name');
        const paper = element('span', 'paper-icon'); paper.append(icon('meetings'));
        const copy = element('span', 'library-name-copy');
        copy.append(element('span', 'row-title', row.title || '未命名'));
        const subtitle = element('span', 'row-subtitle');
        subtitle.append(document.createTextNode(row.input_kind === 'audio_file' ? '音频导入' : row.data_scope === 'synthetic' ? '示例会议' : '正式会议'));
        const durationInfo = meetingDurationInfo(row);
        if (durationInfo) {
          subtitle.append(document.createTextNode(' · '));
          const durationNode = element('span', 'row-duration', durationInfo.label);
          durationNode.dataset.live = String(durationInfo.live);
          if (durationInfo.live) durationNode.dataset.liveDurationId = row.id;
          subtitle.append(durationNode);
        }
        subtitle.append(document.createTextNode(` · ${row.question_count || 0} 个查证问题`));
        copy.append(subtitle);
        name.append(paper, copy);
        const status = element('span', 'row-state');
        status.dataset.state = row.state;
        status.dataset.stale = String(Boolean(row.basis_stale));
        status.append(element('span', 'status-dot'), document.createTextNode(row.state === 'active' ? '进行中' : meetingStates[row.state] || row.state));
        const updated = row.updated_at || row.created_at;
        const dateNode = element('time', 'row-date', calendarDate(updated));
        if (date(updated)) dateNode.dateTime = date(updated).toISOString();
        button.append(name, status, element('span', 'row-count', `${row.document_count || 0} 份`), dateNode);
        wrap.append(button);
        if (canManage) {
          const actions = element('button', 'meeting-row-actions');
          actions.type = 'button'; actions.dataset.manageMeeting = row.id;
          actions.setAttribute('aria-label', `操作会议：${row.title}`);
          actions.setAttribute('aria-haspopup', 'true'); actions.setAttribute('aria-expanded', 'false');
          actions.setAttribute('aria-controls', 'meeting-actions-menu');
          actions.append(icon('more')); wrap.append(actions);
        }
        return wrap;
      }));
      if (focused) [...list.querySelectorAll('button')].find(node => node.dataset.rowId === focused)?.focus({preventScroll:true});
    }
    $('library-empty').hidden = Boolean(rows.length);
    $('empty-create').hidden = Boolean(query) || state.filter !== 'all';
    $('empty-setup').hidden = $('empty-create').hidden || Boolean(state.home?.meetings?.length);
    text($('library-empty-title'), query ? '没有找到匹配内容' : state.filter === 'all' ? '开始你的第一场会议' : '暂无符合筛选的会议');
    text($('library-empty-message'), query ? '试试更短的关键词，或清除搜索。' : state.filter === 'all' ? '第一次使用？先设置语音转写，再决定是否开启 AI 查证和飞书同步。' : '切换“全部”查看已有会议。');
    renderRecent();
  }

  function renderNativeRecovery() {
    const native = state.native;
    const recovery = native?.recoveryState;
    const recovering = recovery === 'recovering' || recovery === 'retrying';
    const failed = recovery === 'failed';
    const panel = $('native-recovery');
    panel.hidden = !failed && !recovering;
    if (panel.hidden) return;
    text($('native-recovery-title'), recovering ? '正在恢复工作台连接' : '工作台连接出现问题');
    text($('native-recovery-message'), native.recoveryMessage || (recovering ? '正在重新连接本机服务…' : '本机服务暂时不可用，可以尝试重新加载或重连。'));
    const copied = native.diagnosticsCopied === true;
    text($('native-recovery-copy'), copied ? '诊断信息已复制' : '复制诊断信息');
    text($('native-recovery-feedback'), copied ? '诊断信息已复制' : '');
    $('native-recovery-reload').disabled = recovering || native.canReloadWorkbench === false;
    $('native-recovery-reconnect').disabled = recovering || native.canReconnectBackend === false;
  }
  function closeMeetingActions() {
    $('meeting-actions-menu').hidePopover();
    document.querySelectorAll('.meeting-row-actions[aria-expanded="true"]').forEach(button => button.setAttribute('aria-expanded', 'false'));
  }
  function showMeetingActions(button) {
    const meeting = state.home?.meetings.find(m => m.id === button.dataset.manageMeeting);
    if (!meeting) return;
    const wasOpen = button.getAttribute('aria-expanded') === 'true';
    closeMeetingActions();
    if (wasOpen) return;
    state.manageTarget = meeting;
    $('rename-meeting-action').disabled = ['expired', 'deleting', 'delete_failed'].includes(meeting.state);
    const rect = button.getBoundingClientRect();
    const menu = $('meeting-actions-menu');
    menu.style.left = `${Math.max(12, Math.min(rect.right - 180, innerWidth - 192))}px`;
    menu.style.top = `${Math.max(12, Math.min(rect.bottom + 5, innerHeight - 114))}px`;
    menu.showPopover(); button.setAttribute('aria-expanded', 'true');
    menu.querySelector('button:not(:disabled)')?.focus();
  }
  function openRenameMeeting() {
    if (!state.manageTarget) return;
    closeMeetingActions();
    $('rename-meeting-title').value = state.manageTarget.title;
    text($('rename-meeting-error'), '');
    $('rename-meeting-dialog').showModal(); $('rename-meeting-title').select();
  }
  async function openDeleteMeeting() {
    const meeting = state.manageTarget;
    if (!meeting) return;
    closeMeetingActions(); state.deletionReady = false;
    $('confirm-delete-meeting').disabled = true;
    text($('delete-meeting-description'), `将永久删除“${meeting.title}”及其全部内容，此操作无法恢复。`);
    text($('delete-meeting-counts'), '正在确认删除范围…'); text($('delete-meeting-error'), '');
    $('delete-meeting-dialog').showModal(); $('cancel-delete-meeting').focus();
    try {
      const impact = await api(`/live/v2/meetings/${encodeURIComponent(meeting.id)}/deletion`);
      if (state.manageTarget?.id !== meeting.id || !$('delete-meeting-dialog').open) return;
      text($('delete-meeting-counts'), `当前包含 ${impact.question_count} 个查证问题、${impact.segment_count} 条转写记录、${impact.file_count} 个文件。${impact.audio_busy ? '确认后会先停止本场音频处理，再清除内容。' : '尚未完成的查证和纪要将停止，后续返回结果不再保存。'}`);
      state.deletionReady = true; $('confirm-delete-meeting').disabled = false;
    } catch (error) { text($('delete-meeting-error'), error.message); text($('delete-meeting-counts'), '未能确认删除范围，请取消后重试。'); }
  }
  function forgetMeeting(id) {
    memory.forgetMeeting(id);
    if (state.home) {
      state.home.meetings = state.home.meetings.filter(m => m.id !== id);
      state.home.materials = state.home.materials.filter(d => d.meeting_id !== id);
    }
    state.recentIds = state.recentIds.filter(value => value !== id);
    if (state.meetingId === id) {
      state.request?.controller.abort(); state.request = null; state.selection += 1;
      state.meetingId = ''; state.snapshot = null; state.selectedQuestionId = '';
      state.artifactCache.clear(); state.artifactRequests.clear(); resetSignatures();
      $('meeting-select').value = ''; setRoute('meetings');
    }
    renderMeetingOptions(); renderLibrary();
  }
  async function refreshHome() {
    if (!state.token || state.homeRequest) return;
    const token = state.token;
    const pending = api('/live/v2/home', {etag: state.homeEtag, onEtag: value => { state.homeEtag = value; }}); state.homeRequest = pending;
    $('library-refresh-retry').disabled = true;
    try {
      const home = await pending;
      if (state.token !== token) return;
      if (home?.__notModified) {
        $('library-refresh-failure').hidden = true;
        return;
      }
      state.home = home;
      renderMeetingOptions(); renderCapabilities(); renderLibrary();
      $('library-refresh-failure').hidden = true;
    } catch {
      if (state.token === token) $('library-refresh-failure').hidden = false;
    } finally {
      if (state.homeRequest === pending) {
        state.homeRequest = null;
        $('library-refresh-retry').disabled = false;
      }
    }
  }
  $('library-refresh-retry').addEventListener('click', refreshHome);
  function setSync(message, error = false) {
    text($('sync-status'), message);
    $('sync-status').dataset.state = error ? 'error' : 'connected';
  }
  async function api(path, options = {}) {
    const {body, logoutOnUnauthorized = true, etag = '', onEtag = null, ...other} = options;
    const {token, authGeneration} = state;
    const response = await fetch(path, {
      ...other,
      headers: {
        'Authorization': `Bearer ${token}`,
        ...(body !== undefined ? {'Content-Type': 'application/json'} : {}),
        ...(etag ? {'If-None-Match': etag} : {}),
        ...other.headers,
      },
      ...(body !== undefined ? {body: JSON.stringify(body)} : {}),
      cache: 'no-store',
    });
    if (response.status === 304) {
      const nextEtag = response.headers?.get?.('ETag');
      if (onEtag && nextEtag) onEtag(nextEtag);
      return {__notModified: true};
    }
    const result = await response.json().catch(() => ({}));
    if (!response.ok) {
      const failure = new Error(readable(result.error || result.detail || result.message) || `请求失败（${response.status}）`);
      failure.status = response.status;
      failure.code = result.code;
      if (response.status === 401 && logoutOnUnauthorized && state.authGeneration === authGeneration) logout(false);
      throw failure;
    }
    const nextEtag = response.headers?.get?.('ETag');
    if (onEtag && nextEtag) onEtag(nextEtag);
    return result;
  }
  function resetSignatures() {
    state.detailSignature = '';
    state.transcriptSignature = '';
    state.questionSignature = '';
    state.activitySignature = '';
  }
  function meetingEnded() { return state.snapshot?.meeting?.state !== 'active'; }
  function researchAvailable() { return ['active', 'ended'].includes(state.snapshot?.meeting?.state); }
  function automationHeld(question) {
    const meeting = state.snapshot?.meeting;
    const manual = question.manual_requested ?? (question.origin === 'manual');
    return Boolean(meeting?.research_paused && !manual && (['queued', 'backlog'].includes(question.state) || question.state === 'candidate' && meeting.permissions?.auto_search));
  }
  function selectedQuestion() { return (state.snapshot?.questions || []).find((question) => question.id === state.selectedQuestionId) || null; }
  function questionDocument(question) {
    if (!question) return null;
    const documents = state.snapshot?.documents || [];
    return question.artifact_id
      ? documents.find((document) => document.id === question.artifact_id) || null
      : documents.find((document) => document.question_id === question.id && document.question_version === question.version) || null;
  }
  function artifactID(question) {
    return question?.artifact_id || questionDocument(question)?.id || '';
  }
  function rememberToken(value) {
    if (nativeAvailable()) return;
    try { value ? sessionStorage.setItem('wb_access', value) : sessionStorage.removeItem('wb_access'); } catch { /* Access can be disabled by browser settings. */ }
  }
  function logout(showMessage = true) {
    state.authGeneration = (state.authGeneration || 0) + 1;
    state.token = '';
    closeMeetingSearch();
    if (typeof memory !== 'undefined') memory.reset();
    state.transcriptNavigationSequence += 1;
    state.request?.controller.abort();
    state.request = null;
    state.home = null;
    materialShelf.request?.abort();
    Object.assign(materialShelf, {search:'', scope:null, beforeSearch:null, id:'', limit:40, reading:false, listScroll:0,
      requestKey:'', request:null, content:null, raw:false, signature:''});
    for (const id of ['materials-meeting-filter', 'materials-status']) $(id).value = 'all';
    $('materials-sort').value = 'new';
    feishu.reset(); preference = 'start';
    state.snapshot = null;
    state.snapshotEtag = '';
    state.lastSnapshotPollAt = 0;
    state.meetingId = '';
    state.transcriptHistory = state.returnNote = null;
    state.searchReturn = false;
    meetingSearch.full = null;
    meetingSearch.preview = null;
    $('transcript-list').replaceChildren();
    state.selectedQuestionId = '';
    state.homeRequest = null;
    state.librarySignature = '';
    state.recentIds = [];
    state.serviceSettings = null; state.settingsRequest = null; state.settingsDirty = false;
    speech.reset(); state.importRetry = null;
    state.storageSettings = null; state.storageRequest = null; state.storageRefreshPending = false; state.storageError = '';
    state.clearModelKey = false; state.clearSearchKey = false;
    $('service-model-key').value = ''; $('service-search-key').value = '';
    $('meeting-select').value = '';
    state.selection += 1;
    state.transcriptNavigationSequence += 1;
    state.artifactCache.clear();
    state.artifactRequests.clear();
    state.snapshotEtag = '';
    state.homeEtag = '';
    state.lastSnapshotPollAt = 0;
    rememberToken('');
    resetSignatures();
    workbenchReady = false;
    pendingRecordingMeetingId = '';
    $('workspace').hidden = true;
    $('login').hidden = nativeAvailable();
    $('library-refresh-failure').hidden = true;
    setSync('尚未连接');
    document.querySelectorAll('dialog[open]').forEach((dialog) => dialog.close());
    if (nativeAvailable()) nativePost('workbenchConnectionFailed');
    if (showMessage) notice('已退出真实交互');
  }
  async function login(token) {
    const authGeneration = (state.authGeneration = (state.authGeneration || 0) + 1);
    state.token = token;
    setSync('正在读取工作区');
    try {
      const home = await api('/live/v2/home', {logoutOnUnauthorized:false});
      if (state.authGeneration !== authGeneration) return;
      state.home = home;
      rememberToken(token);
      $('login').hidden = true;
      $('workspace').hidden = false;
      $('access-code').value = '';
      renderMeetingOptions();
      renderCapabilities();
      setSync('已连接');
      renderSnapshot();
      if (nativeAvailable()) nativePost('workbenchConnected');
      await readRoute();
      if (state.authGeneration !== authGeneration) return;
      workbenchReady = true;
      if (pendingRecordingMeetingId) {
        const meetingId = pendingRecordingMeetingId;
        pendingRecordingMeetingId = '';
        await selectMeeting(meetingId);
      }
      if (state.authGeneration === authGeneration && nativeAvailable()) nativePost('requestState');
    } catch (error) {
      if (state.authGeneration !== authGeneration) return;
      logout(false);
      if (!nativeAvailable()) text($('login-error'), error.message);
      setSync('未能连接', true);
    }
  }
  function renderMeetingOptions() {
    const select = $('meeting-select');
    const options = [new Option('选择会议', '')];
    for (const meeting of state.home?.meetings || []) {
      const suffix = meeting.data_scope === 'synthetic' ? ' · 合成测试' : '';
      options.push(new Option(`${meeting.title || '未命名会议'}${suffix}`, meeting.id));
    }
    select.replaceChildren(...options);
    select.value = state.meetingId;
  }
  function requestLimitsText() {
    const cap = state.home?.capabilities || {};
    if (cap.model_request_limit === null && cap.search_request_limit === null) return '模型与搜索调用不设次数上限。';
    const limit = (name, value) => value === null ? `${name}不限次数` : Number.isFinite(value) ? `${name}累计上限 ${value} 次` : `${name}按本机配置执行`;
    return `${limit('模型', cap.model_request_limit)}，${limit('搜索', cap.search_request_limit)}。`;
  }
  function coordinatorIssue(meeting) {
    if (!meeting) return '';
    if (!meeting.coordinator_error && meeting.detection_service_error) {
      const retry = meeting.detection_service_retry;
      return `问题识别服务暂时受阻。${meeting.detection_service_error.message || ''} ${retry?.state === 'scheduled' ? `约 ${Math.max(0, Math.ceil(retry.next_at - Date.now() / 1000))} 秒后自动重试（${retry.attempts}/${retry.max_attempts}）。` : '请检查模型服务后重试。'} 转写已保存。`;
    }
    if (meeting.coordinator_error && meeting.coordinator_error_message) {
      const details = meeting.coordinator_error_details || {};
      const retry = meeting.coordinator_retry;
      const elapsed = Number.isFinite(details.elapsed_ms) ? `实际耗时 ${(details.elapsed_ms / 1000).toFixed(1)} 秒。` : '';
      const record = Number.isInteger(details.request_id) ? `请求 #${details.request_id}。` : '';
      const recovery = retry?.state === 'scheduled' ? meeting.research_paused ? '自动重试已暂停，恢复自动查证后继续。' : `约 ${Math.max(0, Math.ceil(retry.next_at - Date.now() / 1000))} 秒后自动重试（${retry.attempts}/${retry.max_attempts}）。` : retry?.state === 'running' ? `正在自动重试（${retry.attempts}/${retry.max_attempts}）。` : retry?.state === 'exhausted' ? `已自动重试 ${retry.attempts} 次，仍未恢复，请检查服务后手动重试。` : '';
      return `${meeting.coordinator_error_message} ${elapsed}${record}${recovery} 转写已保存。`;
    }
    const errors = {
      budget_exhausted: '当时配置的调用额度已用尽，问题识别未完成。转写已保存。',
      model_contract_invalid: '模型返回的内容未通过校验，问题识别已停止。转写已保存。',
      request_failed: '模型请求失败，问题识别已停止。请检查模型连接。转写已保存。',
      continuation_no_progress: '模型重复返回相同问题，自动识别已暂停。转写已保存。',
      continuation_limit: '同批发言需要继续分析，自动识别已暂停。转写已保存。',
      context_invalid: '讨论依据已经更正，问题识别已暂停。转写已保存。',
      outcome_unknown: '问题识别未收到完整结果；旧版本未保留具体错误。转写已保存，可单独重试问题识别。'
    };
    return errors[meeting.coordinator_error] || (meeting.coordinator_state === 'outcome_unknown' ? errors.outcome_unknown : meeting.coordinator_state === 'failed' ? '问题识别未完成。请检查服务配置后重试，转写已保存。' : '');
  }
  function renderCapabilities() {
    const cap = state.home?.capabilities || {};
    const meeting = state.snapshot?.meeting;
    const real = meeting?.data_scope === 'real';
    const modelAllowed = meeting?.permissions ? meeting.permissions.model : (cap.model_meeting_ids || []).includes(meeting?.id);
    const searchAllowed = meeting?.permissions ? meeting.permissions.search : (cap.search_meeting_ids || []).includes(meeting?.id);
    const modelState = cap.model_enabled ? real && !modelAllowed ? '本会议待批准' : '已启用' : '未启用';
    const searchState = cap.search_enabled ? real && !searchAllowed ? '本会议待批准' : '已启用' : '未启用';
    const parts = [`模型：${cap.model_configured ? '已配置' : '未配置'} / ${modelState}`, `搜索：${cap.search_configured === undefined ? '配置待确认' : cap.search_configured ? '已配置' : '未配置'} / ${searchState}`];
    text($('capabilities'), parts.join(' · '));
    renderSettings();
  }
  function renderUpdates() {
    const desktop = nativeAvailable();
    const update = state.native?.updates;
    const checking = update?.state === 'checking';
    const preparing = update?.state === 'preparing';
    const downloading = update?.state === 'downloading';
    const verifying = update?.state === 'verifying';
    const ready = update?.state === 'ready';
    const installing = update?.state === 'installing';
    const available = Boolean(update?.available);
    const busy = checking || preparing || downloading || verifying || installing;
    const failed = update?.state === 'error';
    const failureStage = update?.failureStage;
    const failureLabel = {
      check: '未能检查更新',
      download: '下载更新失败',
      archive: '下载包校验失败',
      validation: '更新包验证失败'
    }[failureStage] || '更新未完成';
    const blockedReason = update?.installBlockedReason || '';
    const progress = Number.isFinite(update?.downloadProgress) ? Math.max(0, Math.min(1, update.downloadProgress)) : null;
    const currentVersion = update?.currentVersion;
    const currentBuild = Number.isInteger(update?.currentBuild) ? update.currentBuild : null;
    const sidebarVersion = $('sidebar-app-version');
    const versionLabel = desktop && currentVersion && currentVersion !== '未知版本'
      ? `${currentVersion}${currentBuild === null ? '' : ` build ${currentBuild}`}` : '';
    text(sidebarVersion, versionLabel);
    sidebarVersion.hidden = !versionLabel;
    text($('update-current-version'), currentVersion
      ? `真实交互 · Vera ${currentVersion}${currentBuild === null ? '' : `（build ${currentBuild}）`}` : '真实交互 · Vera');
    let status = '正在读取版本信息…';
    if (!desktop) status = '请在桌面 App 中检查软件更新。';
    else if (checking) status = '正在检查更新…';
    else if (preparing) status = '正在准备更新包…';
    else if (downloading) status = `正在自动下载新版 ${update.latestVersion}，完成后会提示安装。`;
    else if (verifying) status = '更新包已下载，正在验证…';
    else if (ready) status = `新版 ${update.latestVersion} 已下载，可以安装。${update.error ? `上次操作未完成：${update.error}` : ''}`;
    else if (installing) status = '正在安装更新，应用将重新打开…';
    else if (failed) status = `${failureLabel}：${update.error || '请稍后重试。'}`;
    else if (available) status = `发现新版 ${update.latestVersion}，正在准备自动下载…`;
    else if (update?.state === 'current') status = `当前没有更新。最新正式版为 ${update.latestVersion}。`;
    else if (update) status = '等待自动检查，可随时手动检查。';
    text($('update-status'), status);
    $('check-updates').disabled = !desktop || !update || busy;
    text($('check-updates'), checking ? '正在检查…'
      : failed && ['download', 'archive'].includes(failureStage) ? '重试下载' : '检查更新');
    $('open-update-release').hidden = !desktop || (!failed && !update?.error);
    $('install-update').hidden = !desktop || !ready && !installing;
    $('install-update').disabled = !desktop || !ready || Boolean(blockedReason);
    text($('install-update'), installing ? '正在安装…' : '安装并重新打开');
    $('update-install-blocked').hidden = !desktop || !ready || !blockedReason;
    text($('update-install-blocked'), blockedReason);
    $('update-download').hidden = !desktop || !downloading;
    if (progress === null) $('update-download-progress').removeAttribute('value');
    else $('update-download-progress').value = progress;
    const downloaded = Math.max(0, update?.downloadedBytes || 0) / 1024 / 1024;
    const total = Math.max(0, update?.totalBytes || 0) / 1024 / 1024;
    text($('update-download-detail'), [progress === null ? '' : `${Math.round(progress * 100)}%`,
      total ? `${downloaded.toFixed(1)} / ${total.toFixed(1)} MB` : downloaded ? `${downloaded.toFixed(1)} MB` : '正在连接下载服务…'].filter(Boolean).join(' · '));
    $('update-available').hidden = !desktop || !available;
    const notice = downloading ? `正在下载更新${progress === null ? '' : ` · ${Math.round(progress * 100)}%`}`
      : verifying ? '正在验证更新包…'
      : ready ? '新版已下载 · 安装更新' : installing ? '正在安装更新…' : `发现新版 ${update?.latestVersion || ''}`;
    text($('update-available'), available ? notice : '');
    text($('update-last-checked'), Number.isFinite(update?.checkedAt)
      ? `上次成功检查：${new Date(update.checkedAt * 1000).toLocaleString('zh-CN')}` : '');
    const notes = available ? update.notes || '此版本未提供发布说明。' : '';
    $('update-release-notes').hidden = !notes;
    text($('update-notes'), notes);
  }

  function renderSettings() {
    renderUpdates();
    const cap = state.home?.capabilities || {};
    const native = state.native;
    const desktop = nativeAvailable();
    const liveModel = native?.modelState || 'unknown';
    const fileModel = native?.fileModelState || 'unknown';
    const models = [liveModel, fileModel];
    const downloadingModel = models.includes('downloading');
    const installableModel = models.includes('downloadable');
    let modelMessage = 'Apple 本机转写无需 API Key。';
    if (desktop && downloadingModel) modelMessage = '中文模型正在安装，完成后可重新检查。';
    else if (desktop && installableModel) modelMessage = '请安装尚未就绪的中文模型。';
    else if (desktop && models.includes('unknown')) modelMessage = '请检查本机中文模型状态。';
    const readiness = {installed:'已就绪', downloadable:'待安装', downloading:'安装中', unsupported:'不支持', unknown:'待检查'};
    const liveState = readiness[liveModel] || '待检查', importState = readiness[fileModel] || '待检查';
    const qwen = native?.qwenModel || null;
    const qwenStatus = qwen?.status || 'unknown';
    const qwenReadiness = {installed:'已就绪', downloading:'下载中', verifying:'校验中', not_installed:'待下载', error:'需重试', unsupported:'不支持', unknown:'待检查'};
    const qwenStateLabel = qwenReadiness[qwenStatus] || '待检查';
    const liveProvider = speech.activeProvider('live'), fileProvider = speech.activeProvider('file');
    const selectedLive = liveProvider === 'apple_local' ? liveState : liveProvider === 'qwen_local' ? `Qwen3-ASR ${qwenStateLabel}` : speech.label(liveProvider);
    const selectedFile = fileProvider === 'apple_local' ? importState : fileProvider === 'qwen_local' ? `Qwen3-ASR ${qwenStateLabel}` : speech.label(fileProvider);
    text($('setup-audio'), desktop ? `实时 ${selectedLive} · 文件 ${selectedFile}` : '需在 Mac 检查');
    for (const kind of ['model','search']) text($('setup-' + kind), cap[kind + '_enabled'] ? '已启用' : cap[kind + '_configured'] ? '待启用' : '未配置');
    text($('settings-audio-state'), desktop ? `实时 ${liveState} · 文件 ${importState}` : '请在桌面 App 中检查与安装。');
    text($('settings-model-state'), modelMessage);
    const meetingBusy = Boolean(native?.meetingId);
    $('check-model').disabled = !desktop || !native?.ready || meetingBusy;
    $('install-model').disabled = !desktop || !native?.ready || !installableModel || downloadingModel || meetingBusy;
    text($('install-model'), liveModel === 'installed' && fileModel === 'installed' ? '已安装' : downloadingModel ? '安装中…' : '安装模型');
    const qwenBusy = qwenStatus === 'downloading' || qwenStatus === 'verifying';
    const qwenVerifyBusy = Boolean(qwen?.verifyingProbe);
    const qwenInstalled = qwenStatus === 'installed';
    const qwenUnsupported = qwenStatus === 'unsupported' || qwen?.supportedArchitecture === false;
    const totalBytes = Number(qwen?.totalBytes) || 2467856503;
    const doneBytes = Math.max(0, Number(qwen?.downloadedBytes) || 0);
    const fmtGB = b => `${(b / 1e9).toFixed(2)} GB`;
    const qwenBadge = $('qwen-model-badge');
    text(qwenBadge, !desktop ? '需桌面端' : qwenVerifyBusy ? '自检中' : qwenStateLabel);
    if (qwenBadge.dataset) qwenBadge.dataset.state = qwenInstalled ? 'ready' : (qwenBusy || qwenVerifyBusy) ? 'running' : qwenStatus === 'error' ? 'failed' : '';
    let qwenMessage = '按需下载至本机，实时收听支持流式预览与句末高精度修正。';
    if (!desktop) qwenMessage = '请在 Mac 桌面 App 中管理与使用 Qwen3-ASR 本机高精度模型。';
    else if (qwenUnsupported) qwenMessage = '当前设备非 Apple Silicon (arm64)，暂不支持 MLX 本机高精度推理。';
    else if (qwenStatus === 'downloading') qwenMessage = '正在下载模型权重，支持断点续传；可随时取消。';
    else if (qwenStatus === 'verifying') qwenMessage = '正在进行 SHA-256 完整性校验，确保模型权重准确无误…';
    else if (qwenStatus === 'error') qwenMessage = qwen?.errorMessage || '模型下载或校验未完成，可继续重试。';
    else if (qwenInstalled) qwenMessage = '模型已就绪。可在下方「默认转写方式」中选择用于实时会议或音频文件。';
    else if (doneBytes > 0) qwenMessage = `已缓存 ${fmtGB(doneBytes)} / ${fmtGB(totalBytes)}，点击继续下载即可断点续传。`;
    else if (qwen?.hasLocalCache) qwenMessage = '检测到本机已有缓存快照，可直接一键导入或重新下载。';
    text($('qwen-model-state'), qwenMessage);
    $('qwen-model-download').hidden = !desktop || !qwenBusy;
    const pct = totalBytes > 0 ? Math.min(100, Math.round(doneBytes / totalBytes * 100)) : 0;
    $('qwen-model-progress').max = 100;
    $('qwen-model-progress').value = pct;
    const speedMB = Number(qwen?.speedBytesPerSec) > 0 ? `${(Number(qwen.speedBytesPerSec) / 1048576).toFixed(1)} MB/s` : '';
    text($('qwen-model-progress-detail'), [`${fmtGB(doneBytes)} / ${fmtGB(totalBytes)} (${pct}%)`, speedMB, qwen?.activeSourceLabel || ''].filter(Boolean).join(' · '));
    const lowMem = Boolean(desktop && qwen?.lowMemoryWarning);
    $('qwen-model-memory-note').hidden = !lowMem;
    text($('qwen-model-memory-note'), lowMem ? '当前设备物理内存低于 16 GB；运行期间峰值约占 3.5 GB 统一内存，内存紧张时会自动回退轻量识别。' : '');
    const probe = qwen?.probe || null;
    const probeNode = $('qwen-model-probe-result');
    probeNode.hidden = !desktop || (!qwenVerifyBusy && !probe);
    if (qwenVerifyBusy) {
      text(probeNode, '正在启动推理引擎并试跑内置中文样本…');
      if (probeNode.dataset) probeNode.dataset.state = '';
    } else if (probe) {
      const ok = probe.status === 'passed';
      const meta = [Number.isFinite(probe.elapsedMS) ? `${probe.elapsedMS} ms` : '', Number.isFinite(probe.peakMemoryMB) && probe.peakMemoryMB > 0 ? `峰值 ${probe.peakMemoryMB} MB · 已释放` : '已释放常驻内存'].filter(Boolean).join(' · ');
      text(probeNode, ok ? [`自检通过 · ${meta}`, probe.text || ''].filter(Boolean).join('\n') : `自检失败 · ${probe.error || '未能完成样本识别'}`);
      if (probeNode.dataset) probeNode.dataset.state = ok ? 'success' : 'error';
    }
    $('install-qwen-model').hidden = !desktop || qwenUnsupported || qwenInstalled || qwenBusy;
    $('install-qwen-model').disabled = !desktop || !native?.ready || qwenUnsupported || qwenBusy || meetingBusy;
    text($('install-qwen-model'), doneBytes > 0 && !qwenInstalled ? '继续下载' : '下载模型 (2.47 GB)');
    $('import-qwen-model').hidden = !desktop || qwenInstalled || qwenBusy || !qwen?.hasLocalCache;
    $('import-qwen-model').disabled = !desktop || !native?.ready || qwenUnsupported || qwenBusy || meetingBusy;
    $('cancel-qwen-download').hidden = !desktop || !qwenBusy;
    $('cancel-qwen-download').disabled = !desktop || !native?.ready;
    $('verify-qwen-model').hidden = !desktop || !qwenInstalled;
    $('verify-qwen-model').disabled = !desktop || !native?.ready || qwenVerifyBusy || meetingBusy;
    text($('verify-qwen-model'), qwenVerifyBusy ? '自检中…' : '试跑自检');
    $('remove-qwen-model').hidden = !desktop || (!qwenInstalled && doneBytes === 0) || qwenBusy;
    $('remove-qwen-model').disabled = !desktop || !native?.ready || qwenVerifyBusy || meetingBusy;
    text($('remove-qwen-model'), qwenInstalled ? '移除释放空间' : '清理未完成缓存');
    text($('settings-reasoning-badge'), cap.model_enabled ? '已启用' : cap.model_configured ? '待启用' : '未配置');
    text($('settings-search-badge'), cap.search_enabled ? '已启用' : cap.search_configured ? '待启用' : '未配置');
    text($('settings-authorization'), `新会议默认开启联网查证，可在创建或导入时关闭。自动搜索使用公开检索词。${requestLimitsText()}`);
    renderProviderSettings();
    speech.render();
    renderStorageSettings();
    text($('settings-retention'), '录音、转写、纪要与查证资料长期保存在本机，不会自动到期删除。仅在你确认删除会议时清除该会议资料。');
    $('guide-demo').hidden = state.home?.project?.data_scope !== 'synthetic';
  }

  function renderStorageSettings() {
    const desktop = nativeAvailable();
    const owner = state.home?.member?.role === 'owner';
    const root = state.storageSettings?.output_root;
    text($('settings-output-root'), root || (state.storageRequest ? '正在读取保存位置…' : '保存位置暂不可用'));
    $('settings-output-root').title = root || '';
    $('settings-open-folder').disabled = !desktop || !root;
    $('settings-choose-folder').disabled = !desktop || !owner || !root || Boolean(state.storageRequest);
    text($('settings-output-help'), `选择后自动保存，仅新建会议使用此位置，已有会议资料不移动。${!desktop ? '请在桌面 App 中选择或打开文件夹。' : !owner ? '只有工作区主持人可以修改保存位置。' : ''}`);
    text($('storage-settings-result'), state.storageError);
    $('storage-settings-result').dataset.state = state.storageError ? 'error' : '';
  }
  async function loadStorageSettings(force = false) {
    if (!state.token || !state.home) return;
    if (state.storageRequest) { if (force) state.storageRefreshPending = true; return; }
    if (!force && state.storageSettings) return;
    const request = {}, token = state.token;
    state.storageRequest = request; state.storageError = '';
    renderStorageSettings();
    try {
      const value = await api('/live/v2/storage');
      if (state.token !== token || state.storageRequest !== request) return;
      if (typeof value.output_root !== 'string' || !value.output_root) throw new Error('服务未返回有效保存位置');
      state.storageSettings = value;
    } catch (error) {
      if (state.token === token && state.storageRequest === request) state.storageError = `保存位置读取失败：${error.message}。可点击“重新载入已保存的设置”重试。`;
    } finally {
      if (state.storageRequest === request) {
        state.storageRequest = null;
        const refresh = state.storageRefreshPending; state.storageRefreshPending = false;
        renderStorageSettings();
        if (refresh) loadStorageSettings(true);
      }
    }
  }

  function providerMessage(id, value, status = '') {
    text($(id), value);
    $(id).dataset.state = status;
  }
  const deepSeekURL = 'https://api.deepseek.com';
  function modelURL(value) {
    return value.trim().replace(/\/+$/, '').replace(/\/chat\/completions$/, '');
  }
  function officialDeepSeek(value) {
    return [deepSeekURL, deepSeekURL + '/v1'].includes(modelURL(value));
  }
  function modelProfiles() {
    return state.serviceSettings?.model_profiles || [];
  }
  function matchingModelProfile(provider, url, name) {
    const destination = provider === 'deepseek' && officialDeepSeek(url) ? deepSeekURL : modelURL(url);
    return modelProfiles().find(m => {
      const savedURL = provider === 'deepseek' && officialDeepSeek(m.base_url) ? deepSeekURL : modelURL(m.base_url);
      return m.provider === provider && savedURL === destination && m.name === name;
    });
  }
  function modelKeySaved() {
    const provider = $('service-model-provider').value;
    const url = $('service-model-url').value;
    if (provider === 'deepseek' && officialDeepSeek(url)) {
      return modelProfiles().some(m => m.provider === provider && officialDeepSeek(m.base_url) && m.api_key_configured);
    }
    return matchingModelProfile(provider, url, $('service-model-name').value.trim())?.api_key_configured;
  }
  function fillModelFields(model) {
    const deepseek = model.provider === 'deepseek';
    const official = deepseek && officialDeepSeek(model.base_url);
    const presetName = model.name === 'deepseek-v4-flash' ? 'deepseek-flash' : model.name;
    $('service-model-provider').value = model.provider;
    $('service-model-url').value = official ? deepSeekURL : model.base_url;
    $('service-model-url').readOnly = official;
    $('service-model-name').value = model.name;
    const picker = $('service-deepseek-model');
    picker.querySelector('option[disabled]')?.remove();
    if (official && !Array.from(picker.options).some(option => option.value === presetName)) {
      const legacy = new Option(`已保存：${model.name || '未选择'}`, presetName);
      legacy.disabled = true;
      legacy.hidden = true;
      picker.add(legacy);
    }
    picker.value = presetName;
    picker.parentElement.hidden = !official;
    $('service-model-name').parentElement.hidden = official;
    $('service-model-profile').parentElement.hidden = deepseek;
    $('service-model-enabled').checked = model.enabled;
    $('service-model-effort').value = model.reasoning_effort;
    $('service-model-detection').value = model.detection_mode ?? 'fast';
    $('service-model-token-mode').value = model.max_tokens == null ? 'auto' : 'custom';
    $('service-model-tokens').value = model.max_tokens ?? 32768;
    $('service-model-timeout').value = model.timeout_seconds;
    $('service-model-token-parameter').value = model.token_parameter ?? 'auto';
    $('service-model-json').checked = model.json_mode;
    $('service-model-thinking').checked = model.thinking === 'enabled';
    $('service-model-key').value = '';
    state.clearModelKey = false;
    const list = $('service-model-profile');
    list.replaceChildren(new Option('新增兼容模型', ''));
    modelProfiles().forEach((m, index) => {
      if (m.provider !== 'openai_compatible') return;
      const option = new Option(`${m.name} · ${m.base_url}`, String(index));
      list.add(option);
      option.selected = !deepseek && modelURL(m.base_url) === modelURL(model.base_url) && m.name === model.name;
    });
  }
  function modelDefaults(provider) {
    const deepseek = provider === 'deepseek';
    return {provider, name: deepseek ? 'deepseek-flash' : '', base_url: deepseek ? deepSeekURL : 'https://api.openai.com/v1',
      enabled: true, json_mode: deepseek, reasoning_effort: 'default', detection_mode: 'fast', thinking: 'disabled',
      max_tokens: null, timeout_seconds: 180, token_parameter: 'auto'};
  }
  function matchingKeyDestination(kind) {
    const current = state.serviceSettings?.[kind];
    if (!current || current.provider !== $(`service-${kind}-provider`).value) return false;
    return modelURL(current.base_url) === modelURL($(`service-${kind}-url`).value);
  }
  function renderProviderSettings() {
    const settings = state.serviceSettings;
    const owner = state.home?.member?.role === 'owner';
    const busy = state.settingsBusy || Boolean(state.settingsRequest);
    const editable = owner && settings?.editable;
    $('model-service-fields').disabled = !editable || busy;
    $('search-service-fields').disabled = !editable || busy;
    $('archive-settings-fields').disabled = !editable || busy;
    $('save-service-settings').disabled = !editable || busy;
    $('reload-service-settings').disabled = !owner || busy;
    text($('save-service-settings'), state.settingsBusy ? '处理中…' : '保存模型与搜索设置');
    $('model-thinking-row').hidden = $('service-model-provider').value !== 'deepseek';
    const automaticTokens = $('service-model-token-mode').value === 'auto';
    $('service-model-token-limit-field').hidden = automaticTokens;
    $('service-model-tokens').disabled = automaticTokens;
    $('service-model-tokens').required = !automaticTokens;
    let shared = $('service-model-provider').value === 'deepseek' && $('service-search-provider').value === 'deepseek';
    try { shared = shared && new URL($('service-model-url').value).origin === new URL($('service-search-url').value).origin; }
    catch { shared = false; }
    $('search-share-key-row').hidden = !shared;
    if (!shared) $('service-search-shared-key').checked = false;
    $('search-key-field').hidden = shared && $('service-search-shared-key').checked;
    for (const kind of ['model', 'search']) {
      const cleared = kind === 'model' ? state.clearModelKey : state.clearSearchKey;
      const saved = kind === 'model' ? modelKeySaved() : settings?.search?.api_key_configured && matchingKeyDestination('search');
      text($(`service-${kind}-key-state`), cleared ? '将清除' : saved ? '已保存' : '未配置');
      $(`service-${kind}-key`).placeholder = cleared ? '保存后清除密钥' : saved ? '留空保留已有密钥' : '填写服务商提供的密钥';
      $(`clear-${kind}-key`).disabled = busy || !editable || !saved || cleared;
    }
    if (!owner) providerMessage('service-settings-result', '只有工作区主持人可以修改服务设置。');
    else if (settings && !settings.editable) providerMessage('service-settings-result', '当前运行方式未启用持久化设置，请使用真实交互桌面 App 或命令行启动入口。');
  }
  function fillServiceSettings(settings) {
    state.serviceSettings = settings;
    state.settingsDirty = false; state.clearModelKey = false; state.clearSearchKey = false;
    for (const kind of ['model', 'search']) {
      const value = settings[kind];
      $(`service-${kind}-provider`).value = value.provider;
      $(`service-${kind}-url`).value = value.base_url;
      $(`service-${kind}-enabled`).checked = value.enabled;
      $(`service-${kind}-key`).value = '';
    }
    fillModelFields(settings.model);
    $('service-search-shared-key').checked = settings.search.use_model_key;
    $('keep-original-caf').checked = settings.keep_original_caf === true;
    speech.fill(settings);
    renderProviderSettings();
  }
  async function loadServiceSettings(force = false) {
    if (state.home?.member?.role !== 'owner' || state.settingsBusy) return;
    if (state.settingsRequest) { if (force) state.settingsRefreshPending = true; return; }
    if (!force && state.serviceSettings) return;
    const token = state.token;
    const request = {};
    state.settingsRequest = request;
    providerMessage('service-settings-result', '正在读取服务设置…');
    renderProviderSettings();
    try {
      const settings = await api('/live/v2/settings');
      if (state.token !== token || state.settingsRequest !== request) return;
      fillServiceSettings(settings);
      providerMessage('service-settings-result', settings.warning || '', settings.warning ? 'error' : '');
      providerMessage('model-test-result', ''); providerMessage('search-test-result', '');
    } catch (error) {
      if (state.token === token) providerMessage('service-settings-result', error.message, 'error');
    } finally {
      let reload = false;
      if (state.settingsRequest === request) {
        state.settingsRequest = null;
        reload = Boolean(state.settingsRefreshPending);
        state.settingsRefreshPending = false;
      }
      renderProviderSettings(); speech.render(); renderSpeechRuntime();
      if (reload) void loadServiceSettings(true);
    }
  }
  function serviceSettingsBody() {
    return {revision: state.serviceSettings.revision, model: {
      provider: $('service-model-provider').value, base_url: $('service-model-url').value.trim(),
      name: $('service-model-name').value.trim(), enabled: $('service-model-enabled').checked,
      api_key: $('service-model-key').value.trim() || null, clear_api_key: state.clearModelKey,
      json_mode: $('service-model-json').checked, reasoning_effort: $('service-model-effort').value,
      detection_mode: $('service-model-detection').value,
      thinking: $('service-model-thinking').checked ? 'enabled' : 'disabled',
      max_tokens: $('service-model-token-mode').value === 'auto' ? null : Number($('service-model-tokens').value),
      token_parameter: $('service-model-token-parameter').value,
      timeout_seconds: Number($('service-model-timeout').value),
    }, search: {
      provider: $('service-search-provider').value, base_url: $('service-search-url').value.trim(),
      enabled: $('service-search-enabled').checked, api_key: $('service-search-key').value.trim() || null,
      clear_api_key: state.clearSearchKey, use_model_key: $('service-search-shared-key').checked,
    }};
  }
  function editedServiceSettings() {
    state.settingsDirty = true;
    providerMessage('service-settings-result', '有未保存的修改');
    providerMessage('model-test-result', ''); providerMessage('search-test-result', '');
    renderProviderSettings();
  }
  async function testService(kind) {
    if (!state.serviceSettings || state.settingsBusy || !$('service-settings-form').reportValidity()) return;
    const payload = serviceSettingsBody();
    const token = state.token;
    state.settingsBusy = true;
    providerMessage(`${kind}-test-result`, '正在测试…');
    renderProviderSettings();
    try {
      const result = await api(`/live/v2/settings/test/${kind}`, {method: 'POST', body: payload});
      if (state.token !== token) return;
      providerMessage(`${kind}-test-result`, result.message + (result.ok ? ` ${result.elapsed_ms} ms` : ''), result.ok ? 'success' : 'error');
    } catch (error) {
      if (state.token === token) providerMessage(`${kind}-test-result`, error.message, 'error');
    } finally { state.settingsBusy = false; renderProviderSettings(); }
  }
  function renderCapture() {
    const meeting = state.snapshot?.meeting;
    const file = meeting?.input_kind === 'audio_file';
    const synthetic = meeting?.data_scope === 'synthetic' && !file;
    const ended = !meeting || meeting.state !== 'active';
    const desktop = nativeAvailable();
    const native = state.native;
    const bound = native?.meetingId === state.meetingId && Boolean(state.meetingId);
    const moving = bound && ['starting', 'stopping'].includes(native.captureState);
    const busy = bound && Boolean(native.meetingId);
    const listening = bound && native.captureState === 'listening';
    const serverCapture = meeting?.capture || {};
    const inputMode = audioInputs[native?.audioSource] ? native.audioSource : 'system';
    const input = audioInputs[inputMode];
    const inputError = desktop && native?.lastMeetingId === state.meetingId && native?.captureProblem;
    const paused = desktop && native?.lastMeetingId === state.meetingId && native?.captureState === 'stopped';
    const label = synthetic ? '示例体验' : bound ? {starting:'正在连接音频…', listening:`正在收听${input.label}`, stopping:'正在保存最后的转写…', stopped:'正在完成音频收尾…', error:'收听出现异常'}[native.captureState] || native.status : ended ? '收听已结束' : inputError || desktop && native?.captureState === 'error' ? '收听出现异常' : paused ? '收听已暂停' : desktop ? '尚未收听' : captureStates[serverCapture.status] || '尚未收听';
    text($('capture-status'), label);
    if (desktop) $('capture-level').hidden = true;
    $('capture-source-field').hidden = synthetic || file || ended || !desktop;
    $('capture-source').value = inputMode;
    $('meeting-audio-source').value = inputMode;
    $('capture-source').disabled = Boolean(native?.meetingId) || native?.canSelectSource === false;
    $('capture-inputs').hidden = !desktop || synthetic || file || !bound || !['starting', 'listening'].includes(native.captureState);
    for (const source of ['system', 'microphone']) {
      $(`${source}-input`).hidden = !input.sources.includes(source);
      const level = Number(native?.sourceLevels?.[source]) || 0;
      const received = Number(native?.sourceFrames?.[source]) > 0;
      $(`${source}-level`).value = listening ? Math.min(1, Math.max(0, level) * 6) : 0;
      text($(`${source}-input-state`), !received ? '等待输入' : level > 0.002 ? '有声音' : '安静');
    }
    $('open-microphone-settings').hidden = !inputError || (native.captureProblemCode !== 'microphone_denied' && !inputError.includes('麦克风权限'));
    $('open-system-audio-settings').hidden = !inputError || native.captureProblemCode !== 'system_audio_denied';
    document.querySelector('.capture-reading').dataset.active = String(listening || (!desktop && ['listening', 'running', 'capturing'].includes(serverCapture.status)));
    $('start-listening').hidden = synthetic || file || ended || busy;
    $('stop-listening').hidden = synthetic || ended || !busy;
    const liveProvider = speech.activeProvider('live');
    const qwenStatus = native?.qwenModel?.status || 'unknown';
    const qwenUnsupported = qwenStatus === 'unsupported' || native?.qwenModel?.supportedArchitecture === false;
    const needsApple = liveProvider === 'apple_local' && native?.modelState === 'downloadable';
    const needsQwen = liveProvider === 'qwen_local' && !qwenUnsupported && (qwenStatus === 'not_installed' || qwenStatus === 'error');
    const canStart = desktop && (native?.canStart || (needsApple || needsQwen) && native?.ready && !native?.meetingId);
    $('start-listening').disabled = !canStart || state.pendingButtons.has('start-listening');
    $('stop-listening').disabled = moving || !native?.canStop || state.pendingButtons.has('stop-listening');
    text($('start-listening').querySelector('span'), needsApple ? '安装中文模型' : needsQwen ? '配置高精度模型' : '开始收听');
    text($('stop-listening'), file ? '停止导入' : native?.captureState === 'error' && native?.canStop ? '重试保存' : '暂停收听');
    let guidance = input.help + ' 选择后点击“开始收听”。';
    if (synthetic) guidance = '这是一场示例会议，展示转写、查证与资料保存的完整流程。';
    else if (ended) guidance = '本场会议已结束，可继续回看转写与查证资料。';
    else if (!desktop) guidance = '请在桌面 App 中开始收听；此页面可回看资料或手动补充讨论。';
    else if (inputError) guidance = inputError;
    else if (desktop && native?.captureState === 'error') guidance = native.status || '请检查系统录音权限，然后重新开始收听。';
    else if (moving || bound && native.captureState === 'stopped') guidance = native.status || '音频组件正在收尾，请稍候。';
    else if (listening) guidance = input.help;
    else if (needsApple) guidance = '实时转写需要中文识别模型。点击“安装中文模型”前往设置。';
    else if (needsQwen) guidance = '实时转写已选 Qwen3-ASR 本机高精度。点击“配置高精度模型”前往设置下载或导入。';
    else if (liveProvider === 'qwen_local' && qwenUnsupported) guidance = '当前设备非 Apple Silicon，暂不支持 Qwen3-ASR 本机推理，请在设置中改选其他服务。';
    else if (liveProvider === 'qwen_local' && (qwenStatus === 'downloading' || qwenStatus === 'verifying')) guidance = 'Qwen3-ASR 本机高精度模型正在下载或校验，完成后即可开始收听。';
    else if (liveProvider === 'qwen_local' && qwenStatus === 'unknown') guidance = '正在检查本机高精度模型状态，请稍候…';
    else if (liveProvider === 'apple_local' && native?.modelState === 'downloading') guidance = '中文模型安装完成后，请在语音转写设置中检查，再开始收听。';
    else if (liveProvider === 'apple_local' && native?.modelState === 'unsupported') guidance = '当前系统不支持本机中文识别，可在设置中选择其他服务，或使用文字补充。';
    else if (liveProvider === 'apple_local' && native?.modelState === 'unknown') guidance = '请在语音转写设置中检查中文模型，再开始收听。';
    else if (!canStart && liveProvider !== 'apple_local' && liveProvider !== 'qwen_local') guidance = `${speech.label(liveProvider)}实时转写尚未就绪，可在设置中查看。`;
    else if (serverCapture.status === 'paused' || serverCapture.status === 'stopped') guidance = '收听已暂停，可切换音源后继续。';
    if (desktop && bound && !moving && listening) guidance += ' 切换音源请先暂停。';
    if (!bound && !ended && canStart && !synthetic && !file && !inputError && !needsApple && !needsQwen) {
      guidance += liveProvider === 'apple_local' ? ' 音频由 Apple 在本机处理。'
        : liveProvider === 'qwen_local' ? ' 音频由 Qwen3-ASR 在本机离线处理。'
        : ` 将使用${speech.label(liveProvider)}转写，上传前需获得本场授权。`;
    }
    text($('capture-guidance'), guidance);
    speech.renderMeeting(meeting, bound);
    text($('transcript-live-label'), synthetic ? '示例讨论' : listening ? '实时更新中' : ended ? '会议记录' : '等待收听');
    $('import-progress').hidden = !file;
    if (file) {
      const original = meeting.audio_import;
      const replacement = meeting.audio_retranscription;
      const job = replacement ? {...original, ...replacement} : original;
      const labels = {processing:'正在转写', completed:'转写完成', cancelled:'导入已停止', failed:'导入失败', interrupted:'导入已中断'};
      text($('capture-status'), bound && native.captureState === 'stopping' ? '正在保存转写…' : job ? labels[job.state] || job.state : bound ? '正在准备导入' : '等待导入音频');
      text($('capture-guidance'), job?.error || (ended ? '本场会议已结束，录音与文档可在“会议文件”查看。恢复自动查证可继续分析剩余转写和未完成问题。' : job?.state === 'completed' ? '录音已转写；问题分析与查证可能尚未完成。结束会议会暂停自动任务，会后可恢复。' : job?.state === 'processing' || bound ? `${speech.label(job?.provider || speech.activeProvider('file'))}正在转写选定文件，无需播放。` : '选择音频开始转写；停止后会保留已识别的内容。'));
      if (job?.transcript_state === 'save_failed') text($('capture-guidance'), '转写内容已保留，但自动保存文件失败。可点击“导出完整转写”另存，或检查会议目录的写入权限。');
      text($('import-file-name'), job?.file_name || '尚未绑定音频');
      const failurePosition = Number.isFinite(job?.failed_at_ms) ? ` · ${audioTime(job.failed_at_ms)} 起未完成` : '';
      const recording = (meeting.recordings || []).find(row => row.source === 'file' && ['saved', 'partial'].includes(row.state));
      const resumable = desktop && !replacement && job && ['failed', 'cancelled', 'interrupted'].includes(job.state)
        && ['dashscope', 'deepseek'].includes(job.provider) && Boolean(recording) && !bound && !ended;
      text($('import-progress-label'), job ? `${labels[job.state] || job.state} · ${audioTime(job.processed_ms)} / ${audioTime(job.duration_ms)}${failurePosition}` : bound ? native.status : native?.captureState === 'error' ? native.status : '选择音频后开始');
      $('import-progress-bar').value = job?.duration_ms ? Math.min(100, job.processed_ms / job.duration_ms * 100) : 0;
      $('continue-import').hidden = !resumable;
      $('continue-import').disabled = state.pendingButtons.has('continue-import');
      $('restart-import').hidden = !desktop || job?.state === 'processing' || Boolean(bound) || ended && !job;
      text($('continue-import'), resumable ? `继续导入（从 ${audioTime(job.failed_at_ms || job.processed_ms)}）` : '继续导入');
      text($('restart-import'), original?.original_state === 'saved' ? '重新转写' : job ? '重新导入' : '重新选择音频');
      if (replacement?.state === 'processing') text($('capture-guidance'), '正在本机重新转写。完成前仍可查看原版。');
      else if (replacement?.error) text($('capture-guidance'), replacement.error);
      else if (replacement?.disputed_count) text($('capture-guidance'), '部分原话存在转写分歧，Vera 暂停使用相关结论。');
      $('download-transcript').disabled = !(state.snapshot?.segments || []).some(s => s.type === 'transcript.final') || state.pendingButtons.has('download-transcript');
      text($('transcript-live-label'), state.snapshot?.segment_count > 120 ? '显示最近 120 段 · 完整内容可导出' : job?.state === 'processing' ? '转写逐段更新' : '完整内容可导出');
      $('capture-level').hidden = true;
      document.querySelector('.capture-reading').dataset.active = String(job?.state === 'processing');
    }
    const cap = state.home?.capabilities || {};
    const granted = meeting && (meeting.permissions ? meeting.permissions.model && meeting.permissions.search : (cap.model_meeting_ids || []).includes(meeting.id) && (cap.search_meeting_ids || []).includes(meeting.id));
    const available = cap.model_enabled && cap.search_enabled && granted;
    $('research-warning').hidden = !meeting || synthetic || available;
    $('authorize-research').hidden = !researchAvailable() || !cap.model_enabled || state.home?.member?.role !== 'owner';
    text($('research-warning-text'), cap.model_enabled && cap.search_enabled ? '本场会议尚未授权联网查证。语音转写可继续。' : '联网查证尚未启用。语音转写可继续。');
    const issue = coordinatorIssue(meeting);
    const researchState = meeting?.coordinator_state;
    const postMeetingWork = state.snapshot?.automation_progress?.pending || researchState === 'running' || state.snapshot?.questions?.some(q => activeStates.has(q.state));
    $('questions-guidance').hidden = ended && researchAvailable() && !issue && Boolean(meeting?.research_paused);
    text($('questions-guidance'), ended ? !researchAvailable() ? '会议内容已清理，无法继续查证。' : issue ? '会后问题识别受阻，原因见上方提示。已有问题仍可单独查证。' : postMeetingWork ? '正在处理会后任务：继续分析剩余转写，并查证未完成的问题。' : '本场转写已分析完毕。可查看已有资料，或打开具体问题重试。' : meeting?.research_paused ? '自动查证已暂停。打开等待中的问题可立即查证，也可以手动添加或重试。' : ['scheduled', 'running'].includes(meeting?.coordinator_retry?.state) ? '正在恢复问题识别，将从未处理的发言继续。已有问题可照常查证。' : issue ? '自动问题识别受阻，原因见上方提示。已有问题仍可手动查证。' : synthetic ? '打开问题查看参考回答、来源与 Markdown。示例内容仅用于体验。' : !available ? '联网查证尚未就绪。你可以先添加问题，配置服务后再查证。' : researchState === 'running' ? '正在分析讨论，识别待查证的问题…' : researchState === 'pending' ? '等待分析新发言，识别后会显示在这里。' : '“调研一下”“找些来源”等明确请求会自动识别，也可以手动添加。');
    const folderDisabled = !meetingFolderId();
    $('open-meeting-folder').disabled = folderDisabled;
    $('open-files-folder').disabled = folderDisabled;
    renderRecent();
  }
  async function selectMeeting(id, questionId = '', tab = 'answer', updateHistory = true, afterSwitch = null) {
    if (state.native?.meetingId && state.native.meetingId !== id) {
      state.switchTarget = {id, questionId, tab, afterSwitch};
      text($('switch-error'), '');
      $('switch-dialog').showModal();
      return false;
    }
    if (id === state.meetingId && state.snapshot) {
      if (questionId) { state.selectedQuestionId = questionId; state.detailTab = tab; state.detailSignature = ''; renderDetail(); }
      setMeetingTab(questionId ? 'results' : 'transcript', false);
      setRoute('meeting', updateHistory);
      if (questionId) revealAnswer();
      if (afterSwitch) await afterSwitch();
      return true;
    }
    memory.closeAsk();
    state.request?.controller.abort();
    for (const id of ['meeting-info-dialog', 'activity-dialog']) { if ($(id).open) $(id).close(); }
    if (state.fastRefreshTimer) { clearTimeout(state.fastRefreshTimer); state.fastRefreshTimer = null; }
    state.refreshQueued = false;
    state.request = null;
    state.meetingId = id;
    state.selection += 1;
    state.queueFilter = 'all';
    meetingSearch.full = null;
    meetingSearch.preview = null;
    $('follow-transcript').checked = true;
    $('work-grid').dataset.leftPane = 'transcript';
    state.transcriptHistory = state.returnNote = null;
    state.snapshot = null;
    state.snapshotEtag = '';
    state.lastSnapshotPollAt = 0;
    state.selectedQuestionId = questionId;
    state.detailTab = tab;
    $('meeting-file-preview').hidden = true;
    text($('archive-error'), '');
    $('meeting-select').value = id;
    $('transcript-input').value = '';
    resetSignatures();
    renderSnapshot();
    setMeetingTab(questionId ? 'results' : 'transcript', false);
    setRoute('meeting', updateHistory);
    state.recentIds = [id, ...state.recentIds.filter(item => item !== id)].slice(0, 4);
    const selection = state.selection;
    if (id) await refresh();
    if (selection !== state.selection || state.route !== 'meeting') return false;
    if (questionId) revealAnswer();
    if (nativeAvailable()) nativePost('requestState');
    if (afterSwitch) await afterSwitch();
    return true;
  }
  function isMeetingBusy() {
    const meeting = state.snapshot?.meeting;
    if (!meeting) return true;
    if (meeting.state !== 'ended') return true;
    if (['pending', 'running', 'retry_wait'].includes(meeting.coordinator_state)) return true;
    if (['pending', 'running'].includes(meeting.summary?.state)) return true;
    if (meeting.audio_import?.state === 'processing' || meeting.audio_retranscription?.state === 'processing') return true;
    if ((meeting.recordings || []).some(r => ['pending', 'converting', 'cleanup'].includes(r.archive_state))) return true;
    if (['pending', 'merging'].includes(meeting.merged_audio?.state)) return true;
    if ((state.snapshot.questions || []).some(q => ['running', 'queued', 'backlog', 'waiting_dependency'].includes(q.state))) return true;
    if ((state.snapshot.documents || []).some(d => d.state === 'pending')) return true;
    if ((state.snapshot.detection_tasks || []).some(t => ['pending', 'running'].includes(t.state))) return true;
    if (state.native?.meetingId && state.native.meetingId === state.meetingId) return true;
    if (typeof meeting.ended_at === 'number' && Date.now() / 1000 - meeting.ended_at < 20) return true;
    return false;
  }
  function isRealtimeHotPipeline() {
    const meeting = state.snapshot?.meeting;
    if (!meeting || meeting.state === 'ended') return false;
    if (['pending', 'running'].includes(meeting.coordinator_state)) return true;
    if ((state.snapshot?.segments || []).some(s => s.asr_state === 'pending_refinement')) return true;
    if ((state.snapshot?.questions || []).some(q => ['queued', 'running'].includes(q.state))) return true;
    if ((state.snapshot?.documents || []).some(d => d.state === 'pending')) return true;
    return false;
  }
  function scheduleFastRefresh(delayMs = 55) {
    if (document.hidden || !state.token || !state.meetingId) return;
    if (state.request) { state.refreshQueued = true; return; }
    if (state.fastRefreshTimer) return;
    state.fastRefreshTimer = setTimeout(() => {
      state.fastRefreshTimer = null;
      void refresh();
    }, delayMs);
  }
  async function refresh() {
    if (!state.token || !state.meetingId || state.request) return;
    const request = {meetingId: state.meetingId, selection: state.selection, controller: new AbortController()};
    state.request = request;
    state.lastSnapshotPollAt = Date.now();
    try {
      const snapshot = await api(`/live/v2/meetings/${encodeURIComponent(request.meetingId)}/snapshot`, {
        signal: request.controller.signal,
        etag: state.snapshotEtag,
        onEtag: value => { state.snapshotEtag = value; },
      });
      if (state.request !== request || request.selection !== state.selection || request.meetingId !== state.meetingId) return;
      if (snapshot?.__notModified) {
        setSync('已连接');
        text($('last-sync'), `同步于 ${time(Date.now())}`);
        return;
      }
      state.snapshot = snapshot;
      state.snapshotReceivedAt = Date.now();
      state.serverOffset = typeof snapshot.server_time === 'number' ? Date.now() - snapshot.server_time * 1000 : 0;
      if (snapshot.capabilities) {
        state.home.capabilities = snapshot.capabilities;
        renderCapabilities();
      }
      renderSnapshot();
      setSync('已连接');
      text($('last-sync'), `同步于 ${time(Date.now())}`);
    } catch (error) {
      if (error.name !== 'AbortError' && request.selection === state.selection && state.token) {
        setSync('同步中断，正在重试', true);
        text($('last-sync'), `未能更新：${error.message}`);
      }
    } finally {
      if (state.request === request) {
        state.request = null;
        if (state.refreshQueued) {
          state.refreshQueued = false;
          scheduleFastRefresh(35);
        }
      }
    }
  }
  function renderMeetingClock() {
    const meeting = state.snapshot?.meeting;
    const info = meetingDurationInfo(meeting);
    const durationNode = $('meeting-duration');
    durationNode.hidden = !info;
    durationNode.dataset.live = String(Boolean(info?.live));
    text(durationNode, info ? info.label : '');
    if (!meeting || !info) {
      durationNode.title = '';
    } else if (meeting.input_kind === 'audio_file') {
      durationNode.title = [meeting.created_at ? `创建于 ${time(meeting.created_at, true)}` : '', info.exactLabel].filter(Boolean).join(' · ');
    } else {
      durationNode.title = [meeting.created_at ? `开始于 ${time(meeting.created_at, true)}` : '', meeting.ended_at ? `结束于 ${time(meeting.ended_at, true)}` : ''].filter(Boolean).join(' · ');
    }
    text($('meeting-time-info'), !meeting ? '' : [
      meeting.created_at ? `${meeting.input_kind === 'audio_file' ? '创建于' : '开始于'} ${time(meeting.created_at, true)}` : '',
      meeting.ended_at ? `结束于 ${time(meeting.ended_at, true)}` : '',
      info?.exactLabel || '',
    ].filter(Boolean).join(' · '));
    if (state.route === 'meetings' && state.home?.meetings) {
      if (!$('library-current').hidden) {
        const active = state.home.meetings.find(m => m.id === $('library-resume').dataset.meetingId);
        if (active) text($('library-current-meta'), libraryCurrentMetaText(active));
      }
      for (const node of $('library-list').querySelectorAll('[data-live-duration-id]')) {
        const m = state.home.meetings.find(item => item.id === node.dataset.liveDurationId);
        if (m) {
          const mInfo = meetingDurationInfo(m);
          text(node, mInfo ? mInfo.label : '');
        }
      }
    }
  }
  function renderSnapshot() {
    const snapshot = state.snapshot;
    const meeting = snapshot?.meeting;
    text($('session-title'), meeting?.title || '真实交互');
    const selected = Boolean(state.meetingId);
    const live = Boolean(meeting) && !meetingEnded();
    const research = researchAvailable();
    const afterMeeting = meeting?.state === 'ended';
    text($('meeting-state'), meeting ? meetingStates[meeting.state] || meeting.state || '状态未知' : selected ? '正在读取会议' : '尚未选择');
    if (meeting?.state === 'active' && meeting.research_paused) text($('meeting-state'), '会议进行中');
    $('meeting-state').dataset.state = meeting?.state || 'paused';
    const capture = meeting?.capture || {};
    const level = typeof capture.level === 'number' && Number.isFinite(capture.level) ? Math.min(1, Math.max(0, capture.level)) : null;
    $('capture-level').hidden = level === null;
    $('capture-level').value = level || 0;
    $('capture-level').setAttribute('aria-valuetext', level === null ? '未提供电平' : `实际电平 ${Math.round(level * 100)}%`);
    text($('capture-detail'), [capture.updated_at ? `更新于 ${time(capture.updated_at)}` : '', capture.code || ''].filter(Boolean).join(' · '));
    const segments = snapshot?.segments || [];
    text($('transcript-count'), snapshot?.segment_count ?? segments.filter(item => !retracted(item)).length);
    text($('meeting-date'), meeting ? `创建于 ${calendarDate(meeting.created_at)}` : '');
    if (state.route === 'meeting') text($('breadcrumb'), meeting?.title || '正在读取会议');
    text($('directory'), snapshot?.output_directory || (selected ? '正在读取目录' : '选择会议后显示'));
    $('directory').title = snapshot?.output_directory || '';
    const synthetic = meeting?.data_scope === 'synthetic' && meeting?.input_kind !== 'audio_file';
    $('scope-notice').hidden = !synthetic;
    text($('scope-notice'), synthetic ? '示例会议' : '');
    $('demo-controls').hidden = !synthetic || Boolean(segments.length || snapshot?.questions?.length);
    $('run-demo').disabled = !live || Boolean(segments.length || snapshot?.questions?.length) || state.pendingButtons.has('run-demo');
    for (const id of ['transcript-input', 'transcript-submit', 'end-meeting']) $(id).disabled = !live || state.pendingButtons.has(id);
    const askAllowed = state.home?.member?.role === 'owner';
    $('transcript-input').placeholder = askAllowed ? '补充讨论…' : '补充讨论，或提出查证问题…';
    for (const id of ['compose-question', 'new-question']) {
      const button = $(id);
      button.disabled = !(askAllowed ? research : live) || state.pendingButtons.has(id);
      button.setAttribute('aria-controls', askAllowed ? 'vera-view' : 'question-dialog');
      if (askAllowed) button.removeAttribute('aria-haspopup');
      else button.setAttribute('aria-haspopup', 'dialog');
      text(button, askAllowed ? '问 Vera' : id === 'compose-question' ? '作为查证问题' : '添加问题');
    }
    memory.syncAccess();
    $('research-control').disabled = !research || state.pendingButtons.has('research-control');
    if ((!research || !live && !state.dialogQuestion) && $('question-dialog').open) $('question-dialog').close();
    if (!research && $('search-query-dialog').open) $('search-query-dialog').close();
    text($('research-control-label'), meeting?.research_paused ? '恢复自动查证' : '暂停自动查证');
    $('research-control-icon').setAttribute('href', meeting?.research_paused ? '#i-play' : '#i-pause');
    const paused = Boolean(meeting?.research_paused);
    const questions = snapshot?.questions || [];
    const unfinished = questions.filter(q => activeStates.has(q.state)).length;
    const progress = snapshot?.automation_progress;
    const pendingSegments = Math.max(0, progress?.pending || 0);
    const deferredDetection = Math.max(0, progress?.recovering || 0);
    const detectionReview = Math.max(0, progress?.needs_review || 0);
    const dismissedDetection = Math.max(0, progress?.dismissed || 0);
    const issue = coordinatorIssue(meeting);
    const recovering = ['scheduled', 'running'].includes(meeting?.coordinator_retry?.state) || meeting?.detection_service_retry?.state === 'scheduled';
    const postMeetingStatus = issue && !recovering ? '会后问题识别待重试' : pendingSegments || meeting?.coordinator_state === 'running' ? paused ? '会后问题识别已暂停' : recovering ? '正在恢复会后问题识别' : meeting?.coordinator_state === 'running' ? '会后问题识别进行中' : '会后问题识别等待执行' : questions.some(q => q.state === 'running') ? '会后查证进行中' : unfinished ? paused ? '未完成查证已暂停' : '会后查证等待执行' : questions.some(q => ['failed', 'outcome_unknown'].includes(q.state)) ? '查证问题可重试' : questions.length ? '查证已完成' : '暂无查证问题';
    text($('automation-status'), !meeting ? '正在读取查证状态' : afterMeeting ? postMeetingStatus : !live ? meetingStates[meeting.state] || '会议不可用' : paused ? '自动查证已暂停' : recovering ? '正在恢复问题识别' : meeting.coordinator_error || ['failed', 'outcome_unknown'].includes(meeting.coordinator_state) ? '问题识别待重试' : '自动查证运行中');
    $('automation-status').dataset.state = !research ? 'ended' : paused ? 'paused' : issue && !recovering ? 'failed' : 'active';
    if (research && !paused && !issue && (deferredDetection || detectionReview)) {
      text($('automation-status'), `${afterMeeting ? '会后识别' : '新发言识别'}${pendingSegments || meeting.coordinator_state === 'running' ? '进行中' : '正常'} · ${deferredDetection ? `${deferredDetection} 项补充识别中` : ''}${deferredDetection && detectionReview ? ' · ' : ''}${detectionReview ? `${detectionReview} 项待处理` : ''}`);
    }
    if (dismissedDetection) text($('automation-status'), `${$('automation-status').textContent} · ${dismissedDetection} 项识别已忽略`);
    $('automation-hint').hidden = !research || !paused && !(afterMeeting && pendingSegments);
    text($('automation-hint'), afterMeeting ? `${pendingSegments ? `还有 ${pendingSegments} 段转写待分析。` : ''}${paused ? '恢复自动查证后继续识别剩余转写和未完成问题；也可单独重试已有问题。' : issue && !recovering ? '问题识别暂未完成，请查看错误提示并重试；已完成资料会保留。' : '将从剩余转写继续分析，已完成的资料会保留。'}` : '已开始的任务会完成；仍可手动添加、立即查证或重试。');
    text($('meeting-info-guidance'), afterMeeting ? '会议已停止收听并整理文件。恢复自动查证后，从未分析的转写继续识别问题，并处理未完成查证；已完成资料会保留。' : '暂停只影响自动任务。已开始的查证会继续，手动添加和重试仍可用；恢复后从未处理的转写继续。');
    text($('automation-progress-label'), '问题识别进度');
    text($('automation-progress'), progress ? `已分析 ${progress.processed} 段 · 待分析 ${progress.pending} 段${afterMeeting ? ` · ${unfinished} 个问题尚待完成` : progress.held_questions ? ` · ${progress.held_questions} 个问题等待恢复` : ''}` : '正在读取');
    if (progress && (deferredDetection || detectionReview)) text($('automation-progress'), `${$('automation-progress').textContent} · ${deferredDetection} 项补充识别中 · ${detectionReview} 项待处理`);
    if (progress && dismissedDetection) text($('automation-progress'), `${$('automation-progress').textContent} · ${dismissedDetection} 项已忽略`);
    renderDetectionRecovery(snapshot?.detection_tasks || [], paused);
    for (const id of ['show-meeting-info', 'show-activity']) $(id).disabled = !meeting;
    $('coordinator-warning').hidden = !research || !issue;
    text($('coordinator-warning-text'), issue ? `${issue}${paused && !recovering ? ' 恢复自动查证后，可单独重试问题识别。' : ''}` : '');
    $('retry-coordinator').hidden = !research;
    text($('retry-coordinator'), recovering ? '立即重试' : '重试问题识别');
    $('retry-coordinator').disabled = !research || paused || meeting?.coordinator_state === 'running' || state.pendingButtons.has('retry-coordinator');
    renderCapabilities();
    renderCapture();
    renderTranscripts(segments);
    renderQuestions(snapshot?.questions || []);
    renderDetail();
    renderActivity(snapshot?.activity || []);
    renderMeetingFiles();
    renderMeetingClock();
  }
  let filePreviewRequest = 0;
  function renderDetectionRecovery(tasks, paused) {
    const mid = state.meetingId;
    $('detection-recovery').hidden = !tasks.length;
    text($('detection-recovery-summary'), `部分发言识别未完成（${tasks.length} 项）${paused ? '，可忽略此项或恢复自动查证后重试' : '，可重新识别或忽略，后续发言继续处理'}`);
    const container = $('detection-recovery-items');
    const signature = JSON.stringify([mid, tasks, paused, [...state.pendingButtons]]);
    if (container.dataset.signature === signature) return;
    container.dataset.signature = signature;
    container.replaceChildren();
    const reasons = {quote_id_not_found: '所选原话编号无效', quote_not_in_new_segment: '问题依据未匹配原话',
      source_not_in_new_segment: '引用发言的编号或版本无效', context_stale: '识别结果与当前问题不一致',
      question_not_found: '识别结果未能关联到本场已有问题', question_version_stale: '问题已有新版本，原识别结果尚未应用',
      question_state_stale: '问题操作状态已变化，原识别结果尚未应用',
      question_unavailable: '相关问题当前状态不允许自动补充', source_revision_stale: '引用发言已更正或撤回',
      reference_not_found: '识别结果引用的发言或问题不存在',
      missing_proposal: '模型未能完成本条问题的修正', correction_count_mismatch: '修正结果没有保留本条问题',
      scan_incomplete: '此范围仍需补充识别', invalid_json: '模型未返回完整内容', interrupted: '上次识别被中断',
      local_save_failed: '识别结果未能保存到本机，请检查磁盘后重试此项',
      overlapping_proposal: '与已有问题共用原话，需核对是否重复', correction_changed_intent: '修正结果改变了原问题',
      read_timeout: '模型响应超时', http_error: '模型服务暂不可用', request_failed: '模型请求未完成'};
    for (const task of tasks) {
      const row = element('div', 'detection-recovery-item');
      const stamp = audioTime(task.audio_start_ms || 0);
      const label = task.state === 'needs_review' ? '待处理' : task.state === 'running' ? '补充识别中' : paused ? '已暂停' : '等待补充识别';
      const scan = task.kind === 'scan';
      const description = element('div', 'detection-recovery-description');
      description.append(element('p', '', `${stamp} · ${label} · ${reasons[task.issues?.[0]?.code] || '返回内容未通过校验'}`));
      if (scan) {
        description.append(element('p', 'muted', `待处理范围：${task.source_refs.length} 段发言；忽略将停止整个范围的补充识别。`));
        for (const title of task.proposal_titles || []) description.append(element('p', 'muted', `已知待处理问题：${title}`));
        const sharedTitles = task.batch_proposal_titles || [];
        for (const title of sharedTitles) description.append(element('p', 'muted', `同批待处理（可能涉及其他发言）：${title}`));
        if (sharedTitles.length) description.append(element('p', 'muted', '忽略本范围不一定会关闭这些同批问题。'));
      } else if (task.proposal_title) description.append(element('p', 'muted', `待处理的问题：${task.proposal_title}`));
      row.append(description);
      const locate = element('button', 'text-button', '查看相关发言');
      locate.type = 'button';
      locate.id = `locate-${task.id}`;
      locate.addEventListener('click', () => perform(locate, () => locateDetectionTask(task, mid)));
      row.append(locate);
      if (task.question_id) {
        const related = element('button', 'text-button', '查看相关问题');
        related.type = 'button';
        related.title = task.question_title || task.proposal_title || '';
        related.addEventListener('click', () => { if (mid === state.meetingId) openQuestionDetail(task.question_id); });
        row.append(related);
      }
      if (task.state === 'needs_review') {
        const retry = element('button', 'text-button', '重新识别这段发言');
        retry.id = `retry-${task.id}`;
        retry.type = 'button'; retry.disabled = paused || state.pendingButtons.has(retry.id);
        retry.addEventListener('click', () => perform(retry, async () => {
          await api(`/live/v2/meetings/${encodeURIComponent(mid)}/detection-tasks/${encodeURIComponent(task.id)}/retry`, {method: 'POST', body: {}});
          if (mid === state.meetingId) await refreshNow();
        }));
        row.append(retry);
        const dismiss = element('button', 'text-button', scan ? '忽略这段补充识别' : '忽略此项');
        dismiss.id = `dismiss-${task.id}`;
        dismiss.type = 'button';
        dismiss.disabled = state.pendingButtons.has(dismiss.id);
        dismiss.title = scan ? '停止处理这个范围内的全部补充识别，保留发言和已有问题，并记录为已忽略。' : '停止处理这条识别，保留发言和已有问题，并记录为已忽略。';
        dismiss.addEventListener('click', () => perform(dismiss, async () => {
          await api(`/live/v2/meetings/${encodeURIComponent(mid)}/detection-tasks/${encodeURIComponent(task.id)}/dismiss`, {method: 'POST', body: {}});
          if (mid === state.meetingId) {
            await refreshNow();
            if (mid === state.meetingId) notice(scan ? '已忽略这段发言的全部补充识别，原发言和已有问题已保留。' : '已忽略这条识别，原发言和已有问题已保留。');
          }
        }));
        row.append(dismiss);
        if (paused) {
          const hint = element('span', 'detection-retry-hint', '本场自动查证已暂停，恢复后可重新识别。');
          hint.id = `retry-hint-${task.id}`;
          retry.setAttribute('aria-describedby', hint.id);
          const resume = element('button', 'text-button', '查看整场恢复操作');
          resume.type = 'button';
          resume.addEventListener('click', () => {
            $('research-control').focus({preventScroll: true});
            $('research-control').scrollIntoView({block: 'center'});
          });
          row.append(hint, resume);
        }
      }
      container.append(row);
    }
  }
  async function locateDetectionTask(task, mid) {
    const ref = task.source_refs?.[0];
    if (!ref) return;
    const current = () => state.route === 'meeting' && state.meetingId === mid;
    const find = () => [...$('transcript-list').querySelectorAll('[data-segment-id]')].find(row => row.dataset.segmentId === ref.segment_id);
    for (let i = 0; i < 10 && current() && !find() && transcriptPage()?.has_more; i++) {
      const before = transcriptPage().next_before;
      await earlierTranscripts(false);
      if (before === transcriptPage()?.next_before) break;
    }
    if (!current()) return;
    const segment = visibleTranscripts(state.snapshot.segments).find(s => s.segment_id === ref.segment_id);
    const row = find();
    if (!row || segment?.revision !== ref.revision) {
      notice(transcriptPage()?.has_more ? '当前已加载的发言中没有这条依据，可再次定位以继续向前查找。' : '对应发言已更正或撤回，请查看最新转写。');
      return;
    }
    if (wideMeeting() && $('work-grid').dataset.layoutMode === 'triple') { $('work-grid').dataset.leftPane = 'transcript'; $('meeting-files-panel').hidden = true; }
    else setMeetingTab('transcript');
    $('follow-transcript').checked = false;
    row.tabIndex = -1; row.focus({preventScroll:true}); row.scrollIntoView({block:'nearest'});
  }
  async function previewMeetingFile(mid, kind, scroll = false) {
    const n = ++filePreviewRequest;
    const current = () => n === filePreviewRequest && state.meetingId === mid && state.route === 'meeting' && ['files','summary'].includes($('work-grid').dataset.leftPane);
    text($('archive-error'), '');
    try {
      const value = await api(`/live/v2/meetings/${encodeURIComponent(mid)}/files/${kind}`);
      if (!current()) return;
      text($('meeting-file-title'), kind === 'summary' ? '会议纪要' : '全量转录');
      renderMeetingMarkdown(value.content, kind);
      $('meeting-file-preview').dataset.fileKind = kind;
      $('summary-revision-open').hidden = kind !== 'summary' || state.home?.member?.role !== 'owner'
        || state.snapshot?.meeting?.state !== 'ended';
      $('summary-memory-feedback').hidden = kind !== 'summary' || state.home?.member?.role !== 'owner'
        || !state.snapshot?.meeting?.summary?.result;
      $('meeting-file-preview').hidden = false;
      if (scroll) $('meeting-file-preview').scrollIntoView({block:'nearest'});
    } catch (error) { if (current()) text($('archive-error'), error.message); }
  }
  function renderMeetingFiles() {
    const meeting = state.snapshot?.meeting;
    if (!meeting) return;
    const list = $('meeting-files-list');
    const signature = JSON.stringify([meeting.id, meeting.state, meeting.recordings, meeting.merged_audio, meeting.base_files, meeting.summary]);
    if (list.dataset.signature === signature) return;
    list.dataset.signature = signature;
    const ended = meeting.state === 'ended';
    const files = meeting.base_files || {};
    const recordings = meeting.recordings || [];
    const merged = meeting.merged_audio || null;
    const playableLiveCount = recordings.filter(r => ['system', 'microphone'].includes(r.source) && ['saved', 'partial'].includes(r.state)).length;
    const saved = recordings.filter(r => ['saved', 'partial'].includes(r.state));
    const recording = recordings.some(r => ['recording', 'copying'].includes(r.state));
    const unavailable = recordings.some(r => r.state === 'unavailable');
    const missing = recordings.some(r => ['missing', 'failed', 'partial', 'copy_failed'].includes(r.state));
    const archiving = recordings.some(r => ['pending', 'converting', 'cleanup'].includes(r.archive_state)) || ['pending', 'merging'].includes(merged?.state);
    const archiveFailed = recordings.some(r => ['failed', 'cleanup_failed'].includes(r.archive_state)) || merged?.state === 'failed';
    const summaryRunning = ['pending', 'running'].includes(meeting.summary?.state);
    const overviewNeedsReview = meeting.summary?.overview_needs_review;
    const complete = saved.length > 0 && recordings.every(r => r.state === 'saved' && (!r.archive_state || r.archive_state === 'saved')) && (!merged || merged.state === 'saved') && files.transcript?.state === 'saved' && files.summary?.state === 'saved' && meeting.summary?.state === 'completed' && !overviewNeedsReview;
    text($('archive-status'), unavailable ? '保存位置不可用' : ended ? complete ? '已归档' : missing ? '录音不完整' : archiveFailed ? '录音归档失败' : !saved.length ? '录音未保存' : archiving || summaryRunning ? '正在归档' : '资料已保存 · 请核对下方状态' : '会后自动归档');
    text($('archive-guidance'), unavailable ? '原保存目录不可用，录音是否完整尚未核实；请连接原磁盘后重开应用。' : ended ? !saved.length ? '本场没有录音文件；此前未录下的音频无法从文字恢复。已保存文件可在下方查看。' : '录音和已保存的文档位于本场会议文件夹，状态见下方。' : '收听时同步保存原始音频；结束会议后自动保存完整转录并整理纪要。');
    const names = {pending:'等待生成 AI 总结', running:'正在整理 AI 总结', completed:'AI 总结已保存，请核对', failed:'AI 总结失败 · 可重试', outcome_unknown:'AI 请求被中断 · 可重试', permission_revoked:'本场模型授权已关闭 · 重新授权后可重试', local_only:'本场未启用 AI 总结'};
    if (!ended && meeting.permissions?.model) names.local_only = '会议结束后整理纪要';
    const row = (title, status) => {
      const node = element('div', 'meeting-file-row');
      const copy = element('div'); copy.append(element('h3', '', title), element('p', '', status));
      const actions = element('div', 'meeting-file-actions'); node.append(copy, actions); return {node, copy, actions};
    };
    const audioSummary = unavailable ? '保存位置不可用 · 录音完整性待核实'
      : recording ? '正在保存到本机'
      : merged?.state === 'saved' ? `已合成完整音频 · 含 ${saved.length} 条分轨`
      : saved.length ? `${saved.length} 份录音${saved.some(r => r.state === 'partial') ? ' · 部分录音被中断' : ' · 已保存'}`
      : ended ? '本场没有已保存的录音'
      : '开始收听或导入音频后保存';
    const audio = row('会议录音', audioSummary);
    if (merged) {
      const mergedBox = element('div', 'meeting-merged-audio');
      if (merged.state === 'saved') {
        mergedBox.dataset.state = 'saved';
        const mergedButton = element('button', 'primary', `完整会议音频 · M4A${Number.isFinite(merged.duration_ms) && merged.duration_ms > 0 ? ` · ${audioTime(merged.duration_ms)}` : ''} · 打开播放`);
        mergedButton.disabled = !nativeAvailable();
        mergedButton.addEventListener('click', () => nativePost('openMeetingAudio', meeting.id, 'merged'));
        mergedBox.append(mergedButton);
        if (merged.alignment_warning) {
          mergedBox.append(element('span', 'meeting-merged-note', '历史分轨时长存在差异，合并音频局部可能不同步'));
        }
      } else if (['pending', 'merging'].includes(merged.state)) {
        mergedBox.dataset.state = 'merging';
        mergedBox.append(element('span', 'meeting-merged-status', '完整会议音频 · 正在合成…'));
      } else if (merged.state === 'failed') {
        mergedBox.dataset.state = 'failed';
        mergedBox.append(element('span', 'meeting-merged-status', `完整会议音频 · 合成失败${merged.error ? `（${readable(merged.error)}）` : ''}`));
      }
      audio.copy.append(mergedBox);
    }
    if (recordings.length) {
      const clips = element('ul', 'meeting-recordings');
      recordings.forEach((r, index) => {
        const item = element('li'); const format = (r.path || '').split('.').pop().toUpperCase();
        item.dataset.recordingState = r.state;
        const label = `${({system:'电脑声音',microphone:'麦克风',file:'导入原音频'})[r.source] || '录音'}${recordings.length > 1 ? ` ${index + 1}` : ''}`;
        if (!['saved', 'partial'].includes(r.state)) {
          const reason = r.state === 'missing' ? r.frames_received === 0 ? '未收到音频数据，未生成录音文件' : '未生成录音文件或文件已缺失' : ({recording:'正在录音', copying:'正在保存导入音频', failed:'录音保存失败', copy_failed:'导入音频保存失败', unavailable:'保存位置不可用'})[r.state] || '录音尚未保存';
          item.append(element('strong', '', label), element('span', '', ` · ${reason}`));
          if (r.storage_error) item.append(element('span', '', ` · ${readable(r.storage_error)}`));
          if (r.error) item.append(element('span', '', ` · ${readable(r.error)}`));
          clips.append(item); return;
        }
        const button = element('button', '', `${label} · ${format}${Number.isFinite(r.duration_ms) && r.duration_ms > 0 ? ` · ${audioTime(r.duration_ms)}` : ''} · 打开播放`);
        button.disabled = !nativeAvailable(); button.addEventListener('click', () => nativePost('openMeetingAudio', meeting.id, r.id));
        item.append(button);
        if (r.state === 'partial') item.append(element('span', '', ' · 录音中断，已保留可用部分'));
        if (r.archive_error) item.append(element('span', '', `${r.archive_error} · ${r.archive_state === 'cleanup_failed' ? 'M4A 已保存，原件清理未完成' : '保留 CAF'}`));
        else if (ended && r.state === 'saved' && ['pending','converting','cleanup'].includes(r.archive_state)) item.append(element('span', '', ' 正在归档 M4A'));
        else if (r.raw_path && r.keep_original_caf) item.append(element('span', '', ' 原始 CAF 已保留'));
        clips.append(item);
      });
      audio.copy.append(clips);
      if (ended && archiveFailed && state.home?.member?.role === 'owner') {
        const retry = element('button', '', '重试录音归档');
        retry.addEventListener('click', async () => {
          retry.disabled = true;
          try { await api(`/live/v2/meetings/${encodeURIComponent(meeting.id)}/files/retry`, {method:'POST',body:{}}); await refreshNow(); }
          catch (error) { text($('archive-error'), error.message); retry.disabled = false; }
        });
        audio.actions.append(retry);
      } else if (ended && !merged && playableLiveCount >= 2 && meeting.input_kind !== 'audio_file' && state.home?.member?.role === 'owner') {
        const mergeBtn = element('button', '', '合成完整音频');
        mergeBtn.addEventListener('click', async () => {
          mergeBtn.disabled = true;
          try { await api(`/live/v2/meetings/${encodeURIComponent(meeting.id)}/files/merge-audio`, {method:'POST',body:{}}); await refreshNow(); }
          catch (error) { text($('archive-error'), error.message); mergeBtn.disabled = false; }
        });
        audio.actions.append(mergeBtn);
      }
    }
    const transcript = row('全量转录 · Markdown', files.transcript?.state === 'saved' ? '完整保存，包含全部最终转写片段' : files.transcript?.state === 'save_failed' ? '保存失败 · 可先导出转写，检查目录写入权限' : ended ? '旧版会议尚未归档，可导出转写' : '结束会议后自动保存');
    const exportTranscript = element('button', '', '导出转录');
    exportTranscript.addEventListener('click', async () => {
      try { const value = await api(`/live/v2/meetings/${encodeURIComponent(meeting.id)}/transcript`); downloadMarkdown(value.content, value.filename); }
      catch (error) { text($('archive-error'), error.message); }
    });
    transcript.actions.append(exportTranscript);
    const summaryState = meeting.summary?.state;
    const summaryFailureHint = summaryFailureReason(meeting.summary?.error_details);
    let summaryStatus = names[summaryState] || (ended ? '旧版会议尚未生成纪要' : '结束会议后整理讨论要点、明确决定与后续行动');
    if (files.summary?.state === 'save_failed') {
      summaryStatus = '纪要文件保存失败 · 请检查目录写入权限';
    } else if (summaryRunning && meeting.summary?.result) {
      summaryStatus = meeting.summary.regenerate ? '正在重新整理 · 上一版纪要仍可查看'
        : '正在补写概述 · 纪要正文已保存';
    } else if (summaryState === 'completed' && meeting.summary?.error) {
      summaryStatus = summaryFailureHint ? `本次整理未完成 · ${summaryFailureHint} · 已保留上一版纪要`
        : '本次整理未完成 · 已保留上一版纪要';
    } else if (overviewNeedsReview) {
      summaryStatus = '纪要正文已保存 · 概述待完善';
    } else if (summaryState === 'failed' && summaryFailureHint) {
      summaryStatus = `AI 总结失败 · ${summaryFailureHint} · 可重试`;
    } else if (summaryState === 'outcome_unknown' && summaryFailureHint) {
      summaryStatus = `AI 请求被中断 · ${summaryFailureHint} · 可重试`;
    }
    const summary = row('会议纪要', summaryStatus);
    for (const [kind, target] of [['transcript', transcript], ['summary', summary]]) {
      if (!files[kind]) continue;
      const preview = element('button', '', '查看' + (kind === 'summary' ? '纪要' : '转录'));
      preview.addEventListener('click', () => previewMeetingFile(meeting.id, kind, true));
      target.actions.prepend(preview);
      if (kind === 'summary') {
        const exportSummary = element('button', '', '导出纪要');
        exportSummary.addEventListener('click', async () => {
          try { const value = await api(`/live/v2/meetings/${encodeURIComponent(meeting.id)}/files/summary`); downloadMarkdown(value.content, value.filename); }
          catch (error) { text($('archive-error'), error.message); }
        });
        target.actions.append(exportSummary);
      }
      if (ended && files[kind]?.state === 'save_failed') {
        const save = element('button', '', '重新保存');
        save.addEventListener('click', async () => {
          save.disabled = true;
          try { await api(`/live/v2/meetings/${encodeURIComponent(meeting.id)}/files/retry`, {method:'POST',body:{}}); await refreshNow(); }
          catch (error) { text($('archive-error'), error.message); save.disabled = false; }
        });
        target.actions.append(save);
      }
    }
    if (ended && meeting.permissions?.model && state.home?.capabilities?.model_enabled && !['pending','running'].includes(meeting.summary?.state)) {
      const buttons = [];
      const addSummaryAction = (label, body) => {
        const button = element('button', '', label);
        button.addEventListener('click', async () => {
          buttons.forEach(action => { action.disabled = true; });
          text($('archive-error'), '');
          try { await api(`/live/v2/meetings/${encodeURIComponent(meeting.id)}/summary`, {method:'POST', body}); await refreshNow(); }
          catch (error) { text($('archive-error'), error.message); buttons.forEach(action => { action.disabled = false; }); }
        });
        buttons.push(button);
        summary.actions.append(button);
      };
      if (overviewNeedsReview) addSummaryAction('补写概述', {});
      if (summaryState === 'completed') addSummaryAction('重新整理', {regenerate: true});
      else addSummaryAction('生成 AI 总结', {});
    }
    list.replaceChildren(audio.node, transcript.node, summary.node);
  }
  function summaryFailureReason(details) {
    if (!details) return '';
    if (details.message) return details.message;
    const issue = details.issues?.[0];
    const reasons = {
      overview_length: '会议概述长度不符合要求',
      overview_coverage: '会议概述未覆盖会议目的、讨论、决定、后续行动和未决边界',
      source_ref_not_in_transcript: '模型引用了输入中不存在的转录片段',
      summary_quote_not_in_transcript: '纪要引文与转录不一致',
      output_incomplete: '模型输出未完成或被输出上限截断',
      invalid_json: '模型未返回完整 JSON',
    };
    const reason = reasons[issue?.code] || details.label || '模型输出未通过校验';
    return details.correction_attempts ? `${reason}，自动修正后仍未通过校验` : reason;
  }
  function renderMeetingMarkdown(content, kind) {
    const fragment = document.createDocumentFragment();
    for (const line of content.split('\n')) {
      if (!line.trim()) continue;
      if (kind === 'transcript' && /^<a id="transcript-[0-9a-f]{16}"><\/a>$/.test(line)) continue;
      const heading = line.match(/^(#{1,3})\s+(.+)$/);
      if (heading) {
        fragment.append(element(`h${Math.min(heading[1].length + 1, 4)}`, '', heading[2]));
      } else {
        const prose = line.replace(/^>\s*/, '').replace(/^-\s*/, '• ');
        fragment.append(element(line.startsWith('> ') ? 'blockquote' : 'p', '', prose));
      }
    }
    $('meeting-file-content').replaceChildren(fragment);
  }
  function transcriptPage() { return state.transcriptHistory?.page ?? state.snapshot?.transcript_page; }
  function visibleTranscripts(latest) {
    const history = state.transcriptHistory;
    if (!history) return latest;
    const {revision_epoch: epoch, changes = []} = state.snapshot.transcript_page;
    const focusedIds = history.focused ? new Set(history.rows.keys()) : null;
    if (history.epoch !== epoch) {
      const missed = changes.filter(change => change.epoch > history.epoch);
      if (missed.length !== epoch - history.epoch) { state.transcriptHistory = null; return latest; }
      for (const change of missed) {
        if (history.rows.get(change.segment_id)?.revision < change.revision) history.rows.delete(change.segment_id);
      }
      history.epoch = epoch;
    }
    for (const segment of latest) {
      if (focusedIds && !focusedIds.has(segment.segment_id)) continue;
      const old = history.rows.get(segment.segment_id);
      if (!old || segment.revision >= old.revision) history.rows.set(segment.segment_id, segment);
    }
    return [...history.rows.values()].sort((a, b) => a.event_seq - b.event_seq);
  }
  async function earlierTranscripts(focusPage = true) {
    const page = transcriptPage();
    if (!page?.has_more || !Number.isSafeInteger(page.next_before) || state.transcriptHistory?.loading) return;
    state.transcriptNavigationSequence += 1;
    const mid = state.meetingId;
    const history = state.transcriptHistory ||= {epoch: page.revision_epoch, rows: new Map(), page, loading: false};
    visibleTranscripts(state.snapshot.segments);
    history.loading = true;
    $('older-transcript').disabled = true;
    try {
      const result = await api(`/live/v2/meetings/${encodeURIComponent(mid)}/segments?before=${page.next_before}`);
      if (history !== state.transcriptHistory || mid !== state.meetingId) return;
      if (history.epoch !== result.revision_epoch) { await refreshNow(); return; }
      for (const s of result.segments) if (!history.rows.has(s.segment_id) || s.revision > history.rows.get(s.segment_id).revision) history.rows.set(s.segment_id, s);
      history.page = {has_more: result.has_more, next_before: result.next_before, revision_epoch: result.revision_epoch};
      history.loading = false;
      renderTranscripts(state.snapshot.segments, true);
      // Start reading the newly requested page at its first utterance.
      const first = [...$('transcript-list').children].find(row => row.dataset.segmentId === result.segments[0]?.segment_id);
      if (focusPage && first && state.route === 'meeting' && transcriptVisible()) {
        first.tabIndex = -1; first.focus({preventScroll:true}); first.scrollIntoView({block:'start'});
      }
    } catch (err) { if (history === state.transcriptHistory) notice(err.message, true); }
    finally { if (history === state.transcriptHistory) { history.loading = false; $('older-transcript').disabled = false; } }
  }
  function transcriptNote(q) {
    const terminal = ['completed', 'insufficient'].includes(q.state) && !q.basis_stale;
    const result = terminal ? q.result : null;
    const progress = q.progress?.version === q.version ? q.progress : null;
    let label = automationHeld(q) ? '等待恢复' : researchLabel(q);
    let excerpt = '';
    if (result) {
      label = result.original_evidence?.label || evidenceStates[result.evidence_status] || label;
      excerpt = result.brief?.short_answer || (result.answer || '').split(/\n/).find(Boolean) || '';
    } else if (['failed', 'outcome_unknown'].includes(q.state)) {
      excerpt = q.error || q.error_details?.message || q.error_details?.label || '没有记录到更具体的失败原因。';
    } else if (q.state === 'running') {
      excerpt = q.stage === 'searching' && progress?.query ? `检索词：${progress.query}` : label;
    } else { excerpt = q.stage && !Object.hasOwn(stages, q.stage) ? q.stage : label; }
    return {id:q.id, version:q.version, title:q.title, label, excerpt, state:q.state, original:result?.original_evidence || null};
  }
  function renderOriginalEvidence(container, evidence, compact = false) {
    const signature = JSON.stringify(evidence || null);
    if (signature === container.dataset.signature) return;
    container.dataset.signature = signature;
    container.replaceChildren();
    container.hidden = !evidence;
    if (!evidence) return;
    container.dataset.originalState = evidence.state;
    container.append(element(compact ? 'strong' : 'h3', 'original-label', evidence.label));
    if (evidence.quote) container.append(element('blockquote', 'original-quote', evidence.quote));
    if (evidence.url) container.append(sourceLink(evidence, [evidence.publisher, evidence.title, evidence.locator].filter(Boolean).join(' · ') || '打开来源'));
    if (!compact || !evidence.quote) container.append(element('p', 'original-message', evidence.message));
  }
  function updateNote(node, note) {
    node.dataset.state = note.state;
    text(node.querySelector('.note-title'), note.title);
    text(node.querySelector('.note-status'), note.label);
    text(node.querySelector('.note-answer'), note.excerpt);
    node.querySelector('.note-answer').hidden = !note.excerpt;
    const evidence = node.querySelector('.note-proof');
    renderOriginalEvidence(evidence, note.original, true);
  }
  function makeNote(note) {
    const node = element('details', 'transcript-note'); node.dataset.noteId = note.id;
    const summary = element('summary');
    summary.append(icon('question'), element('span', 'visually-hidden', '查证便签：'), element('span','note-title'), element('span','note-status'), icon('chevron','note-chevron'));
    const body = element('div','note-body');
    const button = element('button','text-button note-full','查看完整查证'); button.type = 'button'; button.append(icon('arrow'));
    body.append(element('p','note-answer'), element('div','note-proof'), button); node.append(summary, body);
    return node;
  }
  function renderTranscripts(latest, paging = false) {
    const segments = visibleTranscripts(latest).filter(segment => !retracted(segment) && segment.text?.trim());
    const page = transcriptPage();
    $('transcript-paging').hidden = !page?.has_more && !state.transcriptHistory;
    $('older-transcript').hidden = !page?.has_more;
    $('older-transcript').disabled = Boolean(state.transcriptHistory?.loading);
    $('latest-transcript').hidden = !state.transcriptHistory;
    const segmentMap = new Map(segments.map(s => [s.segment_id, s]));
    const notes = new Map();
    for (const q of state.snapshot?.questions || []) {
      if (q.basis_stale || q.state === 'superseded') continue;
      // A single stable anchor is used even if multiple utterances supplied context.
      // Never substitute a nearby visible utterance when the anchor is offscreen.
      const ref = q.anchor_ref || q.source_refs?.[0];
      const s = ref && segmentMap.get(ref.segment_id);
      if (s?.type !== 'transcript.final' || s.revision !== ref.revision) continue;
      if (!notes.has(s.segment_id)) notes.set(s.segment_id, []);
      notes.get(s.segment_id).push(transcriptNote(q));
    }
    const signature = JSON.stringify([segments, [...notes], state.meetingId, state.snapshot?.meeting?.data_scope, state.native?.captureState, state.native?.audioSource, state.snapshot?.meeting?.audio_import?.state]);
    if (signature === state.transcriptSignature) return;
    state.transcriptSignature = signature;
    const list = $('transcript-list');
    const viewport = transcriptViewport();
    const atBottom = viewport.scrollHeight - viewport.scrollTop - viewport.clientHeight < 48;
    const active = document.activeElement;
    const reading = !$('follow-transcript').checked || list.contains(active) || Boolean(list.querySelector('.transcript-note[open]')) || Boolean(state.transcriptHistory);
    const showing = transcriptVisible();
    const visibleTop = Math.max(viewport.getBoundingClientRect().top, document.querySelector('.meeting-toolbar').getBoundingClientRect().bottom);
    const focusedInView = list.contains(active) && active !== list && active.getBoundingClientRect().bottom > visibleTop;
    const anchor = showing && !paging && (!atBottom || reading) && (focusedInView ? active : [...list.children].find(row => row.getBoundingClientRect().bottom > visibleTop));
    const anchorY = anchor && anchor.getBoundingClientRect().top;
    if (!segments.length) {
      const file = state.snapshot?.meeting?.input_kind === 'audio_file';
      const importing = state.snapshot?.meeting?.audio_import?.state === 'processing' || state.native?.meetingId === state.meetingId;
      const listeningHelp = state.native?.audioSource === 'microphone' ? '请对着麦克风讲话，转写会逐段出现在这里。' : state.native?.audioSource === 'both' ? '会议播放和你的麦克风发言，会分别标注音源并显示在这里。' : '电脑上有会议声音时，转写会出现在这里。';
      empty(list, file ? importing ? '正在识别音频，转写会逐段出现在这里。' : '暂未识别到语音。可以重新导入，或手动补充讨论。' : state.snapshot?.meeting?.data_scope === 'synthetic' ? '点击上方“播放示例流程”，查看一段讨论如何变成资料。' : state.native?.captureState === 'listening' ? listeningHelp : '开始收听后，这里会逐段显示讨论。也可以在下方手动补充一段原话。');
      return;
    }
    list.querySelector(':scope > .empty-state')?.remove();
    const rows = new Map([...list.children].map(node => [node.dataset.segmentId, node]));
    // Remove rolled-out rows first: inserting/moving retained nodes detaches their focused children.
    for (const [id, node] of rows) if (!segmentMap.has(id)) node.remove();
    let rowIndex = 0;
    for (const segment of segments) {
      const id = segment.segment_id;
      const item = rows.get(id) || element('article','transcript-item');
      if (!rows.has(id)) { item.dataset.segmentId = id; item.append(element('div','transcript-meta'), element('p','transcript-text'), element('div','transcript-notes')); }
      if (list.children[rowIndex++] !== item) list.insertBefore(item, list.children[rowIndex - 1] || null);
      const source = segmentSource(segment);
      const asrState = segment.asr_state || (segment.code === 'pending_refinement' ? 'pending_refinement' : '');
      const metaKey = JSON.stringify([segmentTime(segment), segment.audio_start_ms, segment.type, source,
        segment.revision, segment.transcript_disputed, asrState]);
      if (item.dataset.metaKey !== metaKey) {
        item.dataset.metaKey = metaKey;
        const meta = item.firstElementChild;
        const restoreFocus = meta.contains(document.activeElement);
        const stamp = element('time','',transcriptStamp(segment));
        const occurred = date(segmentTime(segment)); if (occurred) stamp.dateTime = occurred.toISOString();
        const identity = element('span','source-identity');
        const glyph = {'电脑声音':'sys','麦克风':'mic','音频文件':'audiofile','文字补充':'manual'}[source] || 'wave';
        identity.append(icon(glyph), document.createTextNode(source));
        meta.replaceChildren(identity, stamp);
        if (segment.type === 'transcript.interim') meta.append(element('span','revision','临时识别'));
        else {
          if (asrState === 'pending_refinement') meta.append(element('span','refining-tag','精修中'));
          const button = element('button','text-button', segment.transcript_disputed ? '转写有分歧 · 查看依据' : '查看依据');
          button.type = 'button';
          const meetingId = state.meetingId;
          button.onclick = () => void openTranscriptSource({meeting_id:meetingId, segment_id:id})
            .catch(error => notice(error.message, true));
          meta.append(button);
          if (restoreFocus) button.focus({preventScroll: true});
        }
      }
      text(item.children[1], segment.text);
      const group = item.lastElementChild, desired = notes.get(id) || [];
      const existing = new Map([...group.children].map(node => [node.dataset.noteId, node]));
      for (const [key, node] of existing) if (!desired.some(n => n.id === key)) node.remove();
      desired.forEach((n,i) => {
        const node = existing.get(n.id) || makeNote(n);
        if (group.children[i] !== node) group.insertBefore(node, group.children[i] || null);
        const key = JSON.stringify(n);
        if (key !== node.dataset.signature) { updateNote(node,n); node.dataset.signature = key; }
      });
    }
    highlightQuestionNote();
    if (showing && !paging) {
      if (anchor?.isConnected) viewport.scrollTop += anchor.getBoundingClientRect().top - anchorY;
      else if (atBottom && !reading) viewport.scrollTop = viewport.scrollHeight;
    }
  }
  function queueGroup(question) {
    if (automationHeld(question) || ['needs_review','paused','failed','backlog','outcome_unknown'].includes(question.state) || question.state === 'candidate' && !state.snapshot?.meeting?.permissions?.auto_search) return 'action';
    if (['queued','running','waiting_dependency','candidate'].includes(question.state)) return 'working';
    if (['completed','insufficient','superseded','cancelled'].includes(question.state)) return 'done';
    return 'action';
  }
  function stateGlyph(q) {
    if (automationHeld(q)) return 'hold';
    if (q.basis_stale) return 'unknown';
    if (['completed','insufficient'].includes(q.state)) return ({supported:'check', mixed:'mixed', insufficient:'missing', model_explanation:'unknown'})[q.result?.evidence_status] || (q.state === 'insufficient' ? 'missing' : 'none');
    return ({failed:'failed',outcome_unknown:'unknown',running:'running',candidate:'candidate',paused:'hold',queued:'wait',waiting_dependency:'wait',needs_query:'wait',needs_review:'unknown'})[q.state] || 'none';
  }
  function renderQuestions(questions) {
    if (state.snapshot && !questions.some((question) => question.id === state.selectedQuestionId)) state.selectedQuestionId = questions[0]?.id || '';
    text($('question-count'), questions.length);
    const automatic = Boolean(state.snapshot?.meeting?.permissions?.auto_search);
    const signature = JSON.stringify(questions.map((question) => [question.id, question.title, question.state, question.stage, question.progress?.model?.phase, question.error, question.error_details, question.priority, question.version, question.created_at, question.result?.evidence_status, question.basis_stale, automationHeld(question)])) + state.selectedQuestionId + automatic + state.queueFilter;
    if (signature === state.questionSignature) return;
    state.questionSignature = signature;
    const list = $('question-list');
    const groups = {action:[], working:[], done:[]};
    for (const q of questions) groups[queueGroup(q)].push(q);
    for (const btn of $('queue-filters').querySelectorAll('button')) {
      const k = btn.dataset.queueFilter;
      text(btn.querySelector('span'), k === 'all' ? questions.length : groups[k].length);
      btn.setAttribute('aria-pressed', String(k === state.queueFilter));
    }
    if (!questions.length) { empty(list, '待查证的问题会出现在这里。'); return; }
    const focusedId = list.contains(document.activeElement) ? document.activeElement.dataset.questionId : null;
    const oldNodes = new Map([...list.querySelectorAll('[data-question-id]')].map((node) => [node.dataset.questionId, node]));
    const fragment = document.createDocumentFragment();
    for (const [group, items] of Object.entries(groups)) {
      if (!items.length || state.queueFilter !== 'all' && state.queueFilter !== group) continue;
      fragment.append(element('h3','queue-group-title',`${({action:'需要处理',working:'进行中',done:'已结束'})[group]} · ${items.length}`));
      for (const question of items) {
      let card = oldNodes.get(question.id);
      if (!card) {
        card = element('button', 'question-card');
        card.type = 'button';
        card.dataset.questionId = question.id;
        const meta = element('div', 'card-meta');
        meta.append(element('span', 'card-state-icon'), element('span', 'badge'), element('time'));
        const footer = element('div', 'card-footer');
        footer.append(element('span', 'card-stage'), element('span', 'priority'));
        card.append(element('span', 'card-title'), meta, footer);
      }
      card.setAttribute('aria-pressed', String(question.id === state.selectedQuestionId));
      const held = automationHeld(question);
      const status = stateGlyph(question);
      card.querySelector('.card-state-icon').replaceChildren(icon(status));
      card.dataset.signal = status;
      const evidence = !question.basis_stale && ['completed','insufficient'].includes(question.state) && evidenceStates[question.result?.evidence_status];
      text(card.querySelector('.badge'), question.basis_stale ? '依据待复核' : evidence || (held ? '等待恢复' : automatic && question.state === 'candidate' ? '等待研究' : researchLabel(question)));
      card.querySelector('.badge').dataset.state = held ? 'paused' : question.state || '';
      text(card.querySelector('time'), time(question.created_at));
      text(card.querySelector('.card-title'), question.title || '未命名问题');
      const stage = held ? '可打开后立即查证' : question.state === 'backlog' ? '队列已满，等待执行' : ['running', 'failed', 'outcome_unknown', 'paused'].includes(question.state) ? question.error || stages[question.stage] || question.stage || '' : '';
      const priority = question.priority > 0 ? '优先' : '';
      text(card.querySelector('.card-stage'), stage);
      text(card.querySelector('.priority'), priority);
      card.querySelector('.card-footer').hidden = !stage && !priority;
      fragment.append(card);
      }
    }
    if (fragment.childNodes.length) list.replaceChildren(fragment);
    else empty(list, '当前筛选下没有问题。');
    if (focusedId) [...list.querySelectorAll('[data-question-id]')].find((node) => node.dataset.questionId === focusedId)?.focus({preventScroll: true});
  }
  function questionFailureLabel(question) {
    return ['failed', 'outcome_unknown'].includes(question.state) && question.error_details?.label
      ? question.error_details.label : questionStates[question.state] || question.state || '状态未知';
  }
  function renderQuestionFailure(question) {
    const details = question.error_details || {};
    const error = question.error || (['failed', 'outcome_unknown'].includes(question.state) ? stages[question.stage] || question.stage : '');
    $('question-failure').hidden = !error;
    text($('question-failure-heading'), details.stage ? `${stages[details.stage] || details.stage}未完成` : '本次查证未完成');
    text($('question-error'), error || '');
    text($('question-error-suggestion'), details.suggestion || '可重试此问题；若持续失败，请检查服务设置和运行记录。');
    const retry = question.progress?.model?.timeout_retry;
    const note = retry === 'sent' ? '首次模型请求超时后已自动重试 1 次。本轮查证已停止，可手动重试。' : retry === 'queued' ? '首次模型请求超时，自动重试在发出前停止。' : question.state === 'outcome_unknown' ? '未能确认服务端是否已完成处理。本轮没有自动重试记录。' : '';
    text($('question-error-note'), note);
    $('question-error-note').hidden = !note;
    const facts = [];
    const model = question.progress?.model;
    if (Number.isInteger(model?.timeout_request_id)) facts.push(['首次超时请求', `模型 #${model.timeout_request_id}`]);
    if (Number.isInteger(model?.retry_request_id)) facts.push(['自动重试请求', `模型 #${model.retry_request_id}`]);
    if (details.code) facts.push(['错误类型', details.code]);
    if (details.http_status) facts.push(['HTTP 状态', String(details.http_status)]);
    if (details.provider_code) facts.push(['服务错误码', details.provider_code]);
    const phases = {resolving: '解析服务域名', connecting: '建立连接', tls_handshake: 'HTTPS 安全握手', waiting_response: '等待服务响应', receiving: '接收响应内容', http_response: '服务返回错误'};
    if (phases[details.transport_phase]) facts.push(['失败环节', phases[details.transport_phase]]);
    if (Number.isFinite(details.timeout_seconds)) facts.push(['当时的等待时限', `${details.timeout_seconds} 秒`]);
    if (Number.isFinite(details.elapsed_ms)) facts.push(['实际耗时', `${(details.elapsed_ms / 1000).toFixed(1)} 秒`]);
    if (Number.isInteger(details.request_id)) facts.push(['本机请求记录', `${details.service === 'search' ? '搜索' : '模型'} #${details.request_id}`]);
    if (details.response?.max_tokens) facts.push(['当时的输出上限', `${details.response.max_tokens} token`]);
    if (Number.isInteger(details.response?.completion_tokens)) facts.push(['实际输出用量', `${details.response.completion_tokens} token`]);
    if (details.response?.finish_reason) facts.push(['模型结束原因', details.response.finish_reason]);
    if (details.provenance === 'historical_ledger') facts.push(['诊断依据', '本机历史请求账本与执行记录，未重新发送请求']);
    const list = $('question-error-facts');
    list.replaceChildren();
    for (const [name, value] of facts) list.append(element('dt', '', name), element('dd', '', value));
    $('question-error-details').hidden = !facts.length;
    if ($('question-failure').dataset.questionId !== question.id) $('question-error-details').open = false;
    $('question-failure').dataset.questionId = question.id;
  }
  function researchLabel(question) {
    if (question.state !== 'running') return questionFailureLabel(question);
    if (question.stage === 'routing') return '模型正在判断是否需要联网搜索';
    if (question.stage === 'searching') return '正在搜索网页';
    if (question.stage === 'reading') return '正在读取原文';
    const phase = question.progress?.model?.phase;
    return {queued: '等待模型执行', waiting: '等待模型响应', thinking: '正在思考', answering: '正在生成回答',
      validating: '正在核验回答与引用', correcting: '正在修正回答格式'}[phase] || stages[question.stage] || '正在查证';
  }
  function researchDuration(seconds) {
    const value = Math.max(0, Math.floor(seconds || 0));
    return value < 60 ? `${value} 秒` : `${Math.floor(value / 60)} 分 ${value % 60} 秒`;
  }
  function renderResearchClock() {
    const question = selectedQuestion();
    const progress = question?.progress;
    if (!question || $('research-progress').hidden) { text($('research-elapsed'), ''); return; }
    const running = question.state === 'running';
    const now = (Date.now() - state.serverOffset) / 1000;
    const started = progress?.started_at || question.started_at;
    const end = running ? now : progress?.finished_at;
    text($('research-elapsed'), started && end ? `${running ? '已用时' : '总用时'} ${researchDuration(end - started)}` : '');
    const model = progress?.model || {};
    const since = model.last_response_at || model.request_started_at || progress?.stage_started_at || started || now;
    const quiet = Math.max(0, now - since);
    const syncLost = running && Date.now() - state.snapshotReceivedAt > 6000;
    const waiting = running && (quiet >= 15 || model.mode === 'buffered');
    $('research-wait').hidden = !syncLost && !waiting;
    text($('research-wait'), syncLost ? '进度同步已中断，正在重新连接；当前执行状态尚未更新。' : waiting && model.phase === 'queued' ? `正在等待模型执行位置，已等待 ${researchDuration(quiet)}。` : waiting ?
      `${model.mode === 'buffered' ? '此服务返回完整回答，暂时无法逐字显示。' : model.last_response_at ? `距上次响应 ${researchDuration(quiet)}。` : `尚未收到${question.stage === 'searching' ? '搜索' : '模型'}内容，已等待 ${researchDuration(quiet)}。`}${model.timeout_seconds && model.request_started_at ? `本次模型请求超时设置为 ${model.timeout_seconds} 秒。` : ''}` : '');
  }
  function renderResearchProgress(question) {
    const p = question.progress;
    const panel = $('research-progress');
    panel.hidden = !(p && p.version === question.version) && question.state !== 'running';
    if (panel.hidden) return;
    const running = question.state === 'running';
    const key = `${question.id}:${question.generation}:${p?.started_at || question.started_at || ''}`;
    if (panel.dataset.runKey !== key) {
      panel.dataset.runKey = key;
      $('research-process').open = running;
      $('research-thinking').open = false;
      $('research-events').dataset.signature = '';
      $('research-source-list').dataset.signature = '';
    }
    if (panel.dataset.running === 'true' && !running) $('research-process').open = false;
    panel.dataset.running = String(running);
    text($('research-status-title'), running ? researchLabel(question) : ['completed', 'insufficient'].includes(question.state) ? '查证已完成' : question.state === 'cancelled' ? '查证已取消' : question.state === 'paused' ? '查证已暂停' : '查证已停止');
    const query = p?.query || (running ? question.public_query : '');
    $('research-query').hidden = !query;
    text($('research-query'), query ? `搜索：${query}` : '');
    const sourceItems = p?.sources || [];
    text($('research-source-count'), sourceItems.length ? `已读取 ${sourceItems.length} 份原文` : '');
    const eventLabels = {searching: '开始搜索网页', search_query: '检索词已准备', reading: '正在检查搜索结果中的原文',
      sources_ready: '已读取原文', synthesizing: '准备结合资料回答', model_queued: '已进入模型队列',
      model_request: '请求已发送，等待响应', model_timeout_retry: '模型响应超时，自动重试 1 次（首次请求可能已计费）', model_validating: '核验回答结构和原文引用', model_correcting: '正在修正回答格式与引用'};
    const events = (p?.events || []).filter(event => !['search_query', 'reading', 'synthesizing', 'model_queued'].includes(event.kind));
    const eventList = $('research-events');
    const eventSignature = JSON.stringify(events);
    if (eventList.dataset.signature !== eventSignature) {
      eventList.dataset.signature = eventSignature;
      eventList.replaceChildren();
      for (const event of events) {
        const row = element('li');
        row.append(element('time', '', time(event.at)), element('span', '', `${eventLabels[event.kind] || stages[event.kind] || '更新进度'}${event.kind === 'sources_ready' ? ` · ${event.count} 份` : ''}`));
        eventList.append(row);
      }
    }
    const sourcesNode = $('research-source-list');
    const sourceSignature = JSON.stringify(sourceItems);
    if (sourcesNode.dataset.signature !== sourceSignature) {
      sourcesNode.dataset.signature = sourceSignature;
      sourcesNode.replaceChildren();
      for (const source of sourceItems) {
        const item = element('article', 'research-source-item');
        const url = safeURL(source.url);
        item.append(sourceLink(source, source.title || url?.hostname || '已读取的来源'));
        if (url) item.append(element('p', 'research-source-domain', url.hostname));
        if (source.excerpt) item.append(element('p', '', source.excerpt));
        sourcesNode.append(item);
      }
    }
    const model = p?.model;
    $('research-thinking').hidden = !model;
    if (model) {
      text($('research-thinking-title'), running && model.phase === 'thinking' ? '正在思考' : running && model.phase === 'waiting' ? '等待模型响应' : '模型处理');
      text($('research-model-detail'), [model.request_started_at ? `请求发出于 ${time(model.request_started_at)}` : '正在等待执行位置',
        model.last_response_at ? `最近响应于 ${time(model.last_response_at)}` : '尚未收到响应',
        model.reasoning_chars ? `已收到推理响应 ${model.reasoning_chars} 字` : '',
        model.answer_chars ? `已收到回答 ${model.answer_chars} 字` : '',
        model.timeout_retry === 'sent' ? '超时后已自动重试 1 次' : model.timeout_retry === 'queued' ? '超时后等待自动重试' : '',
        model.format_corrected ? '已进入格式校正流程' : ''].filter(Boolean).join('\n'));
    }
    const checked = running && p?.verified_brief;
    const draft = checked?.text || (running && model?.draft);
    $('research-draft').hidden = !draft;
    text($('research-draft-label'), checked ? '会中短答 · 完整分析生成中' : '回答草稿 · 待核验');
    text($('research-draft-text'), draft || '');
    const briefCaveat = $('research-brief-caveat');
    briefCaveat.hidden = !checked?.caveat;
    text(briefCaveat, checked?.caveat || '');
    const briefSources = $('research-brief-sources');
    briefSources.hidden = !checked?.sources?.length;
    const briefSignature = JSON.stringify(checked || null);
    if (briefSources.dataset.signature !== briefSignature) {
      briefSources.dataset.signature = briefSignature;
      briefSources.replaceChildren();
      for (const source of checked?.sources || []) {
        const row = element('li');
        row.append(sourceLink(source, source.title), element('blockquote', '', source.quote));
        briefSources.append(row);
      }
      if (checked) performance.mark('vera-research-brief-visible');
    }
    renderResearchClock();
  }
  function renderDetail() {
    const question = selectedQuestion();
    $('result-empty').hidden = Boolean(question);
    $('result-content').hidden = !question;
    if (!question) { text($('result-version'), ''); state.detailSignature = ''; return; }
    renderResearchProgress(question);
    if (question.state === 'running') text($('question-state'), researchLabel(question));
    const aid = artifactID(question);
    const docRecord = questionDocument(question);
    const automatic = Boolean(state.snapshot?.meeting?.permissions?.auto_search);
    const held = automationHeld(question);
    const signature = JSON.stringify({...question, progress: undefined}) + JSON.stringify(question.progress?.sources) + JSON.stringify(docRecord) + state.snapshot?.meeting?.state + automatic + held;
    if (signature === state.detailSignature) return;
    state.detailSignature = signature;
    const body = document.querySelector('.detail-body');
    const scrollTop = body.scrollTop;
    text($('result-version'), `版本 ${question.version || 1}`);
    text($('question-title'), question.title || '未命名问题');
    text($('question-state'), held ? '等待恢复' : automatic && question.state === 'candidate' ? '等待研究' : researchLabel(question));
    $('question-state').dataset.state = held ? 'paused' : question.state || '';
    const evidenceState = question.state === 'running' ? '' : question.result?.evidence_status;
    text($('evidence-state'), question.basis_stale ? '依据已更正·结果待复核' :
      (evidenceState && meetingResolutionLabels[question.result?.meeting_resolution]) || evidenceStates[evidenceState] || evidenceState || '尚未形成证据');
    $('evidence-state').dataset.evidence = question.basis_stale ? 'insufficient' : evidenceState || '';
    const basis = (question.source_refs || []).map((ref) => {
      const segment = (state.snapshot?.segments || []).find((item) => item.segment_id === ref.segment_id);
      if (!segment) return `片段 ${ref.segment_id}（修订 ${ref.revision}）`;
      if (retracted(segment)) return `${time(segmentTime(segment))} 发言已撤回`;
      if (segment.revision !== ref.revision) return `${time(segmentTime(segment))} 原修订 ${ref.revision} 已更正`;
      return `${time(segmentTime(segment))}「${segment.text}」`;
    });
    const origin = basis.length ? `发言依据：${basis.join('；')}` : question.origin === 'manual' ? '来源：手动研究问题' : '';
    const route = {public: '联网查证', mixed: '查公开事实，内部情况另核', explanation: '模型解释', internal: '核对本场发言'}[question.evidence_need];
    const trigger = question.grounding_quote && !question.basis_stale ? [
      route && `处理方式：${route}`, `触发原话：「${question.grounding_quote}」`,
      question.external_fact && `待核实的事实：${question.external_fact}`,
    ] : [];
    text($('question-trigger'), [...trigger, origin, question.public_query ? `公开检索词：${question.public_query}` : ''].filter(Boolean).join('\n'));
    $('locate-question').hidden = question.basis_stale || question.state === 'superseded' || !(question.anchor_ref || question.source_refs?.[0])?.segment_id;
    const anchor = question.anchor_ref || question.source_refs?.[0];
    const detailSource = $('question-transcript-source');
    detailSource.hidden = !anchor?.segment_id;
    detailSource.onclick = () => void openTranscriptSource({...anchor, meeting_id:question.meeting_id})
      .catch(error => notice(error.message, true));
    renderQuestionFailure(question);
    const research = researchAvailable();
    const questionMenu = document.querySelector('.question-menu');
    const needsAction = research && (held || (question.state === 'candidate' ? !automatic : ['needs_query', 'needs_review', 'failed', 'outcome_unknown', 'backlog', 'paused'].includes(question.state)));
    if (questionMenu.dataset.questionId !== question.id || needsAction) questionMenu.open = needsAction;
    questionMenu.dataset.questionId = question.id;
    $('approve-question').hidden = question.state !== 'candidate' || automatic || !research;
    $('edit-question').disabled = !research || question.state === 'superseded';
    text($('edit-question'), question.state === 'needs_review' ? '确认更正后的范围' : question.state === 'backlog' ? '整理问题范围' : '修改范围');
    $('set-public-query').hidden = !research || state.snapshot?.meeting?.data_scope !== 'real' || question.basis_stale || ['running', 'cancelled', 'superseded'].includes(question.state);
    $('prioritize-question').hidden = !['queued', 'paused'].includes(question.state) || !research;
    $('retry-question').hidden = !(held || retryStates.has(question.state)) || !research;
    text($('retry-question'), held ? '立即查证' : question.state === 'paused' ? '继续查证' : '重试此问题');
    const inlineRetry = !$('question-failure').hidden && !$('retry-question').hidden;
    const retryContainer = inlineRetry ? $('question-failure-actions') : $('question-menu-actions');
    if ($('retry-question').parentElement !== retryContainer) retryContainer.append($('retry-question'));
    $('retry-question').classList.toggle('primary', inlineRetry);
    if (inlineRetry) questionMenu.open = false;
    $('cancel-question').hidden = !activeStates.has(question.state) || !research;
    for (const action of ['approve', 'prioritize', 'retry', 'cancel']) $(`${action}-question`).disabled = state.pendingButtons.has(`${action}-question`);
    const result = question.state === 'running' ? {} : question.result || {};
    const sourceItems = Array.isArray(result.sources) ? result.sources : question.progress?.sources || [];
    const hasAnswer = ['completed', 'insufficient'].includes(question.state) && Boolean(result.brief?.short_answer || result.answer);
    const page = document.querySelector('.reading-page');
    page.dataset.hasAnswer = String(hasAnswer);
    const elapsed = $('research-elapsed');
    if (hasAnswer) document.querySelector('.detail-badges').insertBefore(elapsed, $('view-original'));
    else document.querySelector('.research-status').append(elapsed);
    const answerAnchor = hasAnswer ? document.querySelector('.question-detail-heading') : $('research-progress');
    if (answerAnchor.nextElementSibling !== $('answer-panel')) answerAnchor.after($('answer-panel'));
    $('view-original').hidden = !hasAnswer || !(sourceItems.length || safeURL(result.original_evidence?.url));
    text($('view-original'), result.original_evidence?.quote ? '查看原文' : '查看来源');
    renderAnswer(result, question, sourceItems, automatic);
    renderClaims(result.claims || [], sourceItems);
    renderUncertainties(result.uncertainty || [], Boolean(result.brief));
    renderSources(sourceItems);
    memory.renderUsedMemory($('research-used-memory'), question.memory_used, state.meetingId, question.id);
    text($('source-count'), sourceItems.length);
    $('download-document').disabled = !aid;
    text($('document-path'), '');
    text($('document-state'), aid ? '文档已登记' : '尚未生成文档');
    text($('document-preview'), aid ? '切换到 Markdown 查看文档。' : '文档生成后可在这里预览。');
    body.scrollTop = scrollTop;
    setDetailTab(state.detailTab);
  }
  function answerParagraphs(container, value) {
    for (const paragraph of value.split(/\n\s*\n/).filter(part => part.trim())) container.append(element('p', 'answer-text', paragraph));
  }
  function analysisText(result) {
    if (!result.analysis?.length) return result.answer || '';
    return result.analysis.map(section => section.items.map((item, index) => {
      const prefix = section.layout === 'steps' ? `${index + 1}. ` : section.layout === 'points' ? '- ' : '';
      const refs = item.claim_indices?.length ? `（佐证 ${item.claim_indices.join('、')}）` : '';
      return prefix + item.text + refs;
    }).join(section.layout === 'paragraphs' ? '\n\n' : '\n')).join('\n\n');
  }

  function renderAnalysis(container, result, sourceItems) {
    if (!result.analysis?.length) {
      answerParagraphs(container, result.answer);
      return;
    }
    for (const section of result.analysis) {
      const isList = section.layout === 'steps' || section.layout === 'points';
      const group = isList ? element(section.layout === 'steps' ? 'ol' : 'ul', 'analysis-list') : container;
      for (const item of section.items) {
        const node = element(isList ? 'li' : 'p', 'answer-text', item.text);
        for (const index of new Set(item.claim_indices || [])) {
          const claim = result.claims?.[index - 1];
          const source = sourceItems.find(entry => entry.id === claim?.source_id);
          if (source) node.append(document.createTextNode(' '), sourceLink(source, `佐证 ${index}`));
        }
        group.append(node);
      }
      if (isList) container.append(group);
    }
  }
  async function copyAnswer(value) {
    if (navigator.clipboard?.writeText) {
      try { await navigator.clipboard.writeText(value); return; } catch { /* WebKit may require the selection-based path. */ }
    }
    const previous = document.activeElement;
    const selection = window.getSelection();
    const ranges = selection ? Array.from({length: selection.rangeCount}, (_, i) => selection.getRangeAt(i).cloneRange()) : [];
    const field = element('textarea', 'clipboard-field');
    field.value = value;
    field.setAttribute('aria-label', '复制回答');
    document.body.append(field);
    try {
      field.focus(); field.select();
      if (!document.execCommand('copy')) throw new Error('复制未完成，请展开 Markdown 后手动复制。');
    } finally {
      field.remove();
      previous?.focus({preventScroll: true});
      if (selection) { selection.removeAllRanges(); for (const range of ranges) selection.addRange(range); }
    }
  }
  function renderAnswer(result, question, sourceItems, automatic) {
    const container = $('answer-content');
    container.replaceChildren();
    if (question.state === 'running' && !$('research-progress').hidden) return;
    const brief = result.brief;
    if (!brief) {
      if (!result.answer && !$('question-failure').hidden) return;
      if (result.answer) {
        answerParagraphs(container, result.answer);
        if (result.original_evidence) { const proof = element('section', 'original-evidence'); renderOriginalEvidence(proof, result.original_evidence); container.append(proof); }
        return;
      }
      container.append(element('p', 'muted', automationHeld(question) ? '自动查证已暂停。点击“立即查证”只处理这个问题，也可以恢复查证后继续。' : question.state === 'paused' ? '查证已暂停。点击“继续查证”处理这个问题，或在上方恢复未完成的查证。' : question.state === 'candidate' ? automatic ? '问题已识别，将自动排队查证。' : '本场已关闭自动查证，可在需要时开始查证。' : question.state === 'needs_query' ? '请点击“设置检索词”，填写允许发给搜索服务的内容。' : question.state === 'needs_review' ? '发言依据已更正或撤回，请核对最新转写并确认问题范围。' : question.state === 'backlog' ? '已加入查证队列，空出执行位置后会自动开始。' : question.state === 'running' ? `${stages[question.stage] || '研究正在进行'}，完成后在这里呈现参考回答。` : question.state === 'queued' ? question.stage || '已进入研究队列，等待执行。' : '尚无参考回答。'));
      return;
    }
    const briefSection = element('section', 'answer-brief');
    briefSection.setAttribute('aria-label', '结论摘要');
    const heading = element('div', 'brief-heading');
    const copy = element('button', 'text-button copy-brief', '复制回答');
    heading.append(element('h3', '', '结论摘要'), copy);
    briefSection.append(heading);
    const chars = Array.from(brief.short_answer);
    if (chars.length > 360) {
      briefSection.append(element('p', 'short-answer', chars.slice(0, 360).join('')));
      const more = element('details', 'answer-disclosure');
      more.append(element('summary', '', '继续阅读结论'), element('p', 'answer-text', chars.slice(360).join('')));
      briefSection.append(more);
    } else {
      briefSection.append(element('p', 'short-answer', brief.short_answer));
    }
    container.append(briefSection);
    const evidence = element('section', 'answer-analysis answer-key-evidence');
    evidence.append(element('h3', '', brief.key_points?.length ? '关键依据' : '适用范围'));
    const points = element('ul', 'brief-points');
    const kinds = {fact: '资料事实', source_claim: '来源主张', inference: '模型推断', explanation: '参考说明'};
    for (const point of brief.key_points || []) {
      const item = element('li');
      item.append(element('span', 'point-kind', kinds[point.kind] || '参考说明'), element('span', 'point-text', point.text));
      const refs = element('span', 'brief-references');
      const sourceIds = new Set((point.claim_indices || []).map(index => result.claims?.[index - 1]?.source_id).filter(Boolean));
      for (const id of sourceIds) {
        const source = sourceItems.find(entry => entry.id === id);
        if (source) refs.append(sourceLink(source, `来源 ${sourceItems.indexOf(source) + 1}`));
      }
      if (refs.childElementCount) item.append(refs);
      points.append(item);
    }
    if (points.childElementCount) evidence.append(points);
    if (brief.caveat) {
      const caveat = element('p', 'brief-caveat');
      caveat.append(element('strong', '', '适用限制'), document.createTextNode(brief.caveat));
      evidence.append(caveat);
    }
    if (Array.isArray(brief.follow_up_questions) && brief.follow_up_questions.length) {
      const followups = element('div', 'brief-followups');
      followups.append(element('strong', '', '建议会中追问'));
      const list = element('div', 'brief-followup-list');
      for (const promptText of brief.follow_up_questions) {
        if (!promptText) continue;
        const pill = element('button', 'brief-followup-pill', promptText);
        pill.type = 'button';
        pill.addEventListener('click', () => {
          if (state.home?.member?.role === 'owner' && memory?.openAsk) memory.openAsk(pill, promptText);
          else openManualQuestion(promptText);
        });
        list.append(pill);
      }
      if (list.childElementCount) {
        followups.append(list);
        evidence.append(followups);
      }
    }
    if (brief.caveat || points.childElementCount || (Array.isArray(brief.follow_up_questions) && brief.follow_up_questions.length)) container.append(evidence);
    if (result.meeting_evidence?.length) {
      const section = element('section', 'answer-analysis');
      section.append(element('h3', '', '会中原话'));
      const segments = visibleTranscripts(state.snapshot?.segments || []);
      for (const ref of result.meeting_evidence) {
        const quote = element('div', 'meeting-evidence-quote');
        if (!question.basis_stale) {
          const segment = segments.find(item => item.segment_id === ref.segment_id && item.revision === ref.revision && !retracted(item));
          const timestamp = segment ? segment.source === 'file' ? audioTime(segment.audio_start_ms) : time(segmentTime(segment)) : '';
          const locate = element('button', 'text-button evidence-locate', timestamp || '查看原发言');
          locate.type = 'button';
          if (timestamp) locate.setAttribute('aria-label', '查看原发言 ' + timestamp);
          locate.addEventListener('click', () => perform(locate, () => locateDetectionTask({source_refs: [ref]}, question.meeting_id)));
          const meta = element('div', 'meeting-evidence-meta');
          meta.append(locate);
          if (segment) meta.append(element('span', 'muted', segmentSource(segment)));
          quote.append(meta);
        }
        quote.append(element('blockquote', 'answer-text', ref.quote));
        section.append(quote);
      }
      container.append(section);
    }
    if (result.original_evidence) {
      const proof = element('section', 'original-evidence');
      renderOriginalEvidence(proof, result.original_evidence);
      container.append(proof);
    }
    if (result.analysis?.length || (result.answer && result.answer.trim() !== brief.short_answer.trim())) {
      const analysis = element('section', 'answer-analysis');
      analysis.setAttribute('aria-label', '完整分析');
      analysis.append(element('h3', '', '完整分析'));
      renderAnalysis(analysis, result, sourceItems);
      container.append(analysis);
    }
    copy.addEventListener('click', async () => {
      copy.disabled = true;
      const value = [question.title, evidenceStates[result.evidence_status] || '',
        ...(question.basis_stale ? ['依据已更正，当前回答待复核。'] : []), '', '结论摘要', brief.short_answer,
        ...(result.analysis?.length || (result.answer && result.answer.trim() !== brief.short_answer.trim()) ? ['', '完整分析', analysisText(result)] : []),
        '', `适用限制：${brief.caveat}`, '',
        ...(result.meeting_evidence || []).map(ref => `会中原话：${ref.quote}（片段 ${ref.segment_id}）`),
        ...(result.original_evidence ? [result.original_evidence.label, result.original_evidence.quote || result.original_evidence.message,
          safeURL(result.original_evidence.url)?.href || '', ''] : []),
        ...(brief.key_points || []).map(point => `- 【${kinds[point.kind] || '参考说明'}】${point.text}`),
        '',
        ...sourceItems.map((source, i) => `来源 ${i + 1}：${source.title}\n${safeURL(source.url)?.href || ''}`)].join('\n');
      try { await copyAnswer(value); notice('结论、完整分析和来源已复制。'); }
      catch (error) { notice(error.message || '复制失败，请手动复制 Markdown。', true); }
      finally { copy.disabled = false; }
    });
  }
  function renderClaims(claims, sourceItems) {
    const container = $('claim-content');
    container.replaceChildren();
    if (!Array.isArray(claims) || !claims.length) return;
    const details = element('details', 'answer-disclosure');
    details.append(element('summary', '', `原文证据 · ${claims.length} 条`));
    const list = element('ul', 'claim-list');
    const kinds = {fact: '资料事实', inference: '模型推断', explanation: '参考解释', source_claim: '来源主张', supported: '来源支持'};
    for (const claim of claims) {
      const item = element('li');
      if (claim.kind) item.append(element('span', 'claim-kind', kinds[claim.kind] || claim.kind));
      item.append(document.createTextNode(readable(claim.text || claim)));
      if (claim.quote) item.append(element('blockquote', 'source-excerpt', claim.quote));
      const refs = element('span', 'claim-references');
      for (const id of claim.source_id ? [claim.source_id] : []) {
        const source = sourceItems.find((entry) => entry.id === id);
        if (source) refs.append(sourceLink(source, `来源 ${sourceItems.indexOf(source) + 1}`));
      }
      if (refs.childElementCount) item.append(refs);
      list.append(item);
    }
    details.append(list); container.append(details);
  }
  function renderUncertainties(uncertainties, hasBrief) {
    const container = $('uncertainty-content');
    container.replaceChildren();
    if (!Array.isArray(uncertainties) || !uncertainties.length) return;
    const list = element('ul', 'uncertainty-list');
    for (const item of uncertainties) list.append(element('li', '', readable(item)));
    const details = element('details', 'answer-disclosure');
    details.open = !hasBrief;
    details.append(element('summary', '', hasBrief ? '其他分歧与限制' : '分歧与限制'), list);
    container.append(details);
  }
  function renderSources(sourceItems) {
    const container = $('source-list');
    container.replaceChildren();
    if (!sourceItems.length) { empty(container, '尚无可核验来源。'); return; }
    for (let index = 0; index < sourceItems.length; index += 1) {
      const source = sourceItems[index];
      const item = element('article', 'source-item');
      const title = element('div', 'source-title');
      title.append(sourceLink(source, `${index + 1}. ${source.title || '未命名来源'}`));
      if (source.fixture) title.append(element('span', 'fixture-label', '合成资料'));
      const url = safeURL(source.url);
      item.append(title, element('span', 'source-url', url ? url.href : '未提供可打开的 HTTP(S) 原文地址'));
      item.append(element('p', 'source-meta', `${source.read_status === 'metadata_only' ? '仅检索到题录或链接' : `读取时间：${time(source.retrieved_at, true)}`}${source.published_at ? ` · 发布或更新时间：${source.published_at}` : ''}`));
      if (source.excerpt) item.append(element('p', 'source-excerpt', source.excerpt));
      container.append(item);
    }
  }
  function renderActivity(activity) {
    activity = activity.filter((event) => !['transcript.interim', 'audio.level'].includes(event.type));
    const signature = JSON.stringify(activity);
    if (signature === state.activitySignature) return;
    state.activitySignature = signature;
    const list = $('activity-list');
    const atBottom = list.scrollHeight - list.scrollTop - list.clientHeight < 35;
    const scrollTop = list.scrollTop;
    list.replaceChildren();
    if (!activity.length) { list.append(element('li', 'muted', '暂无事件')); return; }
    for (const event of activity) {
      const item = element('li', 'activity-item');
      item.append(element('time', '', time(event.received_at)), element('span', '', activityMessage(event)));
      list.append(item);
    }
    list.scrollTop = atBottom ? list.scrollHeight : scrollTop;
  }
  function activityMessage(event) {
    const labels = {'meeting.created': '会议已创建', 'meeting.end': '会议已结束', 'meeting.pause_research': '自动查证已暂停，已开始的任务继续', 'meeting.resume_research': '自动查证已恢复，接着未处理的转写继续', 'meeting.retry_coordinator': '已单独重试问题识别', 'question.created': '研究问题已建立', 'question.revised': '问题范围已更新', 'question.cancel': '任务已取消', 'question.retry': '问题已重新加入队列', 'question.prioritize': '问题已设为优先处理', 'question.approve': '问题已确认查证', 'research.started': '研究已开始', 'research.searching': '正在搜索资料', 'research.reading': '正在读取原文', 'research.synthesizing': '正在整理参考回答', 'research.completed': '研究结束', 'research.failed': '研究请求失败', 'document.saved': 'Markdown 已保存', 'document.conflict': '文档保存冲突，保留人工修改', 'document.save_failed': '文档未能写入目录', 'transcript.final': '收到一段转写', 'transcript.retracted': '转写片段已撤回', 'audio.ready': '采音组件已就绪', 'audio.paused': '采音已暂停', 'audio.stopped': '采音已停止', 'audio.gap': '采音存在缺口', 'audio.error': '采音异常', 'audio.status': '采音状态已更新', 'audio.model_status': '转写模型状态已更新', 'model.status': '转写模型状态已更新', 'coordinator.processed': '已分析新的讨论内容', 'coordinator.failed': '问题识别请求未完成'};
    const payload = event.payload || {};
    if (event.type === 'coordinator.retry_scheduled') return `问题识别将在 ${payload.delay_seconds} 秒后自动重试（${payload.attempts}/${payload.max_attempts}）`;
    if (event.type === 'coordinator.retrying') return `正在自动重试问题识别（${payload.attempt}/${payload.max_attempts}）`;
    const question = (state.snapshot?.questions || []).find((item) => item.id === payload.question_id);
    const suffix = question ? ` · ${question.title.slice(0, 50)}${question.title.length > 50 ? '…' : ''}` : payload.message ? ` · ${payload.message}` : '';
    const diagnostic = payload.error_details;
    const reason = diagnostic?.message || diagnostic?.label;
    return `${labels[event.type] || event.type || '事件'}${suffix}${reason ? ` · ${reason}` : payload.code ? `（${payload.code}）` : ''}`;
  }
  function revealAnswer() {
    requestAnimationFrame(() => {
      if (state.route === 'meeting' && !wideMeeting() && $('work-grid').dataset.mobilePanel === 'results') $('results-panel').scrollIntoView({block: 'nearest', behavior: 'instant'});
    });
  }
  function wideMeeting() { return window.matchMedia('(min-width:1101px)').matches; }
  function highlightQuestionNote() {
    const selected = $('work-grid').dataset.mobilePanel === 'results' && state.selectedQuestionId;
    for (const note of $('transcript-list').querySelectorAll('[data-note-id]')) note.classList.toggle('match', note.dataset.noteId === selected);
  }
  function transcriptVisible() {
    return state.route === 'meeting' && $('work-grid').dataset.leftPane === 'transcript' && (wideMeeting() || $('work-grid').dataset.mobilePanel === 'transcript');
  }
  function transcriptViewport() {
    const list = $('transcript-list');
    return /auto|scroll/.test(getComputedStyle(list).overflowY) && list.clientHeight > 0 ? list : $('main');
  }
  function setMeetingTab(panel, updateURL = true) {
    const grid = $('work-grid');
    if (grid.dataset.mobilePanel !== panel && panel !== 'transcript') state.transcriptNavigationSequence += 1;
    if (grid.dataset.leftPane !== panel && ['summary','files','transcript','search'].includes(panel)) filePreviewRequest++;
    grid.dataset.mobilePanel = panel;
    highlightQuestionNote();
    grid.dataset.meetingTab = panel === 'results' ? 'questions' : panel === 'search' ? 'transcript' : panel;
    if (['transcript','files','summary','search'].includes(panel)) grid.dataset.leftPane = panel;
    syncMeetingPanels();
    if (panel !== 'results') state.returnNote = null;
    text($('back-questions-label'), state.searchReturn ? '返回搜索结果' : state.returnNote ? '返回发言' : '全部问题');
    $('meeting-files-panel').hidden = !['summary','files'].includes(grid.dataset.leftPane);
    text($('meeting-files-heading'), grid.dataset.leftPane === 'summary' ? '会议纪要' : '会议文件');
    if (panel === 'summary') {
      const oldPreview = $('meeting-file-title').textContent;
      if (oldPreview !== '会议纪要') $('meeting-file-preview').hidden = true;
      if (state.snapshot?.meeting?.base_files?.summary?.state === 'saved') previewMeetingFile(state.meetingId, 'summary');
    }
    const activeTab = panel === 'results' ? 'questions' : panel === 'search' ? 'transcript' : panel;
    document.querySelectorAll('button[data-meeting-tab]').forEach((button) => button.setAttribute('aria-pressed', String(button.dataset.meetingTab === activeTab)));
    if (updateURL && state.route === 'meeting' && state.meetingId) history.replaceState(null, '', meetingHash());
    if (panel === 'results') revealAnswer();
  }
  function setDetailTab(tab, fresh = false) {
    state.detailTab = tab;
    for (const name of ['answer', 'sources', 'document']) $(`${name}-panel`).hidden = name !== tab;
    document.querySelectorAll('[data-detail]').forEach((button) => button.setAttribute('aria-pressed', String(button.dataset.detail === tab)));
    if (tab === 'document') previewArtifact(fresh);
    if (state.route === 'meeting' && $('work-grid').dataset.mobilePanel === 'results') history.replaceState(null, '', meetingHash());
  }
  async function getArtifact(question, fresh = false) {
    const aid = artifactID(question);
    if (!aid) return null;
    const doc = questionDocument(question);
    const key = `${aid}:${question.version || 1}:${doc?.state || ''}:${doc?.hash || ''}:${Boolean(doc?.basis_stale)}`;
    if (!fresh && state.artifactCache.has(key)) {
      const cached = state.artifactCache.get(key);
      state.artifactCache.delete(key);
      state.artifactCache.set(key, cached);
      return cached;
    }
    if (!state.artifactRequests.has(key)) {
      const token = state.token;
      const pending = api(`/live/v2/artifacts/${encodeURIComponent(aid)}`)
        .then((result) => {
          const artifact = result.document ? {...result.document, content: result.content} : result;
          if (state.token === token) {
            state.artifactCache.delete(key);
            state.artifactCache.set(key, artifact);
            while (state.artifactCache.size > 40) {
              state.artifactCache.delete(state.artifactCache.keys().next().value);
            }
          }
          return artifact;
        })
        .finally(() => state.artifactRequests.delete(key));
      state.artifactRequests.set(key, pending);
    }
    return state.artifactRequests.get(key);
  }
  async function previewArtifact(fresh = false) {
    const question = selectedQuestion();
    if (!question || !artifactID(question)) return;
    const selection = state.selection;
    const id = question.id;
    const version = question.version;
    text($('document-state'), '正在读取文档');
    try {
      const artifact = await getArtifact(question, fresh);
      if (selection !== state.selection || selectedQuestion()?.id !== id || selectedQuestion()?.version !== version) return;
      const documentStates = {saved: '已保存到会议目录', conflict: '保存冲突：已保留人工修改', save_failed: '保存失败：可先下载；恢复目录写入权限后重启应用，会重试保存', pending: '文档待写入目录', superseded: '任务状态已变化，此版本未发布到目录'};
      const documentState = artifact.basis_stale ? '依据或范围已更正：当前文档仅供历史参考' : artifact.externally_modified ? '文件已有人工修改，显示磁盘中的内容' : documentStates[artifact.state] || artifact.state || '文档状态未知';
      text($('document-state'), artifact.on_disk === false && artifact.state === 'saved' ? '磁盘文件不存在，显示已登记内容' : documentState);
      $('document-state').dataset.state = artifact.state || '';
      text($('document-path'), artifact.absolute_path || artifact.path || '');
      text($('document-preview'), artifact.content || '文档内容为空。');
    } catch (error) {
      if (selection === state.selection && selectedQuestion()?.id === id && selectedQuestion()?.version === version) {
        text($('document-state'), '未能读取文档');
        text($('document-preview'), error.message);
      }
    }
  }
  async function perform(button, action) {
    if (button.disabled || state.pendingButtons.has(button.id)) return;
    state.pendingButtons.add(button.id);
    button.disabled = true;
    try { await action(); }
    catch (error) { notice(error.status === 409 ? `问题或会议已更新，请查看最新状态后重试。${error.message}` : error.message, true); }
    finally { state.pendingButtons.delete(button.id); button.disabled = false; if (state.snapshot) { state.detailSignature = ''; renderSnapshot(); } }
  }
  async function refreshNow() {
    if (state.request) {
      state.request.controller.abort();
      state.request = null;
    }
    await refresh();
  }
  async function questionAction(action, button) {
    const question = selectedQuestion();
    if (!question) return;
    const selection = state.selection;
    await perform(button, async () => {
      await api(`/live/v2/questions/${encodeURIComponent(question.id)}/actions`, {method: 'POST', body: {expected_version: question.version, action}});
      if (selection === state.selection) await refreshNow();
    });
  }
  function openQueryDialog() {
    const question = selectedQuestion();
    if (!question || question.basis_stale) return;
    state.queryQuestion = {id: question.id, version: question.version, meetingId: state.meetingId};
    $('public-query-input').value = question.public_query || '';
    text($('search-query-context'), `问题：${question.title}`);
    text($('search-query-error'), '');
    $('search-query-dialog').showModal();
    $('public-query-input').focus();
  }
  async function meetingControl(action, button) {
    const id = state.meetingId;
    if (!id) return;
    await perform(button, async () => {
      await api(`/live/v2/meetings/${encodeURIComponent(id)}/controls`, {method: 'POST', body: {action}});
      if (id === state.meetingId) await refreshNow();
    });
  }
  function renderSpeechRuntime() {
    renderCapture();
    if ($('meeting-dialog').open) updateMeetingForm();
    if ($('import-dialog').open) updateImportForm();
  }
  function openMeetingDialog() {
    if (state.native?.meetingId) {
      notice('当前会议正在收听。请先暂停收听，再开始另一场会议。');
      selectMeeting(state.native.meetingId);
      return;
    }
    $('meeting-form').reset();
    speech.resetUpload('meeting');
    $('meeting-research').checked = Boolean(state.home?.capabilities?.model_enabled && state.home?.capabilities?.search_enabled);
    $('meeting-audio-source').value = state.native?.audioSource || 'system';
    $('meeting-scope').querySelector('[value="synthetic"]').disabled = state.home?.project?.data_scope !== 'synthetic';
    updateMeetingForm();
    text($('meeting-error'), '');
    $('meeting-dialog').showModal();
    $('meeting-title').focus();
    void loadServiceSettings();
  }
  function updateMeetingForm() {
    const synthetic = $('meeting-scope').value === 'synthetic';
    const desktop = nativeAvailable();
    text($('meeting-dialog-intro'), synthetic ? '用一段示例讨论，体验转写、查证和资料保存。无需录音或联网。' : desktop ? '选择要听的声音，实时转写并整理查证资料。' : '先创建会议。请在桌面 App 中收听，浏览器可手动补充讨论。');
    const provider = speech.activeProvider('live');
    const autoStart = !synthetic && desktop && state.native?.canStart;
    text($('meeting-submit'), synthetic ? '创建并体验示例' : autoStart ? '创建并开始收听' : '创建会议');
    $('meeting-audio-help').hidden = synthetic;
    $('meeting-source-field').hidden = synthetic || !desktop;
    $('meeting-audio-source').disabled = Boolean(state.native?.meetingId) || state.native?.canSelectSource === false;
    const input = audioInputs[$('meeting-audio-source').value] || audioInputs.system;
    const scope = autoStart ? speech.scope('live', input.sources) : null;
    const authorized = speech.renderUpload('meeting', scope);
    $('meeting-submit').disabled = state.pendingButtons.has('meeting-submit') || !authorized;
    const qwenStatus = state.native?.qwenModel?.status || 'unknown';
    const qwenUnsupported = qwenStatus === 'unsupported' || state.native?.qwenModel?.supportedArchitecture === false;
    text($('meeting-audio-help'), desktop && provider === 'apple_local' && state.native?.modelState === 'downloadable'
      ? '实时转写需要安装中文模型。创建后可前往设置安装。'
      : desktop && provider === 'qwen_local' && qwenUnsupported
      ? '当前设备不支持 Qwen3-ASR 本机模型，创建后可在设置中改选其他方式。'
      : desktop && provider === 'qwen_local' && (qwenStatus === 'downloading' || qwenStatus === 'verifying')
      ? 'Qwen3-ASR 本机高精度模型正在安装中，完成后即可开始收听。'
      : desktop && provider === 'qwen_local' && (qwenStatus === 'not_installed' || qwenStatus === 'error')
      ? '实时转写需要下载或导入 Qwen3-ASR 本机高精度模型。创建后可前往设置配置。'
      : `${input.help}${desktop && provider === 'apple_local' ? ' 音频由 Apple 在本机处理。' : desktop && provider === 'qwen_local' ? ' 音频由 Qwen3-ASR 在本机离线处理。' : ''}`);
    $('meeting-setup-warning').hidden = synthetic || Boolean(state.home?.capabilities?.model_enabled && state.home?.capabilities?.search_enabled);
    $('meeting-permissions-field').hidden = synthetic;
    $('meeting-research').disabled = !state.home?.capabilities?.model_enabled || !state.home?.capabilities?.search_enabled;
    text($('meeting-research-help'), `取消勾选可仅做语音转写。${requestLimitsText()}`);
  }
  async function playDemo(id) {
    await api(`/live/v2/meetings/${encodeURIComponent(id)}/demo`, {method:'POST', body:{}});
    if (id === state.meetingId) await refreshNow();
  }
  function updateImportForm() {
    const native = state.native;
    const file = native?.audioFile;
    const caps = state.home?.capabilities || {};
    if (file && state.importFileID !== file.id) {
      state.importFileID = file.id;
      if (!state.importTarget && !$('import-title').value) $('import-title').value = file.name.replace(/\.[^.]+$/, '').slice(0,120);
      speech.resetUpload('import');
    }
    text($('audio-file-name'), file?.name || '尚未选择音频');
    text($('audio-file-meta'), file ? `${audioTime(file.durationMS)} · ${(file.bytes / 1024 / 1024).toFixed(1)} MB` : 'WAV、M4A、MP3、AIFF、CAF、FLAC');
    const target = state.importTarget && state.snapshot?.meeting?.id === state.importTarget ? state.snapshot.meeting : null;
    const qwenStatus = native?.qwenModel?.status || 'unknown';
    const qwenInstalled = qwenStatus === 'installed';
    const qwenUnsupported = qwenStatus === 'unsupported' || native?.qwenModel?.supportedArchitecture === false;
    const qwenMutating = qwenStatus === 'downloading' || qwenStatus === 'verifying' || Boolean(native?.qwenModel?.verifyingProbe);
    const activeFileProvider = speech.activeProvider('file');
    const appleFileInstalled = native?.fileModelState === 'installed';
    const replacementProvider = (activeFileProvider === 'apple_local' && appleFileInstalled)
      ? 'apple_local'
      : (activeFileProvider === 'qwen_local' && qwenInstalled)
        ? 'qwen_local'
        : (qwenInstalled ? 'qwen_local' : 'apple_local');
    const importProvider = state.importReplacement ? replacementProvider : state.importResume ? target?.audio_import?.provider : null;
    const chosenProvider = importProvider || speech.activeProvider('file');
    const isAppleLocal = chosenProvider === 'apple_local';
    const isQwenLocal = chosenProvider === 'qwen_local';
    const scope = nativeAvailable() ? speech.scopeFor('file', ['file'], importProvider) : null;
    const authorized = speech.renderUpload('import', scope, target);
    const providerInfo = isAppleLocal ? 'Apple 在本机处理音频。' : isQwenLocal ? 'Qwen3-ASR 在本机离线处理音频。' : `将使用${speech.label(scope?.provider)}转写。`;
    text($('import-desktop-help'), !nativeAvailable() ? '请在桌面 App 中导入音频。' : isAppleLocal && native?.fileModelState === 'downloading'
      ? '中文模型正在安装，完成后即可导入。' : isAppleLocal && native?.fileModelState === 'downloadable'
      ? '首次使用 Apple 文件转写需安装中文模型。' : isAppleLocal && native?.fileModelState === 'unsupported'
      ? '当前系统不支持 Apple 文件转写。可在设置中选择其他服务。' : isQwenLocal && qwenUnsupported
      ? '当前设备非 Apple Silicon，暂不支持 Qwen3-ASR 本机推理。可在设置中选择其他服务。' : isQwenLocal && (qwenStatus === 'downloading' || qwenStatus === 'verifying')
      ? 'Qwen3-ASR 本机高精度模型正在下载或校验，完成后即可导入。' : isQwenLocal && qwenStatus === 'unknown'
      ? '正在检查 Qwen3-ASR 本机模型状态…' : isQwenLocal && !qwenInstalled
      ? '请先在语音转写设置中下载或导入 Qwen3-ASR 本机高精度模型。' : `${providerInfo} 支持不超过 2 GB、六小时的录音。`);
    $('import-install-model').hidden = !nativeAvailable() || !isAppleLocal || native?.fileModelState !== 'downloadable';
    $('import-install-model').disabled = !native?.ready || Boolean(native?.meetingId);
    $('choose-audio').hidden = Boolean(state.importRetry);
    $('choose-audio').disabled = !nativeAvailable() || !native?.ready || Boolean(native.meetingId) || Boolean(state.importRetry);
    $('import-model').disabled = !caps.model_enabled;
    $('import-search').disabled = !caps.search_enabled || !$('import-model').checked;
    if ($('import-model').disabled) $('import-model').checked = false;
    if ($('import-search').disabled) $('import-search').checked = false;
    text($('import-services-help'), caps.model_enabled && caps.search_enabled ? `取消勾选可仅做语音转写。${requestLimitsText()}` : '联网查证尚未启用，可先导入并转写。');
    const retry = state.importRetry;
    if (retry?.recording && file && file.id !== retry.previousFileId && !retry.selectedFileId) retry.selectedFileId = file.id;
    const waitingForOriginal = retry && (!file || retry.selectedFileId !== file.id);
    if (waitingForOriginal) text($('audio-file-name'), retry.recording ? '正在读取原会议录音…' : '未找到原会议录音');
    const chosenReady = !qwenMutating && (isAppleLocal
      ? native?.fileModelState === 'installed'
      : isQwenLocal
        ? qwenInstalled
        : (state.importResume ? Boolean(scope?.destination) : Boolean(native?.canImport)));
    $('import-submit').disabled = !file || waitingForOriginal || !native?.ready || Boolean(native.meetingId)
      || (state.importReplacement ? ((native.fileModelState !== 'installed' && !qwenInstalled) || qwenMutating) : (!chosenReady || !authorized))
      || state.pendingButtons.has('import-submit');
    const fileError = native?.audioFileError || '';
    if (state.nativeFileError !== fileError) {
      state.nativeFileError = fileError;
      text($('import-error'), fileError);
    }
  }
  function openImportDialog(target = '', retry = null, resume = false, replacing = false) {
    if (state.native?.meetingId) { notice('请先停止当前收听或导入，再导入另一份音频。'); return; }
    state.importTarget = target;
    state.importRetry = retry ? {previousFileId:state.native?.audioFile?.id, recording:retry.recording} : null;
    state.importResume = resume;
    state.importReplacement = replacing;
    state.importFileID = '';
    speech.resetUpload('import');
    text($('import-heading'), replacing ? '重新转写' : resume ? '继续导入会议音频' : '导入会议音频');
    text($('import-intro'), replacing ? '使用本机模型重新转写同一份录音，完成后重新核对变动的内容。' : resume
      ? '将使用原会议已保存的音频，从失败位置继续转写，已有转写和查证结果会保留。'
      : retry
        ? '会创建一场新会议并从头转写。旧会议的原音、已有转写与失败位置会保留。使用云端服务可能重复计费。'
        : '将录音转写为文字，并保存到会议。');
    $('import-title').value = target ? state.snapshot?.meeting?.title || '' : retry ? `${retry.title}（重新导入）`.slice(0,120) : '';
    $('import-model').checked = Boolean(state.home?.capabilities?.model_enabled);
    $('import-search').checked = Boolean(state.home?.capabilities?.model_enabled && state.home?.capabilities?.search_enabled);
    for (const id of ['import-model', 'import-search']) $(id).closest('label').hidden = replacing;
    $('import-title').readOnly = replacing;
    text($('import-error'), ''); updateImportForm();
    $('import-dialog').showModal();
    if (retry?.recording) nativePost('useMeetingAudio', retry.id, retry.recording.id);
    const resumeTarget = resume && target && state.snapshot?.meeting?.id === target ? state.snapshot.meeting : null;
    const resumeProvider = resume ? resumeTarget?.audio_import?.provider || null : null;
    void speech.refreshScope('file', ['file'], resumeProvider).catch(error => {
      if ($('import-dialog').open) text($('import-error'), error.message);
    });
  }
  function downloadMarkdown(content, filename) {
    const url = URL.createObjectURL(new Blob([content], {type:'text/markdown;charset=utf-8'}));
    const anchor = document.createElement('a'); anchor.href = url; anchor.download = filename;
    document.body.append(anchor); anchor.click(); anchor.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }
  for (const id of ['import-audio', 'library-import-audio', 'guide-import']) $(id).addEventListener('click', () => openImportDialog());
  $('choose-audio').addEventListener('click', () => { text($('import-error'), ''); nativePost('chooseAudioFile'); });
  $('import-install-model').addEventListener('click', () => nativePost('installModel'));
  $('import-model').addEventListener('change', updateImportForm);
  $('continue-import').addEventListener('click', () => {
    const meeting = state.snapshot?.meeting;
    if (!meeting?.audio_import) return;
    const recording = (meeting.recordings || []).find(row => row.source === 'file' && ['saved', 'partial'].includes(row.state));
    if (!recording) { notice('找不到已保存的原始音频，无法继续导入。'); return; }
    state.pendingButtons.add('continue-import'); updateImportForm();
    openImportDialog(meeting.id, {id:meeting.id, title:meeting.title, recording}, true);
    state.pendingButtons.delete('continue-import'); updateImportForm();
  });
  $('restart-import').addEventListener('click', () => {
    const meeting = state.snapshot?.meeting;
    if (!meeting?.audio_import) { openImportDialog(state.meetingId); return; }
    const recording = (meeting.recordings || []).find(row => row.source === 'file' && ['saved', 'partial'].includes(row.state));
    const canReplace = recording && meeting.audio_import.original_state === 'saved';
    openImportDialog(canReplace ? meeting.id : '', {id:meeting.id, title:meeting.title, recording}, false, canReplace);
  });
  $('import-upload-agree').addEventListener('change', updateImportForm);
  $('meeting-upload-agree').addEventListener('change', updateMeetingForm);
  $('speech-reload').addEventListener('click', () => { speech.reset(); loadServiceSettings(true); });
  $('import-form').addEventListener('submit', async event => {
    event.preventDefault();
    const file = state.native?.audioFile;
    const title = $('import-title').value.trim();
    if (!title || !file || $('import-submit').disabled) return;
    const sources = ['file'];
    const targetMeeting = state.importTarget && state.snapshot?.meeting?.id === state.importTarget ? state.snapshot.meeting : null;
    const importProvider = state.importResume ? targetMeeting?.audio_import?.provider : null;
    const approved = speech.scopeFor('file', sources, importProvider);
    state.pendingButtons.add('import-submit'); updateImportForm();
    text($('import-error'), '');
    let id = state.importTarget;
    let registered = state.snapshot?.meeting?.id === id ? state.snapshot.meeting : null;
    try {
      if (state.importReplacement || !id && file.digest) {
        const original = state.importReplacement ? {meeting_id:id} : await api(`/live/v2/audio-source/${file.digest}`);
        if (original.meeting_id) {
          const hasLocalFileModel = state.native?.fileModelState === 'installed' || state.native?.qwenModel?.status === 'installed';
          if (!hasLocalFileModel) throw new Error('这份录音已有会议。请安装本机中文模型或下载 Qwen3-ASR 本机高精度模型后重新转写。');
          if (!state.importReplacement && !window.confirm(`这份录音已在「${original.title}」。要在原会议重新转写吗？`)) return;
          if (!$('import-dialog').open || state.native?.audioFile?.id !== file.id || !await selectMeeting(original.meeting_id)) return;
          $('import-dialog').close();
          nativePost('retranscribeAudioFile', original.meeting_id, file.id);
          return;
        }
      }
      const scope = await speech.checkScope('file', sources, approved, importProvider);
      if (!$('import-dialog').open || state.native?.audioFile?.id !== file.id) return;
      if (!state.importResume) {
        if (!id) {
          const meeting = await api('/live/v2/meetings', {method:'POST', body:{title, data_scope:'real', input_kind:'audio_file',
            permissions:{model:$('import-model').checked, search:$('import-search').checked, auto_search:$('import-search').checked}}});
          id = meeting.id; state.importTarget = id; registered = meeting;
          state.home.meetings.unshift(meeting); renderMeetingOptions();
        } else {
          await api(`/live/v2/meetings/${id}/permissions`, {method:'POST', body:{model:$('import-model').checked, search:$('import-search').checked, auto_search:$('import-search').checked}});
        }
      }
      await speech.authorize(registered || {id}, scope);
      if (!await selectMeeting(id)) return;
      $('import-dialog').close();
      if (state.importResume) nativePost('resumeAudioImport', id, file.id);
      else nativePost('importAudioFile', id, file.id);
      notice(state.importResume ? '已开始从失败位置继续转写。' : '已建立音频会议，正在准备转写。');
      await refreshHome();
    } catch (error) { text($('import-error'), error.message); }
    finally { state.pendingButtons.delete('import-submit'); updateImportForm(); }
  });
  $('download-transcript').addEventListener('click', event => perform(event.currentTarget, async () => {
    const value = await api(`/live/v2/meetings/${encodeURIComponent(state.meetingId)}/transcript`);
    downloadMarkdown(value.content, value.filename);
  }));
  $('close-file-preview').addEventListener('click', () => { filePreviewRequest++; $('meeting-file-preview').hidden = true; });
  function openPermissions() {
    state.permissionTarget = state.meetingId;
    $('permissions-model').checked = Boolean(state.snapshot?.meeting?.permissions?.model);
    $('permissions-model').disabled = !state.home?.capabilities?.model_enabled;
    $('permissions-search').checked = Boolean(state.snapshot?.meeting?.permissions?.search);
    $('permissions-auto-search').checked = Boolean(state.snapshot?.meeting?.permissions?.auto_search);
    $('permissions-search').disabled = !state.home?.capabilities?.search_enabled || !$('permissions-model').checked;
    $('permissions-auto-search').disabled = $('permissions-search').disabled || !$('permissions-search').checked;
    text($('permissions-error'), ''); $('permissions-dialog').showModal();
  }
  $('authorize-research').addEventListener('click', openPermissions);
  $('permissions-model').addEventListener('change', () => {
    $('permissions-search').disabled = !state.home?.capabilities?.search_enabled || !$('permissions-model').checked;
    if ($('permissions-search').disabled) $('permissions-search').checked = false;
    updateAutoSearchPermission();
  });
  function updateAutoSearchPermission() {
    $('permissions-auto-search').disabled = $('permissions-search').disabled || !$('permissions-search').checked;
    if ($('permissions-auto-search').disabled) $('permissions-auto-search').checked = false;
  }
  $('permissions-search').addEventListener('change', updateAutoSearchPermission);
  $('permissions-form').addEventListener('submit', async event => {
    event.preventDefault(); const id = state.permissionTarget;
    if (!id || $('permissions-submit').disabled) return;
    $('permissions-submit').disabled = true;
    try {
      await api(`/live/v2/meetings/${id}/permissions`, {method:'POST', body:{model:$('permissions-model').checked, search:$('permissions-search').checked, auto_search:$('permissions-auto-search').checked}});
      $('permissions-dialog').close(); if (id === state.meetingId) await refreshNow();
      notice($('permissions-auto-search').checked ? '本场已允许自动识别问题、查证公开资料。' : '本场授权已保存。搜索前请逐条确认公开检索词。');
    } catch (error) { text($('permissions-error'), error.message); }
    finally { $('permissions-submit').disabled = false; }
  });
  async function tryDemo(button) {
    if (state.native?.meetingId) { notice('请先暂停当前会议的收听，再体验示例。'); return; }
    await perform(button, async () => {
      let meeting = (state.home?.meetings || []).find(item => item.state === 'active' && item.data_scope === 'synthetic' && item.title === '示例会议 · 工作流查证');
      if (!meeting) {
        meeting = await api('/live/v2/meetings', {method:'POST', body:{title:'示例会议 · 工作流查证', data_scope:'synthetic'}});
        state.home.meetings.unshift(meeting); renderMeetingOptions();
      }
      await selectMeeting(meeting.id);
      if (!(state.snapshot?.segments?.length || state.snapshot?.questions?.length)) await playDemo(meeting.id);
      await refreshHome();
      notice('示例已开始。先看转写，再打开“查证问题”查看生成的资料。');
    });
  }

  $('login-form').addEventListener('submit', async (event) => {
    event.preventDefault();
    if (nativeAvailable()) return;
    const token = $('access-code').value.trim();
    if (!token || $('login-submit').disabled) return;
    $('login-submit').disabled = true;
    text($('login-error'), '');
    try { await login(token); }
    finally { $('login-submit').disabled = false; }
  });
  $('meeting-select').addEventListener('change', (event) => selectMeeting(event.target.value));
  for (const id of ['new-meeting', 'library-new-meeting', 'empty-create', 'guide-start']) $(id).addEventListener('click', openMeetingDialog);
  for (const id of ['try-demo', 'guide-demo']) $(id).addEventListener('click', (event) => tryDemo(event.currentTarget));
  $('meeting-scope').addEventListener('change', updateMeetingForm);
  for (const id of ['meeting-audio-source', 'capture-source']) $(id).addEventListener('change', event => {
    nativePost('setAudioSource', null, null, event.target.value);
  });
  $('open-microphone-settings').addEventListener('click', () => nativePost('openMicrophoneSettings'));
  $('open-system-audio-settings').addEventListener('click', () => nativePost('openSystemAudioSettings'));
  const compactRail = window.matchMedia('(max-width:980px)');
  const mobileNavigation = window.matchMedia('(max-width:800px)');
  let preferredRail;
  try { preferredRail = localStorage.getItem('wb_rail'); } catch { /* Optional visual preference. */ }
  function updateRail() {
    const collapsed = preferredRail ? preferredRail === 'collapsed' : compactRail.matches;
    $('workspace').dataset.rail = collapsed ? 'collapsed' : 'expanded';
    const label = mobileNavigation.matches ? '关闭导航' : collapsed ? '展开侧栏' : '收起侧栏';
    $('rail-toggle').title = label;
    $('rail-toggle').setAttribute('aria-label', label);
    if (mobileNavigation.matches) $('rail-toggle').removeAttribute('aria-expanded');
    else $('rail-toggle').setAttribute('aria-expanded', String(!collapsed));
    text($('rail-toggle').querySelector('span'), label);
  }
  for (const link of document.querySelectorAll('.app-sidebar .brand, .app-sidebar [data-route], #new-meeting, #import-audio')) {
    link.title = link.textContent.trim(); link.setAttribute('aria-label', link.title);
  }
  updateRail(); compactRail.addEventListener('change', updateRail);
  mobileNavigation.addEventListener('change', updateRail);
  for (const button of document.querySelectorAll('.layout-switch [data-layout]')) {
    button.addEventListener('click', () => applyLayout(button.dataset.layout, true));
  }
  $('layout-preference').addEventListener('change', event => applyLayout(event.target.value, true));
  $('density-preference').addEventListener('change', event => applyDensity(event.target.value, true));
  for (const query of ['(min-width:1101px)', '(min-width:1201px)']) {
    window.matchMedia(query).addEventListener('change', syncMeetingPanels);
  }
  $('rail-toggle').addEventListener('click', () => {
    if (mobileNavigation.matches) {
      $('workspace').dataset.mobileNav = 'closed';
      $('toggle-navigation').setAttribute('aria-expanded', 'false');
      $('toggle-navigation').focus();
      return;
    }
    preferredRail = $('workspace').dataset.rail === 'collapsed' ? 'expanded' : 'collapsed';
    try { localStorage.setItem('wb_rail', preferredRail); } catch { /* In-memory preference remains active. */ }
    updateRail();
  });
  document.querySelectorAll('button[data-route]').forEach(button => button.addEventListener('click', () => setRoute(button.dataset.route)));
  $('back-library').addEventListener('click', () => {
    if (state.route === 'vera' && memory.returnToMeeting()) return;
    setRoute('meetings');
  });
  $('back-questions').addEventListener('click', () => {
    if (state.searchReturn) {
      state.searchReturn = false;
      setMeetingTab('search');
      renderFullMeetingSearch();
      $('meeting-search-heading').focus({preventScroll: true});
      return;
    }
    const from = state.returnNote;
    setMeetingTab(from ? 'transcript' : 'questions');
    if (!from) {
      const cards = $('question-list').querySelectorAll('[data-question-id]');
      const selected = [...cards].find(card => card.dataset.questionId === state.selectedQuestionId);
      (selected || $('queue-filters').querySelector('[aria-pressed="true"]'))?.focus();
      return;
    }
    transcriptViewport().scrollTop = from.scrollTop;
    const note = [...$('transcript-list').querySelectorAll('details[data-note-id]')].find(node => node.dataset.noteId === from.id);
    (note?.querySelector('summary') || $('transcript-list')).focus({preventScroll: true});
  });
  $('return-meeting').addEventListener('click', (event) => { if (event.currentTarget.dataset.meetingId) selectMeeting(event.currentTarget.dataset.meetingId); });
  $('background-recording-status').addEventListener('click', event => {
    const meetingId = event.currentTarget.dataset.meetingId;
    if (meetingId) selectMeeting(meetingId);
  });
  $('native-recovery-reload').addEventListener('click', () => nativePost('reloadWorkbench'));
  $('native-recovery-reconnect').addEventListener('click', () => nativePost('reconnectBackend'));
  $('native-recovery-copy').addEventListener('click', () => nativePost('copyDiagnostics'));
  for (const id of ['library-list', 'recent-meetings']) $(id).addEventListener('click', (event) => {
    const actions = event.target.closest('[data-manage-meeting]');
    if (actions) { showMeetingActions(actions); return; }
    const row = event.target.closest('[data-meeting-id]');
    if (row) selectMeeting(row.dataset.meetingId);
  });
  $('library-resume').addEventListener('click', event => {
    if (event.currentTarget.dataset.meetingId) selectMeeting(event.currentTarget.dataset.meetingId);
  });
  $('materials-catalog').addEventListener('click', event => {
    const button = event.target.closest('[data-material-scope]');
    if (button) switchMaterialScope(button.dataset.materialScope);
  });
  $('materials-scope').addEventListener('change', event => switchMaterialScope(event.currentTarget.value));
  for (const id of ['materials-meeting-filter', 'materials-status', 'materials-sort']) $(id).addEventListener('change', () => {
    materialShelf.limit = 40;
    $('materials-list').scrollTop = 0;
    renderMaterials();
    if (id === 'materials-sort') $('materials-list').querySelector('[aria-current="true"]')?.scrollIntoView({block:'nearest'});
  });
  $('materials-list').addEventListener('click', event => {
    const button = event.target.closest('button');
    if (!button) return;
    if (button.dataset.materialId) {
      materialShelf.id = button.dataset.materialId;
      materialShelf.listScroll = $('materials-list').scrollTop;
      materialShelf.reading = narrowMaterials.matches;
      renderMaterials();
      if (narrowMaterials.matches) $('material-preview-title').focus({preventScroll:true});
    } else if (button.id === 'materials-more') {
      const next = materialShelf.limit;
      materialShelf.limit += 40;
      renderMaterials();
      $('materials-list').querySelectorAll('[data-material-id]')[next]?.focus();
    } else if (button.id === 'materials-reset') {
      $('library-search').value = '';
      $('materials-meeting-filter').value = $('materials-status').value = 'all';
      searchMaterials('');
      $('library-search').focus();
    }
  });
  $('material-back').addEventListener('click', () => closeMaterialReading(true));
  $('material-source').addEventListener('click', () => {
    materialShelf.raw = !materialShelf.raw;
    updateMaterialSource();
  });
  $('material-open').addEventListener('click', () => {
    const record = state.home?.materials?.find(row => row.id === materialShelf.id);
    if (record) selectMeeting(record.meeting_id, record.question_id, 'document');
  });
  $('material-reload').addEventListener('click', () => {
    const record = state.home?.materials?.find(row => row.id === materialShelf.id);
    if (record) previewLibraryMaterial(record, true, state.home.meetings.find(meeting => meeting.id === record.meeting_id)?.title);
  });
  narrowMaterials.addEventListener('change', () => closeMaterialReading());
  $('meeting-actions-menu').addEventListener('toggle', event => {
    if (event.newState === 'closed') document.querySelectorAll('.meeting-row-actions[aria-expanded="true"]').forEach(button => button.setAttribute('aria-expanded', 'false'));
  });
  $('main').addEventListener('scroll', closeMeetingActions, {passive:true});
  window.addEventListener('resize', closeMeetingActions);
  $('rename-meeting-action').addEventListener('click', openRenameMeeting);
  $('delete-meeting-action').addEventListener('click', openDeleteMeeting);
  $('rename-meeting-form').addEventListener('submit', async event => {
    event.preventDefault(); const meeting = state.manageTarget;
    if (!meeting || $('rename-meeting-submit').disabled) return;
    const title = $('rename-meeting-title').value.trim();
    if (!title) { text($('rename-meeting-error'), '请输入会议名称。'); $('rename-meeting-title').focus(); return; }
    $('rename-meeting-submit').disabled = true; text($('rename-meeting-error'), '');
    try {
      const renamed = await api(`/live/v2/meetings/${encodeURIComponent(meeting.id)}`, {method:'PATCH', body:{title}});
      if (state.homeRequest) await state.homeRequest.catch(() => {});
      const row = state.home?.meetings.find(m => m.id === meeting.id);
      if (row) Object.assign(row, renamed);
      if (state.snapshot?.meeting.id === meeting.id) { Object.assign(state.snapshot.meeting, renamed); renderSnapshot(); }
      renderMeetingOptions(); renderLibrary(); $('rename-meeting-dialog').close();
      await refreshHome(); notice('会议名称已更新。');
    } catch (error) { text($('rename-meeting-error'), error.message); }
    finally { $('rename-meeting-submit').disabled = false; }
  });
  $('delete-meeting-form').addEventListener('submit', async event => {
    event.preventDefault(); const meeting = state.manageTarget;
    if (!meeting || !state.deletionReady || $('confirm-delete-meeting').disabled) return;
    $('confirm-delete-meeting').disabled = true; $('cancel-delete-meeting').disabled = true;
    text($('confirm-delete-meeting'), '正在删除…'); text($('delete-meeting-error'), '');
    try {
      if (state.native?.meetingId === meeting.id) await stopCaptureAndWait();
      await api(`/live/v2/meetings/${encodeURIComponent(meeting.id)}`, {method:'DELETE', body:{confirmation:meeting.id}});
      if (state.homeRequest) await state.homeRequest.catch(() => {});
      forgetMeeting(meeting.id); state.manageTarget = null; state.deletionReady = false;
      $('delete-meeting-dialog').close(); await refreshHome();
      notice('会议及其全部本机文件已删除。');
    } catch (error) { text($('delete-meeting-error'), error.message); await refreshHome(); }
    finally {
      $('confirm-delete-meeting').disabled = !state.deletionReady; $('cancel-delete-meeting').disabled = false;
      text($('confirm-delete-meeting'), '删除会议及全部文件');
    }
  });
  $('delete-meeting-dialog').addEventListener('cancel', event => {
    if ($('cancel-delete-meeting').disabled) event.preventDefault();
  });
  $('library-search').addEventListener('input', (event) => {
    if (state.route === 'meeting') { openMeetingSearch(); return; }
    if (state.route === 'materials') { if (!event.isComposing) searchMaterials(event.target.value); return; }
    state.search = event.target.value;
    if (state.route !== 'meetings') setRoute('meetings');
    renderLibrary();
  });
  $('library-search').addEventListener('compositionend', (event) => {
    if (state.route === 'materials') searchMaterials(event.target.value);
  });
  $('library-search').addEventListener('pointerdown', () => {
    if (document.activeElement !== $('library-search')) meetingSearch.previousFocus = document.activeElement;
  });
  $('library-search').addEventListener('focus', event => {
    if (event.relatedTarget && !event.relatedTarget.closest('.global-search, #meeting-search-popover')) meetingSearch.previousFocus = event.relatedTarget;
    openMeetingSearch();
  });
  // macOS WebKit can blur the input on mouse-down without focusing the button.
  // Keep the popover open until focus enters another control or an outside click occurs.
  document.addEventListener('focusin', closeMeetingSearchFromOutside);
  $('library-search').addEventListener('keydown', event => {
    if (event.key !== 'ArrowDown' || !$('meeting-search-popover').matches(':popover-open')) return;
    event.preventDefault();
    $('meeting-search-popover').querySelector('button')?.focus();
  });
  $('meeting-search-popover').addEventListener('keydown', event => {
    if (!['ArrowDown', 'ArrowUp'].includes(event.key)) return;
    const buttons = [...$('meeting-search-popover').querySelectorAll('button')];
    const index = buttons.indexOf(document.activeElement);
    if (index < 0) return;
    event.preventDefault();
    if (event.key === 'ArrowUp' && index === 0) $('library-search').focus();
    else buttons[(index + (event.key === 'ArrowDown' ? 1 : -1) + buttons.length) % buttons.length]?.focus();
  });
  $('search-library').addEventListener('click', () => {
    openFullMeetingSearch();
  });
  $('close-meeting-search').addEventListener('click', () => {
    state.searchReturn = false;
    setMeetingTab('transcript');
    $('transcript-heading').focus({preventScroll: true});
  });
  $('meeting-search-load-more').addEventListener('click', loadMoreMeetingSearch);
  $('meeting-search-filters').addEventListener('click', event => {
    const button = event.target.closest('[data-search-filter]');
    if (!button || !meetingSearch.full) return;
    meetingSearch.full.filter = button.dataset.searchFilter;
    renderFullMeetingSearch();
  });
  window.addEventListener('resize', () => {
    if ($('meeting-search-popover').matches(':popover-open')) positionMeetingSearch();
  });
  $('view-original').addEventListener('click', () => {
    const proof = $('answer-content').querySelector('.original-evidence');
    setDetailTab(proof ? 'answer' : 'sources');
    const target = proof || $('source-list');
    target.tabIndex = -1;
    target.focus({preventScroll: true});
    target.scrollIntoView({block: 'start'});
  });
  document.querySelectorAll('[data-filter]').forEach(button => button.addEventListener('click', () => {
    state.filter = button.dataset.filter;
    document.querySelectorAll('[data-filter]').forEach(node => node.setAttribute('aria-pressed', String(node === button)));
    renderLibrary();
  }));
  $('library-sort').addEventListener('click', () => { state.descending = !state.descending; renderLibrary(); });
  $('toggle-navigation').addEventListener('click', () => {
    const open = $('workspace').dataset.mobileNav !== 'open';
    $('workspace').dataset.mobileNav = open ? 'open' : 'closed';
    $('toggle-navigation').setAttribute('aria-expanded', String(open));
  });
  $('main').addEventListener('click', () => { $('workspace').dataset.mobileNav = 'closed'; $('toggle-navigation').setAttribute('aria-expanded', 'false'); });
  $('start-listening').addEventListener('click', event => perform(event.currentTarget, async () => {
    const liveProvider = speech.activeProvider('live');
    if (liveProvider === 'apple_local' && state.native?.modelState === 'downloadable') {
      openPreference('audio'); notice('请先安装中文识别模型，完成后返回当前会议。'); return;
    }
    const qwenStatus = state.native?.qwenModel?.status || 'unknown';
    const qwenUnsupported = qwenStatus === 'unsupported' || state.native?.qwenModel?.supportedArchitecture === false;
    if (liveProvider === 'qwen_local' && qwenStatus !== 'installed') {
      if (qwenStatus === 'unknown') { nativePost('checkQwenModel'); notice('正在检查本机高精度模型状态，请稍候再试。'); return; }
      openPreference('audio');
      notice(qwenUnsupported ? '当前设备不支持 Qwen3-ASR 本机模型，请在语音转写设置中改选其他方式。'
        : (qwenStatus === 'downloading' || qwenStatus === 'verifying') ? 'Qwen3-ASR 本机高精度模型正在安装中，可在语音转写设置查看进度。'
        : '请先在语音转写设置中下载或导入 Qwen3-ASR 本机高精度模型。');
      return;
    }
    if (!state.native?.canStart) return;
    const meeting = state.snapshot?.meeting;
    if (!meeting || meeting.state !== 'active') return;
    const mode = $('capture-source').value;
    const scope = await speech.refreshScope('live', audioInputs[mode].sources);
    if (meeting.id !== state.meetingId || mode !== $('capture-source').value) return;
    speech.confirmLive(meeting, scope, () => nativePost('startCapture', meeting.id, null, mode));
  }));
  $('stop-listening').addEventListener('click', () => nativePost('stopCapture', state.meetingId));
  $('check-model').addEventListener('click', () => nativePost('checkModel'));
  $('install-model').addEventListener('click', () => nativePost('installModel'));
  $('install-qwen-model').addEventListener('click', () => nativePost('installQwenModel'));
  $('import-qwen-model').addEventListener('click', () => nativePost('importCachedQwenModel'));
  $('cancel-qwen-download').addEventListener('click', () => nativePost('cancelQwenDownload'));
  $('verify-qwen-model').addEventListener('click', () => nativePost('verifyQwenModel'));
  $('remove-qwen-model').addEventListener('click', () => nativePost('removeQwenModel'));
  window.addEventListener('zsjh-speech-settings-changed', () => { void loadServiceSettings(true); void refreshHome(); });
  $('reload-service-settings').addEventListener('click', () => { loadServiceSettings(true); loadStorageSettings(true); });
  $('service-settings-form').addEventListener('input', editedServiceSettings);
  $('service-settings-form').addEventListener('change', editedServiceSettings);
  $('service-model-provider').addEventListener('change', () => {
    const provider = $('service-model-provider').value;
    const saved = modelProfiles().find(m => m.provider === provider && (provider !== 'deepseek' || officialDeepSeek(m.base_url)));
    fillModelFields(saved || modelDefaults(provider));
    if (provider === 'deepseek' && $('service-search-provider').value === 'deepseek' && state.serviceSettings.search.use_model_key) {
      $('service-search-shared-key').checked = true;
    }
    renderProviderSettings();
  });
  $('service-deepseek-model').addEventListener('change', () => {
    const name = $('service-deepseek-model').value;
    const saved = matchingModelProfile('deepseek', deepSeekURL, name);
    if (saved && !$('service-model-key').value && !state.clearModelKey) fillModelFields(saved);
    else $('service-model-name').value = name;
  });
  $('service-model-profile').addEventListener('change', event => {
    const selected = event.target.value;
    fillModelFields(selected === '' ? modelDefaults('openai_compatible') : modelProfiles()[Number(selected)]);
  });
  function syncCustomSelection() {
    const matched = matchingModelProfile('openai_compatible', $('service-model-url').value, $('service-model-name').value.trim());
    $('service-model-profile').value = matched ? String(modelProfiles().indexOf(matched)) : '';
  }
  $('service-model-name').addEventListener('input', syncCustomSelection);
  $('service-model-url').addEventListener('input', () => {
    $('service-model-key').value = '';
    syncCustomSelection();
  });
  $('service-search-provider').addEventListener('change', () => {
    $('service-search-key').value = ''; state.clearSearchKey = false;
    const tavily = $('service-search-provider').value === 'tavily';
    const field = $('service-search-url');
    if (['https://api.deepseek.com', 'https://api.tavily.com', ''].includes(field.value.replace(/\/$/, ''))) field.value = tavily ? 'https://api.tavily.com' : 'https://api.deepseek.com';
    $('service-search-shared-key').checked = false;
    renderProviderSettings();
  });
  for (const kind of ['model', 'search']) {
    $(`service-${kind}-key`).addEventListener('input', () => {
      if (kind === 'model') state.clearModelKey = false; else state.clearSearchKey = false;
      renderProviderSettings();
    });
    $(`clear-${kind}-key`).addEventListener('click', () => {
      if (kind === 'model') state.clearModelKey = true; else state.clearSearchKey = true;
      $(`service-${kind}-key`).value = '';
      editedServiceSettings();
    });
    $(`test-${kind}-service`).addEventListener('click', () => testService(kind));
  }
  $('keep-original-caf').addEventListener('change', async event => {
    if (!state.serviceSettings || state.settingsBusy) return;
    const token = state.token, enabled = event.target.checked;
    state.settingsBusy = true; renderProviderSettings();
    try {
      const result = await api('/live/v2/settings/archive', {method:'PUT', body:{revision:state.serviceSettings.revision, keep_original_caf:enabled}});
      if (token !== state.token) return;
      Object.assign(state.serviceSettings, result);
      providerMessage('archive-result', '归档设置已保存，下次收听时生效。', 'success');
    } catch (error) {
      if (token === state.token) { $('keep-original-caf').checked = state.serviceSettings.keep_original_caf; providerMessage('archive-result', error.message, 'error'); }
    } finally { if (token === state.token) { state.settingsBusy = false; renderProviderSettings(); } }
  });
  $('service-settings-form').addEventListener('submit', async event => {
    event.preventDefault();
    if (!state.serviceSettings || state.settingsBusy) return;
    const payload = serviceSettingsBody();
    const token = state.token;
    state.settingsBusy = true;
    providerMessage('service-settings-result', '正在保存…');
    renderProviderSettings();
    try {
      const result = await api('/live/v2/settings', {method: 'PUT', body: payload});
      if (state.token !== token) return;
      fillServiceSettings(result);
      state.home.capabilities = result.capabilities;
      renderCapabilities();
      const incomplete = result.capabilities.model_enabled && result.capabilities.search_enabled ? '' : '，尚未配置的服务可稍后补充';
      providerMessage('service-settings-result', `模型与搜索设置已保存${incomplete}。`, 'success');
      await refreshHome();
    } catch (error) {
      if (state.token === token) providerMessage('service-settings-result', error.message, 'error');
    } finally { state.settingsBusy = false; renderProviderSettings(); }
  });
  $('settings-open-folder').addEventListener('click', () => nativePost('openOutput'));
  $('settings-choose-folder').addEventListener('click', () => nativePost('chooseOutputDirectory'));
  window.addEventListener('zsjh-storage-changed', () => loadStorageSettings(true));
  $('theme-preference').addEventListener('change', event => {
    applyTheme(event.target.value);
    try { localStorage.setItem('wb_theme', themePreference); } catch { /* Native preferences are persisted by the host. */ }
    if (nativeAvailable()) nativePost('setThemePreference', null, null, null, themePreference);
  });
  $('open-meeting-folder').addEventListener('click', openMeetingFolder);
  $('open-files-folder').addEventListener('click', openMeetingFolder);
  $('check-updates').addEventListener('click', () => nativePost('checkForUpdates'));
  $('open-update-release').addEventListener('click', () => nativePost('openUpdateRelease'));
  $('install-update').addEventListener('click', () => {
    if (!$('install-update').disabled) nativePost('installUpdate');
  });
  $('speech-gap-add-text').addEventListener('click', () => {
    if ($('transcript-input').disabled) return;
    setMeetingTab('transcript');
    $('transcript-input').focus();
  });
  window.addEventListener('zsjh-native-state', (event) => {
    state.native = event.detail;
    $('main').inert = state.native?.updates?.state === 'installing';
    if (themeValues.has(state.native?.themePreference)) applyTheme(state.native.themePreference);
    if (layoutValues.has(state.native?.layoutPreference) && state.native.layoutPreference !== layoutPreference) applyLayout(state.native.layoutPreference);
    if (densityValues.has(state.native?.densityPreference) && state.native.densityPreference !== densityPreference) applyDensity(state.native.densityPreference);
    renderSpeechRuntime(); renderSettings(); renderRecent(); renderNativeRecovery();
  });
  window.addEventListener('zsjh-show-recording', ({detail: meetingId}) => {
    if (!nativeAvailable() || typeof meetingId !== 'string' || !meetingId) return;
    if (workbenchReady) selectMeeting(meetingId);
    else pendingRecordingMeetingId = meetingId;
  });
  window.addEventListener('popstate', () => { if (state.token) readRoute(); });
  window.addEventListener('hashchange', () => { if (state.token) readRoute(); });
  document.querySelectorAll('[data-close-dialog]').forEach((button) => button.addEventListener('click', () => $(button.dataset.closeDialog).close()));
  $('meeting-form').addEventListener('submit', async (event) => {
    event.preventDefault();
    const title = $('meeting-title').value.trim();
    if (!title || $('meeting-submit').disabled) return;
    state.pendingButtons.add('meeting-submit');
    $('meeting-submit').disabled = true;
    text($('meeting-error'), '');
    try {
      const scope = $('meeting-scope').value;
      const audioSource = $('meeting-audio-source').value;
      const autoStart = scope === 'real' && nativeAvailable() && state.native?.canStart;
      const sources = audioInputs[audioSource].sources;
      const approved = autoStart ? speech.scope('live', sources) : null;
      const upload = autoStart ? await speech.checkScope('live', sources, approved) : null;
      if (!$('meeting-dialog').open || audioSource !== $('meeting-audio-source').value) return;
      const research = scope === 'real' && !$('meeting-research').disabled && $('meeting-research').checked;
      const meeting = await api('/live/v2/meetings', {method: 'POST', body: {title, data_scope: scope,
        permissions:{model:research, search:research, auto_search:research}}});
      state.home.meetings = [meeting, ...(state.home.meetings || [])];
      renderMeetingOptions();
      $('meeting-dialog').close();
      if (!await selectMeeting(meeting.id)) return;
      if (scope === 'synthetic') await playDemo(meeting.id);
      else if (autoStart) {
        await speech.authorize(meeting, upload);
        if (meeting.id === state.meetingId) nativePost('startCapture', meeting.id, null, audioSource);
      } else notice('会议已创建。请按页面提示开始收听，或手动补充讨论。');
      await refreshHome();
    } catch (error) {
      if ($('meeting-dialog').open) text($('meeting-error'), error.message);
      else notice(`会议已创建。${error.message}`, true);
    } finally { state.pendingButtons.delete('meeting-submit'); updateMeetingForm(); }
  });
  $('transcript-form').addEventListener('submit', async (event) => {
    event.preventDefault();
    const content = $('transcript-input').value.trim();
    const id = state.meetingId;
    if (!content || !id) return;
    await perform($('transcript-submit'), async () => {
      await api(`/live/v2/meetings/${encodeURIComponent(id)}/utterances`, {method: 'POST', body: {event_id: crypto.randomUUID(), segment_id: crypto.randomUUID(), text: content, revision: 1}});
      if (id === state.meetingId) {
        if ($('transcript-input').value.trim() === content) $('transcript-input').value = '';
        await refreshNow();
      }
    });
  });
  $('queue-filters').addEventListener('click', event => {
    const btn = event.target.closest('button[data-queue-filter]');
    if (!btn) return;
    state.queueFilter = btn.dataset.queueFilter;
    renderQuestions(state.snapshot?.questions || []);
    $('question-list').scrollTop = 0;
  });
  $('follow-transcript').addEventListener('change', () => {
    if (!$('follow-transcript').checked) return;
    state.transcriptNavigationSequence += 1;
    if (state.transcriptHistory) { state.transcriptHistory = null; renderTranscripts(state.snapshot?.segments || [], true); }
    const viewport = transcriptViewport(); viewport.scrollTop = viewport.scrollHeight;
  });
  $('older-transcript').addEventListener('click', () => earlierTranscripts());
  $('latest-transcript').addEventListener('click', () => {
    state.transcriptNavigationSequence += 1;
    $('follow-transcript').checked = true;
    state.transcriptHistory = null;
    renderTranscripts(state.snapshot?.segments || [], true);
    $('transcript-list').focus({preventScroll:true});
    const viewport = transcriptViewport(); viewport.scrollTop = viewport.scrollHeight;
  });
  $('transcript-list').addEventListener('click', (event) => {
    const button = event.target.closest(wideMeeting() ? '.note-full, .transcript-note > summary' : '.note-full');
    if (!button) return;
    const id = button.closest('[data-note-id]').dataset.noteId;
    state.returnNote = {id, scrollTop: transcriptViewport().scrollTop};
    openQuestionDetail(id);
  });
  $('locate-question').addEventListener('click', async (event) => {
    const button = event.currentTarget, mid = state.meetingId, id = state.selectedQuestionId;
    const initial = selectedQuestion(), ref = initial?.anchor_ref || initial?.source_refs?.[0];
    if (!ref?.segment_id) return;
    const current = () => {
      const q = selectedQuestion(), anchor = q?.anchor_ref || q?.source_refs?.[0];
      return state.route === 'meeting' && state.meetingId === mid && q?.id === id && q.version === initial.version && !q.basis_stale && q.state !== 'superseded' && anchor?.segment_id === ref.segment_id && anchor.revision === ref.revision && $('work-grid').dataset.mobilePanel === 'results';
    };
    // A note exists only on the exact final segment and revision referenced by this question.
    const find = () => [...$('transcript-list').querySelectorAll('[data-note-id]')].find(n => n.dataset.noteId === id)?.closest('[data-segment-id]');
    button.disabled = true;
    try {
      for (let i = 0; i < 10 && current() && !find() && transcriptPage()?.has_more; i++) {
        const before = transcriptPage().next_before;
        await earlierTranscripts(false);
        if (before === transcriptPage()?.next_before) break;
      }
      if (!current()) return;
      const row = find();
      if (!row) { notice(transcriptPage()?.has_more ? '当前已加载的发言中没有这条依据，可再次定位以继续向前查找。' : '未找到对应修订的原始发言。'); return; }
      if (wideMeeting() && $('work-grid').dataset.layoutMode === 'triple') { $('work-grid').dataset.leftPane = 'transcript'; $('meeting-files-panel').hidden = true; }
      else setMeetingTab('transcript');
      $('follow-transcript').checked = false;
      row.tabIndex = -1; row.focus({preventScroll:true}); row.scrollIntoView({block:'nearest'});
    } finally { button.disabled = false; }
  });
  $('question-list').addEventListener('click', (event) => {
    const button = event.target.closest('[data-question-id]');
    if (!button) return;
    state.returnNote = null;
    openQuestionDetail(button.dataset.questionId);
  });
  function openQuestionDetail(id) {
    state.selectedQuestionId = id;
    state.detailTab = 'answer';
    state.detailSignature = '';
    document.querySelector('.detail-body').scrollTop = 0;
    renderQuestions(state.snapshot?.questions || []);
    renderDetail();
    setMeetingTab('results');
    $('question-title').tabIndex = -1;
    $('question-title').focus({preventScroll: true});
  }
  document.querySelectorAll('button[data-meeting-tab]').forEach((button) => button.addEventListener('click', () => setMeetingTab(button.dataset.meetingTab)));
  document.querySelectorAll('[data-detail]').forEach((button) => button.addEventListener('click', () => setDetailTab(button.dataset.detail, true)));
  function openManualQuestion(draft = '') {
    if (state.snapshot?.meeting?.state !== 'active') return;
    state.dialogQuestion = null;
    $('question-form').reset();
    text($('question-dialog-heading'), '添加查证问题');
    text($('question-submit'), '开始查证');
    text($('question-dialog-context'), state.snapshot?.meeting?.data_scope === 'real' ? '问题会加入查证队列。未启用联网服务时，页面会保留待处理状态。' : '示例会议使用合成资料演示查证流程。');
    $('new-query-wrap').hidden = state.snapshot?.meeting?.data_scope !== 'real';
    text($('question-dialog-error'), '');
    $('question-input').value = draft.slice(0, $('question-input').maxLength);
    if (draft.length > $('question-input').maxLength) text($('question-dialog-error'), '已带入前 300 字，请确认或缩短问题。');
    $('question-dialog').showModal();
    $('question-input').focus();
  }
  $('new-question').addEventListener('click', () => {
    if (state.home?.member?.role === 'owner') memory.openAsk($('new-question'));
    else openManualQuestion();
  });
  $('compose-question').addEventListener('click', () => {
    const draft = $('transcript-input').value.trim();
    if (state.home?.member?.role === 'owner') memory.openAsk($('compose-question'), draft);
    else openManualQuestion(draft);
  });
  $('edit-question').addEventListener('click', () => {
    const question = selectedQuestion();
    if (!question) return;
    state.dialogQuestion = {id: question.id, version: question.version, meetingId: state.meetingId};
    $('question-input').value = question.title;
    text($('question-dialog-heading'), '修改问题范围');
    text($('question-submit'), '保存新版本');
    const isReal = state.snapshot?.meeting?.data_scope === 'real';
    const autoSearch = Boolean(state.snapshot?.meeting?.permissions?.auto_search);
    $('new-query-wrap').hidden = !isReal;
    $('new-public-query').value = isReal ? (question.public_query || '') : '';
    $('new-force-web').checked = isReal && Boolean(question.web_search_requested);
    text($('question-dialog-context'), `基于版本 ${question.version} 修改，保存后按新范围重新研究。${isReal ? (autoSearch ? '可同时修改公开检索词；留空时将尝试自动生成，无法安全生成时再由你补充。' : '请同时确认公开检索词，留空将转为待补检索词。') : ''}`);
    text($('question-dialog-error'), '');
    $('question-dialog').showModal();
    $('question-input').focus();
  });
  $('question-form').addEventListener('submit', async (event) => {
    event.preventDefault();
    const title = $('question-input').value.trim();
    const meetingId = state.dialogQuestion?.meetingId || state.meetingId;
    if (!title || !meetingId || $('question-submit').disabled) return;
    const editing = state.dialogQuestion;
    $('question-submit').disabled = true;
    text($('question-dialog-error'), '');
    try {
      const query = $('new-query-wrap').hidden ? '' : $('new-public-query').value.trim();
      const forceWeb = !$('new-query-wrap').hidden && $('new-force-web').checked;
      if (forceWeb && !query) throw new Error('请填写允许发往搜索服务的公开检索词。');
      const question = editing
        ? await api(`/live/v2/questions/${encodeURIComponent(editing.id)}`, {method: 'PATCH', body: {expected_version: editing.version, title, public_query: query, web_search_requested: forceWeb}})
        : await api(`/live/v2/meetings/${encodeURIComponent(meetingId)}/questions`, {method: 'POST', body: {title, public_query: query, web_search_requested: forceWeb}});
      $('question-dialog').close();
      if (meetingId === state.meetingId) {
        state.selectedQuestionId = question.id;
        state.detailTab = 'answer';
        state.detailSignature = '';
        await refreshNow();
        setMeetingTab('results');
      }
    } catch (error) {
      text($('question-dialog-error'), error.status === 409 ? '问题已发生变化。请关闭此窗口，查看最新版本后重新修改。' : error.message);
      if (error.status === 409) await refreshNow();
    } finally { $('question-submit').disabled = false; }
  });
  for (const action of ['approve', 'prioritize', 'retry', 'cancel']) $(`${action}-question`).addEventListener('click', (event) => {
    if (action === 'approve' && state.snapshot?.meeting?.data_scope === 'real' && !selectedQuestion()?.public_query) openQueryDialog();
    else questionAction(action, event.currentTarget);
  });
  $('set-public-query').addEventListener('click', openQueryDialog);
  $('search-query-form').addEventListener('submit', async (event) => {
    event.preventDefault();
    const editing = state.queryQuestion;
    const query = $('public-query-input').value.trim();
    if (!editing || !query || $('search-query-submit').disabled) return;
    $('search-query-submit').disabled = true;
    text($('search-query-error'), '');
    try {
      await api(`/live/v2/questions/${encodeURIComponent(editing.id)}/actions`, {method: 'POST', body: {action: 'approve', expected_version: editing.version, public_query: query, web_search_requested: true}});
      $('search-query-dialog').close();
      if (editing.meetingId === state.meetingId) await refreshNow();
    } catch (error) {
      text($('search-query-error'), error.status === 409 ? `问题状态已变化，请核对后重试。${error.message}` : error.message);
      if (error.status === 409) await refreshNow();
    } finally { $('search-query-submit').disabled = false; }
  });
  $('research-control').addEventListener('click', (event) => meetingControl(state.snapshot?.meeting?.research_paused ? 'resume_research' : 'pause_research', event.currentTarget));
  $('retry-coordinator').addEventListener('click', (event) => meetingControl('retry_coordinator', event.currentTarget));
  $('show-meeting-info').addEventListener('click', () => $('meeting-info-dialog').showModal());
  $('show-activity').addEventListener('click', () => $('activity-dialog').showModal());
  $('end-meeting').addEventListener('click', () => {
    state.endTarget = state.meetingId;
    const unfinished = (state.snapshot?.questions || []).filter(q => activeStates.has(q.state)).length;
    const pending = Math.max(0, state.snapshot?.automation_progress?.pending || 0);
    text($('end-description'), `停止收听并保存原音和转写。可能缺失的转写会标出对应录音时间。${pending ? `还有 ${pending} 段转写未完成问题识别。` : ''}${unfinished ? `还有 ${unfinished} 个未完成的查证问题。` : ''}问题识别与未完成查证会暂停；会后点击“恢复自动查证”继续，已有问题也可逐条重试。`);
    text($('end-error'), '');
    $('end-dialog').showModal();
  });
  $('end-form').addEventListener('submit', async (event) => {
    event.preventDefault();
    const id = state.endTarget;
    if (!id || $('confirm-end').disabled) return;
    $('confirm-end').disabled = true;
    text($('end-error'), '');
    try {
      if (state.native?.meetingId === id) await stopCaptureAndWait();
      const archived = await api(`/live/v2/meetings/${encodeURIComponent(id)}/controls`, {method:'POST', body:{action:'end'}});
      $('end-dialog').close();
      if (state.meetingId === id) await refreshNow();
      await refreshHome();
      setMeetingTab('files');
      const failed = Object.values(archived.base_files || {}).some(f => f.state === 'save_failed');
      const gaps = Object.values(archived.capture_epochs || {}).some(epoch => epoch.state === 'with_gaps');
      notice(failed ? '会议已结束，部分文件未能保存。请在会议文件中重新保存。'
        : gaps ? '会议已结束。可在会议文件中查看各音源的录音和转写状态。' : '会议已结束。可在会议文件中查看保存状态。', failed);
    } catch (error) { text($('end-error'), error.message); }
    finally { $('confirm-end').disabled = false; }
  });
  $('switch-form').addEventListener('submit', async (event) => {
    event.preventDefault();
    const target = state.switchTarget;
    if (!target || $('confirm-switch').disabled) return;
    $('confirm-switch').disabled = true;
    try {
      await stopCaptureAndWait();
      state.switchTarget = null;
      $('switch-dialog').close();
      await selectMeeting(target.id, target.questionId, target.tab, true, target.afterSwitch);
      notice('已暂停上一场会议的收听。');
    } catch (error) { text($('switch-error'), error.message); }
    finally { $('confirm-switch').disabled = false; }
  });
  $('switch-dialog').addEventListener('close', () => {
    if (state.switchTarget) {
      state.switchTarget = null;
      const hash = state.route === 'meeting' ? meetingHash() : `#${state.route}`;
      history.replaceState(null, '', hash);
    }
  });
  document.addEventListener('click', (event) => {
    closeMeetingSearchFromOutside(event);
    for (const menu of document.querySelectorAll('.session-menu, .meeting-more')) {
      if (!menu.contains(event.target) || menu.matches('.meeting-more') && event.target.closest('button')) menu.open = false;
    }
  });
  document.addEventListener('keydown', (event) => {
    if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 'k' && !document.querySelector('dialog[open]')) {
      event.preventDefault();
      if (document.activeElement !== $('library-search')) meetingSearch.previousFocus = document.activeElement;
      $('library-search').focus(); $('library-search').select();
    }
    if (event.key === 'Escape') {
      if ($('meeting-search-popover').matches(':popover-open')) {
        event.preventDefault();
        closeMeetingSearch(true);
        return;
      }
      for (const menu of document.querySelectorAll('.meeting-more[open], .session-menu[open]')) { menu.open = false; menu.querySelector('summary')?.focus(); }
      $('workspace').dataset.mobileNav = 'closed';
      $('toggle-navigation').setAttribute('aria-expanded', 'false');
    }
  });
  $('run-demo').addEventListener('click', (event) => {
    const id = state.meetingId;
    perform(event.currentTarget, async () => {
      await playDemo(id);
      notice('示例流程已开始。打开“查证问题”查看生成的资料。');
    });
  });
  $('download-document').addEventListener('click', (event) => {
    const question = selectedQuestion();
    if (!question || !artifactID(question)) return;
    perform(event.currentTarget, async () => {
      const artifact = await getArtifact(question, true);
      const blob = new Blob([artifact.content || ''], {type: 'text/markdown;charset=utf-8'});
      const objectURL = URL.createObjectURL(blob);
      const anchor = document.createElement('a');
      anchor.href = objectURL;
      const basename = (artifact.path || '').split(/[\\/]/).pop();
      anchor.download = (basename || `${question.title || '研究回答'}.md`).replace(/[<>:"/\\|?*\x00-\x1f]/g, '_').slice(0, 180);
      document.body.append(anchor);
      anchor.click();
      anchor.remove();
      setTimeout(() => URL.revokeObjectURL(objectURL), 1000);
    });
  });
  document.addEventListener('visibilitychange', () => { if (!document.hidden) { refresh(); refreshHome(); if (nativeAvailable()) nativePost('requestState'); } });
  new ResizeObserver(() => {
    $('meeting-view').style.setProperty('--meeting-toolbar-height', `${document.querySelector('.meeting-toolbar').offsetHeight + 12}px`);
  }).observe(document.querySelector('.meeting-toolbar'));
  window.addEventListener('zsjh-meeting-dirty', event => {
    const targetId = event?.detail?.meetingId;
    if (!document.hidden && state.meetingId && (!targetId || targetId === state.meetingId)) {
      scheduleFastRefresh(55);
    }
  });
  setInterval(() => {
    if (!document.hidden && isRealtimeHotPipeline() && Date.now() - state.lastSnapshotPollAt >= 280) {
      void refresh();
    }
  }, 320);
  setInterval(() => {
    if (!document.hidden) {
      renderMeetingClock();
      renderResearchClock();
      if (isMeetingBusy() || Date.now() - state.lastSnapshotPollAt >= 5000) refresh();
    }
  }, 1000);
  setInterval(() => { if (!document.hidden) refreshHome(); }, 5000);
  if (nativeAvailable()) {
    const access = window.__ZSJH_WORKBENCH_ACCESS__;
    delete window.__ZSJH_WORKBENCH_ACCESS__;
    if (typeof access === 'string' && access) {
      login(access).catch(() => { if (state.token) logout(false); });
    } else {
      nativePost('workbenchConnectionFailed');
    }
  } else {
    $('login').hidden = false;
    let saved = '';
    try { saved = sessionStorage.getItem('wb_access') || ''; } catch { /* Session storage is optional. */ }
    if (saved) login(saved).catch((error) => { logout(false); text($('login-error'), error.message); });
  }
})();
