import type { createApiClient } from '../../lib/api'
import type { MeetingSearchResult, MeetingSnapshot, QuestionRecord, QuestionResultPayload, TranscriptReference, TranscriptSegment } from '../../lib/types'
import { isWorkingQuestion } from '../../lib/format'

export type EvidenceContext = {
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
}

type ReadScope = Omit<EvidenceContext, 'api' | 'revealTranscript' | 'accessDenied'>

export type Kind = 'meeting_evidence' | 'source_refs'
function positive(value: unknown) {
  return typeof value === 'number' && Number.isSafeInteger(value) && value > 0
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

function matchesAttempt(q: QuestionRecord, data: Record<string, unknown>) {
  return (data.meeting_id === undefined || data.meeting_id === q.meeting_id) &&
    (data.question_id === undefined || data.question_id === q.id) &&
    (data.version === undefined || data.version === q.version) &&
    (data.question_version === undefined || data.question_version === q.version) &&
    (data.generation === undefined || data.generation === q.generation) &&
    (data.question_generation === undefined || data.question_generation === q.generation)
}

// A retry advances generation but retains both result and artifact_id. Never
// authorize individual fields independently, or mix payloads from two attempts.
export function questionPresentation(ctx: ReadScope | undefined, q: QuestionRecord) {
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
  return {
    answer, pending, readable: sameMeeting, state, invalid, progress,
    shortAnswer: answer?.brief?.short_answer ?? answer?.short_answer,
    evidenceStatus: q.state === 'insufficient' ? undefined : answer?.evidence_status,
  }
}

// Search pages identify candidate IDs only: titles and badges can change
// independently while the popover or the full search panel is open.
export function projectMeetingSearch(ctx: ReadScope, page: MeetingSearchResult, query: string, cards: QuestionRecord[]) {
  const candidates = new Map(cards.map(card => [card.id, card]))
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
    questions.push({ id: card.id, version: card.version, title: card.title, state: current.state })
  }
  const remaining = Math.max(0, page.question_total - page.questions.length)
  return { ...page, questions, question_total: questions.length + remaining }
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
