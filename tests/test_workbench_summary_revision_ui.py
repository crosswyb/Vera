"""Regression checks for prefilling, live diffing, restore, and withdraw in summary revision dialog."""

from pathlib import Path
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]


class SummaryRevisionUITests(unittest.TestCase):
    def run_javascript(self, script):
        result = subprocess.run(
            ["node", "-e", script, str(ROOT / "static/workbench.js")],
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_prefill_live_diff_restore_save_and_withdraw_flow(self):
        self.run_javascript(r"""
const assert = require('node:assert/strict');
const src = require('node:fs').readFileSync(process.argv[1], 'utf8');

function makeEl(tag, id) {
  const listeners = new Map();
  const children = [];
  const el = {
    tagName: tag.toUpperCase(),
    id: id || '',
    value: '',
    textContent: '',
    className: '',
    hidden: false,
    disabled: false,
    readOnly: false,
    open: false,
    focused: false,
    children,
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    async dispatch(type, extra = {}) {
      const event = {type, target: el, preventDefault() {}, ...extra};
      for (const fn of listeners.get(type) || []) await fn(event);
    },
    replaceChildren(...nodes) {
      children.length = 0;
      for (const n of nodes) children.push(typeof n === 'string' ? {nodeType: 3, textContent: n} : n);
      if (id === 'summary-revision-select') el.value = children[0]?.value || '';
    },
    append(...nodes) {
      for (const n of nodes) children.push(typeof n === 'string' ? {nodeType: 3, textContent: n} : n);
    },
    showModal() { el.open = true; },
    close() { el.open = false; void el.dispatch('close'); },
    focus() { el.focused = true; },
  };
  return el;
}

const ids = [
  'summary-revision-dialog', 'summary-revision-form', 'summary-revision-title',
  'summary-revision-choice', 'summary-revision-select', 'summary-revision-context',
  'summary-revision-field', 'summary-revision-text', 'summary-revision-diff-wrap',
  'summary-revision-diff', 'summary-revision-diff-status', 'summary-revision-restore',
  'summary-revision-error', 'summary-revision-withdraw', 'summary-revision-save',
  'summary-revision-open',
];
const dom = Object.fromEntries(ids.map(id => [id, makeEl('div', id)]));
const $ = id => dom[id];
const document = {
  createTextNode(s) { return {nodeType: 3, textContent: String(s)}; },
};
const element = (tag, cls, txt) => {
  const node = makeEl(tag);
  node.className = cls || '';
  if (txt !== undefined) node.textContent = String(txt);
  return node;
};
const text = (node, value) => {
  node.textContent = value === undefined || value === null ? '' : String(value);
};
const state = {meetingId: 'm-1207', authGeneration: 1};
const notices = [];
const notice = msg => notices.push(msg);

const anchor1 = 'minutes-0123456789abcdef01234567';
const anchor2 = 'minutes-fedcba9876543210fedcba98';
const originalText = '要求补充千问4 Max、GPT-5.4、MiniMax M4，此前测试中千问表现较好。';
const staleRevisionText = '旧修订文本';

let apiCalls = [];
let listingPayload = {
  summary_version: 'v1',
  points: [{anchor: anchor1, section: 'topics', text: originalText, revision: 0}],
  revisions: [],
};
const api = async (url, opts) => {
  apiCalls.push({url, opts});
  if (!opts) return listingPayload;
  return {anchor: anchor1, revision: 1};
};

const code = src.slice(src.indexOf('  let summaryRevisionSession = null;'), src.indexOf('  function fullSearchFromResult('));
eval(code + '; globalThis.openEditor = openSummaryRevisionEditor; globalThis.openSource = openSummarySource;');

(async () => {
  await openEditor();

  // 1. 原文直接预填进输入框，上方 context 不再重复显示原文
  assert.equal(dom['summary-revision-dialog'].open, true);
  assert.equal(dom['summary-revision-text'].value, originalText);
  assert.equal(dom['summary-revision-context'].textContent, '');
  assert.equal(dom['summary-revision-diff-wrap'].hidden, false);
  assert.equal(dom['summary-revision-diff-status'].textContent, '未改动');
  assert.equal(dom['summary-revision-save'].disabled, true);
  assert.equal(dom['summary-revision-restore'].hidden, false);
  assert.equal(dom['summary-revision-restore'].disabled, true);

  // 2. 直接修改几个字：实时渲染 del/ins，保存和恢复按钮激活
  const editedText = '要求补充 Qwen3 Max、GPT-5.4、MiniMax M4.1，此前测试中千问表现较好。';
  dom['summary-revision-text'].value = editedText;
  await dom['summary-revision-text'].dispatch('input');

  assert.equal(dom['summary-revision-diff-status'].textContent, '已改动');
  assert.equal(dom['summary-revision-save'].disabled, false);
  assert.equal(dom['summary-revision-restore'].disabled, false);
  const diffNodes = dom['summary-revision-diff'].children;
  const dels = diffNodes.filter(n => n.tagName === 'DEL').map(n => n.textContent);
  const inss = diffNodes.filter(n => n.tagName === 'INS').map(n => n.textContent);
  assert.ok(dels.some(t => t.includes('千问4')), `expected del 千问4, got ${JSON.stringify(dels)}`);
  assert.ok(inss.some(t => t.includes('Qwen3')), `expected ins Qwen3, got ${JSON.stringify(inss)}`);
  assert.ok(dels.some(t => t.includes('M4')), `expected del M4, got ${JSON.stringify(dels)}`);
  assert.ok(inss.some(t => t.includes('M4.1')), `expected ins M4.1, got ${JSON.stringify(inss)}`);

  // 3. 点击恢复原文：还原内容、禁用保存和恢复
  await dom['summary-revision-restore'].dispatch('click');
  assert.equal(dom['summary-revision-text'].value, originalText);
  assert.equal(dom['summary-revision-diff-status'].textContent, '未改动');
  assert.equal(dom['summary-revision-save'].disabled, true);
  assert.equal(dom['summary-revision-restore'].disabled, true);
  assert.equal(dom['summary-revision-text'].focused, true);

  // 4. 再次修改并提交保存
  dom['summary-revision-text'].value = editedText;
  await dom['summary-revision-text'].dispatch('input');
  await dom['summary-revision-form'].dispatch('submit');
  const putCall = apiCalls.find(c => c.opts?.method === 'PUT');
  assert.ok(putCall);
  assert.equal(putCall.opts.body.text, editedText);
  assert.equal(dom['summary-revision-dialog'].open, false);
  assert.equal(notices.at(-1), '已保存纪要修订。');

  // 5. 打开已修订段落（valid + stale 两种情况）
  listingPayload = {
    summary_version: 'v1',
    points: [],
    revisions: [
      {anchor: anchor1, section: 'topics', text: editedText, revision: 1, current_basis: true},
      {anchor: anchor2, section: 'decisions', text: staleRevisionText, revision: 1, current_basis: false},
    ],
  };
  await openEditor();
  assert.equal(dom['summary-revision-select'].value, anchor1);
  assert.equal(dom['summary-revision-text'].value, editedText);
  assert.equal(dom['summary-revision-save'].disabled, true);
  assert.equal(dom['summary-revision-withdraw'].hidden, false);

  // 切换到原话已更正的旧修订：只读，隐藏 diff 和恢复按钮，允许撤回
  dom['summary-revision-select'].value = anchor2;
  await dom['summary-revision-select'].dispatch('change');
  assert.equal(dom['summary-revision-text'].value, staleRevisionText);
  assert.equal(dom['summary-revision-text'].readOnly, true);
  assert.equal(dom['summary-revision-diff-wrap'].hidden, true);
  assert.equal(dom['summary-revision-restore'].hidden, true);
  assert.equal(dom['summary-revision-save'].disabled, true);
  assert.equal(dom['summary-revision-withdraw'].disabled, false);

  await dom['summary-revision-withdraw'].dispatch('click');
  const delCall = apiCalls.find(c => c.opts?.method === 'DELETE');
  assert.ok(delCall);
  assert.equal(notices.at(-1), '已撤回纪要修订。');
})().catch(error => { console.error(error); process.exitCode = 1; });
""")
