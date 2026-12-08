"""Test meeting duration helpers, live clock ticking, ended totals, and recording fallbacks."""

from pathlib import Path
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]


class WorkbenchMeetingDurationUITests(unittest.TestCase):
    def test_meeting_duration_helpers_and_render_clock(self):
        script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const source = fs.readFileSync(process.argv[1], 'utf8');

const helpersCode = source.slice(
  source.indexOf('  function meetingClock('),
  source.indexOf('  function meetingHash(')
);
const renderCode = source.slice(
  source.indexOf('  function renderMeetingClock('),
  source.indexOf('  function renderSnapshot(')
);

const nodes = new Map();
const makeNode = (id = '') => {
  const node = {
    id,
    hidden: false,
    textContent: '',
    title: '',
    dataset: {},
    children: [],
    querySelectorAll(selector) {
      if (selector !== '[data-live-duration-id]') return [];
      return node.children.filter(child => child.dataset && child.dataset.liveDurationId);
    },
  };
  return node;
};
const $ = id => {
  if (!nodes.has(id)) nodes.set(id, makeNode(id));
  return nodes.get(id);
};
const text = (node, value) => {
  node.textContent = value === undefined || value === null ? '' : String(value);
};
const time = (value, full = false) => {
  const d = new Date(value * 1000);
  return Number.isNaN(d.getTime()) ? '时间未知' : (full ? `T(${Math.floor(value)})` : `t(${Math.floor(value)})`);
};

const state = {
  route: 'meeting',
  serverOffset: 0,
  snapshot: null,
  home: null,
};

const {
  meetingClock,
  meetingDurationText,
  meetingRecordingDurationSeconds,
  meetingDurationInfo,
  libraryCurrentMetaText,
  renderMeetingClock,
} = eval('(() => {\n' + helpersCode + '\n' + renderCode + '\nreturn { meetingClock, meetingDurationText, meetingRecordingDurationSeconds, meetingDurationInfo, libraryCurrentMetaText, renderMeetingClock };\n})()');

// 1. Formatting helpers
assert.equal(meetingClock(-5), '00:00');
assert.equal(meetingClock(45), '00:45');
assert.equal(meetingClock(12 * 60 + 34), '12:34');
assert.equal(meetingClock(3600 + 5 * 60 + 12), '1:05:12');

assert.equal(meetingDurationText(42), '42 秒');
assert.equal(meetingDurationText(18 * 60), '18 分钟');
assert.equal(meetingDurationText(48 * 60 + 35), '48 分 35 秒');
assert.equal(meetingDurationText(3600 + 12 * 60 + 33), '1 小时 12 分');
assert.equal(meetingDurationText(3600 + 12 * 60 + 33, true), '1 小时 12 分 33 秒');
assert.equal(meetingDurationText(7200), '2 小时');
assert.equal(meetingDurationText(7200, true), '2 小时');

// 2. Active live meeting ticks with serverOffset and clamps negative values
const nowSec = 1765160000;
const realNow = Date.now;
Date.now = () => nowSec * 1000;
try {
  state.serverOffset = 0;
  state.snapshot = {
    meeting: { id: 'm-live', state: 'active', input_kind: 'live', created_at: nowSec - 45 },
  };
  renderMeetingClock();
  assert.equal($('meeting-duration').hidden, false);
  assert.equal($('meeting-duration').dataset.live, 'true');
  assert.equal($('meeting-duration').textContent, '已进行 00:45');
  assert.match($('meeting-time-info').textContent, /开始于 T\(1765159955\) · 已进行 00:45/);

  // With serverOffset (local clock 10s ahead of server)
  state.serverOffset = 10 * 1000;
  state.snapshot.meeting.created_at = (nowSec - 10) - (3600 + 5 * 60 + 12);
  renderMeetingClock();
  assert.equal($('meeting-duration').textContent, '已进行 1:05:12');

  // Negative elapsed clamps to 00:00
  state.serverOffset = 0;
  state.snapshot.meeting.created_at = nowSec + 30;
  renderMeetingClock();
  assert.equal($('meeting-duration').textContent, '已进行 00:00');
} finally {
  Date.now = realNow;
}

// 3. Ended live meeting shows static duration and stays fixed as Date.now() advances
state.serverOffset = 0;
state.snapshot = {
  meeting: {
    id: 'm-ended',
    state: 'ended',
    input_kind: 'live',
    created_at: 1765150000,
    ended_at: 1765150000 + 3600 + 12 * 60 + 33,
  },
};
renderMeetingClock();
assert.equal($('meeting-duration').hidden, false);
assert.equal($('meeting-duration').dataset.live, 'false');
assert.equal($('meeting-duration').textContent, '时长 1 小时 12 分');
assert.equal($('meeting-duration').title, '开始于 T(1765150000) · 结束于 T(1765154353)');
assert.equal($('meeting-time-info').textContent, '开始于 T(1765150000) · 结束于 T(1765154353) · 总时长 1 小时 12 分 33 秒');

Date.now = () => (1765150000 + 99999) * 1000;
try {
  renderMeetingClock();
  assert.equal($('meeting-duration').textContent, '时长 1 小时 12 分');
} finally {
  Date.now = realNow;
}

// Other ended duration formats
assert.equal(meetingDurationInfo({ state: 'ended', created_at: 1000, ended_at: 1042 }).label, '时长 42 秒');
assert.equal(meetingDurationInfo({ state: 'ended', created_at: 1000, ended_at: 1000 + 18 * 60 }).label, '时长 18 分钟');
assert.equal(meetingDurationInfo({ state: 'ended', created_at: 1000, ended_at: 1000 + 48 * 60 + 35 }).label, '时长 48 分 35 秒');

// 4. Audio import meeting (active and ended) shows 音频时长, hides if missing
for (const mState of ['active', 'ended']) {
  state.snapshot = {
    meeting: {
      id: `m-audio-${mState}`,
      state: mState,
      input_kind: 'audio_file',
      created_at: 1765150000,
      audio_import: { duration_ms: (25 * 60 + 10) * 1000 },
    },
  };
  renderMeetingClock();
  assert.equal($('meeting-duration').hidden, false);
  assert.equal($('meeting-duration').dataset.live, 'false');
  assert.equal($('meeting-duration').textContent, '音频时长 25 分 10 秒');
  assert.match($('meeting-time-info').textContent, /创建于 T\(1765150000\) · 音频时长 25 分 10 秒/);
}

state.snapshot = {
  meeting: { id: 'm-audio-empty', state: 'ended', input_kind: 'audio_file', created_at: 1765150000 },
};
renderMeetingClock();
assert.equal($('meeting-duration').hidden, true);
assert.equal($('meeting-duration').textContent, '');

// 5. Legacy ended meeting without ended_at falls back to per-epoch deduplicated recording duration
const dualTrackMeeting = {
  id: 'm-legacy',
  state: 'ended',
  input_kind: 'live',
  created_at: 1765140000,
  recordings: [
    { id: 'e1:system', epoch: 'e1', source: 'system', duration_ms: 600000 },
    { id: 'e1:microphone', epoch: 'e1', source: 'microphone', duration_ms: 598000 },
    { id: 'e2:system', epoch: 'e2', source: 'system', duration_ms: 300000 },
  ],
};
assert.equal(meetingRecordingDurationSeconds(dualTrackMeeting), 900);
state.snapshot = { meeting: dualTrackMeeting };
renderMeetingClock();
assert.equal($('meeting-duration').hidden, false);
assert.equal($('meeting-duration').dataset.live, 'false');
assert.equal($('meeting-duration').textContent, '录音时长 15 分钟');

// Hides cleanly when no ended_at and no recordings
state.snapshot = { meeting: { id: 'm-none', state: 'ended', input_kind: 'live', created_at: 1765140000 } };
renderMeetingClock();
assert.equal($('meeting-duration').hidden, true);
assert.equal($('meeting-duration').textContent, '');

// 6. Library live clock tick updates #library-current-meta and [data-live-duration-id]
state.route = 'meetings';
Date.now = () => nowSec * 1000;
try {
  const activeMeeting = {
    id: 'm-lib-live',
    state: 'active',
    input_kind: 'live',
    created_at: nowSec - 125,
    question_count: 3,
    document_count: 4,
  };
  state.home = { meetings: [activeMeeting] };
  $('library-current').hidden = false;
  $('library-resume').dataset.meetingId = 'm-lib-live';
  const span = makeNode();
  span.dataset.liveDurationId = 'm-lib-live';
  $('library-list').children = [span];
  renderMeetingClock();
  assert.equal($('library-current-meta').textContent, '会议进行中 · 已进行 02:05 · 3 个查证问题 · 4 份文件');
  assert.equal(span.textContent, '已进行 02:05');

  Date.now = () => (nowSec + 10) * 1000;
  renderMeetingClock();
  assert.equal($('library-current-meta').textContent, '会议进行中 · 已进行 02:15 · 3 个查证问题 · 4 份文件');
  assert.equal(span.textContent, '已进行 02:15');
} finally {
  Date.now = realNow;
}
"""
        result = subprocess.run(
            ['node', '-e', script, str(ROOT / 'static/workbench.js')],
            text=True, capture_output=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == '__main__':
    unittest.main()
