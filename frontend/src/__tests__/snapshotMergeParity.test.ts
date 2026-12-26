import { describe, expect, it } from 'vitest'
import {
  getSegmentTailTransition,
  mergeDeduplicatedSegments,
  mergeLiveVisibleSegments,
  pendingRefinements,
} from '../lib/snapshotMerge'
import type { TranscriptSegment } from '../lib/types'

function line(event_seq: number, patch: Partial<TranscriptSegment> = {}): TranscriptSegment {
  return {
    segment_id: 's' + event_seq,
    type: 'transcript.final',
    source: 'system',
    event_seq,
    revision: 1,
    text: '合成原话 ' + event_seq,
    ...patch,
  }
}

const page = { meetingId: 'synthetic', revisionEpoch: 0 }

describe('live transcript window parity', () => {
  it('tracks exactly the pending history rows across tail replacements, appends, edits and retractions', () => {
    const first = line(1, { code: 'pending_refinement' })
    const last = line(2, { asr_state: 'pending_refinement' })
    const original = mergeDeduplicatedSegments([], [first, last])
    const settled = line(2, { asr_state: 'fallback_unrefined' })
    const appended = line(3, { code: 'pending_refinement' })
    const next = mergeDeduplicatedSegments(original, [settled, appended], undefined, { revisionEpochUnchanged: true })
    expect(getSegmentTailTransition(original, next)?.stablePrefix).toBe(1)
    expect(pendingRefinements(original)).toEqual([first, last])
    expect(pendingRefinements(next)).toEqual([first, appended])
    const revised = line(5, { segment_id: 's1', revision: 2, transcript_order: 1, text: '用户更正' })
    const edited = mergeDeduplicatedSegments(next, [revised], new Set(['s3']))
    expect(pendingRefinements(edited)).toEqual([])
    expect(pendingRefinements(next)).toEqual([first, appended])
  })

  it('shows a backfilled gap even when the first history row and the latest window are unchanged', () => {
    const older = mergeDeduplicatedSegments([], [line(1), line(2)])
    const latest = [line(5), line(6)]
    const before = mergeLiveVisibleSegments(null, { ...page, older, latest })
    const filled = mergeDeduplicatedSegments(older, [line(3), line(4)])
    const after = mergeLiveVisibleSegments(before, { ...page, older: filled, latest })
    expect(after.result).toEqual([1, 2, 3, 4, 5, 6].map(i => line(i)))
    expect(getSegmentTailTransition(before.result, after.result)).toBeNull()
  })

  it('keeps a non-tail interim revision and a concurrent append at the same epoch', () => {
    const provisional = line(2, { type: 'transcript.interim' })
    const before = mergeLiveVisibleSegments(null, {
      ...page, older: [], latest: [line(1), provisional, line(3)],
    })
    const updated = { ...provisional, revision: 2, text: '合成原话更新中' }
    const latest = [line(1), updated, line(3), line(4)]
    const after = mergeLiveVisibleSegments(before, { ...page, older: [], latest })
    expect(after.result).toEqual(latest)
    expect(getSegmentTailTransition(before.result, after.result)).toBeNull()
  })

  it('preserves a same-revision ASR fallback in both visible and archived tails', () => {
    const pending = line(2, { revision: 2, asr_state: 'pending_refinement', code: 'pending_refinement' })
    const before = mergeLiveVisibleSegments(null, {
      ...page, older: [], latest: [line(1), pending],
    })
    const fallback = { ...pending, asr_state: 'fallback_unrefined', code: 'fallback_unrefined' }
    const after = mergeLiveVisibleSegments(before, { ...page, older: [], latest: [line(1), fallback] })
    expect(after.result[1]).toEqual(fallback)
    const archive = mergeDeduplicatedSegments([], [pending])
    expect(mergeDeduplicatedSegments(archive, [fallback], undefined, {
      revisionEpochUnchanged: true,
    })).toEqual([fallback])
  })

  it('does not retain a missing row or an old correction when a history page is replaced', () => {
    const older = [line(1), line(2)]
    const before = mergeLiveVisibleSegments(null, {
      ...page, older, latest: [line(3), line(4), line(5)],
    })
    const updated = [line(1), line(2, { revision: 2, text: '人工更正' })]
    const latest = [line(3), line(5)]
    const after = mergeLiveVisibleSegments(before, { ...page, older: updated, latest })
    expect(after.result).toEqual([...updated, ...latest])
  })

  it('retains incremental evidence updates on a proven slide but rechecks corrected historical overlap', () => {
    const older = mergeDeduplicatedSegments([], [line(1)])
    const before = mergeLiveVisibleSegments(null, {
      ...page, older, latest: [line(2), line(3), line(4)],
    })
    const slid = mergeDeduplicatedSegments(older, [line(2)], undefined, { revisionEpochUnchanged: true })
    const next = mergeLiveVisibleSegments(before, {
      ...page, older: slid, latest: [line(3), line(4), line(5)],
    })
    expect(getSegmentTailTransition(before.result, next.result)?.stablePrefix).toBe(4)
    const corrected = line(8, { segment_id: 's2', revision: 2, transcript_order: 2, text: '更正合成原话' })
    const revised = mergeLiveVisibleSegments(next, {
      ...page, revisionEpoch: 1, older: slid, latest: [line(4), line(5), corrected],
    })
    expect(revised.result).toEqual([line(1), corrected, line(4), line(5)])
    const latest = [line(4), line(5), line(9)]
    const after = mergeLiveVisibleSegments(revised, { ...page, revisionEpoch: 1, older: slid, latest })
    expect(after.result).toEqual(mergeDeduplicatedSegments(slid, latest))
  })
})
