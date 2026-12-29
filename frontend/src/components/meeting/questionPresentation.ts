import type { createApiClient } from '../../lib/api'
import { getSegmentTailTransitionAny } from '../../lib/snapshotMerge'
import type {
  CapabilitiesInfo,
  FeishuNeedsConfirmation,
  FeishuPendingJob,
  FeishuPendingStatus,
  MeetingSearchResult,
  MeetingSnapshot,
  QuestionRecord,
  QuestionResultPayload,
  ResearchProgressInfo,
  TranscriptReference,
  TranscriptSegment,
} from '../../lib/types'
import { isActionableQuestion, isWorkingQuestion } from '../../lib/format'

export type QuestionTabKey = 'all' | 'action' | 'working' | 'done'

export type EvidenceContext = {
  speakerReviewVersion?: number
  api: ReturnType<typeof createApiClient>
  meetingId: string
  page: MeetingSnapshot['transcript_page']
  segments: TranscriptSegment[]
  authGeneration: number
  current: (meetingId: string, authGeneration: number) => boolean
  available: boolean
  accessDenied?: () => void
  awaitingRefresh?: (id: string) => boolean
  revealTranscript: (segmentId?: string) => void
  scrollToSegment?: (segmentId: string) => void
  clearPinnedSegment?: () => void
  feishuPendingStatus?: FeishuPendingStatus
  feishuPendingByQuestion?: Record<string, FeishuPendingJob[]>
}

export type ReadScope = Omit<
  EvidenceContext,
  'api' | 'revealTranscript' | 'scrollToSegment' | 'clearPinnedSegment' | 'accessDenied'
>

export type Kind = 'meeting_evidence' | 'source_refs'

export interface PresentedQuestion {
  answer: QuestionResultPayload | null
  pending: boolean
  readable: boolean
  state: string
  invalid: boolean
  progress: ResearchProgressInfo | undefined
  shortAnswer: string | undefined
  evidenceStatus: string | undefined
  feishuPendingStatus: FeishuPendingStatus | undefined
  feishuPendingJobs: FeishuPendingJob[]
  hasPendingJob: boolean
  canCollapse: boolean
}

export interface PresentedQuestionRow extends PresentedQuestion {
  q: QuestionRecord
}

export interface QuestionQueueView {
  allRows: PresentedQuestionRow[]
  counts: {
    all: number
    action: number
    working: number
    done: number
  }
  filtered: PresentedQuestionRow[]
  visible: PresentedQuestionRow[]
  collapsed: PresentedQuestionRow[]
  collapsedFailedCount: number
  collapsedNeedsQueryCount: number
  collapsedWorkingCount: number
  collapsedDoneCount: number
}

export interface FeishuConfirmationBannerInfo {
  kind: 'self_needs_confirmation' | 'system_cannot_send'
  title: string
  detail: string
  actionLabel: string
}

const COLLAPSIBLE_STATES = new Set([
  'backlog',
  'queued',
  'running',
  'searching',
  'synthesizing',
  'completed',
  'insufficient',
  'failed',
  'needs_query',
])

const NORMALIZED_DONE_STATES = new Set([
  'completed',
  'insufficient',
  'superseded',
  'cancelled',
])

function positive(value: unknown): value is number {
  return typeof value === 'number' && Number.isSafeInteger(value) && value > 0
}

function versionRank(value: unknown): number {
  return positive(value) ? value : -1
}

function isNewerQuestionRecord(candidate: QuestionRecord, existing: QuestionRecord): boolean {
  const cVer = versionRank(candidate.version)
  const eVer = versionRank(existing.version)
  if (cVer !== eVer) return cVer > eVer
  const cGen = versionRank(candidate.generation)
  const eGen = versionRank(existing.generation)
  if (cGen !== eGen) return cGen > eGen
  const cUpdated = typeof candidate.updated_at === 'number' && Number.isFinite(candidate.updated_at) ? candidate.updated_at : -1
  const eUpdated = typeof existing.updated_at === 'number' && Number.isFinite(existing.updated_at) ? existing.updated_at : -1
  return cUpdated > eUpdated
}

type CurrentQuestionsCacheEntry = {
  len: number
  first: QuestionRecord | undefined
  last: QuestionRecord | undefined
  result: QuestionRecord[]
}

const currentQuestionsCache = new WeakMap<QuestionRecord[], CurrentQuestionsCacheEntry>()

/**
 * Deduplicate question records by (meeting_id, question_id), keeping only the
 * current highest (version, generation) so older attempts never overwrite newer ones.
 */
export function selectCurrentQuestions(questions: QuestionRecord[]): QuestionRecord[] {
  const len = questions.length
  const first = len > 0 ? questions[0] : undefined
  const last = len > 0 ? questions[len - 1] : undefined
  const cached = currentQuestionsCache.get(questions)
  if (cached && cached.len === len && cached.first === first && cached.last === last) {
    return cached.result
  }
  const order: string[] = []
  const byKey = new Map<string, QuestionRecord>()
  for (let i = 0; i < len; i++) {
    const q = questions[i]
    const key = q.id ? `${q.meeting_id ?? ''}\0${q.id}` : `__anon:${i}`
    const prev = byKey.get(key)
    if (!prev) {
      order.push(key)
      byKey.set(key, q)
    } else if (isNewerQuestionRecord(q, prev)) {
      byKey.set(key, q)
    }
  }
  const result = Object.freeze(order.map((key) => byKey.get(key)!)) as QuestionRecord[]
  currentQuestionsCache.set(questions, { len, first, last, result })
  return result
}

export function selectCurrentQuestionById(
  questions: QuestionRecord[],
  questionId: string | null | undefined,
  meetingId?: string,
): QuestionRecord | null {
  if (!questionId) return null
  const current = selectCurrentQuestions(questions)
  if (meetingId) {
    const exact = current.find((q) => q.id === questionId && q.meeting_id === meetingId)
    if (exact) return exact
  }
  return current.find((q) => q.id === questionId) ?? null
}

export function hasTopicCapability(
  capabilities: CapabilitiesInfo | undefined,
  key: 'topics_enabled' | 'topic_ask_enabled',
): boolean {
  return capabilities?.[key] === true
}

export function feishuConfirmationNotice(
  isOwner: boolean,
  info: FeishuNeedsConfirmation | undefined,
): FeishuConfirmationBannerInfo | null {
  if (!isOwner || !info || typeof info !== 'object') return null
  if (info.status === 'system_cannot_send' || info.system_cannot_send === true) {
    return {
      kind: 'system_cannot_send',
      title: '飞书自动同步不可发送',
      detail: '当前飞书授权人无效或已停用，系统自动发送已阻断。请前往飞书设置核对账号、文件夹与群聊后重新保存，旧任务不会自动补发。',
      actionLabel: '前往飞书设置',
    }
  }
  if (info.status === 'self_needs_confirmation' || info.self_needs_confirmation === true) {
    return {
      kind: 'self_needs_confirmation',
      title: '飞书同步待本人确认',
      detail: '当前由工作区另一位有效主持人授权，原有自动同步仍可继续运行；如需由本人接管或调整目标，请前往飞书设置核对并保存（不会补发旧任务）。',
      actionLabel: '查看飞书设置',
    }
  }
  return null
}

/**
 * Tab classification strictly on the normalized display state returned by
 * `questionPresentation`. Pure `format.ts` classifiers keep raw legacy behavior,
 * whereas UI tabs must never bypass `questionPresentation`.
 */
export function matchesQuestionTab(presentedState: string, tab: QuestionTabKey): boolean {
  if (tab === 'all') return true
  if (tab === 'action') return isActionableQuestion(presentedState)
  if (tab === 'working') return isWorkingQuestion(presentedState)
  return NORMALIZED_DONE_STATES.has(presentedState)
}

interface SegmentLookup<V> {
  get(key: string): V | undefined
}

type SegmentBackingSlot = {
  seg: TranscriptSegment
  index: number
}

type SegmentIndexEntry = {
  len: number
  first: TranscriptSegment | undefined
  last: TranscriptSegment | undefined
  backing: Map<string, SegmentBackingSlot>
  baseValidLen: number
  owned: boolean
  tailOverlay: Map<string, SegmentBackingSlot> | null
  hasDuplicates: boolean
  byId: SegmentLookup<TranscriptSegment>
  indexById: SegmentLookup<number>
}

const MAX_SEGMENT_TAIL_OVERLAY = 64
const segmentIndexCache = new WeakMap<TranscriptSegment[], SegmentIndexEntry>()

function makeSegmentLookups(
  backing: Map<string, SegmentBackingSlot>,
  baseValidLen: number,
  tailOverlay: Map<string, SegmentBackingSlot> | null,
): { byId: SegmentLookup<TranscriptSegment>; indexById: SegmentLookup<number> } {
  if (!tailOverlay) {
    return {
      byId: {
        get(key: string) {
          const slot = backing.get(key)
          return slot && slot.index < baseValidLen ? slot.seg : undefined
        },
      },
      indexById: {
        get(key: string) {
          const slot = backing.get(key)
          return slot && slot.index < baseValidLen ? slot.index : undefined
        },
      },
    }
  }
  return {
    byId: {
      get(key: string) {
        const over = tailOverlay.get(key)
        if (over) return over.seg
        const slot = backing.get(key)
        return slot && slot.index < baseValidLen ? slot.seg : undefined
      },
    },
    indexById: {
      get(key: string) {
        const over = tailOverlay.get(key)
        if (over) return over.index
        const slot = backing.get(key)
        return slot && slot.index < baseValidLen ? slot.index : undefined
      },
    },
  }
}

function getSegmentIndex(segments: TranscriptSegment[]): SegmentIndexEntry {
  const len = segments.length
  const first = len > 0 ? segments[0] : undefined
  const last = len > 0 ? segments[len - 1] : undefined
  const cached = segmentIndexCache.get(segments)
  if (cached && cached.len === len && cached.first === first && cached.last === last) {
    return cached
  }

  // O(1) incremental tail-append / tail-1 replacement path when `segments` shares
  // an immutable prefix with an already-indexed base array from `snapshotMerge`.
  const transition = getSegmentTailTransitionAny(segments)
  if (transition && transition.base.length > 0 && transition.stablePrefix >= 0) {
    const baseEntry = segmentIndexCache.get(transition.base)
    if (
      baseEntry &&
      !baseEntry.hasDuplicates &&
      baseEntry.len === transition.base.length &&
      baseEntry.first === transition.base[0] &&
      baseEntry.last === transition.base[transition.base.length - 1]
    ) {
      const stablePrefix = transition.stablePrefix
      // Case A: Pure monotonic tail append (`stablePrefix === baseEntry.len`) on an owned base without overlay
      if (stablePrefix === baseEntry.len && baseEntry.owned && !baseEntry.tailOverlay) {
        let duplicate = false
        for (let i = stablePrefix; i < len; i++) {
          const sid = segments[i]?.segment_id
          if (sid && baseEntry.backing.has(sid)) {
            duplicate = true
            break
          }
        }
        if (!duplicate) {
          const backing = baseEntry.backing
          baseEntry.owned = false
          for (let i = stablePrefix; i < len; i++) {
            const seg = segments[i]
            const sid = seg?.segment_id
            if (sid) {
              backing.set(sid, { seg, index: i })
            }
          }
          const lookups = makeSegmentLookups(backing, len, null)
          const entry: SegmentIndexEntry = {
            len,
            first,
            last,
            backing,
            baseValidLen: len,
            owned: true,
            tailOverlay: null,
            hasDuplicates: false,
            byId: lookups.byId,
            indexById: lookups.indexById,
          }
          segmentIndexCache.set(segments, entry)
          return entry
        }
      }

      // Case B: Tail-1 replacement (e.g. interim -> final) or small delta overlay
      const nextOverlaySize = (baseEntry.tailOverlay?.size ?? 0) + (len - stablePrefix)
      if (stablePrefix <= baseEntry.baseValidLen && nextOverlaySize <= MAX_SEGMENT_TAIL_OVERLAY) {
        const overlay = new Map<string, SegmentBackingSlot>()
        if (baseEntry.tailOverlay) {
          baseEntry.tailOverlay.forEach((slot, k) => {
            if (slot.index < stablePrefix) overlay.set(k, slot)
          })
        }
        let duplicate = false
        for (let i = stablePrefix; i < len; i++) {
          const seg = segments[i]
          const sid = seg?.segment_id
          if (!sid) continue
          const existing = baseEntry.backing.get(sid)
          if (existing && existing.index < stablePrefix) {
            duplicate = true
            break
          }
          overlay.set(sid, { seg, index: i })
        }
        if (!duplicate) {
          const effectiveBaseValid = Math.min(baseEntry.baseValidLen, stablePrefix)
          const lookups = makeSegmentLookups(baseEntry.backing, effectiveBaseValid, overlay)
          const entry: SegmentIndexEntry = {
            len,
            first,
            last,
            backing: baseEntry.backing,
            baseValidLen: effectiveBaseValid,
            owned: false,
            tailOverlay: overlay,
            hasDuplicates: false,
            byId: lookups.byId,
            indexById: lookups.indexById,
          }
          segmentIndexCache.set(segments, entry)
          return entry
        }
      }
    }
  }

  // Cold build: single backing Map for unique segment IDs, preserving exact first-wins
  // for `byId` and last-wins for `indexById` if duplicate IDs ever occur.
  const backing = new Map<string, SegmentBackingSlot>()
  let dupById: Map<string, TranscriptSegment> | null = null
  let dupIndexById: Map<string, number> | null = null
  for (let i = 0; i < len; i++) {
    const seg = segments[i]
    const sid = seg?.segment_id
    if (!sid) continue
    if (!backing.has(sid)) {
      backing.set(sid, { seg, index: i })
      if (dupById && !dupById.has(sid)) dupById.set(sid, seg)
      if (dupIndexById) dupIndexById.set(sid, i)
    } else {
      if (!dupById) {
        dupById = new Map<string, TranscriptSegment>()
        dupIndexById = new Map<string, number>()
        backing.forEach((slot, k) => {
          dupById!.set(k, slot.seg)
          dupIndexById!.set(k, slot.index)
        })
      }
      dupIndexById!.set(sid, i)
    }
  }
  const hasDuplicates = dupById !== null
  const lookups = hasDuplicates
    ? { byId: dupById!, indexById: dupIndexById! }
    : makeSegmentLookups(backing, len, null)
  const entry: SegmentIndexEntry = {
    len,
    first,
    last,
    backing,
    baseValidLen: len,
    owned: !hasDuplicates,
    tailOverlay: null,
    hasDuplicates,
    byId: lookups.byId,
    indexById: lookups.indexById,
  }
  segmentIndexCache.set(segments, entry)
  return entry
}

type TranscriptPageObj = NonNullable<MeetingSnapshot['transcript_page']>

type PageIndexEntry = {
  retractedRef: TranscriptPageObj['retracted_ids']
  retractedLen: number
  retractedFirst: string | undefined
  retractedLast: string | undefined
  changesRef: TranscriptPageObj['changes']
  changesLen: number
  changesFirst: NonNullable<TranscriptPageObj['changes']>[number] | undefined
  changesLast: NonNullable<TranscriptPageObj['changes']>[number] | undefined
  retracted: Set<string>
  maxChangeRev: Map<string, number>
}

const pageIndexCache = new WeakMap<TranscriptPageObj, PageIndexEntry>()

function getPageIndex(page: TranscriptPageObj | undefined): PageIndexEntry | null {
  if (!page) return null
  const retractedArr = page.retracted_ids
  const changesArr = page.changes
  const retractedLen = retractedArr?.length ?? 0
  const changesLen = changesArr?.length ?? 0
  const retractedFirst = retractedLen > 0 ? retractedArr![0] : undefined
  const retractedLast = retractedLen > 0 ? retractedArr![retractedLen - 1] : undefined
  const changesFirst = changesLen > 0 ? changesArr![0] : undefined
  const changesLast = changesLen > 0 ? changesArr![changesLen - 1] : undefined
  const cached = pageIndexCache.get(page)
  if (
    cached &&
    cached.retractedRef === retractedArr &&
    cached.retractedLen === retractedLen &&
    cached.retractedFirst === retractedFirst &&
    cached.retractedLast === retractedLast &&
    cached.changesRef === changesArr &&
    cached.changesLen === changesLen &&
    cached.changesFirst === changesFirst &&
    cached.changesLast === changesLast
  ) {
    return cached
  }
  const retracted = new Set<string>(retractedArr ?? [])
  const maxChangeRev = new Map<string, number>()
  if (changesArr) {
    for (let i = 0; i < changesArr.length; i++) {
      const change = changesArr[i]
      if (change?.segment_id && positive(change.revision)) {
        const prev = maxChangeRev.get(change.segment_id) ?? 0
        if (change.revision > prev) {
          maxChangeRev.set(change.segment_id, change.revision)
        }
      }
    }
  }
  const entry: PageIndexEntry = {
    retractedRef: retractedArr,
    retractedLen,
    retractedFirst,
    retractedLast,
    changesRef: changesArr,
    changesLen,
    changesFirst,
    changesLast,
    retracted,
    maxChangeRev,
  }
  pageIndexCache.set(page, entry)
  return entry
}

export function loaded(ctx: ReadScope, ref: TranscriptReference) {
  if (!ref?.segment_id) return undefined
  return getSegmentIndex(ctx.segments).byId.get(ref.segment_id)
}

const STALE_QUESTION_STATES = new Set(['superseded', 'needs_review'])
const TERMINAL_QUESTION_STATES = new Set(['completed', 'insufficient'])
const ACTIVE_STAGE_STATES = new Set([
  'failed',
  'outcome_unknown',
  'cancelled',
  'paused',
  'needs_review',
  'superseded',
  '等待研究',
])
const LEGACY_DONE_STATES = new Set(['answered', 'done'])

function hasNonBlankText(value: unknown): value is string {
  if (typeof value !== 'string' || value.length === 0) return false
  const first = value.charCodeAt(0)
  const last = value.charCodeAt(value.length - 1)
  if (first > 32 && last > 32) return true
  return value.trim().length > 0
}

function issueFast(
  ctx: ReadScope,
  q: QuestionRecord,
  kind: Kind,
  ref: TranscriptReference,
  segById: SegmentLookup<TranscriptSegment>,
  pageIdx: PageIndexEntry | null,
  ctxValid: boolean,
): string {
  if (
    !ctxValid ||
    q.meeting_id !== ctx.meetingId ||
    !q.id ||
    (ref?.meeting_id !== undefined && ref.meeting_id !== ctx.meetingId)
  ) {
    return '无法确认本场归属'
  }
  if (q.basis_stale || STALE_QUESTION_STATES.has(q.state)) return '依据已失效'
  if (
    !positive(q.version) ||
    !positive(q.generation) ||
    !positive(ref?.revision) ||
    !hasNonBlankText(ref?.segment_id) ||
    !Number.isSafeInteger(ctx.page?.revision_epoch)
  ) {
    return '缺少可靠版本'
  }
  if ((kind === 'meeting_evidence' || 'quote' in ref) && !hasNonBlankText(ref.quote)) {
    return '缺少有效引文'
  }
  const segId = ref.segment_id
  if (pageIdx) {
    if (pageIdx.retracted.has(segId)) return '原话已撤回'
    if (pageIdx.maxChangeRev.size > 0 && (pageIdx.maxChangeRev.get(segId) ?? 0) > ref.revision!) {
      return '原话已变化或无法确认'
    }
  }
  const segment = segById.get(segId)
  if (!segment) return ''
  if (
    segment.meeting_id !== ctx.meetingId ||
    segment.type !== 'transcript.final' ||
    segment.interim ||
    segment.retracted ||
    segment.revision !== ref.revision
  ) {
    return '原话已变化或无法确认'
  }
  if (segment.transcript_disputed) return '原话存在争议'
  if (!hasNonBlankText(segment.text) || (ref.quote && !segment.text.includes(ref.quote))) {
    return '引文与原话不符'
  }
  return ''
}

export function issue(ctx: ReadScope | undefined, q: QuestionRecord, kind: Kind, ref: TranscriptReference) {
  if (!ctx || !ctx.available || !ctx.current(ctx.meetingId, ctx.authGeneration)) {
    return '无法确认本场归属'
  }
  return issueFast(
    ctx,
    q,
    kind,
    ref,
    getSegmentIndex(ctx.segments).byId,
    getPageIndex(ctx.page),
    true,
  )
}

export function validAnchorRef(
  ctx: ReadScope | undefined,
  q: QuestionRecord,
): TranscriptReference | null {
  const anchor = q.anchor_ref
  if (!ctx || !anchor || q.meeting_id !== ctx.meetingId || q.basis_stale) return null
  if (anchor.meeting_id !== undefined && anchor.meeting_id !== ctx.meetingId) return null
  if (!positive(anchor.revision) || typeof anchor.segment_id !== 'string' || !anchor.segment_id.trim()) {
    return null
  }
  const listed = q.source_refs?.some(
    (r) =>
      r.segment_id === anchor.segment_id &&
      r.revision === anchor.revision &&
      (r.meeting_id === undefined || r.meeting_id === ctx.meetingId),
  )
  if (!listed) return null
  if (issue(ctx, q, 'source_refs', anchor) !== '') return null
  return anchor
}

function matchesAttempt(q: QuestionRecord, data: Record<string, unknown>) {
  return (data.meeting_id === undefined || data.meeting_id === q.meeting_id) &&
    (data.question_id === undefined || data.question_id === q.id) &&
    (data.version === undefined || data.version === q.version) &&
    (data.question_version === undefined || data.question_version === q.version) &&
    (data.generation === undefined || data.generation === q.generation) &&
    (data.question_generation === undefined || data.question_generation === q.generation)
}

function feishuPendingForQuestion(
  ctx: ReadScope | undefined,
  q: QuestionRecord,
): { status: FeishuPendingStatus | undefined; jobs: FeishuPendingJob[]; hasPendingJob: boolean } {
  const rawStatus = ctx?.feishuPendingStatus
  if (rawStatus !== 'ok') {
    return {
      status: rawStatus === 'unknown' ? 'unknown' : undefined,
      jobs: [],
      hasPendingJob: false,
    }
  }
  const byQuestion = ctx?.feishuPendingByQuestion
  if (byQuestion !== undefined && (typeof byQuestion !== 'object' || byQuestion === null || Array.isArray(byQuestion))) {
    return { status: 'unknown', jobs: [], hasPendingJob: false }
  }
  const rawList = byQuestion && q.id && Object.hasOwn(byQuestion, q.id) ? byQuestion[q.id] : undefined
  if (rawList === undefined) {
    return { status: 'ok', jobs: [], hasPendingJob: false }
  }
  if (!Array.isArray(rawList)) {
    return { status: 'ok', jobs: [], hasPendingJob: true }
  }
  const jobs: FeishuPendingJob[] = []
  let ambiguous = false
  for (const job of rawList) {
    if (
      !job ||
      typeof job !== 'object' ||
      typeof job.job_id !== 'string' ||
      !job.job_id.trim() ||
      !positive(job.version) ||
      !positive(job.generation)
    ) {
      ambiguous = true
      continue
    }
    const validState = job.state === 'awaiting' || job.state === 'unknown'
    if (job.version === q.version && job.generation === q.generation) {
      if (validState) {
        jobs.push(job)
      } else {
        ambiguous = true
      }
    } else if (
      job.version > versionRank(q.version) ||
      (job.version === versionRank(q.version) && job.generation > versionRank(q.generation))
    ) {
      ambiguous = true
    }
  }
  return {
    status: 'ok',
    jobs,
    hasPendingJob: jobs.length > 0 || ambiguous,
  }
}

function isHighValueInferred(
  state: string,
  answer: QuestionResultPayload | null,
  shortAnswer: string | undefined,
): boolean {
  if (!answer) return false
  if (state === 'completed') {
    return (
      hasNonBlankText(shortAnswer) &&
      (answer.evidence_status === 'supported' || answer.evidence_status === 'mixed')
    )
  }
  if (state === 'insufficient') {
    return (
      hasNonBlankText(shortAnswer) ||
      Boolean(answer.uncertainty?.some((u) => hasNonBlankText(u)))
    )
  }
  return false
}

function presentQuestionWithIndexes(
  ctx: ReadScope | undefined,
  q: QuestionRecord,
  readable: boolean,
  segById: SegmentLookup<TranscriptSegment> | null,
  pageIdx: PageIndexEntry | null,
): PresentedQuestion {
  const pending = !!ctx?.awaitingRefresh?.(q.id)
  const sameMeeting = readable && !!ctx?.meetingId && q.meeting_id === ctx.meetingId && !!q.id &&
    positive(q.version) && positive(q.generation)
  const failure = !!(q.error || q.error_details || q.failure)
  const stale = q.basis_stale || STALE_QUESTION_STATES.has(q.state)
  const working = isWorkingQuestion(q.state)
  const progress = sameMeeting && !pending && !stale && !failure && working &&
    q.progress?.generation === q.generation && q.progress?.version === q.version && matchesAttempt(q, q.progress)
    ? q.progress : undefined
  const terminal = TERMINAL_QUESTION_STATES.has(q.state)
  // resume_queued records a pause at meeting end. A later manual edit and
  // finish may retain it, unlike the active lease and automatic-query marker.
  const active = (q.stage !== undefined && ACTIVE_STAGE_STATES.has(q.stage)) ||
    q.lease_id || q.auto_query_pending ||
    isWorkingQuestion(q.stage) ||
    (q.progress && (!matchesAttempt(q, q.progress) || (q.progress.started_at && !q.progress.finished_at)))
  const eligible = !pending && !failure && !stale && !active
  let answer: QuestionResultPayload | null = null
  let invalid = !!stale
  const flat = !Object.hasOwn(q, 'result')
  if (sameMeeting && terminal && eligible && ctx && segById) {
    // Match the server's get("result", question): null is NOT absence.
    const result = flat ? q : q.result
    if (result && hasNonBlankText(result.answer) && matchesAttempt(q, result) &&
        !result.basis_stale && !result.error && !result.error_details && !result.failure &&
        (result.state === undefined || result.state === q.state) &&
        (!result.evidence_status || (q.state === 'insufficient') === (result.evidence_status === 'insufficient'))) {
      const refs = result.meeting_evidence
      if (refs !== undefined) {
        if (!Array.isArray(refs)) {
          invalid = true
        } else {
          for (let i = 0; i < refs.length; i++) {
            if (issueFast(ctx, q, 'meeting_evidence', refs[i], segById, pageIdx, true) !== '') {
              invalid = true
              break
            }
          }
        }
      }
      // A changed transcript dependency can invalidate the answer even when
      // that utterance was not quoted in the final text.
      if (!invalid && Array.isArray(q.source_refs)) {
        for (let i = 0; i < q.source_refs.length; i++) {
          if (issueFast(ctx, q, 'source_refs', q.source_refs[i], segById, pageIdx, true) !== '') {
            invalid = true
            break
          }
        }
      }
      if (!invalid && Array.isArray(q.transcript_dependencies)) {
        for (let i = 0; i < q.transcript_dependencies.length; i++) {
          if (issueFast(ctx, q, 'source_refs', q.transcript_dependencies[i], segById, pageIdx, true) !== '') {
            invalid = true
            break
          }
        }
      }
      if (!invalid) answer = result
    }
  }
  const state = pending ? 'outcome_unknown' : invalid && terminal ? 'needs_review' :
    (terminal && !answer) || LEGACY_DONE_STATES.has(q.state) ? 'outcome_unknown' : q.state
  const feishu = feishuPendingForQuestion(ctx, q)
  const shortAnswer = answer?.brief?.short_answer ?? answer?.short_answer
  const canCollapse =
    sameMeeting &&
    !pending &&
    !invalid &&
    !q.basis_stale &&
    q.origin === 'coordinator' &&
    q.request_kind === 'inferred' &&
    q.initial_request_kind === 'inferred' &&
    q.manual_requested === false &&
    q.priority === 0 &&
    COLLAPSIBLE_STATES.has(state) &&
    !isHighValueInferred(state, answer, shortAnswer) &&
    !q.feishu_review_required &&
    feishu.status === 'ok' &&
    !feishu.hasPendingJob
  return {
    answer,
    pending,
    readable: sameMeeting,
    state,
    invalid,
    progress,
    shortAnswer,
    evidenceStatus: q.state === 'insufficient' ? undefined : answer?.evidence_status,
    feishuPendingStatus: feishu.status,
    feishuPendingJobs: feishu.jobs,
    hasPendingJob: feishu.hasPendingJob,
    canCollapse,
  }
}

// A retry advances generation but retains both result and artifact_id. Never
// authorize individual fields independently, or mix payloads from two attempts.
export function questionPresentation(ctx: ReadScope | undefined, q: QuestionRecord): PresentedQuestion {
  const readable = !!ctx?.available && ctx.current(ctx.meetingId, ctx.authGeneration)
  const segById = readable && ctx ? getSegmentIndex(ctx.segments).byId : null
  const pageIdx = readable && ctx ? getPageIndex(ctx.page) : null
  return presentQuestionWithIndexes(ctx, q, readable, segById, pageIdx)
}

export function buildQuestionQueueView(
  ctx: ReadScope | undefined,
  questions: QuestionRecord[],
  filter: QuestionTabKey,
): QuestionQueueView {
  const current = selectCurrentQuestions(questions)
  const readable = !!ctx?.available && ctx.current(ctx.meetingId, ctx.authGeneration)
  const segById = readable && ctx ? getSegmentIndex(ctx.segments).byId : null
  const pageIdx = readable && ctx ? getPageIndex(ctx.page) : null
  const allRows: PresentedQuestionRow[] = new Array(current.length)
  const counts = { all: current.length, action: 0, working: 0, done: 0 }
  const filtered: PresentedQuestionRow[] = []
  const visible: PresentedQuestionRow[] = []
  const collapsed: PresentedQuestionRow[] = []
  let collapsedFailedCount = 0
  let collapsedNeedsQueryCount = 0
  let collapsedWorkingCount = 0
  let collapsedDoneCount = 0
  for (let i = 0; i < current.length; i++) {
    const q = current[i]
    const row: PresentedQuestionRow = {
      q,
      ...presentQuestionWithIndexes(ctx, q, readable, segById, pageIdx),
    }
    allRows[i] = row
    if (isActionableQuestion(row.state)) counts.action += 1
    if (isWorkingQuestion(row.state)) counts.working += 1
    if (NORMALIZED_DONE_STATES.has(row.state)) counts.done += 1
    if (!matchesQuestionTab(row.state, filter)) continue
    filtered.push(row)
    if (row.canCollapse) {
      collapsed.push(row)
      if (row.state === 'failed') collapsedFailedCount += 1
      if (row.state === 'needs_query') collapsedNeedsQueryCount += 1
      if (isWorkingQuestion(row.state)) collapsedWorkingCount += 1
      if (NORMALIZED_DONE_STATES.has(row.state)) collapsedDoneCount += 1
    } else {
      visible.push(row)
    }
  }
  return {
    allRows,
    counts,
    filtered,
    visible,
    collapsed,
    collapsedFailedCount,
    collapsedNeedsQueryCount,
    collapsedWorkingCount,
    collapsedDoneCount,
  }
}

export interface AutoExpandTriggers {
  sel: string
  search: string
}

export function computeAutoExpandTriggers(
  scopeKey: string,
  rows: PresentedQuestionRow[],
  selectedQuestionId: string | null,
  trimmedSearch: string,
): AutoExpandTriggers {
  const sel =
    selectedQuestionId && rows.some((row) => row.q.id === selectedQuestionId)
      ? `${scopeKey}:sel:${selectedQuestionId}`
      : ''
  const searchHits = trimmedSearch
    ? rows
        .filter((row) => matchesQuestionSearchNeedle(row, trimmedSearch))
        .map((row) => row.q.id)
        .join(',')
    : ''
  const search = searchHits ? `${scopeKey}:q:${trimmedSearch}:${searchHits}` : ''
  return { sel, search }
}

export function isAutoExpandActive(
  triggers: AutoExpandTriggers,
  dismissed: AutoExpandTriggers | undefined,
): boolean {
  return (
    (triggers.sel !== '' && dismissed?.sel !== triggers.sel) ||
    (triggers.search !== '' && dismissed?.search !== triggers.search)
  )
}

export function matchesQuestionSearchNeedle(row: PresentedQuestionRow, rawQuery: string): boolean {
  const needle = rawQuery.trim().toLowerCase()
  if (!needle) return false
  if (row.q.title?.toLowerCase().includes(needle)) return true
  if (row.shortAnswer?.toLowerCase().includes(needle)) return true
  return false
}

// Search pages identify candidate IDs only: titles and badges can change
// independently while the popover or the full search panel is open.
export function projectMeetingSearch(ctx: ReadScope, page: MeetingSearchResult, query: string, cards: QuestionRecord[]) {
  const currentCards = selectCurrentQuestions(cards)
  const candidates = new Map<string, QuestionRecord>()
  for (const card of currentCards) {
    if (card.meeting_id === ctx.meetingId || !candidates.has(card.id)) {
      candidates.set(card.id, card)
    }
  }
  const questions: QuestionRecord[] = []
  const needle = query.trim().toLowerCase()
  for (const hit of page.questions) {
    const card = candidates.get(hit.id)
    if (!card || (hit.meeting_id !== undefined && hit.meeting_id !== ctx.meetingId) ||
        (hit.version !== undefined && (!positive(hit.version) || hit.version > card.version)) ||
        (hit.generation !== undefined && (!positive(hit.generation) || hit.generation > card.generation!)) ||
        card.state === 'superseded' || !card.title?.toLowerCase().includes(needle)) continue
    const current = questionPresentation(ctx, card)
    if (!current.readable) continue
    candidates.delete(hit.id)
    questions.push({
      id: card.id,
      meeting_id: card.meeting_id,
      version: card.version,
      generation: card.generation,
      title: card.title,
      state: current.state,
      anchor_ref: card.anchor_ref,
      origin: card.origin,
      request_kind: card.request_kind,
      initial_request_kind: card.initial_request_kind,
      manual_requested: card.manual_requested,
      priority: card.priority,
      feishu_review_required: card.feishu_review_required,
    })
  }
  const remaining = Math.max(0, page.question_total - page.questions.length)
  return { ...page, questions, question_total: questions.length + remaining }
}

const QUESTION_GENERIC_STOPWORDS = new Set([
  '是否', '如何', '怎么', '什么', '哪些', '目前', '当前', '近期', '最新', '存在',
  '支持', '效果', '差异', '版本', '产品', '模型', '能力', '方案', '问题', '情况',
  '进行', '可以', '需要', '应该', '有没有', '以及', '还是', '不同', '通用', '具体',
  '相关', '主要', '这个', '那个', '怎么看', '对比', '区别', '使用', '方面', '部分',
  '影响', '变化', '调整', '优化', '思路', '环节', '阶段', '实现', '要求', '标准',
  '方法', '已经', '已发布', '可实验', '实验', '表现', '常见', '之间', '还需', '之后',
  'is', 'to', 'of', 'in', 'on', 'or', 'an', 'by', 'at', 'as', 'for', 'the', 'and',
  'how', 'can', 'are', 'its', 'was', 'not', 'with', 'from',
])

const QUESTION_STOPWORD_SPLIT_RE = new RegExp(
  [...QUESTION_GENERIC_STOPWORDS]
    .filter((w) => /[\u4e00-\u9fff]/.test(w))
    .sort((a, b) => b.length - a.length)
    .join('|'),
  'g',
)

function extractQuestionTerms(text: string): Array<{ key: string; display: string }> {
  const out: Array<{ key: string; display: string }> = []
  const seen = new Set<string>()
  const add = (raw: string) => {
    const trimmed = raw.trim()
    const key = trimmed.toLowerCase()
    if (key.length < 2 || QUESTION_GENERIC_STOPWORDS.has(key) || seen.has(key)) return
    seen.add(key)
    out.push({ key, display: trimmed })
  }

  for (const match of text.matchAll(/[A-Za-z][A-Za-z0-9._-]{1,}\s+[A-Za-z][A-Za-z0-9._-]{1,}/g)) {
    const parts = match[0].trim().split(/\s+/)
    if (parts.length === 2 && !QUESTION_GENERIC_STOPWORDS.has(parts[0].toLowerCase()) && !QUESTION_GENERIC_STOPWORDS.has(parts[1].toLowerCase())) {
      add(`${parts[0]} ${parts[1]}`)
    }
  }
  for (const match of text.matchAll(/[A-Za-z0-9][A-Za-z0-9._-]{1,}/g)) {
    add(match[0])
  }
  for (const match of text.matchAll(/[\u4e00-\u9fff]{2,}/g)) {
    const chunk = match[0]
    for (const part of chunk.split(QUESTION_STOPWORD_SPLIT_RE)) {
      const clean = part.replace(/^[的了和与及在对向把被从给让按就也都还再只更最]+|[的了和与及类版中上下前后等]+$/g, '')
      if (clean.length >= 2) add(clean)
    }
  }
  return out
}

type QuestionTermCacheEntry = {
  tokens: Set<string>
  titleTerms: Array<{ key: string; display: string }>
}

const MAX_QUESTION_TERM_CACHE = 4096
const questionTermCache = new Map<string, QuestionTermCacheEntry>()
let questionTermCacheHits = 0
let questionTermCacheMisses = 0

export function getQuestionTermCacheStats(): { hits: number; misses: number; size: number; maxSize: number } {
  return {
    hits: questionTermCacheHits,
    misses: questionTermCacheMisses,
    size: questionTermCache.size,
    maxSize: MAX_QUESTION_TERM_CACHE,
  }
}

export function clearQuestionTermCache(): void {
  questionTermCache.clear()
  questionTermCacheHits = 0
  questionTermCacheMisses = 0
}

function getQuestionTermEntry(q: QuestionRecord): QuestionTermCacheEntry {
  const title = q.title ?? ''
  const originalTitle = q.original_title ?? ''
  const cacheKey = `${originalTitle}\0${title}`
  const cached = questionTermCache.get(cacheKey)
  if (cached) {
    questionTermCacheHits += 1
    // Refresh LRU recency in O(1)
    questionTermCache.delete(cacheKey)
    questionTermCache.set(cacheKey, cached)
    return cached
  }
  questionTermCacheMisses += 1
  const titleTerms = extractQuestionTerms(title)
  const combined = originalTitle ? `${originalTitle} ${title}` : title
  const tokens = new Set<string>()
  const items = originalTitle ? extractQuestionTerms(combined) : titleTerms
  for (const item of items) {
    tokens.add(item.key)
  }
  const entry: QuestionTermCacheEntry = {
    tokens,
    titleTerms,
  }
  if (questionTermCache.size >= MAX_QUESTION_TERM_CACHE) {
    const oldestKey = questionTermCache.keys().next().value
    if (oldestKey !== undefined) {
      questionTermCache.delete(oldestKey)
    }
  }
  questionTermCache.set(cacheKey, entry)
  return entry
}

function questionTermTokens(q: QuestionRecord): Set<string> {
  return getQuestionTermEntry(q).tokens
}

function hasSharedTerm(a: Set<string>, b: Set<string>): boolean {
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

export interface QuestionDisplayCluster {
  id: string
  topicLabel: string
  rows: PresentedQuestionRow[]
}

function resolveClusterTopicLabel(rows: PresentedQuestionRow[]): string {
  const counts = new Map<string, { count: number; display: string }>()
  for (const row of rows) {
    const perRow = new Map<string, string>()
    for (const item of getQuestionTermEntry(row.q).titleTerms) {
      if (!perRow.has(item.key)) perRow.set(item.key, item.display)
    }
    for (const [key, display] of perRow) {
      const prev = counts.get(key)
      if (prev) {
        prev.count += 1
      } else {
        counts.set(key, { count: 1, display })
      }
    }
  }
  const ranked = [...counts.entries()]
    .filter(([, meta]) => meta.count >= 2)
    .sort((a, b) => {
      const aPhrase = a[0].includes(' ') ? 1 : 0
      const bPhrase = b[0].includes(' ') ? 1 : 0
      if (b[1].count !== a[1].count) return b[1].count - a[1].count
      if (bPhrase !== aPhrase) return bPhrase - aPhrase
      return b[0].length - a[0].length
    })
  const best = ranked[0]?.[1].display
  if (!best) return '同段连续追问'
  return best.length > 14 ? `${best.slice(0, 14)}…` : best
}

interface TimeBucketRange {
  min: number
  max: number
}

interface ClusterTermMeta {
  timeBuckets180: Map<number, TimeBucketRange>
  segIndices: Set<number>
}

interface ActiveClusterIndex {
  meetingId: string
  eligible: boolean
  rows: PresentedQuestionRow[]
  segIds: Set<string>
  segIdxTimeBuckets60: Map<number, Map<number, TimeBucketRange>>
  termMeta: Map<string, ClusterTermMeta>
  pendingTrigramTokens: string[]
  byAnchor3: Map<string, Set<string>>
  byTrigram: Map<string, Set<string>>
}

interface PreparedClusterRow {
  row: PresentedQuestionRow
  meetingId: string
  eligible: boolean
  segIds: string[]
  segIndices: number[]
  createdAt: number | null
  tokens: Set<string>
}

function addTimeBucket(buckets: Map<number, TimeBucketRange>, time: number, windowSec: number) {
  const b = Math.floor(time / windowSec)
  const existing = buckets.get(b)
  if (existing) {
    if (time < existing.min) existing.min = time
    if (time > existing.max) existing.max = time
  } else {
    buckets.set(b, { min: time, max: time })
  }
}

function hasTimeWithin(buckets: Map<number, TimeBucketRange>, time: number, windowSec: number): boolean {
  if (buckets.size === 0) return false
  const b = Math.floor(time / windowSec)
  if (buckets.has(b)) return true
  const prev = buckets.get(b - 1)
  if (prev && time - prev.max <= windowSec) return true
  const next = buckets.get(b + 1)
  if (next && next.min - time <= windowSec) return true
  return false
}

function hasNearSegIndex(set: Set<number>, segIndices: number[]): boolean {
  if (set.size === 0 || segIndices.length === 0) return false
  for (let i = 0; i < segIndices.length; i++) {
    const idx = segIndices[i]
    for (let d = -6; d <= 6; d++) {
      if (set.has(idx + d)) return true
    }
  }
  return false
}

function prepareClusterRow(
  row: PresentedQuestionRow,
  segIndexById: SegmentLookup<number>,
): PreparedClusterRow {
  const q = row.q
  const meetingId = q.meeting_id || ''
  const eligible = Boolean(meetingId) && q.state !== 'cancelled' && q.state !== 'superseded'
  const segIds: string[] = []
  const segIndices: number[] = []
  if (eligible && q.source_refs && q.source_refs.length > 0) {
    const seenSeg = new Set<string>()
    const seenIdx = new Set<number>()
    for (let i = 0; i < q.source_refs.length; i++) {
      const sid = q.source_refs[i]?.segment_id
      if (!sid || seenSeg.has(sid)) continue
      seenSeg.add(sid)
      segIds.push(sid)
      const idx = segIndexById.get(sid)
      if (idx !== undefined && !seenIdx.has(idx)) {
        seenIdx.add(idx)
        segIndices.push(idx)
      }
    }
  }
  const createdAt =
    typeof q.created_at === 'number' && Number.isFinite(q.created_at) ? q.created_at : null
  const tokens = eligible ? questionTermTokens(q) : new Set<string>()
  return { row, meetingId, eligible, segIds, segIndices, createdAt, tokens }
}

function flushPendingTrigrams(cluster: ActiveClusterIndex) {
  const pending = cluster.pendingTrigramTokens
  if (pending.length === 0) return
  for (let i = 0; i < pending.length; i++) {
    const token = pending[i]
    let bestAnchor = token.slice(0, 3)
    let bestAnchorSize = cluster.byAnchor3.get(bestAnchor)?.size ?? 0
    for (let p = 0; p <= token.length - 3; p++) {
      const tri = token.slice(p, p + 3)
      let triSet = cluster.byTrigram.get(tri)
      if (!triSet) {
        triSet = new Set<string>()
        cluster.byTrigram.set(tri, triSet)
      }
      triSet.add(token)

      if (bestAnchorSize > 0) {
        const anchorSize = cluster.byAnchor3.get(tri)?.size ?? 0
        if (anchorSize < bestAnchorSize) {
          bestAnchor = tri
          bestAnchorSize = anchorSize
        }
      }
    }
    let anchorSet = cluster.byAnchor3.get(bestAnchor)
    if (!anchorSet) {
      anchorSet = new Set<string>()
      cluster.byAnchor3.set(bestAnchor, anchorSet)
    }
    anchorSet.add(token)
  }
  pending.length = 0
}

function addPreparedRowToCluster(cluster: ActiveClusterIndex, item: PreparedClusterRow) {
  cluster.rows.push(item.row)
  if (!cluster.eligible) return
  for (let i = 0; i < item.segIds.length; i++) {
    cluster.segIds.add(item.segIds[i])
  }
  if (item.createdAt !== null) {
    for (let i = 0; i < item.segIndices.length; i++) {
      const idx = item.segIndices[i]
      let buckets = cluster.segIdxTimeBuckets60.get(idx)
      if (!buckets) {
        buckets = new Map<number, TimeBucketRange>()
        cluster.segIdxTimeBuckets60.set(idx, buckets)
      }
      addTimeBucket(buckets, item.createdAt, 60)
    }
  }
  for (const token of item.tokens) {
    let meta = cluster.termMeta.get(token)
    if (!meta) {
      meta = { timeBuckets180: new Map(), segIndices: new Set() }
      cluster.termMeta.set(token, meta)
      if (token.length >= 3) {
        cluster.pendingTrigramTokens.push(token)
      }
    }
    if (item.createdAt !== null) {
      addTimeBucket(meta.timeBuckets180, item.createdAt, 180)
    }
    for (let i = 0; i < item.segIndices.length; i++) {
      meta.segIndices.add(item.segIndices[i])
    }
  }
}

function matchesTermMeta(meta: ClusterTermMeta, item: PreparedClusterRow): boolean {
  if (item.createdAt !== null && hasTimeWithin(meta.timeBuckets180, item.createdAt, 180)) {
    return true
  }
  return hasNearSegIndex(meta.segIndices, item.segIndices)
}

function preparedRowJoinsCluster(cluster: ActiveClusterIndex, item: PreparedClusterRow): boolean {
  if (!cluster.eligible || !item.eligible || cluster.meetingId !== item.meetingId) {
    return false
  }
  // 1. sharesSegment: O(|segIds|)
  for (let i = 0; i < item.segIds.length; i++) {
    if (cluster.segIds.has(item.segIds[i])) return true
  }
  // 2. nearSegments && timeDelta <= 60: O(|segIndices|)
  if (item.createdAt !== null && item.segIndices.length > 0 && cluster.segIdxTimeBuckets60.size > 0) {
    for (let i = 0; i < item.segIndices.length; i++) {
      const idx = item.segIndices[i]
      for (let d = -6; d <= 6; d++) {
        const buckets = cluster.segIdxTimeBuckets60.get(idx + d)
        if (buckets && hasTimeWithin(buckets, item.createdAt, 60)) {
          return true
        }
      }
    }
  }
  // 3. sharesTerm && (closeInTime || nearSegments):
  //    Pass 1 checks all O(1) exact token matches first; Pass 2 runs trigram substring lookups
  //    only when no exact token matched, using rarest-trigram pruning to avoid prefix collisions.
  if (item.tokens.size > 0 && cluster.termMeta.size > 0 && (item.createdAt !== null || item.segIndices.length > 0)) {
    for (const token of item.tokens) {
      const exactMeta = cluster.termMeta.get(token)
      if (exactMeta && matchesTermMeta(exactMeta, item)) {
        return true
      }
    }
    flushPendingTrigrams(cluster)
    let checkedTokens: Set<string> | null = null
    for (const token of item.tokens) {
      if (token.length < 3) continue
      // Substring direction A: existing token `u` contains `token` => `u` contains EVERY trigram of `token`.
      // Pick the rarest trigram of `token` in `byTrigram`; if any trigram is absent, 0 candidates exist.
      let rarestSuperSet: Set<string> | undefined
      let missingTrigram = false
      for (let p = 0; p <= token.length - 3; p++) {
        const set = cluster.byTrigram.get(token.slice(p, p + 3))
        if (!set) {
          missingTrigram = true
          break
        }
        if (!rarestSuperSet || set.size < rarestSuperSet.size) {
          rarestSuperSet = set
          if (set.size <= 1) break
        }
      }
      if (!missingTrigram && rarestSuperSet) {
        for (const u of rarestSuperSet) {
          if (u === token || u.length < token.length) continue
          if (checkedTokens?.has(u)) continue
          if (u.includes(token)) {
            const meta = cluster.termMeta.get(u)
            if (meta && matchesTermMeta(meta, item)) return true
            if (!checkedTokens) checkedTokens = new Set<string>()
            checkedTokens.add(u)
          }
        }
      }
      // Substring direction B: `token` contains existing token `u` => `u`'s chosen anchor trigram is in `token`.
      for (let p = 0; p <= token.length - 3; p++) {
        const subCandidates = cluster.byAnchor3.get(token.slice(p, p + 3))
        if (!subCandidates) continue
        for (const u of subCandidates) {
          if (u === token || u.length > token.length) continue
          if (checkedTokens?.has(u)) continue
          if (token.includes(u)) {
            const meta = cluster.termMeta.get(u)
            if (meta && matchesTermMeta(meta, item)) return true
            if (!checkedTokens) checkedTokens = new Set<string>()
            checkedTokens.add(u)
          }
        }
      }
    }
  }
  return false
}

/**
 * Group contiguous or burst sibling questions on the same selection/discussion
 * topic so multi-card bursts stay scannable while preserving every card's
 * independent evidence and controls.
 */
export function groupPresentedQuestionClusters(
  rows: PresentedQuestionRow[],
  segments: TranscriptSegment[] = [],
): QuestionDisplayCluster[] {
  if (rows.length <= 1) {
    return rows.map((row) => ({ id: row.q.id, topicLabel: '', rows: [row] }))
  }
  const segIndexById = getSegmentIndex(segments).indexById
  const clusters: ActiveClusterIndex[] = []

  for (let i = 0; i < rows.length; i++) {
    const prepared = prepareClusterRow(rows[i], segIndexById)
    const prev = clusters[clusters.length - 1]
    if (prev !== undefined && preparedRowJoinsCluster(prev, prepared)) {
      addPreparedRowToCluster(prev, prepared)
    } else {
      const nextCluster: ActiveClusterIndex = {
        meetingId: prepared.meetingId,
        eligible: prepared.eligible,
        rows: [],
        segIds: new Set(),
        segIdxTimeBuckets60: new Map(),
        termMeta: new Map(),
        pendingTrigramTokens: [],
        byAnchor3: new Map(),
        byTrigram: new Map(),
      }
      addPreparedRowToCluster(nextCluster, prepared)
      clusters.push(nextCluster)
    }
  }

  return clusters.map((cluster) => ({
    id: cluster.rows[0].q.id,
    topicLabel: cluster.rows.length >= 2 ? resolveClusterTopicLabel(cluster.rows) : '',
    rows: cluster.rows,
  }))
}

/**
 * Find non-cancelled sibling questions from the same discussion span so users
 * who corrected a misheard model/term on one card can review or recheck related
 * cards without auto-deleting any question.
 */
export function findRelatedDiscussionQuestions(
  questions: QuestionRecord[],
  target: QuestionRecord | null | undefined,
  segments: TranscriptSegment[] = [],
): QuestionRecord[] {
  if (!target?.id || !target.meeting_id) return []
  const current = selectCurrentQuestions(questions)
  const targetSegIds = new Set((target.source_refs ?? []).map((r) => r.segment_id).filter(Boolean))
  const segIndexById = getSegmentIndex(segments).indexById
  const targetIndices = [...targetSegIds]
    .map((id) => segIndexById.get(id))
    .filter((idx): idx is number => idx !== undefined)
  let targetTokens: Set<string> | null = null
  const targetCreated = typeof target.created_at === 'number' ? target.created_at : null

  const scored: Array<{ q: QuestionRecord; priority: number; distance: number }> = []
  for (const q of current) {
    if (q.id === target.id || q.meeting_id !== target.meeting_id) continue
    if (q.state === 'cancelled' || q.state === 'superseded') continue
    const qSegIds = (q.source_refs ?? []).map((r) => r.segment_id).filter(Boolean)
    const sharesSegment = qSegIds.some((id) => targetSegIds.has(id))
    let nearSegments = false
    if (!sharesSegment && targetIndices.length > 0) {
      for (const sid of qSegIds) {
        const idx = segIndexById.get(sid)
        if (idx !== undefined && targetIndices.some((tIdx) => Math.abs(tIdx - idx) <= 6)) {
          nearSegments = true
          break
        }
      }
    }
    const timeDelta =
      targetCreated !== null && typeof q.created_at === 'number'
        ? Math.abs(q.created_at - targetCreated)
        : Number.POSITIVE_INFINITY
    const closeInTime = timeDelta <= 180
    if (!sharesSegment && !nearSegments && !closeInTime) {
      continue
    }
    if (!sharesSegment && !(nearSegments && closeInTime)) {
      if (targetTokens === null) targetTokens = questionTermTokens(target)
      if (!hasSharedTerm(targetTokens, questionTermTokens(q))) {
        continue
      }
    }
    const needsAttention = ['insufficient', 'needs_query', 'failed'].includes(q.state)
    const priority = (needsAttention ? 0 : 1) * 10 + (sharesSegment ? 0 : nearSegments ? 1 : 2)
    scored.push({ q, priority, distance: Number.isFinite(timeDelta) ? timeDelta : 9999 })
  }
  scored.sort((a, b) => a.priority - b.priority || a.distance - b.distance)
  return scored.slice(0, 6).map((item) => item.q)
}

export function hasActiveSummaryTermCorrection(
  question: Pick<
    QuestionRecord,
    'state' | 'version' | 'basis_stale' | 'source_refs' | 'summary_term_correction'
  > | null | undefined,
  normalizedState?: string,
): boolean {
  if (!question) return false
  const effectiveState = normalizedState ?? question.state
  if (effectiveState === 'cancelled' || effectiveState === 'superseded') return false
  if (question.basis_stale) return false
  if (!Array.isArray(question.source_refs) || question.source_refs.length === 0) return false
  const tc = question.summary_term_correction
  return Boolean(
    tc &&
      tc.enabled === true &&
      typeof tc.version === 'number' &&
      tc.version === question.version,
  )
}

export function countOtherActiveSummaryTermCorrections(
  questions: readonly QuestionRecord[],
  excludeQuestionId?: string | null,
): number {
  return questions.filter(
    (item) => item.id !== excludeQuestionId && hasActiveSummaryTermCorrection(item),
  ).length
}

// Scope the whole reader, including pending responses and focus handles. Revisions
// can change independently of question.version, even on an automatic correction.
export function evidenceScope(ctx: EvidenceContext | undefined, q: QuestionRecord) {
  const { answer, pending, state, readable } = questionPresentation(ctx, q)
  const pins = [answer?.meeting_evidence, q.source_refs].flatMap(list =>
    Array.isArray(list) ? list.map(ref => ref && ctx ? loaded(ctx, ref) : null) : [])
  return JSON.stringify([ctx?.meetingId, ctx?.authGeneration, readable, pending, state, !!answer, ctx?.page?.revision_epoch,
    ctx?.page?.retracted_ids, q.meeting_id, q.id, q.version, q.generation, q.state, q.basis_stale,
    answer?.meeting_evidence, q.source_refs, q.anchor_ref, pins])
}
