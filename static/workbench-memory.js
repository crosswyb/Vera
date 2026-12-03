/* Workbench controls for Ask and meeting memory. */
'use strict';

window.createWorkbenchMemory = ({api, state, $, element, text, date, transcriptStamp, notice,
  locateCitation, openTranscriptSource, openSummarySource, openManualResearch, openPreference, openPermissions,
  refreshMeeting, setRoute}) => {
  const conversations = new Set();
  const lastByEntry = new Map();
  const clearing = new Set();
  const veraPage = $('vera-view');
  const picker = window.createAskModelPicker({root:$('ask-model-picker'), trigger:$('ask-model-button'), api,
    onChange:() => { if (openConversation) syncAskControls(openConversation); }});
  const narrow = window.matchMedia('(max-width: 760px)');
  const syncSessions = () => { $('ask-sessions').open = !narrow.matches; };
  narrow.addEventListener('change', syncSessions);
  syncSessions();
  const feedbackDialog = $('memory-feedback-dialog');
  const askPath = '/live/v2/ask';
  const settingsPath = '/live/v2/settings/memory';
  let openConversation = null;
  let entryMeeting = null;
  let history = [];
  let historyRequest = null;
  let historyRefreshQueued = false;
  let feedback = null;
  let settings = {};

  const owner = () => state.home?.member?.role === 'owner';
  const sessionPath = id => `${askPath}/session/${encodeURIComponent(id)}`;
  const section = (node, ...items) => node.replaceChildren(...items);
  const result = (id, message, error = false) => {
    text($(id), message);
    $(id).dataset.state = error ? 'error' : '';
  };
  function action(label, run, className = '') {
    const button = element('button', className, label);
    button.type = 'button';
    button.addEventListener('click', run);
    return button;
  }
  function meetingDate(value) {
    return date(value)?.toLocaleDateString('zh-CN', {year:'numeric', month:'long', day:'numeric'}) || '';
  }
  function modelName(recipient) {
    return [recipient?.name, recipient?.base_url].filter(Boolean).join(' · ');
  }
  function meetingLabel(meeting) {
    return [meeting.title, meetingDate(meeting.created_at)].filter(Boolean).join(' · ');
  }
  const business = createBusinessMemory({api, state, $, element, text, transcriptStamp, openTranscriptSource, openSummarySource,
    owner, section, result, action, modelName, meetingDate, meetingLabel, notice, refreshMeeting, refreshHistory});
  function current(conversation) {
    return conversations.has(conversation) && conversation.authGeneration === state.authGeneration;
  }
  function visible(conversation) {
    return openConversation === conversation && !veraPage.hidden && current(conversation);
  }
  function canDisplay(conversation) {
    return visible(conversation) && !document.hidden && !document.querySelector('dialog[open]');
  }
  function meetingEntryAvailable() {
    const meeting = state.snapshot?.meeting;
    return state.route === 'meeting' && meeting?.id === state.meetingId && ['active', 'ended'].includes(meeting.state);
  }
  function closeAsk() {
    openConversation = null;
    scopePanel(false);
    picker.close();
    if (feedback?.surface === 'answer' && feedbackDialog.open) feedbackDialog.close();
  }
  function syncAccess() {
    const meeting = state.snapshot?.meeting;
    const origin = openConversation?.mid;
    const local = Boolean(origin && origin === meeting?.id && questionScope(openConversation) === origin);
    const hasModel = Boolean(picker.selection().model_profile_id || state.home?.capabilities?.model_enabled);
    const allowed = meeting?.permissions?.model ?? (state.home?.capabilities?.model_meeting_ids || []).includes(origin);
    const missingConsent = local && meeting?.data_scope === 'real' && !allowed;
    $('ask-manual-research').hidden = !local || meeting?.state !== 'active';
    $('ask-access').hidden = Boolean(hasModel && !missingConsent);
    $('ask-open-permissions').hidden = !(owner() && hasModel && missingConsent);
    $('ask-open-model-settings').hidden = !(owner() && !hasModel);
    text($('ask-access-note'), hasModel ? '本场尚未允许转写发送到文字模型。' : '请配置并启用文字模型。');
    if (!veraPage.hidden && !owner()) closeAsk();
  }
  function createConversation(mid, session = null) {
    const conversation = {mid, authGeneration:state.authGeneration, session, scope:undefined, turns:[],
      draft:'', request:null, pending:null, awaitingDisplay:null, status:''};
    conversations.add(conversation);
    return conversation;
  }
  function showConversation(conversation, trigger = openConversation?.trigger, {rememberEntry = true} = {}) {
    if (!owner() || !current(conversation)) return;
    openConversation = conversation;
    if (rememberEntry) lastByEntry.set(entryMeeting, conversation);
    conversation.trigger = trigger;
    const hash = conversation.session ? `#vera/${conversation.session}` : '#vera';
    if (location.hash !== hash) window.history.replaceState(window.history.state, '', hash);
    $('ask-input').value = conversation.draft;
    renderAsk(conversation);
    focusAsk();
    resumeDisplay();
  }
  function openAsk(trigger, draft = '') {
    if (!owner() || !meetingEntryAvailable()) return;
    setRoute('vera', true, {mid:state.meetingId, trigger, draft});
    window.history.replaceState({veraFromMeeting:true}, '', location.hash);
  }
  function enter(entry = null) {
    if (!owner()) return;
    const mid = entry?.mid || null;
    entryMeeting = mid;
    const id = entry?.sessionId;
    let conversation = id ? [...conversations].find(row => row.session === id) : lastByEntry.get(mid);
    if (!conversation || !current(conversation) || !id && conversation.mid !== mid) conversation = createConversation(mid, id);
    if (entry?.draft && !conversation.draft && !conversation.pending) {
      const limit = $('ask-input').maxLength;
      conversation.draft = entry.draft.slice(0, limit);
      if (entry.draft.length > limit) conversation.status = `已带入前 ${limit} 字。完整内容仍在讨论输入框。`;
    }
    if (conversation.session && !conversation.request && !conversation.pending && !conversation.awaitingDisplay) {
      loadConversation(conversation, Boolean(id && !conversation.historyVerified));
    }
    showConversation(conversation, entry?.trigger, {rememberEntry:!id});
    refreshHistoryList();
    picker.refresh().then(syncAccess);
  }
  function returnToMeeting() {
    const trigger = openConversation?.trigger;
    if (!trigger || !entryMeeting || !window.history.state?.veraFromMeeting) return false;
    window.history.back();
    return true;
  }
  function questionScope(conversation) {
    return conversation.scope === undefined ? conversation.mid : conversation.scope;
  }
  function titleFor(mid) {
    if (!mid) return '全部会议';
    if (state.snapshot?.meeting?.id === mid) return state.snapshot.meeting.title;
    return state.home?.meetings?.find(meeting => meeting.id === mid)?.title || '指定会议';
  }
  function option(value, label) {
    const item = element('option', '', label);
    item.value = value;
    return item;
  }
  function scopePanel(open, focus = false) {
    $('ask-scope-panel').hidden = !open;
    $('ask-scope-button').setAttribute('aria-expanded', String(open));
    if (open) {
      picker.close();
      $('ask-scope-search').value = '';
      if (openConversation) syncScope(openConversation);
      $('ask-scope-search').focus();
    } else if (focus) $('ask-scope-button').focus();
  }
  function syncScope(conversation) {
    const scope = questionScope(conversation);
    const title = titleFor(scope);
    text($('ask-scope-button'), title);
    $('ask-scope-button').title = title;
    const query = $('ask-scope-search').value.trim().toLocaleLowerCase();
    const options = [{id:null, label:'全部会议'}];
    const meetings = (state.home?.meetings || []).filter(meeting =>
      meeting.state === 'ended' && meeting.mode !== 'demo' || meeting.id === conversation.mid);
    for (const meeting of meetings) {
      const label = meetingLabel(meeting);
      const numeric = date(meeting.created_at)?.toLocaleDateString('sv-SE') || '';
      if (!query || `${label} ${numeric}`.toLocaleLowerCase().includes(query)) options.push({id:meeting.id, label});
    }
    section($('ask-scope'), ...options.map(({id, label}) => {
      const button = action(label, () => {
        conversation.scope = id === conversation.mid && conversation.mid ? undefined : id;
        syncScope(conversation);
        syncAccess();
        scopePanel(false, true);
      });
      button.setAttribute('aria-pressed', String(id === scope));
      return button;
    }));
  }
  $('ask-scope-button').addEventListener('click', () => scopePanel($('ask-scope-panel').hidden));
  $('ask-scope-search').addEventListener('input', () => {
    if (openConversation) syncScope(openConversation);
  });
  $('ask-scope-panel').addEventListener('keydown', event => {
    if (event.key === 'Escape') { event.preventDefault(); scopePanel(false, true); }
  });
  document.addEventListener('pointerdown', event => {
    if (!$('ask-scope-panel').hidden && !event.target.closest('.vera-scope-anchor')) scopePanel(false);
  });
  function renderHistoryList() {
    if (!openConversation) return;
    const id = openConversation.session;
    const buttons = history.map(row => {
      const button = action(row.title || '新会话', () => openHistory(row));
      if (row.session_id === id) button.setAttribute('aria-current', 'true');
      button.title = button.textContent;
      return button;
    });
    section($('ask-history'), ...buttons);
    const recent = history.find(row => row.session_id === id);
    text($('ask-heading'), recent?.title || openConversation.turns[0]?.question || 'Vera');
  }
  async function refreshHistoryList(afterMutation = false) {
    if (historyRequest) {
      if (afterMutation) historyRefreshQueued = true;
      return;
    }
    const request = historyRequest = {};
    const authGeneration = state.authGeneration;
    const accepts = () => historyRequest === request && authGeneration === state.authGeneration;
    try {
      const data = await api(`${askPath}/sessions`);
      if (!accepts()) return;
      history = (data.sessions || []).filter(row => !clearing.has(row.session_id));
      renderHistoryList();
      result('ask-history-result', '');
    } catch (error) {
      if (accepts()) result('ask-history-result', error.message, true);
    } finally {
      if (accepts()) {
        historyRequest = null;
        if (historyRefreshQueued) {
          historyRefreshQueued = false;
          refreshHistoryList();
        }
      }
    }
  }
  function removeClosedSession(conversation) {
    const closed = conversation.session;
    conversation.session = null;
    conversation.turns = [];
    conversation.historyVerified = true;
    history = history.filter(row => row.session_id !== closed);
    if (visible(conversation) && location.hash === `#vera/${closed}`) {
      window.history.replaceState(window.history.state, '', '#vera');
    }
  }
  async function loadConversation(conversation, restoreScope = false) {
    if (conversation.loading || !conversation.session) return;
    const request = conversation.loading = {};
    const accepts = () => current(conversation) && conversation.loading === request;
    conversation.historyVerified = false;
    if (visible(conversation)) renderAsk(conversation);
    try {
      const data = await api(sessionPath(conversation.session));
      if (!accepts()) return;
      conversation.mid = data.meeting_id || null;
      conversation.turns = (data.turns || []).map(response => ({question:response.question,
        scope:response.meeting_id, session:conversation.session, response}));
      if (restoreScope && conversation.turns.length) {
        const scope = conversation.turns.at(-1).scope;
        const explicit = conversation.turns.at(-1).response.scope_explicit;
        conversation.scope = explicit === false || scope === null && !conversation.mid ? undefined : scope;
      }
      conversation.historyVerified = true;
      conversation.status = '';
      conversation.error = false;
    } catch (error) {
      if (!accepts()) return;
      if (error.code === 'ask_session_closed') removeClosedSession(conversation);
      conversation.status = error.message;
      conversation.error = true;
    } finally {
      if (accepts()) {
        conversation.loading = null;
        if (visible(conversation)) renderAfterResponse(conversation);
      }
    }
  }
  function openHistory(row) {
    if (openConversation?.session === row.session_id) return;
    const cached = [...conversations].find(item => item.session === row.session_id && current(item));
    const selected = cached || createConversation(row.meeting_id || null, row.session_id);
    if (!selected.request && !selected.pending && !selected.awaitingDisplay) loadConversation(selected, !cached);
    showConversation(selected, undefined, {rememberEntry:false});
    if (narrow.matches) $('ask-sessions').open = false;
  }
  $('ask-new').addEventListener('click', () => {
    const previous = openConversation;
    if (previous && !previous.session && !previous.request) conversations.delete(previous);
    showConversation(createConversation(entryMeeting));
    if (narrow.matches) $('ask-sessions').open = false;
  });
  function focusAsk() {
    const target = $('ask-input').disabled ? $('ask-chat').querySelector('button:not(:disabled)') || $('ask-chat') : $('ask-input');
    target.focus({preventScroll:true});
  }
  function renderAfterResponse(conversation) {
    const focused = document.activeElement;
    const restoreFocus = !focused || focused === document.body || focused === $('ask-chat') || focused === $('ask-input');
    renderAsk(conversation);
    if (restoreFocus && canDisplay(conversation)) focusAsk();
  }
  function resumeDisplay() {
    const conversation = openConversation;
    const waiting = conversation?.awaitingDisplay;
    if (waiting && !conversation.request && canDisplay(conversation)) {
      submitAsk(conversation, waiting.turn, {turn_id:waiting.turnId, display:true});
    }
  }
  // A stacked dialog or a hidden window can delay an answer becoming visible.
  document.addEventListener('close', resumeDisplay, true);
  document.addEventListener('visibilitychange', () => {
    const conversation = openConversation;
    if (!document.hidden && conversation?.session && !conversation.request && !conversation.pending && !conversation.awaitingDisplay) {
      loadConversation(conversation);
    }
    resumeDisplay();
  });
  $('ask-open-permissions').addEventListener('click', () => openPermissions(openConversation?.mid));
  $('ask-open-model-settings').addEventListener('click', () => openPreference('ai'));
  function syncAskControls(conversation) {
    const {request, pending, awaitingDisplay, turns, draft} = conversation;
    const cannotSend = Boolean(request || pending || awaitingDisplay || conversation.loading || conversation.session && conversation.historyVerified === false);
    $('ask-input').disabled = cannotSend;
    $('ask-send').disabled = cannotSend || !draft.trim() || !picker.ready();
    $('ask-clear').disabled = !(conversation.session || turns.length || draft || request || pending);
    $('ask-scope-button').disabled = cannotSend;
    syncAccess();
  }
  function renderAsk(conversation) {
    const chat = $('ask-chat');
    const items = conversation.historyVerified === false ? [] : conversation.turns.map(turn => renderTurn(conversation, turn));
    if (conversation.historyVerified === false && !conversation.loading) {
      items.push(action('重新打开对话', () => loadConversation(conversation)));
    }
    if (!items.length && !conversation.loading) items.push(element('p', 'ask-empty muted', questionScope(conversation)
      ? '可以问会议定下的口径、决定或下一步。也可以调整查找范围。'
      : '可以问某场会议怎么定的，或查找多场会议讨论过的同一件事。'));
    if (conversation.pending) items.push(renderPending(conversation));
    section(chat, ...items);
    if (conversation.request || conversation.awaitingDisplay || conversation.scrollToEnd) chat.scrollTop = chat.scrollHeight;
    conversation.scrollToEnd = false;
    result('ask-result', conversation.loading ? '正在打开对话…' : conversation.request ? '正在处理…' : conversation.status, Boolean(conversation.error));
    syncScope(conversation);
    renderHistoryList();
    syncAskControls(conversation);
  }
  function renderTurn(conversation, turn) {
    const item = element('article', 'ask-turn');
    const question = element('div', 'ask-question');
    question.append(element('p', '', turn.question), element('p', 'ask-turn-scope', `范围 · ${titleFor(turn.response?.meeting_id === undefined ? turn.scope : turn.response.meeting_id)}`));
    item.append(question);
    const response = turn.response;
    if (!response) return item;
    const body = element('div', 'ask-reply');
    body.append(element('p', 'ask-answer', response.answer || ''));
    const citedMeetings = [];
    const seenCitedMeetings = new Set();
    for (const citation of response.citations || []) {
      if (citation?.meeting_id && !seenCitedMeetings.has(citation.meeting_id)) {
        seenCitedMeetings.add(citation.meeting_id);
        citedMeetings.push(citation);
      }
    }
    const basisMeetings = citedMeetings.length ? citedMeetings : (response.coverage || []);
    if (basisMeetings.length) {
      body.append(element('p', 'ask-turn-scope', `回答依据 · ${basisMeetings.map(meeting => meetingLabel(meeting)).join('、')}`));
    }
    if (response.uncertainty?.length) {
      const list = element('ul', 'ask-uncertainty');
      response.uncertainty.forEach(value => list.append(element('li', '', value)));
      body.append(list);
    }
    if (response.citations?.length) {
      const sources = element('ul', 'ask-citations');
      response.citations.forEach(citation => {
        const link = action(`${meetingLabel(citation)} · ${transcriptStamp(citation)}`, async () => {
          try { await locateCitation(citation); } catch (error) { notice(error.message, true); }
        }, 'text-button');
        const source = element('li');
        source.append(link);
        if (citation.text) source.append(element('blockquote', '', citation.text));
        sources.append(source);
      });
      body.append(sources);
    }
    if (conversation.mid && response.status === 'answered' && response.source_meeting_id &&
        turn.session === conversation.session && owner()) {
      body.append(action('反馈写法', () => openFeedback(conversation.mid, 'answer', {
        session_id:turn.session, turn_id:response.turn_id,
      }, response.source_meeting_id), 'text-button'));
    }
    item.append(body);
    return item;
  }
  function renderPending(conversation) {
    const pending = conversation.pending;
    const panel = element('section', 'ask-pending');
    const busy = Boolean(conversation.request);
    if (pending.status === 'choose') {
      panel.append(element('h3', '', '你想问哪场会议？'));
      const choices = element('div', 'ask-candidates');
      pending.candidates.forEach(meeting => {
        const button = action(meetingLabel(meeting), () => submitAsk(conversation, pending.turn, {
          turn_id:pending.turn_id, meeting_id:meeting.meeting_id,
        }));
        button.disabled = busy;
        choices.append(button);
      });
      panel.append(choices);
    } else {
      const meetings = pending.meetings?.length ? pending.meetings : pending.meeting ? [pending.meeting] : [];
      panel.append(element('h3', '', '允许发送这些往期摘录？'),
        element('p', 'field-help', meetings.map(meetingLabel).join('、')),
        element('p', 'field-help', `接收模型：${modelName(pending.recipient)}`));
      if (pending.topic) panel.append(element('p', 'field-help', `沿用议题：${pending.topic}`));
      const quotes = element('ul', 'ask-citations');
      pending.citations.forEach(citation => {
        const item = element('li');
        item.append(element('p', 'field-help', [citation.title, transcriptStamp(citation)].filter(Boolean).join(' · ')), element('blockquote', '', citation.text));
        quotes.append(item);
      });
      panel.append(quotes);
      panel.append(element('p', 'field-help', '如需纠正回答格式，本轮可用相同摘录再请求一次。'));
    }
    const buttons = element('div', 'memory-actions');
    const cancel = action('取消本轮', () => submitAsk(conversation, pending.turn, {
      turn_id:pending.turn_id, cancel:true,
    }), 'text-button');
    cancel.disabled = busy;
    buttons.append(cancel);
    if (pending.status === 'approve') {
      if (pending.can_use_available) {
        const partial = action('仅用已授权会议回答', () => submitAsk(conversation, pending.turn, {
          turn_id:pending.turn_id, use_available:true,
        }));
        partial.disabled = busy;
        buttons.append(partial);
      }
      const allow = action('仅允许本次', () => submitAsk(conversation, pending.turn, {
        turn_id:pending.turn_id, approval_id:pending.approval_id,
      }), 'primary');
      allow.disabled = busy;
      buttons.append(allow);
    }
    panel.append(buttons);
    return panel;
  }
  async function deleteSession(conversation, sessionId) {
    if (!sessionId || conversation.authGeneration !== state.authGeneration) return;
    await api(sessionPath(sessionId), {method:'DELETE', body:{}});
  }
  async function submitAsk(conversation, turn, details) {
    if (!current(conversation) || conversation.request) return;
    const request = {};
    conversation.request = request;
    conversation.error = false;
    conversation.status = '';
    if (visible(conversation)) renderAsk(conversation);
    const accepts = () => current(conversation) && conversation.request === request;
    try {
      if (!conversation.session) {
        const route = conversation.mid ? `/live/v2/meetings/${encodeURIComponent(conversation.mid)}/ask/workspace-session` : `${askPath}/session`;
        const created = await api(route, {method:'POST', body:{}});
        if (!accepts()) {
          await deleteSession(conversation, created.session_id);
          return;
        }
        conversation.session = created.session_id;
        if (visible(conversation)) window.history.replaceState(window.history.state, '', `#vera/${conversation.session}`);
      }
      const send = body => api(askPath, {method:'POST', body:{session_id:conversation.session, ...body}});
      let response = await send(details);
      if (!accepts()) return;
      if (response.source_meeting_id) turn.sourceMeetingId = response.source_meeting_id;
      if (response.coverage) turn.coverage = response.coverage;
      if (details.meeting_id) turn.sourceMeetingId = details.meeting_id;
      if (response.meeting) turn.sourceMeetingId = response.meeting.meeting_id;
      if (response.status === 'answered' && !details.display && canDisplay(conversation)) {
        // Recheck authorization before making a tentative answer visible.
        response = await send({turn_id:response.turn_id, display:true});
        if (!accepts()) return;
      }
      if (response.status === 'answered' && !canDisplay(conversation)) {
        conversation.awaitingDisplay = {turn, turnId:response.turn_id};
        return;
      }
      conversation.awaitingDisplay = null;
      if (response.status === 'choose' || response.status === 'approve') {
        conversation.pending = {...response, turn};
      } else {
        conversation.pending = null;
        if (response.status === 'cancelled') {
          conversation.turns = conversation.turns.filter(item => item !== turn);
          conversation.status = '已取消，可以继续提问。';
        } else {
          turn.session = conversation.session;
          turn.response = response;
          if (response.status === 'answered') conversation.status = '';
          refreshHistoryList(true);
        }
      }
    } catch (error) {
      if (accepts()) {
        conversation.error = true;
        conversation.status = error.message;
        if (error.code === 'ask_model_changed' && navigator.onLine) void picker.refresh();
        if (details.cancel && !error.status) return; // Keep a still-valid preview available after a connection interruption.
        conversation.awaitingDisplay = null;
        conversation.pending = null;
        if (error.code === 'ask_session_closed') removeClosedSession(conversation);
        conversation.draft = turn.question;
        conversation.turns = conversation.turns.filter(item => item !== turn);
      }
    } finally {
      if (accepts()) {
        conversation.request = null;
        if (visible(conversation)) {
          $('ask-input').value = conversation.draft;
          renderAfterResponse(conversation);
        }
        resumeDisplay();
      }
    }
  }
  $('ask-input').addEventListener('input', () => {
    if (!openConversation) return;
    openConversation.draft = $('ask-input').value;
    syncAskControls(openConversation);
  });
  $('ask-input').addEventListener('keydown', event => {
    if (event.key === 'Enter' && !event.shiftKey && !event.isComposing && event.keyCode !== 229) {
      event.preventDefault();
      if (!$('ask-send').disabled) $('ask-form').requestSubmit();
    }
  });
  $('ask-form').addEventListener('submit', event => {
    event.preventDefault();
    const conversation = openConversation;
    const question = conversation?.draft.trim();
    if (!conversation || !question || $('ask-send').disabled || !owner()) return;
    const model = picker.selection();
    if (!model.model_profile_id || !model.model_profile_version) {
      syncAskControls(conversation);
      return;
    }
    const turn = {question, scope:questionScope(conversation)};
    conversation.scrollToEnd = true;
    conversation.draft = '';
    conversation.turns.push(turn);
    if (conversation.turns.length > 30) conversation.turns.shift();
    $('ask-input').value = '';
    submitAsk(conversation, turn, {question, ...model, ...(conversation.scope !== undefined ? {scope_meeting_id:conversation.scope} : {})});
  });
  $('ask-clear').addEventListener('click', async () => {
    const conversation = openConversation;
    if (!conversation) return;
    const {trigger, session} = conversation;
    if (session && !window.confirm('删除这个本机会话？')) return;
    conversations.delete(conversation);
    if (session) clearing.add(session);
    history = history.filter(row => row.session_id !== session);
    historyRequest = null;
    historyRefreshQueued = false;
    const replacement = createConversation(entryMeeting);
    showConversation(replacement, trigger);
    try {
      await deleteSession(conversation, session);
    } catch (error) {
      if (visible(replacement) && !replacement.request && !replacement.turns.length) result('ask-result', error.message, true);
    } finally {
      if (conversation.authGeneration === state.authGeneration) {
        clearing.delete(session);
        refreshHistoryList(true);
      }
    }
  });
  $('ask-manual-research').addEventListener('click', () => {
    const draft = openConversation?.draft || '';
    // Keep the chat underneath so closing the manual form returns to the conversation.
    if (entryMeeting && state.snapshot?.meeting?.id === entryMeeting) openManualResearch(draft);
  });

  function styleChoices(styles = []) {
    return styles.flatMap(group => group.options.map(option => ({key:group.key, ...option})));
  }
  function setChoices(select, choices, selection = '') {
    section(select, ...choices.map(choice => {
      const option = element('option', '', choice.label);
      option.value = JSON.stringify([choice.key, choice.value]);
      return option;
    }));
    if (selection) select.value = selection;
  }
  async function loadRules() {
    const view = settings;
    if (view.loadingRules) return view.loadingRules;
    view.loadingRules = api(settingsPath).then(data => {
      if (settings === view) view.data = data;
      return data;
    }).finally(() => { view.loadingRules = null; });
    return view.loadingRules;
  }
  function preferenceRow(label, description, options) {
    const row = element('div', 'setting-row memory-setting-row');
    const copy = element('div');
    copy.append(element('h3', '', label));
    if (description) copy.append(element('p', '', description));
    const controls = element('div', 'memory-actions');
    controls.append(...options);
    row.append(copy, controls);
    return row;
  }
  function resetEdit(view) {
    view.edit = null;
    $('memory-rule-form').reset();
    syncRuleForm();
  }
  function syncRuleForm() {
    const kind = $('memory-rule-kind').value;
    const style = kind === 'style';
    $('memory-rule-style-field').hidden = !style;
    $('memory-rule-key-field').hidden = $('memory-rule-value-field').hidden = style;
    $('memory-rule-key').required = $('memory-rule-value').required = !style;
    text($('memory-rule-key-field').querySelector('label'), kind === 'alias' ? '项目别名' : '原写法');
    text($('memory-rule-value-field').querySelector('label'), kind === 'alias' ? '项目正式名称' : '首选写法');
    $('memory-rule-kind').disabled = Boolean(settings.edit || settings.saving);
    $('memory-rule-save').disabled = !settings.data || Boolean(settings.saving || settings.loadingRules);
    $('memory-rule-cancel').hidden = !settings.edit;
    text($('memory-rule-save'), settings.edit ? '保存偏好' : '添加偏好');
  }
  function editRule(rule) {
    settings.edit = rule;
    $('memory-rule-kind').value = rule.kind;
    if (rule.kind === 'style') $('memory-rule-style').value = JSON.stringify([rule.key, rule.value]);
    else {
      $('memory-rule-key').value = rule.key;
      $('memory-rule-value').value = rule.value;
    }
    syncRuleForm();
    $(rule.kind === 'style' ? 'memory-rule-style' : 'memory-rule-key').focus();
  }
  function renderRules() {
    const data = settings.data;
    if (!data) return;
    const style = $('memory-rule-style');
    setChoices(style, styleChoices(data.styles), style.value);
    if (style.selectedIndex < 0) style.selectedIndex = 0;
    const rules = data.rules.map(rule => {
      const label = rule.kind === 'style' ? rule.label : `${rule.key} → ${rule.value}`;
      const message = rule.kind === 'alias' ? '项目别名' : rule.kind === 'term' ? '固定用词' : rule.source === 'manual' ? '手动添加' : '已确认的写法';
      return preferenceRow(label, message, [
        action('编辑', () => editRule(rule)),
        action('删除', () => saveRule(`${settingsPath}/${encodeURIComponent(rule.id)}`, 'DELETE', {}, '已删除偏好。')),
      ]);
    });
    const candidates = data.candidates.map(candidate => preferenceRow(candidate.label, `已在 ${candidate.meeting_count} 场会议反馈`,
      [['确认','confirm'], ['忽略','ignore']].map(([label, decision]) => action(label, () =>
        saveRule(`${settingsPath}/candidates/${encodeURIComponent(candidate.id)}`, 'POST', {action:decision},
          decision === 'confirm' ? '已确认偏好。' : '已忽略这条候选。')))));
    section($('memory-rules'), ...(rules.length ? rules : [element('p', 'setting-note', '还没有已保存的偏好。')]));
    section($('memory-candidates'), ...(candidates.length ? candidates : [element('p', 'setting-note', '当前没有待确认的偏好。')]));
    syncRuleForm();
  }
  async function saveRule(path, method, body, message) {
    const view = settings;
    if (!owner() || view.saving || view.loadingRules) return;
    view.saving = true;
    syncRuleForm();
    result('memory-result', '正在保存…');
    try {
      const data = await api(path, {method, body});
      if (settings !== view) return;
      view.data = data;
      resetEdit(view);
      renderRules();
      result('memory-result', message);
    } catch (error) {
      if (settings === view) result('memory-result', error.message, true);
    } finally {
      view.saving = false;
      if (settings === view) syncRuleForm();
    }
  }
  $('memory-rule-kind').addEventListener('change', syncRuleForm);
  $('memory-rule-cancel').addEventListener('click', () => resetEdit(settings));
  $('memory-rule-form').addEventListener('submit', event => {
    event.preventDefault();
    if (!settings.data || settings.saving || settings.loadingRules) return;
    const kind = $('memory-rule-kind').value;
    const selection = $('memory-rule-style').value;
    if (kind === 'style' && !selection) return;
    const [key, value] = kind === 'style' ? JSON.parse(selection)
      : [$('memory-rule-key').value.trim(), $('memory-rule-value').value.trim()];
    if (!key || !value) {
      result('memory-result', '请填写偏好的两个字段。', true);
      return;
    }
    const edit = settings.edit;
    saveRule(edit ? `${settingsPath}/${encodeURIComponent(edit.id)}` : settingsPath, edit ? 'PATCH' : 'POST', {kind, key, value}, '已保存偏好。');
  });

  function renderHistory() {
    const history = settings.history;
    if (!history) return;
    const recipient = history.recipient;
    const modelEnabled = state.home?.capabilities?.model_enabled;
    text($('memory-recipient'), modelEnabled ? `接收模型：${modelName(recipient)}` : '启用文字模型后可添加预授权。');
    const query = $('memory-history-filter').value.trim().toLocaleLowerCase();
    const statusFilter = $('memory-history-status-filter').value;
    text($('memory-history-count'), history.meetings.filter(meeting => meeting.excluded || history.default_allowed && !meeting.allowed).length || '');
    const matches = history.meetings.filter(meeting => {
      if (statusFilter === 'allowed' && !meeting.allowed) return false;
      if (statusFilter === 'excluded' && !meeting.excluded) return false;
      if (statusFilter === 'ask' && (meeting.excluded || meeting.allowed)) return false;
      if (!query) return true;
      const numericDate = date(meeting.created_at)?.toLocaleDateString('sv-SE') || '';
      return `${meetingLabel(meeting)} ${numericDate}`.toLocaleLowerCase().includes(query);
    });
    const rows = matches.map(meeting => {
      const canExclude = !meeting.excluded && (meeting.allowed || !history.default_allowed);
      const button = action(meeting.excluded ? '恢复往期问答' : meeting.allowed ? '撤回授权' : '允许往期问答',
        () => changeHistory(meeting, recipient?.recipient_id, meeting.allowed));
      button.disabled = settings.savingHistory || settings.historyUnknown || !recipient?.recipient_id || !(meeting.allowed || modelEnabled);
      button.setAttribute('aria-label', `${button.textContent}：${meeting.title}`);
      const controls = [button];
      if (canExclude && !meeting.allowed) {
        const exclude = action('排除', () => changeHistory(meeting, recipient?.recipient_id, true));
        exclude.disabled = settings.savingHistory || settings.historyUnknown || !recipient?.recipient_id;
        exclude.setAttribute('aria-label', `排除往期问答：${meeting.title}`);
        controls.push(exclude);
      }
      return preferenceRow(meeting.title, [meetingDate(meeting.created_at), meeting.excluded ? '已排除' : meeting.allowed ? '已允许' : '逐次确认'].filter(Boolean).join(' · '), controls);
    });
    const empty = query || statusFilter ? '没有匹配的会议。' : '暂无可管理的往期会议。';
    section($('memory-history'), ...(rows.length ? rows : [element('p', 'setting-note', empty)]));
  }
  $('memory-history-filter').addEventListener('input', renderHistory);
  $('memory-history-status-filter').addEventListener('change', renderHistory);
  async function loadHistory() {
    const view = settings;
    if (view.loadingHistory) return view.loadingHistory;
    view.loadingHistory = api(`${settingsPath}/history`).then(data => {
      if (settings !== view) return;
      view.history = data;
      view.historyUnknown = false;
      renderHistory();
    }).finally(() => { view.loadingHistory = null; });
    return view.loadingHistory;
  }
  async function changeHistory(meeting, recipientId, excluded) {
    const view = settings;
    if (!owner() || view.savingHistory || view.loadingHistory || !recipientId) return;
    view.savingHistory = true;
    renderHistory();
    let message = excluded ? '已排除。往期问答不会发送该会议的摘录。' : '已允许往期问答。提问时才会发送相关摘录。';
    let failed = false;
    let saved = false;
    try {
      const value = await api(`${settingsPath}/history/${encodeURIComponent(meeting.meeting_id)}`,
        {method:'PUT', body:{allowed:!excluded, excluded, recipient_id:recipientId}});
      if (settings !== view) return;
      meeting.allowed = value.allowed;
      meeting.excluded = excluded;
      saved = true;
    } catch (error) {
      message = error.message;
      failed = true;
    }
    if (settings !== view) return;
    try { await loadHistory(); }
    catch (error) {
      if (settings !== view) return;
      message = failed ? message : `授权已更新。未能重新读取列表：${error.message}`;
      failed = true;
      view.historyUnknown = !saved;
      $('memory-history-retry').hidden = false;
    } finally {
      view.savingHistory = false;
      if (settings === view) {
        renderHistory();
        if (!failed) $('memory-history-retry').hidden = true;
        result('memory-history-result', message, failed);
      }
    }
  }
  function refreshHistory() {
    const view = settings;
    if (view.savingHistory) return;
    result('memory-history-result', '正在读取授权…');
    loadHistory().then(() => {
      if (settings !== view) return;
      result('memory-history-result', '');
      $('memory-history-retry').hidden = true;
    }, error => {
      if (settings !== view) return;
      result('memory-history-result', error.message, true);
      $('memory-history-retry').hidden = false;
    });
  }
  $('memory-history-retry').addEventListener('click', refreshHistory);
  function openOutput() {
    if (!owner()) return;
    const view = settings;
    if (!view.saving) {
      result('memory-result', '正在读取偏好…');
      loadRules().then(() => {
        if (settings !== view) return;
        renderRules();
        result('memory-result', '');
      }, error => {
        if (settings === view) {
          syncRuleForm();
          result('memory-result', error.message, true);
        }
      });
      syncRuleForm();
    }
  }
  function openSettings() {
    if (!owner()) return;
    business.open();
    refreshHistory();
  }
  async function openFeedback(mid, surface, identifiers = {}, sourceMeetingId = '') {
    if (!owner() || feedbackDialog.open) return;
    const target = {mid, surface, identifiers, sourceMeetingId, authGeneration:state.authGeneration, saving:false};
    feedback = target;
    $('memory-feedback-submit').disabled = true;
    section($('memory-feedback-choice'));
    result('memory-feedback-result', '正在读取可反馈的写法…');
    feedbackDialog.showModal();
    try {
      const data = settings.data || await loadRules();
      if (feedback !== target || !feedbackDialog.open) return;
      const choices = styleChoices(data.styles).filter(choice => surface !== 'summary' || choice.key !== 'format');
      setChoices($('memory-feedback-choice'), choices);
      const select = $('memory-feedback-choice');
      const prompt = element('option', '', '请选择');
      prompt.value = '';
      select.prepend(prompt);
      select.value = '';
      select.focus();
      result('memory-feedback-result', '');
    } catch (error) {
      if (feedback === target) result('memory-feedback-result', error.message, true);
    }
  }
  $('summary-memory-feedback').addEventListener('click', () => openFeedback(state.meetingId, 'summary'));
  $('memory-feedback-choice').addEventListener('change', () => {
    $('memory-feedback-submit').disabled = !feedback || feedback.saving || !$('memory-feedback-choice').value;
  });
  $('memory-feedback-form').addEventListener('submit', async event => {
    event.preventDefault();
    const target = feedback;
    const selection = $('memory-feedback-choice').value;
    if (!target || !selection || target.saving || !owner()) return;
    const [key, value] = JSON.parse(selection);
    const view = settings;
    target.saving = true;
    $('memory-feedback-submit').disabled = true;
    result('memory-feedback-result', '正在保存…');
    try {
      const body = {key, value, surface:target.surface, ...target.identifiers};
      if (target.surface === 'answer') body.source_meeting_id = target.sourceMeetingId;
      const data = await api(`/live/v2/meetings/${encodeURIComponent(target.mid)}/memory-feedback`,
        {method:'POST', body});
      if (settings === view) view.data = data;
      if (feedback !== target || !feedbackDialog.open || state.authGeneration !== target.authGeneration) return;
      feedbackDialog.close();
      if (openConversation && visible(openConversation)) result('ask-result', '已记录写法反馈。');
      else notice('已记录写法反馈。');
    } catch (error) {
      if (feedback === target) result('memory-feedback-result', error.message, true);
    } finally {
      target.saving = false;
      if (feedback === target) $('memory-feedback-submit').disabled = false;
    }
  });
  feedbackDialog.addEventListener('close', () => { if (!feedbackDialog.open) feedback = null; });

  function forgetMeeting(id) {
    historyRequest = null;
    historyRefreshQueued = false;
    history = history.filter(row => row.meeting_id !== id);
    if ((feedback?.mid === id || feedback?.sourceMeetingId === id) && feedbackDialog.open) feedbackDialog.close();
    for (const [origin, conversation] of lastByEntry) {
      if (origin === id || conversation.mid === id) lastByEntry.delete(origin);
    }
    for (const conversation of conversations.values()) {
      if (conversation.mid === id) {
        conversations.delete(conversation);
        if (openConversation === conversation) closeAsk();
        continue;
      }
      conversation.loading = null;
      const pending = conversation.pending;
      const affected = pending?.meeting?.meeting_id === id || [...(pending?.meetings || []), ...(pending?.candidates || [])].some(meeting => meeting.meeting_id === id);
      const waiting = conversation.awaitingDisplay;
      const usesMeeting = turn => turn.sourceMeetingId === id || turn.response?.source_meeting_id === id
        || [...(turn.coverage || []), ...(turn.response?.coverage || []), ...(turn.response?.citations || [])].some(source => source.meeting_id === id);
      const undisplayed = waiting && usesMeeting(waiting.turn);
      const abandoned = affected ? pending.turn : undisplayed ? waiting.turn : null;
      if (abandoned) {
        conversation.pending = null;
        conversation.awaitingDisplay = null;
        conversation.request = null;
        conversation.draft = abandoned.question;
        conversation.status = '往期会议已删除，可以重新提问。';
      }
      conversation.turns = conversation.turns.filter(turn => turn !== abandoned).map(turn => usesMeeting(turn) ? {
        question:turn.question, scope:turn.scope, response:{status:'forgotten', answer:'这条回答的会议依据已删除或修订。'},
      } : turn);
      if (questionScope(conversation) === id) conversation.scope = undefined;
      if (visible(conversation)) {
        $('ask-input').value = conversation.draft;
        renderAsk(conversation);
      }
    }
    business.forgetMeeting(id);
  }
  function reset() {
    closeAsk();
    picker.reset();
    conversations.clear();
    clearing.clear();
    lastByEntry.clear();
    history = [];
    historyRequest = null;
    historyRefreshQueued = false;
    entryMeeting = null;
    business.reset();
    feedback = null;
    if (feedbackDialog.open) feedbackDialog.close();
    settings = {};
    section($('ask-chat'));
    $('ask-input').value = '';
    $('memory-history-filter').value = '';
    $('memory-history-status-filter').value = '';
    $('memory-history-retry').hidden = true;
    for (const id of ['ask-scope','ask-history','memory-rules','memory-candidates','memory-history','memory-feedback-choice','memory-rule-style']) section($(id));
    for (const id of ['ask-meeting-title','ask-result','ask-history-result','memory-result','memory-history-result','memory-recipient','memory-feedback-result']) result(id, '');
    resetEdit(settings);
  }
  return {openAsk, enter, returnToMeeting, closeAsk, syncAccess, openSettings, openOutput, forgetMeeting, reset,
    openBusinessMemory:business.open,
    renderUsedMemory:(node, entries, mid, qid) => business.renderUsed(node, entries, mid, qid, openPreference)};
};

function createBusinessMemory({api, state, $, element, text, transcriptStamp, openTranscriptSource, openSummarySource,
  owner, section, result, action, modelName, meetingDate, meetingLabel, notice, refreshMeeting, refreshHistory}) {
  const path = '/live/v2/settings/business-memory';
  const confirmDialog = $('business-memory-confirm');
  const listIds = ['business-memory-summary', 'business-memory-entries', 'business-memory-source-meetings',
    'business-memory-detail', 'business-memory-managed-entries', 'business-memory-meetings', 'business-memory-jobs'];
  const labels = {ready:'可用', pending:'依据不足', disabled:'已停用', conflict:'表述有分歧',
    unavailable:'依据已失效', superseded:'已被新版替代', forgotten:'已忘掉'};
  const kinds = {term:'术语', rule:'业务口径', verification:'查证依据'};
  let view = newView();
  let timer;
  let confirmAction = null;
  let confirmHistoryOnly = false;
  const consentSelected = new Set();

  function archiveAllowedForCurrent(data = view.data) {
    return Boolean(data?.recipient_match && data?.archive_sources_allowed);
  }
  function formatChars(chars) {
    if (!Number.isFinite(chars)) return '';
    if (chars <= 0) return '无定稿转写';
    if (chars >= 10000) return `约 ${(chars / 10000).toFixed(1)} 万字`;
    if (chars >= 1000) return `约 ${(chars / 1000).toFixed(1)} 千字`;
    return `约 ${chars} 字`;
  }
  function estimateRange(chars) {
    if (!Number.isFinite(chars)) return [1.5, 3];
    if (chars <= 0) return [0, 0];
    if (chars <= 8000) return [1, 2];
    if (chars <= 28000) return [1.5, 3];
    const chapters = Math.max(2, Math.ceil(chars / 22000));
    return [1.5 + chapters * 0.5, 3 + chapters * 1];
  }
  function formatMeetingEstimate(chars) {
    if (Number.isFinite(chars) && chars <= 0) return '无定稿转写';
    const [low, high] = estimateRange(chars);
    return `预计 ${Math.max(1, Math.round(low))}–${Math.max(2, Math.round(high))} 分钟`;
  }
  function selectableHistoryMeetings() {
    return (view.data?.sources || []).filter(meeting =>
      meeting.state === 'ended' && !meeting.excluded
      && !['done', 'running', 'queued'].includes(meeting.status));
  }
  function hasLearnableText(meeting) {
    return meeting.status !== 'skipped' && (meeting.transcript_chars === undefined || meeting.transcript_chars > 0);
  }
  function filteredConsentHistory() {
    const candidates = selectableHistoryMeetings();
    const query = $('business-memory-consent-search').value.trim().toLocaleLowerCase();
    if (!query) return candidates;
    return candidates.filter(meeting => {
      const iso = meeting.created_at ? new Date(meeting.created_at * 1000).toLocaleDateString('sv-SE') : '';
      return `${meetingLabel(meeting)} ${iso}`.toLocaleLowerCase().includes(query);
    });
  }
  function syncConsentArchiveToggle() {
    const disabled = !($('business-memory-consent-learn').checked || consentSelected.size > 0);
    $('business-memory-consent-archive').disabled = disabled;
    if (disabled) $('business-memory-consent-archive').checked = false;
  }
  function updateConsentEstimate(extraNote = '') {
    const allEligible = selectableHistoryMeetings();
    const chosen = allEligible.filter(meeting => consentSelected.has(meeting.meeting_id));
    if (!chosen.length) {
      text($('business-memory-consent-estimate'),
        '未选择往期会议（之后随时可在「记忆设置 → 排除学习的会议」中按需加入）。参考耗时：2.8 万字以内单场约 1.5–3 分钟，超长会议分章约 3–6 分钟。');
    } else {
      let totalChars = 0;
      let knownChars = false;
      let minTotal = 0;
      let maxTotal = 0;
      for (const meeting of chosen) {
        if (Number.isFinite(meeting.transcript_chars)) {
          totalChars += meeting.transcript_chars;
          knownChars = true;
        }
        const [low, high] = estimateRange(meeting.transcript_chars);
        minTotal += low;
        maxTotal += high;
      }
      const sizeText = knownChars ? `（${formatChars(totalChars)}）` : '';
      text($('business-memory-consent-estimate'),
        `已选 ${chosen.length} 场${sizeText}，预计后台整理约 ${Math.max(1, Math.round(minTotal))}–${Math.max(2, Math.round(maxTotal))} 分钟（单场 2.8 万字内约 1.5–3 分钟，超长会议约 3–6 分钟；开会时自动让路）。${extraNote}`);
    }
    if (confirmHistoryOnly) $('business-memory-confirm-submit').disabled = !chosen.length;
    syncConsentArchiveToggle();
  }
  function renderConsentHistory(extraNote = '') {
    const candidates = selectableHistoryMeetings();
    $('business-memory-consent-history').hidden = !candidates.length;
    if (!candidates.length) {
      section($('business-memory-consent-meetings'));
      text($('business-memory-consent-estimate'), '');
      if (confirmHistoryOnly) $('business-memory-confirm-submit').disabled = true;
      syncConsentArchiveToggle();
      return;
    }
    const matches = filteredConsentHistory();
    const hasSelectable = matches.some(hasLearnableText);
    $('business-memory-consent-recent').disabled = !hasSelectable;
    $('business-memory-consent-all').disabled = !hasSelectable;
    $('business-memory-consent-clear').disabled = !consentSelected.size;
    const rows = matches.map(meeting => {
      const learnable = hasLearnableText(meeting);
      const row = element('label', 'memory-picker-row');
      row.dataset.disabled = String(!learnable);
      const box = element('input');
      box.type = 'checkbox';
      box.disabled = !learnable;
      box.checked = learnable && consentSelected.has(meeting.meeting_id);
      box.addEventListener('change', () => {
        if (box.checked) {
          if (consentSelected.size >= 60) {
            box.checked = false;
            text($('business-memory-consent-estimate'), '一次最多选择 60 场往期会议，其余场次可稍后分批加入。');
            return;
          }
          consentSelected.add(meeting.meeting_id);
        } else {
          consentSelected.delete(meeting.meeting_id);
        }
        $('business-memory-consent-clear').disabled = !consentSelected.size;
        updateConsentEstimate();
      });
      const info = element('span', 'memory-meeting-info');
      const meta = [meetingDate(meeting.created_at), formatChars(meeting.transcript_chars),
        learnable ? formatMeetingEstimate(meeting.transcript_chars) : ''].filter(Boolean).join(' · ');
      info.append(element('strong', '', meeting.title || '未命名会议'), element('span', 'memory-meeting-meta', meta));
      row.append(box, info);
      return row;
    });
    section($('business-memory-consent-meetings'), ...(rows.length ? rows : [
      element('p', 'setting-note', '没有匹配的往期会议。'),
    ]));
    updateConsentEstimate(extraNote);
  }

  function newView() {
    return {data:null, edit:null, busy:false, loading:null, quietLoading:null, generation:0};
  }
  function report(message, error = false) { result('business-memory-result', message, error); }
  function confirm(title, message, label, run, consent = false, historyOnly = false) {
    if (confirmDialog.open) return;
    confirmHistoryOnly = Boolean(consent && historyOnly);
    text($('business-memory-confirm-title'), title);
    text($('business-memory-confirm-copy'), message);
    text($('business-memory-confirm-submit'), label);
    $('business-memory-confirm-submit').disabled = false;
    $('business-memory-consent-options').hidden = !consent;
    $('business-memory-consent-defaults').hidden = !consent || confirmHistoryOnly;
    text($('business-memory-consent-legend'), confirmHistoryOnly ? '往期会议' : '默认范围');
    if (consent) {
      consentSelected.clear();
      $('business-memory-consent-search').value = '';
      if (!confirmHistoryOnly) {
        const learnChecked = view.data?.learning_consent !== false;
        $('business-memory-consent-learn').checked = learnChecked;
        $('business-memory-consent-ask').checked = true;
        $('business-memory-consent-archive-line').hidden = !view.data?.quality_trial || archiveAllowedForCurrent(view.data);
        $('business-memory-consent-archive').disabled = !learnChecked;
        $('business-memory-consent-archive').checked = Boolean(
          view.data?.quality_trial && !archiveAllowedForCurrent(view.data) && learnChecked);
      }
      renderConsentHistory();
    } else {
      $('business-memory-consent-history').hidden = true;
    }
    confirmAction = run;
    confirmDialog.showModal();
  }
  $('business-memory-confirm-form').addEventListener('submit', event => {
    event.preventDefault();
    const run = confirmAction;
    confirmAction = null;
    confirmDialog.close();
    run?.();
  });
  confirmDialog.addEventListener('close', () => {
    if (!confirmDialog.open) {
      confirmAction = null;
      confirmHistoryOnly = false;
      $('business-memory-confirm-submit').disabled = false;
      if (onMemoryPage() && view.data && !view.busy) renderJobs(view.data);
    }
  });
  $('business-memory-consent-learn').addEventListener('change', syncConsentArchiveToggle);
  $('business-memory-consent-search').addEventListener('input', () => renderConsentHistory());
  $('business-memory-consent-recent').addEventListener('click', () => {
    consentSelected.clear();
    for (const meeting of filteredConsentHistory().filter(hasLearnableText).slice(0, 5)) {
      consentSelected.add(meeting.meeting_id);
    }
    renderConsentHistory();
  });
  $('business-memory-consent-all').addEventListener('click', () => {
    consentSelected.clear();
    const learnable = filteredConsentHistory().filter(hasLearnableText);
    for (const meeting of learnable.slice(0, 60)) {
      consentSelected.add(meeting.meeting_id);
    }
    renderConsentHistory(learnable.length > 60 ? '单次最多选择 60 场，已选当前列表前 60 场。' : '');
  });
  $('business-memory-consent-clear').addEventListener('click', () => {
    consentSelected.clear();
    renderConsentHistory();
  });
  function syncedControls() {
    const data = view.data;
    const busy = view.busy || view.loading;
    $('business-memory-enabled').disabled = Boolean(busy || !(data?.model_enabled || data?.enabled));
    $('business-memory-enable-history').disabled = Boolean(busy || !data?.model_enabled);
    $('business-memory-enable-archive').disabled = Boolean(busy || !(data?.model_enabled || data?.archive_sources_allowed));
    $('business-memory-refresh').disabled = Boolean(busy);
    $('business-memory-entry-fields').disabled = Boolean(busy || !data);
    for (const container of [
      'business-memory-progress-actions',
      'business-memory-jobs',
      'business-memory-summary',
      'business-memory-meetings',
      'business-memory-detail',
      'business-memory-managed-entries',
    ]) {
      for (const button of $(container).querySelectorAll('button')) button.disabled = Boolean(busy);
    }
  }
  function settingsForm() {
    const data = view.data;
    const consented = data?.enabled && data?.recipient_match;
    $('business-memory-enabled').checked = Boolean(consented);
    $('business-memory-enable-history').hidden = !consented || !selectableHistoryMeetings().some(hasLearnableText);
    text($('business-memory-enable-history'), '选择往期会议加入学习');
    const archive = $('business-memory-enable-archive');
    archive.hidden = !(data?.quality_trial && data.recipient_match && (consented || data.archive_sources_allowed));
    text(archive, data?.archive_sources_allowed ? '停止从纪要和查证结果学习' : '允许从纪要和查证结果学习');
    let description = '授权后，Vera 会从你选择的往期会议及今后完成的正式会议中学习。';
    if (!data?.model_enabled) description = '配置文字模型后可以开启学习。你也可以手动添加记忆。';
    else if (data.enabled && !data.recipient_match) description = '文字模型接收方已更换。请确认新的使用范围。';
    else if (consented) description = data.learn_completed ? '默认学习已完成和今后完成的正式会议。'
      : data.learning_consent === true ? '自动学习今后新完成的正式会议；往期会议按需选择加入。'
      : data.learning_consent === false ? '已关闭自动学习。往期会议可按需手动加入，往期问答授权单独管理。'
      : '按现有授权学习会议。';
    text($('business-memory-recipient'), description);
  }
  function applyData(data) {
    view.data = data;
    render();
  }
  function setEdit(entry = null) {
    view.edit = entry;
    result('business-memory-entry-result', '');
    const fields = {kind:entry?.kind || 'term', subject:entry?.subject, key:entry?.key, text:entry?.text,
      scope:entry?.scope, aliases:entry?.aliases?.join('，'), effective:entry?.effective_on};
    for (const [key, value] of Object.entries(fields)) $(`business-memory-${key}`).value = value || '';
    text($('business-memory-entry-heading'), entry ? '纠正记忆' : '手动添加');
    text($('business-memory-entry-save'), entry ? '保存纠正' : '添加记忆');
    $('business-memory-entry-cancel').hidden = !entry;
  }
  function editEntry(entry) {
    if (view.busy || view.loading) return;
    view.editingFromDirectory = !$('business-memory-library').hidden;
    setMemoryPage(false);
    setEdit(entry);
    $('memory-settings').open = true;
    $('business-memory-edit').open = true;
    $('business-memory-subject').focus();
  }
  function finishEdit() {
    const fromDirectory = view.editingFromDirectory;
    view.editingFromDirectory = false;
    setEdit();
    if (fromDirectory) {
      setMemoryPage(true);
      $('business-memory-directory-query').focus();
    }
  }
  function itemAction(entry, label, change, extra = {}) {
    return action(label, () => {
      const run = () => write(`${path}/entries/${encodeURIComponent(entry.id)}/action`, 'POST',
        {action:change, expected_version:entry.version, ...extra}, '已更新记忆。');
      if (change === 'forget') confirm('忘掉这条记忆？', 'Vera 将停用它并阻止自动学回同一条。会议原话仍可主动查询。', '忘掉', run);
      else if (change === 'only_meeting') confirm('仅在这场会议使用？', 'Vera 将停止在其他场次使用这条记忆。', '仅本场适用', run);
      else run();
    });
  }
  function sourceLinks(sources) {
    const list = element('ul', 'business-memory-sources');
    for (const source of sources || []) {
      const row = element('li');
      const opener = source.summary_anchor ? openSummarySource : source.segment_id && openTranscriptSource;
      const label = [meetingLabel(source), source.summary_anchor ? '纪要修订' : transcriptStamp(source)].filter(Boolean).join(' · ');
      if (source.meeting_id && opener) row.append(action(label, async () => {
        try { await opener(source); } catch (error) { report(error.message, true); }
      }, 'text-button'));
      else row.append(element('span', '', label));
      list.append(row);
    }
    return list;
  }
  function entryRow(entry) {
    const row = element('article', 'business-memory-entry');
    const status = entry.status === 'pending' && entry.qualified ? '即将生效' : labels[entry.status];
    const metadata = [kinds[entry.kind], entry.subject, entry.scope, status, entry.meeting_id &&
      `仅限 ${state.home?.meetings?.find(meeting => meeting.id === entry.meeting_id)?.title || '指定会议'}`,
      entry.origin === 'manual' ? '你添加的' : entry.origin === 'corrected' ? '你已纠正' : '从会议学习', entry.pinned ? '已固定' : '',
      entry.effective_on && `${entry.effective_on} 生效`, entry.updated_at && `${new Date(entry.updated_at * 1000).toLocaleDateString('zh-CN')} 更新`];
    row.append(element('h4', '', entry.key || labels[entry.status]), element('p', 'field-help', metadata.filter(Boolean).join(' · ')));
    if (entry.text) row.append(element('p', 'business-memory-copy', entry.text));
    if (entry.sources?.length) {
      row.append(element('h5', 'vera-memory-source-heading', '会议出处'), sourceLinks(entry.sources));
    }
    if (entry.details?.length) {
      const detail = element('details', 'vera-memory-evidence');
      detail.append(element('summary', '', '查看做法细节'));
      for (const point of entry.details) {
        detail.append(element('p', 'business-memory-copy', point.text), sourceLinks(point.sources));
      }
      row.append(detail);
    }
    const controls = element('div', 'memory-actions');
    if (entry.status === 'forgotten') {
      controls.append(itemAction(entry, '允许重新学习', 'remember'));
      row.append(controls);
      return row;
    }
    if (entry.status === 'superseded' || entry.status === 'unavailable') return row;
    controls.append(action('纠正', () => editEntry(entry)), itemAction(entry, entry.pinned ? '取消固定' : '固定', entry.pinned ? 'unpin' : 'pin'),
      itemAction(entry, entry.status === 'disabled' ? '恢复' : '停用', entry.status === 'disabled' ? 'enable' : 'disable'));
    const sourceIds = [...new Set((entry.sources || []).map(source => source.meeting_id).filter(Boolean))];
    if (sourceIds.length === 1 && !entry.meeting_id) controls.append(itemAction(entry, '仅本场适用', 'only_meeting', {meeting_id:sourceIds[0]}));
    controls.append(itemAction(entry, '忘掉', 'forget'));
    row.append(controls);
    return row;
  }
  function renderOverview(data) {
    const overview = data.overview || {paragraphs:[], meetings:[], updated_at:0};
    const canRelearn = (data.sources || []).some(job => job.can_relearn);
    const signature = JSON.stringify([overview, data.entries, data.enabled, data.recipient_match, canRelearn]);
    if (view.overviewSignature === signature) return;
    view.overviewSignature = signature;
    const date = overview.updated_at ? new Date(overview.updated_at * 1000).toLocaleDateString('zh-CN') : '';
    text($('business-memory-updated'), date ? `更新于 ${date}` : '');
    const summary = $('business-memory-summary');
    const entries = new Map((data.entries || []).map(entry => [entry.id, entry]));
    const expanded = new Set([...summary.querySelectorAll('[data-topic][open]')].map(row => row.dataset.topic));
    const rows = (overview.topics || []).map(topic => {
      const node = element('section', 'vera-memory-note');
      const head = element('div', 'vera-memory-audit-head');
      const kindLabel = kinds[topic.kind || entries.get(topic.claims?.[0]?.entry_id)?.kind];
      if (kindLabel) head.append(element('span', 'vera-memory-kind-tag', kindLabel));
      head.append(element('h4', 'vera-memory-topic', topic.title));
      node.append(head);
      for (const claim of topic.claims) {
        const entry = entries.get(claim.entry_id);
        node.append(element('p', 'vera-memory-paragraph', claim.text));
        if (entry?.scope || entry?.meeting_id || entry?.previous_learning) {
          const scopedTitle = entry.meeting_id
            ? (state.home?.meetings?.find(meeting => meeting.id === entry.meeting_id)?.title || '指定会议')
            : '';
          const contextText = [entry.scope, scopedTitle && `仅限 ${scopedTitle}`, entry.previous_learning && '上次整理']
            .filter(Boolean).join(' · ') || claim.scope_label;
          if (contextText) node.append(element('p', 'vera-memory-context', contextText));
        }
        const footer = element('div', 'vera-memory-audit-footer');
        if (entry?.sources?.length) {
          const detail = element('details', 'vera-memory-evidence');
          detail.dataset.topic = claim.entry_id;
          detail.open = expanded.has(claim.entry_id);
          detail.append(element('summary', '', '查看依据'), sourceLinks(entry.sources));
          footer.append(detail);
        } else if (entry?.origin === 'manual') {
          footer.append(element('p', 'vera-memory-context', '你添加的记忆'));
        }
        if (entry && !['forgotten', 'superseded', 'unavailable'].includes(entry.status)) {
          const controls = element('div', 'memory-actions');
          controls.append(action('纠正', () => editEntry(entry)), itemAction(entry, '忘掉', 'forget'));
          footer.append(controls);
        }
        node.append(footer);
      }
      return node;
    });
    const visibleRows = rows.slice(0, 5);
    if (rows.length > visibleRows.length) {
      const more = element('details', 'vera-memory-more');
      more.open = Boolean(summary.querySelector('.vera-memory-more')?.open);
      more.append(element('summary', '', `查看其余 ${rows.length - visibleRows.length} 条记忆`), ...rows.slice(visibleRows.length));
      visibleRows.push(more);
    }
    if (!visibleRows.length) {
      let message = '还没有记忆。可以开启学习，或手动添加一条。';
      if (canRelearn) message = '可以在下方的学习记录中重新整理旧版记忆。';
      else if (data.enabled && data.recipient_match) message = '暂无已生效记忆。学到的内容会显示在这里供检索与核对。';
      visibleRows.push(element('p', 'setting-note memory-empty', message));
    }
    section(summary, ...visibleRows);
    const meetings = overview.meetings || [];
    const entryIds = new Set(meetings.flatMap(meeting => meeting.entries));
    for (const topic of overview.topics || []) {
      for (const claim of topic.claims) entryIds.add(claim.entry_id);
    }
    view.directoryEntries = [...entries.values()].filter(entry => entryIds.has(entry.id));
    text($('business-memory-total'), `${view.directoryEntries.length} 条`);
    text($('business-memory-count'), meetings.length ? `${meetings.length} 场` : '');
    const filter = $('business-memory-directory-meeting');
    const selected = filter.value;
    section(filter, new Option('全部来源会议', ''), ...meetings.map(meeting => new Option(meeting.title, meeting.meeting_id)));
    filter.value = meetings.some(meeting => meeting.meeting_id === selected) ? selected : '';
    const meetingButtons = meetings.map(meeting => {
      const button = action('', () => openDirectory(meeting.meeting_id, button), 'vera-memory-navigation');
      button.append(element('span', '', meeting.title), element('span', '', `${meeting.count} 条记忆`));
      return button;
    });
    section($('business-memory-source-meetings'), ...(meetingButtons.length ? meetingButtons : [
      element('p', 'setting-note', '暂无可按会议查看的记忆。'),
    ]));
    const managed = data.entries.filter(entry => entry.status === 'disabled' || entry.status === 'forgotten');
    $('business-memory-managed').hidden = !managed.length;
    section($('business-memory-managed-entries'), ...managed.map(entryRow));
    renderMemoryDirectory();
  }
  function renderMemoryDirectory() {
    const words = $('business-memory-directory-query').value.trim().toLocaleLowerCase().split(/\s+/).filter(Boolean);
    const meetingId = $('business-memory-directory-meeting').value;
    const meeting = view.data?.overview?.meetings?.find(item => item.meeting_id === meetingId);
    const allowed = meetingId ? new Set(meeting?.entries || []) : null;
    const matches = (view.directoryEntries || []).filter(entry => {
      if (allowed && !allowed.has(entry.id)) return false;
      const searchText = [entry.key, entry.subject, entry.scope, entry.text, kinds[entry.kind],
        ...(entry.aliases || []), ...(entry.sources || []).map(meetingLabel),
        ...(entry.details || []).map(point => point.text)].filter(Boolean).join(' ').toLocaleLowerCase();
      return words.every(word => searchText.includes(word));
    });
    const selected = matches.find(entry => entry.id === view.selectedEntry) || matches[0];
    view.selectedEntry = selected?.id;
    const rows = matches.map(entry => {
      const row = action('', () => selectMemoryEntry(entry), 'vera-memory-index-row');
      row.dataset.entry = entry.id;
      const source = entry.sources?.find(item => item.meeting_id === meetingId) || entry.sources?.[0];
      row.append(element('strong', '', entry.key || entry.subject),
        element('span', '', source ? meetingLabel(source) : entry.subject || '你添加的记忆'));
      return row;
    });
    text($('business-memory-result-count'), `${matches.length} 条记忆`);
    section($('business-memory-entries'), ...rows);
    selectMemoryEntry(selected);
  }
  function selectMemoryEntry(entry) {
    view.selectedEntry = entry?.id;
    for (const row of $('business-memory-entries').children) {
      if (row.dataset.entry === entry?.id) row.setAttribute('aria-current', 'true');
      else row.removeAttribute('aria-current');
    }
    section($('business-memory-detail'), entry ? entryRow(entry) :
      element('p', 'setting-note', '没有找到符合条件的记忆。'));
  }
  function setMemoryPage(library) {
    $('business-memory-home').hidden = library;
    $('business-memory-library').hidden = !library;
  }
  function openDirectory(meetingId, trigger) {
    view.directoryTrigger = trigger;
    view.selectedEntry = null;
    $('business-memory-directory-query').value = '';
    $('business-memory-directory-meeting').value = meetingId;
    renderMemoryDirectory();
    setMemoryPage(true);
    $('business-memory-directory-query').focus();
  }
  $('business-memory-view-all').addEventListener('click', () => openDirectory('', $('business-memory-view-all')));
  $('business-memory-back').addEventListener('click', () => {
    setMemoryPage(false);
    const trigger = view.directoryTrigger;
    (trigger?.isConnected ? trigger : $('business-memory-view-all')).focus();
  });
  for (const id of ['business-memory-directory-query', 'business-memory-directory-meeting']) {
    $(id).addEventListener('input', renderMemoryDirectory);
  }
  function renderExceptions() {
    const sources = view.data?.sources || [];
    const query = $('business-memory-filter').value.trim().toLocaleLowerCase();
    const statusFilter = $('business-memory-status-filter').value;
    const excluded = sources.filter(meeting => meeting.excluded);
    text($('business-memory-exclusion-count'), excluded.length || '');
    const statusLabels = {done:'已学完', running:'学习中', queued:'待学习', failed:'未完成', paused:'已暂停', cancelled:'已取消', skipped:'无定稿转写', not_started:'未加入学习'};
    const canJoin = Boolean(view.data?.enabled && view.data.recipient_match && view.data.model_enabled);
    const busy = Boolean(view.busy || view.loading);
    const matches = sources.filter(meeting => {
      if (statusFilter === 'excluded' && !meeting.excluded) return false;
      if (statusFilter === 'included' && meeting.excluded) return false;
      if (!query) return true;
      const iso = meeting.created_at ? new Date(meeting.created_at * 1000).toLocaleDateString('sv-SE') : '';
      return `${meetingLabel(meeting)} ${iso}`.toLocaleLowerCase().includes(query);
    });
    const rows = matches.map(meeting => {
      const item = element('div', 'business-memory-meeting');
      const info = element('div', 'memory-meeting-info');
      const stateText = meeting.excluded ? '已排除' : statusLabels[meeting.status] || '参与学习';
      const sizeText = meeting.status === 'skipped' ? '' : formatChars(meeting.transcript_chars);
      const meta = [meetingDate(meeting.created_at), stateText, sizeText].filter(Boolean).join(' · ');
      info.append(element('strong', '', meeting.title || '未命名会议'), element('span', 'memory-meeting-meta', meta));
      const controls = element('div', 'memory-actions');
      if (canJoin && !meeting.excluded && meeting.state === 'ended'
          && ['not_started', 'paused', 'cancelled'].includes(meeting.status) && hasLearnableText(meeting)) {
        const joinBtn = action('加入学习', () => {
          const recipient = view.data?.recipient;
          if (!recipient?.recipient_id) return;
          const allowArchive = Boolean(view.data?.quality_trial && archiveAllowedForCurrent(view.data));
          write(`${path}/backfill`, 'POST', {
            recipient_id:recipient.recipient_id,
            meeting_ids:[meeting.meeting_id],
            ...(allowArchive ? {allow_archive_sources:true} : {}),
          }, '已加入学习队列。');
        }, 'text-button');
        joinBtn.disabled = busy;
        controls.append(joinBtn);
      }
      const change = action(meeting.excluded ? '恢复学习' : '排除学习', () => {
        const run = () => write(`${path}/meetings/${encodeURIComponent(meeting.meeting_id)}`, 'PUT',
          {excluded:!meeting.excluded}, meeting.excluded ? '已恢复此会议的学习资格。' : '已排除。只由这场会议支持的记忆也会移除。');
        if (meeting.excluded) run();
        else confirm('排除这场会议的学习？', 'Vera 会停止学习这场会议，并更新依赖它的记忆。往期问答授权单独管理。', '排除学习', run);
      }, 'text-button');
      change.disabled = busy;
      controls.append(change);
      item.append(info, controls);
      return item;
    });
    const empty = query || statusFilter ? '没有匹配的会议。' : '暂无可管理的正式会议。';
    section($('business-memory-meetings'), ...(rows.length ? rows : [element('p', 'setting-note', empty)]));
  }
  function controlLearning(actionName, message) {
    const recipient = view.data?.recipient;
    if (!recipient?.recipient_id) return;
    write(`${path}/learning`, 'POST', {recipient_id:recipient.recipient_id, action:actionName}, message);
  }
  function resumeLearning(interrupted) {
    if (interrupted.length > 0) {
      confirm('继续未完成的学习？',
        `将重新发送此前中断或停止的 ${interrupted.length} 场会议（已完成章节会保留），并继续队列中其余会议。`,
        '继续学习', () => controlLearning('resume', '已继续学习。'));
      return;
    }
    controlLearning('resume', '已继续学习。');
  }
  function renderJobs(data) {
    const sources = data.sources || [];
    const running = sources.find(job => job.status === 'running');
    const queued = sources.filter(job => job.status === 'queued').length;
    const completed = sources.filter(job => job.status === 'done' && !job.can_relearn).length;
    const paused = sources.filter(job => job.status === 'paused').length;
    const userPaused = sources.filter(job => job.status === 'paused' && job.paused_by_user).length;
    const interrupted = sources.filter(job => job.status === 'failed' && !job.excluded
      && ['interrupted', 'stopped'].includes(job.error));
    const learningPaused = Boolean(data.learning_paused);
    const learningAllowed = data.enabled && data.recipient_match && data.model_enabled;
    const active = learningAllowed && Boolean(running || (!learningPaused && (queued || data.scanning_history)));
    const progress = $('business-memory-progress');
    const meter = $('business-memory-progress-meter');
    const actions = $('business-memory-progress-actions');
    const buttons = [];
    const busy = Boolean(view.busy || view.loading);
    let showMeter = false;
    let status = '';
    if (learningAllowed && learningPaused && running) {
      status = `正在暂停（等待「${running.title}」当前步骤完成）…`;
      meter.removeAttribute('value');
      showMeter = true;
      buttons.push(action('立即停止', () => confirm('放弃当前步骤并停止？',
        '已发出的模型请求无法撤回，其结果会被丢弃，队列将保持暂停。建议等待当前步骤完成。',
        '放弃并停止', () => controlLearning('stop', '已停止当前学习。')), 'text-button'));
      buttons.push(action('继续学习', () => resumeLearning(interrupted), 'text-button'));
    } else if (active && running) {
      if (running.learning_phase === 'direct_extract') {
        status = `正在整理「${running.title}」的整场记忆 · ${queued} 场待处理`;
        meter.removeAttribute('value');
      } else if (running.learning_phase === 'chapter_extract' && running.chapter_total > 0) {
        status = `正在整理「${running.title}」 · 第 ${running.chapter_index}/${running.chapter_total} 章 · ${queued} 场待处理`;
        meter.max = running.chapter_total;
        meter.value = Math.max(0, running.chapter_index - 1);
      } else if (running.learning_phase === 'chapter_reduce') {
        status = `正在汇总「${running.title}」的整场记忆 · ${queued} 场待处理`;
        meter.removeAttribute('value');
      } else {
        status = `${running.phase === 'review' ? '正在核对' : '正在学习'}「${running.title}」 · ${queued} 场待处理`;
        if (running.total > 0 && running.phase !== 'review') {
          meter.max = running.total;
          meter.value = running.processed;
          status += ` · 本场 ${running.processed}/${running.total} 段`;
        } else {
          meter.removeAttribute('value');
        }
      }
      showMeter = true;
      buttons.push(action('暂停学习', () => controlLearning('pause', '正在暂停学习，当前步骤完成后将自动停下。'), 'text-button'));
    } else {
      meter.removeAttribute('value');
      const resumable = userPaused + (learningPaused ? queued : 0) + interrupted.length;
      if (active && data.scanning_history) {
        status = `正在查找待学习的会议${queued ? ` · 已找到 ${queued} 场待处理` : ''}`;
        showMeter = true;
        buttons.push(action('暂停学习', () => controlLearning('pause', '已暂停学习。'), 'text-button'));
      } else if (active) {
        status = `等待开始学习 · ${queued} 场待处理`;
        showMeter = true;
        buttons.push(action('暂停学习', () => controlLearning('pause', '已暂停学习。'), 'text-button'));
      } else if (learningAllowed && (learningPaused || userPaused > 0) && resumable > 0) {
        status = `学习已暂停 · ${resumable} 场待继续`;
        buttons.push(action('继续学习', () => resumeLearning(interrupted), 'text-button'));
      } else if (learningAllowed && learningPaused && data.scanning_history) {
        status = '学习已暂停';
        buttons.push(action('继续学习', () => resumeLearning(interrupted), 'text-button'));
      } else if (learningAllowed && interrupted.length > 0) {
        const hasStopped = interrupted.some(job => job.error === 'stopped');
        status = hasStopped
          ? `有 ${interrupted.length} 场已停止或中断的学习`
          : `上次退出时中断了 ${interrupted.length} 场学习`;
        buttons.push(action('继续学习', () => resumeLearning(interrupted), 'text-button'));
      } else if (paused) {
        status = `学习已暂停 · ${paused} 场待恢复`;
      } else if (completed) {
        status = `已学完 ${completed} 场会议`;
      }
    }
    if (active && running && !learningPaused && data.scanning_history) status += ' · 正在查找其余会议';
    for (const button of buttons) button.disabled = busy;
    section(actions, ...buttons);
    progress.hidden = !status;
    meter.hidden = !showMeter;
    text($('business-memory-progress-text'), status);

    const quality = Boolean(data.quality_trial);
    const failed = sources.filter(job => job.status === 'failed' && !job.excluded && (quality || !job.can_relearn));
    const outdated = sources.filter(job => job.can_relearn && (!quality || job.status !== 'failed'));
    const skipped = sources.filter(job => job.status === 'skipped').length;
    const jobSignature = JSON.stringify([quality, learningAllowed, skipped, failed, outdated]);
    if (view.jobSignature !== jobSignature) {
      view.jobSignature = jobSignature;
      renderJobDetails(skipped, failed, outdated, learningAllowed, quality);
    }
    clearTimeout(timer);
    if ((active || (learningAllowed && learningPaused && running)) && onMemoryPage()) {
      timer = setTimeout(() => { if (onMemoryPage() && !confirmDialog.open) open(true); }, 2500);
    }
  }
  function renderJobDetails(skipped, failed, outdated, canRetry, quality) {
    const errors = {outcome_unknown:'学习请求结果未知', interrupted:'上次退出时中断', stopped:'已手动停止',
      invalid_output:'学习结果未通过校验', request_failed:'学习请求失败',
      collection_limit:'议题数量超过当前整理上限', review_limit:'尚未完成定案核对', evidence_unavailable:'定稿依据暂不可用'};
    const nodes = [];
    if (skipped) nodes.push(element('p', 'setting-note', `${skipped} 场暂无定稿转写，已跳过。`));
    if (outdated.length) {
      const line = element('p', 'memory-job-line');
      line.append(element('span', '', `${outdated.length} 场会议可用新版重新整理`));
      const batch = outdated.slice(0, 60);
      if (canRetry) line.append(action('重新整理', () => backfill(batch.map(job => job.meeting_id), true), 'text-button'));
      nodes.push(line);
    }
    for (const job of failed) {
      const line = element('p', 'memory-job-line');
      const isResumable = job.error === 'interrupted' || job.error === 'stopped';
      const result = isResumable
        ? errors[job.error]
        : job.collection_incomplete
        ? errors[job.error] || '材料整理暂停'
        : job.review_pending > 0
        ? `已整理 ${job.review_completed || 0} 条，还有 ${job.review_pending} 条未完成`
        : errors[job.error] || '学习暂停';
      line.append(element('span', '', `${job.title} · ${result}`));
      if (canRetry && (!quality || job.can_relearn)) {
        line.append(action(isResumable ? '继续' : '重试', () => backfill([job.meeting_id], false, isResumable), 'text-button'));
      }
      nodes.push(line);
    }
    section($('business-memory-jobs'), ...nodes);
    text($('business-memory-job-count'), failed.length ? `${failed.length} 场未完成` : '');
    $('memory-learning-records').hidden = !nodes.length;
  }
  function render() {
    const data = view.data;
    if (!data) return;
    settingsForm();
    renderOverview(data);
    renderExceptions();
    renderJobs(data);
    syncedControls();
  }
  function onMemoryPage() { return state.route === 'settings' && !$('memory-view').hidden; }
  async function open(quiet = false) {
    if (!owner() || view.busy) return;
    if (quiet && (view.loading || view.quietLoading)) return view.loading || view.quietLoading;
    if (!quiet && view.loading) return view.loading;
    const target = view;
    const generation = quiet ? target.generation : (target.generation += 1);
    const request = api(path);
    if (quiet) target.quietLoading = request;
    else {
      target.loading = request;
      report('正在读取业务记忆…');
      syncedControls();
    }
    try {
      const data = await request;
      if (view !== target || target.generation !== generation || target.busy) return;
      if (!quiet) report('');
      applyData(data);
    } catch (error) {
      if (view === target && target.generation === generation && !quiet) report(error.message, true);
    } finally {
      if (quiet && target.quietLoading === request) target.quietLoading = null;
      if (!quiet && target.loading === request) {
        target.loading = null;
        if (view === target) syncedControls();
      }
    }
  }
  async function write(url, method, body, success, onSuccess, reportResult = report, errorPrefix = '') {
    if (!owner() || !view.data || view.busy || view.loading) return false;
    const target = view;
    target.generation += 1;
    target.busy = true;
    reportResult('正在保存…');
    syncedControls();
    renderExceptions();
    try {
      const data = await api(url, {method, body});
      if (view !== target) return false;
      onSuccess?.();
      applyData(data);
      reportResult(success);
      if (!onMemoryPage()) notice(success);
      return true;
    } catch (error) {
      if (view === target) {
        const message = errorPrefix ? `${errorPrefix}${error.message}` : error.message;
        reportResult(message, true);
        if (!onMemoryPage()) notice(message, true);
      }
      return false;
    } finally {
      target.busy = false;
      if (view === target) {
        syncedControls();
        renderExceptions();
      }
    }
  }
  function backfill(meetingIds, relearn = false, resuming = false) {
    const recipient = view.data?.recipient;
    if (!view.data?.enabled || !view.data.recipient_match || !view.data.model_enabled || !recipient?.recipient_id || !meetingIds.length) return;
    if (meetingIds.length > 60) { report('一次最多补学 60 场会议。', true); return; }
    if (view.data.quality_trial) {
      confirm(relearn ? '重新整理旧版记忆？' : resuming ? '继续学习？' : '重试学习？',
        `Vera 会按各场会议已有的学习授权向 ${modelName(recipient)} 发送整理所需的资料，可能包括定稿转写、纪要和相关查证结果。`,
        relearn ? '重新整理' : resuming ? '继续学习' : '重试', () => write(`${path}/recheck`, 'POST',
          {recipient_id:recipient.recipient_id, meeting_ids:meetingIds}, '已加入学习队列。'));
      return;
    }
    const title = relearn ? '重新整理旧版记忆？' : resuming ? '继续所选会议学习？' : '补学所选会议？';
    const label = relearn ? '授权并重新整理' : resuming ? '继续学习' : '授权并补学';
    confirm(title, `Vera 会将所选 ${meetingIds.length} 场往期会议的定稿分批发送给 ${modelName(recipient)}，用于整理记忆。`, label, () =>
      write(`${path}/backfill`, 'POST', {recipient_id:recipient.recipient_id, meeting_ids:meetingIds}, '已加入补学队列。'));
  }
  function saveEnabled(enabled, choices = {}, selectedIds = [], allowArchiveForBackfill = false) {
    const data = view.data;
    const recipient = data?.recipient;
    if (!recipient?.recipient_id) return;
    const remembered = data.recipient_match;
    const success = enabled
      ? (selectedIds.length ? `已开启记忆，并将 ${selectedIds.length} 场往期会议加入学习队列。` : '已开启记忆。')
      : '已暂停学习和自动使用。往期问答授权仍可单独管理。';
    write(path, 'PUT', {recipient_id:recipient.recipient_id, enabled,
      realtime:Boolean(remembered && data.realtime), history:Boolean(remembered && data.history), ...choices},
    enabled && selectedIds.length ? '已开启记忆，正在加入所选会议…' : success)
      .then(async saved => {
        if (!saved) return;
        if (choices.allow_history_questions !== undefined) refreshHistory();
        if (enabled && selectedIds.length) {
          await write(`${path}/backfill`, 'POST', {
            recipient_id:recipient.recipient_id,
            meeting_ids:selectedIds,
            ...(allowArchiveForBackfill ? {allow_archive_sources:true} : {}),
          }, success, undefined, report, '记忆已开启，但加入所选往期会议失败：');
        }
      });
  }
  function askConsent() {
    const data = view.data;
    const recipient = data?.recipient;
    if (!recipient?.recipient_id || !data.model_enabled) return;
    confirm('允许 Vera 使用会议记录？',
      `学习时，Vera 会把你选定或今后完成的正式会议发送给 ${modelName(recipient)}。往期问答只在你提问时发送相关摘录。可随时排除某场会议。`,
      '确认使用范围', () => {
        const latest = view.data;
        const latestRecipient = latest?.recipient;
        if (!latestRecipient?.recipient_id) return;
        const selectedIds = [...consentSelected].slice(0, 60);
        const currentArchive = archiveAllowedForCurrent(latest);
        const checkedArchive = Boolean(latest.quality_trial && !currentArchive
          && !$('business-memory-consent-archive').disabled && $('business-memory-consent-archive').checked);
        const allowArchive = currentArchive || checkedArchive;
        const choices = {
          learn_completed:false,
          learn_future:$('business-memory-consent-learn').checked,
          allow_history_questions:$('business-memory-consent-ask').checked,
          ...(checkedArchive ? {allow_archive_sources:true} : {}),
        };
        saveEnabled(true, choices, selectedIds, allowArchive);
      }, true, false);
  }
  function askHistoryBackfill() {
    const data = view.data;
    const recipient = data?.recipient;
    if (!data?.enabled || !data.recipient_match || !data.model_enabled || !recipient?.recipient_id) return;
    confirm('选择往期会议加入学习',
      `勾选要由 ${modelName(recipient)} 整理记忆的往期会议。不会修改你的自动学习或往期问答默认授权。`,
      '加入学习队列', () => {
        const latest = view.data;
        const latestRecipient = latest?.recipient;
        const selectedIds = [...consentSelected].slice(0, 60);
        if (!latestRecipient?.recipient_id || !selectedIds.length) return;
        const allowArchive = Boolean(latest.quality_trial && archiveAllowedForCurrent(latest));
        write(`${path}/backfill`, 'POST', {
          recipient_id:latestRecipient.recipient_id,
          meeting_ids:selectedIds,
          ...(allowArchive ? {allow_archive_sources:true} : {}),
        }, `已将 ${selectedIds.length} 场往期会议加入学习队列。`);
      }, true, true);
  }
  $('business-memory-refresh').addEventListener('click', () => open());
  $('business-memory-filter').addEventListener('input', renderExceptions);
  $('business-memory-status-filter').addEventListener('change', renderExceptions);
  $('business-memory-enable-history').addEventListener('click', askHistoryBackfill);
  $('business-memory-enable-archive').addEventListener('click', () => {
    const data = view.data;
    if (!data?.quality_trial || !data.recipient_match) return;
    if (data.archive_sources_allowed) {
      const enabled = Boolean(data.enabled && data.recipient_match);
      confirm('停止从纪要和查证结果学习？',
        'Vera 会撤回所有会议的这项授权，并移除依赖这些材料的已整理记忆。',
        '撤回授权', () => saveEnabled(enabled, {allow_archive_sources:false}));
      return;
    }
    if (!data.enabled || !data.recipient_match) return;
    confirm('允许从纪要和查证结果学习？',
      `整理记忆时，Vera 可把已获准学习的会议纪要（含你保存的修订）和相关查证结果发送给 ${modelName(data.recipient)}。`,
      '允许学习', () => saveEnabled(true, {allow_archive_sources:true}));
  });
  $('business-memory-enabled').addEventListener('change', event => {
    const enable = event.target.checked;
    settingsForm();
    if (enable && !(view.data?.recipient_match && (view.data?.learn_completed || view.data?.learning_consent === true))) askConsent();
    else saveEnabled(enable);
  });
  $('business-memory-entry-cancel').addEventListener('click', finishEdit);
  $('business-memory-entry-form').addEventListener('submit', event => {
    event.preventDefault();
    const reportEntry = (message, error = false) => result('business-memory-entry-result', message, error);
    const field = key => $(`business-memory-${key}`).value.trim();
    const body = {kind:field('kind'), subject:field('subject'), key:field('key'), text:field('text'),
      scope:field('scope'), aliases:field('aliases').split(/[,，]/).map(alias => alias.trim()).filter(Boolean),
      effective_on:field('effective') || null, pinned:Boolean(view.edit?.pinned)};
    if (!body.subject || !body.key || !body.text) { reportEntry('请填写项目或对象、名称和内容。', true); return; }
    const entry = view.edit;
    if (entry) body.expected_version = entry.version;
    write(entry ? `${path}/entries/${encodeURIComponent(entry.id)}` : `${path}/entries`, entry ? 'PATCH' : 'POST', body,
      entry ? '已保存纠正。' : '已添加记忆。', finishEdit,
      (message, error) => ($('business-memory-library').hidden ? reportEntry : report)(message, error));
  });

  function renderUsed(node, entries, meetingId, questionId, openPreference) {
    const usable = owner() && Array.isArray(entries) && entries.length;
    node.hidden = !usable;
    section(node);
    if (!usable) return;
    node.append(element('h3', '', '本题相关的业务记忆'));
    for (const entry of entries) {
      const row = element('article', 'business-memory-entry');
      row.append(element('p', 'field-help', [entry.subject, entry.scope,
        entry.status === 'conflict' ? '口径冲突，本次未使用' : '已用于查证'].filter(Boolean).join(' · ')),
        element('p', 'business-memory-copy', entry.text), sourceLinks(entry.sources));
      const controls = element('div', 'memory-actions');
      controls.append(action('纠正', async () => {
        openPreference('memory');
        await open(true);
        const full = view.data?.entries?.find(item => item.id === entry.id);
        if (full) editEntry(full);
        else report('这条记忆已更改或不可用。', true);
      }, 'text-button'));
      const change = (kind, title, prompt, label, message) => confirm(title, prompt, label, async () => {
        const body = {action:kind, expected_version:entry.version, meeting_id:meetingId};
        const origin = view;
        if (!view.data) await open(true);
        if (view !== origin) return;
        if (!view.data) { notice('请先重新读取这条记忆。', true); return; }
        if (await write(`${path}/entries/${encodeURIComponent(entry.id)}/action`, 'POST', body, message)) refreshMeeting?.();
      });
      controls.append(action('仅本场适用', () => change('only_meeting', '仅在当前会议使用？', 'Vera 将停止在其他场次使用这条记忆。', '仅本场适用', '已收窄记忆范围。'), 'text-button'),
        action('忘掉', () => change('forget', '忘掉这条记忆？', '会议原话仍可主动查询。', '忘掉', '已忘掉这条记忆。'), 'text-button'));
      if (entry.status !== 'conflict') controls.append(action('与本场无关', async () => {
        const body = {action:'irrelevant', expected_version:entry.version, meeting_id:meetingId, question_id:questionId};
        if (await write(`${path}/entries/${encodeURIComponent(entry.id)}/action`, 'POST', body, '本场将跳过这条记忆。')) refreshMeeting?.();
      }, 'text-button'));
      row.append(controls);
      node.append(row);
    }
  }
  function forgetMeeting() {
    const wasLoaded = view.data;
    reset();
    if (wasLoaded && onMemoryPage()) open();
  }
  function reset() {
    clearTimeout(timer);
    confirmAction = null;
    if (confirmDialog.open) confirmDialog.close();
    text($('business-memory-confirm-copy'), '');
    view = newView();
    report('');
    for (const id of listIds) section($(id));
    $('memory-learning-records').hidden = true;
    $('business-memory-managed').hidden = true;
    $('business-memory-progress').hidden = true;
    $('business-memory-progress-meter').removeAttribute('value');
    text($('business-memory-progress-text'), '');
    for (const id of ['business-memory-updated', 'business-memory-total', 'business-memory-count', 'business-memory-exclusion-count',
      'business-memory-job-count', 'business-memory-result-count']) text($(id), '');
    $('business-memory-filter').value = '';
    $('business-memory-status-filter').value = '';
    $('business-memory-consent-search').value = '';
    consentSelected.clear();
    $('business-memory-directory-query').value = '';
    section($('business-memory-directory-meeting'), new Option('全部来源会议', ''));
    setMemoryPage(false);
    setEdit();
    settingsForm();
    syncedControls();
  }
  return {open, reset, forgetMeeting, renderUsed};
}
