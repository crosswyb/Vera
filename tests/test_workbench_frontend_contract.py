"""Keep local workbench UI bindings, endpoint patterns and native host in sync."""

from collections import Counter
from html.parser import HTMLParser
from pathlib import Path
import re
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]


class Document(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.nodes = []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        self.nodes.append((tag, dict(attrs)))


class WorkbenchFrontendContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.doc = Document((ROOT / 'templates/workbench.html').read_text())
        cls.ids = Counter(attrs['id'] for _, attrs in cls.doc.nodes if 'id' in attrs)
        scripts = [a['src'] for t, a in cls.doc.nodes if t == 'script' and 'src' in a]
        cls.js = '\n'.join((ROOT / src.lstrip('/')).read_text() for src in scripts)

    def test_control_bindings_and_dialog_targets_exist_once(self):
        self.assertFalse([key for key, n in self.ids.items() if n != 1])
        bound = set(re.findall(r"\$\('([\w-]+)'\)", self.js))
        self.assertIn('access-code', bound)
        self.assertFalse(bound - self.ids.keys())
        for _, attrs in self.doc.nodes:
            for name in ('for', 'aria-controls', 'aria-labelledby', 'aria-describedby', 'data-close-dialog'):
                for target in (attrs.get(name) or '').split():
                    self.assertIn(target, self.ids, f'{name}={target}')
            if attrs.get('href', '').startswith('#i-'):
                self.assertIn(attrs['href'][1:], self.ids)

    def test_dedicated_operation_forms_remain_reachable(self):
        forms = {a['id'] for t, a in self.doc.nodes if t == 'form' and 'id' in a}
        required = set('login-form transcript-form service-settings-form meeting-form import-form permissions-form question-form ask-form memory-rule-form memory-feedback-form search-query-form rename-meeting-form delete-meeting-form end-form switch-form'.split())
        self.assertFalse(required - forms)
        for form in required:
            self.assertRegex(self.js, rf"\$\('{form}'\)\.addEventListener\('submit'")

    def test_feishu_and_general_settings_use_themed_cards(self):
        cards = {
            attrs.get('id') or attrs.get('aria-labelledby')
            for tag, attrs in self.doc.nodes
            if tag == 'section' and 'service-card' in (attrs.get('class') or '')
        }
        self.assertIn('feishu-section', cards)
        self.assertIn('update-settings-title', cards)
        self.assertIn('appearance-title', cards)
        self.assertIn('storage-settings-title', cards)
        self.assertIn('archive-settings-title', cards)

    def test_live_transcript_timestamp_survives_delayed_delivery(self):
        script = r"""
const assert = require('node:assert/strict');
const src = require('node:fs').readFileSync(process.argv[1], 'utf8');
const functionBody = src.slice(src.indexOf('  function segmentTime('), src.indexOf('  function time('));
const getSegmentTime = eval(functionBody + '; segmentTime');
const occurred_at = '2026-12-01T10:40:32Z';
const received_at = '2026-12-01T10:40:57Z';
for (const source of ['system', 'microphone']) {
  assert.equal(getSegmentTime({source, occurred_at, received_at}), occurred_at);
  assert.equal(getSegmentTime({source, received_at}), received_at);
}
assert.equal(getSegmentTime({source:'manual', occurred_at, received_at}), received_at);
"""
        subprocess.run(['node', '-e', script, str(ROOT / 'static/workbench.js')], check=True)

    def test_editing_custom_model_name_preserves_pending_key_clear(self):
        script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const src = fs.readFileSync(process.argv[1], 'utf8');
const state = {clearModelKey: true};
const fields = {'service-model-name': {value:'saved'}, 'service-model-url': {value:'example'}, 'service-model-profile': {value:''}};
const $ = id => fields[id];
const saved = {};
const matchingModelProfile = (_, url, name) => name === 'saved' ? saved : null;
const modelProfiles = () => [saved];
const fn = src.slice(src.indexOf('  function syncCustomSelection()'), src.indexOf("  $('service-model-name').addEventListener('input'"));
eval(fn + '; globalThis.syncSelection = syncCustomSelection;');
for (const name of ['new', 'saved']) {
  fields['service-model-name'].value = name;
  syncSelection();
  assert.equal(state.clearModelKey, true);
  assert.equal(fields['service-model-profile'].value, name === 'saved' ? '0' : '');
}
"""
        subprocess.run(['node', '-e', script, str(ROOT / 'static/workbench.js')], check=True)

    def test_speech_consent_is_cleared_when_destination_or_source_changes(self):
        script = r"""
const assert = require('node:assert/strict');
globalThis.window = {};
require(process.argv[1]);
const nodes = new Map();
const $ = id => {
  if (!nodes.has(id)) nodes.set(id, {addEventListener() {}, checked:false});
  return nodes.get(id);
};
const saved = (revision, destination) => ({revision, speech: {live_provider:'dashscope', providers:{dashscope:{destinations:{live:destination}}}}});
const state = {token:'fixture', home:{member:{role:'owner'}}, serviceSettings:saved(1, 'wss://initial.example')};
let refreshed = saved(2, 'wss://initial.example');
const speech = window.createSpeechSettings({
  api: async (path) => { assert.equal(path, '/live/v2/settings'); return refreshed; },
  state, $, text: (node, value) => { node.textContent = value; },
  renderRuntime: () => speech.renderUpload('meeting', speech.scope('live', ['system'])),
});
(async () => {
  const oldScope = speech.scope('live', ['system']);
  speech.renderUpload('meeting', oldScope);
  $('meeting-upload-agree').checked = true;
  assert.equal((await speech.checkScope('live', ['system'], oldScope)).revision, 2);
  assert.equal($('meeting-upload-agree').checked, true);
  refreshed = saved(3, 'wss://changed.example');
  await assert.rejects(speech.checkScope('live', ['system'], oldScope), /接收地址已变化/);
  assert.equal($('meeting-upload-agree').checked, false);
  assert.match($('meeting-upload-scope').textContent, /changed.example/);
  $('meeting-upload-agree').checked = true;
  assert.equal(speech.renderUpload('meeting', speech.scope('live', ['system', 'microphone'])), false);
  assert.equal($('meeting-upload-agree').checked, false);
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        subprocess.run(['node', '-e', script, str(ROOT / 'static/workbench-speech.js')], check=True)

    def test_native_release_does_not_confirm_live_capture_finish(self):
        script = r"""
const assert = require('node:assert/strict');
const src = require('node:fs').readFileSync(process.argv[1], 'utf8');
const state = {native:{meetingId:'meeting-active', inputKind:'live', canStop:true}};
const window = new EventTarget();
const requests = [];
const nativePost = (action, meeting) => requests.push([action, meeting]);
const emit = detail => window.dispatchEvent(new CustomEvent('zsjh-native-state', {detail}));
const source = src.slice(src.indexOf('  async function stopCaptureAndWait()'), src.indexOf('  function calendarDate('));
eval(source + '; globalThis.waitForCapture = stopCaptureAndWait;');
(async () => {
  let completed = false;
  const waiting = waitForCapture().then(result => { completed = true; return result; });
  assert.deepEqual(requests, [['stopCapture', 'meeting-active']]);
  emit({meetingId:null});
  emit({meetingId:null, captureFinishMeetingId:'another-meeting', captureFinish:'complete'});
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(completed, false);
  emit({meetingId:null, captureFinishMeetingId:'meeting-active', captureFinish:'with_gaps'});
  assert.equal(await waiting, 'with_gaps');
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        subprocess.run(['node', '-e', script, str(ROOT / 'static/workbench.js')], check=True)

    def test_browser_keeps_native_command_and_event_contract(self):
        swift = (ROOT / 'native/Sources/DesktopHost/DesktopHost.swift').read_text()
        commands = set(re.findall(r"nativePost\('([A-Za-z]+)'", self.js))
        required = set('checkModel chooseAudioFile chooseOutputDirectory importAudioFile installModel openMeetingAudio openMicrophoneSettings openOutput requestState setAudioSource setThemePreference setLayoutPreference startCapture stopCapture workbenchConnected workbenchConnectionFailed'.split())
        self.assertFalse(required - commands)
        for command in commands:
            self.assertIn('"' + command + '"', swift)
        for marker in ('zsjh-native-state', 'zsjh-storage-changed', '__ZSJH_WORKBENCH_ACCESS__'):
            self.assertIn(marker, self.js)
            self.assertIn(marker, swift)
        for marker in ('themePreference', '__ZSJH_THEME_PREFERENCE__', 'layoutPreference', '__ZSJH_LAYOUT_PREFERENCE__'):
            self.assertIn(marker, self.js)
            self.assertIn(marker, swift)

    def test_desktop_reload_never_falls_back_to_manual_login(self):
        login = next(attrs for _, attrs in self.doc.nodes if attrs.get('id') == 'login')
        self.assertIn('hidden', login, 'The login panel must start hidden before scripts run.')
        script = r"""
const assert = require('node:assert/strict');
const vm = require('node:vm');
const src = require('node:fs').readFileSync(process.argv[1], 'utf8');
const boot = src.slice(src.indexOf("  if (nativeAvailable()) {\n    const access"), src.lastIndexOf('})();'));
const auth = src.slice(src.indexOf('  function rememberToken('), src.indexOf('  function renderMeetingOptions('));
async function load({desktop, access, unavailable, saved='', routePending=false}) {
  const nodes = new Map();
  const $ = id => {
    if (!nodes.has(id)) nodes.set(id, {hidden:true, replaceChildren() {}});
    return nodes.get(id);
  };
  const state = {token:'', artifactCache:new Map(), artifactRequests:new Map()};
  const calls = [], messages = [];
  const run = vm.createContext({
    $, state, window:{__ZSJH_WORKBENCH_ACCESS__:access}, nativeAvailable:() => desktop,
    sessionStorage:{getItem(){ calls.push('read browser storage'); return saved; }, setItem(){}, removeItem(){}},
    setSync(){}, api:async () => {
      calls.push(state.token);
      if (unavailable) throw new TypeError('Type error');
      return {meetings:[]};
    },
    closeMeetingSearch(){}, materialShelf:{}, feishu:{reset(){}}, speech:{reset(){}}, meetingSearch:{},
    resetSignatures(){}, document:{querySelectorAll:() => []},
    renderMeetingOptions(){}, renderCapabilities(){}, renderSnapshot(){},
    readRoute:() => routePending ? new Promise(() => {}) : Promise.resolve(),
    nativePost:action => messages.push(action),
  });
  vm.runInContext('let preference, workbenchReady, pendingRecordingMeetingId;' + auth + boot, run);
  await new Promise(resolve => setImmediate(resolve));
  return {manual:$('login').hidden === false, workspace:$('workspace').hidden === false, calls, messages};
}
(async () => {
  const connected = {manual:false, workspace:true, calls:['local-owner'], messages:['workbenchConnected', 'requestState']};
  assert.deepEqual(await load({desktop:true, access:'local-owner'}), connected);
  assert.deepEqual(await load({desktop:true, access:'local-owner', routePending:true}),
    {...connected, messages:['workbenchConnected']});
  assert.deepEqual(await load({desktop:true, access:'local-owner', unavailable:true}),
    {manual:false, workspace:false, calls:['local-owner'], messages:['workbenchConnectionFailed']});
  assert.deepEqual(await load({desktop:true}),
    {manual:false, workspace:false, calls:[], messages:['workbenchConnectionFailed']});
  assert.deepEqual(await load({desktop:true, access:'local-owner'}), connected);
  assert.deepEqual(await load({desktop:false}),
    {manual:true, workspace:false, calls:['read browser storage'], messages:[]});
  assert.deepEqual(await load({desktop:false, saved:'browser-member'}),
    {manual:false, workspace:true, calls:['read browser storage', 'browser-member'], messages:[]});
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        subprocess.run(['node', '-e', script, str(ROOT / 'static/workbench.js')], check=True)

    def test_unconfirmed_delivery_does_not_invent_an_audio_time_range(self):
        script = r"""
const assert = require('node:assert/strict');
globalThis.window = {};
globalThis.document = {createElement: () => ({children:[], append(...items){this.children.push(...items);}, addEventListener(){}})};
require(process.argv[1]);
const nodes = new Map();
const $ = id => {
  if (!nodes.has(id)) nodes.set(id, {addEventListener(){}, replaceChildren(...items){this.items=items;}});
  return nodes.get(id);
};
const speech = window.createSpeechSettings({
  api:async()=>{}, state:{}, $, text:(node, value)=>{node.textContent=value;},
  audioTime:value=>`time:${value}`, renderRuntime:()=>{},
});
speech.renderMeeting({capture_epochs:{test:{gaps:[
  {code:'delivery_incomplete'}, {source:'microphone', start_ms:1000, end_ms:2000},
]}}}, false);
const [unknown, timed] = $('speech-gap-items').items;
const allText = node => [node.textContent || '', ...(node.children || []).map(allText)].join(' ');
assert.match(allText(unknown), /部分转写未确认/);
assert.doesNotMatch(allText(unknown), /time:|00:00/);
assert.match(allText(timed), /time:1000–time:2000/);
assert.match($('speech-gap-count').textContent, /2 处转写缺失或中断/);
assert.doesNotMatch($('speech-gap-count').textContent, /核对|校对|错词/);
"""
        subprocess.run(['node', '-e', script, str(ROOT / 'static/workbench-speech.js')], check=True)

    def test_audio_file_status_does_not_merge_stale_live_native_services(self):
        script = r"""
const assert = require('node:assert/strict');
globalThis.window = {};
function node() { return {children:[], dataset:{}, append(...items){this.children.push(...items);}, replaceChildren(...items){this.children=items;}, addEventListener(){}}; }
globalThis.document = {createElement: node};
require(process.argv[1]);
const nodes = new Map(), $ = id => { if (!nodes.has(id)) nodes.set(id, node()); return nodes.get(id); };
const state = {home:{member:{role:'owner'}}, native:{transcription:{microphone:{provider:'dashscope', state:'running'}}}};
const speech = window.createSpeechSettings({api:async()=>{}, state, $, nativeAvailable:()=>true,
  postNative:()=>{}, text:(node, value)=>{node.textContent=value;}, audioTime:value=>String(value), renderRuntime:()=>{}});
speech.renderMeeting({id:'file-meeting', input_kind:'audio_file', audio_import:{provider:'deepseek', state:'completed'},
  transcription:{file:{provider:'deepseek', state:'stopped'}}, state:'ended', recordings:[]}, true);
assert.match($('speech-meeting-state').textContent, /选定的音频文件.*DeepSeek 官方 ASR/);
assert.doesNotMatch($('speech-meeting-state').textContent, /阿里云百炼/);
"""
        subprocess.run(['node', '-e', script, str(ROOT / 'static/workbench-speech.js')], check=True)

    def test_speech_gap_shows_cause_chain_and_opens_the_matching_recording(self):
        script = r"""
const assert = require('node:assert/strict');
globalThis.window = {};
function node() {
  return {children:[], listeners:{}, append(...items){this.children.push(...items);},
    addEventListener(kind, fn){this.listeners[kind]=fn;}, replaceChildren(...items){this.children=items;}};
}
globalThis.document = {createElement: node};
require(process.argv[1]);
const nodes = new Map(), $ = id => {
  if (!nodes.has(id)) nodes.set(id, node());
  return nodes.get(id);
};
const gap = {capture_epoch:'broken', source:'system', start_ms:1000, end_ms:2000,
  code:'speech_model_unavailable', provider:'apple_local', causes:[
    {provider:'dashscope', code:'speech_input_overflow', detail:'待转写的音频积压，已停止当前识别。'},
    {provider:'apple_local', code:'speech_model_unavailable', detail:'Apple 中文识别无法启动。'},
  ]};
const meeting = {id:'meeting', state:'active', capture_epochs:{broken:{gaps:[gap]}}, recordings:[
  {id:'older', epoch:'old', source:'system', state:'saved'},
  {id:'correct', epoch:'broken', source:'system', state:'saved'},
]};
const state = {home:{member:{role:'owner'}}, snapshot:{meeting, speech_gaps:[gap]}};
const messages = [];
const speech = window.createSpeechSettings({api:async()=>{}, state, $, nativeAvailable:()=>true,
  postNative:message=>messages.push(message), text:(node, value)=>{node.textContent=value;},
  audioTime:value=>`time:${value}`, renderRuntime:()=>{},
});
speech.renderMeeting(meeting, false);
const allText = n => [n.textContent || '', ...n.children.map(allText)].join(' ');
const item = $('speech-gap-items').children[0];
assert.match(allText(item), /time:1000–time:2000/);
assert.match(allText(item), /阿里云百炼.*音频积压.*Apple 中文识别.*无法启动/s);
assert.match(allText(item), /speech_model_unavailable/);
assert.doesNotMatch(allText(item), /识别文字需要校对|识别错了/);
const play = item.children.find(child=>child.textContent === '打开原录音');
assert.ok(play && !play.disabled);
play.listeners.click();
assert.deepEqual(messages, [{action:'openMeetingAudio', meetingId:'meeting', fileId:'correct'}]);
// A recording saved after the first render must make playback available.
meeting.recordings[1].state = 'recording';
speech.renderMeeting(meeting, false);
assert.ok($('speech-gap-items').children[0].children.find(n=>n.textContent === '打开原录音').disabled);
meeting.recordings[1].state = 'saved';
speech.renderMeeting(meeting, false);
assert.equal($('speech-gap-items').children[0].children.find(n=>n.textContent === '打开原录音').disabled, false);
"""
        subprocess.run(['node', '-e', script, str(ROOT / 'static/workbench-speech.js')], check=True)

    def test_browser_retains_server_backed_operations(self):
        calls = re.findall(r"api\([`'](/live/v2/[^`']+)[`']", self.js)
        paths = {re.sub(r'\$\{[^}]+\}', '{}', call.partition('?')[0]) for call in calls}
        required = {'/live/v2/' + p for p in ('home', 'meetings', 'settings', 'storage', 'settings/test/{}', 'artifacts/{}', 'questions/{}', 'questions/{}/actions')}
        required.add('/live/v2/meetings/{}')
        required |= {'/live/v2/meetings/{}/' + p for p in ('snapshot', 'segments', 'transcript', 'utterances', 'questions', 'permissions', 'controls', 'demo', 'deletion', 'summary', 'files/{}', 'files/retry')}
        self.assertFalse(required - paths)

    def test_settings_offer_recovery_for_an_unavailable_live_apple_model(self):
        script = r"""
const assert = require('node:assert/strict');
const src = require('node:fs').readFileSync(process.argv[1], 'utf8');
const render = src.match(/  function renderSettings\(\) \{[\s\S]*?\n  \}/)[0];
const bindCheck = src.split('\n').find(line => line.includes("$('check-model').addEventListener"));
const nodes = new Map();
const $ = id => {
  if (!nodes.has(id)) nodes.set(id, {
    addEventListener(_event, callback) { this.onClick = callback; },
    click() { if (!this.disabled) this.onClick(); },
  });
  return nodes.get(id);
};
const state = {native:{ready:true, modelState:'downloadable', fileModelState:'installed'}};
const messages = [];
const nativePost = action => messages.push(action);
const noop = () => {};
const speech = {activeProvider: () => 'apple_local', render: noop};
const text = (node, value) => { node.textContent = value; };
const nativeAvailable = () => true;
const requestLimitsText = () => '';
const renderUpdates = noop, renderProviderSettings = noop, renderStorageSettings = noop;
eval(render + '\n' + bindCheck + `
state.native.meetingId = 'meeting';
renderSettings();
assert.match($('settings-audio-state').textContent, /实时 待安装 · 文件 已就绪/);
assert.match($('settings-model-state').textContent, /请安装/);
assert.equal($('check-model').disabled, true);
assert.equal($('install-model').disabled, true);
state.native.meetingId = null;
renderSettings();
assert.equal($('install-model').disabled, false);
state.native.modelState = 'downloading';
renderSettings();
assert.match($('settings-model-state').textContent, /完成后可重新检查/);
assert.equal($('check-model').disabled, false);
assert.equal($('install-model').disabled, true);
$('check-model').click();
assert.deepEqual(messages, ['checkModel']);
state.native.modelState = 'installed';
renderSettings();
assert.equal($('install-model').textContent, '已安装');
assert.equal($('install-model').disabled, true);
state.native.fileModelState = 'downloading';
renderSettings();
assert.equal($('check-model').disabled, false);
assert.equal($('install-model').disabled, true);
`);
"""
        subprocess.run(['node', '-e', script, str(ROOT / 'static/workbench.js')], check=True)

    def test_meeting_summary_failure_exposes_structured_reason(self):
        self.assertIn('summaryFailureReason', self.js)
        self.assertIn('source_ref_not_in_transcript', self.js)
        self.assertIn('自动修正后仍未通过校验', self.js)

    def test_storage_refresh_ignores_stale_sessions_and_reloads_after_native_change(self):
        """Exercise actual async loader: a picker event cannot be lost behind a GET."""
        script = r"""
const assert = require('node:assert/strict');
const source = require('node:fs').readFileSync(process.argv[1], 'utf8');
const loader = source.slice(source.indexOf('  async function loadStorageSettings('), source.indexOf('  function providerMessage('));
const state = {token:'owner', home:{}, storageRequest:null, storageSettings:null, storageError:'', storageRefreshPending:false};
const requests=[];
const api = path => new Promise((resolve,reject) => { assert.equal(path,'/live/v2/storage'); requests.push({resolve,reject}); });
const renderStorageSettings=()=>{};
eval(loader + '; globalThis.load = loadStorageSettings;');
(async()=>{
  const first=load();
  await load(true);
  assert.equal(requests.length,1);
  requests[0].resolve({output_root:'/old'});
  await first;
  assert.equal(requests.length,2);
  requests[1].resolve({output_root:'/new'});
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(state.storageSettings.output_root,'/new');
  const oldSession=load(true);
  state.token='new-owner'; state.storageRequest=null; state.storageSettings=null;
  const newSession=load(true);
  requests[2].resolve({output_root:'/stale'});
  await oldSession;
  assert.equal(state.storageSettings,null);
  requests[3].resolve({output_root:'/new-session'});
  await newSession;
  assert.equal(state.storageSettings.output_root,'/new-session');
  const failed=load(true);
  requests[4].reject(new Error('synthetic unavailable'));
  await failed;
  assert.match(state.storageError,/synthetic unavailable/);
  assert.equal(state.storageSettings.output_root,'/new-session');
  assert.equal(state.storageRequest,null);
})().catch(error=>{console.error(error);process.exitCode=1;});
"""
        result = subprocess.run(['node', '-e', script, str(ROOT / 'static/workbench.js')],
                                text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_open_files_folder_targets_the_current_meeting_even_before_files_exist(self):
        panel = (ROOT / 'templates/workbench.html').read_text().split('id="meeting-files-panel"', 1)[1].split('</section>', 1)[0]
        self.assertIn('id="open-files-folder"', panel)
        self.assertIn("$('open-files-folder').addEventListener('click', openMeetingFolder)", self.js)
        script = r"""
const assert = require('node:assert/strict');
const src = require('node:fs').readFileSync(process.argv[1], 'utf8');
const state = {meetingId:'first', snapshot:{meeting:{id:'first', directory:'first-dir', state:'active'}}};
const posts = [];
const window = {webkit:{messageHandlers:{workbench:{postMessage:msg => posts.push(msg)}}}};
const handlers = src.slice(src.indexOf('  function nativeAvailable()'), src.indexOf('  async function stopCaptureAndWait('));
eval(handlers + '; globalThis.click = openMeetingFolder;');
click();
state.meetingId = 'second';
click(); // Previous snapshot has not been replaced yet.
state.snapshot.meeting = {id:'second', directory:'second-dir', state:'ended'};
click();
state.snapshot.meeting.directory = '';
click();
state.snapshot = null;
click();
state.snapshot = {meeting:{id:'second', directory:'second-dir', state:'active'}};
delete window.webkit;
click();
assert.deepEqual(posts, [{action:'openOutput',meetingId:'first'},{action:'openOutput',meetingId:'second'}]);
"""
        result = subprocess.run(['node', '-e', script, str(ROOT / 'static/workbench.js')],
                                text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_unavailable_recording_reports_storage_without_claiming_audio_loss(self):
        script = r"""
const assert=require('node:assert/strict');
const source=require('node:fs').readFileSync(process.argv[1],'utf8');
const render=source.slice(source.indexOf('  function renderMeetingFiles() {'),source.indexOf('  function renderMeetingMarkdown('));
const element=(tag,cls='',value='')=>({tag,dataset:{},textContent:value,children:[],append(...nodes){this.children.push(...nodes);},prepend(...nodes){this.children.unshift(...nodes);},replaceChildren(...nodes){this.children=nodes;},addEventListener(){}});
const nodes=new Map();const $=id=>{if(!nodes.has(id))nodes.set(id,element('div'));return nodes.get(id);};
const text=(node,value)=>node.textContent=value;const readable=value=>value;const nativeAvailable=()=>false;
const state={snapshot:{meeting:{id:'offline',state:'ended',recordings:[{id:'audio',source:'microphone',state:'unavailable',storage_error:'原保存目录不可用，录音是否完整尚未核实；请连接原磁盘后重开应用。'}]}},home:{}};
eval(render+';renderMeetingFiles();');
const collect=node=>[node.textContent,...node.children.map(collect)].join(' ');
assert.equal($('archive-status').textContent,'保存位置不可用');
assert.match($('archive-guidance').textContent,/录音是否完整尚未核实/);
assert.match(collect($('meeting-files-list')),/请连接原磁盘后重开应用/);
assert.doesNotMatch(collect($('meeting-files-list')),/本场没有已保存的录音|录音尚未保存/);
state.snapshot.meeting.recordings[0]={id:'audio',source:'microphone',state:'missing',frames_received:0};
eval(render+';renderMeetingFiles();');
assert.equal($('archive-status').textContent,'录音不完整');
assert.match(collect($('meeting-files-list')),/未收到音频数据，未生成录音文件/);
"""
        result = subprocess.run(['node', '-e', script, str(ROOT / 'static/workbench.js')],
                                text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_post_meeting_scan_progress_and_retry_controls(self):
        """Exercise the actual renderer with a minimal DOM and synthetic snapshots."""
        script = r"""
const assert = require('node:assert/strict');
const source = require('node:fs').readFileSync(process.argv[1], 'utf8');
const render = source.slice(source.indexOf('  function renderSnapshot() {'), source.indexOf('  let filePreviewRequest'));
const nodes = new Map();
const $ = id => {
  if (!nodes.has(id)) nodes.set(id, {dataset:{}, hidden:false, disabled:false, textContent:'', setAttribute(){}});
  return nodes.get(id);
};
const text = (node, value) => node.textContent = value;
const memory = {syncAccess(){}};
const state = {meetingId:'test', route:'meeting', pendingButtons:new Set(), snapshot:{
  meeting:{id:'test', title:'Synthetic', state:'ended', research_paused:true, coordinator_state:'idle'},
  segments:[], questions:[], automation_progress:{processed:12, pending:3, held_questions:0}
}};
const meetingEnded = () => state.snapshot.meeting.state !== 'active';
const researchAvailable = () => ['active','ended'].includes(state.snapshot.meeting.state);
const meetingStates = {ended:'会议已结束'};
const activeStates = new Set(['queued','running','paused']);
const coordinatorIssue = meeting => meeting.coordinator_error_message || '';
const calendarDate = () => '', time = () => '', retracted = () => false;
const renderCapabilities=()=>{}, renderCapture=()=>{}, renderTranscripts=()=>{}, renderQuestions=()=>{}, renderDetail=()=>{}, renderActivity=()=>{}, renderMeetingFiles=()=>{}, renderMeetingClock=()=>{}, renderDetectionRecovery=()=>{};
eval(render + '\nrenderSnapshot();');
assert.equal($('research-control').disabled, false);
assert.match($('automation-hint').textContent, /3 段转写待分析/);
assert.equal($('automation-hint').hidden, false);
assert.match($('automation-progress').textContent, /已分析 12 段 · 待分析 3 段/);
state.snapshot.meeting.coordinator_error_message='Synthetic connection failure';
state.snapshot.meeting.coordinator_state='failed';
eval(render + '\nrenderSnapshot();');
assert.equal($('coordinator-warning').hidden, false);
assert.equal($('retry-coordinator').hidden, false);
assert.equal($('retry-coordinator').disabled, true);
state.snapshot.meeting.research_paused=false;
eval(render + '\nrenderSnapshot();');
assert.equal($('retry-coordinator').disabled, false);
assert.match($('automation-status').textContent, /待重试/);
state.snapshot.meeting.state='active';
eval(render + '\nrenderSnapshot();');
assert.equal($('retry-coordinator').disabled, false);
state.snapshot.meeting.coordinator_error_message='';
state.snapshot.meeting.coordinator_state='idle';
state.snapshot.meeting.research_paused=true;
state.snapshot.meeting.state='ended';
state.snapshot.questions=[{state:'queued'}, {state:'paused'}];
state.snapshot.automation_progress={processed:12, pending:0, held_questions:2, dismissed:1};
eval(render + '\nrenderSnapshot();');
assert.match($('automation-progress').textContent, /2 个问题尚待完成/);
assert.match($('automation-progress').textContent, /1 项已忽略/);
state.snapshot.meeting.state='active';
eval(render + '\nrenderSnapshot();');
assert.match($('automation-progress').textContent, /2 个问题等待恢复/);
assert.match($('automation-progress').textContent, /1 项已忽略/);
state.snapshot.meeting.state='deleting';
eval(render + '\nrenderSnapshot();');
assert.equal($('research-control').disabled, true);
assert.equal($('retry-coordinator').disabled, true);
"""
        result = subprocess.run(['node', '-e', script, str(ROOT / 'static/workbench.js')],
                                text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_completed_research_keeps_final_elapsed_time_visible(self):
        script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const source = fs.readFileSync(process.argv[1], 'utf8');
const start = source.indexOf('  function researchDuration(');
const end = source.indexOf('  function renderResearchProgress(', start);
const render = source.slice(start, end);
const nodes = new Map();
const $ = id => {
  if (!nodes.has(id)) nodes.set(id, {hidden:false, textContent:''});
  return nodes.get(id);
};
const text = (node, value) => node.textContent = value;
const state = {serverOffset:0, snapshotReceivedAt:Date.now()};
const question = {state:'running', progress:{started_at:Date.now()/1000-125}};
const selectedQuestion = () => question;
eval(render + '; globalThis.renderClock = renderResearchClock;');
renderClock();
assert.match($('research-elapsed').textContent, /^已用时 2 分 5 秒$/);
question.state = 'completed';
question.progress.finished_at = question.progress.started_at + 125;
question.updated_at = question.progress.finished_at + 3600;
renderClock();
assert.equal($('research-elapsed').textContent, '总用时 2 分 5 秒');
const realNow = Date.now;
Date.now = () => realNow() + 60000;
renderClock();
Date.now = realNow;
assert.equal($('research-elapsed').textContent, '总用时 2 分 5 秒');
delete question.progress.finished_at;
renderClock();
assert.equal($('research-elapsed').textContent, '');
"""
        result = subprocess.run(['node', '-e', script, str(ROOT / 'static/workbench.js')],
                                text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_qwen_local_speech_settings_and_no_upload_consent_contract(self):
        script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
globalThis.window = {};
require(process.argv[1]);
const src = fs.readFileSync(process.argv[2], 'utf8');
const render = src.match(/  function renderSettings\(\) \{[\s\S]*?\n  \}/)[0];
const nodes = new Map();
const $ = id => {
  if (!nodes.has(id)) nodes.set(id, {
    dataset:{}, hidden:false, disabled:false, value:'', textContent:'',
    options:[
      {value:'apple_local', disabled:false},
      {value:'qwen_local', disabled:true},
      {value:'dashscope', disabled:true},
    ],
    get selectedOptions() { return [this.options.find(o => o.value === this.value) || this.options[0]]; },
    addEventListener(_event, cb) { this.onClick = cb; },
    click() { if (!this.disabled && this.onClick) this.onClick(); },
  });
  return nodes.get(id);
};
const text = (node, value) => { node.textContent = value; };
const state = {
  token:'owner',
  home:{member:{role:'owner'}, capabilities:{}},
  serviceSettings:{
    revision:1, editable:true,
    speech:{
      live_provider:'apple_local', file_provider:'apple_local', fallback_to_apple:true,
      providers:{dashscope:{}, deepseek:{}}, verification:{dashscope:{}, deepseek:{}},
    },
  },
  native:{
    ready:true, modelState:'installed', fileModelState:'installed',
    qwenModel:{
      status:'not_installed', supportedArchitecture:true,
      downloadedBytes:0, totalBytes:2467856503, speedBytesPerSec:0,
      hasLocalCache:true, lowMemoryWarning:false, verifyingProbe:false, probe:null,
    },
  },
};
const speech = window.createSpeechSettings({
  api:async()=>{}, state, $, text, nativeAvailable:()=>true, postNative:()=>{},
  renderRuntime:()=>{}, time:()=>'', audioTime:v=>String(v),
});
speech.fill(state.serviceSettings);
const nativeAvailable = () => true;
const requestLimitsText = () => '';
const noop = () => {};
const renderUpdates = noop, renderProviderSettings = noop, renderStorageSettings = noop;
eval(render + `
renderSettings();
assert.equal($('import-qwen-model').hidden, false);
assert.equal($('install-qwen-model').hidden, false);
assert.equal($('verify-qwen-model').hidden, true);
assert.equal($('speech-live-provider').options[1].disabled, true);

state.native.qwenModel.status = 'downloading';
state.native.qwenModel.downloadedBytes = 1233928251;
state.native.qwenModel.speedBytesPerSec = 41943040;
state.native.qwenModel.activeSourceLabel = '国内加速镜像';
renderSettings();
assert.equal($('qwen-model-download').hidden, false);
assert.equal($('cancel-qwen-download').hidden, false);
assert.match($('qwen-model-progress-detail').textContent, /1\\.23 GB \\/ 2\\.47 GB \\(50%\\).*40\\.0 MB\\/s.*国内加速镜像/);

state.native.qwenModel.status = 'installed';
state.native.qwenModel.downloadedBytes = 2467856503;
state.native.qwenModel.probe = {status:'passed', elapsedMS:474, peakMemoryMB:3490, text:'真实交互语音转写完整识别'};
renderSettings();
assert.equal($('qwen-model-badge').textContent, '已就绪');
assert.equal($('qwen-model-badge').dataset.state, 'ready');
assert.equal($('verify-qwen-model').hidden, false);
assert.equal($('remove-qwen-model').hidden, false);
assert.equal($('speech-live-provider').options[1].disabled, false);
assert.match($('qwen-model-probe-result').textContent, /自检通过 · 474 ms · 峰值 3490 MB/);

state.native.qwenModel.supportedArchitecture = false;
state.native.qwenModel.status = 'unsupported';
renderSettings();
assert.equal($('install-qwen-model').hidden, true);
state.native.qwenModel.supportedArchitecture = true;
state.native.qwenModel.status = 'installed';
renderSettings();

$('speech-cloud-provider').value = 'deepseek';
speech.render();
assert.equal($('speech-base-url').disabled, true);
$('speech-cloud-provider').value = 'dashscope';
speech.render();
assert.equal($('speech-base-url').disabled, false);

let savedPayloads = [];
let validityCalled = false;
$('speech-settings-form').reportValidity = () => { validityCalled = true; return false; };
const speechWithSave = window.createSpeechSettings({
  api: async (path, opts) => {
    if (opts?.method === 'PUT') {
      savedPayloads.push(opts.body);
      return {...state.serviceSettings, revision:2, speech:{...state.serviceSettings.speech, live_provider:opts.body.live_provider, file_provider:opts.body.file_provider}};
    }
    return {...state.serviceSettings, speech:{...state.serviceSettings.speech, file_provider:'qwen_local', providers:{dashscope:{destinations:{file:'https://dashscope.aliyuncs.com/api/v1'}}}}};
  },
  state, $, text, nativeAvailable:()=>true, postNative:()=>{},
  renderRuntime:()=>{}, time:()=>'', audioTime:v=>String(v),
});
speechWithSave.fill(state.serviceSettings);
$('speech-live-provider').value = 'qwen_local';
$('speech-live-provider').onClick({target:$('speech-live-provider')});
(async () => {
  await $('speech-settings-form').onClick({preventDefault(){}});
  assert.equal(validityCalled, false, 'pure local provider switch must not trigger cloud form reportValidity');
  assert.equal(savedPayloads.length, 1);
  assert.equal(savedPayloads[0].live_provider, 'qwen_local');
  assert.equal('provider' in savedPayloads[0], false);

  state.serviceSettings.speech.live_provider = 'qwen_local';
  state.serviceSettings.speech.file_provider = 'qwen_local';
  assert.equal(speechWithSave.scope('live', ['system', 'microphone']), null);
  assert.equal(speechWithSave.scope('file', ['file']), null);

  state.serviceSettings.speech.providers.dashscope = {destinations:{file:'https://dashscope.aliyuncs.com/api/v1'}};
  const approvedCloudResume = speechWithSave.scopeFor('file', ['file'], 'dashscope');
  assert.equal(approvedCloudResume.provider, 'dashscope');
  const verifiedResume = await speechWithSave.checkScope('file', ['file'], approvedCloudResume, 'dashscope');
  assert.equal(verifiedResume.provider, 'dashscope');
})().catch(err => { console.error(err); process.exitCode = 1; });
`);
"""
        result = subprocess.run(
            ['node', '-e', script, str(ROOT / 'static/workbench-speech.js'), str(ROOT / 'static/workbench.js')],
            text=True, capture_output=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == '__main__':
    unittest.main()
