import React from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'

import * as formatMod from '../lib/format'
import { computeTextDiff, type DiffToken } from '../lib/format'
import { SummaryRevisionDialog } from '../components/dialogs/ContentDialogs'
import { VeraChatView } from '../components/views/VeraChatView'
import { QuestionsPane } from '../components/meeting/QuestionsPane'
import type { EvidenceContext } from '../components/meeting/questionPresentation'
import { MemorySettingsTab } from '../components/settings/MemorySettingsTab'
import { BusinessMemoryConfirmDialog } from '../components/dialogs/BusinessMemoryConfirmDialog'
import type {
  AskSessionSummary,
  AskTurn,
  BusinessMemoryEntry,
  BusinessMemorySnapshot,
  QuestionRecord,
} from '../lib/types'

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

// ---------------------------------------------------------------------------
// Pre-optimization O(N*M) LCS reference implementation (verbatim baseline)
// used strictly for differential equivalence testing & before/after timing.
// ---------------------------------------------------------------------------
function legacyComputeTextDiff(
  original: string,
  revised: string,
  enforceCap = true,
): DiffToken[] {
  const tokenize = (s: string) => s.match(/[\u4e00-\u9fa5]|[A-Za-z0-9._-]+|\s+|./g) ?? []
  const a = tokenize(original)
  const b = tokenize(revised)
  const n = a.length
  const m = b.length
  if (enforceCap && n * m > 200_000) {
    if (original === revised) return [{ type: 'equal', text: original }]
    return [
      { type: 'del', text: original },
      { type: 'add', text: revised },
    ]
  }
  const dp: Uint32Array[] = Array.from({ length: n + 1 }, () => new Uint32Array(m + 1))
  for (let i = n - 1; i >= 0; i--) {
    for (let j = m - 1; j >= 0; j--) {
      dp[i][j] = a[i] === b[j] ? dp[i + 1][j + 1] + 1 : Math.max(dp[i + 1][j], dp[i][j + 1])
    }
  }
  const raw: DiffToken[] = []
  let i = 0
  let j = 0
  while (i < n && j < m) {
    if (a[i] === b[j]) {
      raw.push({ type: 'equal', text: a[i] })
      i++
      j++
    } else if (dp[i + 1][j] >= dp[i][j + 1]) {
      raw.push({ type: 'del', text: a[i] })
      i++
    } else {
      raw.push({ type: 'add', text: b[j] })
      j++
    }
  }
  while (i < n) raw.push({ type: 'del', text: a[i++] })
  while (j < m) raw.push({ type: 'add', text: b[j++] })

  const merged: DiffToken[] = []
  for (const tok of raw) {
    const prev = merged[merged.length - 1]
    if (prev && prev.type === tok.type) prev.text += tok.text
    else merged.push({ ...tok })
  }
  return merged
}

function reconstructBefore(tokens: DiffToken[]): string {
  return tokens.filter((t) => t.type !== 'add').map((t) => t.text).join('')
}

function reconstructAfter(tokens: DiffToken[]): string {
  return tokens.filter((t) => t.type !== 'del').map((t) => t.text).join('')
}

function countTokenEdits(tokens: DiffToken[]): number {
  const re = /[\u4e00-\u9fa5]|[A-Za-z0-9._-]+|\s+|./gu
  let edits = 0
  for (const tok of tokens) {
    if (tok.type === 'equal') continue
    edits += (tok.text.match(re) ?? []).length
  }
  return edits
}

function hasLoneSurrogate(text: string): boolean {
  for (let i = 0; i < text.length; i++) {
    const c = text.charCodeAt(i)
    if (c >= 0xd800 && c <= 0xdbff) {
      const next = i + 1 < text.length ? text.charCodeAt(i + 1) : 0
      if (next < 0xdc00 || next > 0xdfff) return true
      i++
    } else if (c >= 0xdc00 && c <= 0xdfff) {
      return true
    }
  }
  return false
}

function mulberry32(seed: number): () => number {
  let a = seed >>> 0
  return () => {
    a = (a + 0x6d2b79f5) >>> 0
    let t = Math.imul(a ^ (a >>> 15), 1 | a)
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296
  }
}

function mockViewportHeight(height: number): () => void {
  const original = Object.getOwnPropertyDescriptor(HTMLElement.prototype, 'clientHeight')
  Object.defineProperty(HTMLElement.prototype, 'clientHeight', {
    configurable: true,
    get() {
      return height
    },
  })
  return () => {
    if (original) {
      Object.defineProperty(HTMLElement.prototype, 'clientHeight', original)
    } else {
      delete (HTMLElement.prototype as unknown as Record<string, unknown>).clientHeight
    }
  }
}

function mockDialogMethods(): () => void {
  const origShowModal = HTMLDialogElement.prototype.showModal
  const origClose = HTMLDialogElement.prototype.close
  HTMLDialogElement.prototype.showModal = function () {
    this.open = true
  }
  HTMLDialogElement.prototype.close = function () {
    this.open = false
  }
  return () => {
    HTMLDialogElement.prototype.showModal = origShowModal
    HTMLDialogElement.prototype.close = origClose
  }
}

function makeSyntheticTurns(count: number, sessionTag = 'S1'): AskTurn[] {
  const base = 1_765_000_000
  return Array.from({ length: count }, (_, i) => ({
    turn_id: `syn-turn-${sessionTag}-${i + 1}`,
    status: 'answered',
    question: `合成问题 #${i + 1}：请核对模块 ${sessionTag}-${(i % 7) + 1} 的发布验收口径？`,
    answer: `合成结论 #${i + 1}：根据 **合成会议 ${(i % 5) + 1}** 的纪要，阶段 ${(i % 4) + 1} 指标已完成回归并通过门禁检查。`,
    source_meeting_id: `syn-m-${(i % 5) + 1}`,
    coverage: [{ meeting_id: `syn-m-${(i % 5) + 1}`, title: `合成会议 ${(i % 5) + 1}` }],
    citations: [
      {
        meeting_id: `syn-m-${(i % 5) + 1}`,
        meeting_title: `合成会议 ${(i % 5) + 1}`,
        segment_id: `seg-${i + 1}`,
        source: 'system',
        occurred_at: base + i * 15,
        text: `合成原话摘录 #${i + 1}：已完成灰度核验与回滚预案确认。`,
      },
    ],
  }))
}

function makeSyntheticSessions(count: number): AskSessionSummary[] {
  const base = 1_765_000_000
  return Array.from({ length: count }, (_, i) => ({
    session_id: `syn-s-${i + 1}`,
    title: `合成会话 ${i + 1}`,
    updated_at: base - i * 60,
  }))
}

function makeSyntheticEntries(count: number): BusinessMemoryEntry[] {
  return Array.from({ length: count }, (_, i) => ({
    id: `syn-entry-${i + 1}`,
    version: 1,
    kind: i % 3 === 0 ? 'term' : i % 3 === 1 ? 'rule' : 'verification',
    subject: `合成主题-${i + 1}`,
    key: `指标-${i + 1}`,
    aliases: [`别名${i + 1}`],
    scope: '通用',
    text: `合成记忆条目正文 #${i + 1}，用于校验虚拟列表定位与间距稳定性。`,
    origin: 'learned',
    status: 'active',
    meeting_id: `syn-m-${(i % 10) + 1}`,
  }))
}

function makeSyntheticMemorySnapshot(meetingCount: number, entryCount: number): BusinessMemorySnapshot {
  const meetings = Array.from({ length: meetingCount }, (_, i) => ({
    meeting_id: `syn-bm-m-${i + 1}`,
    title: `合成往期会议 #${i + 1}`,
    excluded: i % 8 === 0,
    words: 1000 + (i % 500),
    status: i % 4 === 0 ? 'failed' : 'completed',
    retryable: i % 4 === 0,
  }))
  return {
    enabled: true,
    recipient_match: true,
    learning_consent: true,
    archive_sources_allowed: false,
    recipient: {
      recipient_id: 'syn-rec-1',
      label: '合成文字模型',
      base_url: 'https://api.example.invalid/v1',
    },
    meetings,
    sources: meetings,
    jobs: meetings.map((m, i) => ({
      id: `syn-job-${i + 1}`,
      meeting_id: m.meeting_id,
      meeting_title: m.title,
      status: i % 5 === 0 ? 'paused' : 'completed',
      retryable: i % 5 === 0,
    })),
    entries: makeSyntheticEntries(entryCount),
  } as BusinessMemorySnapshot
}

function makeSyntheticQuestions(meetingId: string, count: number, sameTopic = false): QuestionRecord[] {
  const base = 1_765_000_000
  return Array.from({ length: count }, (_, i) => {
    const inferred = !sameTopic && i >= count - 60
    return {
      id: `syn-q-${i + 1}`,
      meeting_id: meetingId,
      version: 1,
      generation: 1,
      title: sameTopic
        ? `合成统一议题 AlphaPipeline 阶段校验 #${i + 1}`
        : `独立合成问题 Topic${i + 1} 验收标准核对`,
      state: inferred ? 'queued' : i % 3 === 0 ? 'completed' : 'needs_review',
      origin: inferred ? 'coordinator' : 'manual',
      request_kind: inferred ? 'inferred' : 'explicit',
      initial_request_kind: inferred ? 'inferred' : 'explicit',
      manual_requested: !inferred,
      priority: 0,
      basis_stale: false,
      feishu_review_required: false,
      created_at: base + (sameTopic ? i * 5 : i * 600),
      anchor_ref: { segment_id: sameTopic ? 'seg-shared' : `seg-${i + 1}`, revision: 1 },
      source_refs: [{ segment_id: sameTopic ? 'seg-shared' : `seg-${i + 1}`, revision: 1 }],
      result: inferred
        ? null
        : {
        answer: `合成查证结论 #${i + 1}`,
        brief: { short_answer: `合成查证结论 #${i + 1}` },
        evidence_status: 'supported',
        confidence: 0.9,
        citations: [],
      },
    }
  })
}

function makeEvidenceContext(meetingId: string, count: number): EvidenceContext {
  const base = 1_765_000_000
  return {
    meetingId,
    segments: Array.from({ length: count }, (_, i) => ({
      id: `seg-${i + 1}`,
      segment_id: `seg-${i + 1}`,
      meeting_id: meetingId,
      type: 'transcript.final',
      revision: 1,
      seq: i + 1,
      timestamp: base + i * 5,
      source: 'system',
      text: `合成转写段 #${i + 1}`,
    })),
    page: {
      revision_epoch: 1,
      has_more: false,
      next_before: null,
      retracted_ids: [],
      changes: [],
    },
    authGeneration: 1,
    current: () => true,
    available: true,
    feishuPendingStatus: 'ok',
    feishuPendingByQuestion: {},
    api: vi.fn(async () => ({})) as never,
    revealTranscript: vi.fn(),
  }
}

function deferred<T = unknown>() {
  let resolve!: (value: T) => void
  let reject!: (reason: Error) => void
  const promise = new Promise<T>((yes, no) => {
    resolve = yes
    reject = no
  })
  return { promise, resolve, reject }
}

// ===========================================================================
// 1. computeTextDiff Myers O((N+M)D) Equivalence, Long-Doc Precision & Bench
// ===========================================================================
describe('50WH R3 Group 2: computeTextDiff Myers rewrite & RevisionDiff memoization', () => {
  it('matches legacy LCS optimal edit distance and 100% lossless reconstruction across 50 randomized short/medium texts', () => {
    const rng = mulberry32(0x50a3c1)
    const vocab = [
      '部署', '验收', '纪要', '口径', '模型', '修订', '灰度', '监控',
      'GPT-5.4', 'Claude', 'v2.1_rc-3', 'API_v2', '100ms', '2026-12',
      ' ', '  ', '\n', '、', '，', '。', '（', '）', ':',
    ]

    const makeDoc = (len: number) => {
      const parts: string[] = []
      for (let i = 0; i < len; i++) {
        parts.push(vocab[Math.floor(rng() * vocab.length)])
      }
      return parts.join('')
    }

    for (let trial = 0; trial < 50; trial++) {
      const baseLen = 8 + Math.floor(rng() * 48)
      const baseTokens: string[] = []
      for (let i = 0; i < baseLen; i++) {
        baseTokens.push(vocab[Math.floor(rng() * vocab.length)])
      }
      const orig = baseTokens.join('')

      // Apply 0..8 localized random insertions, deletions, and replacements
      const edited = [...baseTokens]
      const ops = Math.floor(rng() * 9)
      for (let k = 0; k < ops; k++) {
        const mode = rng()
        const pos = Math.floor(rng() * (edited.length + 1))
        if (mode < 0.34 && edited.length > 0) {
          edited.splice(Math.min(pos, edited.length - 1), 1)
        } else if (mode < 0.67) {
          edited.splice(pos, 0, vocab[Math.floor(rng() * vocab.length)])
        } else if (edited.length > 0) {
          edited[Math.min(pos, edited.length - 1)] = vocab[Math.floor(rng() * vocab.length)]
        }
      }
      const rev = trial === 49 ? makeDoc(25) : edited.join('')

      const actual = computeTextDiff(orig, rev)
      const legacy = legacyComputeTextDiff(orig, rev, true)

      // 1. 100% lossless reconstruction of both before and after
      expect(reconstructBefore(actual)).toBe(orig)
      expect(reconstructAfter(actual)).toBe(rev)

      // 2. Adjacent same-type tokens must always be merged and non-empty
      for (let i = 0; i < actual.length; i++) {
        expect(actual[i].text.length).toBeGreaterThan(0)
        if (i > 0) expect(actual[i].type).not.toBe(actual[i - 1].type)
      }

      // 3. Strictly optimal token-level edit distance matching legacy LCS
      expect(countTokenEdits(actual)).toBe(countTokenEdits(legacy))
    }
  })

  it('preserves Unicode surrogate pair boundaries, ASCII word atomicity, and edge cases', () => {
    expect(computeTextDiff('', '')).toEqual([])
    expect(computeTextDiff('abc', 'abc')).toEqual([{ type: 'equal', text: 'abc' }])
    expect(computeTextDiff('', '新增文本')).toEqual([{ type: 'add', text: '新增文本' }])
    expect(computeTextDiff('删除文本', '')).toEqual([{ type: 'del', text: '删除文本' }])

    // ASCII word token atomicity (never splits GPT-5.4 into partial prefix "GPT-5.")
    expect(computeTextDiff('GPT-5.4', 'GPT-5.5')).toEqual([
      { type: 'del', text: 'GPT-5.4' },
      { type: 'add', text: 'GPT-5.5' },
    ])
    expect(computeTextDiff('a  b', 'a b')).toEqual([
      { type: 'equal', text: 'a' },
      { type: 'del', text: '  ' },
      { type: 'add', text: ' ' },
      { type: 'equal', text: 'b' },
    ])
    expect(computeTextDiff('a\r\nb', 'a\nb')).toEqual([
      { type: 'equal', text: 'a' },
      { type: 'del', text: '\r\n' },
      { type: 'add', text: '\n' },
      { type: 'equal', text: 'b' },
    ])

    // Surrogate pairs sharing high surrogate (\uD83D) or low surrogate (\uDE00) must NEVER split
    const pairCases: Array<[string, string]> = [
      ['测试😀结果', '测试😃结果'],
      ['测试🚀上线', '测试🛸上线'],
      ['前缀😀后缀', '前缀𠈀后缀'],
      ['😀', '😃'],
    ]
    for (const [orig, rev] of pairCases) {
      const diff = computeTextDiff(orig, rev)
      expect(reconstructBefore(diff)).toBe(orig)
      expect(reconstructAfter(diff)).toBe(rev)
      for (const tok of diff) {
        expect(hasLoneSurrogate(tok.text)).toBe(false)
      }
    }
  })

  it('delivers precise diffs on 900-5,000 char texts without 200k cap degradation and measures speedup', () => {
    const unit = '阶段验收纪要确认本地模型延迟稳定且证据引用完整覆盖全流程。'

    // Case A: 440 chars (inside legacy 200k cap -> real O(N*M) DP vs Myers)
    const doc440Before = unit.repeat(15)
    const doc440After =
      doc440Before.slice(0, 210) + '新增灰度复核门禁' + doc440Before.slice(214)

    // Warmup JIT to steady state
    for (let i = 0; i < 150; i++) {
      computeTextDiff(doc440Before, doc440After)
    }
    for (let i = 0; i < 10; i++) {
      legacyComputeTextDiff(doc440Before, doc440After, true)
    }

    const rounds = 40
    const tLegacy440 = performance.now()
    for (let i = 0; i < rounds; i++) {
      legacyComputeTextDiff(doc440Before, doc440After, true)
    }
    const legacy440Ms = (performance.now() - tLegacy440) / rounds

    const myersRounds = 200
    const tMyers440 = performance.now()
    let diff440: DiffToken[] = []
    for (let i = 0; i < myersRounds; i++) {
      diff440 = computeTextDiff(doc440Before, doc440After)
    }
    const myers440Ms = (performance.now() - tMyers440) / myersRounds

    expect(reconstructBefore(diff440)).toBe(doc440Before)
    expect(reconstructAfter(diff440)).toBe(doc440After)
    expect(countTokenEdits(diff440)).toBe(
      countTokenEdits(legacyComputeTextDiff(doc440Before, doc440After, true)),
    )

    // Case B: 900 chars & 5,000 chars localized edits (legacy cap completely broke these!)
    const doc900Before = unit.repeat(32)
    const doc900After =
      doc900Before.slice(0, 420) + '本地双通道复核' + doc900Before.slice(426)

    const legacy900Degraded = legacyComputeTextDiff(doc900Before, doc900After, true)
    expect(legacy900Degraded).toEqual([
      { type: 'del', text: doc900Before },
      { type: 'add', text: doc900After },
    ])

    // Warmup 900ch
    computeTextDiff(doc900Before, doc900After)
    legacyComputeTextDiff(doc900Before, doc900After, false)

    const tLegacy900Full = performance.now()
    for (let i = 0; i < 10; i++) {
      legacyComputeTextDiff(doc900Before, doc900After, false)
    }
    const legacy900UncappedMs = (performance.now() - tLegacy900Full) / 10

    const tMyers900 = performance.now()
    let diff900: DiffToken[] = []
    for (let i = 0; i < 200; i++) {
      diff900 = computeTextDiff(doc900Before, doc900After)
    }
    const myers900Ms = (performance.now() - tMyers900) / 200

    expect(reconstructBefore(diff900)).toBe(doc900Before)
    expect(reconstructAfter(diff900)).toBe(doc900After)
    const equalChars900 = diff900
      .filter((t) => t.type === 'equal')
      .reduce((acc, t) => acc + t.text.length, 0)
    expect(equalChars900).toBeGreaterThan(doc900Before.length * 0.95)

    // Case C: 5,000 chars with 3 scattered localized edits
    const doc5kBefore = unit.repeat(175)
    const doc5kAfter =
      doc5kBefore.slice(0, 600) +
      '修订点一' +
      doc5kBefore.slice(604, 2400) +
      '修订点二Beta-2.0' +
      doc5kBefore.slice(2406, 4300) +
      '修订点三' +
      doc5kBefore.slice(4304)

    const tMyers5k = performance.now()
    const diff5k = computeTextDiff(doc5kBefore, doc5kAfter)
    const myers5kMs = performance.now() - tMyers5k

    expect(reconstructBefore(diff5k)).toBe(doc5kBefore)
    expect(reconstructAfter(diff5k)).toBe(doc5kAfter)
    const equalChars5k = diff5k
      .filter((t) => t.type === 'equal')
      .reduce((acc, t) => acc + t.text.length, 0)
    expect(equalChars5k).toBeGreaterThan(doc5kBefore.length * 0.95)
    expect(myers5kMs).toBeLessThan(50)

    const speedup440 = legacy440Ms / Math.max(myers440Ms, 0.001)
    const speedup900 = legacy900UncappedMs / Math.max(myers900Ms, 0.001)
    console.info(
      `[50WH-R3-BENCH] computeTextDiff: 440ch legacy=${legacy440Ms.toFixed(3)}ms myers=${myers440Ms.toFixed(3)}ms (${speedup440.toFixed(1)}x) | 900ch uncappedLCS=${legacy900UncappedMs.toFixed(2)}ms myers=${myers900Ms.toFixed(3)}ms (${speedup900.toFixed(1)}x) | 5000ch(3-edits) myers=${myers5kMs.toFixed(3)}ms`,
    )
  })

  it('RevisionDiff performs ZERO computeTextDiff recomputations when toggling preview checkboxes', async () => {
    const restoreDialog = mockDialogMethods()
    try {
      const diffSpy = vi.spyOn(formatMod, 'computeTextDiff')
      const baseText = '讨论要点：确定第一阶段由 Alpha 服务承担主要转发并保留灰度切换开关。'.repeat(6)
      const relatedPreview = Array.from({ length: 12 }, (_, i) => ({
        anchor: `dec-${i + 1}`,
        expected_revision: 1,
        preview_id: `prev-${i + 1}`,
        section: i % 2 === 0 ? ('decisions' as const) : ('actions' as const),
        before: `关联条款 #${i + 1}：原方案要求 Alpha 服务在周末窗口完成灰度放量与回滚演练。`.repeat(3),
        after: `关联条款 #${i + 1}：新方案要求 Beta 服务在周末窗口完成灰度放量与回滚演练。`.repeat(3),
      }))

      const api = vi.fn(async (path: string, opts?: { method?: string }) => {
        if (path.endsWith('/summary-revisions')) {
          return {
            summary_version: 2,
            revisions: [],
            points: [
              {
                anchor: 'topic-1',
                section: 'topics',
                original_text: baseText,
                current_text: baseText,
                revision: 0,
              },
            ],
          }
        }
        if (opts?.method === 'PUT') {
          return { preview: relatedPreview }
        }
        return {}
      })

      render(
        <SummaryRevisionDialog
          open={true}
          meetingId="syn-rev-m1"
          api={api as never}
          onOpenChange={vi.fn()}
          onSaved={vi.fn()}
        />,
      )

      const textarea = (await screen.findByLabelText('修订内容')) as HTMLTextAreaElement
      fireEvent.change(textarea, { target: { value: baseText.replace('Alpha', 'Beta') } })
      fireEvent.click(screen.getByRole('button', { name: '保存修订' }))

      await waitFor(() => expect(screen.getByText('核对关联段落')).toBeInTheDocument())
      const checkboxes = screen.getAllByRole('checkbox')
      expect(checkboxes).toHaveLength(12)

      const callsAfterPreviewMount = diffSpy.mock.calls.length
      const tToggle0 = performance.now()
      for (let i = 0; i < 10; i++) {
        fireEvent.click(checkboxes[i % checkboxes.length])
      }
      const toggleMs = performance.now() - tToggle0

      // React.memo + useMemo guarantees 0 computeTextDiff calls across all 10 checkbox toggles!
      expect(diffSpy.mock.calls.length).toBe(callsAfterPreviewMount)
      expect(screen.getByRole('button', { name: /保存并同步 10 项/ })).toBeEnabled()

      console.info(
        `[50WH-R3-BENCH] RevisionDiff(12 preview items x 10 checkbox toggles): recomputes=${diffSpy.mock.calls.length - callsAfterPreviewMount}, totalMs=${toggleMs.toFixed(2)}ms`,
      )
    } finally {
      restoreDialog()
    }
  })
})

// ===========================================================================
// 2. VeraChatView 150 turns x 150 sessions Virtualization & Memoization
// ===========================================================================
describe('50WH R3 Group 2: VeraChatView virtualization, memoization & session pinning', () => {
  it('virtualizes 150 turns x 150 sessions (~12x DOM reduction), keeps data-glass-skip, pins active session, and toggles rail fast', async () => {
    const restoreViewport = mockViewportHeight(720)
    try {
      const sessions = makeSyntheticSessions(150)
      const turns = makeSyntheticTurns(150, 'S120')

      const api = vi.fn(async (path: string) => {
        if (path === '/live/v2/ask/models') return { profiles: [] }
        if (path === '/live/v2/ask/sessions') return { sessions }
        if (path.startsWith('/live/v2/ask/session/')) {
          const sid = path.split('/').pop()!
          return {
            session_id: sid,
            meeting_id: 'syn-m-1',
            turns: sid === 'syn-s-120' ? turns : makeSyntheticTurns(4, sid),
          }
        }
        return {}
      })

      const tMount0 = performance.now()
      const { container } = render(
        <VeraChatView
          api={api as never}
          meetings={[{ id: 'syn-m-1', title: '合成会议 1', state: 'active' }]}
          initialSessionId="syn-s-120"
          onNotify={vi.fn()}
          onOpenSettingsAI={vi.fn()}
          onOpenTranscriptSource={vi.fn()}
          onOpenSummaryRevision={vi.fn()}
          onOpenAnswerFeedback={vi.fn()}
        />,
      )

      // Initial align bottom renders latest turn #150 and pins selected session #120 in rail!
      await waitFor(() =>
        expect(container.querySelector('[data-turn-id="syn-turn-S120-150"]')).not.toBeNull(),
      )
      await waitFor(() => expect(screen.getByRole('button', { name: /合成会话 120/ })).toBeInTheDocument())
      const mountMs = performance.now() - tMount0

      const renderedTurns = container.querySelectorAll('#ask-chat [data-turn-id]').length
      const renderedSessionBtns = container.querySelectorAll('aside .vera-scroll button').length
      const totalDomNodes = container.querySelector('#vera-view')!.querySelectorAll('*').length

      // Massive DOM reduction: <20 turns out of 150, <30 sessions out of 150
      expect(renderedTurns).toBeGreaterThan(0)
      expect(renderedTurns).toBeLessThan(20)
      expect(renderedSessionBtns).toBeGreaterThan(0)
      expect(renderedSessionBtns).toBeLessThan(30)
      expect(container.querySelector('#ask-chat')?.hasAttribute('data-glass-skip')).toBe(true)
      expect(container.querySelector('aside .vera-scroll')?.hasAttribute('data-glass-skip')).toBe(true)

      // No space-y-* on virtualized containers
      const chatListWrapper = container.querySelector('#ask-chat > div.flex.flex-col')
      const sessionsListWrapper = container.querySelector('aside .vera-scroll > div.flex.flex-col')
      expect(chatListWrapper).not.toBeNull()
      expect(sessionsListWrapper).not.toBeNull()
      expect(container.querySelector('#ask-chat')?.className).not.toContain('space-y-')
      expect(container.querySelector('aside .vera-scroll')?.className).not.toContain('space-y-')

      // Toggle sessionsOpen 10 times (5 close + 5 open cycles) and measure latency
      const latestTurnElBefore = container.querySelector('[data-turn-id="syn-turn-S120-150"]')
      const toggleBtn = screen.getByRole('button', { name: '切换会话列表' })
      const tToggle0 = performance.now()
      for (let i = 0; i < 10; i++) {
        fireEvent.click(toggleBtn)
      }
      const toggleTotalMs = performance.now() - tToggle0
      const msPerToggle = toggleTotalMs / 10

      // Re-opening preserves pinned session #120 and latest turn #150 (same DOM node, no remount)
      expect(screen.getByRole('button', { name: /合成会话 120/ })).toBeInTheDocument()
      expect(container.querySelector('[data-turn-id="syn-turn-S120-150"]')).toBe(latestTurnElBefore)
      expect(container.querySelectorAll('#ask-chat [data-turn-id]').length).toBeLessThan(20)

      console.info(
        `[50WH-R3-BENCH] VeraChatView(150 turns x 150 sessions): renderedTurns=${renderedTurns}/150, renderedSessions=${renderedSessionBtns}/150, totalDomNodes=${totalDomNodes}, mountMs=${mountMs.toFixed(2)}ms, sessionsOpenToggle=${msPerToggle.toFixed(2)}ms/toggle`,
      )
    } finally {
      restoreViewport()
    }
  })
})

// ===========================================================================
// 3. #144 P2 Fixes: Zero +1 Gap Offset & Visible Library Click Stability
// ===========================================================================
describe('50WH R3 Group 2: #144 P2 polish (zero +1 gap & MemorySettingsTab visible-click locate)', () => {
  it('eliminates space-y-* + top-spacer +1 gap across QuestionsPane, MemorySettingsTab, and BusinessMemoryConfirmDialog', async () => {
    const restoreViewport = mockViewportHeight(720)
    const restoreDialog = mockDialogMethods()
    try {
      // 1. QuestionsPane: visible list (70 distinct) + collapsed list (60) + giant cluster (80)
      const qDistinct = makeSyntheticQuestions('syn-p2-m1', 130, false)
      const qEvidenceCtx = makeEvidenceContext('syn-p2-m1', 130)
      const { container: qContainer, unmount: unmountQ } = render(
        <QuestionsPane
          questions={qDistinct}
          meetingId="syn-p2-m1"
          evidenceContext={qEvidenceCtx}
          selectedQuestionId={null}
          filter="all"
          isEnded={false}
          effectiveTheme="light"
          onFilterChange={vi.fn()}
          onSelectQuestion={vi.fn()}
          onAddQuestion={vi.fn()}
        />,
      )
      // Expand collapsed inferred group so BOTH visibleVirtual and collapsedVirtual are mounted
      const toggleCollapsed = qContainer.querySelector('#toggle-collapsed-inferred')
      expect(toggleCollapsed).not.toBeNull()
      fireEvent.click(toggleCollapsed!)
      const qScroller = qContainer.querySelector('#questions-panel .vera-scroll')!
      // Simulate scrolled state so paddingTop spacer renders
      Object.defineProperty(qScroller, 'scrollTop', { value: 1800, writable: true, configurable: true })
      fireEvent.scroll(qScroller)
      const qSpacers = qScroller.querySelectorAll('[aria-hidden="true"][style*="height"]')
      expect(qSpacers.length).toBeGreaterThanOrEqual(2)
      qSpacers.forEach((spacer) => {
        const parent = spacer.parentElement!
        expect(parent.className).toContain('flex-col')
        expect(parent.className).not.toContain('space-y-')
        expect((spacer as HTMLElement).style.marginBlockEnd).toBe('')
      })
      unmountQ()

      // Giant single cluster innerVirtual
      const qCluster = makeSyntheticQuestions('syn-p2-m2', 80, true)
      const { container: qcContainer, unmount: unmountQC } = render(
        <QuestionsPane
          questions={qCluster}
          meetingId="syn-p2-m2"
          selectedQuestionId={null}
          filter="all"
          isEnded={false}
          effectiveTheme="light"
          onFilterChange={vi.fn()}
          onSelectQuestion={vi.fn()}
          onAddQuestion={vi.fn()}
        />,
      )
      const clusterInner = qcContainer.querySelector('[data-question-cluster] > div.flex.flex-col')
      expect(clusterInner).not.toBeNull()
      expect(clusterInner!.className).not.toContain('space-y-')
      unmountQC()

      // 2. MemorySettingsTab: LearningRecordsList, ExcludedMeetingsList, HistoryGrantsList, libraryVirtual
      const snap = makeSyntheticMemorySnapshot(80, 120)
      const historyMeetings = Array.from({ length: 80 }, (_, i) => ({
        meeting_id: `syn-bm-m-${i + 1}`,
        title: `合成历史授权会议 #${i + 1}`,
        allowed: i % 2 === 0,
        excluded: false,
      }))
      const api = vi.fn(async (path: string) => {
        if (path === '/live/v2/settings/business-memory') return snap
        if (path === '/live/v2/settings/memory/history') {
          return { recipient: snap.recipient, meetings: historyMeetings, default_allowed: false }
        }
        return snap
      })
      const { container: memContainer, unmount: unmountMem } = render(
        <MemorySettingsTab
          api={api as never}
          customHotwords={[]}
          onPromoteCustomHotwords={vi.fn(async () => ({ addedCount: 0, totalCount: 0 }))}
          onOpenCustomHotwords={vi.fn()}
          onOpenTranscriptSource={vi.fn()}
          onOpenSummaryRevision={vi.fn()}
        />,
      )
      await waitFor(() => expect(screen.getByText(/学习记录 \(80\)/)).toBeInTheDocument())
      fireEvent.click(screen.getByText(/学习记录 \(80\)/))
      fireEvent.click(screen.getByText('记忆设置与授权管理'))
      fireEvent.click(screen.getByText(/排除学习的会议/))
      fireEvent.click(screen.getByText(/往期问答授权范围/))

      const memSpacers = memContainer.querySelectorAll('.vera-scroll [aria-hidden="true"][style*="height"]')
      expect(memSpacers.length).toBeGreaterThanOrEqual(3)
      memSpacers.forEach((spacer) => {
        const parent = spacer.parentElement!
        expect(parent.className).toContain('flex-col')
        expect(parent.className).not.toContain('space-y-')
        expect((spacer as HTMLElement).style.marginBlockEnd).toBe('')
      })
      unmountMem()

      // 3. BusinessMemoryConfirmDialog
      render(
        <BusinessMemoryConfirmDialog
          open={true}
          mode={{ kind: 'backfill' }}
          snapshot={snap}
          api={api as never}
          onClose={vi.fn()}
          onUpdated={vi.fn()}
        />,
      )
      const dlgScroller = document.querySelector('.vera-scroll[data-glass-skip=""]')!
      expect(dlgScroller.className).not.toContain('space-y-')
      const dlgInner = dlgScroller.querySelector(':scope > div.flex.flex-col')
      expect(dlgInner).not.toBeNull()
      const dlgSpacers = dlgInner!.querySelectorAll('[aria-hidden="true"][style*="height"]')
      expect(dlgSpacers.length).toBeGreaterThan(0)
      dlgSpacers.forEach((spacer) => {
        expect((spacer as HTMLElement).style.marginBlockEnd).toBe('')
      })
    } finally {
      restoreDialog()
      restoreViewport()
    }
  })

  it('MemorySettingsTab libraryVirtual does NOT jump scrollTop when clicking an already-visible entry, yet DOES locate on deep-link edit', async () => {
    const restoreViewport = mockViewportHeight(720)
    try {
      const snap = makeSyntheticMemorySnapshot(20, 120)
      const api = vi.fn(async (path: string) => {
        if (path === '/live/v2/settings/business-memory') return snap
        if (path === '/live/v2/settings/memory/history') {
          return { recipient: snap.recipient, meetings: [], default_allowed: false }
        }
        return snap
      })

      const { container } = render(
        <MemorySettingsTab
          api={api as never}
          customHotwords={[]}
          onPromoteCustomHotwords={vi.fn(async () => ({ addedCount: 0, totalCount: 0 }))}
          onOpenCustomHotwords={vi.fn()}
          onOpenTranscriptSource={vi.fn()}
          onOpenSummaryRevision={vi.fn()}
        />,
      )

      await waitFor(() => expect(screen.getByText(/查看全部记忆（120 条）/)).toBeInTheDocument())
      fireEvent.click(screen.getByRole('button', { name: /查看全部记忆（120 条）/ }))
      await waitFor(() => expect(screen.getByText(/匹配 120 \/ 120 条/)).toBeInTheDocument())

      const scroller = container.querySelector('#memory-view .vera-scroll') as HTMLDivElement
      expect(scroller).not.toBeNull()

      // Scroll library list to scrollTop = 1000 (stride = 56 -> viewport [1000, 1380] covers indices 18..23)
      scroller.scrollTop = 1000
      fireEvent.scroll(scroller)

      // Entry #21 (0-based index 20 -> itemTop = 1120, itemBottom = 1172) is strictly inside [1000, 1380]
      const visibleBtn = await screen.findByRole('button', { name: /合成主题-21 · 指标-21/ })
      fireEvent.click(visibleBtn)

      // Clicking an already-visible entry MUST keep scrollTop unchanged (ZERO center-jump!)
      expect(scroller.scrollTop).toBe(1000)
      expect(screen.getAllByText(/合成记忆条目正文 #21/).length).toBeGreaterThanOrEqual(2)

      // Also verify Entry #23 (index 22 -> itemTop = 1232, itemBottom = 1284) stays rock-steady
      const visibleBtn2 = screen.getByRole('button', { name: /合成主题-23 · 指标-23/ })
      fireEvent.click(visibleBtn2)
      expect(scroller.scrollTop).toBe(1000)

      // Clicking an overscan entry outside the current viewport (index 11 -> itemTop = 616 < 1000) DOES scroll to reveal it
      const overscanBtn = screen.getByRole('button', { name: /合成主题-12 · 指标-12/ })
      fireEvent.click(overscanBtn)
      expect(scroller.scrollTop).toBeLessThan(700)

      // Return to Home and re-enter Library with prior selection (Entry #12) -> initial locate brings it into view
      fireEvent.click(screen.getByRole('button', { name: /返回记忆首页/ }))
      await waitFor(() => expect(screen.getByText(/查看全部记忆（120 条）/)).toBeInTheDocument())

      // Click external deep-link "编辑" on Home entry #4 -> jumps into Library in inline-edit mode
      fireEvent.click(screen.getByRole('button', { name: /编辑 合成主题-4 · 指标-4/ }))
      await waitFor(() => expect(screen.getByText('编辑记忆条目')).toBeInTheDocument())
      expect(screen.getByRole('button', { name: /合成主题-4 · 指标-4/ })).toBeInTheDocument()
    } finally {
      restoreViewport()
    }
  })
})

// ===========================================================================
// 4. Four Adverse Conditions Verification
// ===========================================================================
describe('50WH R3 Group 2: 4 adverse conditions (oversized, streaming, zero-height/narrow, mid-flight cancel/switch)', () => {
  it('Adverse 1: oversized 5,000-char unrelated diff (cap guard) & 200-turn x 200-session chat mount cleanly', async () => {
    // 5,000-char completely unrelated texts hit MAX_MYERS_EDIT_DISTANCE gracefully without hanging
    const orig5k = Array.from({ length: 2500 }, (_, i) => `甲${i % 10}`).join('')
    const rev5k = Array.from({ length: 2500 }, (_, i) => `乙${(i + 3) % 10}`).join('')
    const t0 = performance.now()
    const unrelatedDiff = computeTextDiff(orig5k, rev5k)
    const unrelatedMs = performance.now() - t0
    expect(reconstructBefore(unrelatedDiff)).toBe(orig5k)
    expect(reconstructAfter(unrelatedDiff)).toBe(rev5k)
    expect(unrelatedMs).toBeLessThan(100)

    // 200 turns x 200 sessions VeraChatView
    const restoreViewport = mockViewportHeight(680)
    try {
      const sessions = makeSyntheticSessions(200)
      const turns = makeSyntheticTurns(200, 'S200')
      const api = vi.fn(async (path: string) => {
        if (path === '/live/v2/ask/models') return { profiles: [] }
        if (path === '/live/v2/ask/sessions') return { sessions }
        if (path.startsWith('/live/v2/ask/session/')) {
          return { session_id: 'syn-s-1', meeting_id: 'syn-m-1', turns }
        }
        return {}
      })
      const { container } = render(
        <VeraChatView
          api={api as never}
          meetings={[{ id: 'syn-m-1', title: '合成会议 1', state: 'ended' }]}
          initialSessionId="syn-s-1"
          onNotify={vi.fn()}
          onOpenSettingsAI={vi.fn()}
          onOpenTranscriptSource={vi.fn()}
          onOpenSummaryRevision={vi.fn()}
          onOpenAnswerFeedback={vi.fn()}
        />,
      )
      await waitFor(() =>
        expect(container.querySelector('[data-turn-id="syn-turn-S200-200"]')).not.toBeNull(),
      )
      expect(container.querySelectorAll('#ask-chat [data-turn-id]').length).toBeLessThan(20)
      expect(container.querySelectorAll('aside .vera-scroll button').length).toBeLessThan(30)
      expect(container.querySelector('#ask-chat')?.hasAttribute('data-glass-skip')).toBe(true)
    } finally {
      restoreViewport()
    }
  })

  it.each(['before display', 'after display'])('Adverse 2: follow slow replies until manual scroll-up %s', async (scrollWhen) => {
    const restoreViewport = mockViewportHeight(600)
    try {
      const turns = makeSyntheticTurns(60, 'STREAM')
      const sessions = makeSyntheticSessions(40)
      const askPhase = deferred<AskTurn>()
      const displayPhase = deferred<AskTurn>()
      const syncPhase = deferred<{ session_id: string; meeting_id: string; turns: AskTurn[] }>()

      let currentTurns = [...turns]
      const api = vi.fn(async (path: string, opts?: { method?: string; body?: Record<string, unknown> }) => {
        if (path === '/live/v2/ask/models') return { profiles: [] }
        if (path === '/live/v2/ask/sessions') return { sessions }
        if (path === '/live/v2/ask/session/syn-s-1') {
          if (currentTurns.length === 61) return syncPhase.promise
          return { session_id: 'syn-s-1', meeting_id: 'syn-m-1', turns: currentTurns }
        }
        if (path === '/live/v2/ask' && opts?.method === 'POST') {
          if (opts.body?.display) return displayPhase.promise
          return askPhase.promise
        }
        return {}
      })

      const { container } = render(
        <VeraChatView
          api={api as never}
          meetings={[{ id: 'syn-m-1', title: '合成会议 1', state: 'ended' }]}
          initialSessionId="syn-s-1"
          onNotify={vi.fn()}
          onOpenSettingsAI={vi.fn()}
          onOpenTranscriptSource={vi.fn()}
          onOpenSummaryRevision={vi.fn()}
          onOpenAnswerFeedback={vi.fn()}
        />,
      )
      await waitFor(() =>
        expect(container.querySelector('[data-turn-id="syn-turn-STREAM-60"]')).not.toBeNull(),
      )

      const chatScroller = container.querySelector('#ask-chat') as HTMLDivElement
      // Submit a new question while scrolled at bottom
      const textarea = screen.getByLabelText('向 Vera 提问')
      fireEvent.change(textarea, { target: { value: '流式追问测试' } })
      fireEvent.submit(container.querySelector('#ask-form')!)

      // Pending placeholder appears at bottom
      expect(await screen.findByText('正在检索会议依据并整理回答…')).toBeInTheDocument()

      const readFirstTurn = async () => {
        Object.defineProperty(chatScroller, 'scrollHeight', { value: 14000, configurable: true })
        chatScroller.scrollTop = 0
        fireEvent.scroll(chatScroller)
        await waitFor(() =>
          expect(container.querySelector('[data-turn-id="syn-turn-STREAM-1"]')).not.toBeNull(),
        )
      }
      if (scrollWhen === 'before display') await readFirstTurn()

      // Step 1: initial answered token arrives -> triggers display confirmation
      await act(async () => {
        askPhase.resolve({ turn_id: 'syn-turn-STREAM-61', status: 'answered', question: '流式追问测试' })
      })

      // Step 2: chunk 1 arrives from display=true
      currentTurns = [
        ...turns,
        {
          turn_id: 'syn-turn-STREAM-61',
          status: 'answered',
          question: '流式追问测试',
          answer: '第一段流式回复内容。',
        },
      ]
      await act(async () => {
        displayPhase.resolve(currentTurns[60])
      })
      if (scrollWhen === 'after display') {
        await waitFor(() =>
          expect(container.querySelector('[data-turn-id="syn-turn-STREAM-61"]')).not.toBeNull(),
        )
        expect(chatScroller.scrollTop).toBeGreaterThan(0)
        await readFirstTurn()
      } else {
        expect(chatScroller.scrollTop).toBe(0)
        expect(container.querySelector('[data-turn-id="syn-turn-STREAM-1"]')).not.toBeNull()
      }

      // Final enriched answer arrives while user is scrolled up -> MUST NOT yank scrollTop back to bottom!
      const finalTurns = [
        ...turns,
        {
          turn_id: 'syn-turn-STREAM-61',
          status: 'answered',
          question: '流式追问测试',
          answer: '第一段流式回复内容。第二段补充详细依据与验收条目。',
        },
      ]
      await act(async () => {
        syncPhase.resolve({ session_id: 'syn-s-1', meeting_id: 'syn-m-1', turns: finalTurns })
      })
      expect(chatScroller.scrollTop).toBe(0)
      expect(container.querySelector('[data-turn-id="syn-turn-STREAM-1"]')).not.toBeNull()
    } finally {
      restoreViewport()
    }
  })

  it('Adverse 3: narrow viewport and zero clientHeight keep virtualization active without DOM explosion', async () => {
    // Explicitly enforce clientHeight === 0 (no mock height override!)
    const origH = Object.getOwnPropertyDescriptor(HTMLElement.prototype, 'clientHeight')
    const origW = Object.getOwnPropertyDescriptor(HTMLElement.prototype, 'clientWidth')
    let mockWidth = 1024
    Object.defineProperty(HTMLElement.prototype, 'clientHeight', {
      configurable: true,
      get: () => 0,
    })
    Object.defineProperty(HTMLElement.prototype, 'clientWidth', {
      configurable: true,
      get: () => mockWidth,
    })
    try {
      const sessions = makeSyntheticSessions(120)
      const turns = makeSyntheticTurns(120, 'ZERO')
      const api = vi.fn(async (path: string) => {
        if (path === '/live/v2/ask/models') return { profiles: [] }
        if (path === '/live/v2/ask/sessions') return { sessions }
        if (path.startsWith('/live/v2/ask/session/')) {
          return { session_id: 'syn-s-1', meeting_id: null, turns }
        }
        return {}
      })

      const { container } = render(
        <VeraChatView
          api={api as never}
          meetings={[]}
          initialSessionId="syn-s-1"
          onNotify={vi.fn()}
          onOpenSettingsAI={vi.fn()}
          onOpenTranscriptSource={vi.fn()}
          onOpenSummaryRevision={vi.fn()}
          onOpenAnswerFeedback={vi.fn()}
        />,
      )

      await waitFor(() =>
        expect(container.querySelector('[data-turn-id="syn-turn-ZERO-120"]')).not.toBeNull(),
      )
      // Must remain strictly virtualized even when clientHeight === 0!
      expect(container.querySelectorAll('#ask-chat [data-turn-id]').length).toBeLessThan(20)
      expect(container.querySelectorAll('aside .vera-scroll button').length).toBeLessThan(30)

      // Shrink viewport width narrowly and toggle rail
      mockWidth = 340
      fireEvent.click(screen.getByRole('button', { name: '切换会话列表' }))
      fireEvent.click(screen.getByRole('button', { name: '切换会话列表' }))
      expect(container.querySelectorAll('#ask-chat [data-turn-id]').length).toBeLessThan(20)
      expect(container.querySelectorAll('aside .vera-scroll button').length).toBeLessThan(30)
    } finally {
      if (origH) Object.defineProperty(HTMLElement.prototype, 'clientHeight', origH)
      else delete (HTMLElement.prototype as unknown as Record<string, unknown>).clientHeight
      if (origW) Object.defineProperty(HTMLElement.prototype, 'clientWidth', origW)
      else delete (HTMLElement.prototype as unknown as Record<string, unknown>).clientWidth
    }
  })

  it('Adverse 4: mid-flight cancel and rapid session switching in virtualized 60-session chat keep drafts isolated', async () => {
    const restoreViewport = mockViewportHeight(720)
    try {
      const sessions = makeSyntheticSessions(60)
      const turnsA = makeSyntheticTurns(50, 'SA')
      const turnsB = makeSyntheticTurns(50, 'SB')
      const slowAskA = deferred<AskTurn>()
      const askCalls: unknown[] = []

      const api = vi.fn(async (path: string, opts?: { method?: string; body?: unknown }) => {
        if (path === '/live/v2/ask/models') return { profiles: [] }
        if (path === '/live/v2/ask/sessions') return { sessions }
        if (path === '/live/v2/ask/session/syn-s-1') {
          return { session_id: 'syn-s-1', meeting_id: 'syn-m-1', turns: turnsA }
        }
        if (path === '/live/v2/ask/session/syn-s-2') {
          return { session_id: 'syn-s-2', meeting_id: 'syn-m-2', turns: turnsB }
        }
        if (path === '/live/v2/ask' && opts?.method === 'POST') {
          askCalls.push(opts.body)
          const b = opts.body as { session_id?: string }
          if (b.session_id === 'syn-s-1') return slowAskA.promise
          return { turn_id: 'syn-turn-SB-51', status: 'cancelled' }
        }
        return {}
      })

      const renderChat = (initialSessionId: string) => (
        <VeraChatView
          api={api as never}
          meetings={[
            { id: 'syn-m-1', title: '合成会议 A', state: 'active' },
            { id: 'syn-m-2', title: '合成会议 B', state: 'active' },
          ]}
          initialSessionId={initialSessionId}
          onNotify={vi.fn()}
          onOpenSettingsAI={vi.fn()}
          onOpenTranscriptSource={vi.fn()}
          onOpenSummaryRevision={vi.fn()}
          onOpenAnswerFeedback={vi.fn()}
        />
      )

      const view = render(renderChat('syn-s-1'))
      await waitFor(() =>
        expect(view.container.querySelector('[data-turn-id="syn-turn-SA-50"]')).not.toBeNull(),
      )

      const input = () => screen.getByLabelText('向 Vera 提问') as HTMLTextAreaElement
      fireEvent.change(input(), { target: { value: '会话 A 在途提问' } })
      fireEvent.submit(view.container.querySelector('#ask-form')!)
      await waitFor(() => expect(askCalls).toHaveLength(1))

      // Switch to Session B mid-flight via route change while Session A is still pending
      view.rerender(renderChat('syn-s-2'))
      await waitFor(() =>
        expect(view.container.querySelector('[data-turn-id="syn-turn-SB-50"]')).not.toBeNull(),
      )
      expect(input().value).toBe('')

      // Type and cancel/submit in Session B, then type a new draft in Session B
      fireEvent.change(input(), { target: { value: '会话 B 取消提问' } })
      await act(async () => {
        fireEvent.submit(view.container.querySelector('#ask-form')!)
      })
      fireEvent.change(input(), { target: { value: '会话 B 新草稿' } })

      // Late rejection from superseded Session A MUST NOT leak error or overwrite Session B draft!
      await act(async () => {
        slowAskA.reject(new Error('会话 A 过期网络中断'))
      })
      expect(input().value).toBe('会话 B 新草稿')
      expect(screen.queryByText('会话 A 过期网络中断')).toBeNull()
      expect(view.container.querySelector('[data-turn-id="syn-turn-SB-50"]')).not.toBeNull()
      expect(view.container.querySelector('[data-turn-id="syn-turn-SA-50"]')).toBeNull()
    } finally {
      restoreViewport()
    }
  })
})
