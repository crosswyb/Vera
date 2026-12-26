import type {
  DocumentRecord,
  FeishuPendingJob,
  MeetingSnapshot,
  QuestionRecord,
  SnapshotDeltaCursor,
  SnapshotDeltaPayload,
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

const SNAPSHOT_TAIL_LIMIT = 120
const SNAPSHOT_ACTIVITY_LIMIT = 40

function parseNonNegInt(raw: string | null): number | null {
  if (raw === null || !/^\d+$/.test(raw)) return null
  const num = Number(raw)
  return Number.isSafeInteger(num) ? num : null
}

export function parseDeltaCursorHeader(header: string | null): SnapshotDeltaCursor | null {
  if (!header) return null
  const params = new URLSearchParams(header)
  const basis = params.get('basis')
  const boot = params.get('boot')
  const q_ver = params.get('q_ver')
  const d_ver = params.get('d_ver')
  const m_ver = params.get('m_ver')
  const role = params.get('role')
  const ext = parseNonNegInt(params.get('ext'))
  const since_seq = parseNonNegInt(params.get('since_seq'))
  const since_ev_seq = parseNonNegInt(params.get('since_ev_seq'))
  const db_seg_count = parseNonNegInt(params.get('db_seg_count'))
  const interim_seq = parseNonNegInt(params.get('interim_seq')) ?? 0
  const rev_epoch = parseNonNegInt(params.get('rev_epoch'))
  const retracted_count = parseNonNegInt(params.get('retracted_count'))
  const seg_reset_ver = parseNonNegInt(params.get('seg_reset_ver'))
  if (
    !boot ||
    !q_ver ||
    !d_ver ||
    !m_ver ||
    !role ||
    ext === null ||
    since_seq === null ||
    db_seg_count === null ||
    rev_epoch === null ||
    retracted_count === null ||
    seg_reset_ver === null
  ) {
    return null
  }
  return {
    ...(basis ? { basis } : {}),
    boot,
    ext,
    since_seq,
    ...(since_ev_seq !== null ? { since_ev_seq } : {}),
    db_seg_count,
    q_ver,
    d_ver,
    m_ver,
    interim_seq,
    rev_epoch,
    retracted_count,
    seg_reset_ver,
    role,
  }
}

export function formatDeltaCursorQuery(cursor: SnapshotDeltaCursor): string {
  const params = new URLSearchParams()
  if (cursor.basis) params.set('basis', cursor.basis)
  params.set('boot', cursor.boot)
  params.set('ext', String(cursor.ext))
  params.set('since_seq', String(cursor.since_seq))
  if (cursor.since_ev_seq !== undefined) {
    params.set('since_ev_seq', String(cursor.since_ev_seq))
  }
  params.set('db_seg_count', String(cursor.db_seg_count))
  params.set('q_ver', cursor.q_ver)
  params.set('d_ver', cursor.d_ver)
  params.set('m_ver', cursor.m_ver)
  params.set('interim_seq', String(cursor.interim_seq))
  params.set('rev_epoch', String(cursor.rev_epoch))
  params.set('retracted_count', String(cursor.retracted_count))
  params.set('seg_reset_ver', String(cursor.seg_reset_ver))
  params.set('role', cursor.role)
  return params.toString()
}

function mergeDeltaSegmentsWindow(
  prevSegments: TranscriptSegment[],
  segmentsAppend: TranscriptSegment[] | undefined,
  interims: TranscriptSegment[] | undefined,
  interimsReplace: boolean | undefined,
): TranscriptSegment[] {
  const appended = segmentsAppend ?? []
  const liveInterims = interims ?? []

  let hasPrevInterim = false
  if (interimsReplace) {
    for (let i = 0; i < prevSegments.length; i++) {
      if (prevSegments[i].type === 'transcript.interim') {
        hasPrevInterim = true
        break
      }
    }
  }
  if (!hasPrevInterim && appended.length === 0 && liveInterims.length === 0) {
    return prevSegments
  }

  const out: TranscriptSegment[] = []
  const indexByKey = new Map<string, number>()
  const pushOne = (seg: TranscriptSegment) => {
    const key = segmentKey(seg)
    if (!key) {
      out.push(seg)
      return
    }
    const existingIdx = indexByKey.get(key)
    if (existingIdx === undefined) {
      indexByKey.set(key, out.length)
      out.push(seg)
    } else {
      const prev = out[existingIdx]
      const prevRev = typeof prev.revision === 'number' ? prev.revision : 0
      const nextRev = typeof seg.revision === 'number' ? seg.revision : 0
      const promotesFinal = prev.type === 'transcript.interim' && seg.type !== 'transcript.interim'
      if (promotesFinal || nextRev >= prevRev) {
        out[existingIdx] = seg
      }
    }
  }

  for (let i = 0; i < prevSegments.length; i++) {
    const seg = prevSegments[i]
    if (interimsReplace && seg.type === 'transcript.interim') continue
    pushOne(seg)
  }
  for (let i = 0; i < appended.length; i++) pushOne(appended[i])
  for (let i = 0; i < liveInterims.length; i++) pushOne(liveInterims[i])

  let sorted = true
  for (let i = 1; i < out.length; i++) {
    const aSeq = segmentEventSeq(out[i - 1]) ?? 0
    const bSeq = segmentEventSeq(out[i]) ?? 0
    if (bSeq < aSeq || (bSeq === aSeq && segmentKey(out[i]) < segmentKey(out[i - 1]))) {
      sorted = false
      break
    }
  }
  if (!sorted) {
    out.sort((a, b) => {
      const diff = (segmentEventSeq(a) ?? 0) - (segmentEventSeq(b) ?? 0)
      if (diff !== 0) return diff
      const ka = segmentKey(a)
      const kb = segmentKey(b)
      return ka < kb ? -1 : ka > kb ? 1 : 0
    })
  }

  const trimmed = out.length > SNAPSHOT_TAIL_LIMIT ? out.slice(-SNAPSHOT_TAIL_LIMIT) : out
  if (trimmed.length === prevSegments.length) {
    let allSame = true
    for (let i = 0; i < trimmed.length; i++) {
      if (trimmed[i] !== prevSegments[i] && !deepEqualJson(trimmed[i], prevSegments[i])) {
        allSame = false
        break
      }
    }
    if (allSame) return prevSegments
  }
  return trimmed
}

export interface MergedSnapshotResult {
  snapshot: MeetingSnapshot
  cursor: SnapshotDeltaCursor | null
  wasDelta: boolean
}

/**
 * Merge a full or `?delta=1` snapshot response against `prevSnap`.
 *
 * - Full payload (`delta` omitted or `false`): strips delta envelope fields and
 *   runs `reconcileSnapshotForPoll` so unchanged arrays still keep identity.
 * - Delta payload (`delta: true`): updates ONLY sections included in the delta,
 *   preserving exact object/array identity (`===`) for every omitted section
 *   (e.g. `questions`, `documents`, `detection_tasks`, `feishu_pending_by_question`).
 */
export function mergeSnapshotDelta(
  prevSnap: MeetingSnapshot | null,
  raw: MeetingSnapshot | SnapshotDeltaPayload,
): MergedSnapshotResult {
  const maybeDelta = raw as SnapshotDeltaPayload
  const cursor = maybeDelta.delta_cursor ?? null

  if (maybeDelta.delta !== true) {
    let clean: MeetingSnapshot
    if ('delta' in maybeDelta || 'delta_cursor' in maybeDelta) {
      const { delta: _d, delta_cursor: _c, ...rest } = maybeDelta
      clean = rest as unknown as MeetingSnapshot
    } else {
      clean = raw as MeetingSnapshot
    }
    return {
      snapshot: reconcileSnapshotForPoll(prevSnap, clean),
      cursor,
      wasDelta: false,
    }
  }

  if (!prevSnap) {
    throw new Error('缺少基线快照，无法应用增量更新')
  }

  const segments =
    maybeDelta.segments !== undefined
      ? maybeDelta.segments
      : mergeDeltaSegmentsWindow(
          prevSnap.segments,
          maybeDelta.segments_append,
          maybeDelta.interims,
          maybeDelta.interims_replace,
        )

  let meeting = prevSnap.meeting
  if (maybeDelta.meeting !== undefined) {
    meeting = maybeDelta.meeting
  } else if (maybeDelta.capture_patch) {
    const prevCap = prevSnap.meeting.capture
    if (
      !prevCap ||
      prevCap.updated_at !== maybeDelta.capture_patch.updated_at ||
      prevCap.level !== maybeDelta.capture_patch.level
    ) {
      meeting = {
        ...prevSnap.meeting,
        capture: {
          ...prevCap,
          updated_at: maybeDelta.capture_patch.updated_at,
          level: maybeDelta.capture_patch.level,
        },
      }
    }
  }

  const questions =
    maybeDelta.questions !== undefined
      ? reconcileQuestions(prevSnap.questions, maybeDelta.questions)
      : prevSnap.questions

  const documents =
    maybeDelta.documents !== undefined
      ? reconcileDocuments(prevSnap.documents, maybeDelta.documents)
      : prevSnap.documents

  let transcript_page = prevSnap.transcript_page
  if (maybeDelta.transcript_page !== undefined) {
    transcript_page =
      prevSnap.transcript_page && deepEqualJson(prevSnap.transcript_page, maybeDelta.transcript_page)
        ? prevSnap.transcript_page
        : maybeDelta.transcript_page
  } else if (maybeDelta.transcript_page_patch) {
    const patch = maybeDelta.transcript_page_patch
    const prevTp = prevSnap.transcript_page
    if (
      !prevTp ||
      prevTp.has_more !== patch.has_more ||
      prevTp.next_before !== patch.next_before ||
      prevTp.revision_epoch !== patch.revision_epoch
    ) {
      transcript_page = {
        ...(prevTp ?? {}),
        ...patch,
      }
    }
  }

  const detection_tasks =
    maybeDelta.detection_tasks !== undefined ? maybeDelta.detection_tasks : prevSnap.detection_tasks

  let automation_progress = prevSnap.automation_progress
  if (maybeDelta.automation_progress !== undefined) {
    automation_progress = maybeDelta.automation_progress
  } else if (
    maybeDelta.automation_progress_patch &&
    prevSnap.automation_progress &&
    typeof prevSnap.automation_progress === 'object'
  ) {
    const patch = maybeDelta.automation_progress_patch
    const prevAp = prevSnap.automation_progress
    const nextComplete =
      patch.all_processed && !(detection_tasks && detection_tasks.length > 0) && !prevAp.dismissed
    if (
      prevAp.processed !== patch.processed ||
      prevAp.pending !== patch.pending ||
      prevAp.pending_characters !== patch.pending_characters ||
      prevAp.complete !== nextComplete
    ) {
      automation_progress = {
        ...prevAp,
        processed: patch.processed,
        pending: patch.pending,
        pending_characters: patch.pending_characters,
        complete: nextComplete,
      }
    }
  }

  let activity = prevSnap.activity
  if (maybeDelta.activity !== undefined) {
    activity = maybeDelta.activity
  } else if (maybeDelta.activity_append && maybeDelta.activity_append.length > 0) {
    const existing = prevSnap.activity ?? []
    const seenIds = new Set(existing.map((ev) => ev.id).filter(Boolean))
    const appended = maybeDelta.activity_append.filter((ev) => !ev.id || !seenIds.has(ev.id))
    const combined = appended.length > 0 ? [...existing, ...appended] : existing
    activity =
      combined.length > SNAPSHOT_ACTIVITY_LIMIT
        ? combined.slice(-SNAPSHOT_ACTIVITY_LIMIT)
        : combined
  }

  const speech_gaps =
    maybeDelta.speech_gaps !== undefined ? maybeDelta.speech_gaps : prevSnap.speech_gaps
  const counts = maybeDelta.counts !== undefined ? maybeDelta.counts : prevSnap.counts
  const capabilities =
    maybeDelta.capabilities !== undefined ? maybeDelta.capabilities : prevSnap.capabilities
  const output_directory =
    maybeDelta.output_directory !== undefined ? maybeDelta.output_directory : prevSnap.output_directory
  const segment_count =
    maybeDelta.segment_count !== undefined ? maybeDelta.segment_count : prevSnap.segment_count
  const feishu_pending_status =
    maybeDelta.feishu_pending_status !== undefined
      ? maybeDelta.feishu_pending_status
      : prevSnap.feishu_pending_status
  const feishu_pending_by_question =
    maybeDelta.feishu_pending_by_question !== undefined
      ? reconcileFeishuPending(prevSnap.feishu_pending_by_question, maybeDelta.feishu_pending_by_question)
      : prevSnap.feishu_pending_by_question

  const nextSnap: MeetingSnapshot = {
    ...prevSnap,
    server_time: maybeDelta.server_time ?? prevSnap.server_time,
    meeting,
    segments,
    transcript_page,
    segment_count,
    questions,
    documents,
    detection_tasks,
    automation_progress,
    activity,
    speech_gaps,
    counts,
    capabilities,
    output_directory,
    ...(feishu_pending_status !== undefined ? { feishu_pending_status } : {}),
    ...(feishu_pending_by_question !== undefined ? { feishu_pending_by_question } : {}),
  }

  return {
    snapshot: nextSnap,
    cursor,
    wasDelta: true,
  }
}
