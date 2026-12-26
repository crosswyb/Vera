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
  pending: TranscriptSegment[]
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

export function isRefining(segment: TranscriptSegment): boolean {
  return segment.asr_state === 'pending_refinement' || segment.code === 'pending_refinement'
}

// History may contain thousands of rows. The canonical merge already visits
// each row and can maintain this small subset on an incremental tail update.
export function pendingRefinements(segments: TranscriptSegment[]): readonly TranscriptSegment[] {
  return canonicalSegmentMeta.get(segments)?.pending ?? segments.filter(isRefining)
}

// Keeping the predecessor strongly would retain every array copied during a
// long meeting. The incremental lookup is optional once that array is gone.
const segmentTailTransitions = new WeakMap<TranscriptSegment[], {
  base: WeakRef<TranscriptSegment[]>
  stablePrefix: number
}>()

/**
 * Return transition metadata if `next` was produced by an O(1) tail-append or
 * tail-1 replacement from `base`. Returns `null` for any non-tail change.
 */
export function getSegmentTailTransition(
  base: TranscriptSegment[] | null | undefined,
  next: TranscriptSegment[] | null | undefined,
): SegmentTailTransition | null {
  if (!base || !next || base === next) return null
  const meta = getSegmentTailTransitionAny(next)
  return meta && meta.base === base ? meta : null
}

/** Return tail transition metadata attached to `segments` (for incremental indexing). */
export function getSegmentTailTransitionAny(
  segments: TranscriptSegment[],
): SegmentTailTransition | null {
  const meta = segmentTailTransitions.get(segments)
  const base = meta?.base.deref()
  return meta && base ? { base, stablePrefix: meta.stablePrefix } : null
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
  const pending: TranscriptSegment[] = []
  for (let i = 0; i < out.length; i++) {
    const k = segmentKey(out[i])
    if (k) keys.add(k)
    if (isRefining(out[i])) pending.push(out[i])
  }
  const last = out.length > 0 ? out[out.length - 1] : undefined
  canonicalSegmentMeta.set(out, {
    keys,
    pending,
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
        if (replacesLast && newer.length === 1 && deepEqualJson(olderLast, newer[0])) {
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
        let pending = replacesLast && isRefining(olderLast) ? olderMeta.pending.slice(0, -1) : olderMeta.pending
        for (const segment of newer) {
          if (!isRefining(segment)) continue
          if (pending === olderMeta.pending) pending = pending.slice()
          pending.push(segment)
        }
        canonicalSegmentMeta.set(next, {
          keys,
          pending,
          owned: true,
          hasOrderKeys: true,
          lastOrderKey: runningOrder,
          lastKey: segmentKey(nextLast),
          retractedSig: rSig,
        })
        segmentTailTransitions.set(next, {
          base: new WeakRef(older),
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
  changes?: TranscriptSegment[]
  /** Null if a correction, retraction or sort changed the loaded history prefix. */
  olderPrefix: TranscriptSegment[] | null
  result: TranscriptSegment[]
}

/**
 * History is immutable in App. It can be reused as-is or extended with the
 * leading rows that just slid out of the latest window. A gap fill or a
 * replacement history page needs the full merge even if its first ID matches.
 */
function mergeLiveTail(
  prev: LiveVisibleSegmentsCache,
  older: TranscriptSegment[],
  latest: TranscriptSegment[],
  retracted: ReadonlySet<string>,
): TranscriptSegment[] | null {
  const base = prev.result
  const priorHistory = prev.olderPrefix
  const overlap = base.length - older.length
  if (!priorHistory || overlap <= 0 || overlap > latest.length) return null
  if (older !== priorHistory && (older.length || priorHistory.length)) {
    const slide = getSegmentTailTransition(priorHistory, older)
    if (!slide || slide.stablePrefix !== priorHistory.length) return null
    for (let i = priorHistory.length; i < older.length; i++) {
      if (!deepEqualJson(older[i], base[i])) return null
    }
  }

  // The epoch does not change for interim updates or a same-revision ASR
  // fallback. Check the bounded snapshot window, not the entire history.
  for (let i = 0; i < overlap - 1; i++) {
    if (!deepEqualJson(latest[i], base[older.length + i])) return null
  }
  const last = base[base.length - 1]
  const nextLast = latest[overlap - 1]
  const replacesLast = !deepEqualJson(last, nextLast)
  if (replacesLast && (!segmentKey(last) || segmentKey(last) !== segmentKey(nextLast))) return null
  if (!replacesLast && latest.length === overlap) return base

  const delta = latest.slice(replacesLast ? overlap - 1 : overlap)
  const next = mergeDeduplicatedSegments(base, delta, retracted, { revisionEpochUnchanged: true })
  return getSegmentTailTransition(base, next) ? next : null
}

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
  const retracted = new Set(retractedIds ?? [])
  const retractedSig = retractedSignature(retracted)
  const epoch = Number.isSafeInteger(revisionEpoch) ? (revisionEpoch as number) : null
  const current = { meetingId, epoch, retractedSig, changes }

  if (
    prev &&
    meetingId &&
    prev.meetingId === meetingId &&
    epoch !== null &&
    prev.epoch === epoch &&
    prev.retractedSig === retractedSig &&
    deepEqualJson(prev.changes, changes)
  ) {
    const result = mergeLiveTail(prev, older, latest, retracted)
    if (result) return { ...current, olderPrefix: older, result }
  }

  const result = mergeDeduplicatedSegments(older, latest, retracted)
  const olderPrefix = older.every((segment, i) => segment === result[i]) ? older : null
  return { ...current, olderPrefix, result }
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
