"""Exercise the browser's meeting isolation and the explicit history controls."""

from pathlib import Path
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]


HARNESS = r"""
const assert = require('node:assert/strict');
let selectedModel = {model_profile_id:'fixture-model', model_profile_version:'fixture-version'};
globalThis.window = {
  matchMedia:()=>({matches:false,addEventListener(){}}),
  history:{replaceState(_, __, hash){ location.hash=hash; }},
  confirm:()=>true,
  createAskModelPicker:()=>({refresh:async()=>true, reset(){}, close(){},
    selection:()=>selectedModel, ready:()=>Boolean(selectedModel.model_profile_id)}),
};
globalThis.location = {hash:''};
class Node {
  constructor(tag, copy = '') {
    Object.assign(this, {tag, textContent:copy, children:[], dataset:{}, events:{}, value:'',
      attributes:{}, disabled:false, open:false, maxLength:1000, isConnected:true});
  }
  append(...items) { this.children.push(...items); }
  replaceChildren(...items) {
    this.children.forEach(node => { if (!items.includes(node)) node.isConnected=false; });
    items.forEach(node => { node.isConnected=true; });
    this.children=items;
  }
  addEventListener(name, run) { this.events[name]=run; }
  querySelector(selector) {
    if (selector === 'label') return this.label ||= new Node('label');
    if (selector === '.vera-memory-more') return all(this).find(node => node.className==='vera-memory-more');
    return all(this).find(node => node.tag==='button' && !node.disabled);
  }
  querySelectorAll(selector) {
    if (selector === '[data-topic][open]') return all(this).filter(node => node.dataset.topic && node.open);
    return all(this).filter(node => node.tag===selector);
  }
  setAttribute(name,value) { this.attributes[name]=value; }
  removeAttribute(name) { delete this.attributes[name]; }
  reset() {}
  send(name) { return this.events[name]?.({target:this,preventDefault(){}}); }
  showModal() { this.open=true; }
  close() { this.open=false; this.send('close'); }
  focus() { document.activeElement=this; }
}
globalThis.Option = class extends Node {
  constructor(copy,value) { super('option',copy); this.value=value; }
};
const all = node => [node, ...node.children.flatMap(all)];
const nodes = new Map();
const $ = id => {
  if (!nodes.has(id)) nodes.set(id, new Node(id));
  return nodes.get(id);
};
const documentEvents = {};
const document = globalThis.document = {body:new Node('body'), hidden:false, querySelector(){},
  addEventListener(name, run) { documentEvents[name]=run; }};
const copy = () => all($('ask-chat')).map(node => node.textContent).join(' ');
const action = label => all($('ask-chat')).find(node => node.tag==='button' && node.textContent===label);
const state = {token:'fixture', authGeneration:1, route:'meeting', home:{member:{role:'owner'}, capabilities:{model_enabled:true}}};
const calls = [];
const sourceCalls = [];
let historyRows = [];
const savedTurns = new Map();
function api(path, options) {
  if (path === '/live/v2/ask/sessions') return Promise.resolve({sessions:historyRows});
  if (path.startsWith('/live/v2/ask/session/') && !options?.method) {
    const saved = savedTurns.get(path.split('/').at(-1));
    return saved instanceof Error ? Promise.reject(saved) : Promise.resolve(saved || {meeting_id:state.meetingId, turns:[]});
  }
  return new Promise((resolve,reject) => calls.push({path,...options,resolve,reject}));
}
require(process.argv[1]);
$('ask-scope-panel').hidden=true;
$('business-memory-home').hidden=false;
$('business-memory-library').hidden=true;
const memory = window.createWorkbenchMemory({api, state, $, element:(tag,className,value)=>Object.assign(new Node(tag,value),{className}),
  text:(node,value)=>node.textContent=value, date:()=>null, transcriptStamp:()=>'', notice(){},
  locateCitation(){}, openTranscriptSource(ref){ sourceCalls.push(['transcript',ref]); },
  openSummarySource(ref){ sourceCalls.push(['summary',ref]); }, openManualResearch(){}, openPreference(){}, openPermissions(){},
  setRoute(route, _, entry){ state.route=route; $('vera-view').hidden=route!=='vera'; memory.enter(entry); }});
const turn = async () => { await new Promise(resolve => setImmediate(resolve)); };
const last = () => calls.at(-1);
function open(id) {
  memory.closeAsk();
  state.route=id ? 'meeting' : 'meetings';
  state.meetingId=id;
  state.snapshot=id ? {meeting:{id, title:id, state:'ended'}} : null;
  if (id) memory.openAsk($('trigger'));
  else { state.route='vera'; $('vera-view').hidden=false; memory.enter(); }
}
function ask(question) {
  $('ask-input').value=question;
  $('ask-input').send('input');
  $('ask-form').send('submit');
}
(async () => {
"""


class AskUIRegressionTests(unittest.TestCase):
    def run_script(self, script, path):
        result = subprocess.run(
            ["node", "-e", script, str(ROOT / path)],
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def run_scenario(self, body):
        script = HARNESS + body + "\n})().catch(error => { console.error(error); process.exitCode=1; });"
        self.run_script(script, "static/workbench-memory.js")

    def test_model_reload_mid_submit_preserves_draft_and_makes_no_request(self):
        self.run_scenario(r"""
open();
await turn();
$('ask-input').value='保留这条问题';
$('ask-input').send('input');
assert.equal($('ask-send').disabled,false);
selectedModel={};
$('ask-form').send('submit');
assert.equal($('ask-send').disabled,true);
assert.equal($('ask-input').value,'保留这条问题');
assert.equal(calls.length,0);
""")

    def test_deleted_history_keeps_model_focus_and_the_meeting_entry_draft(self):
        self.run_scenario(r"""
open('a');
await turn();
$('ask-input').value='未发送的会议草稿';
$('ask-input').send('input');
historyRows=[{session_id:'stale',meeting_id:'b',title:'会话 B'}];
savedTurns.set('stale',Object.assign(new Error('已删除'),{code:'ask_session_closed'}));
open('a');
await turn();
all($('ask-history')).find(node=>node.tag==='button').send('click');
assert.equal(location.hash,'#vera/stale');
$('ask-model-button').focus();
await turn();
assert.equal(location.hash,'#vera');
assert.equal(document.activeElement,$('ask-model-button'));
open('a');
assert.equal($('ask-input').value,'未发送的会议草稿');
""")

    def test_switching_meetings_defers_display_and_fences_clear(self):
        self.run_scenario(r"""
open('meeting-a');
ask('A 的方案怎么定？');
assert.equal(last().path, '/live/v2/meetings/meeting-a/ask/workspace-session');
assert.deepEqual(last().body, {});
last().resolve({session_id:'session-a'});
await turn();
const askA=last();
open('meeting-b');
ask('B 有什么决定？');
last().resolve({session_id:'session-b'});
await turn();
const askB=last();
askA.resolve({status:'answered',turn_id:'turn-a'});
await turn();
assert.equal(last(),askB,'A stays tentative while its dialog is closed');
assert.doesNotMatch(copy(),/A 的方案/);
askB.resolve({status:'answered',turn_id:'turn-b'});
await turn();
assert.deepEqual(last().body,{session_id:'session-b',turn_id:'turn-b',display:true});
last().resolve({status:'answered',turn_id:'turn-b',answer:'B 的独立回答',citations:[]});
await turn();
assert.match(copy(),/B 的独立回答/);
open('meeting-a');
const displayA=last();
assert.equal(displayA.path, '/live/v2/ask');
assert.deepEqual(displayA.body,{session_id:'session-a',turn_id:'turn-a',display:true});
$('ask-clear').send('click');
assert.equal(last().method,'DELETE');
assert.deepEqual(last().body,{});
assert.equal(last().path, '/live/v2/ask/session/session-a');
last().resolve({cleared:true});
displayA.resolve({status:'answered',turn_id:'turn-a',answer:'A 的旧回答'});
await turn();
assert.doesNotMatch(copy(),/A 的旧回答|A 的方案/);
savedTurns.set('session-b', {meeting_id:'meeting-b',turns:[{question:'B 有什么决定？',answer:'B 的独立回答',status:'answered',meeting_id:'meeting-b'}]});
open('meeting-b');
await turn();
assert.match(copy(),/B 的独立回答/);
""")

    def test_history_choice_and_approval_use_the_intended_turn(self):
        self.run_scenario(r"""
open('meeting-a');
ask('上次怎么定？');
last().resolve({session_id:'session-a'});
await turn();
last().resolve({status:'choose',turn_id:'turn-a',candidates:[
  {meeting_id:'history-a',title:'往期甲'},{meeting_id:'history-b',title:'往期乙'},
]});
await turn();
assert.equal($('ask-send').disabled,true);
assert.equal(calls.length,2);
action('往期乙').send('click');
assert.deepEqual(last().body,{session_id:'session-a',turn_id:'turn-a',meeting_id:'history-b'});
last().resolve({status:'approve',turn_id:'turn-a',approval_id:'approval-b',
  meeting:{title:'往期乙'},recipient:{name:'测试模型',base_url:'https://example.invalid'},
  topic:'<i> 先前的提问',
  citations:[{text:'<script> 这是原话'}]});
await turn();
assert.equal(calls.length,3,'Preparing the preview must not send approval');
assert.match(copy(),/测试模型/);
assert.match(copy(),/沿用议题：<i> 先前的提问/);
assert.match(copy(),/<script> 这是原话/);
action('仅允许本次').send('click');
assert.deepEqual(last().body,{session_id:'session-a',turn_id:'turn-a',approval_id:'approval-b'});
last().resolve({status:'answered',turn_id:'turn-a'});
await turn();
assert.deepEqual(last().body,{session_id:'session-a',turn_id:'turn-a',display:true});
last().reject(new Error('往期授权已撤回'));
await turn();
assert.doesNotMatch(copy(),/这是原话/);
assert.match($('ask-result').textContent,/授权已撤回/);
assert.equal($('ask-input').value,'上次怎么定？');
""")

    def test_logout_discards_tentative_display_and_late_session_creation(self):
        self.run_scenario(r"""
open('meeting-a');
ask('页面隐藏时收到的回答');
last().resolve({session_id:'session-a'});
await turn();
document.hidden=true;
last().resolve({status:'answered',turn_id:'turn-a'});
await turn();
open('meeting-b');
ask('退出时还未创建成功的会话');
const creation=last();
state.authGeneration+=1;
memory.reset();
state.authGeneration+=1; // Sign back in using the same access code.
open('meeting-a');
document.hidden=false;
documentEvents.visibilitychange();
creation.resolve({session_id:'session-b'});
await turn();
assert.equal(last(),creation,'An old login cannot request display or cleanup under a new login');
assert.doesNotMatch(copy(),/页面隐藏时收到的回答|退出时还未创建成功的会话/);
assert.equal($('ask-input').value,'');
""")

    def test_old_history_error_cannot_change_settings_after_logout(self):
        self.run_scenario(r"""
memory.openSettings();
const [business, history]=calls;
business.resolve({});
history.resolve({recipient:{recipient_id:'recipient-a'},meetings:[{meeting_id:'history-a',title:'往期甲',allowed:true}]});
await turn();
$('memory-history-filter').value='甲'; $('memory-history-filter').send('input');
const revoke=all($('memory-history')).find(node => node.tag==='button' && node.textContent==='撤回授权');
revoke.send('click');
assert.equal(last().method,'PUT');
last().resolve({allowed:false});
await turn();
const oldRefresh=last();
state.authGeneration+=1;
memory.reset();
state.authGeneration+=1;
memory.openSettings();
const newHistory=last();
calls.at(-2).resolve({});
newHistory.resolve({meetings:[]});
await turn();
oldRefresh.reject(new Error('旧登录的请求失败'));
await turn();
assert.equal($('memory-history-result').textContent,'');
assert.equal($('memory-history-retry').hidden,true);
""")

    def test_authentication_fences_late_unauthorized_responses(self):
        self.run_script(r"""
const assert = require('node:assert/strict');
const source = require('node:fs').readFileSync(process.argv[1],'utf8');
const state = {token:'same-access-code', authGeneration:1};
const requests = [], nodes = new Map();
const $ = id => { if (!nodes.has(id)) nodes.set(id, {}); return nodes.get(id); };
const fetch = (path, options) => new Promise(resolve => requests.push({path, options, resolve}));
const readable = value => value;
let loggedOut=0, workbenchReady=false, pendingRecordingMeetingId='';
const logout = () => { loggedOut+=1; state.authGeneration+=1; state.token=''; };
const setSync=()=>{}, rememberToken=()=>{}, renderMeetingOptions=()=>{}, renderCapabilities=()=>{}, renderSnapshot=()=>{};
const readRoute=async()=>{}, nativeAvailable=()=>false, text=(node,message)=>node.textContent=message;
eval(source.slice(source.indexOf('  async function api('),source.indexOf('  function resetSignatures('))
  + source.slice(source.indexOf('  async function login('),source.indexOf('  function renderMeetingOptions('))
  + '; globalThis.request=api; globalThis.signIn=login;');
const reply = (index, status) => requests[index].resolve({ok:status===200, status, json:async()=>({})});
(async () => {
  const oldAsk=request('/live/v2/meetings/a/ask');
  logout();
  const initial=signIn('obsolete');
  const replacement=signIn('same-access-code');
  reply(2,200);
  await replacement;
  reply(1,401);
  await initial;
  reply(0,401);
  await assert.rejects(oldAsk,{status:401});
  assert.equal(loggedOut,1,'The old request and old startup cannot log out a later login');
  assert.equal(state.token,'same-access-code');
  assert.equal(requests[0].options.headers.Authorization,requests[2].options.headers.Authorization);
  const current=request('/live/v2/settings/memory/history');
  reply(3,401);
  await assert.rejects(current,{status:401});
  assert.equal(loggedOut,2,'A current 401 still logs out');
  const badLogin=signIn('wrong');
  reply(4,401);
  await badLogin;
  assert.equal(loggedOut,3);
  assert.match($('login-error').textContent,/401/);
})().catch(error => { console.error(error); process.exitCode=1; });
""", "static/workbench.js")

    def test_exact_citation_refuses_a_revised_transcript_even_if_already_visible(self):
        self.run_script(r"""
const assert = require('node:assert/strict');
const source = require('node:fs').readFileSync(process.argv[1],'utf8');
const state = {route:'meeting',meetingId:'a',snapshot:{segments:[],transcript_page:{revision_epoch:1}},
  transcriptHistory:null,transcriptNavigationSequence:0};
const rows = [{dataset:{segmentId:'segment'},focus(){focused=true;},scrollIntoView(){}}];
const fields={'follow-transcript':{checked:true},'transcript-list':{children:rows}};
const $=id=>fields[id];
let focused=false, message='', revision=2;
const api=async path=>{
  assert.match(path,/\/a\/segments\?before=43$/);
  return {revision_epoch:1,segments:[{segment_id:'segment',revision}]};
};
const setMeetingTab=()=>{}, notice=value=>message=value, renderTranscripts=()=>{}, retracted=()=>false;
eval(source.slice(source.indexOf('  async function locateSearchSegment('),source.indexOf('  async function locateAskCitation('))
  + ';globalThis.locate=locateSearchSegment;');
(async () => {
  const citation={segment_id:'segment',revision:1,event_seq:42};
  await locate(citation,'a',true);
  assert.match(message,/已更正/);
  assert.equal(focused,false);
  revision=1;
  await locate(citation,'a',true);
  assert.equal(focused,true);
})().catch(error=>{console.error(error);process.exitCode=1;});
""", "static/workbench.js")

    def test_history_preview_cancel_waits_for_server_and_deletion_removes_prior_answer(self):
        self.run_scenario(r"""
open('meeting-a');
ask('上一场定了什么？');
last().resolve({session_id:'session-a'});
await turn();
last().resolve({status:'approve',turn_id:'turn-a',approval_id:'approval-a',
  meeting:{meeting_id:'history-a',title:'往期甲'},recipient:{name:'测试模型'},citations:[{text:'往期原话'}]});
await turn();
action('取消本轮').send('click');
assert.deepEqual(last().body,{session_id:'session-a',turn_id:'turn-a',cancel:true});
assert.match(copy(),/往期原话/);
assert.equal(action('仅允许本次').disabled,true);
last().resolve({status:'cancelled',turn_id:'turn-a'});
await turn();
assert.doesNotMatch(copy(),/往期原话|上一场定了什么/);
ask('上一场的决定是什么？');
last().resolve({status:'answered',turn_id:'turn-b',source_meeting_id:'history-a'});
await turn();
last().resolve({status:'answered',turn_id:'turn-b',source_meeting_id:'history-a',
  answer:'关于已删除来源的回答',citations:[]});
await turn();
assert.match(copy(),/关于已删除来源的回答/);
memory.forgetMeeting('history-a');
assert.doesNotMatch(copy(),/关于已删除来源的回答/);
assert.match(copy(),/这条回答的会议依据已删除或修订/);
ask('再查一下上一场？');
last().resolve({status:'choose',turn_id:'turn-c',candidates:[
  {meeting_id:'history-b',title:'往期乙'},{meeting_id:'history-c',title:'往期丙'},
]});
await turn();
memory.forgetMeeting('history-c');
assert.doesNotMatch(copy(),/往期乙|往期丙/);
assert.equal($('ask-input').value,'再查一下上一场？');
""")

    def test_global_partial_approval_and_reopened_history_keep_the_selected_scope(self):
        self.run_scenario(r"""
state.home.meetings=[{id:'a',title:'会议 A',state:'ended'},{id:'b',title:'会议 B',state:'ended'}];
open(null);
assert.equal($('ask-scope-button').textContent,'全部会议');
ask('这两场的决定是什么？');
assert.deepEqual(last().body,{});
last().resolve({session_id:'global'});
await turn();
last().resolve({status:'approve',turn_id:'turn-a',approval_id:'permit-b',can_use_available:true,
  meetings:[{meeting_id:'b',title:'会议 B'}],recipient:{name:'夹具模型'},citations:[{meeting_id:'b',title:'会议 B',text:'B 待授权发言'}]});
await turn();
assert.match(copy(),/夹具模型/);
assert.match(copy(),/B 待授权发言/);
action('仅用已授权会议回答').send('click');
assert.deepEqual(last().body,{session_id:'global',turn_id:'turn-a',use_available:true});
last().resolve({status:'answered',turn_id:'turn-a'});
await turn();
last().resolve({status:'answered',turn_id:'turn-a',meeting_id:null,answer:'A 的口径',coverage:[{meeting_id:'a',title:'会议 A'}]});
await turn();
assert.match(copy(),/回答依据 · 会议 A/);
assert.doesNotMatch(copy(),/B 待授权发言/);
historyRows=[{session_id:'global',meeting_id:null,title:'这两场的决定是什么？'}];
savedTurns.set('global',{meeting_id:null,turns:[{question:'这两场的决定是什么？',status:'answered',answer:'A 的口径',meeting_id:'a'}]});
state.authGeneration+=1;
memory.reset();
open('b');
await turn();
all($('ask-history')).find(node=>node.tag==='button').send('click');
await turn();
assert.match(copy(),/A 的口径/);
assert.equal($('ask-scope-button').textContent,'会议 A');
all($('ask-scope')).find(node=>node.textContent==='会议 B').send('click');
ask('那谁负责？');
assert.deepEqual(last().body,{session_id:'global',question:'那谁负责？',scope_meeting_id:'b',...selectedModel});
""")

    def test_business_learning_requires_explicit_consent_for_the_visible_recipient(self):
        self.run_scenario(r"""
const model={recipient_id:'local-recipient',name:'当前文字模型',base_url:'https://example.invalid'};
const initial={enabled:false,realtime:false,history:false,recipient_match:false,model_enabled:true,
  recipient:model,entries:[],sources:[
    {meeting_id:'meeting-b',title:'会议 B',state:'ended',status:'not_started',transcript_chars:12000},
    {meeting_id:'meeting-c',title:'会议 C',state:'ended',status:'not_started',transcript_chars:32000},
  ]};
state.route='memory';
memory.openSettings();
assert.equal(calls.length,2);
calls[0].resolve(initial);
calls[1].resolve({meetings:[{meeting_id:'meeting-b',title:'会议 B',allowed:true,excluded:false}]});
await turn();
assert.equal($('business-memory-enabled').checked,false);
// Exclusion and history lists show meetings by default without requiring keyword search.
const excludeButtons=all($('business-memory-meetings')).filter(node=>node.tag==='button' && node.textContent==='排除学习');
assert.equal(excludeButtons.length,2);
assert.ok(excludeButtons.every(btn=>btn.disabled===false));
assert.equal(all($('memory-history')).filter(node=>node.tag==='button' && node.textContent==='撤回授权').length,1);
$('business-memory-enabled').checked=true; $('business-memory-enabled').send('change');
assert.equal($('business-memory-confirm').open,true);
assert.match($('business-memory-confirm-copy').textContent,/当前文字模型/);
assert.equal($('business-memory-consent-history').hidden,false);
// By default no past meetings are pre-selected; estimate shows guidance.
assert.match($('business-memory-consent-estimate').textContent,/未选择往期会议/);
assert.equal(calls.length,2,'Opening the disclosure cannot authorize or send data');
$('business-memory-confirm').close();
assert.equal(calls.length,2);
$('business-memory-enabled').checked=true; $('business-memory-enabled').send('change');
// Select one past meeting and verify estimate updates with char count & time range.
const boxes=all($('business-memory-consent-meetings')).filter(node=>node.tag==='input');
assert.equal(boxes.length,2);
boxes[0].checked=true; boxes[0].send('change');
assert.match($('business-memory-consent-estimate').textContent,/已选 1 场.*1\.2 万字.*分钟/);
$('business-memory-consent-ask').checked=false;
$('business-memory-confirm-form').send('submit');
assert.equal(last().path,'/live/v2/settings/business-memory');
assert.deepEqual(last().body,{recipient_id:'local-recipient',enabled:true,realtime:false,history:false,
  learn_completed:false,learn_future:true,allow_history_questions:false});
last().resolve({...initial,enabled:true,learn_completed:false,learning_consent:true,recipient_match:true});
await turn();
// Only the explicitly selected past meeting is sent to backfill (not all past meetings).
assert.equal(last().path,'/live/v2/settings/business-memory/backfill');
assert.deepEqual(last().body,{recipient_id:'local-recipient',meeting_ids:['meeting-b']});
last().resolve({...initial,enabled:true,learn_completed:false,learning_consent:true,recipient_match:true});
await turn();
assert.equal($('business-memory-enabled').checked,true);
// Status dropdown filters the exclusion list cleanly.
$('business-memory-status-filter').value='excluded'; $('business-memory-status-filter').send('change');
assert.equal(all($('business-memory-meetings')).filter(node=>node.tag==='button').length,0);
$('business-memory-status-filter').value=''; $('business-memory-status-filter').send('change');
$('business-memory-filter').value='会议 B'; $('business-memory-filter').send('input');
assert.equal(all($('business-memory-meetings')).filter(node=>node.tag==='button' && node.textContent==='排除学习').length,1);
// Clicking "选择往期会议加入学习" when already enabled uses history-only mode and does NOT overwrite defaults.
$('business-memory-enable-history').send('click');
assert.equal($('business-memory-confirm').open,true);
assert.equal($('business-memory-consent-defaults').hidden,true);
assert.equal($('business-memory-confirm-submit').disabled,true);
const histBoxes=all($('business-memory-consent-meetings')).filter(node=>node.tag==='input');
histBoxes[1].checked=true; histBoxes[1].send('change');
assert.equal($('business-memory-confirm-submit').disabled,false);
$('business-memory-confirm-form').send('submit');
assert.equal(last().path,'/live/v2/settings/business-memory/backfill');
assert.deepEqual(last().body,{recipient_id:'local-recipient',meeting_ids:['meeting-c']});
last().resolve({...initial,enabled:true,learn_completed:false,learning_consent:true,recipient_match:true});
await turn();
// History Q&A status dropdown filters cleanly.
$('memory-history-status-filter').value='excluded'; $('memory-history-status-filter').send('change');
assert.equal(all($('memory-history')).filter(node=>node.tag==='button').length,0);
$('memory-history-status-filter').value='allowed'; $('memory-history-status-filter').send('change');
assert.equal(all($('memory-history')).filter(node=>node.tag==='button' && node.textContent==='撤回授权').length,1);
""")

    def test_memory_library_searches_published_entries_and_returns_to_the_home(self):
        self.run_scenario(r"""
const archive={meeting_id:'alpha',title:'上线评审',summary_anchor:'saved-field',revision:2};
const transcript={meeting_id:'beta',title:'交付复盘',segment_id:'evidence-2',revision:1};
const decision={id:'decision',version:3,key:'上线顺序',kind:'rule',subject:'上线',scope:'试点阶段',
  text:'先验收再上线。',status:'ready',origin:'learned',sources:[archive,transcript],
  details:[{text:'验收材料包括数据样本。',sources:[archive]}]};
const manual={id:'manual',version:1,key:'校验规范',kind:'rule',subject:'平台',text:'固定规范。',
  status:'ready',origin:'manual',sources:[]};
const stale={...decision,id:'stale',key:'已经失效的说法',status:'unavailable',text:''};
const eligible={enabled:false,entries:[decision,manual,stale],sources:[],overview:{
  topics:[{id:'decision',kind:'rule',title:'上线 · 上线顺序',claims:[{entry_id:'decision',text:decision.text,scope_label:decision.scope}]},
    {id:'manual',kind:'rule',title:'平台 · 校验规范',claims:[{entry_id:'manual',text:manual.text}]}],
  meetings:[{meeting_id:'alpha',title:'上线评审',count:1,entries:['decision']},
    {meeting_id:'beta',title:'交付复盘',count:1,entries:['decision']}],
}};
const get = id => all($(id)).map(node => node.textContent).join(' ');
const matchButton = (id, copy) => all($(id)).find(node => node.tag==='button' && node.textContent===copy);
state.route='settings';
memory.openSettings();
calls[0].resolve(eligible);
calls[1].resolve({meetings:[]});
await turn();
assert.equal($('business-memory-home').hidden,false);
assert.equal($('business-memory-library').hidden,true);
assert.equal($('business-memory-total').textContent,'2 条','Count shared entries once');
assert.match(get('business-memory-summary'),/业务口径.*上线 · 上线顺序.*先验收再上线/);
assert.doesNotMatch(get('business-memory-summary'),/怎么做？|指什么？|怎么核实？/);
assert.ok(matchButton('business-memory-summary','纠正'));
assert.ok(matchButton('business-memory-summary','忘掉'));
assert.equal(matchButton('business-memory-summary','纠正').disabled,false);
// Audit card context must not repeat subject/key already displayed in topic header.
assert.doesNotMatch(get('business-memory-summary'),/上线 · 上线顺序 · 试点阶段/);
// Clicking 纠正 directly from the audit panel opens the edit form cleanly.
matchButton('business-memory-summary','纠正').send('click');
assert.equal($('memory-settings').open,true);
assert.equal($('business-memory-edit').open,true);
assert.equal(document.activeElement,$('business-memory-subject'));
$('business-memory-entry-cancel').send('click');
$('business-memory-view-all').send('click');
assert.equal($('business-memory-home').hidden,true);
assert.equal($('business-memory-library').hidden,false);
assert.equal($('business-memory-result-count').textContent,'2 条记忆');
assert.equal(document.activeElement,$('business-memory-directory-query'));
assert.match(get('business-memory-entries'),/上线顺序.*校验规范/);
assert.doesNotMatch(get('business-memory-entries'),/已经失效/);
assert.match(get('business-memory-detail'),/查看做法细节.*验收材料包括数据样本/);
await matchButton('business-memory-detail','上线评审 · 纪要修订').send('click');
await matchButton('business-memory-detail','交付复盘').send('click');
assert.deepEqual(sourceCalls,[['summary',archive],['transcript',transcript]]);
$('business-memory-directory-query').value='数据样本 试点';
$('business-memory-directory-query').send('input');
assert.equal($('business-memory-result-count').textContent,'1 条记忆');
matchButton('business-memory-detail','纠正').send('click');
assert.equal($('business-memory-library').hidden,true);
assert.equal($('memory-settings').open,true);
assert.equal(document.activeElement,$('business-memory-subject'));
$('business-memory-entry-cancel').send('click');
assert.equal($('business-memory-library').hidden,false);
assert.equal($('business-memory-directory-query').value,'数据样本 试点');
$('business-memory-back').send('click');
assert.equal($('business-memory-home').hidden,false);
assert.equal(document.activeElement,$('business-memory-view-all'));
const meeting = $('business-memory-source-meetings').children[1];
meeting.send('click');
assert.equal($('business-memory-directory-meeting').value,'beta');
assert.equal($('business-memory-directory-query').value,'');
assert.equal($('business-memory-result-count').textContent,'1 条记忆');
$('business-memory-back').send('click');
assert.equal(document.activeElement,meeting);
assert.equal(calls.length,2,'Page navigation and filtering should not write or authorize anything');
""")

    def test_partial_learning_keeps_the_retry_action_in_learning_records(self):
        self.run_scenario(r"""
const recipient={recipient_id:'configured-recipient',name:'文字模型'};
state.route='settings';
memory.openSettings();
calls[0].resolve({enabled:true,recipient_match:true,model_enabled:true,quality_trial:true,recipient,entries:[],
  sources:[{meeting_id:'prior',title:'往期评审',status:'failed',error:'invalid_output',can_relearn:true,
    review_completed:2,review_pending:1}]});
calls[1].resolve({meetings:[]});
await turn();
assert.equal($('memory-learning-records').hidden,false);
const nodes=all($('business-memory-jobs'));
assert.ok(nodes.some(node=>node.textContent.includes('已整理 2 条，还有 1 条未完成')));
assert.ok(nodes.some(node=>node.tag==='button' && node.textContent==='重试'));
assert.equal(calls.length,2);
""")

    def test_quality_trial_rechecks_with_original_authorization(self):
        self.run_scenario(r"""
const recipient={recipient_id:'configured-recipient',name:'文字模型'};
const initial={enabled:true,recipient_match:true,model_enabled:true,quality_trial:true,recipient,entries:[],
  sources:[{meeting_id:'prior',title:'往期评审',status:'done',can_relearn:true}]};
state.route='settings';
memory.openSettings();
calls[0].resolve(initial);
calls[1].resolve({meetings:[]});
await turn();
all($('business-memory-jobs')).find(node=>node.textContent==='重新整理').send('click');
assert.doesNotMatch($('business-memory-confirm-submit').textContent,/授权/);
assert.equal(calls.length,2);
$('business-memory-confirm-form').send('submit');
assert.equal(last().path,'/live/v2/settings/business-memory/recheck');
assert.deepEqual(last().body,{recipient_id:'configured-recipient',meeting_ids:['prior']});
last().resolve({...initial,sources:[]});
await turn();
$('business-memory-enable-archive').send('click');
assert.match($('business-memory-confirm-copy').textContent,/保存的修订.*查证结果/);
$('business-memory-confirm-form').send('submit');
assert.deepEqual(last().body,{recipient_id:'configured-recipient',enabled:true,realtime:false,history:false,
  allow_archive_sources:true});
last().resolve({...initial,sources:[],archive_sources_allowed:true});
await turn();
assert.equal($('business-memory-enable-archive').hidden,false);
assert.match($('business-memory-enable-archive').textContent,/停止从纪要/);
$('business-memory-enable-archive').send('click');
assert.equal($('business-memory-confirm-submit').textContent,'撤回授权');
$('business-memory-confirm-form').send('submit');
assert.deepEqual(last().body,{recipient_id:'configured-recipient',enabled:true,realtime:false,history:false,
  allow_archive_sources:false});
""")

    def test_answer_feedback_sends_the_actual_source_meeting(self):
        self.run_scenario(r"""
open('meeting-a');
await turn();
ask('上一场怎么定的？');
assert.equal(last().path,'/live/v2/meetings/meeting-a/ask/workspace-session');
last().resolve({session_id:'session-a'});
await turn();
last().resolve({status:'answered',turn_id:'turn-a',source_meeting_id:'history-b'});
await turn();
last().resolve({status:'answered',turn_id:'turn-a',source_meeting_id:'history-b',answer:'往期决定',citations:[]});
await turn();
action('反馈写法').send('click');
await turn();
assert.equal(last().path,'/live/v2/settings/memory');
last().resolve({styles:[{key:'order',label:'内容顺序',options:[{value:'decision_first',label:'先写结论'}]}]});
await turn();
$('memory-feedback-choice').value=JSON.stringify(['order','decision_first']);
$('memory-feedback-choice').send('change');
$('memory-feedback-form').send('submit');
assert.equal(last().path,'/live/v2/meetings/meeting-a/memory-feedback');
assert.deepEqual(last().body,{key:'order',value:'decision_first',surface:'answer',session_id:'session-a',
  turn_id:'turn-a',source_meeting_id:'history-b'});
""")

    def test_memory_progress_displays_phases_pause_resume_stop_and_interrupted_state(self):
        self.run_scenario(r"""
const recipient={recipient_id:'configured-recipient',name:'文字模型'};
const base={enabled:true,recipient_match:true,model_enabled:true,quality_trial:true,learning_paused:false,recipient,entries:[]};
state.route='settings';
memory.openSettings();
calls[0].resolve({...base,sources:[
  {meeting_id:'m1',title:'季度复盘',status:'running',learning_phase:'chapter_extract',chapter_index:2,chapter_total:4,processed:0,total:120},
  {meeting_id:'m2',title:'成本讨论',status:'queued',processed:0,total:90},
  {meeting_id:'m3',title:'往期纪要',status:'failed',error:'interrupted',can_relearn:true},
]});
calls[1].resolve({meetings:[]});
await turn();
// Buttons inside learning records must be re-enabled once openSettings() loading completes.
const initialResume=all($('business-memory-jobs')).find(node=>node.tag==='button' && node.textContent==='继续');
assert.ok(initialResume);
assert.equal(initialResume.disabled,false);
initialResume.send('click');
assert.equal($('business-memory-confirm-title').textContent,'继续学习？');
assert.equal($('business-memory-confirm-submit').textContent,'继续学习');
$('business-memory-confirm').close();

assert.equal($('business-memory-progress-text').textContent,'正在整理「季度复盘」 · 第 2/4 章 · 1 场待处理');
assert.equal($('business-memory-progress-meter').max,4);
assert.equal($('business-memory-progress-meter').value,1);
const pauseBtn=all($('business-memory-progress-actions')).find(node=>node.textContent==='暂停学习');
assert.ok(pauseBtn);
assert.equal(pauseBtn.disabled,false);
pauseBtn.send('click');
assert.equal(last().path,'/live/v2/settings/business-memory/learning');
assert.deepEqual(last().body,{recipient_id:'configured-recipient',action:'pause'});
last().resolve({...base,learning_paused:true,sources:[
  {meeting_id:'m1',title:'季度复盘',status:'running',learning_phase:'direct_extract',processed:0,total:120},
  {meeting_id:'m2',title:'成本讨论',status:'paused',paused_by_user:true,processed:0,total:90},
]});
await turn();
assert.match($('business-memory-progress-text').textContent,/正在暂停（等待「季度复盘」当前步骤完成）/);
const stopBtn=all($('business-memory-progress-actions')).find(node=>node.textContent==='立即停止');
assert.ok(stopBtn);
stopBtn.send('click');
assert.equal($('business-memory-confirm-title').textContent,'放弃当前步骤并停止？');
$('business-memory-confirm-form').send('submit');
assert.deepEqual(last().body,{recipient_id:'configured-recipient',action:'stop'});
last().resolve({...base,learning_paused:true,sources:[
  {meeting_id:'m1',title:'季度复盘',status:'failed',error:'stopped',can_relearn:true},
  {meeting_id:'m2',title:'成本讨论',status:'paused',paused_by_user:true,processed:0,total:90},
  {meeting_id:'m3',title:'往期纪要',status:'failed',error:'interrupted',can_relearn:true},
]});
await turn();
assert.equal($('business-memory-progress-text').textContent,'学习已暂停 · 3 场待继续');
const recordNodes=all($('business-memory-jobs'));
assert.ok(recordNodes.some(node=>node.textContent.includes('季度复盘 · 已手动停止')));
assert.ok(recordNodes.some(node=>node.textContent.includes('往期纪要 · 上次退出时中断')));
const rowContinue=recordNodes.find(node=>node.tag==='button' && node.textContent==='继续');
assert.ok(rowContinue);
assert.equal(rowContinue.disabled,false);

const resumeBtn=all($('business-memory-progress-actions')).find(node=>node.textContent==='继续学习');
assert.ok(resumeBtn);
resumeBtn.send('click');
assert.equal($('business-memory-confirm-title').textContent,'继续未完成的学习？');
$('business-memory-confirm-form').send('submit');
assert.deepEqual(last().body,{recipient_id:'configured-recipient',action:'resume'});
last().resolve({...base,learning_paused:false,sources:[
  {meeting_id:'m1',title:'季度复盘',status:'running',learning_phase:'chapter_reduce',processed:120,total:120},
]});
await turn();
assert.equal($('business-memory-progress-text').textContent,'正在汇总「季度复盘」的整场记忆 · 0 场待处理');

// Auto-learning opt-out paused jobs (paused_by_user: false) must not render a resume button.
memory.openSettings();
calls.at(-2).resolve({...base,learning_paused:false,sources:[
  {meeting_id:'m4',title:'自动暂停会议',status:'paused',paused_by_user:false,processed:0,total:50},
]});
last().resolve({meetings:[]});
await turn();
assert.equal($('business-memory-progress-text').textContent,'学习已暂停 · 1 场待恢复');
assert.equal(all($('business-memory-progress-actions')).filter(node=>node.tag==='button').length,0);
""")

    def test_consent_dialog_defaults_archive_sources_checked_and_allows_unchecking(self):
        self.run_scenario(r"""
const recipient={recipient_id:'configured-recipient',name:'文字模型'};
const initial={enabled:false,recipient_match:false,model_enabled:true,quality_trial:true,
  archive_sources_allowed:false,recipient,entries:[],sources:[]};
state.route='settings';
memory.openSettings();
calls[0].resolve(initial);
calls[1].resolve({meetings:[]});
await turn();
$('business-memory-enabled').checked=true; $('business-memory-enabled').send('change');
assert.equal($('business-memory-confirm').open,true);
assert.equal($('business-memory-consent-archive-line').hidden,false);
assert.equal($('business-memory-consent-archive').checked,true);
$('business-memory-consent-archive').checked=false;
$('business-memory-confirm-form').send('submit');
assert.equal(last().path,'/live/v2/settings/business-memory');
assert.equal(last().body.allow_archive_sources,undefined);
""")

    def test_render_turn_derives_answer_basis_from_cited_meetings(self):
        self.run_scenario(r"""
open(null);
ask('后训练怎么定？');
last().resolve({session_id:'global'});
await turn();
last().resolve({status:'answered',turn_id:'turn-1'});
await turn();
last().resolve({
  status:'answered',turn_id:'turn-1',meeting_id:null,
  answer:'按会议 2 口径执行 SFT。',
  coverage:[{meeting_id:'a',title:'1126 大模型护盾'},{meeting_id:'b',title:'1201 星澜大模型'}],
  citations:[{meeting_id:'b',title:'1201 星澜大模型',text:'直接进 SFT 可以。'}]
});
await turn();
assert.match(copy(),/回答依据 · 1201 星澜大模型/);
assert.doesNotMatch(copy(),/回答依据 · .*1126 大模型护盾/);
""")
