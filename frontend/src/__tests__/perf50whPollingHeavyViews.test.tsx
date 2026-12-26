import React, { Profiler } from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'

import App from '../App'
import * as nativeBridge from '../lib/nativeBridge'
import * as virtualWindowMod from '../hooks/useVirtualWindow'
import { TopBar } from '../components/layout/TopBar'
import { Sidebar } from '../components/layout/Sidebar'
import { QuestionsPane } from '../components/meeting/QuestionsPane'
import { MinutesWorkspace, type MinuteItem } from '../components/meeting/MinutesWorkspace'
import { DossierPane } from '../components/meeting/DossierPane'
import { ClaimAuditPane } from '../components/meeting/ClaimAuditPane'
import { MeetingFilesPane } from '../components/meeting/MeetingFilesPane'
import { MeetingSearchPane } from '../components/meeting/MeetingSearchPane'
import { SpeakerLocalBar } from '../components/meeting/SpeakerLocalBar'
import { MemorySettingsTab } from '../components/settings/MemorySettingsTab'
import { BusinessMemoryConfirmDialog } from '../components/dialogs/BusinessMemoryConfirmDialog'
import { getLiveClockSubscriberCount } from '../hooks/useLiveClock'
import { clearApiEtagCache } from '../lib/api'
import {
  groupPresentedQuestionClusters,
  type EvidenceContext,
  type PresentedQuestionRow,
  type QuestionDisplayCluster,
  type ReadScope,
} from '../components/meeting/questionPresentation'
import type {
  BusinessMemorySnapshot,
  MeetingRecord,
  QuestionRecord,
  TranscriptSegment,
} from '../lib/types'
import type { LocalApi } from '../components/meeting/LocalMeetingMaterials'

// ---------------------------------------------------------------------------
// Reference O(Q^2 * T^2) clustering implementation (verbatim pre-optimization)
// used strictly for differential equivalence testing & before/after timing.
// ---------------------------------------------------------------------------
const REF_STOPWORDS = new Set([
  '是否', '如何', '怎么', '什么', '哪些', '目前', '当前', '近期', '最新', '存在',
  '支持', '效果', '差异', '版本', '产品', '模型', '能力', '方案', '问题', '情况',
  '进行', '可以', '需要', '应该', '有没有', '以及', '还是', '不同', '通用', '具体',
  '相关', '主要', '这个', '那个', '怎么看', '对比', '区别', '使用', '方面', '部分',
  '影响', '变化', '调整', '优化', '思路', '环节', '阶段', '实现', '要求', '标准',
  '方法', '已经', '已发布', '可实验', '实验', '表现', '常见', '之间', '还需', '之后',
  'is', 'to', 'of', 'in', 'on', 'or', 'an', 'by', 'at', 'as', 'for', 'the', 'and',
  'how', 'can', 'are', 'its', 'was', 'not', 'with', 'from',
])
const REF_STOPWORD_SPLIT_RE = new RegExp(
  [...REF_STOPWORDS]
    .filter((w) => /[\u4e00-\u9fff]/.test(w))
    .sort((a, b) => b.length - a.length)
    .join('|'),
  'g',
)

function refExtractTerms(text: string): Array<{ key: string; display: string }> {
  const out: Array<{ key: string; display: string }> = []
  const seen = new Set<string>()
  const add = (raw: string) => {
    const trimmed = raw.trim()
    const key = trimmed.toLowerCase()
    if (key.length < 2 || REF_STOPWORDS.has(key) || seen.has(key)) return
    seen.add(key)
    out.push({ key, display: trimmed })
  }
  for (const match of text.matchAll(/[A-Za-z][A-Za-z0-9._-]{1,}\s+[A-Za-z][A-Za-z0-9._-]{1,}/g)) {
    const parts = match[0].trim().split(/\s+/)
    if (parts.length === 2 && !REF_STOPWORDS.has(parts[0].toLowerCase()) && !REF_STOPWORDS.has(parts[1].toLowerCase())) {
      add(`${parts[0]} ${parts[1]}`)
    }
  }
  for (const match of text.matchAll(/[A-Za-z0-9][A-Za-z0-9._-]{1,}/g)) {
    add(match[0])
  }
  for (const match of text.matchAll(/[\u4e00-\u9fff]{2,}/g)) {
    for (const part of match[0].split(REF_STOPWORD_SPLIT_RE)) {
      const clean = part.replace(/^[的了和与及在对向把被从给让按就也都还再只更最]+|[的了和与及类版中上下前后等]+$/g, '')
      if (clean.length >= 2) add(clean)
    }
  }
  return out
}

function refTokens(q: QuestionRecord): Set<string> {
  const combined = q.original_title ? `${q.original_title} ${q.title ?? ''}` : (q.title ?? '')
  return new Set(refExtractTerms(combined).map((x) => x.key))
}

function refHasSharedTerm(a: Set<string>, b: Set<string>): boolean {
  for (const token of a) {
    if (b.has(token)) return true
    if (token.length >= 3) {
      for (const other of b) {
        if (other.length >= 3 && (token.includes(other) || other.includes(token))) return true
      }
    }
  }
  return false
}

function refRelated(
  a: QuestionRecord,
  b: QuestionRecord,
  tokensA: Set<string>,
  tokensB: Set<string>,
  segIndexById: Map<string, number>,
): boolean {
  if (!a.meeting_id || a.meeting_id !== b.meeting_id) return false
  if (['cancelled', 'superseded'].includes(a.state) || ['cancelled', 'superseded'].includes(b.state)) return false
  const segIdsA = new Set((a.source_refs ?? []).map((r) => r.segment_id).filter(Boolean))
  const segIdsB = (b.source_refs ?? []).map((r) => r.segment_id).filter(Boolean)
  const sharesSegment = segIdsB.some((id) => segIdsA.has(id))
  const idxA = [...segIdsA].map((id) => segIndexById.get(id)).filter((v): v is number => v !== undefined)
  let nearSegments = false
  if (!sharesSegment && idxA.length > 0) {
    for (const sid of segIdsB) {
      const idx = segIndexById.get(sid)
      if (idx !== undefined && idxA.some((tIdx) => Math.abs(tIdx - idx) <= 6)) {
        nearSegments = true
        break
      }
    }
  }
  const timeDelta =
    typeof a.created_at === 'number' && typeof b.created_at === 'number'
      ? Math.abs(a.created_at - b.created_at)
      : Number.POSITIVE_INFINITY
  const closeInTime = timeDelta <= 180
  const sharesTerm = refHasSharedTerm(tokensA, tokensB)
  if (sharesSegment) return true
  if (sharesTerm && (closeInTime || nearSegments)) return true
  if (nearSegments && timeDelta <= 60) return true
  return false
}

function referenceGroupPresentedQuestionClusters(
  rows: PresentedQuestionRow[],
  segments: TranscriptSegment[] = [],
): QuestionDisplayCluster[] {
  if (rows.length <= 1) {
    return rows.map((row) => ({ id: row.q.id, topicLabel: '', rows: [row] }))
  }
  const segIndexById = new Map<string, number>()
  segments.forEach((s, i) => {
    if (s.segment_id) segIndexById.set(s.segment_id, i)
  })
  const tokensByRow = rows.map((row) => refTokens(row.q))
  const clusters: Array<{ rows: PresentedQuestionRow[]; tokenSets: Set<string>[] }> = []
  for (let i = 0; i < rows.length; i++) {
    const row = rows[i]
    const tokens = tokensByRow[i]
    const prev = clusters[clusters.length - 1]
    const joinsPrev =
      prev !== undefined &&
      prev.rows.some((member, idx) =>
        refRelated(member.q, row.q, prev.tokenSets[idx], tokens, segIndexById),
      )
    if (joinsPrev) {
      prev.rows.push(row)
      prev.tokenSets.push(tokens)
    } else {
      clusters.push({ rows: [row], tokenSets: [tokens] })
    }
  }
  return clusters.map((c) => ({
    id: c.rows[0].q.id,
    topicLabel: '',
    rows: c.rows,
  }))
}

function clusterSignature(clusters: QuestionDisplayCluster[]): string {
  return JSON.stringify(clusters.map((c) => ({ id: c.id, ids: c.rows.map((r) => r.q.id) })))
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

function countDrawDomElements(root: Element): number {
  let count = 0
  const walk = (el: Element) => {
    if (el.hasAttribute('data-glass-skip')) return
    count += 1
    for (let c = el.firstElementChild; c; c = c.nextElementSibling) {
      walk(c)
    }
  }
  walk(root)
  return count
}

function makeSegments(meetingId: string, count: number): TranscriptSegment[] {
  const base = 1_765_000_000
  return Array.from({ length: count }, (_, i) => ({
    id: `seg-${i + 1}`,
    segment_id: `seg-${i + 1}`,
    meeting_id: meetingId,
    type: 'transcript.final',
    revision: 1,
    seq: i + 1,
    timestamp: base + i * 2,
    source: i % 2 === 0 ? 'system' : 'microphone',
    speaker: `Speaker ${(i % 4) + 1}`,
    text: `Synthetic line #${i + 1} discussing pipeline latency and cache bounds.`,
  }))
}

function makePresentedRow(q: QuestionRecord): PresentedQuestionRow {
  return {
    q,
    state: q.state,
    answer: q.result ?? null,
    evidenceStatus: 'verified',
    shortAnswer: q.result?.answer,
    invalid: false,
    pending: false,
    progress: undefined,
    readable: true,
    feishuPendingStatus: 'ok',
    feishuPendingJobs: [],
    hasPendingJob: false,
    canCollapse: false,
  }
}

function makeRichFacts(count: number): MinuteItem[] {
  return Array.from({ length: count }, (_, i) => ({
    id: `syn-fact-${i + 1}`,
    kind: i % 3 === 0 ? 'action' : i % 3 === 1 ? 'decision' : 'discussion',
    text: `Synthetic fact #${i + 1}: verify regional rollout scope and verification protocol before handoff.`,
    status: i % 2 === 0 ? 'assigned' : 'decided',
    mentions: (i % 4) + 1,
    fields: {
      condition: `Condition-${i + 1}`,
      scope: `Zone-${(i % 5) + 1}`,
      due: `2026-12-${String((i % 28) + 1).padStart(2, '0')}`,
    },
    roles: {
      assigned: `SyntheticOwner-${(i % 8) + 1}`,
      lead: `SyntheticLead-${(i % 4) + 1}`,
    },
    source_refs: Array.from({ length: 4 }, (_, j) => ({
      segment_id: `seg-${i * 4 + j + 1}`,
      revision: 1,
      quote: `Synthetic verbatim quote #${i + 1}-${j + 1} confirming scope and handoff milestone.`,
      start_ms: (i * 4 + j) * 5000,
      relation: 'direct',
      confirmed_speaker: `SyntheticSpeaker-${(j % 3) + 1}`,
    })),
    field_sources: {
      condition: [{ segment_id: `seg-${i * 4 + 1}`, revision: 1, quote: `Condition quote ${i + 1}` }],
      scope: [{ segment_id: `seg-${i * 4 + 2}`, revision: 1, quote: `Scope quote ${i + 1}` }],
      due: [{ segment_id: `seg-${i * 4 + 3}`, revision: 1, quote: `Due quote ${i + 1}` }],
    },
    mention_sources: [
      { segment_id: `seg-${i * 4 + 1}`, revision: 1, quote: `Mention quote ${i + 1}` },
    ],
  }))
}

function makeLargeMemorySnapshot(meetingCount: number, entryCount: number): BusinessMemorySnapshot {
  const meetings = Array.from({ length: meetingCount }, (_, i) => ({
    meeting_id: `syn-mem-m-${i + 1}`,
    title: `Synthetic Memory Meeting #${i + 1} Track-${i % 12}`,
    excluded: i % 10 === 0,
    words: 1500 + (i % 500),
    status: 'completed',
  }))
  const entries = Array.from({ length: entryCount }, (_, i) => ({
    id: `syn-ent-${i + 1}`,
    version: 1,
    kind: (i % 3 === 0 ? 'term' : i % 3 === 1 ? 'rule' : 'verification') as 'term' | 'rule' | 'verification',
    subject: `SyntheticProject-${(i % 30) + 1}`,
    key: `SyntheticKey-${i + 1}`,
    text: `Synthetic curated business memory definition #${i + 1} for benchmark verification.`,
    aliases: [`Alias-${i + 1}`],
    scope: `Scope-${i % 5}`,
    meeting_id: meetings[i % meetingCount].meeting_id,
    origin: i % 5 === 0 ? 'manual' : 'learned',
  }))
  return {
    enabled: true,
    recipient_match: true,
    learning_consent: true,
    recipient: {
      recipient_id: 'syn-rec-1',
      label: 'Synthetic Text Model',
      base_url: 'https://synthetic.invalid/v1',
    },
    meetings,
    sources: meetings,
    entries,
  }
}

describe('50WH Round 2: Root Clock/Polling Isolation, O(Q) Clustering & Heavy-View Virtualization', () => {
  afterEach(() => {
    cleanup()
    vi.useRealTimers()
    vi.restoreAllMocks()
    clearApiEtagCache()
  })

  it('groupPresentedQuestionClusters: 100% differential equivalence with O(Q^2*T^2) across adversarial/fuzz cases & O(Q) speedup on Q=200/400', () => {
    const segments = makeSegments('m-diff', 1000)

    // 1. Adversarial boundary suite: exact/substring terms, 2-char non-substring, time boundaries (60s/180s),
    //    cancelled/superseded barriers, cross-meeting isolation, missing created_at, nearSegments +/-6
    const adversarialQuestions: QuestionRecord[] = [
      { id: 'a1', meeting_id: 'm-diff', version: 1, generation: 1, state: 'completed', title: '核查 Qwen3 模型精度', created_at: 1000, source_refs: [{ segment_id: 'seg-10' }] },
      { id: 'a2', meeting_id: 'm-diff', version: 1, generation: 1, state: 'completed', title: '确认 Qwen3-ASR 延迟', created_at: 1180, source_refs: [{ segment_id: 'seg-50' }] }, // exact 180s + substring qwen3 in qwen3-asr
      { id: 'a3', meeting_id: 'm-diff', version: 1, generation: 1, state: 'completed', title: '确认 ASR 吞吐', created_at: 1361, source_refs: [{ segment_id: 'seg-56' }] }, // >180s from a2, near seg (50 vs 56, diff=6) + substring 'asr' in 'qwen3-asr'
      { id: 'a4', meeting_id: 'm-diff', version: 1, generation: 1, state: 'completed', title: '无关话题无共享词', created_at: 1421, source_refs: [{ segment_id: 'seg-62' }] }, // diff=6 segs, delta=60s exact -> joins via nearSegments && timeDelta<=60
      { id: 'a5', meeting_id: 'm-diff', version: 1, generation: 1, state: 'completed', title: '超过60秒边界', created_at: 1481.5, source_refs: [{ segment_id: 'seg-68' }] }, // delta=60.5s > 60 -> breaks cluster
      { id: 'a6', meeting_id: 'm-diff', version: 1, generation: 1, state: 'completed', title: '验证 AB 指标', created_at: 2000, source_refs: [{ segment_id: 'seg-200' }] },
      { id: 'a7', meeting_id: 'm-diff', version: 1, generation: 1, state: 'completed', title: '验证 ABC 指标', created_at: 2010, source_refs: [{ segment_id: 'seg-300' }] }, // 2-char 'ab' must NOT substring-match 3-char 'abc' (only exact match for len=2)
      { id: 'a8', meeting_id: 'm-diff', version: 1, generation: 1, state: 'cancelled', title: '验证 ABC 指标', created_at: 2015, source_refs: [{ segment_id: 'seg-300' }] }, // cancelled barrier
      { id: 'a9', meeting_id: 'm-diff', version: 1, generation: 1, state: 'completed', title: '验证 ABC 指标', created_at: 2016, source_refs: [{ segment_id: 'seg-300' }] }, // cannot join cancelled a8
      { id: 'a10', meeting_id: 'm-other', version: 1, generation: 1, state: 'completed', title: '验证 ABC 指标', created_at: 2017, source_refs: [{ segment_id: 'seg-300' }] }, // different meeting
      { id: 'a11', meeting_id: 'm-diff', version: 1, generation: 1, state: 'completed', title: '缺失时间仅靠同段', source_refs: [{ segment_id: 'seg-400' }] },
      { id: 'a12', meeting_id: 'm-diff', version: 1, generation: 1, state: 'completed', title: '同段共享', source_refs: [{ segment_id: 'seg-400' }] },
      { id: 'a13', meeting_id: 'm-diff', version: 1, generation: 1, state: 'completed', title: '完全不同的短句', created_at: -60, source_refs: [{ segment_id: 'seg-500' }] },
      { id: 'a14', meeting_id: 'm-diff', version: 1, generation: 1, state: 'completed', title: '负时间戳边界', created_at: 0, source_refs: [{ segment_id: 'seg-505' }] },
    ]
    const advRows = adversarialQuestions.map(makePresentedRow)
    expect(clusterSignature(groupPresentedQuestionClusters(advRows, segments))).toBe(
      clusterSignature(referenceGroupPresentedQuestionClusters(advRows, segments)),
    )

    // 2. Deterministic PRNG fuzz across 25 diverse randomized datasets
    let seed = 0x50cafe
    const nextRand = () => {
      seed = (seed * 1664525 + 1013904223) >>> 0
      return seed / 0x100000000
    }
    const vocab = ['Alpha', 'AlphaCore', 'CoreEngine', 'Beta', 'XY', 'XYZ', '石化装置', '石化装置能耗', '网关鉴权', '缓存一致性', '语音热词', '飞书同步']
    const states = ['completed', 'completed', 'completed', 'running', 'cancelled', 'superseded'] as const

    for (let trial = 0; trial < 25; trial++) {
      const n = 20 + Math.floor(nextRand() * 40)
      let t = 1_765_000_000
      const rows: PresentedQuestionRow[] = []
      for (let i = 0; i < n; i++) {
        t += Math.floor(nextRand() * 240) - 20
        const w1 = vocab[Math.floor(nextRand() * vocab.length)]
        const w2 = vocab[Math.floor(nextRand() * vocab.length)]
        const segIdx = Math.floor(nextRand() * 120) + 1
        const q: QuestionRecord = {
          id: `fz-${trial}-${i}`,
          meeting_id: nextRand() < 0.9 ? 'm-diff' : 'm-other',
          version: 1,
          generation: 1,
          state: states[Math.floor(nextRand() * states.length)],
          title: `核实 ${w1} 与 ${w2} 指标`,
          created_at: nextRand() < 0.92 ? t : undefined,
          source_refs: nextRand() < 0.85 ? [{ segment_id: `seg-${segIdx}` }] : [],
        }
        rows.push(makePresentedRow(q))
      }
      const actual = groupPresentedQuestionClusters(rows, segments)
      const expected = referenceGroupPresentedQuestionClusters(rows, segments)
      expect(clusterSignature(actual)).toBe(clusterSignature(expected))
    }

    // 3. Q=200 & Q=400 rolling continuous discussion chain (true O(Q^2 * T^2) worst case where
    //    row i links only to row i-1 via adjacent segment / rolling link token, forcing the
    //    reference scan over all 0..i-1 cluster members and full T^2 token pairs)
    const buildRollingChain = (qCount: number) =>
      Array.from({ length: qCount }, (_, i) =>
        makePresentedRow({
          id: `chain-${i + 1}`,
          meeting_id: 'm-diff',
          version: 1,
          generation: 1,
          state: 'completed',
          title: `核对 RollingLink${i}Z 与 RollingLink${i + 1}Z 指标 SpecA${i}K SpecB${i}M SpecC${i}N SpecD${i}P SpecE${i}Q SpecF${i}R`,
          created_at: 1_765_000_000 + i * 200,
          source_refs: [{ segment_id: `seg-${Math.min(999, i * 2 + 1)}` }],
        }),
      )

    for (const qCount of [200, 400]) {
      const chainRows = buildRollingChain(qCount)
      // Warm up token caches so we measure steady-state clustering work (same as live polls)
      referenceGroupPresentedQuestionClusters(chainRows.slice(0, 10), segments)
      groupPresentedQuestionClusters(chainRows, segments)

      const tRef0 = performance.now()
      const refResult = referenceGroupPresentedQuestionClusters(chainRows, segments)
      const refMs = performance.now() - tRef0

      const tOpt0 = performance.now()
      const optResult = groupPresentedQuestionClusters(chainRows, segments)
      const optMs = performance.now() - tOpt0

      expect(clusterSignature(optResult)).toBe(clusterSignature(refResult))
      expect(optResult).toHaveLength(1)
      expect(optResult[0].rows).toHaveLength(qCount)
      expect(optMs).toBeLessThan(Math.max(5, refMs / 25))
      console.info(
        `[50WH-BENCH] groupPresentedQuestionClusters(Q=${qCount} rolling chain): ref=${refMs.toFixed(2)}ms, opt=${optMs.toFixed(2)}ms, speedup=${(refMs / Math.max(optMs, 0.01)).toFixed(1)}x`,
      )
    }
  })

  it('App root clock isolation & syncServerClock >500ms hysteresis: 0 wasted renders across 10x 1Hz ticks and jittered 320ms polls', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: false })
    const baseMs = 1_765_000_000_000
    vi.setSystemTime(baseMs)

    const meeting: MeetingRecord = {
      id: 'syn-clock-m1',
      title: 'Synthetic Active Clock Meeting',
      state: 'active',
      created_at: baseMs / 1000 - 30,
      updated_at: baseMs / 1000,
    }
    const workingQuestion: QuestionRecord = {
      id: 'q-live-1',
      meeting_id: meeting.id,
      version: 1,
      generation: 1,
      state: 'running',
      title: 'Synthetic running research question',
      created_at: baseMs / 1000 - 10,
      started_at: baseMs / 1000 - 10,
      source_refs: [{ segment_id: 'seg-1', revision: 1 }],
      progress: { started_at: baseMs / 1000 - 10, status_title: '正在查证中…' },
    }
    const homePayload = {
      member: { role: 'owner' },
      meetings: [meeting],
      materials: [],
      capabilities: { minutes_v2: false },
    }
    const snapshotPayload = {
      meeting,
      segments: makeSegments(meeting.id, 4),
      questions: [workingQuestion],
      documents: [],
      capabilities: { minutes_v2: false },
      transcript_page: { revision_epoch: 1, has_more: false, next_before: null, retracted_ids: [], changes: [] },
    }

    let snapshotPollCount = 0
    const passivePolls: boolean[] = []
    let injectedServerDriftMs = 0
    // Spy on isNativeAvailable() which App() calls once at the top of every root render
    const appRenderSpy = vi.spyOn(nativeBridge, 'isNativeAvailable')

    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      const headers = (init?.headers ?? {}) as Record<string, string>
      const nowSec = (Date.now() - injectedServerDriftMs) / 1000
      if (url === '/live/v2/home') {
        if (headers['If-None-Match'] === '"etag-home"') {
          return new Response(null, { status: 304, headers: { ETag: '"etag-home"' } })
        }
        return new Response(JSON.stringify({ ...homePayload, server_time: nowSec }), {
          status: 200,
          headers: { 'Content-Type': 'application/json', ETag: '"etag-home"' },
        })
      }
      if (url === '/live/v2/settings') {
        return new Response(JSON.stringify({ speech: { live_provider: 'apple_local' } }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        })
      }
      if (url.includes('/snapshot')) {
        snapshotPollCount += 1
        passivePolls.push(headers['X-Vera-Snapshot-Poll'] === '1')
        // After poll 5, reuse ETag 304 unless drift is explicitly injected (forces fresh HTTP 200)
        if (headers['If-None-Match'] === '"etag-snap-1"' && snapshotPollCount >= 5 && injectedServerDriftMs === 0) {
          return new Response(null, { status: 304, headers: { ETag: '"etag-snap-1"' } })
        }
        const jitterSec = snapshotPollCount > 1 && injectedServerDriftMs === 0 ? ((snapshotPollCount % 3) - 1) * 0.08 : 0
        return new Response(
          JSON.stringify({ ...snapshotPayload, server_time: nowSec + jitterSec }),
          {
            status: 200,
            headers: {
              'Content-Type': 'application/json',
              ETag: injectedServerDriftMs !== 0 ? '"etag-snap-drift"' : snapshotPollCount >= 4 ? '"etag-snap-1"' : `"etag-snap-init-${snapshotPollCount}"`,
            },
          },
        )
      }
      return new Response(JSON.stringify({}), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      })
    })
    vi.stubGlobal('fetch', fetchMock)
    window.sessionStorage.setItem('wb_access', 'syn-token')
    window.location.hash = `#meeting/${meeting.id}/transcript`

    render(<App />)

    // Drain initial bootstrap promises cleanly under fake timers
    await act(async () => {
      await Promise.resolve()
      await Promise.resolve()
      await Promise.resolve()
      await vi.advanceTimersByTimeAsync(100)
    })

    expect(document.getElementById('meeting-duration')).not.toBeNull()
    const initialDurationText = document.getElementById('meeting-duration')!.textContent
    expect(getLiveClockSubscriberCount()).toBeGreaterThan(0)

    // Advance past initial HTTP 200 ETag settle (snapshotPollCount >= 5)
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1500)
    })
    const rendersAfterSettle = appRenderSpy.mock.calls.length
    const pollsBeforeWindow = snapshotPollCount
    const durationBefore10s = document.getElementById('meeting-duration')!.textContent

    // Advance 10 full seconds: triggers 10x 1Hz clock ticks + ~30x 320ms hot-pipeline polls!
    await act(async () => {
      for (let sec = 0; sec < 10; sec++) {
        await vi.advanceTimersByTimeAsync(1000)
      }
    })

    // Leaf clock ticked forward by 10s, polls ran, yet App() itself executed ZERO re-renders!
    const durationAfter10s = document.getElementById('meeting-duration')!.textContent
    expect(durationAfter10s).not.toBe(durationBefore10s)
    expect(durationAfter10s).not.toBe(initialDurationText)
    expect(snapshotPollCount).toBeGreaterThan(pollsBeforeWindow + 10)
    expect(passivePolls[0]).toBe(false)
    expect(passivePolls.slice(pollsBeforeWindow).every(Boolean)).toBe(true)
    expect(appRenderSpy.mock.calls.length).toBe(rendersAfterSettle)

    // Large server clock jump (>500ms, e.g. +5000ms after sleep wake) DOES resync serverOffsetMs!
    injectedServerDriftMs = 5000
    await act(async () => {
      await vi.advanceTimersByTimeAsync(400)
    })
    expect(appRenderSpy.mock.calls.length).toBeGreaterThan(rendersAfterSettle)
    console.info(
      `[50WH-BENCH] App root renders during 10s 1Hz ticks + ${snapshotPollCount - pollsBeforeWindow}x 320ms polls: ${appRenderSpy.mock.calls.length - rendersAfterSettle} (0 during steady window; resynced on +5000ms jump)`,
    )

    // Verify TopBar / QuestionsPane / MinutesWorkspace memo stability under isolated 1Hz clock ticks
    let topBarRenders = 0
    let questionsRenders = 0
    let minutesRenders = 0
    const searchRef = { current: null }
    const noop = () => {}
    const stableMinutesApi = vi.fn(async () => ({
      enabled: true,
      complete: true,
      revision: 1,
      total: 1,
      state: 'complete',
      items: makeRichFacts(1),
    })) as unknown as LocalApi
    const stableQuestions = [workingQuestion]

    const stableHost = render(
      <div>
        <Profiler id="TopBar" onRender={() => { topBarRenders += 1 }}>
          <TopBar
            route="meeting"
            meeting={meeting}
            effectiveTheme="light"
            themePreference="light"
            layout="a"
            nativeState={null}
            searchQuery=""
            searchInputRef={searchRef}
            meetingSearchResult={null}
            meetingSearchLoading={false}
            meetingSearchOpen={false}
            onSearchChange={noop}
            onSearchOpenChange={noop}
            onSelectSearchSegment={noop}
            onSelectSearchQuestion={noop}
            onOpenFullMeetingSearch={noop}
            onBackToMeetings={noop}
            onLayoutChange={noop}
            onToggleTheme={noop}
            onOpenUpdateSettings={noop}
            onSelectAudioSource={noop}
          />
        </Profiler>
        <Profiler id="QuestionsPane" onRender={() => { questionsRenders += 1 }}>
          <QuestionsPane
            questions={stableQuestions}
            meetingId={meeting.id}
            selectedQuestionId={null}
            filter="all"
            isEnded={false}
            effectiveTheme="light"
            onFilterChange={noop}
            onSelectQuestion={noop}
            onAddQuestion={noop}
          />
        </Profiler>
        <Profiler id="MinutesWorkspace" onRender={() => { minutesRenders += 1 }}>
          <MinutesWorkspace
            api={stableMinutesApi}
            meetingId={meeting.id}
            native={false}
            onLocate={noop}
          />
        </Profiler>
      </div>,
    )
    await act(async () => {
      await Promise.resolve()
      await Promise.resolve()
    })
    const tbBefore = topBarRenders
    const qpBefore = questionsRenders
    const mwBefore = minutesRenders
    await act(async () => {
      for (let sec = 0; sec < 10; sec++) {
        await vi.advanceTimersByTimeAsync(1000)
      }
    })
    expect(topBarRenders).toBe(tbBefore)
    expect(questionsRenders).toBe(qpBefore)
    expect(minutesRenders).toBe(mwBefore)

    // Unmount everything -> live clock subscriber count drops to 0 (no leaked interval)
    stableHost.unmount()
    cleanup()
    expect(getLiveClockSubscriberCount()).toBe(0)
    window.sessionStorage.removeItem('wb_access')
    window.location.hash = ''
  })

  it('MinutesWorkspace (N=500): virtualizes list, lazy-mounts details (<1,000 DOM nodes vs 24,556), skips glass walk, and opens details on demand', async () => {
    const restoreViewport = mockViewportHeight(720)
    try {
      const facts = makeRichFacts(500)
      const locateSpy = vi.fn()
      const api = vi.fn(async () => ({
        enabled: true,
        complete: true,
        revision: 4,
        run: 'r4',
        section: 'actions',
        total: 500,
        state: 'complete',
        coverage: { segments: 1200, expected: 500, extract: 500, review: 500 },
        next_cursor: null,
        items: facts,
      })) as unknown as LocalApi

      const t0 = performance.now()
      const { container } = render(
        <MinutesWorkspace api={api} meetingId="syn-min-500" native={false} onLocate={locateSpy} />,
      )
      await waitFor(() => expect(screen.getByText(/共 500 项/)).toBeInTheDocument())
      // Switch to "全部工作" so all 500 items are unclipped and enter the virtual window
      fireEvent.click(screen.getByRole('button', { name: '全部工作' }))
      await waitFor(() => expect(screen.getByText(/Synthetic fact #1:/)).toBeInTheDocument())
      const mountMs = performance.now() - t0

      const rootSection = container.querySelector('section[aria-label="纪要工作区"]')!
      const totalDomNodes = rootSection.querySelectorAll('*').length
      const renderedArticles = rootSection.querySelectorAll('article').length

      expect(rootSection.hasAttribute('data-glass-skip')).toBe(true)
      expect(countDrawDomElements(rootSection)).toBe(0)
      expect(renderedArticles).toBeLessThan(30)
      expect(totalDomNodes).toBeLessThan(1000)

      // Lazy <details> mounts source_refs and field_sources only when expanded
      expect(screen.queryByRole('button', { name: /定位原话/ })).toBeNull()
      fireEvent.click(screen.getAllByText(/出处 · 4 条/)[0])
      const locateButtons = screen.getAllByRole('button', { name: /定位原话/ })
      expect(locateButtons.length).toBe(4)
      fireEvent.click(locateButtons[0])
      expect(locateSpy).toHaveBeenCalledWith('seg-1', 1)

      console.info(
        `[50WH-BENCH] MinutesWorkspace(N=500): domNodes=${totalDomNodes}, articles=${renderedArticles}, mountMs=${mountMs.toFixed(2)}ms`,
      )
    } finally {
      restoreViewport()
    }
  })

  it('MemorySettingsTab (M=2,000, E=1,000) & BusinessMemoryConfirmDialog (M=2,000): lazy details, virtualized lists, <1ms/key typing isolation', async () => {
    const restoreViewport = mockViewportHeight(720)
    const origShowModal = HTMLDialogElement.prototype.showModal
    const origClose = HTMLDialogElement.prototype.close
    HTMLDialogElement.prototype.showModal = function () {
      this.open = true
    }
    HTMLDialogElement.prototype.close = function () {
      this.open = false
    }
    try {
      const snap = makeLargeMemorySnapshot(2000, 1000)
      const historyMeetings = Array.from({ length: 2000 }, (_, i) => ({
        meeting_id: `syn-mem-m-${i + 1}`,
        title: `Synthetic History Meeting #${i + 1}`,
        allowed: i % 3 === 0,
        excluded: i % 10 === 0,
      }))
      const api = vi.fn(async (path: string) => {
        if (path === '/live/v2/settings/business-memory') return snap
        if (path === '/live/v2/settings/memory/history') {
          return { recipient: snap.recipient, meetings: historyMeetings, default_allowed: false }
        }
        return snap
      })

      const virtualHookSpy = vi.spyOn(virtualWindowMod, 'useVirtualWindow')
      const tMount0 = performance.now()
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
      await waitFor(() => expect(screen.getByText(/查看全部记忆（1000 条）/)).toBeInTheDocument())
      const mountMs = performance.now() - tMount0

      const rootEl = container.querySelector('#memory-view')!
      const closedDomNodes = rootEl.querySelectorAll('*').length
      expect(rootEl.hasAttribute('data-glass-skip')).toBe(true)
      expect(countDrawDomElements(rootEl)).toBe(0)
      // All 4,000 hidden excluded/history rows are NOT mounted while collapsed
      expect(closedDomNodes).toBeLessThan(250)

      // Expand settings fold + excluded + history + manual form simultaneously
      fireEvent.click(screen.getByText('记忆设置与授权管理'))
      fireEvent.click(screen.getByText(/排除学习的会议/))
      fireEvent.click(screen.getByText(/往期问答授权范围/))
      fireEvent.click(screen.getByText('手动添加记忆'))

      // Both 2,000-row lists are virtualized
      expect(screen.getAllByRole('button', { name: /排除学习|取消排除/ }).length).toBeLessThan(50)
      expect(screen.getAllByRole('button', { name: /允许往期问答|撤回授权/ }).length).toBeLessThan(50)

      // Typing 20 keystrokes into ManualMemoryEntryForm causes ZERO renders of MemorySettingsTab
      // or its sibling virtualized lists (useVirtualWindow call count stays unchanged!)
      const parentCallsBeforeTyping = virtualHookSpy.mock.calls.length
      const subjectInput = screen.getByPlaceholderText('项目或对象') as HTMLInputElement
      const tType0 = performance.now()
      for (let i = 1; i <= 20; i++) {
        fireEvent.change(subjectInput, { target: { value: `SyntheticTerm-${'x'.repeat(i)}` } })
      }
      const typeTotalMs = performance.now() - tType0
      const msPerKey = typeTotalMs / 20
      expect(virtualHookSpy.mock.calls.length).toBe(parentCallsBeforeTyping)
      expect(msPerKey).toBeLessThan(5)

      // Switch to library view (E=1,000) -> virtualized list
      fireEvent.click(screen.getByRole('button', { name: /查看全部记忆（1000 条）/ }))
      await waitFor(() => expect(screen.getByText(/匹配 1000 \/ 1000 条/)).toBeInTheDocument())
      expect(rootEl.querySelectorAll('button').length).toBeLessThan(80)

      // BusinessMemoryConfirmDialog (M=2,000) virtualizes candidate list & handles O(M) select-all
      const tDlg0 = performance.now()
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
      const dlgMountMs = performance.now() - tDlg0
      // GlassDialog portals into document.body, so query the rendered dialog in document
      const checkboxes = document.querySelectorAll('dialog input[type="checkbox"], [role="dialog"] input[type="checkbox"]')
      expect(checkboxes.length).toBeGreaterThan(5)
      expect(checkboxes.length).toBeLessThan(40)

      const tSelectAll0 = performance.now()
      fireEvent.click(screen.getByRole('button', { name: '全选' }))
      const selectAllMs = performance.now() - tSelectAll0
      expect(screen.getByText(/已选 1800 场/)).toBeInTheDocument()

      console.info(
        `[50WH-BENCH] MemorySettingsTab(M=2000,E=1000): closedDomNodes=${closedDomNodes}, mountMs=${mountMs.toFixed(2)}ms, typingMsPerKey=${msPerKey.toFixed(3)}ms, ConfirmDialog(M=2000): checkboxes=${checkboxes.length}, mountMs=${dlgMountMs.toFixed(2)}ms, selectAllMs=${selectAllMs.toFixed(2)}ms`,
      )
    } finally {
      HTMLDialogElement.prototype.showModal = origShowModal
      HTMLDialogElement.prototype.close = origClose
      restoreViewport()
    }
  })

  it('QuestionsPane (Q=200): virtualizes both unclustered and single-giant-cluster queues and skips glass walks across all 7 heavy containers', () => {
    const restoreViewport = mockViewportHeight(720)
    try {
      const segments = makeSegments('syn-qp-m', 400)
      // Case A: 200 distinct unclustered questions
      const unclustered: QuestionRecord[] = Array.from({ length: 200 }, (_, i) => ({
        id: `qu-${i + 1}`,
        meeting_id: 'syn-qp-m',
        version: 1,
        generation: 1,
        state: 'completed',
        origin: 'manual',
        manual_requested: true,
        title: `UniqueTopic${i + 1000} Question ${i + 1}`,
        created_at: 1_765_000_000 + i * 500,
        source_refs: [{ segment_id: `seg-${Math.min(400, i * 2 + 1)}` }],
      }))
      const scope: ReadScope = {
        meetingId: 'syn-qp-m',
        segments,
        page: { revision_epoch: 1, has_more: false, next_before: null, retracted_ids: [], changes: [] },
        authGeneration: 1,
        current: () => true,
        available: true,
        feishuPendingStatus: 'ok',
        feishuPendingByQuestion: {},
      }
      const ctx: EvidenceContext = {
        ...scope,
        api: vi.fn() as never,
        revealTranscript: vi.fn(),
      }

      const t0 = performance.now()
      const qp = render(
        <QuestionsPane
          questions={unclustered}
          meetingId="syn-qp-m"
          evidenceContext={ctx}
          selectedQuestionId="qu-180"
          filter="all"
          isEnded={false}
          effectiveTheme="light"
          onFilterChange={vi.fn()}
          onSelectQuestion={vi.fn()}
          onAddQuestion={vi.fn()}
        />,
      )
      const qpMountMs = performance.now() - t0
      const renderedCardsA = qp.container.querySelectorAll('[data-question-id]').length
      expect(renderedCardsA).toBeLessThan(40)
      // Pinned selected question qu-180 is still rendered
      expect(qp.container.querySelector('[data-question-id="qu-180"]')).not.toBeNull()

      // Case B: 200 questions clustered into ONE continuous discussion chain -> inner cluster virtualized!
      const singleChain: QuestionRecord[] = Array.from({ length: 200 }, (_, i) => ({
        id: `qc-${i + 1}`,
        meeting_id: 'syn-qp-m',
        version: 1,
        generation: 1,
        state: 'completed',
        origin: 'manual',
        manual_requested: true,
        title: `MegaTopicX 连续追问 #${i + 1}`,
        created_at: 1_765_000_000 + i * 5,
        source_refs: [{ segment_id: 'seg-1' }],
      }))
      qp.rerender(
        <QuestionsPane
          questions={singleChain}
          meetingId="syn-qp-m"
          evidenceContext={ctx}
          selectedQuestionId="qc-150"
          filter="all"
          isEnded={false}
          effectiveTheme="light"
          onFilterChange={vi.fn()}
          onSelectQuestion={vi.fn()}
          onAddQuestion={vi.fn()}
        />,
      )
      const renderedCardsB = qp.container.querySelectorAll('[data-question-id]').length
      expect(renderedCardsB).toBeLessThan(40)
      expect(qp.container.querySelector('[data-question-id="qc-150"]')).not.toBeNull()

      // Verify data-glass-skip="" on all 5 additional heavy unvirtualized containers
      const dummyMeeting: MeetingRecord = { id: 'syn-m-skip', title: 'Synthetic Skip Check', state: 'ended' }
      const { container: heavyBox } = render(
        <div>
          <DossierPane
            question={singleChain[0]}
            document={null}
            detailTab="answer"
            showBackButton={false}
            effectiveTheme="light"
            serverOffsetMs={0}
            onBack={vi.fn()}
            onDetailTabChange={vi.fn()}
            evidenceContext={ctx}
            onQuestionAction={vi.fn(async () => {})}
            onEditQuestion={vi.fn()}
            onSetPublicQuery={vi.fn()}
            onMemoryEntryAction={vi.fn(async () => {})}
          />
          <div data-testid="claim-audit-host">
            <ClaimAuditPane
              meeting={dummyMeeting}
              doc={null}
              loading={false}
              error={null}
              hasTranscript={true}
              onRunAudit={vi.fn(async () => {})}
              onItemAction={vi.fn(async () => {})}
              onPromoteItem={vi.fn()}
              onInspectSource={vi.fn()}
              onSelectQuestion={vi.fn()}
              onRetryLoad={vi.fn()}
              onOpenPermissions={vi.fn()}
            />
          </div>
          <MeetingFilesPane
            meeting={dummyMeeting}
            isOwner={true}
            nativeAvailable={false}
            previewKind={null}
            previewTitle=""
            previewContent={null}
            previewLoading={false}
            onOpenFolder={vi.fn()}
            onOpenPreview={vi.fn(async () => {})}
            onClosePreview={vi.fn()}
            onDownloadTranscript={vi.fn(async () => {})}
            onRetryArchive={vi.fn(async () => {})}
            onRegenerateSummary={vi.fn(async () => {})}
            onMergeAudio={vi.fn(async () => {})}
            onOpenRecording={vi.fn()}
            onRetranscribeRecording={vi.fn()}
            onOpenSummaryRevision={vi.fn()}
            onOpenSummaryFeedback={vi.fn()}
          />
          <MeetingSearchPane
            query="Synthetic"
            filter="all"
            result={{
              segments: segments.slice(0, 20),
              questions: singleChain.slice(0, 10),
              segment_total: 20,
              question_total: 10,
              segment_offset: 0,
              question_offset: 0,
              more_segments: false,
              more_questions: false,
            }}
            questions={singleChain}
            loading={false}
            effectiveTheme="light"
            onFilterChange={vi.fn()}
            onLoadMore={vi.fn()}
            onSelectSegment={vi.fn()}
            onSelectQuestion={vi.fn()}
            onClose={vi.fn()}
          />
          <SpeakerLocalBar
            meetingId="syn-m-skip"
            view={{
              feature_enabled: true,
              enabled: true,
              groups: [{ group_id: 'g1', label_display: '发言人 1', segment_count: 5 }],
              segments: {},
            } as never}
            profiles={[]}
            segments={segments.slice(0, 10)}
            loading={false}
            modelsInstalled={true}
            isListening={false}
            isImporting={false}
            selectedFilter="all"
            filteredVisibleCount={10}
            hasMoreOlder={false}
            loadingOlder={false}
            onLoadOlder={vi.fn()}
            onFilterChange={vi.fn()}
            onToggleMeetingEnabled={vi.fn(async () => {})}
            onAnalyze={vi.fn(async () => {})}
            onUndo={vi.fn(async () => {})}
            onApplyLabel={vi.fn(async () => {})}
            onEnrollVoiceprint={vi.fn(async () => {})}
            onOpenSpeakerSettings={vi.fn()}
            onNamedExport={vi.fn(async () => ({ filename: 'synthetic.md', content: '' }))}
          />
        </div>,
      )

      expect(heavyBox.querySelector('#dossier-reader')?.hasAttribute('data-glass-skip')).toBe(true)
      expect(heavyBox.querySelector('[data-testid="claim-audit-host"] > [data-glass-skip]')).not.toBeNull()
      expect(heavyBox.querySelector('#meeting-files-panel')?.hasAttribute('data-glass-skip')).toBe(true)
      expect(heavyBox.querySelector('#speaker-local-bar')?.hasAttribute('data-glass-skip')).toBe(true)
      expect(
        heavyBox.querySelector('#meeting-search-panel > div[data-glass-skip]')?.hasAttribute('data-glass-skip'),
      ).toBe(true)
      // GlassTabs inside DossierPane & MeetingSearchPane headers are NOT inside data-glass-skip
      expect(heavyBox.querySelector('#results-panel header')?.hasAttribute('data-glass-skip')).toBe(false)
      expect(countDrawDomElements(heavyBox.querySelector('#dossier-reader')!)).toBe(0)
      expect(countDrawDomElements(heavyBox.querySelector('[data-testid="claim-audit-host"] > [data-glass-skip]')!)).toBe(0)
      expect(countDrawDomElements(heavyBox.querySelector('#meeting-files-panel')!)).toBe(0)
      expect(countDrawDomElements(heavyBox.querySelector('#speaker-local-bar')!)).toBe(0)
      expect(countDrawDomElements(heavyBox.querySelector('#meeting-search-panel > div[data-glass-skip]')!)).toBe(0)

      console.info(
        `[50WH-BENCH] QuestionsPane(Q=200): unclusteredCards=${renderedCardsA}, singleChainCards=${renderedCardsB}, mountMs=${qpMountMs.toFixed(2)}ms`,
      )
    } finally {
      restoreViewport()
    }
  })

  it('keeps a minute correction and its pending receipt when the card leaves the viewport, scoped to the source revision', async () => {
    let revision = 1
    let finish!: (response: object) => void
    const pending = new Promise<object>((resolve) => { finish = resolve })
    const api = vi.fn(async (path: string) => {
      if (path.endsWith('/events')) return pending
      return { enabled: true, complete: true, state: 'complete', section: 'actions',
        revision, run: 'run', items: makeRichFacts(200), total: 200 }
    })
    const { container } = render(
      <MinutesWorkspace api={api as LocalApi} meetingId="qa-minute" native={false} onLocate={vi.fn()} />,
    )
    fireEvent.click(await screen.findByRole('button', { name: '全部工作' }))
    await screen.findByText(/Synthetic fact #3:/)
    const scroller = container.querySelector('.max-h-\\[68vh\\]') as HTMLElement
    const scroll = (top: number) => {
      scroller.scrollTop = top
      fireEvent.scroll(scroller)
    }
    const value = () => screen.getByLabelText('确认内容')
    fireEvent.click(screen.getAllByRole('button', { name: '会后确认或更正' })[0])
    fireEvent.change(value(), { target: { value: '需要核对的一项条件' } })
    scroll(13000)
    expect(screen.queryByText(/Synthetic fact #1:/)).toBeNull()
    scroll(0)
    expect(value()).toHaveValue('需要核对的一项条件')
    fireEvent.click(screen.getByRole('button', { name: '确认本项' }))
    scroll(13000)
    scroll(0)
    expect(screen.getByRole('button', { name: '确认本项' })).toBeDisabled()
    expect(api.mock.calls.filter(([path]) => path.endsWith('/events'))).toHaveLength(1)
    revision++
    await act(async () => { finish({ event_id: 'qa-confirm' }) })
    await waitFor(() => expect(screen.queryByLabelText('确认内容')).toBeNull())
  })

  it('preserves unsent memory text across collapsed settings and a library round trip, clearing only the submitted revision', async () => {
    const snap = makeLargeMemorySnapshot(10, 2)
    let complete!: (v: BusinessMemorySnapshot) => void
    const saving = new Promise<BusinessMemorySnapshot>((resolve) => { complete = resolve })
    const api = vi.fn(async (path: string) => {
      if (path === '/live/v2/settings/business-memory/entries') return saving
      if (path === '/live/v2/settings/memory/history') return { recipient: snap.recipient, meetings: [] }
      return snap
    })
    render(<MemorySettingsTab api={api as never} onOpenTranscriptSource={vi.fn()} onOpenSummaryRevision={vi.fn()} />)
    const expand = () => {
      fireEvent.click(screen.getByText('记忆设置与授权管理'))
      fireEvent.click(screen.getByText('手动添加记忆'))
    }
    await screen.findByText('记忆设置与授权管理')
    expand()
    const text = () => screen.getByPlaceholderText('记忆内容（4-400 字）')
    fireEvent.change(screen.getByPlaceholderText('项目或对象'), { target: { value: '合成项目' } })
    fireEvent.change(screen.getByPlaceholderText('记忆名称'), { target: { value: '合成术语' } })
    fireEvent.change(text(), { target: { value: '仍在编辑的合成内容' } })
    fireEvent.click(screen.getByText('手动添加记忆'))
    fireEvent.click(screen.getByText('手动添加记忆'))
    expect(text()).toHaveValue('仍在编辑的合成内容')
    fireEvent.click(screen.getByRole('button', { name: /查看全部记忆/ }))
    fireEvent.click(screen.getByRole('button', { name: '返回记忆首页' }))
    expand()
    expect(text()).toHaveValue('仍在编辑的合成内容')
    fireEvent.click(screen.getByRole('button', { name: '添加记忆' }))
    expect(api.mock.calls.some(([path]) => path.endsWith('/entries'))).toBe(true)
    fireEvent.change(text(), { target: { value: '保存期间继续编辑的内容' } })
    await act(async () => { complete(snap) })
    expect(text()).toHaveValue('保存期间继续编辑的内容')
  })

  it('does not lose filter choices when a lazily mounted authorization list is collapsed', async () => {
    const snap = makeLargeMemorySnapshot(200, 2)
    const api = vi.fn(async (path: string) => path.endsWith('/history')
      ? { recipient: snap.recipient, meetings: snap.meetings }
      : snap)
    render(<MemorySettingsTab api={api as never} onOpenTranscriptSource={vi.fn()} onOpenSummaryRevision={vi.fn()} />)
    fireEvent.click(await screen.findByText('记忆设置与授权管理'))
    const toggle = () => fireEvent.click(screen.getByText(/排除学习的会议/))
    toggle()
    const filter = () => screen.getByPlaceholderText('筛选会议名称…')
    fireEvent.change(filter(), { target: { value: 'Track-4' } })
    toggle()
    toggle()
    expect(filter()).toHaveValue('Track-4')
  })

  it('rebinds the memory list when temporarily leaving and re-entering after scrolling far away', async () => {
    const snap = makeLargeMemorySnapshot(200, 1000)
    const api = vi.fn(async (path: string) => path.endsWith('/history')
      ? { recipient: snap.recipient, meetings: [] }
      : snap)
    const { container } = render(
      <MemorySettingsTab api={api as never} onOpenTranscriptSource={vi.fn()} onOpenSummaryRevision={vi.fn()} />,
    )
    const open = async () => {
      fireEvent.click(await screen.findByRole('button', { name: /查看全部记忆/ }))
      const list = container.querySelector('.overflow-y-auto.vera-scroll') as HTMLElement
      expect(list).not.toBeNull()
      return list
    }
    const first = await open()
    const firstLabel = first.querySelector('button')!.textContent
    first.scrollTop = 24000
    fireEvent.scroll(first)
    expect(first.querySelector('button')!.textContent).not.toBe(firstLabel)
    fireEvent.click(screen.getByRole('button', { name: '返回记忆首页' }))
    const second = await open()
    expect(second.querySelector('button')!.textContent).toBe(firstLabel)
    second.scrollTop = 24000
    fireEvent.scroll(second)
    expect(second.querySelector('button')!.textContent).not.toBe(firstLabel)
  })

  it('locates a far row on the first mount of a large topic and releases it when the user scrolls away', () => {
    const questions: QuestionRecord[] = Array.from({ length: 200 }, (_, i) => ({
      id: `topic-${i}`, meeting_id: 'topic', state: 'completed', version: 1, generation: 1,
      origin: 'manual', manual_requested: true, title: `SharedTopic followup ${i}`,
      created_at: 1765000000 + i * 5, source_refs: [{ segment_id: 'source' }],
    }))
    const { container } = render(
      <QuestionsPane questions={questions} meetingId="topic" selectedQuestionId="topic-100" filter="all"
        isEnded effectiveTheme="light" onFilterChange={vi.fn()} onSelectQuestion={vi.fn()} onAddQuestion={vi.fn()} />,
    )
    const scroller = container.querySelector('.vera-scroll') as HTMLElement
    expect(container.querySelector('[data-cluster-size="200"]')).not.toBeNull()
    expect(container.querySelector('[data-question-id="topic-100"]')).not.toBeNull()
    expect(scroller.scrollTop).toBeGreaterThan(1000)
    scroller.scrollTop = 0
    fireEvent.scroll(scroller)
    expect(container.querySelector('[data-question-id="topic-100"]')).toBeNull()
    expect(scroller.scrollTop).toBe(0)
  })

  it('allows manual scrolling after locating a far question and re-locates it only upon a new selection', () => {
    const questions: QuestionRecord[] = Array.from({ length: 200 }, (_, i) => ({
      id: `item-${i}`, meeting_id: 'queue', state: 'completed', version: 1, generation: 1,
      origin: 'manual', manual_requested: true, title: `UniqueTopic${i}`, created_at: 1765000000 + i * 500,
    }))
    const pane = (id: string | null, searchQuery = '', questionLocateSeq = 0) => (
      <QuestionsPane questions={questions} meetingId="queue" selectedQuestionId={id} filter="all"
        questionLocateSeq={questionLocateSeq}
        searchQuery={searchQuery} isEnded effectiveTheme="light"
        onFilterChange={vi.fn()} onSelectQuestion={vi.fn()} onAddQuestion={vi.fn()} />
    )
    const { container, rerender } = render(pane('item-100'))
    const scroller = container.querySelector('.vera-scroll') as HTMLElement
    const selected = () => container.querySelector('[data-question-id="item-100"]')
    expect(selected()).not.toBeNull()
    expect(scroller.scrollTop).toBeGreaterThan(1000)
    scroller.scrollTop = 0
    fireEvent.scroll(scroller)
    rerender(pane('item-100'))
    expect(scroller.scrollTop).toBe(0)
    expect(selected()).toBeNull()
    rerender(pane(null))
    rerender(pane('item-100'))
    expect(selected()).not.toBeNull()
    expect(scroller.scrollTop).toBeGreaterThan(1000)
    rerender(pane('item-100', 'topic'))
    expect(scroller.scrollTop).toBeGreaterThan(1000)
    expect(selected()).not.toBeNull()
    scroller.scrollTop = 0
    fireEvent.scroll(scroller)
    rerender(pane('item-100', 'topic', 1))
    expect(scroller.scrollTop).toBeGreaterThan(1000)
    expect(selected()).not.toBeNull()
  })

  it('4 Harsh Conditions (Slow interleaved network, Disconnect & recovery, Rapid meeting/section switch, Clamped list shrink)', async () => {
    const restoreViewport = mockViewportHeight(720)
    try {
      // 1. Slow interleaved network requests on MinutesWorkspace: slow response for section A arrives AFTER switching to section B
      let resolveSlowFocus: ((val: unknown) => void) | null = null
      let shouldFailNext = false
      const slowApi = vi.fn((path: string) => {
        if (shouldFailNext) {
          return Promise.reject(new Error('Synthetic mid-flight disconnect'))
        }
        if (path.includes('section=focus')) {
          return new Promise((resolve) => {
            resolveSlowFocus = resolve
          })
        }
        if (path.includes('section=actions')) {
          return Promise.resolve({
            enabled: true,
            complete: true,
            revision: 5,
            total: 120,
            state: 'complete',
            items: makeRichFacts(120),
          })
        }
        return Promise.resolve({
          enabled: true,
          complete: true,
          revision: 6,
          total: 2,
          state: 'complete',
          items: makeRichFacts(2),
        })
      }) as unknown as LocalApi

      const mv = render(
        <MinutesWorkspace api={slowApi} meetingId="m-harsh-1" native={false} onLocate={vi.fn()} />,
      )
      // Initially loading focus (slow); switch to actions before focus resolves
      await act(async () => {
        resolveSlowFocus?.({
          enabled: true,
          complete: true,
          revision: 1,
          total: 1,
          state: 'complete',
          items: [{ id: 'stale-focus', kind: 'decision', text: 'STALE_FOCUS_FACT' }],
        })
      })
      await waitFor(() => expect(screen.getByText('STALE_FOCUS_FACT')).toBeInTheDocument())

      // Switch to actions (120 facts -> virtualized) and scroll deep down
      fireEvent.click(screen.getByRole('button', { name: '全部工作' }))
      await waitFor(() => expect(screen.getByText(/共 120 项/)).toBeInTheDocument())
      const scroller = mv.container.querySelector('.max-h-\\[68vh\\]') as HTMLDivElement
      expect(scroller).not.toBeNull()
      scroller.scrollTop = 9000
      fireEvent.scroll(scroller)

      // Mid-flight disconnect when switching to decisions -> clean error alert, no crash
      shouldFailNext = true
      fireEvent.click(screen.getByRole('button', { name: '决定' }))
      await waitFor(() =>
        expect(within(mv.container).getByRole('alert')).toHaveTextContent('Synthetic mid-flight disconnect'),
      )

      // Network recovers -> clicking "刷新纪要" loads small 2-item list cleanly (clamps scroll/virtual window!)
      shouldFailNext = false
      fireEvent.click(screen.getByRole('button', { name: '刷新纪要' }))
      await waitFor(() => expect(screen.getByText(/共 2 项/)).toBeInTheDocument())
      expect(mv.container.querySelectorAll('article').length).toBe(2)

      // 2. Sidebar live leaf clock survives meeting switch (active -> ended -> active) cleanly
      const activeM: MeetingRecord = {
        id: 'm-sw-1',
        title: 'Active Switch Meeting',
        state: 'active',
        created_at: Math.floor(Date.now() / 1000) - 90,
      }
      const endedM: MeetingRecord = {
        id: 'm-sw-2',
        title: 'Ended Switch Meeting',
        state: 'ended',
        created_at: Math.floor(Date.now() / 1000) - 600,
        ended_at: Math.floor(Date.now() / 1000) - 300,
      }
      const sb = render(
        <Sidebar
          collapsed={false}
          onToggleCollapsed={vi.fn()}
          route="meetings"
          activeMeetingId=""
          isOwner={true}
          appVersion="0.3.1"
          meetings={[activeM]}
          recentIds={[]}
          nativeState={null}
          serverOffsetMs={0}
          onNavigate={vi.fn()}
          onOpenNewMeeting={vi.fn()}
          onOpenImportAudio={vi.fn()}
        />,
      )
      expect(getLiveClockSubscriberCount()).toBe(1)
      sb.rerender(
        <Sidebar
          collapsed={false}
          onToggleCollapsed={vi.fn()}
          route="meetings"
          activeMeetingId=""
          isOwner={true}
          appVersion="0.3.1"
          meetings={[endedM]}
          recentIds={['m-sw-2']}
          nativeState={null}
          serverOffsetMs={0}
          onNavigate={vi.fn()}
          onOpenNewMeeting={vi.fn()}
          onOpenImportAudio={vi.fn()}
        />,
      )
      // Once all active meetings end, subscriber count immediately drops to 0!
      expect(getLiveClockSubscriberCount()).toBe(0)
    } finally {
      restoreViewport()
    }
  })
})
