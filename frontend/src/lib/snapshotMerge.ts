import type {
  DocumentRecord,
  FeishuPendingJob,
  MeetingSnapshot,
  QuestionRecord,
  TranscriptSegment,
} from './types'

export function segmentKey(seg: TranscriptSegment): string {
  return seg.segment_id || seg.id || ''
}

export function segmentEventSeq(seg: TranscriptSegment): number | null {
  if (typeof seg.event_seq === 'number' && Number.isFinite(seg.event_seq)) return seg.event_seq
  const legacySeq = (seg as { seq?: unknown }).seq
  if (typeof legacySeq === 'number' && Number.isFinite(legacySeq)) return legacySeq
  return null
}

export function segmentOrderKey(seg: TranscriptSegment): number | null {
  if (typeof seg.transcript_order === 'number' && Number.isFinite(seg.transcript_order)) {
    return seg.transcript_order
  }
  return segmentEventSeq(seg)
}

interface CanonicalSegmentMeta {
  keys: Set<string>
  owned: boolean
  hasOrderKeys: boolean
  lastOrderKey: number | null
  lastKey: string
  retractedSig: string
}

export interface SegmentTailTransition {
  base: TranscriptSegment[]
  /** Number of leading elements in `base` guaranteed identical at indices `[0, stablePrefix)`. */
  stablePrefix: number
}

const canonicalSegmentMeta = new WeakMap<TranscriptSegment[], CanonicalSegmentMeta>()
const segmentTailTransitions = new WeakMap<TranscriptSegment[], SegmentTailTransition>()

/**
 * Return transition metadata if `next` was produced by an O(1) tail-append or
 * tail-1 replacement from `base`. Returns `null` for any non-tail change.
 */
export function getSegmentTailTransition(
  base: TranscriptSegment[] | null | undefined,
  next: TranscriptSegment[] | null | undefined,
): SegmentTailTransition | null {
  if (!base || !next || base === next) return null
  const meta = segmentTailTransitions.get(next)
  return meta && meta.base === base ? meta : null
}

/** Return tail transition metadata attached to `segments` (for incremental indexing). */
export function getSegmentTailTransitionAny(
  segments: TranscriptSegment[],
): SegmentTailTransition | null {
  return segmentTailTransitions.get(segments) ?? null
}

function retractedSignature(retractedIds?: ReadonlySet<string>): string {
  if (!retractedIds || retractedIds.size === 0) return ''
  if (retractedIds.size === 1) {
    for (const id of retractedIds) return id
  }
  const list = [...retractedIds]
  list.sort()
  return list.join('\0')
}

function sameSegmentCore(a: TranscriptSegment | undefined, b: TranscriptSegment | undefined): boolean {
  if (a === b) return true
  if (!a || !b) return false
  return (
    segmentKey(a) === segmentKey(b) &&
    (a.revision ?? 0) === (b.revision ?? 0) &&
    a.text === b.text &&
    a.type === b.type &&
    Boolean(a.interim) === Boolean(b.interim) &&
    Boolean(a.retracted) === Boolean(b.retracted) &&
    Boolean(a.transcript_disputed) === Boolean(b.transcript_disputed) &&
    segmentOrderKey(a) === segmentOrderKey(b)
  )
}

export interface MergeSegmentsFastPathOptions {
  /**
   * True only when caller verified `transcript_page.revision_epoch` (and
   * `retracted_ids` / `changes`) did not change since `older` was built.
   */
  revisionEpochUnchanged?: boolean
}

function fullMergeDeduplicatedSegments(
  older: TranscriptSegment[],
  newer: TranscriptSegment[],
  retractedIds?: ReadonlySet<string>,
): TranscriptSegment[] {
  const indexById = new Map<string, number>()
  const merged: TranscriptSegment[] = []
  const appendSource = (list: TranscriptSegment[]) => {
    for (let i = 0; i < list.length; i++) {
      const seg = list[i]
      if (seg.retracted || seg.type === 'transcript.retracted') continue
      const key = segmentKey(seg)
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
  }
  appendSource(older)
  appendSource(newer)

  let allHaveOrder = true
  let alreadySorted = true
  let prevOrder = -Infinity
  for (let i = 0; i < merged.length; i++) {
    const ord = segmentOrderKey(merged[i])
    if (ord === null) {
      allHaveOrder = false
      break
    }
    if (ord < prevOrder) {
      alreadySorted = false
    }
    prevOrder = ord
  }

  const out =
    merged.length > 1 && allHaveOrder && !alreadySorted
      ? [...merged].sort((a, b) => segmentOrderKey(a)! - segmentOrderKey(b)!)
      : merged

  const keys = new Set<string>()
  for (let i = 0; i < out.length; i++) {
    const k = segmentKey(out[i])
    if (k) keys.add(k)
  }
  const last = out.length > 0 ? out[out.length - 1] : undefined
  canonicalSegmentMeta.set(out, {
    keys,
    owned: true,
    hasOrderKeys: allHaveOrder,
    lastOrderKey: last && allHaveOrder ? segmentOrderKey(last) : null,
    lastKey: last ? segmentKey(last) : '',
    retractedSig: retractedSignature(retractedIds),
  })
  return out
}

/**
 * Deduplicate and order transcript segments.
 *
 * When `older` is already a canonical merged array, `revisionEpochUnchanged`
 * holds, and `newer` contains only monotonic tail additions or a tail-item
 * (e.g. interim -> final) replacement, reuses `older` in O(newer.length)
 * without rebuilding a 5,000-entry Map or sorting. Any out-of-order segment,
 * revision, retraction, or epoch bump falls back to exact full merge.
 */
export function mergeDeduplicatedSegments(
  older: TranscriptSegment[],
  newer: TranscriptSegment[],
  retractedIds?: ReadonlySet<string>,
  fastPath?: MergeSegmentsFastPathOptions,
): TranscriptSegment[] {
  const olderMeta = older.length > 0 ? canonicalSegmentMeta.get(older) : undefined
  const rSig = retractedSignature(retractedIds)

  if (
    olderMeta &&
    olderMeta.retractedSig === rSig &&
    (fastPath?.revisionEpochUnchanged || newer.length === 0)
  ) {
    if (newer.length === 0) {
      return older
    }
    if (olderMeta.owned && olderMeta.hasOrderKeys && olderMeta.lastOrderKey !== null) {
      const olderLen = older.length
      const olderLast = older[olderLen - 1]
      const olderPrevOrder =
        olderLen >= 2 ? (segmentOrderKey(older[olderLen - 2]) ?? -Infinity) : -Infinity

      let canFastPath = true
      let replacesLast = false
      let runningOrder = olderMeta.lastOrderKey
      let seenInNewer: Set<string> | null = null

      for (let i = 0; i < newer.length; i++) {
        const seg = newer[i]
        if (seg.retracted || seg.type === 'transcript.retracted') {
          canFastPath = false
          break
        }
        const key = segmentKey(seg)
        if (!key || retractedIds?.has(key)) {
          canFastPath = false
          break
        }
        const ord = segmentOrderKey(seg)
        if (ord === null) {
          canFastPath = false
          break
        }

        if (i === 0 && key === olderMeta.lastKey) {
          const prevRev = typeof olderLast.revision === 'number' ? olderLast.revision : 0
          const nextRev = typeof seg.revision === 'number' ? seg.revision : 0
          if (nextRev < prevRev || ord < olderPrevOrder) {
            canFastPath = false
            break
          }
          replacesLast = true
          runningOrder = ord
          continue
        }

        if (ord < runningOrder) {
          canFastPath = false
          break
        }
        if (olderMeta.keys.has(key) || seenInNewer?.has(key)) {
          canFastPath = false
          break
        }
        if (newer.length > 1) {
          if (!seenInNewer) seenInNewer = new Set<string>()
          seenInNewer.add(key)
        }
        runningOrder = ord
      }

      if (canFastPath) {
        if (replacesLast && newer.length === 1 && sameSegmentCore(olderLast, newer[0])) {
          return older
        }
        const next = older.slice()
        const keys = olderMeta.keys
        olderMeta.owned = false
        let startIdx = 0
        if (replacesLast) {
          next[olderLen - 1] = newer[0]
          startIdx = 1
        }
        for (let i = startIdx; i < newer.length; i++) {
          const seg = newer[i]
          next.push(seg)
          keys.add(segmentKey(seg))
        }
        const nextLast = next[next.length - 1]
        canonicalSegmentMeta.set(next, {
          keys,
          owned: true,
          hasOrderKeys: true,
          lastOrderKey: runningOrder,
          lastKey: segmentKey(nextLast),
          retractedSig: rSig,
        })
        segmentTailTransitions.set(next, {
          base: older,
          stablePrefix: replacesLast ? olderLen - 1 : olderLen,
        })
        return next
      }
    }
  }

  return fullMergeDeduplicatedSegments(older, newer, retractedIds)
}

export interface LiveVisibleSegmentsCache {
  meetingId: string
  epoch: number | null
  retractedSig: string
  changesSig: string
  olderFirstKey: string
  olderLen: number
  result: TranscriptSegment[]
}

function changesSignature(changes?: TranscriptSegment[]): string {
  if (!changes || changes.length === 0) return ''
  let out = ''
  for (let i = 0; i < changes.length; i++) {
    const c = changes[i]
    out += `${c.segment_id ?? ''}:${c.revision ?? 0};`
  }
  return out
}

const MAX_TAIL_SCAN_DELTA = 24

/**
 * Live 320ms polling fast path for `visibleSegments` in App.tsx.
 *
 * When the meeting, `revision_epoch`, `retracted_ids`, `changes`, and older
 * prefix boundary are unchanged, checks `latest` from the tail backwards in
 * O(delta) to reuse `prev.result` (if unchanged) or invoke the O(1) tail-append
 * path of `mergeDeduplicatedSegments`. Any structural change falls back to full
 * merge with 100% semantic equivalence.
 */
export function mergeLiveVisibleSegments(
  prev: LiveVisibleSegmentsCache | null,
  params: {
    meetingId: string
    older: TranscriptSegment[]
    latest: TranscriptSegment[]
    retractedIds?: string[]
    changes?: TranscriptSegment[]
    revisionEpoch?: number
  },
): LiveVisibleSegmentsCache {
  const { meetingId, older, latest, retractedIds, changes, revisionEpoch } = params
  const retractedSet = new Set(retractedIds ?? [])
  const rSig = retractedSignature(retractedSet)
  const cSig = changesSignature(changes)
  const epoch = Number.isSafeInteger(revisionEpoch) ? (revisionEpoch as number) : null
  const olderFirstKey = older.length > 0 ? segmentKey(older[0]) : ''

  if (
    prev &&
    meetingId &&
    prev.meetingId === meetingId &&
    epoch !== null &&
    prev.epoch === epoch &&
    prev.retractedSig === rSig &&
    prev.changesSig === cSig &&
    prev.result.length > 0 &&
    latest.length > 0 &&
    ((older.length === 0 && prev.olderLen === 0) ||
      (older.length >= prev.olderLen &&
        older.length > 0 &&
        (prev.olderLen === 0
          ? olderFirstKey === segmentKey(prev.result[0])
          : olderFirstKey === prev.olderFirstKey)))
  ) {
    const prevResult = prev.result
    const prevLen = prevResult.length
    const prevLast = prevResult[prevLen - 1]
    const prevLastKey = segmentKey(prevLast)
    const prevFirst = prevResult[0]
    const firstMatches =
      older.length > 0
        ? sameSegmentCore(older[0], prevFirst)
        : sameSegmentCore(latest[0], prevFirst)

    if (firstMatches && prevLastKey) {
      // Scan from tail of `latest` backwards (bounded to MAX_TAIL_SCAN_DELTA) to
      // locate `prevLast` (or `prevResult[prevLen - 2]` when replacing last interim).
      const minScanIdx = Math.max(0, latest.length - 1 - MAX_TAIL_SCAN_DELTA)
      let matchIdx = -1
      let exactTailMatch = false

      for (let i = latest.length - 1; i >= minScanIdx; i--) {
        if (segmentKey(latest[i]) === prevLastKey) {
          matchIdx = i
          exactTailMatch = sameSegmentCore(prevLast, latest[i])
          break
        }
      }

      if (matchIdx >= 0) {
        // When `older` is empty, `latest` IS the full list: verify prefix length aligns 1:1.
        const lengthConsistent = older.length > 0 || matchIdx === prevLen - 1
        if (lengthConsistent) {
          if (exactTailMatch && matchIdx === latest.length - 1) {
            return {
              meetingId,
              epoch,
              retractedSig: rSig,
              changesSig: cSig,
              olderFirstKey,
              olderLen: older.length,
              result: prevResult,
            }
          }
          const deltaStart = exactTailMatch ? matchIdx + 1 : matchIdx
          const delta = latest.slice(deltaStart)
          if (delta.length > 0) {
            const nextResult = mergeDeduplicatedSegments(prevResult, delta, retractedSet, {
              revisionEpochUnchanged: true,
            })
            // Verify length/continuity sanity: if fast path fell back and produced
            // something unexpected while older was non-empty, only accept if canonical.
            if (segmentTailTransitions.get(nextResult)?.base === prevResult || nextResult === prevResult) {
              return {
                meetingId,
                epoch,
                retractedSig: rSig,
                changesSig: cSig,
                olderFirstKey,
                olderLen: older.length,
                result: nextResult,
              }
            }
          }
        }
      }
    }
  }

  const merged = mergeDeduplicatedSegments(older, latest, retractedSet)
  return {
    meetingId,
    epoch,
    retractedSig: rSig,
    changesSig: cSig,
    olderFirstKey,
    olderLen: older.length,
    result: merged,
  }
}

function deepEqualJson(a: unknown, b: unknown): boolean {
  if (Object.is(a, b)) return true
  if (a === null || b === null || typeof a !== 'object' || typeof b !== 'object') {
    return false
  }
  if (Array.isArray(a)) {
    if (!Array.isArray(b) || a.length !== b.length) return false
    for (let i = 0; i < a.length; i++) {
      if (!deepEqualJson(a[i], b[i])) return false
    }
    return true
  }
  if (Array.isArray(b)) return false
  const objA = a as Record<string, unknown>
  const objB = b as Record<string, unknown>
  const keysA = Object.keys(objA)
  const keysB = Object.keys(objB)
  if (keysA.length !== keysB.length) return false
  for (let i = 0; i < keysA.length; i++) {
    const k = keysA[i]
    if (!Object.hasOwn(objB, k)) return false
    if (!deepEqualJson(objA[k], objB[k])) return false
  }
  return true
}

function sameQuestionFastCheck(a: QuestionRecord, b: QuestionRecord): boolean {
  if (a === b) return true
  if (
    a.id !== b.id ||
    a.meeting_id !== b.meeting_id ||
    a.version !== b.version ||
    a.generation !== b.generation ||
    a.state !== b.state ||
    a.stage !== b.stage ||
    a.updated_at !== b.updated_at ||
    a.title !== b.title ||
    a.original_title !== b.original_title ||
    a.basis_stale !== b.basis_stale ||
    a.feishu_review_required !== b.feishu_review_required ||
    a.priority !== b.priority ||
    a.artifact_id !== b.artifact_id ||
    a.error !== b.error ||
    a.lease_id !== b.lease_id ||
    a.auto_query_pending !== b.auto_query_pending
  ) {
    return false
  }
  return deepEqualJson(a, b)
}

/**
 * Reconcile a freshly parsed `questions` array against the previous snapshot's
 * `questions` array. Reuses unchanged `QuestionRecord` item references and
 * returns the previous array reference verbatim when every item is unchanged.
 */
export function reconcileQuestions(
  prevQuestions: QuestionRecord[] | null | undefined,
  nextQuestions: QuestionRecord[],
): QuestionRecord[] {
  if (!prevQuestions || prevQuestions === nextQuestions) return nextQuestions
  if (prevQuestions.length === 0 && nextQuestions.length === 0) return prevQuestions

  const nextLen = nextQuestions.length
  const sameLen = prevQuestions.length === nextLen
  let prevByKey: Map<string, QuestionRecord> | null = null
  let allSameRef = sameLen
  let out: QuestionRecord[] | null = null

  for (let i = 0; i < nextLen; i++) {
    const nextQ = nextQuestions[i]
    let matched: QuestionRecord | undefined

    if (i < prevQuestions.length && prevQuestions[i].id === nextQ.id && prevQuestions[i].meeting_id === nextQ.meeting_id) {
      if (sameQuestionFastCheck(prevQuestions[i], nextQ)) {
        matched = prevQuestions[i]
      }
    } else {
      if (!prevByKey) {
        prevByKey = new Map<string, QuestionRecord>()
        for (let j = 0; j < prevQuestions.length; j++) {
          const pq = prevQuestions[j]
          const k = `${pq.meeting_id ?? ''}\0${pq.id}\0${pq.version}\0${pq.generation ?? ''}`
          prevByKey.set(k, pq)
        }
      }
      const k = `${nextQ.meeting_id ?? ''}\0${nextQ.id}\0${nextQ.version}\0${nextQ.generation ?? ''}`
      const candidate = prevByKey.get(k)
      if (candidate && sameQuestionFastCheck(candidate, nextQ)) {
        matched = candidate
      }
    }

    if (matched) {
      if (allSameRef && (!sameLen || prevQuestions[i] !== matched)) {
        allSameRef = false
      }
      if (out) {
        out.push(matched)
      } else if (!allSameRef) {
        out = prevQuestions.slice(0, i)
        out.push(matched)
      }
    } else {
      allSameRef = false
      if (!out) {
        out = prevQuestions.slice(0, i)
      }
      out.push(nextQ)
    }
  }

  if (allSameRef) return prevQuestions
  return out ?? nextQuestions
}

function reconcileDocuments(
  prevDocs: DocumentRecord[] | undefined,
  nextDocs: DocumentRecord[],
): DocumentRecord[] {
  if (!prevDocs || prevDocs === nextDocs) return nextDocs
  if (prevDocs.length !== nextDocs.length) return nextDocs
  for (let i = 0; i < nextDocs.length; i++) {
    const a = prevDocs[i]
    const b = nextDocs[i]
    if (a.id !== b.id || a.updated_at !== b.updated_at || a.state !== b.state || !deepEqualJson(a, b)) {
      return nextDocs
    }
  }
  return prevDocs
}

function reconcileFeishuPending(
  prevMap: Record<string, FeishuPendingJob[]> | undefined,
  nextMap: Record<string, FeishuPendingJob[]> | undefined,
): Record<string, FeishuPendingJob[]> | undefined {
  if (prevMap === nextMap) return nextMap
  if (!prevMap || !nextMap) return nextMap
  return deepEqualJson(prevMap, nextMap) ? prevMap : nextMap
}

/**
 * Preserve referential identity on unchanged snapshot sub-objects
 * (`questions`, `transcript_page`, `feishu_pending_by_question`, `documents`)
 * across 320ms `JSON.parse` polls so downstream memoized trees stay quiet.
 */
export function reconcileSnapshotForPoll(
  prevSnap: MeetingSnapshot | null,
  nextSnap: MeetingSnapshot,
): MeetingSnapshot {
  if (!prevSnap || prevSnap === nextSnap || prevSnap.meeting.id !== nextSnap.meeting.id) {
    return nextSnap
  }
  const questions = reconcileQuestions(prevSnap.questions, nextSnap.questions)
  const documents = reconcileDocuments(prevSnap.documents, nextSnap.documents)
  const transcript_page =
    prevSnap.transcript_page && nextSnap.transcript_page && deepEqualJson(prevSnap.transcript_page, nextSnap.transcript_page)
      ? prevSnap.transcript_page
      : nextSnap.transcript_page
  const feishu_pending_by_question = reconcileFeishuPending(
    prevSnap.feishu_pending_by_question,
    nextSnap.feishu_pending_by_question,
  )

  if (
    questions === nextSnap.questions &&
    documents === nextSnap.documents &&
    transcript_page === nextSnap.transcript_page &&
    feishu_pending_by_question === nextSnap.feishu_pending_by_question
  ) {
    return nextSnap
  }

  return {
    ...nextSnap,
    questions,
    documents,
    transcript_page,
    feishu_pending_by_question,
  }
}
