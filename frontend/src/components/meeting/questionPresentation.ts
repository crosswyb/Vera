import type { createApiClient } from '../../lib/api'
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
  revealTranscript: () => void
  feishuPendingStatus?: FeishuPendingStatus
  feishuPendingByQuestion?: Record<string, FeishuPendingJob[]>
}

export type ReadScope = Omit<EvidenceContext, 'api' | 'revealTranscript' | 'accessDenied'>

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

/**
 * Deduplicate question records by (meeting_id, question_id), keeping only the
 * current highest (version, generation) so older attempts never overwrite newer ones.
 */
export function selectCurrentQuestions(questions: QuestionRecord[]): QuestionRecord[] {
  const order: string[] = []
  const byKey = new Map<string, QuestionRecord>()
  for (let i = 0; i < questions.length; i++) {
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
  return order.map((key) => byKey.get(key)!)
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

export function loaded(ctx: ReadScope, ref: TranscriptReference) {
  return ctx.segments.find(s => s.segment_id === ref.segment_id)
}

export function issue(ctx: ReadScope | undefined, q: QuestionRecord, kind: Kind, ref: TranscriptReference) {
  if (!ctx || !ctx.available || !ctx.current(ctx.meetingId, ctx.authGeneration) || q.meeting_id !== ctx.meetingId || !q.id ||
      (ref?.meeting_id !== undefined && ref.meeting_id !== ctx.meetingId)) return '无法确认本场归属'
  if (q.basis_stale || ['superseded', 'needs_review'].includes(q.state)) return '依据已失效'
  if (!positive(q.version) || !positive(q.generation) || !positive(ref?.revision) ||
      typeof ref?.segment_id !== 'string' || !ref.segment_id.trim() ||
      !Number.isSafeInteger(ctx.page?.revision_epoch)) return '缺少可靠版本'
  if ((kind === 'meeting_evidence' || 'quote' in ref) &&
      (typeof ref.quote !== 'string' || !ref.quote.trim())) return '缺少有效引文'
  if (ctx.page?.retracted_ids?.includes(ref.segment_id)) return '原话已撤回'
  // Changes also cover segments outside the loaded page.
  if (ctx.page?.changes?.some(change => change.segment_id === ref.segment_id &&
      positive(change.revision) && change.revision! > ref.revision!)) return '原话已变化或无法确认'
  const segment = loaded(ctx, ref)
  if (!segment) return ''
  if (segment.meeting_id !== ctx.meetingId || segment.type !== 'transcript.final' ||
      segment.interim || segment.retracted || segment.revision !== ref.revision) return '原话已变化或无法确认'
  if (segment.transcript_disputed) return '原话存在争议'
  if (typeof segment.text !== 'string' || !segment.text.trim() || (ref.quote && !segment.text.includes(ref.quote))) return '引文与原话不符'
  return ''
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

// A retry advances generation but retains both result and artifact_id. Never
// authorize individual fields independently, or mix payloads from two attempts.
export function questionPresentation(ctx: ReadScope | undefined, q: QuestionRecord): PresentedQuestion {
  const pending = !!ctx?.awaitingRefresh?.(q.id)
  const readable = !!ctx?.available && ctx.current(ctx.meetingId, ctx.authGeneration)
  const sameMeeting = readable && !!ctx.meetingId && q.meeting_id === ctx.meetingId && !!q.id &&
    positive(q.version) && positive(q.generation)
  const failure = !!(q.error || q.error_details || q.failure)
  const stale = q.basis_stale || ['needs_review', 'superseded'].includes(q.state)
  const working = isWorkingQuestion(q.state)
  const progress = sameMeeting && !pending && !stale && !failure && working &&
    q.progress?.generation === q.generation && q.progress?.version === q.version && matchesAttempt(q, q.progress)
    ? q.progress : undefined
  const terminal = ['completed', 'insufficient'].includes(q.state)
  // resume_queued records a pause at meeting end. A later manual edit and
  // finish may retain it, unlike the active lease and automatic-query marker.
  const active = ['failed', 'outcome_unknown', 'cancelled', 'paused', 'needs_review', 'superseded'].includes(q.stage ?? '') ||
    q.lease_id || q.auto_query_pending ||
    isWorkingQuestion(q.stage) || q.stage === '等待研究' ||
    (q.progress && (!matchesAttempt(q, q.progress) || (q.progress.started_at && !q.progress.finished_at)))
  const eligible = !pending && !failure && !stale && !active
  let answer: QuestionResultPayload | null = null
  let invalid = !!stale
  const flat = !Object.hasOwn(q, 'result')
  if (sameMeeting && terminal && eligible) {
    // Match the server's get("result", question): null is NOT absence.
    const result = flat ? q : q.result
    if (result && typeof result.answer === 'string' && result.answer.trim() && matchesAttempt(q, result) &&
        !result.basis_stale && !result.error && !result.error_details && !result.failure &&
        (result.state === undefined || result.state === q.state) &&
        (!result.evidence_status || (q.state === 'insufficient') === (result.evidence_status === 'insufficient'))) {
      const refs = result.meeting_evidence
      invalid = refs !== undefined && (!Array.isArray(refs) ||
        refs.some(ref => issue(ctx, q, 'meeting_evidence', ref) !== ''))
      // A changed transcript dependency can invalidate the answer even when
      // that utterance was not quoted in the final text.
      for (const list of [q.source_refs, q.transcript_dependencies]) {
        if (Array.isArray(list) && list.some(ref => issue(ctx, q, 'source_refs', ref))) invalid = true
      }
      if (!invalid) answer = result
    }
  }
  const state = pending ? 'outcome_unknown' : invalid && terminal ? 'needs_review' :
    (terminal && !answer) || ['answered', 'done'].includes(q.state) ? 'outcome_unknown' : q.state
  const feishu = feishuPendingForQuestion(ctx, q)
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
    shortAnswer: answer?.brief?.short_answer ?? answer?.short_answer,
    evidenceStatus: q.state === 'insufficient' ? undefined : answer?.evidence_status,
    feishuPendingStatus: feishu.status,
    feishuPendingJobs: feishu.jobs,
    hasPendingJob: feishu.hasPendingJob,
    canCollapse,
  }
}

export function buildQuestionQueueView(
  ctx: ReadScope | undefined,
  questions: QuestionRecord[],
  filter: QuestionTabKey,
): QuestionQueueView {
  const current = selectCurrentQuestions(questions)
  const allRows: PresentedQuestionRow[] = current.map((q) => ({ q, ...questionPresentation(ctx, q) }))
  const counts = {
    all: allRows.length,
    action: allRows.filter((row) => matchesQuestionTab(row.state, 'action')).length,
    working: allRows.filter((row) => matchesQuestionTab(row.state, 'working')).length,
    done: allRows.filter((row) => matchesQuestionTab(row.state, 'done')).length,
  }
  const filtered = allRows.filter((row) => matchesQuestionTab(row.state, filter))
  const visible: PresentedQuestionRow[] = []
  const collapsed: PresentedQuestionRow[] = []
  let collapsedFailedCount = 0
  let collapsedNeedsQueryCount = 0
  let collapsedWorkingCount = 0
  let collapsedDoneCount = 0
  for (const row of filtered) {
    if (row.canCollapse) {
      collapsed.push(row)
      if (row.state === 'failed') collapsedFailedCount += 1
      if (row.state === 'needs_query') collapsedNeedsQueryCount += 1
      if (matchesQuestionTab(row.state, 'working')) collapsedWorkingCount += 1
      if (matchesQuestionTab(row.state, 'done')) collapsedDoneCount += 1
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

function questionTermTokens(q: QuestionRecord): Set<string> {
  const combined = `${q.original_title ?? ''} ${q.title ?? ''}`
  const tokens = new Set<string>()
  for (const item of extractQuestionTerms(combined)) {
    tokens.add(item.key)
  }
  return tokens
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
    for (const item of extractQuestionTerms(row.q.title ?? '')) {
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

function questionsClusterRelated(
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
  const sharesTerm = hasSharedTerm(tokensA, tokensB)
  if (sharesSegment) return true
  if (sharesTerm && (closeInTime || nearSegments)) return true
  if (nearSegments && timeDelta <= 60) return true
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
  const segIndexById = new Map<string, number>()
  for (let i = 0; i < segments.length; i++) {
    const sid = segments[i]?.segment_id
    if (sid) segIndexById.set(sid, i)
  }
  const tokensByRow = rows.map((row) => questionTermTokens(row.q))
  const clusters: Array<{ rows: PresentedQuestionRow[]; tokenSets: Set<string>[] }> = []

  for (let i = 0; i < rows.length; i++) {
    const row = rows[i]
    const tokens = tokensByRow[i]
    const prev = clusters[clusters.length - 1]
    const joinsPrev =
      prev !== undefined &&
      prev.rows.some((member, idx) =>
        questionsClusterRelated(member.q, row.q, prev.tokenSets[idx], tokens, segIndexById),
      )
    if (joinsPrev) {
      prev.rows.push(row)
      prev.tokenSets.push(tokens)
    } else {
      clusters.push({ rows: [row], tokenSets: [tokens] })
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
  const segIndexById = new Map<string, number>()
  for (let i = 0; i < segments.length; i++) {
    const sid = segments[i]?.segment_id
    if (sid) segIndexById.set(sid, i)
  }
  const targetIndices = [...targetSegIds]
    .map((id) => segIndexById.get(id))
    .filter((idx): idx is number => idx !== undefined)
  const targetTokens = questionTermTokens(target)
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
    const sharesTerm = hasSharedTerm(targetTokens, questionTermTokens(q))
    if (!sharesSegment && !(nearSegments && (closeInTime || sharesTerm)) && !(closeInTime && sharesTerm)) {
      continue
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
