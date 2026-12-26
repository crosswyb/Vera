import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import {
  clearApiEtagCache,
  createApiClient,
  getApiEtagCacheStats,
} from '../lib/api'
import {
  formatDeltaCursorQuery,
  mergeSnapshotDelta,
  parseDeltaCursorHeader,
  reconcileSnapshotForPoll,
} from '../lib/snapshotMerge'
import type {
  MeetingSnapshot,
  SnapshotDeltaCursor,
  SnapshotDeltaPayload,
  TranscriptSegment,
} from '../lib/types'

function makeSeg(seq: number, patch: Partial<TranscriptSegment> = {}): TranscriptSegment {
  return {
    id: `ep1:mic:s${seq}`,
    segment_id: `ep1:mic:s${seq}`,
    meeting_id: 'm-r5',
    type: 'transcript.final',
    source: 'microphone',
    revision: 1,
    event_seq: seq,
    text: `合成发言第 ${seq} 句`,
    ...patch,
  }
}

function makeCursor(patch: Partial<SnapshotDeltaCursor> = {}): SnapshotDeltaCursor {
  return {
    boot: 'boot-synth-01',
    ext: 0,
    since_seq: 120,
    db_seg_count: 120,
    q_ver: '10:0',
    d_ver: '10',
    m_ver: '120:caps123:',
    interim_seq: 0,
    rev_epoch: 0,
    retracted_count: 0,
    seg_reset_ver: 10,
    role: 'owner',
    ...patch,
  }
}

function makeBaseSnapshot(segCount = 120, qCount = 400, dCount = 396): MeetingSnapshot {
  const segments = Array.from({ length: segCount }, (_, i) => makeSeg(i + 1))
  const questions = Array.from({ length: qCount }, (_, i) => ({
    id: `q-${i}`,
    meeting_id: 'm-r5',
    title: `合成查证问题 ${i}`,
    state: i < dCount ? 'completed' : 'queued',
    version: 1,
    generation: 1,
    updated_at: 1000 + i,
  }))
  const documents = Array.from({ length: dCount }, (_, i) => ({
    id: `doc-${i}`,
    meeting_id: 'm-r5',
    question_id: `q-${i}`,
    question_version: 1,
    state: 'saved',
    basis_stale: false,
    created_at: 1000 + i,
  }))
  return {
    server_time: 1766000000,
    meeting: {
      id: 'm-r5',
      title: 'R5 增量快照合成基准',
      state: 'active',
      capture: { status: 'recording', level: 0.2, updated_at: 1766000000 },
      coordinator_state: 'pending',
    },
    segments,
    transcript_page: {
      has_more: false,
      next_before: null,
      revision_epoch: 0,
      changes: [],
      retracted_ids: [],
    },
    segment_count: segCount,
    questions,
    documents,
    detection_tasks: [],
    automation_progress: {
      processed: segCount - 5,
      pending: 5,
      pending_characters: 200,
      strategy: 'live',
      recovering: 0,
      needs_review: 0,
      dismissed: 0,
      complete: false,
      held_questions: 0,
    },
    activity: [{ id: 'ev-1', type: 'transcript.final', seq: segCount }],
    speech_gaps: [],
    counts: { completed: dCount, queued: qCount - dCount, documents: dCount },
    capabilities: { model_enabled: true, search_enabled: true },
    feishu_pending_status: 'ok',
    feishu_pending_by_question: {},
    output_directory: '/tmp/synth-out',
  }
}

describe('50WH R5 Snapshot Delta Protocol & Referential Identity', () => {
  beforeEach(() => {
    clearApiEtagCache()
  })

  afterEach(() => {
    vi.restoreAllMocks()
    clearApiEtagCache()
  })

  it('round-trips X-Vera-Delta-Cursor header and rejects malformed headers', () => {
    const cursor = makeCursor({ interim_seq: 42, m_ver: '5010:abc123:lo1:sl11:cl0' })
    const encoded = formatDeltaCursorQuery(cursor)
    expect(parseDeltaCursorHeader(encoded)).toEqual(cursor)
    expect(parseDeltaCursorHeader(null)).toBeNull()
    expect(parseDeltaCursorHeader('')).toBeNull()
    expect(parseDeltaCursorHeader('boot=only')).toBeNull()
    expect(parseDeltaCursorHeader(encoded.replace('since_seq=120', 'since_seq=-1'))).toBeNull()
    expect(parseDeltaCursorHeader(encoded.replace('db_seg_count=120', 'db_seg_count=abc'))).toBeNull()
  })

  it.each([
    {
      name: 'pure interim insert & update preserves all unchanged section references',
      delta: {
        delta: true,
        delta_cursor: makeCursor({ interim_seq: 1 }),
        server_time: 1766000001,
        segments_append: [],
        interims: [
          makeSeg(121, {
            id: 'ep1:mic:live-1',
            segment_id: 'ep1:mic:live-1',
            type: 'transcript.interim',
            text: '实时流式更新一',
          }),
        ],
        interims_replace: true,
        segment_count: 121,
        transcript_page_patch: { has_more: true, next_before: 2, revision_epoch: 0 },
        capture_patch: { updated_at: 1766000001, level: 0.45 },
      } satisfies SnapshotDeltaPayload,
      expectedLen: 120,
      expectedLastType: 'transcript.interim',
      expectedLastText: '实时流式更新一',
      expectMeetingSame: false,
      expectQuestionsSame: true,
      expectDocsSame: true,
    },
    {
      name: 'pure transcript.final append slides 120-item window and keeps questions/docs identity',
      delta: {
        delta: true,
        delta_cursor: makeCursor({ since_seq: 121, db_seg_count: 121 }),
        server_time: 1766000002,
        segments_append: [makeSeg(121, { text: '第 121 句定稿' })],
        interims: [],
        interims_replace: true,
        segment_count: 121,
        transcript_page_patch: { has_more: true, next_before: 2, revision_epoch: 0 },
        automation_progress_patch: { processed: 115, pending: 6, pending_characters: 260, all_processed: false },
        activity_append: [{ id: 'ev-121', type: 'transcript.final', seq: 121 }],
      } satisfies SnapshotDeltaPayload,
      expectedLen: 120,
      expectedLastType: 'transcript.final',
      expectedLastText: '第 121 句定稿',
      expectMeetingSame: true,
      expectQuestionsSame: true,
      expectDocsSame: true,
    },
  ])('$name', ({ delta, expectedLen, expectedLastType, expectedLastText, expectMeetingSame, expectQuestionsSame, expectDocsSame }) => {
    const base = makeBaseSnapshot(120, 400, 396)
    const merged = mergeSnapshotDelta(base, delta)
    expect(merged.wasDelta).toBe(true)
    expect(merged.cursor).toEqual(delta.delta_cursor)
    expect(merged.snapshot.segments).toHaveLength(expectedLen)
    expect(merged.snapshot.segments[expectedLen - 1].type).toBe(expectedLastType)
    expect(merged.snapshot.segments[expectedLen - 1].text).toBe(expectedLastText)
    expect(merged.snapshot.questions === base.questions).toBe(expectQuestionsSame)
    expect(merged.snapshot.documents === base.documents).toBe(expectDocsSame)
    expect(merged.snapshot.meeting === base.meeting).toBe(expectMeetingSame)
    expect(merged.snapshot.detection_tasks).toBe(base.detection_tasks)
    expect(merged.snapshot.counts).toBe(base.counts)
    expect(merged.snapshot.feishu_pending_by_question).toBe(base.feishu_pending_by_question)
  })

  it('cleanly promotes an active interim to final and removes stale interims on empty replace', () => {
    const base = makeBaseSnapshot(3, 5, 5)
    // 1) Add interim live-seg
    const step1 = mergeSnapshotDelta(base, {
      delta: true,
      delta_cursor: makeCursor({ since_seq: 3, db_seg_count: 3, interim_seq: 1 }),
      segments_append: [],
      interims: [makeSeg(4, { id: 'ep1:mic:live', segment_id: 'ep1:mic:live', type: 'transcript.interim', revision: 1, text: '临时中' })],
      interims_replace: true,
      segment_count: 4,
    })
    expect(step1.snapshot.segments).toHaveLength(4)
    expect(step1.snapshot.segments[3].type).toBe('transcript.interim')

    // 2) Promote to final (no duplicate!)
    const step2 = mergeSnapshotDelta(step1.snapshot, {
      delta: true,
      delta_cursor: makeCursor({ since_seq: 4, db_seg_count: 4, interim_seq: 2 }),
      segments_append: [makeSeg(4, { id: 'ep1:mic:live', segment_id: 'ep1:mic:live', type: 'transcript.final', revision: 2, text: '正式定稿' })],
      interims: [],
      interims_replace: true,
      segment_count: 4,
    })
    expect(step2.snapshot.segments).toHaveLength(4)
    expect(step2.snapshot.segments[3].type).toBe('transcript.final')
    expect(step2.snapshot.segments[3].text).toBe('正式定稿')

    // 3) Fail-safe reset (delta: false) strips delta metadata and heals cleanly
    const fullReset = makeBaseSnapshot(2, 2, 2)
    const step3 = mergeSnapshotDelta(step2.snapshot, {
      ...fullReset,
      delta: false,
      delta_cursor: makeCursor({ boot: 'boot-new', since_seq: 2, db_seg_count: 2 }),
    } as SnapshotDeltaPayload)
    expect(step3.wasDelta).toBe(false)
    expect(step3.cursor?.boot).toBe('boot-new')
    expect('delta' in step3.snapshot).toBe(false)
    expect('delta_cursor' in step3.snapshot).toBe(false)
    expect(step3.snapshot.segments).toHaveLength(2)

    // 4) Delta without baseline throws cleanly so caller resets to full load
    expect(() =>
      mergeSnapshotDelta(null, { delta: true, segments_append: [] } satisfies SnapshotDeltaPayload),
    ).toThrow()
  })

  it('integrates delta polling with createApiClient ETag 304, single cache slot, X-Vera-Snapshot-Poll, and disconnect recovery', async () => {
    const baseSnap = makeBaseSnapshot(10, 400, 396)
    const c1 = makeCursor({ since_seq: 10, db_seg_count: 10, interim_seq: 0 })
    const c2 = makeCursor({ since_seq: 10, db_seg_count: 10, interim_seq: 1 })
    const c3 = makeCursor({ boot: 'boot-restarted', since_seq: 11, db_seg_count: 11, interim_seq: 0 })

    let callIdx = 0
    const seenUrls: string[] = []
    const seenHeaders: Array<Record<string, string>> = []

    const fetcher = vi.fn(async (url: string, init?: RequestInit) => {
      callIdx += 1
      seenUrls.push(url)
      seenHeaders.push((init?.headers ?? {}) as Record<string, string>)

      // 1) Initial full load
      if (callIdx === 1) {
        return Response.json(baseSnap, {
          headers: {
            ETag: '"snap-e1"',
            'X-Vera-Delta-Cursor': formatDeltaCursorQuery(c1),
          },
        })
      }
      // 2) Idle delta poll -> 304
      if (callIdx === 2) {
        return new Response(null, { status: 304, headers: { ETag: '"snap-e1"' } })
      }
      // 3) Live interim delta -> 200 compact delta
      if (callIdx === 3) {
        const deltaPayload: SnapshotDeltaPayload = {
          delta: true,
          delta_cursor: c2,
          server_time: 1766000010,
          segments_append: [],
          interims: [makeSeg(11, { id: 'ep1:mic:live', segment_id: 'ep1:mic:live', type: 'transcript.interim', text: '流式增量文本' })],
          interims_replace: true,
          segment_count: 11,
        }
        return Response.json(deltaPayload, {
          headers: {
            ETag: '"snap-e2"',
            'X-Vera-Delta-Cursor': formatDeltaCursorQuery(c2),
          },
        })
      }
      // 4) Idle poll after delta -> 304 with new ETag!
      if (callIdx === 4) {
        return new Response(null, { status: 304, headers: { ETag: '"snap-e2"' } })
      }
      // 5) Server restart -> fail-safe full reset delta: false
      const restarted = makeBaseSnapshot(11, 400, 396)
      return Response.json(
        { ...restarted, delta: false, delta_cursor: c3 },
        {
          headers: {
            ETag: '"snap-e3"',
            'X-Vera-Delta-Cursor': formatDeltaCursorQuery(c3),
          },
        },
      )
    })
    vi.stubGlobal('fetch', fetcher)

    const api = createApiClient({ getToken: () => 'synth-tok', getAuthGeneration: () => 1 })
    const basePath = '/live/v2/meetings/m-r5/snapshot'
    const state: { snap: MeetingSnapshot | null; cursor: SnapshotDeltaCursor | null } = {
      snap: null,
      cursor: null,
    }

    const poll = async (initial = false) => {
      const path = !initial && state.cursor ? `${basePath}?delta=1&${formatDeltaCursorQuery(state.cursor)}` : basePath
      const res = await api<MeetingSnapshot>(path, {
        snapshotPoll: !initial,
        etagCacheKey: basePath,
        transformForCache: (raw, prevCached, headers) => {
          const hdrCur = parseDeltaCursorHeader(headers.get('X-Vera-Delta-Cursor'))
          const merged = mergeSnapshotDelta(
            state.snap ?? ((prevCached as MeetingSnapshot | null) ?? null),
            raw as MeetingSnapshot | SnapshotDeltaPayload,
          )
          state.cursor = merged.cursor ?? hdrCur
          return merged.snapshot
        },
      })
      state.snap = res
      return res
    }

    // 1) Initial full load
    const s1 = await poll(true)
    expect(seenUrls[0]).toBe(basePath)
    expect(state.cursor).toEqual(c1)
    expect(getApiEtagCacheStats().entries).toBe(1)

    // 2) Idle delta poll -> 304 + X-Vera-Snapshot-Poll: 1 + exact same object ref!
    const s2 = await poll(false)
    expect(seenUrls[1]).toContain('?delta=1&')
    expect(seenHeaders[1]['X-Vera-Snapshot-Poll']).toBe('1')
    expect(seenHeaders[1]['If-None-Match']).toBe('"snap-e1"')
    expect(s2).toBe(s1)

    // 3) Live interim delta -> compact merge, single cache entry, exact questions/docs ref preserved!
    const s3 = await poll(false)
    expect(s3).not.toBe(s1)
    expect(s3.segments).toHaveLength(11)
    expect(s3.segments[10].text).toBe('流式增量文本')
    expect(s3.questions).toBe(s1.questions)
    expect(s3.documents).toBe(s1.documents)
    expect(getApiEtagCacheStats().entries).toBe(1)

    // 4) Idle poll after delta -> sends updated ETag '"snap-e2"' and gets 304!
    const s4 = await poll(false)
    expect(seenHeaders[3]['If-None-Match']).toBe('"snap-e2"')
    expect(s4).toBe(s3)

    // 5) Server restart -> fail-safe full reset delta: false updates cursor to new boot_id
    const s5 = await poll(false)
    expect(s5.segments).toHaveLength(11)
    expect(s5.segments[10].type).toBe('transcript.final')
    expect(state.cursor?.boot).toBe('boot-restarted')
    expect(getApiEtagCacheStats().entries).toBe(1)
  })

  it('benchmarks full 1.5MB JSON.parse+reconcileSnapshotForPoll vs compact delta JSON.parse+mergeSnapshotDelta', () => {
    const base = makeBaseSnapshot(120, 400, 396)
    // Enrich synthetic questions with realistic brief/claims/sources payload (~1.5 MB total)
    const heavyQuestions = base.questions.map((q, i) => ({
      ...q,
      ...(i < 396
        ? {
            result: {
              evidence_status: 'sufficient',
              brief: {
                short_answer: `问题 ${i} 合成核验结论：在 5000 段长会议下增量拉取可将荷载压缩超过九成。`.repeat(14),
                caveat: '仅基于合成压测数据集。'.repeat(6),
              },
              claims: [
                { id: `c1-${i}`, text: '核验论点一：端到端吞吐对比。'.repeat(28), source_id: 's1', quote: '依据引文'.repeat(12) },
                { id: `c2-${i}`, text: '核验论点二：断线自愈验证。'.repeat(28), source_id: 's2', quote: '依据引文'.repeat(12) },
              ],
              sources: [
                { id: 's1', title: `规范文档 ${i}`, url: `https://example.invalid/a/${i}`, snippet: '规范摘录'.repeat(30) },
                { id: 's2', title: `基准报告 ${i}`, url: `https://example.invalid/b/${i}`, snippet: '基准摘录'.repeat(30) },
              ],
            },
          }
        : {}),
    }))
    const heavyBase: MeetingSnapshot = { ...base, questions: heavyQuestions, segment_count: 5000 }
    const nextSeg = makeSeg(5001, {
      id: 'ep1:mic:live',
      segment_id: 'ep1:mic:live',
      type: 'transcript.interim',
      text: '正在实时识别的合成发言增量内容',
    })
    const fullStr = JSON.stringify({
      ...heavyBase,
      server_time: 1766000001,
      segments: [...heavyBase.segments.slice(1), nextSeg],
      segment_count: 5001,
    })
    const deltaStr = JSON.stringify({
      delta: true,
      delta_cursor: makeCursor({ since_seq: 5000, db_seg_count: 5000, interim_seq: 1 }),
      server_time: 1766000001,
      segments_append: [],
      interims: [nextSeg],
      interims_replace: true,
      segment_count: 5001,
      transcript_page_patch: { has_more: true, next_before: 2, revision_epoch: 0 },
    } satisfies SnapshotDeltaPayload)

    // Warmup
    for (let i = 0; i < 3; i++) {
      reconcileSnapshotForPoll(heavyBase, JSON.parse(fullStr) as MeetingSnapshot)
      mergeSnapshotDelta(heavyBase, JSON.parse(deltaStr) as SnapshotDeltaPayload)
    }

    const iters = 30
    const t0 = performance.now()
    let lastFull: MeetingSnapshot | null = null
    for (let i = 0; i < iters; i++) {
      lastFull = reconcileSnapshotForPoll(heavyBase, JSON.parse(fullStr) as MeetingSnapshot)
    }
    const fullMs = (performance.now() - t0) / iters

    const t1 = performance.now()
    let lastDelta: MeetingSnapshot | null = null
    for (let i = 0; i < iters; i++) {
      lastDelta = mergeSnapshotDelta(heavyBase, JSON.parse(deltaStr) as SnapshotDeltaPayload).snapshot
    }
    const deltaMs = (performance.now() - t1) / iters

    console.log(
      `[50WH-R5-FE-BENCH] fullBytes=${fullStr.length} deltaBytes=${deltaStr.length} ` +
      `fullParseMerge=${fullMs.toFixed(3)}ms deltaParseMerge=${deltaMs.toFixed(4)}ms ` +
      `speedup=${(fullMs / Math.max(deltaMs, 0.0001)).toFixed(1)}x`,
    )
    expect(lastFull?.questions).toBe(heavyBase.questions)
    expect(lastDelta?.questions).toBe(heavyBase.questions)
    expect(lastDelta?.documents).toBe(heavyBase.documents)
    expect(deltaStr.length).toBeLessThan(fullStr.length / 100)
    expect(deltaMs).toBeLessThan(fullMs / 10)
  })
})
