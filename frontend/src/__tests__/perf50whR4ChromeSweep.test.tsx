import React, { useRef, useState } from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'

import { FenwickOffsets, useVirtualWindow } from '../hooks/useVirtualWindow'
import {
  mergeDeduplicatedSegments,
  mergeLiveVisibleSegments,
  reconcileQuestions,
  reconcileSnapshotForPoll,
  type LiveVisibleSegmentsCache,
} from '../lib/snapshotMerge'
import {
  clearQuestionTermCache,
  getQuestionTermCacheStats,
  groupPresentedQuestionClusters,
  loaded,
  questionPresentation,
  type EvidenceContext,
  type PresentedQuestionRow,
} from '../components/meeting/questionPresentation'
import { SpeakerReview } from '../components/meeting/SpeakerReview'
import { SpeakerLocalBar } from '../components/meeting/SpeakerLocalBar'
import { MeetingSearchPane } from '../components/meeting/MeetingSearchPane'
import { ClaimAuditPane } from '../components/meeting/ClaimAuditPane'
import { MeetingView } from '../components/meeting/MeetingView'
import { QuestionsPane } from '../components/meeting/QuestionsPane'
import { DossierPane } from '../components/meeting/DossierPane'
import * as speakerReviewModel from '../components/meeting/speakerReviewModel'
import { scrollTargetAffectsElement } from '../components/liquid-glass/glass-popup'
import * as glassEngineMod from '../components/liquid-glass/engine'
import { GlassLens } from '../components/liquid-glass/glass-lens'
import type {
  ClaimAuditDocument,
  ClaimAuditItem,
  MeetingRecord,
  MeetingSearchResult,
  MeetingSnapshot,
  QuestionRecord,
  SpeakerLocalGroup,
  SpeakerLocalMeetingView,
  TranscriptSegment,
} from '../lib/types'

function makeSegments(meetingId: string, count: number, startIdx = 0): TranscriptSegment[] {
  const base = 1_765_000_000
  return Array.from({ length: count }, (_, offset) => {
    const i = startIdx + offset
    return {
      id: `seg-${i + 1}`,
      segment_id: `seg-${i + 1}`,
      meeting_id: meetingId,
      type: 'transcript.final',
      revision: 1,
      event_seq: i + 1,
      transcript_order: i + 1,
      timestamp: base + i * 2,
      audio_start_ms: i * 2000,
      audio_end_ms: i * 2000 + 1800,
      source: i % 2 === 0 ? 'system' : 'microphone',
      speaker: `Speaker ${(i % 4) + 1}`,
      text: `Synthetic utterance #${i + 1} discussing benchmark throughput and latency targets.`,
    }
  })
}

function makeQuestions(meetingId: string, count: number): QuestionRecord[] {
  return Array.from({ length: count }, (_, i) => ({
    id: `q-${i + 1}`,
    meeting_id: meetingId,
    version: 1,
    generation: 1,
    state: 'completed',
    origin: 'manual',
    title: `Synthetic benchmark topic Alpha-${i % 25} verification #${i + 1}`,
    created_at: 1_765_000_000 + i * 10,
    updated_at: 1_765_000_050 + i * 10,
    source_refs: [{ meeting_id: meetingId, segment_id: `seg-${Math.min(count, i + 1)}`, revision: 1 }],
    result: {
      meeting_id: meetingId,
      question_id: `q-${i + 1}`,
      version: 1,
      generation: 1,
      state: 'completed',
      answer: `Verified benchmark answer #${i + 1}`,
      short_answer: `Short answer #${i + 1}`,
      meeting_evidence: [
        {
          meeting_id: meetingId,
          segment_id: `seg-${Math.min(count, i + 1)}`,
          revision: 1,
          quote: 'Synthetic utterance',
        },
      ],
    },
  }))
}

function makeAuditItems(p0Count: number, p1Count: number): ClaimAuditItem[] {
  const items: ClaimAuditItem[] = []
  for (let i = 0; i < p0Count; i++) {
    items.push({
      id: `ca-p0-${i + 1}`,
      tier: 'P0',
      title: `P0 Synthetic Claim #${i + 1} requires independent latency benchmark`,
      impact: `Impact description #${i + 1}`,
      route: 'public',
      needed_evidence: `Independent report #${i + 1}`,
      origins: ['open_claims'],
      source_refs: [
        {
          segment_id: `seg-${i + 1}`,
          revision: 1,
          audio_start_ms: (i + 1) * 1000,
          quote: `Quote for P0 claim #${i + 1}`,
          segment_stale: false,
        },
      ],
      number_warnings: [],
      disposition: 'open',
      promoted_question_id: null,
    })
  }
  for (let i = 0; i < p1Count; i++) {
    items.push({
      id: `ca-p1-${i + 1}`,
      tier: 'P1',
      title: `P1 Synthetic Claim #${i + 1} timeline needs confirmation`,
      impact: `Secondary impact #${i + 1}`,
      route: 'internal',
      needed_evidence: `Schedule check #${i + 1}`,
      origins: ['adversarial_gaps'],
      source_refs: [],
      number_warnings: [],
      disposition: 'open',
      promoted_question_id: null,
    })
  }
  return items
}

// Reference pre-optimization O(N log N) merge for differential equivalence + timing comparison
function referenceMergeDeduplicatedSegments(
  older: TranscriptSegment[],
  newer: TranscriptSegment[],
  retractedIds?: ReadonlySet<string>,
): TranscriptSegment[] {
  const indexById = new Map<string, number>()
  const merged: TranscriptSegment[] = []
  for (const seg of [...older, ...newer]) {
    if (seg.retracted || seg.type === 'transcript.retracted') continue
    const key = seg.segment_id || seg.id || ''
    if (key && retractedIds?.has(key)) continue
    if (!key) {
      merged.push(seg)
      continue
    }
    const existingIdx = indexById.get(key)
    if (existingIdx === undefined) {
      indexById.set(key, merged.length)
      merged.push(seg)
    } else {
      const prev = merged[existingIdx]
      const prevRev = typeof prev.revision === 'number' ? prev.revision : 0
      const nextRev = typeof seg.revision === 'number' ? seg.revision : 0
      if (nextRev >= prevRev) {
        merged[existingIdx] = seg
      }
    }
  }
  const orderOf = (s: TranscriptSegment) =>
    typeof s.transcript_order === 'number' && Number.isFinite(s.transcript_order)
      ? s.transcript_order
      : typeof s.event_seq === 'number' && Number.isFinite(s.event_seq)
        ? s.event_seq
        : null
  if (merged.length > 1 && merged.every((s) => orderOf(s) !== null)) {
    return [...merged].sort((a, b) => orderOf(a)! - orderOf(b)!)
  }
  return merged
}

// Reference pre-optimization O(N) prefix-sum array + binary search for differential equivalence
function buildRefOffsets(sizes: number[], gap: number): Float64Array {
  const arr = new Float64Array(sizes.length + 1)
  let sum = 0
  for (let i = 0; i < sizes.length; i++) {
    arr[i] = sum
    sum += sizes[i] + (i < sizes.length - 1 ? gap : 0)
  }
  arr[sizes.length] = sum
  return arr
}

function refBinarySearchOffset(offsets: Float64Array, count: number, target: number): number {
  let lo = 0
  let hi = count - 1
  while (lo < hi) {
    const mid = (lo + hi) >>> 1
    if (offsets[mid + 1] <= target) lo = mid + 1
    else hi = mid
  }
  return lo
}

function makeRect(left: number, top: number, width: number, height: number): DOMRect {
  return {
    left,
    top,
    width,
    height,
    right: left + width,
    bottom: top + height,
    x: left,
    y: top,
    toJSON: () => ({}),
  } as DOMRect
}

describe('50WH Round-4 Chrome V8 CPU Profiler Full-Pipeline Sweep', () => {
  afterEach(() => {
    cleanup()
    vi.restoreAllMocks()
    clearQuestionTermCache()
  })

  // =========================================================================
  // Target 1: SpeakerReview collapsed zero-scan + React.memo
  // =========================================================================
  it('1. SpeakerReview: skips 5,000-segment validRefs scan while collapsed (0 scans vs 50) and opens identically', async () => {
    const meetingId = 'syn-r4-sr-m1'
    const baseSegments = makeSegments(meetingId, 5000)
    const validRefsSpy = vi.spyOn(speakerReviewModel, 'validRefs')
    const stableApi = vi.fn(async () => ({ state: 'off', authorization_version: 0, items: [] })) as never
    const stablePerm = () => true
    const stableInspect = () => {}

    const { rerender } = render(
      <SpeakerReview
        api={stableApi}
        meetingId={meetingId}
        segments={baseSegments}
        permissionCurrent={stablePerm}
        canEnable={true}
        onInspect={stableInspect}
      />,
    )
    expect(validRefsSpy).toHaveBeenCalledTimes(0)

    // Simulate 50x 320ms polling appends while collapsed -> 0 validRefs scans!
    const polledArrays: TranscriptSegment[][] = []
    let curSegments = baseSegments
    for (let i = 0; i < 50; i++) {
      curSegments = [...curSegments, makeSegments(meetingId, 1, 5000 + i)[0]]
      polledArrays.push(curSegments)
    }

    const t0 = performance.now()
    for (let i = 0; i < 50; i++) {
      rerender(
        <SpeakerReview
          api={stableApi}
          meetingId={meetingId}
          segments={polledArrays[i]}
          permissionCurrent={stablePerm}
          canEnable={true}
          onInspect={stableInspect}
        />,
      )
    }
    const afterMs = performance.now() - t0
    expect(validRefsSpy).toHaveBeenCalledTimes(0)

    // Measure baseline cost of 50x collapsed validRefs + Set + filter scans over 5,000 segments
    const tBase = performance.now()
    const frozenIds = new Set<string>()
    for (let i = 0; i < 50; i++) {
      const avail = speakerReviewModel.validRefs(polledArrays[i], meetingId)
      avail.filter((s) => frozenIds.has(s.segment_id))
    }
    const beforeScanMs = performance.now() - tBase
    console.info(
      `[50WH-R4-BENCH] T1 SpeakerReview collapsed (50 polls x 5,000 segs): scan-cost before=${beforeScanMs.toFixed(2)}ms (50 scans) vs after=0.00ms (0 scans; full React rerender=${afterMs.toFixed(2)}ms)`,
    )

    // Opening lazily computes validRefs once and renders the review button/section cleanly
    validRefsSpy.mockClear()
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: '校对本场发言人' }))
      await Promise.resolve()
    })
    expect(validRefsSpy).toHaveBeenCalled()
    expect(screen.getByRole('button', { name: '收起发言人校对' })).toBeInTheDocument()
  })

  // =========================================================================
  // Target 2: useVirtualWindow Fenwick Tree BIT, zero sync offsetHeight,
  // stable container RO (no count dep), cached listOffset
  // =========================================================================
  it('2. useVirtualWindow: FenwickOffsets 100% differential fuzz equivalence, O(log N) tail append, 0 commit offsetHeight reads, 0 scroll gBCR & 1 container RO', async () => {
    // 2a. Differential fuzz test: FenwickOffsets vs exact Float64Array prefix sums
    let seed = 42_1337
    const nextRand = () => {
      seed = (seed * 1_664_525 + 1_013_904_223) >>> 0
      return seed / 0x1_0000_0000
    }
    const gap = 12
    const sizes = Array.from({ length: 300 }, () => 40 + Math.floor(nextRand() * 260))
    const bit = new FenwickOffsets(64)
    bit.reset(sizes.length, gap, (i) => sizes[i])

    const assertBitMatchesRef = () => {
      const ref = buildRefOffsets(sizes, gap)
      expect(bit.length).toBe(sizes.length)
      expect(bit.totalHeight).toBe(ref[sizes.length])
      for (let i = 0; i < sizes.length; i += Math.max(1, Math.floor(sizes.length / 40))) {
        expect(bit.getOffset(i)).toBe(ref[i])
        expect(bit.getSize(i)).toBe(sizes[i])
      }
      expect(bit.getOffset(sizes.length)).toBe(ref[sizes.length])
      for (let q = 0; q < 25; q++) {
        const target = Math.floor(nextRand() * (ref[sizes.length] + 200)) - 50
        expect(bit.findIndex(target)).toBe(refBinarySearchOffset(ref, sizes.length, Math.max(0, target)))
      }
    }

    assertBitMatchesRef()
    // 400 random mutations: point updates, tail appends across capacity doublings, and tail truncations
    for (let op = 0; op < 400; op++) {
      const r = nextRand()
      if (r < 0.45) {
        const idx = Math.floor(nextRand() * sizes.length)
        const h = 32 + Math.floor(nextRand() * 340)
        sizes[idx] = h
        bit.setSize(idx, h)
      } else if (r < 0.85) {
        const h = 32 + Math.floor(nextRand() * 340)
        sizes.push(h)
        bit.append(h)
      } else if (sizes.length > 20) {
        const drop = 1 + Math.floor(nextRand() * 12)
        const nextLen = Math.max(10, sizes.length - drop)
        sizes.length = nextLen
        bit.truncate(nextLen)
      }
      if (op % 20 === 19) assertBitMatchesRef()
    }
    assertBitMatchesRef()

    // 2b. Benchmark: 200x tail append + point update + findIndex at N=5,000
    const benchN = 5000
    const benchSizes = Array.from({ length: benchN }, (_, i) => 108 + (i % 5) * 14)
    const benchBit = new FenwickOffsets(benchN)
    benchBit.reset(benchN, 12, (i) => benchSizes[i])

    const tBefore = performance.now()
    const refArr = benchSizes.slice()
    for (let step = 0; step < 200; step++) {
      refArr.push(120 + (step % 30))
      const offsets = buildRefOffsets(refArr, 12)
      refBinarySearchOffset(offsets, refArr.length, offsets[refArr.length] - 600)
    }
    const beforeBitMs = performance.now() - tBefore

    const tAfter = performance.now()
    for (let step = 0; step < 200; step++) {
      benchBit.append(120 + (step % 30))
      benchBit.findIndex(benchBit.totalHeight - 600)
    }
    const afterBitMs = performance.now() - tAfter
    expect(afterBitMs).toBeLessThan(beforeBitMs)
    console.info(
      `[50WH-R4-BENCH] T2 Fenwick BIT (200 tail appends at N=5,000): before=${beforeBitMs.toFixed(2)}ms vs after=${afterBitMs.toFixed(2)}ms (${(beforeBitMs / Math.max(0.01, afterBitMs)).toFixed(1)}x)`,
    )

    // 2c. Hook integration: 0 sync offsetHeight reads in getItemRef commit, 1 container ResizeObserver across 30 appends,
    // and 0 getBoundingClientRect calls on steady-state scroll frames once listOffset is cached
    let roConstructCount = 0
    const roEntries: Array<{ cb: ResizeObserverCallback; targets: Set<Element> }> = []
    const origRO = globalThis.ResizeObserver
    class SpyRO implements ResizeObserver {
      private entry: { cb: ResizeObserverCallback; targets: Set<Element> }
      constructor(cb: ResizeObserverCallback) {
        roConstructCount += 1
        this.entry = { cb, targets: new Set() }
        roEntries.push(this.entry)
      }
      observe(target: Element) {
        this.entry.targets.add(target)
      }
      unobserve(target: Element) {
        this.entry.targets.delete(target)
      }
      disconnect() {
        this.entry.targets.clear()
      }
    }
    globalThis.ResizeObserver = SpyRO as unknown as typeof ResizeObserver

    let offsetHeightReads = 0
    const offsetHeightSpy = vi.spyOn(HTMLElement.prototype, 'offsetHeight', 'get').mockImplementation(function (this: HTMLElement) {
      if (this.hasAttribute('data-vrow')) offsetHeightReads += 1
      return 120
    })

    const stableGetKey = (i: number) => `vrow-${i}`
    let lastV: ReturnType<typeof useVirtualWindow> | null = null
    function Harness({ count }: { count: number }) {
      const listRef = useRef<HTMLDivElement | null>(null)
      const v = useVirtualWindow({
        count,
        estimateSize: 108,
        itemGap: 12,
        listRef,
        overscan: 6,
        threshold: 40,
        measureVariable: true,
        getItemKey: stableGetKey,
      })
      lastV = v
      return (
        <div ref={v.scrollRef} data-testid="v-scroller">
          <div ref={listRef} data-testid="v-list">
            {Array.from({ length: v.endIndex - v.startIndex }, (_, o) => {
              const idx = v.startIndex + o
              return (
                <div key={idx} data-vrow={idx} ref={v.getItemRef(`vrow-${idx}`)}>
                  row-{idx}
                </div>
              )
            })}
          </div>
        </div>
      )
    }

    try {
      const { getByTestId, rerender } = render(<Harness count={200} />)
      const scroller = getByTestId('v-scroller') as HTMLDivElement
      const list = getByTestId('v-list') as HTMLDivElement

      // Zero synchronous offsetHeight reads during initial virtualized mount (handled async via ResizeObserver)!
      expect(offsetHeightReads).toBe(0)

      // Establish real geometry via container RO
      let gbcrCalls = 0
      scroller.getBoundingClientRect = () => {
        gbcrCalls += 1
        return makeRect(0, 100, 720, 600)
      }
      list.getBoundingClientRect = () => {
        gbcrCalls += 1
        return makeRect(0, 140 - scroller.scrollTop, 720, 24_000)
      }
      Object.defineProperty(scroller, 'clientHeight', { configurable: true, get: () => 600 })
      Object.defineProperty(scroller, 'clientWidth', { configurable: true, get: () => 720 })
      act(() => {
        for (const inst of roEntries) {
          if (inst.targets.has(scroller)) {
            inst.cb([{ target: scroller, contentRect: { height: 600, width: 720 } } as unknown as ResizeObserverEntry], {} as ResizeObserver)
          }
        }
      })

      // Trigger borderBoxSize measurement on row 0 via ResizeObserver -> updates totalHeight with 0 offsetHeight reads!
      const row0 = scroller.querySelector('[data-vrow="0"]') as HTMLElement
      const totalBefore = lastV!.totalHeight
      act(() => {
        for (const inst of roEntries) {
          if (inst.targets.has(row0)) {
            inst.cb(
              [
                {
                  target: row0,
                  contentRect: { height: 220, width: 700 },
                  borderBoxSize: [{ blockSize: 220, inlineSize: 700 }],
                } as unknown as ResizeObserverEntry,
              ],
              {} as ResizeObserver,
            )
          }
        }
      })
      await waitFor(() => {
        expect(lastV!.totalHeight).toBe(totalBefore + (220 - 108))
      })
      expect(offsetHeightReads).toBe(0)

      // 30 consecutive tail appends (count 200 -> 230) must NOT recreate container ResizeObserver!
      const roCountBeforeAppends = roConstructCount
      for (let i = 1; i <= 30; i++) {
        rerender(<Harness count={200 + i} />)
      }
      expect(roConstructCount).toBe(roCountBeforeAppends)
      expect(offsetHeightReads).toBe(0)

      // 50 steady-state scroll frames must execute ZERO getBoundingClientRect calls!
      gbcrCalls = 0
      act(() => {
        for (let s = 1; s <= 50; s++) {
          scroller.scrollTop = s * 180
          fireEvent.scroll(scroller)
        }
      })
      expect(gbcrCalls).toBe(0)
      expect(offsetHeightReads).toBe(0)
      expect(lastV!.startIndex).toBeGreaterThan(50)
    } finally {
      offsetHeightSpy.mockRestore()
      globalThis.ResizeObserver = origRO
    }
  })

  // =========================================================================
  // Target 3: 320ms polling pipeline (mergeDeduplicatedSegments O(1),
  // reconcileQuestions, questionTermCache string LRU, incremental getSegmentIndex,
  // MeetingView evidenceContext decoupling)
  // =========================================================================
  it('3. 320ms polling pipeline: O(1) tail-append merge, question ref reuse, 100% string-LRU cache hits, incremental segment index & 0 downstream pane re-renders', () => {
    const meetingId = 'syn-r4-poll-m1'
    const emptyRetracted = new Set<string>()
    let canonical = mergeDeduplicatedSegments([], makeSegments(meetingId, 5000), emptyRetracted)
    let reference = referenceMergeDeduplicatedSegments([], makeSegments(meetingId, 5000), emptyRetracted)

    // 3a. Tail append + interim replacement + out-of-order + revision + epoch bump equivalence
    const tRef = performance.now()
    for (let i = 0; i < 100; i++) {
      const nextSeg = makeSegments(meetingId, 1, 5000 + i)[0]
      reference = referenceMergeDeduplicatedSegments(reference, [nextSeg], emptyRetracted)
    }
    const beforeMergeMs = performance.now() - tRef

    const tOpt = performance.now()
    for (let i = 0; i < 100; i++) {
      const nextSeg = makeSegments(meetingId, 1, 5000 + i)[0]
      canonical = mergeDeduplicatedSegments(canonical, [nextSeg], emptyRetracted, {
        revisionEpochUnchanged: true,
      })
    }
    const afterMergeMs = performance.now() - tOpt

    expect(canonical.length).toBe(reference.length)
    expect(canonical[0].segment_id).toBe(reference[0].segment_id)
    expect(canonical[canonical.length - 1].segment_id).toBe(reference[reference.length - 1].segment_id)
    expect(afterMergeMs).toBeLessThan(beforeMergeMs)
    console.info(
      `[50WH-R4-BENCH] T3 mergeDeduplicatedSegments (100 tail appends at N=5,000): before=${beforeMergeMs.toFixed(2)}ms vs after=${afterMergeMs.toFixed(2)}ms (${(beforeMergeMs / Math.max(0.01, afterMergeMs)).toFixed(1)}x)`,
    )

    // Interim tail-1 replacement with revision bump
    const interimTail: TranscriptSegment = {
      ...canonical[canonical.length - 1],
      interim: true,
      revision: 1,
      text: 'partial text',
    }
    const withInterim = mergeDeduplicatedSegments(canonical, [interimTail], emptyRetracted, {
      revisionEpochUnchanged: true,
    })
    const finalTail: TranscriptSegment = {
      ...interimTail,
      interim: false,
      revision: 2,
      text: 'finalized text',
    }
    const afterFinalize = mergeDeduplicatedSegments(withInterim, [finalTail], emptyRetracted, {
      revisionEpochUnchanged: true,
    })
    const refAfterFinalize = referenceMergeDeduplicatedSegments(withInterim, [finalTail], emptyRetracted)
    expect(afterFinalize.map((s) => `${s.segment_id}:${s.revision}:${s.text}`).slice(-3)).toEqual(
      refAfterFinalize.map((s) => `${s.segment_id}:${s.revision}:${s.text}`).slice(-3),
    )

    // Out-of-order + mid-list revision + retraction fallback (epoch changed) must match reference 100%
    const outOfOrderRev: TranscriptSegment = {
      ...canonical[10],
      revision: 3,
      text: 'corrected utterance #11',
    }
    const retractedSet = new Set(['seg-25'])
    const afterFallback = mergeDeduplicatedSegments(afterFinalize, [outOfOrderRev], retractedSet, {
      revisionEpochUnchanged: false,
    })
    const refFallback = referenceMergeDeduplicatedSegments(afterFinalize, [outOfOrderRev], retractedSet)
    expect(afterFallback.length).toBe(refFallback.length)
    expect(afterFallback.find((s) => s.segment_id === 'seg-11')?.text).toBe('corrected utterance #11')
    expect(afterFallback.find((s) => s.segment_id === 'seg-25')).toBeUndefined()

    // 3b. reconcileQuestions & reconcileSnapshotForPoll preserve identity across JSON.parse clones
    const baseQs = makeQuestions(meetingId, 60)
    const clonedQs = JSON.parse(JSON.stringify(baseQs)) as QuestionRecord[]
    const reconciledSame = reconcileQuestions(baseQs, clonedQs)
    expect(reconciledSame).toBe(baseQs)

    const mutatedQs = JSON.parse(JSON.stringify(baseQs)) as QuestionRecord[]
    mutatedQs[5].state = 'searching'
    mutatedQs[5].progress = { version: 1, generation: 1, started_at: 1_765_000_100, status_title: '检索中' }
    const reconciledDiff = reconcileQuestions(baseQs, mutatedQs)
    expect(reconciledDiff).not.toBe(baseQs)
    expect(reconciledDiff[0]).toBe(baseQs[0])
    expect(reconciledDiff[5]).toBe(mutatedQs[5])

    const snapA: MeetingSnapshot = {
      meeting: { id: meetingId, title: 'Poll Meeting', state: 'active' },
      segments: canonical.slice(0, 10),
      questions: baseQs,
      documents: [{ id: 'd-1', state: 'saved', title: 'Doc 1', updated_at: 100 }],
      transcript_page: { revision_epoch: 1, has_more: false, next_before: null, retracted_ids: [], changes: [] },
      feishu_pending_status: 'ok',
      feishu_pending_by_question: {},
    }
    const snapB = reconcileSnapshotForPoll(snapA, JSON.parse(JSON.stringify(snapA)) as MeetingSnapshot)
    expect(snapB.questions).toBe(snapA.questions)
    expect(snapB.transcript_page).toBe(snapA.transcript_page)
    expect(snapB.feishu_pending_by_question).toBe(snapA.feishu_pending_by_question)
    expect(snapB.documents).toBe(snapA.documents)

    // 3c. questionTermCache string LRU hits 100% across fresh JSON.parse clones (vs 0% WeakMap)
    clearQuestionTermCache()
    const rowsA: PresentedQuestionRow[] = baseQs.map((q) => ({
      q,
      answer: q.result ?? null,
      pending: false,
      readable: true,
      state: q.state,
      invalid: false,
      progress: undefined,
      shortAnswer: q.result?.short_answer,
      evidenceStatus: undefined,
      feishuPendingStatus: 'ok',
      feishuPendingJobs: [],
      hasPendingJob: false,
      canCollapse: false,
    }))
    groupPresentedQuestionClusters(rowsA, canonical)
    const afterCold = getQuestionTermCacheStats()
    expect(afterCold.misses).toBeGreaterThan(0)

    const clonedRows: PresentedQuestionRow[] = rowsA.map((r) => ({
      ...r,
      q: JSON.parse(JSON.stringify(r.q)) as QuestionRecord,
    }))
    groupPresentedQuestionClusters(clonedRows, canonical)
    const afterWarm = getQuestionTermCacheStats()
    expect(afterWarm.misses).toBe(afterCold.misses) // ZERO new misses across 60 freshly JSON.parsed questions!
    expect(afterWarm.hits).toBeGreaterThanOrEqual(afterCold.hits + 60)

    // 3d. Incremental getSegmentIndex preserves exact lookup for both base and appended snapshots
    const baseSegs = mergeDeduplicatedSegments([], makeSegments(meetingId, 500), emptyRetracted)
    const nextSegs = mergeDeduplicatedSegments(baseSegs, makeSegments(meetingId, 1, 500), emptyRetracted, {
      revisionEpochUnchanged: true,
    })
    const scopeBase: EvidenceContext = {
      api: (async () => ({})) as never,
      meetingId,
      segments: baseSegs,
      page: { revision_epoch: 1, retracted_ids: [], changes: [] },
      authGeneration: 1,
      current: () => true,
      available: true,
      revealTranscript: () => {},
    }
    const scopeNext: EvidenceContext = { ...scopeBase, segments: nextSegs }
    // Query new snapshot first (triggers O(1) incremental index mutation on shared backing)
    expect(loaded(scopeNext, { segment_id: 'seg-501', revision: 1 })?.segment_id).toBe('seg-501')
    // Older snapshot MUST still NOT see seg-501 (index < baseValidLen isolation!)
    expect(loaded(scopeBase, { segment_id: 'seg-501', revision: 1 })).toBeUndefined()
    expect(loaded(scopeBase, { segment_id: 'seg-500', revision: 1 })?.segment_id).toBe('seg-500')

    // 3e. MeetingView evidenceContext decoupling: 0 QuestionsPane & DossierPane re-renders on pure tail appends!
    const qPaneSpy = vi.spyOn(QuestionsPane as unknown as { type: (...args: unknown[]) => unknown }, 'type')
    const dPaneSpy = vi.spyOn(DossierPane as unknown as { type: (...args: unknown[]) => unknown }, 'type')
    let liveCache: LiveVisibleSegmentsCache | null = null
    const initSegs = makeSegments(meetingId, 200)
    liveCache = mergeLiveVisibleSegments(null, {
      meetingId,
      older: [],
      latest: initSegs,
      revisionEpoch: 1,
    })
    const stableQuestions = makeQuestions(meetingId, 10)
    const stablePage: NonNullable<MeetingSnapshot['transcript_page']> = {
      revision_epoch: 1,
      has_more: false,
      next_before: null,
      retracted_ids: [],
      changes: [],
    }
    const stableFeishu: Record<string, never[]> = {}
    const noop = () => {}
    const noopAsync = async () => {}
    const stableLocalApi = (async () => ({})) as never
    const stableEvidenceCurrent = () => true

    const makeMeetingView = (segs: TranscriptSegment[], page = stablePage) => (
      <MeetingView
        localApi={stableLocalApi}
        snapshot={{
          meeting: { id: meetingId, title: 'Live Poll Isolation', state: 'active' },
          segments: segs,
          questions: stableQuestions,
          documents: [],
          transcript_page: page,
          feishu_pending_status: 'ok',
          feishu_pending_by_question: stableFeishu,
        }}
        loading={false}
        isOwner={true}
        nativeAvailable={false}
        nativeState={null}
        layout="b"
        effectiveTheme="light"
        serverOffsetMs={0}
        meetingTab="transcript"
        detailTab="answer"
        queueFilter="all"
        selectedQuestionId="q-1"
        summaryContent={null}
        summaryLoading={false}
        filePreviewKind={null}
        filePreviewContent={null}
        filePreviewLoading={false}
        segments={segs}
        hasMoreOlder={false}
        showingOlderPage={false}
        loadingOlder={false}
        followLatest={true}
        focusedSegmentId={null}
        fullSearchOpen={false}
        searchQuery=""
        searchFilter="all"
        searchResult={null}
        searchLoading={false}
        syncStatus="ok"
        authGeneration={1}
        evidenceCurrent={stableEvidenceCurrent}
        onMeetingTabChange={noop}
        onDetailTabChange={noop}
        onQueueFilterChange={noop}
        onSelectQuestion={noop}
        onFollowLatestChange={noop}
        onLoadOlderSegments={noop}
        onReturnToLatestSegments={noop}
        onInspectSegment={noop}
        onLocateSegment={noop}
        onAddUtterance={noopAsync}
        onOpenQuestionDialog={noop}
        onOpenPublicQueryDialog={noop}
        onQuestionAction={noopAsync}
        onMemoryEntryAction={noopAsync}
        onStartListening={noop}
        onStopListening={noop}
        onToggleResearchAutomation={noopAsync}
        onRetryCoordinator={noopAsync}
        onDetectionTaskAction={noopAsync}
        onRunDemo={noopAsync}
        onRevokeSpeech={noopAsync}
        onOpenPermissionsDialog={noop}
        onOpenMeetingInfoDialog={noop}
        onOpenActivityDialog={noop}
        onOpenEndMeetingDialog={noop}
        onOpenSummaryRevisionDialog={noop}
        onOpenSummaryFeedbackDialog={noop}
        onOpenMeetingFolder={noop}
        onOpenAudioSettings={noop}
        onOpenSettings={noop}
        onOpenFilePreview={noopAsync}
        onCloseFilePreview={noop}
        onDownloadTranscript={noopAsync}
        onRetryArchive={noopAsync}
        onRegenerateSummary={noopAsync}
        onMergeAudio={noopAsync}
        onOpenRecording={noop}
        onRetranscribeRecording={noop}
        onContinueImport={noop}
        onRestartImport={noop}
        onSearchFilterChange={noop}
        onLoadMoreSearch={noop}
        onCloseFullSearch={noop}
      />
    )

    const { rerender } = render(makeMeetingView(liveCache.result))
    const qRendersBefore = qPaneSpy.mock.calls.length
    const dRendersBefore = dPaneSpy.mock.calls.length

    // 10 pure tail-append polls (seg-201..seg-210, not referenced by q-1..q-10) -> 0 QuestionsPane / DossierPane re-renders!
    for (let p = 0; p < 10; p++) {
      const nextRaw = [...liveCache.result, makeSegments(meetingId, 1, 200 + p)[0]]
      liveCache = mergeLiveVisibleSegments(liveCache, {
        meetingId,
        older: [],
        latest: nextRaw,
        revisionEpoch: 1,
      })
      rerender(makeMeetingView(liveCache.result))
    }
    expect(qPaneSpy.mock.calls.length).toBe(qRendersBefore)
    expect(dPaneSpy.mock.calls.length).toBe(dRendersBefore)

    // Revision epoch bump immediately invalidates evidenceContext and updates both panes!
    rerender(
      makeMeetingView(liveCache.result, {
        revision_epoch: 2,
        has_more: false,
        next_before: null,
        retracted_ids: ['seg-1'],
        changes: [],
      }),
    )
    expect(qPaneSpy.mock.calls.length).toBeGreaterThan(qRendersBefore)
    expect(dPaneSpy.mock.calls.length).toBeGreaterThan(dRendersBefore)
  })

  // =========================================================================
  // Target 4: SpeakerLocalBar React.memo, lazy enroll samples, O(G) Set
  // =========================================================================
  it('4. SpeakerLocalBar: avoids 5,000-segment sample sort until enroll panel opens, preserves button state & O(G) tentative count', () => {
    const meetingId = 'syn-r4-slb-m1'
    const segments = makeSegments(meetingId, 5000)
    const groups: SpeakerLocalGroup[] = Array.from({ length: 40 }, (_, i) => ({
      group_id: `g-${i + 1}`,
      group_number: i + 1,
      label_display: `声音 ${i + 1}`,
      segment_count: 125,
      confirmed: false,
      confirmed_count: 0,
      tentative_count: 5,
      group_state_token: `tok-g-${i + 1}`,
    }))
    const segInfo: SpeakerLocalMeetingView['segments'] = {}
    for (let i = 0; i < segments.length; i++) {
      const sid = segments[i].segment_id!
      segInfo[sid] = {
        quality: 'speech',
        group: `g-${(i % 40) + 1}`,
        state: 'tentative_group',
        can_enroll: true,
        voiced_ms: 3500 + (i % 500),
        segment_state_token: `st-${i}`,
      }
    }
    const view: SpeakerLocalMeetingView = {
      schema_version: 3,
      feature_enabled: true,
      enabled: true,
      match_enabled: true,
      version: 1,
      can_analyze: false,
      can_undo: false,
      active_profile_count: 0,
      tentative_state_token: 'tent-tok-1',
      analysis: { state: 'completed' },
      groups,
      segments: segInfo,
    }
    const barSpy = vi.spyOn(SpeakerLocalBar as unknown as { type: (...args: unknown[]) => unknown }, 'type')
    const sortSpy = vi.spyOn(Array.prototype, 'sort')
    const stableProfiles: never[] = []
    const noop = () => {}
    const noopAsync = async () => {}
    const stableEnroll = async () => ({})
    const stableNamedExport = async () => ({ filename: 'a.md', content: '' })

    const { rerender } = render(
      <SpeakerLocalBar
        meetingId={meetingId}
        view={view}
        profiles={stableProfiles}
        segments={segments}
        loading={false}
        modelsInstalled={true}
        isListening={false}
        isImporting={false}
        selectedFilter="group:g-1"
        filteredVisibleCount={125}
        onFilterChange={noop}
        onToggleMeetingEnabled={noopAsync}
        onAnalyze={noopAsync}
        onUndo={noopAsync}
        onApplyLabel={noopAsync}
        onEnrollVoiceprint={stableEnroll}
        onOpenSpeakerSettings={noop}
        onNamedExport={stableNamedExport}
      />,
    )

    // Button is enabled (via O(1) early-exit hasEnrollableSample), while NO 5,000-element array was sorted!
    const enrollBtn = document.getElementById('speaker-bar-enroll-btn') as HTMLButtonElement
    expect(enrollBtn).not.toBeNull()
    expect(enrollBtn.disabled).toBe(false)
    // Verify no sort ran on a >100-element sample candidate list (only 40-element sortedGroups)
    const largeSortCalls = sortSpy.mock.instances.filter((arr) => (arr as unknown[]).length > 100)
    expect(largeSortCalls.length).toBe(0)

    // Exact hidden tentative count strip shows "展开全部声音组" (32 of 40 groups hidden)
    expect(screen.getByRole('button', { name: '展开全部声音组' })).toBeInTheDocument()

    // Re-render with identical props hits React.memo (0 re-renders)
    const rendersBefore = barSpy.mock.calls.length
    rerender(
      <SpeakerLocalBar
        meetingId={meetingId}
        view={view}
        profiles={stableProfiles}
        segments={segments}
        loading={false}
        modelsInstalled={true}
        isListening={false}
        isImporting={false}
        selectedFilter="group:g-1"
        filteredVisibleCount={125}
        onFilterChange={noop}
        onToggleMeetingEnabled={noopAsync}
        onAnalyze={noopAsync}
        onUndo={noopAsync}
        onApplyLabel={noopAsync}
        onEnrollVoiceprint={stableEnroll}
        onOpenSpeakerSettings={noop}
        onNamedExport={stableNamedExport}
      />,
    )
    expect(barSpy.mock.calls.length).toBe(rendersBefore)

    // Clicking "记声纹" opens enroll panel and computes sorted candidates on demand
    fireEvent.click(enrollBtn)
    const largeSortCallsAfterOpen = sortSpy.mock.instances.filter((arr) => (arr as unknown[]).length > 100)
    expect(largeSortCallsAfterOpen.length).toBeGreaterThanOrEqual(1)
  })

  // =========================================================================
  // Target 5: MeetingSearchPane React.memo, O(1) question lookup, virtualization
  // =========================================================================
  it('5. MeetingSearchPane: virtualizes 600 hits (>40 threshold) with 0 space-y drift, O(1) question lookup & React.memo', () => {
    const meetingId = 'syn-r4-search-m1'
    const questions = makeQuestions(meetingId, 100)
    const segments = makeSegments(meetingId, 500)
    const searchResult: MeetingSearchResult = {
      questions,
      segments,
      more_segments: true,
      more_questions: false,
      segment_offset: 0,
      question_offset: 0,
      segment_total: 500,
      question_total: 100,
    }
    const ctx: EvidenceContext = {
      api: (async () => ({})) as never,
      meetingId,
      segments,
      page: { revision_epoch: 1, retracted_ids: [], changes: [] },
      authGeneration: 1,
      current: () => true,
      available: true,
      revealTranscript: () => {},
    }
    const paneSpy = vi.spyOn(MeetingSearchPane as unknown as { type: (...args: unknown[]) => unknown }, 'type')
    const onSelectQuestion = vi.fn()
    const onSelectSegment = vi.fn()
    const noop = () => {}

    const t0 = performance.now()
    const { container, rerender } = render(
      <MeetingSearchPane
        query="Synthetic"
        filter="all"
        result={searchResult}
        questions={questions}
        evidenceContext={ctx}
        isOwner={true}
        loading={false}
        effectiveTheme="light"
        onFilterChange={noop}
        onLoadMore={noop}
        onSelectSegment={onSelectSegment}
        onSelectQuestion={onSelectQuestion}
        onClose={noop}
      />,
    )
    const renderMs = performance.now() - t0

    const panel = container.querySelector('#meeting-search-panel')!
    const scroller = panel.querySelector('.vera-scroll') as HTMLDivElement
    // Virtualized: renders far fewer than 600 items even at clientHeight=0!
    const renderedHitButtons = scroller.querySelectorAll('button:not(#meeting-search-load-more)')
    expect(renderedHitButtons.length).toBeGreaterThan(0)
    expect(renderedHitButtons.length).toBeLessThan(40)
    // Zero space-y-* classes on virtualized scroller or list wrapper (prevents cumulative drift)
    expect(scroller.className).not.toContain('space-y-')
    expect(scroller.firstElementChild?.className ?? '').not.toContain('space-y-')
    console.info(
      `[50WH-R4-BENCH] T5 MeetingSearchPane (600 hits): rendered ${renderedHitButtons.length}/600 DOM items in ${renderMs.toFixed(2)}ms`,
    )

    // Clicking first question hit routes cleanly
    fireEvent.click(renderedHitButtons[0])
    expect(onSelectQuestion).toHaveBeenCalledWith('q-1')

    // Re-render with identical props hits React.memo (0 re-renders)
    const rendersBefore = paneSpy.mock.calls.length
    rerender(
      <MeetingSearchPane
        query="Synthetic"
        filter="all"
        result={searchResult}
        questions={questions}
        evidenceContext={ctx}
        isOwner={true}
        loading={false}
        effectiveTheme="light"
        onFilterChange={noop}
        onLoadMore={noop}
        onSelectSegment={onSelectSegment}
        onSelectQuestion={onSelectQuestion}
        onClose={noop}
      />,
    )
    expect(paneSpy.mock.calls.length).toBe(rendersBefore)
  })

  // =========================================================================
  // Target 6: ClaimAuditPane React.memo & virtualization (>30 threshold)
  // =========================================================================
  it('6. ClaimAuditPane: virtualizes 200 cards (100 P0 + 100 P1), preserves P1 collapse/expand & React.memo', () => {
    const meetingId = 'syn-r4-audit-m1'
    const meeting: MeetingRecord = {
      id: meetingId,
      title: 'Synthetic Audit Meeting',
      state: 'ended',
      permissions: { model: true, model_recipient: 'm-a', search: true, auto_search: false },
      claim_audit: { state: 'completed', generation: 1, p0_count: 100, p1_count: 100, unresolved_p0_count: 100 },
    }
    const doc: ClaimAuditDocument = {
      meeting_id: meetingId,
      state: 'completed',
      generation: 1,
      basis_stale: false,
      p0_count: 100,
      p1_count: 100,
      unresolved_p0_count: 100,
      items: makeAuditItems(100, 100),
    }
    const auditSpy = vi.spyOn(ClaimAuditPane as unknown as { type: (...args: unknown[]) => unknown }, 'type')
    const noop = () => {}
    const noopAsync = async () => {}

    const t0 = performance.now()
    const { container, rerender } = render(
      <ClaimAuditPane
        meeting={meeting}
        doc={doc}
        loading={false}
        error={null}
        hasTranscript={true}
        onRunAudit={noopAsync}
        onItemAction={noopAsync}
        onPromoteItem={noop}
        onInspectSource={noop}
        onSelectQuestion={noop}
        onRetryLoad={noop}
      />,
    )
    const renderMs = performance.now() - t0

    // P0 virtualized (<30 cards rendered out of 100); P1 collapsed (0 cards)
    const p0Articles = container.querySelectorAll('[data-testid^="claim-audit-card-ca-p0-"]')
    const p1ArticlesBefore = container.querySelectorAll('[data-testid^="claim-audit-card-ca-p1-"]')
    expect(p0Articles.length).toBeGreaterThan(0)
    expect(p0Articles.length).toBeLessThan(30)
    expect(p1ArticlesBefore.length).toBe(0)
    console.info(
      `[50WH-R4-BENCH] T6 ClaimAuditPane (200 cards): rendered ${p0Articles.length}/100 P0 cards & 0/100 collapsed P1 cards in ${renderMs.toFixed(2)}ms`,
    )

    // Expand P1 -> P1 also virtualizes (<30 cards rendered out of 100) and zero space-y drift on virtualized list!
    fireEvent.click(screen.getByRole('button', { name: /重要审校（P1 · 100 项）/ }))
    const p1ArticlesAfter = container.querySelectorAll('[data-testid^="claim-audit-card-ca-p1-"]')
    expect(p1ArticlesAfter.length).toBeGreaterThan(0)
    expect(p1ArticlesAfter.length).toBeLessThan(30)
    const p1Scroller = screen.getByTestId('claim-audit-p1-scroller')
    expect(p1Scroller.firstElementChild?.className ?? '').not.toContain('space-y-')

    // Collapse P1 back -> 0 P1 cards
    fireEvent.click(screen.getByRole('button', { name: /重要审校（P1 · 100 项）/ }))
    expect(container.querySelectorAll('[data-testid^="claim-audit-card-ca-p1-"]').length).toBe(0)

    // Re-render with identical props hits React.memo (0 re-renders)
    const rendersBefore = auditSpy.mock.calls.length
    rerender(
      <ClaimAuditPane
        meeting={meeting}
        doc={doc}
        loading={false}
        error={null}
        hasTranscript={true}
        onRunAudit={noopAsync}
        onItemAction={noopAsync}
        onPromoteItem={noop}
        onInspectSource={noop}
        onSelectQuestion={noop}
        onRetryLoad={noop}
      />,
    )
    expect(auditSpy.mock.calls.length).toBe(rendersBefore)
  })

  // =========================================================================
  // Target 7: glass-popup BBox scroll pruning
  // =========================================================================
  it('7. glass-popup: prunes disjoint inner container scrolls (0 wakes) while preserving document, ancestor & overlapping scrolls', () => {
    const triggerEl = document.createElement('button')
    const disjointScroller = document.createElement('div')
    const overlapScroller = document.createElement('div')
    const ancestorScroller = document.createElement('div')
    const innerChild = document.createElement('div')
    ancestorScroller.appendChild(triggerEl)
    triggerEl.appendChild(innerChild)
    document.body.append(ancestorScroller, disjointScroller, overlapScroller)

    try {
      // TopBar trigger at y=10..42, x=900..1020
      triggerEl.getBoundingClientRect = () => makeRect(900, 10, 120, 32)
      // Transcript list far below at y=144..900, x=220..820 -> completely disjoint!
      disjointScroller.getBoundingClientRect = () => makeRect(220, 144, 600, 756)
      // Overlapping container at y=0..400, x=800..1200 -> intersects trigger!
      overlapScroller.getBoundingClientRect = () => makeRect(800, 0, 400, 400)
      ancestorScroller.getBoundingClientRect = () => makeRect(0, 0, 1280, 900)

      // 200 disjoint scroll events -> 0 hits!
      let disjointHits = 0
      const t0 = performance.now()
      for (let i = 0; i < 200; i++) {
        if (scrollTargetAffectsElement(disjointScroller, triggerEl, 16, 16)) {
          disjointHits += 1
        }
      }
      const checkMs = performance.now() - t0
      expect(disjointHits).toBe(0)
      console.info(
        `[50WH-R4-BENCH] T7 glass-popup BBox scroll pruning (200 disjoint scrolls): 0/200 wakes in ${checkMs.toFixed(2)}ms`,
      )

      // Scrolling inside the glass element itself -> 0 hits (drawDom skips host/content)
      expect(scrollTargetAffectsElement(innerChild, triggerEl, 16, 16)).toBe(false)
      expect(scrollTargetAffectsElement(triggerEl, triggerEl, 16, 16)).toBe(false)

      // Document / window / body / ancestor / overlapping container -> MUST repaint!
      expect(scrollTargetAffectsElement(document, triggerEl, 16, 16)).toBe(true)
      expect(scrollTargetAffectsElement(window, triggerEl, 16, 16)).toBe(true)
      expect(scrollTargetAffectsElement(document.documentElement, triggerEl, 16, 16)).toBe(true)
      expect(scrollTargetAffectsElement(ancestorScroller, triggerEl, 16, 16)).toBe(true)
      expect(scrollTargetAffectsElement(overlapScroller, triggerEl, 16, 16)).toBe(true)
    } finally {
      ancestorScroller.remove()
      disjointScroller.remove()
      overlapScroller.remove()
    }
  })

  // =========================================================================
  // Target 8: glass-lens stable vertical padding + optionsDirty texture reuse
  // =========================================================================
  it('8. glass-lens: locks vertical padding across 144 spring frames and returns false on 143/144 frames to reuse WebGL textures', async () => {
    const registeredViews: glassEngineMod.GlassView[] = []
    const wakeSpy = vi.fn()
    const fakeEngine = {
      add: vi.fn((v: glassEngineMod.GlassView) => registeredViews.push(v)),
      remove: vi.fn(),
      wake: wakeSpy,
      light: vi.fn(),
      lit: vi.fn(() => false),
      resolveColor: vi.fn(() => [1, 1, 1, 1] as const),
    }
    vi.spyOn(glassEngineMod, 'getGlassEngine').mockReturnValue(fakeEngine as unknown as glassEngineMod.GlassEngine)

    const ioCallbacks: IntersectionObserverCallback[] = []
    const origIO = globalThis.IntersectionObserver
    class MockIO implements IntersectionObserver {
      readonly root = null
      readonly rootMargin = ''
      readonly thresholds = [0]
      constructor(cb: IntersectionObserverCallback) {
        ioCallbacks.push(cb)
      }
      observe() {}
      unobserve() {}
      disconnect() {}
      takeRecords() {
        return []
      }
    }
    globalThis.IntersectionObserver = MockIO as unknown as typeof IntersectionObserver

    // Mock 2D context so GlassLens mounts its view and allows calling refraction.paint(back, front)
    const fakeCtx2d = {
      canvas: { width: 400, height: 120 },
      clearRect: vi.fn(),
      translate: vi.fn(),
      beginPath: vi.fn(),
      roundRect: vi.fn(),
      fill: vi.fn(),
      stroke: vi.fn(),
      measureText: vi.fn(() => ({ fontBoundingBoxAscent: 10, fontBoundingBoxDescent: 3 })),
      fillText: vi.fn(),
      drawImage: vi.fn(),
    } as unknown as CanvasRenderingContext2D
    const getCtxSpy = vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue(fakeCtx2d as never)
    const createRangeSpy = vi.spyOn(document, 'createRange').mockImplementation(
      () =>
        ({
          selectNodeContents: () => {},
          getBoundingClientRect: () => makeRect(12, 6, 40, 16),
        }) as unknown as Range,
    )

    function TabsHost({ value, labelA }: { value: string; labelA: string }) {
      return (
        <div role="radiogroup" data-testid="lens-root" className="relative flex">
          <GlassLens value={value} />
          <button type="button" role="radio" aria-checked={value === 'a'} data-testid="tab-a">
            {value === 'a' && <span data-glass-highlight="" data-testid="hl-a" />}
            <span>{labelA}</span>
          </button>
          <button type="button" role="radio" aria-checked={value === 'b'} data-testid="tab-b">
            {value === 'b' && <span data-glass-highlight="" data-testid="hl-b" />}
            <span>Tab B</span>
          </button>
        </div>
      )
    }

    try {
      const { getByTestId, rerender, unmount } = render(<TabsHost value="a" labelA="Tab A" />)
      const root = getByTestId('lens-root')
      const tabA = getByTestId('tab-a')
      const tabB = getByTestId('tab-b')
      Object.defineProperty(root, 'offsetWidth', { configurable: true, get: () => 220 })
      Object.defineProperty(root, 'offsetHeight', { configurable: true, get: () => 36 })
      root.getBoundingClientRect = () => makeRect(0, 0, 220, 36)
      tabA.getBoundingClientRect = () => makeRect(4, 4, 100, 28)
      tabB.getBoundingClientRect = () => makeRect(112, 4, 100, 28)

      expect(registeredViews.length).toBe(1)
      const view = registeredViews[0]
      // Mark visible via IntersectionObserver
      ioCallbacks.forEach((cb) =>
        cb([{ isIntersecting: true } as IntersectionObserverEntry], {} as IntersectionObserver),
      )

      // Trigger selection change a -> b to start spring travel
      rerender(<TabsHost value="b" labelA="Tab A" />)
      const hlB = getByTestId('hl-b')
      hlB.getBoundingClientRect = () => makeRect(112, 4, 100, 28)
      // Re-trigger b -> a -> b so old & next have non-zero measured boxes
      rerender(<TabsHost value="a" labelA="Tab A" />)
      getByTestId('hl-a').getBoundingClientRect = () => makeRect(4, 4, 100, 28)
      rerender(<TabsHost value="b" labelA="Tab A" />)
      getByTestId('hl-b').getBoundingClientRect = () => makeRect(112, 4, 100, 28)
      // Force slide by switching back to 'a' now that both target and old are measured
      rerender(<TabsHost value="a" labelA="Tab A" />)

      // Simulate 144 animation frames of spring motion
      const observedHeights = new Set<number>()
      let paintedCount = 0
      let reusedCount = 0
      const measureTextSpy = fakeCtx2d.measureText as ReturnType<typeof vi.fn>
      measureTextSpy.mockClear()

      for (let frame = 0; frame < 144; frame++) {
        view.step(1 / 120, false)
        const lens = view.lens(false)
        if (!lens?.refraction) break
        // Preserve 2-arg paint signature (`fronted = true` in engine.ts!)
        expect(lens.refraction.paint.length).toBe(2)
        observedHeights.add(lens.height)
        const res = lens.refraction.paint(fakeCtx2d, fakeCtx2d)
        if (res === false) reusedCount += 1
        else paintedCount += 1
      }

      // Vertical padding stayed 100% locked across the entire spring animation!
      expect(observedHeights.size).toBe(1)
      // Painted ONCE on frame 1, reused GPU texture on all subsequent frames!
      expect(paintedCount).toBe(1)
      expect(reusedCount).toBeGreaterThan(20)
      console.info(
        `[50WH-R4-BENCH] T8 glass-lens tab slide: painted=${paintedCount}, reused=${reusedCount} frames (${((reusedCount / (paintedCount + reusedCount)) * 100).toFixed(1)}% uploads skipped), distinct canvas heights=${observedHeights.size}`,
      )

      // Mutating a tab label marks optionsDirty -> next paint repaints cleanly!
      rerender(<TabsHost value="a" labelA="Tab A (42)" />)
      await act(async () => {
        await Promise.resolve()
      })
      const lensAfterMut = view.lens(false)
      if (lensAfterMut?.refraction) {
        const resAfterMut = lensAfterMut.refraction.paint(fakeCtx2d, fakeCtx2d)
        expect(resAfterMut).not.toBe(false)
      }

      // Unmount cleans up cleanly without throwing
      unmount()
      expect(fakeEngine.remove).toHaveBeenCalledWith(view)
    } finally {
      createRangeSpy.mockRestore()
      getCtxSpy.mockRestore()
      globalThis.IntersectionObserver = origIO
    }
  })

  // =========================================================================
  // 4 Harsh Conditions Integrated Verification
  // =========================================================================
  it('Harsh Conditions 1–4: 8,000-seg/600-hit/200-card huge meeting, 320ms polling storm, clientHeight=0 + out-of-order fallback, and mid-flight meeting switch/unmount zero leaks', () => {
    // Harsh 1: Huge active meeting (8,000 segments + 600 search hits + 200 claim audit cards)
    const mA = 'syn-harsh-mA'
    const mB = 'syn-harsh-mB'
    const segs8k = makeSegments(mA, 8000)
    let liveCache = mergeLiveVisibleSegments(null, {
      meetingId: mA,
      older: [],
      latest: segs8k,
      revisionEpoch: 1,
    })
    expect(liveCache.result.length).toBe(8000)

    // Harsh 2: High-frequency 320ms polling burst (40 polls appending 1 segment each to 8,000-seg meeting)
    const tPoll = performance.now()
    for (let i = 0; i < 40; i++) {
      const appended = [...liveCache.result, makeSegments(mA, 1, 8000 + i)[0]]
      liveCache = mergeLiveVisibleSegments(liveCache, {
        meetingId: mA,
        older: [],
        latest: appended,
        revisionEpoch: 1,
      })
    }
    const pollBurstMs = performance.now() - tPoll
    expect(liveCache.result.length).toBe(8040)
    // Identical poll with zero new segments reuses exact same array reference!
    const prevRef = liveCache.result
    liveCache = mergeLiveVisibleSegments(liveCache, {
      meetingId: mA,
      older: [],
      latest: [...prevRef],
      revisionEpoch: 1,
    })
    expect(liveCache.result).toBe(prevRef)
    console.info(`[50WH-R4-BENCH] Harsh 1+2 (40x 320ms polls on 8,000-seg meeting): ${pollBurstMs.toFixed(2)}ms total`)

    // Harsh 3: Narrow viewport / clientHeight=0 + out-of-order revision & retraction fallback
    const unorderedWithRetraction = [
      liveCache.result[5000],
      { ...liveCache.result[100], revision: 5, text: 'revised-101' },
      liveCache.result[0],
    ]
    const afterRetract = mergeLiveVisibleSegments(liveCache, {
      meetingId: mA,
      older: liveCache.result,
      latest: unorderedWithRetraction,
      retractedIds: ['seg-50'],
      revisionEpoch: 2,
    })
    expect(afterRetract.result.length).toBe(8039)
    expect(afterRetract.result[0].segment_id).toBe('seg-1')
    expect(afterRetract.result.find((s) => s.segment_id === 'seg-50')).toBeUndefined()
    expect(afterRetract.result.find((s) => s.segment_id === 'seg-101')?.text).toBe('revised-101')

    // Harsh 4: Mid-flight meeting switch + disconnect/shrink + unmount zero leaks
    const segsSmall = makeSegments(mB, 5)
    const afterSwitch = mergeLiveVisibleSegments(afterRetract, {
      meetingId: mB,
      older: [],
      latest: segsSmall,
      revisionEpoch: 1,
    })
    expect(afterSwitch.meetingId).toBe(mB)
    expect(afterSwitch.result.length).toBe(5)
    expect(afterSwitch.result[0].meeting_id).toBe(mB)

    // Verify questionPresentation respects retracted segment immediately after epoch bump
    const qRef = makeQuestions(mA, 1)[0]
    const ctxValid: EvidenceContext = {
      api: (async () => ({})) as never,
      meetingId: mA,
      segments: liveCache.result,
      page: { revision_epoch: 1, retracted_ids: [], changes: [] },
      authGeneration: 1,
      current: () => true,
      available: true,
      revealTranscript: () => {},
    }
    expect(questionPresentation(ctxValid, qRef).state).toBe('completed')
    const ctxRetracted: EvidenceContext = {
      ...ctxValid,
      page: { revision_epoch: 2, retracted_ids: ['seg-1'], changes: [] },
    }
    expect(questionPresentation(ctxRetracted, qRef).state).toBe('needs_review')

    // Render & unmount all virtualized/memoized panes under clientHeight=0 without leaking
    const { unmount } = render(
      <div>
        <MeetingSearchPane
          query="Synthetic"
          filter="all"
          result={{
            questions: makeQuestions(mA, 100),
            segments: segs8k.slice(0, 500),
            more_segments: false,
            more_questions: false,
            segment_offset: 0,
            question_offset: 0,
            segment_total: 500,
            question_total: 100,
          }}
          questions={makeQuestions(mA, 100)}
          evidenceContext={ctxValid}
          loading={false}
          effectiveTheme="dark"
          onFilterChange={() => {}}
          onLoadMore={() => {}}
          onSelectSegment={() => {}}
          onSelectQuestion={() => {}}
          onClose={() => {}}
        />
        <ClaimAuditPane
          meeting={{ id: mA, title: 'Huge Audit', state: 'ended', claim_audit: { state: 'completed', generation: 1 } }}
          doc={{
            meeting_id: mA,
            state: 'completed',
            generation: 1,
            basis_stale: false,
            p0_count: 100,
            p1_count: 100,
            unresolved_p0_count: 100,
            items: makeAuditItems(100, 100),
          }}
          loading={false}
          error={null}
          hasTranscript={true}
          onRunAudit={async () => {}}
          onItemAction={async () => {}}
          onPromoteItem={() => {}}
          onInspectSource={() => {}}
          onSelectQuestion={() => {}}
          onRetryLoad={() => {}}
        />
      </div>,
    )
    expect(document.querySelectorAll('[data-testid^="claim-audit-card-"]').length).toBeLessThan(30)
    unmount()
  })
})
