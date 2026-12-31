import { memo, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react'
import { MoreHorizontal, Search } from 'lucide-react'
import { GlassDropdownMenu, GlassDropdownMenuContent, GlassDropdownMenuItem, GlassDropdownMenuTrigger } from '../liquid-glass/glass-dropdown-menu'
import { MinutesSheet } from './MinutesSheet'
import { MinutesReading, ReviewTopics, type Reading } from './MinutesReading'
import { MinutesDraft, type Draft, type MinutesEdits } from './MinutesDraft'
import { MinuteLocalAttachment } from './MinuteLocalAttachment'
import {
  MinutesSyncMemoryBanner,
  PrivateContinuityDelta,
  type MinutesSyncMemoryPreview,
  type PrivateContinuityDeltaProps,
} from './continuity'
import type { MinutesSyncMemoryCorrectionResponse } from '../../lib/memoryV31Types'
import { LazyDetails } from '../common/LazyDetails'
import { createDraft } from '../../lib/viewDraft'
import { useVirtualWindow } from '../../hooks/useVirtualWindow'
import { findScrollableAncestor } from '../../lib/scrollAncestor'
import { ApiError } from '../../lib/api'
import { meetingDurationText } from '../../lib/format'
import type { LocalApi } from './LocalMeetingMaterials'

const primarySections = {
  focus: '全场重点',
  actions: '全部工作',
  decisions: '决定',
  discussion: '讨论',
  questions: '未决',
  sources: '原话',
  materials: '资料',
} as const

const secondarySections = {
  overview: '概述',
  verification: '查证',
  positions: '各方观点',
  needs: '需求',
  definition: '定义',
  principle: '原则与限制',
  method: '方法与步骤',
} as const

const sections = { ...primarySections, ...secondarySections } as const
type Section = keyof typeof sections

const filters = {
  all: '全部',
  mine: '与我相关',
  initiated: '我发起',
  team: '团队',
  pending_review: '待确认',
  history: '历史',
}

const roleNames: Record<string, string> = {
  assigned: '被指派',
  accepted: '认领',
  lead: '牵头',
  assist: '协助',
  speaker: '发言人',
  assigner: '指派人',
  recipient: '接收方',
  team: '团队',
}

const labels: Record<string, string> = {
  ...roleNames,
  question: '问题',
  limitation: '适用限制',
  evidence: '核验依据',
  quantity: '数量',
  polarity: '肯定或否定',
  condition: '前提',
  scope: '范围',
  reason: '理由',
  rationale: '理由',
  exclusion: '排除',
  due: '期限',
  dueRaw: '原始期限',
  deliverable: '交付物',
  sequence: '执行顺序',
  subject: '主体',
  prior: '原要求',
  response: '回应',
  initiated: '发起人',
  correction: '纠正',
  order: '顺序',
  evidence_date: '证据日期',
  limits: '局限',
  discussion: '讨论',
  definition: '定义',
  principle: '原则',
  method: '方法',
  decision: '决定',
  action: '工作',
  need: '需求',
  position: '观点',
  verification: '查证',
  material: '资料',
  count: '独立出现次数',
  status: '状态',
  support: '支持',
  counter: '反证',
  revision: '修正',
  qualified: '限定',
  changes: '修正',
  repeat: '再次强调',
  reported: '转述',
  direct: '直接陈述',
  contradicts: '反证',
  qualification: '限定',
  quote: '原话',
  previous: '原条件',
  current: '现行要求',
  text: '事实表述',
}

const states: Record<string, string> = {
  ready: '已就绪',
  complete: '已完成',
  completed: '已完成',
  visible: '可查看',
  budget_paused: '上次整理已暂停',
  cost_paused: '上次整理已暂停',
  paused_budget: '上次整理已暂停',
  local_only: '仅有本机资料',
  stated: '已陈述',
  conditional: '附条件',
  superseded: '已被修订',
  disputed: '有分歧',
  outcome_unknown: '送达未确认',
  processing: '处理中',
  done: '已完成',
  pending: '待处理',
  idle: '待生成',
  none: '未生成',
  missing: '未生成',
  disabled: '未启用',
  queued: '已排队',
  running: '整理中',
  building: '整理中',
  failed: '整理未完成',
  partial: '部分完成',
  unknown: '结果待核',
  waiting_response: '送达未确认',
  decided: '已决定',
  assigned: '已指派',
  accepted: '已认领',
  cancelled: '已撤销',
  canceled: '已撤销',
  proposed: '提议待定',
  needs_review: '待核',
  open: '未决',
  active: '当前有效',
  confirmed: '已确认',
  historical: '历史状态',
  draft: '草稿',
  stale: '原文已变更',
}

export interface MinuteSource {
  segment_id: string
  revision?: number
  quote?: string
  start_ms?: number
  relation?: string
  confirmed_speaker?: string
  disputed?: boolean
}

export interface FieldRevisionRecord {
  event_id?: string
  field?: string
  original_value?: unknown
  revised_value?: unknown
  source?: string
  source_label?: string
  original_source_refs?: MinuteSource[]
}

export interface MinuteItem {
  topic?: string
  basis_stale?: boolean
  field_revisions?: Record<string, FieldRevisionRecord>
  requires_rebind?: boolean
  ancestor_options?: { id: string; text: string; scope?: string; deliverable?: string }[]
  local_material_only?: boolean
  document_locator?: { doc_id: string; chunk_id: string }
  display_text?: string
  id: string
  kind: string
  text: string
  status?: string
  mentions?: number
  mention_sources?: MinuteSource[]
  related?: string
  replaces?: string
  possible_predecessors?: string[]
  verified_sources?: { title?: string; url: string; retrieved_at: string }[]
  field_sources?: Record<string, MinuteSource[]>
  variants?: Record<string, { value: string; source_refs: MinuteSource[] }[]>
  variant_decisions?: Record<string, unknown>
  revisions?: { id: string; field: string }[]
  source_refs?: MinuteSource[]
  fields?: Record<string, unknown>
  roles?: Record<string, unknown>
}

const progressLabels = {
  overview: '正在整理正文',
  extract: '1/4 提取发言',
  review: '2/4 复读查漏',
  audit: '3/4 逐项核对',
  threads: '4/4 核对变更与撤回',
}

type DraftScope = { version: string; recipient: string } & (
  | { restricted: false }
  | { restricted: true; local: boolean; needs_confirmation?: boolean; total: number; available: number }
)
type DraftChoice = 'authorized' | 'all' | 'direct'

interface Page {
  draft_scope?: DraftScope | null
  private_draft?: boolean
  draft_delivery?: { state: 'dispatched' | 'unknown'; recipient: string }
  mode?: 'draft' | 'verify'
  draft?: Draft
  draft_pages_done?: number
  meeting_id?: string
  title?: string
  reading?: Reading
  progress?: {
    generation: number
    phase?: keyof typeof progressLabels | null
    requests: number
    started_at?: number | null
    correcting?: boolean
  }
  stopped?: boolean
  basis_stale?: boolean
  basis_digest?: string
  generation_issue?: {
    code?: 'minutes_incomplete_slice' | 'minutes_cost_paused' | 'minutes_call_limit_insufficient' | 'minutes_scan_limit' | 'minutes_handshake_not_sent'
    message?: string
    phase?: string
    first_span?: number
    last_span?: number
    segment_id?: string
    revision?: number
    start_ms?: number
    end_ms?: number
  }
  read_only?: boolean
  transcript_gaps?: boolean
  file_state?: string
  enabled: boolean
  complete?: boolean
  revision: number
  run?: string
  total: number
  items: MinuteItem[]
  next_cursor?: string | null
  state?: string
  coverage?: Record<string, unknown>
}

interface Note {
  id: string
  text: string
  revision: number
  offset_ms?: number | null
}

function errorMessage(e: unknown) {
  return e instanceof Error ? e.message : '此操作未完成，请刷新后重试。'
}

function time(ms: number) {
  const sec = Math.floor(ms / 1000)
  return [Math.floor(sec / 3600), Math.floor(sec / 60) % 60, sec % 60]
    .map((n) => String(n).padStart(2, '0'))
    .join(':')
}

function readable(value: unknown): string {
  if (typeof value === 'number' || typeof value === 'boolean') return String(value)
  if (typeof value === 'string') return states[value] ?? value
  if (Array.isArray(value)) return value.map(readable).filter(Boolean).join('、')
  return ''
}

const editableRoleFields = new Set([
  'assigned',
  'accepted',
  'lead',
  'assist',
  'team',
  'initiated',
  'recipient',
])

function getFactFieldValue(f: MinuteItem, targetField: string, targetSourceIndex = ''): string {
  if (targetField === 'text') return typeof f.text === 'string' ? f.text : ''
  if (targetField === 'status') return typeof f.status === 'string' ? f.status : ''
  if (targetField === 'speaker') {
    if (targetSourceIndex === '') return ''
    const ref = f.source_refs?.[Number(targetSourceIndex)]
    return typeof ref?.confirmed_speaker === 'string' ? ref.confirmed_speaker : ''
  }
  const raw = editableRoleFields.has(targetField) ? f.roles?.[targetField] : f.fields?.[targetField]
  if (typeof raw === 'string') return raw
  if (typeof raw === 'number' || typeof raw === 'boolean') return String(raw)
  if (Array.isArray(raw)) {
    return raw
      .map((v) => (typeof v === 'string' ? v.trim() : typeof v === 'number' ? String(v) : ''))
      .filter(Boolean)
      .join('、')
  }
  return ''
}

function BasisStaleBadge() {
  return (
    <span className="inline-flex items-center rounded-full px-2.5 py-0.5 text-[11.5px] font-medium bg-[var(--warning-bg)] text-[var(--warning)] border border-[var(--warning-line)] shrink-0">
      原话依据已变更 · 待重核
    </span>
  )
}

interface MinutesProps {
  api: LocalApi
  meetingId: string
  meetingTitle?: string
  meetingTime?: string
  native: boolean
  forceReadOnly?: boolean
  onLocate: (id: string, revision?: number) => void
  onGenerationChanged?: () => void
  hasTranscript?: boolean
  legacySummary?: () => React.ReactNode
  edits?: MinutesEdits
  setupLabel?: string
  onEditingChange?: (editing: boolean) => void
  onDraftSaved?: () => void
  modelUnavailable?: boolean
  modelRecipient?: string
  onModelSetup?: () => void
  onFeedback?: () => void
  onRiskAudit?: () => void
  riskCount?: number
  onTranscript?: () => void
  generation?: number
  documentVersion?: string
  consumeBootPrefetch?: (path: string) => Promise<unknown> | null
  isEnded?: boolean
  isOwner?: boolean
  displayShared?: boolean
  localOnlyActive?: boolean
  onExitDisplayShared?: () => void
  onInspectContinuityQuotes?: PrivateContinuityDeltaProps['onInspectQuotes']
  onContinuityChanged?: () => void
  onNotify?: (msg: string, sharedMsg?: string) => void
}

type Mode = 'draft' | 'verify'
type Panel = Mode | 'review' | 'facts' | 'notes' | 'brief'
const action = 'mac-btn-secondary !h-[30px] !px-3 !text-[12.5px]'
const link = 'text-[13px] text-[var(--accent-ink)] hover:underline'

function ConfirmRun({ mode, recipient, manual, first, unknown, onClose, onConfirm, onModelSetup }: {
  mode: Mode
  recipient?: string
  manual?: boolean
  first: boolean
  unknown: boolean
  onClose: () => void
  onConfirm: () => void
  onModelSetup?: () => void
}) {
  const [confirmed, setConfirmed] = useState(false)
  const verify = mode === 'verify'
  return <MinutesSheet title={verify ? '核对原话' : first ? '生成纪要' : '重新生成纪要'} onClose={onClose} actions={<>
    <button className="mac-btn-secondary" onClick={onClose}>取消</button>
    {recipient ? <button className="mac-btn-primary" disabled={!confirmed} onClick={onConfirm}>
      {verify ? '开始核对' : '开始生成'}
    </button> : onModelSetup && <button className="mac-btn-primary" onClick={() => { onClose(); onModelSetup() }}>查看模型与授权</button>}
  </>}>
    <p>{verify ? '逐项核对会产生额外模型用量。核对结果可单独查看，正文保持不变。'
      : first ? '根据本场定稿转写整理一篇纪要，个人手记不会提交。'
      : manual ? '会保留你手改的内容，新稿须手动采用。' : '完成后更新自动生成的正文。失败会保留原稿。'}</p>
    {unknown && <p className="text-[var(--warning)]">上次请求是否送达尚未确认，再次提交可能重复计费。</p>}
    {recipient ? <>
      <p className="text-[13px]">本场定稿转写 → 文字模型　{recipient}</p>
      <label className="flex items-start gap-2 text-[13px]">
        <input type="checkbox" className="mt-1" checked={confirmed} onChange={e => setConfirmed(e.target.checked)} />
        同意本次提交上述文字并使用模型额度
      </label>
    </> : <p>请先配置文字模型并确认本场授权。</p>}
  </MinutesSheet>
}

export const MinutesWorkspace = memo(function MinutesWorkspace(props: MinutesProps) {
  return <MinutesSession key={props.meetingId} {...props} />
})

function MinutesSession({
  api, meetingId, meetingTitle, meetingTime, onLocate, native, forceReadOnly = false,
  onGenerationChanged, hasTranscript, legacySummary, edits, setupLabel = '查看模型与授权', onDraftSaved,
  onEditingChange, modelUnavailable = false, modelRecipient, onModelSetup, onTranscript,
  generation, documentVersion, consumeBootPrefetch, onFeedback, onRiskAudit, riskCount = 0,
  isEnded = false, isOwner = false, displayShared = false, localOnlyActive = false,
  onExitDisplayShared, onInspectContinuityQuotes, onContinuityChanged, onNotify,
}: MinutesProps) {
  const base = '/live/v2/meetings/' + encodeURIComponent(meetingId)
  const path = base + '/minutes?section=focus' + (displayShared ? '&display_shared=1' : '')
  const [panel, setPanel] = useState<Panel | null>(null)
  const [reload, setReload] = useState(0)
  const [page, setPage] = useState<Page | null>(null)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const [editing, setEditing] = useState(false)
  const [syncPreview, setSyncPreview] = useState<MinutesSyncMemoryPreview | null>(null)
  const [continuityRefreshSeq, setContinuityRefreshSeq] = useState(0)
  const baselineDraftRef = useRef<string>('')
  const syncDryRunCtrlRef = useRef<AbortController | null>(null)
  const handleEditing = useCallback((open: boolean) => {
    setEditing(open)
    onEditingChange?.(open)
  }, [onEditingChange])
  const seq = useRef(0)
  const pollTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const preserveErrorNextReloadRef = useRef(false)
  const forceFreshNextRef = useRef(false)
  const active = useRef(false)
  const dispatch = useRef(false)
  const [checking, setChecking] = useState(false)

  const clearPollTimer = () => {
    if (pollTimerRef.current !== null) {
      clearTimeout(pollTimerRef.current)
      pollTimerRef.current = null
    }
  }

  useEffect(() => {
    active.current = true
    return () => {
      active.current = false
      clearPollTimer()
      syncDryRunCtrlRef.current?.abort()
      syncDryRunCtrlRef.current = null
      ++seq.current
    }
  }, [])

  // Keep the document on the cursorless owner endpoint while browsing evidence.
  useEffect(() => {
    clearPollTimer()
    const id = ++seq.current
    const ctrl = new AbortController()
    if (!preserveErrorNextReloadRef.current) setError('')
    preserveErrorNextReloadRef.current = false
    setBusy(false)
    let settled = false
    const forceFresh = forceFreshNextRef.current
    forceFreshNextRef.current = false
    const prefetched = !displayShared && !forceFresh && consumeBootPrefetch ? consumeBootPrefetch(path) : null
    const requestPromise = prefetched
      ? (prefetched as Promise<Page>).catch((err) => {
          const isAbort =
            (err instanceof DOMException || err instanceof Error) && err.name === 'AbortError'
          const isUnauthorized = err instanceof ApiError && err.status === 401
          if ((isAbort || isUnauthorized) && !ctrl.signal.aborted && id === seq.current && active.current) {
            return api<Page>(path, { signal: ctrl.signal })
          }
          throw err
        })
      : api<Page>(path, forceFresh ? { fresh: true, signal: ctrl.signal } : { signal: ctrl.signal })
    requestPromise
      .then((data) => {
        settled = true
        if (id !== seq.current || ctrl.signal.aborted || !active.current) return
        if (data.meeting_id && data.meeting_id !== meetingId) throw new ApiError('会议不匹配。', 409)
        if (typeof data.draft?.markdown === 'string') {
          baselineDraftRef.current = data.draft.markdown
        }
        setPage(data)
        setChecking(false)
        const shouldChainPoll =
          !forceReadOnly &&
          !data.read_only &&
          data.enabled !== false &&
          ['queued', 'running', 'building', 'pending'].includes(data.state ?? '')
        if (shouldChainPoll) {
          pollTimerRef.current = setTimeout(() => {
            pollTimerRef.current = null
            if (active.current && id === seq.current && !ctrl.signal.aborted) {
              setReload((x) => x + 1)
            }
          }, 3000)
        }
      })
      .catch((e) => {
        settled = true
        if (!ctrl.signal.aborted && id === seq.current && active.current) {
          clearPollTimer()
          if (e instanceof ApiError && [401, 403, 404, 409].includes(e.status)) {
            if (e.status !== 409) edits?.delete(base)
            setPage(null)
          }
          setChecking(true)
          setError(errorMessage(e))
        }
      })
    return () => {
      clearPollTimer()
      if (!settled) ctrl.abort()
      ++seq.current
    }
  }, [api, path, reload, forceReadOnly, generation, documentVersion, edits, base])

  const readOnly = forceReadOnly || page?.read_only === true
  const pageState = page?.state ?? ''
  const submitting = ['running', 'building', 'queued', 'pending'].includes(pageState)
  // The page and the meeting header poll independently. Refresh the header
  // once when a run starts or settles, including a terminal poll response.
  const lastRun = useRef<{ meetingId: string; submitting: boolean } | null>(null)
  useEffect(() => {
    if (!pageState || readOnly) return
    const previous = lastRun.current
    lastRun.current = { meetingId, submitting }
    if (previous?.meetingId === meetingId && previous.submitting !== submitting) {
      onGenerationChanged?.()
    }
  }, [meetingId, pageState, readOnly, submitting, onGenerationChanged])

  useLayoutEffect(() => {
    if (!page?.enabled) setPanel(null)
    else if (readOnly || submitting || displayShared) {
      setPanel(current => {
        if (displayShared && (current === 'notes' || current === 'brief')) return null
        if ((readOnly || submitting) && (current === 'draft' || current === 'verify')) return null
        if (readOnly && (current === 'notes' || current === 'brief')) return null
        return current
      })
    }
  }, [readOnly, submitting, displayShared, page?.enabled])

  const showDraft = !!(page?.enabled && page.draft)
  const showArticle = !!(page?.enabled && (page.draft || page.reading))

  const refresh = useCallback(() => {
    if (!active.current) return
    forceFreshNextRef.current = true
    setReload(n => n + 1)
  }, [])

  function saved(draft: Draft, state?: string) {
    // Retire an older in-flight GET before it can replace the confirmed edit.
    clearPollTimer()
    ++seq.current
    const prevBaseline = baselineDraftRef.current
    baselineDraftRef.current = draft.markdown
    setPage(prev => prev ? { ...prev, draft, file_state: state ?? prev.file_state } : prev)
    refresh()
    onDraftSaved?.()

    if (
      isEnded &&
      isOwner &&
      !displayShared &&
      draft.manual && !page?.private_draft && !draft.private_draft &&
      prevBaseline.trim() &&
      draft.markdown.trim() !== prevBaseline.trim()
    ) {
      syncDryRunCtrlRef.current?.abort()
      const ctrl = new AbortController()
      syncDryRunCtrlRef.current = ctrl
      void api<MinutesSyncMemoryCorrectionResponse>(
        `${base}/minutes/sync-memory-correction`,
        {
          method: 'POST',
          signal: ctrl.signal,
          body: {
            baseline_text: prevBaseline,
            edited_text: draft.markdown,
            dry_run: true,
          },
        },
      )
        .then((res) => {
          if (ctrl.signal.aborted || !active.current) return
          if (res?.substantive_change && res.diff) {
            setSyncPreview({
              baselineText: prevBaseline,
              editedText: draft.markdown,
              diff: res.diff,
            })
          } else {
            setSyncPreview(null)
          }
        })
        .catch(() => {
          if (!ctrl.signal.aborted && active.current) {
            setSyncPreview(null)
          }
        })
    }
  }

  if (page?.enabled === false) return <p role="status">本场未启用纪要整理。</p>
  if (!page && !error) {
    return <p role="status" className="text-[12.5px] text-[var(--muted)] py-2">正在读取本机纪要…</p>
  }

  const items = page?.items ?? []
  const basisStale = Boolean(page?.basis_stale || pageState === 'stale')
  const progress = submitting && !readOnly ? page?.progress : undefined
  const stopped = page?.stopped || pageState === 'cancelled'
  const issue = page?.generation_issue?.code ? page.generation_issue : undefined
  const priorFailed = (page?.complete === true || items.length > 0) && ['failed', 'partial'].includes(pageState)
  const paused = issue?.code === 'minutes_cost_paused'
  const span =
    issue && Number.isSafeInteger(issue.first_span) && Number.isSafeInteger(issue.last_span)
      ? '未完成的核对单元：' + issue.first_span + '–' + issue.last_span + '。'
      : ''
  const hasUnknown =
    pageState === 'waiting_response' || pageState === 'unknown' || pageState === 'outcome_unknown' ||
    (!submitting && page?.draft_delivery?.state === 'unknown')

  async function stopGeneration() {
    if (!progress || dispatch.current || busy) return
    dispatch.current = true
    clearPollTimer()
    const thisView = ++seq.current
    setBusy(true)
    setError('')
    try {
      const result = await api<{ state: string }>(base + '/minutes/runs/cancel', {
        method: 'POST', body: { generation: progress.generation },
      })
      if (!['cancelled', 'outcome_unknown'].includes(result?.state)) throw Error('未能确认停止结果。')
      if (active.current && thisView === seq.current) {
        setPage((prev) => prev && { ...prev, state: result.state, stopped: true, progress: undefined })
      }
    } catch (e) {
      if (active.current && thisView === seq.current) {
        preserveErrorNextReloadRef.current = true
        setError(errorMessage(e) + ' 请核对当前整理状态。')
      }
    } finally {
      dispatch.current = false
      if (active.current && thisView === seq.current) {
        forceFreshNextRef.current = true
        setReload((n) => n + 1)
        setBusy(false)
      }
    }
  }

  const scope = page?.draft_scope
  const draftUnavailable = !scope && (modelUnavailable || page?.draft_scope === null)
  async function generate(mode: Mode, choice?: DraftChoice) {
    if (dispatch.current || busy || checking || readOnly || submitting || displayShared) return
    if (mode === 'draft' && scope) {
      if (!choice) return
    } else if (modelUnavailable || !modelRecipient) return
    dispatch.current = true
    setBusy(true)
    setError('')
    const thisView = seq.current
    try {
      const r = await api<{ state?: string }>(base + '/minutes/runs', {
        method: 'POST',
        body: { mode, ...(hasUnknown ? { confirm_resend: true } : {}),
          ...(choice && scope ? { scope: choice, scope_version: scope.version } : {}) },
      })
      if (!r || !['pending', 'queued', 'running'].includes(r.state ?? '')) {
        throw Error('未取得可核对的排队回执。')
      }
      if (active.current && thisView === seq.current) {
        clearPollTimer()
        setPage((prev) => (prev ? { ...prev, mode, state: r.state, stopped: false, progress: undefined, generation_issue: undefined } : prev))
        forceFreshNextRef.current = true
        setReload((n) => n + 1)
      }
    } catch (e) {
      if (active.current && thisView === seq.current) {
        if (e instanceof ApiError && e.status >= 400 && e.status < 500) {
          preserveErrorNextReloadRef.current = true
          forceFreshNextRef.current = true
          setError(errorMessage(e))
          setReload(n => n + 1)
        } else {
          setChecking(true)
          setError(errorMessage(e) + '；请先刷新纪要核对状态，不要重复提交。')
        }
      }
    } finally {
      dispatch.current = false
      if (active.current && thisView === seq.current) setBusy(false)
    }
  }

  const close = () => setPanel(null)
  const stale = page?.draft ? page.draft.stale : basisStale
  const failed = pageState === 'failed' || pageState === 'partial'
  const retry = !submitting && (failed || hasUnknown || stopped || !!issue || stale)
  const empty = hasTranscript === false && !showArticle && !page?.run && !items.length && !submitting && !hasUnknown
  const verify = page?.mode === 'verify'
  const canReview = !!(page?.run || page?.reading || page?.complete)
  const statusText = submitting
    ? showDraft ? verify ? '正在核对原话' : '正在生成新稿'
      : page?.complete ? '本轮正在整理，展示上一版' : '正在整理'
    : hasUnknown ? '本次送达未确认'
    : stopped ? '已停止整理'
    : paused ? '上次整理已暂停'
    : stale ? '原文已变更'
    : failed || issue ? '本次整理未完成'
    : page?.draft?.manual ? '已手动修订'
    : page?.draft ? '已保存在本机'
    : page?.complete && !page.transcript_gaps ? '本版完整' : '已保存的核对结果'
  const ask = (mode: Mode) => {
    if (readOnly || busy || checking || submitting || editing || displayShared) return
    if (mode === 'draft' && draftUnavailable && onModelSetup) {
      onModelSetup()
      return
    }
    if (mode === 'draft' && scope && !scope.restricted && !hasUnknown) {
      void generate('draft', 'direct')
    } else setPanel(mode)
  }
  const menu = (canReview || onRiskAudit || (!readOnly && (!hasUnknown || onFeedback))) && <GlassDropdownMenu>
    <GlassDropdownMenuTrigger asChild>
      <button type="button" aria-label="更多" className="mac-btn-secondary !h-8 !px-2"><MoreHorizontal size={18} /></button>
    </GlassDropdownMenuTrigger>
    <GlassDropdownMenuContent align="end" sideOffset={6}
      className="border border-[var(--border)] bg-[var(--raised)] !text-[var(--text)] shadow-[0_8px_24px_rgba(15,23,42,0.15)]">
      {!readOnly && !hasUnknown && <GlassDropdownMenuItem disabled={busy || checking || submitting}
        onSelect={() => ask('draft')}>重新生成…</GlassDropdownMenuItem>}
      {canReview ? <GlassDropdownMenuItem onSelect={() => setPanel('review')}>查看核对结果</GlassDropdownMenuItem>
        : !readOnly && !hasUnknown && !scope?.restricted && <GlassDropdownMenuItem disabled={busy || checking || submitting || stale}
          onSelect={() => ask('verify')}>核对原话…</GlassDropdownMenuItem>}
      {!readOnly && onFeedback && <GlassDropdownMenuItem onSelect={onFeedback}>反馈写法…</GlassDropdownMenuItem>}
      {onRiskAudit && <GlassDropdownMenuItem onSelect={onRiskAudit}>风险审校</GlassDropdownMenuItem>}
    </GlassDropdownMenuContent>
  </GlassDropdownMenu>

  const notice = <>
    {!submitting && page?.draft_delivery && !displayShared && <p className="mt-3 text-[13px] text-[var(--muted)]">
      上次纪要{page.draft_delivery.state === 'unknown' ? '请求送达情况不明，重发可能重复计费' : '已向文字模型发送所选范围内的文字'} · {page.draft_delivery.recipient}
    </p>}
    {error && <div role="alert" className="mt-3 flex flex-wrap gap-2 items-center text-[13px] text-[var(--danger)]">
      {error}
      <button className={action} disabled={busy} onClick={refresh}>刷新纪要</button>
    </div>}
    {readOnly && !editing && <p role="status" className="mt-3 text-[13px] text-[var(--muted)]">
      当前为只读状态，仍可查看本机保存的事实和原话。
    </p>}
    {page?.transcript_gaps && <p className="mt-3 text-[13px] text-[var(--warning)]">转写有缺失区间。仅覆盖已保存的发言。</p>}
    {page?.file_state === 'save_failed' && <p role="alert" className="mt-3 text-[13px] text-[var(--warning)]">
      已存入 Vera，会议目录写入失败。可在「会议文件」中重试。
    </p>}
    {page?.file_state === 'external_edit' && <p role="status" className="mt-3 text-[13px] text-[var(--warning)]">
      会议目录中的副本有外部修改。这里保留 Vera 里的正文。
    </p>}
    {page?.file_state === 'unavailable' && <p role="status" className="mt-3 text-[13px] text-[var(--warning)]">
      未找到原文件，Vera 中的正文仍在。
    </p>}
    {page?.file_state === 'outdated' && <p role="status" className="mt-3 text-[13px] text-[var(--muted)]">
      会议已改名。可在「会议文件」中按新标题另存本机副本。
    </p>}
    {progress && <div className="mt-4 flex flex-wrap items-center justify-between gap-2 rounded-lg bg-[var(--panel)] px-4 py-3 text-[13px]">
      <div>
        <p className="text-[var(--text)] tabular-nums">
          {progress.phase && Object.hasOwn(progressLabels, progress.phase)
            ? progressLabels[progress.phase] : pageState === 'pending' ? '已排队' : '正在准备'}
          {progress.correcting && ' · 纠错中'}
          {' · '}{progress.requests} 次请求
          {progress.started_at != null && ' · 已用 ' + meetingDurationText(Date.now() / 1000 - progress.started_at, true)}
        </p>
        <p className="text-[12px] text-[var(--muted)]">{scope?.restricted ? '停止后保留原稿，本次授权失效。' : '停止后保留已完成的部分。'}已发出的请求仍可能计费。</p>
      </div>
      <button type="button" className={action} disabled={busy} onClick={() => void stopGeneration()}>停止整理</button>
    </div>}
    {!!page?.draft_pages_done && <p className="mt-2 text-[12.5px] text-[var(--muted)]">已整理 {page.draft_pages_done} 段发言，尚未合成完整纪要。</p>}
    {retry && (!empty || legacySummary) && <div className="mt-4 rounded-lg bg-[var(--panel)] px-4 py-3 space-y-2 text-[13px] text-[var(--warning)]">
      {hasUnknown ? <p>上次请求是否已计费无法确认，再次提交可能重复计费。{showDraft ? '当前正文已保留。' : page?.complete ? '下面仍是上次完整版本。' : ''}</p>
        : stopped ? <p>{showDraft ? '已停止本次整理，正文已保留。' : scope?.restricted ? '本次整理已停止，授权已失效。' : '本次整理已停止，保留已完成的部分。'}</p>
        : stale ? <p>{showDraft ? '转写已更新，这是上次保存的内容。可直接编辑，或按最新转写重新生成。' : '转写或查证依据已更新；原有纪要仍可在下方查看。'}</p>
        : showDraft ? <p>{verify ? '部分原话尚未核对，正文可继续使用。' : '这次未生成新稿，已保留原文。'}</p>
        : <p>{page?.complete || legacySummary ? '这一轮没有生成新纪要，下面保留上次完整版本。' : '这一轮没有生成完整纪要。'}</p>}
      {paused && <p>{readOnly ? '上次整理因旧版费用上限暂停，未自动继续。' : '旧版费用上限已取消。主动继续后，模型服务商会按实际用量计费。'}</p>}
      {!paused && (span || issue?.message) && <p>{span}{issue?.message}</p>}
      <div className="flex flex-wrap items-center gap-3">
        {issue?.segment_id ? <button className={link} onClick={() => onLocate(issue.segment_id!, issue.revision)}>
          查看待核原话{typeof issue.start_ms === 'number' && ' · ' + time(issue.start_ms)}
        </button> : onTranscript && <button className={link} onClick={onTranscript}>查看原话</button>}
        {!readOnly && !editing && (!draftUnavailable ? <button type="button" className={action} disabled={busy || checking}
          onClick={() => ask(verify && !scope?.restricted && (!stale || hasUnknown) ? 'verify' : 'draft')}>
          {hasUnknown ? verify ? '确认可能重复计费，继续核对' : '确认可能重复计费，重新生成'
            : verify && !stale ? '继续核对未完成部分' : showDraft ? '重新生成'
            : page?.mode === 'draft' ? '生成纪要正文' : issue || priorFailed || stopped ? '核对后继续生成' : '生成新版纪要'}
        </button> : onModelSetup && <button className={action} onClick={onModelSetup}>{setupLabel}</button>)}
      </div>
    </div>}
    {localOnlyActive && (
      <p role="status" data-testid="minutes-local-only-notice" className="mt-3 rounded-[10px] border border-[var(--warning-line)] bg-[var(--warning-bg)] px-3 py-2 text-[12.5px] text-[var(--warning)]">
        本场处于仅本机或停发状态，已禁用对外导出与飞书发送；本机编辑与查阅不受影响。
      </p>
    )}
    <MinutesSyncMemoryBanner
      api={api}
      meetingId={meetingId}
      preview={syncPreview}
      displayShared={displayShared}
      onDismiss={() => {
        setSyncPreview(null)
        onNotify?.('已保留本场人工纪要，长期记忆未改动', '已保存本场纪要')
      }}
      onSynced={() => {
        setSyncPreview(null)
        setContinuityRefreshSeq((n) => n + 1)
        onContinuityChanged?.()
        onNotify?.('已追加新版本至长期记忆，历史原话保持完整', '已同步更正记忆')
      }}
    />
    {riskCount > 0 && onRiskAudit && !editing && <button className="mt-3 text-[13px] text-[var(--warning)] hover:underline"
      onClick={onRiskAudit}>风险审校 · {riskCount} 项待处理</button>}
  </>

  const openEvidence = (id: string, revision?: number) => {
    close()
    onLocate(id, revision)
  }
  const facts = page && <FactBrowser key={JSON.stringify([base, page.run, page.revision, page.basis_digest, readOnly, displayShared])}
    api={api} base={base} meetingId={meetingId} initial={page} readOnly={readOnly} displayShared={displayShared}
    onLocate={showArticle ? openEvidence : onLocate} onChange={refresh} />
  const articleFacts = page && !basisStale && page.complete ? [
    ...items, ...(page.reading?.topics.flatMap(t => t.items) ?? []),
  ] : []
  const uniqueFacts = [...new Map(articleFacts.map(item => [item.id, item])).values()]
  const footer = <div className="flex items-center flex-wrap gap-4">
    {canReview && !showDraft && <button className={link} onClick={() => setPanel('review')}>议题核对</button>}
    {!readOnly && !displayShared && <button className={link} onClick={() => setPanel('notes')}>个人手记</button>}
  </div>

  return <section aria-label={showArticle ? '会议纪要' : '纪要工作区'} data-glass-skip="">
    {showArticle && page ? <MinutesDraft api={api} base={base} native={native} edits={edits}
      readOnly={readOnly} draft={page.draft} revision={page.draft?.revision ?? page.revision}
      title={displayShared ? '会议纪要（共享展示）' : meetingTitle} time={meetingTime} status={statusText}
      exportDisabled={(localOnlyActive && !page.draft) || submitting || checking || !!error || (!page.draft && !page.complete && !page.run)}
      facts={uniqueFacts} onLocate={onLocate} onChange={saved} onEditingChange={handleEditing}
      notice={notice} menu={menu} footer={footer}>
      {page.reading && !showDraft && <MinutesReading
        key={JSON.stringify([base, page.run, page.revision, page.basis_digest, readOnly])}
        reading={page.reading} api={api} base={base} revision={page.revision}
        readOnly={readOnly || (!page.complete && !page.run) || submitting} onLocate={onLocate} onChange={refresh} />}
    </MinutesDraft> : <>
      {page && (canReview || items.length > 0 || (submitting && !progress)) && <p role="status" className="text-[13px] text-[var(--muted)]">{statusText}{page.revision > 0 && ' · 第 ' + page.revision + ' 版'}</p>}
      {notice}
      {page && !checking && !legacySummary && !canReview && !items.length && !submitting && (empty || !retry) && (
        <div className="mt-6 space-y-3">
          <p role="status" className="text-[14px] leading-relaxed text-[var(--body-ink)]">
            {empty ? '本场没有可整理的转写。'
              : draftUnavailable ? '本场转写已保留。生成纪要前，请先确认文字模型和授权。'
              : scope?.restricted ? '本场有仅本机发言，可为这次纪要单独选择文字范围。' : '本场转写已保留，可据此生成纪要。'}
          </p>
          {!readOnly && !empty && (draftUnavailable
            ? onModelSetup && <button className={action} onClick={onModelSetup}>{setupLabel}</button>
            : <button className={action} disabled={busy || checking} onClick={() => ask('draft')}>生成纪要</button>)}
        </div>
      )}
      {page && legacySummary?.()}
      {page && (canReview || items.length > 0 || (!page.mode && !empty)) && facts}
      {page && !readOnly && <div className="mt-4 flex flex-wrap gap-3">
        {canReview && !displayShared && <button className={link} aria-expanded={panel === 'brief'} onClick={() => setPanel(panel === 'brief' ? null : 'brief')}>个人会议笔记</button>}
        {!displayShared && <button className={link} onClick={() => setPanel('notes')}>个人手记</button>}
        {!canReview && hasTranscript && !retry && !submitting && onTranscript &&
          <button className={link} onClick={onTranscript}>查看原话</button>}
        {!canReview && hasTranscript && !riskCount && onRiskAudit &&
          <button className={link} onClick={onRiskAudit}>风险审校</button>}
      </div>}
    </>}
    {panel === 'draft' && scope?.restricted && !submitting && !readOnly && !editing && !displayShared &&
      <MinutesSheet key={scope.version} title="生成这场会议的纪要" onClose={close} actions={<>
        <button className="mac-btn-secondary" onClick={close}>取消</button>
        {scope.available > 0 && scope.available < scope.total &&
          <button className="mac-btn-primary" onClick={() => { close(); void generate('draft', 'authorized') }}>
            {scope.local || scope.needs_confirmation ? '仅发非受限的' : '仅用已授权的'} {scope.available} 条
          </button>}
        <button className="mac-btn-secondary" disabled={!scope.total} onClick={() => { close(); void generate('draft', 'all') }}>
          仅本次发送全部 {scope.total} 条并生成
        </button>
      </>}>
        <p>共 {scope.total} 条定稿发言，其中 {scope.total - scope.available} 条受保护。仅用于本次纪要，其他权限不变。</p>
        <p className="break-all text-[13px]">文字模型 · {scope.recipient}</p>
        <p>不上传录音或个人手记。长会可能多次调用模型并产生费用。</p>
        {hasUnknown && <p className="text-[var(--warning)]">上次请求是否送达尚未确认，再次提交可能重复计费。</p>}
      </MinutesSheet>}
    {page && (panel === 'verify' || (panel === 'draft' && !scope?.restricted)) && !submitting && !readOnly && !editing &&
      <ConfirmRun key={JSON.stringify([panel, modelRecipient, modelUnavailable, generation, documentVersion, page.state, page.draft?.revision, page.revision])}
        mode={panel} recipient={modelUnavailable ? undefined : modelRecipient} manual={page.draft?.manual}
        first={!showArticle && !legacySummary} unknown={hasUnknown} onClose={close} onModelSetup={onModelSetup}
        onConfirm={() => { close(); void generate(panel, panel === 'draft' && scope ? 'direct' : undefined) }} />}
    {page && panel === 'notes' && !readOnly && !displayShared && <MinutesSheet title="个人手记" wide onClose={close}>
      <PersonalNotes api={api} base={base} />
    </MinutesSheet>}
    {page && panel === 'brief' && !readOnly && !displayShared && !showArticle &&
      <PersonalBrief key={base + ':' + page.revision} api={api} base={base} onLocate={onLocate} />}
    {page && panel === 'brief' && !readOnly && !displayShared && showArticle && <MinutesSheet title="个人会议笔记" wide onClose={close}>
      <PersonalBrief key={base + ':' + page.revision} api={api} base={base} onLocate={openEvidence} />
    </MinutesSheet>}
    {page && panel === 'review' && <MinutesSheet title="核对结果" wide onClose={close}
      actions={<button className={action} onClick={close}>回到纪要</button>}>
      {basisStale && <p className="text-[var(--warning)]">转写或查证依据已变更，以下为旧版核对结果。</p>}
      {showDraft && <p>以下依据来自定稿转写，人工修改的段落需自行确认。更正核对项不会改写正文。</p>}
      {page.reading && <ReviewTopics reading={page.reading} onLocate={openEvidence} />}
      <div className="flex flex-wrap gap-3 pt-3 border-t border-[var(--line)]">
        <button className={link} onClick={() => setPanel('facts')}>全部事实</button>
        {!readOnly && !displayShared && <button className={link} onClick={() => setPanel('brief')}>个人会议笔记</button>}
        {!readOnly && !hasUnknown && <button className={link} disabled={busy || checking || submitting || stale}
          onClick={() => ask('verify')}>重新核对原话…</button>}
      </div>
    </MinutesSheet>}
    {page && panel === 'facts' && <MinutesSheet title="核对全部事实" wide onClose={close}
      actions={<button className={action} onClick={close}>回到纪要</button>}>
      {facts}
    </MinutesSheet>}
    <PrivateContinuityDelta
      api={api}
      meetingId={meetingId}
      isEnded={isEnded}
      isOwner={isOwner}
      displayShared={displayShared}
      refreshKey={`${continuityRefreshSeq}:${documentVersion ?? ''}`}
      onExitDisplayShared={onExitDisplayShared}
      onInspectQuotes={onInspectContinuityQuotes}
    />
  </section>
}

function FactBrowser({ api, base, meetingId, initial, readOnly, displayShared = false, onLocate, onChange }: {
  api: LocalApi
  base: string
  meetingId: string
  initial: Page
  readOnly: boolean
  displayShared?: boolean
  onLocate: MinutesProps['onLocate']
  onChange: () => void
}) {
  const [section, setSection] = useState<Section>('focus')
  const [filter, setFilter] = useState('all')
  const [role, setRole] = useState('')
  const [expanded, setExpanded] = useState(false)
  const [page, setPage] = useState<Page | null>(initial)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const [reload, setReload] = useState(0)
  const preserveError = useRef(false)
  const first = useRef(true)
  const seq = useRef(0)
  const more = useRef<AbortController | null>(null)
  const query = new URLSearchParams({ section })
  if (section === 'actions') {
    query.set('filter', filter)
    if (role) query.set('role', role)
  }
  if (displayShared) {
    query.set('display_shared', '1')
  }
  const path = base + '/minutes?' + query.toString()
  const previous = useRef(path)
  useEffect(() => {
    const ctrl = new AbortController()
    const id = ++seq.current
    const fresh = previous.current === path
    previous.current = path
    setBusy(false)
    if (!preserveError.current) setError('')
    preserveError.current = false
    if (first.current) first.current = false
    else {
      setPage(null)
      setExpanded(false)
      void api<Page>(path, fresh ? { fresh: true, signal: ctrl.signal } : { signal: ctrl.signal })
        .then(next => {
          if (ctrl.signal.aborted || id !== seq.current) return
          if (!next.enabled || (next.meeting_id && next.meeting_id !== meetingId)) throw Error('此会议已不可用。')
          setPage(next)
        })
        .catch(e => {
          if (!ctrl.signal.aborted && id === seq.current) setError(errorMessage(e))
        })
    }
    return () => {
      ++seq.current
      ctrl.abort()
      more.current?.abort()
      more.current = null
    }
  }, [api, path, reload, meetingId])

  const handleCardChange = useCallback(() => {
    if (section === 'focus') onChange()
    else {
      setReload(n => n + 1)
      onChange()
    }
  }, [onChange, section])

  async function loadMore() {
    if (!page?.next_cursor || more.current) return
    const cursor = page.next_cursor
    const ctrl = new AbortController()
    more.current = ctrl
    setBusy(true)
    setError('')
    try {
      const next = await api<Page>(path + '&cursor=' + encodeURIComponent(cursor), { fresh: true, signal: ctrl.signal })
      if (ctrl.signal.aborted) return
      if (!next.enabled || next.read_only !== page.read_only || (next.meeting_id && next.meeting_id !== meetingId) ||
          next.revision !== page.revision || next.run !== page.run || next.basis_digest !== page.basis_digest) {
        preserveError.current = true
        setReload(n => n + 1)
        throw Error('纪要已变化，已重新加载最新内容，未拼接不同版本。')
      }
      if (next.next_cursor === cursor) throw Error('纪要已变化，请刷新后查看，未拼接不同版本。')
      setPage({ ...page, next_cursor: next.next_cursor, items: [...page.items, ...next.items] })
    } catch (e) {
      if (!ctrl.signal.aborted) setError(errorMessage(e))
    } finally {
      if (more.current === ctrl) {
        more.current = null
        setBusy(false)
      }
    }
  }

  // A card may unmount while an edit is in flight. Reuse the same draft and
  // pending flag on return, but never across sections, meetings or revisions.
  const editorFor = useMemo(() => {
    const drafts = new Map<string, ReturnType<typeof createMinuteEditor>>()
    return (id: string) => {
      let editor = drafts.get(id)
      if (!editor) {
        editor = createMinuteEditor()
        drafts.set(id, editor)
      }
      return editor
    }
  }, [path, page?.run, page?.revision, page?.read_only, readOnly])
  const items = page?.items ?? []
  const clipped = section === 'focus' && !expanded
  const displayItems = useMemo(
    () => (clipped ? items.slice(0, 2) : items),
    [clipped, items],
  )
  const getFactItemKey = useCallback(
    (index: number) => displayItems[index]?.id ?? String(index),
    [displayItems],
  )
  const jsdomFallbackViewport =
    typeof document !== 'undefined' && (document.documentElement?.clientHeight ?? 0) === 0
      ? 600
      : undefined
  const factVirtual = useVirtualWindow({
    count: displayItems.length,
    estimateSize: 128,
    overscan: 6,
    threshold: 40,
    measureVariable: true,
    getItemKey: getFactItemKey,
    resetKey: `${meetingId}:${section}:${filter}:${role}:${clipped ? 1 : 0}`,
    viewportHeightOverride: jsdomFallbackViewport,
  })

  const secondaryValue = Object.hasOwn(secondarySections, section) ? section : ''
  const alert = error && <p role="alert" className="text-[13px] text-[var(--warning)]">
    {error} <button className={link} onClick={() => setReload(n => n + 1)}>刷新纪要</button>
  </p>
  if (!page) return alert || <p role="status">正在读取核对结果…</p>
  return <>
    {alert}
    <FactSearch key={base + ':' + page.revision + ':' + (displayShared ? '1' : '0')} api={api} base={base} displayShared={displayShared} onLocate={onLocate} />
    {/* Section navigation: 7 primary capsules + .vera-select dropdown */}
    <div
      aria-label="纪要分区"
      className="px-4 py-2.5 border-b border-[var(--line)] flex flex-wrap items-center justify-between gap-2"
    >
      <div className="flex flex-wrap items-center gap-1">
        {Object.entries(primarySections).map(([key, name]) => (
          <button
            key={key}
            type="button"
            aria-pressed={section === key}
            onClick={() => {
              setSection(key as Section)
            }}
            className={`h-[28px] px-2.5 rounded-lg text-[12.5px] font-medium transition-colors cursor-pointer ${
              section === key
                ? 'bg-[var(--accent-soft)] text-[var(--accent-ink)]'
                : 'text-[var(--muted)] hover:text-[var(--text)] hover:bg-[var(--nav-hover)]'
            }`}
          >
            {name}
          </button>
        ))}
      </div>
      <div className="flex items-center gap-2">
        <select
          aria-label="更多纪要分区"
          value={secondaryValue}
          onChange={(e) => {
            if (e.target.value) {
              setSection(e.target.value as Section)
            }
          }}
          className="vera-select !h-[28px] !text-[12px] !min-w-[112px]"
        >
          <option value="">更多视角…</option>
          {Object.entries(secondarySections).map(([key, name]) => (
            <option key={key} value={key}>
              {name}
            </option>
          ))}
        </select>
      </div>
    </div>

    {/* Action filters */}
    {section === 'actions' && (
      <div className="px-5 py-2.5 border-b border-[var(--line)] bg-[var(--panel)]/45 flex flex-wrap items-center gap-3 text-[12.5px]">
        <label className="inline-flex items-center gap-1.5 text-[var(--muted)]">
          显示
          <select
            className="vera-select !h-[28px] !text-[12px]"
            value={filter}
            onChange={(e) => setFilter(e.target.value)}
          >
            {Object.entries(filters).map(([k, v]) => (
              <option key={k} value={k}>
                {v}
              </option>
            ))}
          </select>
        </label>
        <label className="inline-flex items-center gap-1.5 text-[var(--muted)]">
          角色
          <select
            className="vera-select !h-[28px] !text-[12px]"
            value={role}
            onChange={(e) => setRole(e.target.value)}
          >
            <option value="">全部角色</option>
            {['assigned', 'accepted', 'lead', 'assist'].map((k) => (
              <option key={k} value={k}>
                {roleNames[k]}
              </option>
            ))}
          </select>
        </label>
      </div>
    )}

    {/* Section heading + list */}
    <div className="px-5 pt-3.5 pb-1 flex items-center justify-between gap-2">
      <h4 className="font-semibold text-[13.5px] text-[var(--text)]">
        {sections[section]}{' '}
        <span className="text-[12px] font-normal text-[var(--muted)] tabular">
          共 {page.total ?? items.length} 项
        </span>
      </h4>
      {typeof page.coverage?.expected === 'number' && (
        <LazyDetails
          className="text-[12px] text-[var(--muted)]"
          summaryClassName="cursor-pointer hover:text-[var(--text)]"
          summary="原文覆盖情况"
        >
          {() => (
            <p className="mt-1">
              共 {readable(page.coverage?.segments)} 个定稿段，拆为{' '}
              {readable(page.coverage?.expected)} 个核对单元。已提取{' '}
              {readable(page.coverage?.extract)}，独立查漏已覆盖{' '}
              {readable(page.coverage?.review)}。覆盖统计不等同于事实准确率。
            </p>
          )}
        </LazyDetails>
      )}
    </div>

    <div
      ref={factVirtual.scrollRef}
      className={
        displayItems.length > 40
          ? 'divide-y divide-[var(--line)] max-h-[68vh] overflow-y-auto vera-scroll'
          : 'divide-y divide-[var(--line)]'
      }
    >
      {!items.length && (
        <p className="px-5 py-6 text-[13px] text-[var(--muted)]">
          {page.complete ? '本版没有符合条件的条目。' : '尚无可展示的已核对条目。'}
        </p>
      )}
      {factVirtual.paddingTop > 0 && (
        <div aria-hidden="true" className="!border-0" style={{ height: factVirtual.paddingTop }} />
      )}
      {displayItems.slice(factVirtual.startIndex, factVirtual.endIndex).map((f) => (
        <div key={f.id} ref={factVirtual.getItemRef(f.id)}>
          <MinuteCard
            compact={clipped}
            editor={editorFor(f.id)}
            readOnly={readOnly || !!page.read_only}
            fact={f}
            revision={page.revision}
            api={api}
            base={base}
            onLocate={onLocate}
            onChange={handleCardChange}
          />
        </div>
      ))}
      {factVirtual.paddingBottom > 0 && (
        <div aria-hidden="true" style={{ height: factVirtual.paddingBottom }} />
      )}
    </div>

    {(clipped && items.length > 2) || page.next_cursor ? (
      <div className="px-5 py-3 border-t border-[var(--line)]">
        {clipped && items.length > 2 ? (
          <button
            type="button"
            className="mac-btn-secondary !h-[30px] !px-3 text-[12.5px]"
            onClick={() => setExpanded(true)}
          >
            展开其余 {items.length - 2} 项重点
          </button>
        ) : (
          page.next_cursor && (
            <button
              type="button"
              className="mac-btn-secondary !h-[30px] !px-3 text-[12.5px]"
              disabled={busy}
              onClick={loadMore}
            >
              加载更多{sections[section]}
            </button>
          )
        )}
      </div>
    ) : null}
  </>
}

const FactSearch = memo(function FactSearch({
  api,
  base,
  displayShared = false,
  onLocate,
}: {
  api: LocalApi
  base: string
  displayShared?: boolean
  onLocate: (sid: string, revision?: number) => void
}) {
  const [open, setOpen] = useState(false)
  const [query, setQuery] = useState('')
  const [match, setMatch] = useState<Page | null>(null)
  const [err, setErr] = useState('')
  const [busy, setBusy] = useState(false)
  const seq = useRef(0)
  const pending = useRef<AbortController | null>(null)
  const noopChange = useCallback(() => {}, [])
  const matchItems = match?.items ?? []
  const getMatchKey = useCallback(
    (index: number) => matchItems[index]?.id ?? String(index),
    [matchItems],
  )
  const matchVirtual = useVirtualWindow({
    count: matchItems.length,
    estimateSize: 120,
    overscan: 6,
    threshold: 40,
    measureVariable: true,
    getItemKey: getMatchKey,
    resetKey: `${base}:${query.trim()}:${match?.revision ?? 0}`,
    viewportHeightOverride: 420,
  })

  function clear() {
    ++seq.current
    pending.current?.abort()
    pending.current = null
    setBusy(false)
    setMatch(null)
    setErr('')
  }

  useEffect(
    () => () => {
      ++seq.current
      pending.current?.abort()
    },
    [],
  )

  async function find(more = false) {
    const q = query.trim()
    const cursor = more ? match?.next_cursor : null
    if (!q || busy || (more && !cursor)) return
    pending.current?.abort()
    const abort = new AbortController()
    pending.current = abort
    const key = ++seq.current
    setBusy(true)
    setErr('')
    if (!more) setMatch(null)
    const params = new URLSearchParams({ q })
    if (cursor) params.set('cursor', cursor)
    if (displayShared) params.set('display_shared', '1')
    try {
      const r = await api<Page>(base + '/minutes/search?' + params.toString(), {
        fresh: true,
        signal: abort.signal,
      })
      if (key !== seq.current || abort.signal.aborted) return
      const digestMismatch =
        more &&
        match?.basis_digest !== undefined &&
        r.basis_digest !== undefined &&
        r.basis_digest !== match.basis_digest
      if (
        !r.enabled ||
        !Array.isArray(r.items) ||
        (more && (r.revision !== match?.revision || digestMismatch || r.next_cursor === cursor))
      ) {
        throw new Error('事实或访问权限已变化。请重新查找。')
      }
      const merged = more && match ? [...match.items, ...r.items] : r.items
      if (new Set(merged.map((f) => f.id)).size !== merged.length) {
        throw new Error('结果分页不一致。请重新查找。')
      }
      setMatch({ ...r, items: merged })
    } catch (e) {
      if (key === seq.current && !abort.signal.aborted) {
        setMatch(null)
        setErr(errorMessage(e))
      }
    } finally {
      if (key === seq.current) setBusy(false)
    }
  }

  return (
    <div className="space-y-2 text-[13px]">
      <button
        className="mac-btn-secondary !h-[28px] !px-2.5 text-[12px]"
        type="button"
        aria-expanded={open}
        onClick={() => {
          clear()
          setQuery('')
          setOpen(!open)
        }}
      >
        <Search className="w-3.5 h-3.5" />
        {open ? '关闭事实查找' : '查找全场事实'}
      </button>
      {open && (
        <div className="rounded-xl border border-[var(--line)] bg-[var(--raised)] p-3.5 space-y-2.5">
          <form
            className="flex flex-wrap items-center gap-2"
            onSubmit={(e) => {
              e.preventDefault()
              void find()
            }}
          >
            <label className="flex items-center gap-2 flex-1 min-w-[200px] text-[12.5px] text-[var(--muted)]">
              <span className="shrink-0">事实关键词</span>
              <input
                className="vera-field !h-[32px] flex-1"
                maxLength={200}
                value={query}
                onChange={(e) => {
                  clear()
                  setQuery(e.target.value)
                }}
              />
            </label>
            <button
              type="submit"
              className="mac-btn-primary !h-[32px] !px-3 text-[12.5px]"
              disabled={!query.trim() || busy}
            >
              跨所有分区查找
            </button>
          </form>
          {busy && (
            <p role="status" className="text-[12px] text-[var(--muted)]">
              正在本机查找…
            </p>
          )}
          {err && (
            <p role="alert" className="text-[12.5px] text-[var(--danger)]">
              {err}
            </p>
          )}
          {match && (
            <div className="space-y-2">
              <p role="status" className="text-[12px] text-[var(--muted)]">
                本场事实匹配 {match.total} 项；已显示 {match.items.length} 项。未查询个人手记或笔记库。
              </p>
              <div
                ref={matchVirtual.scrollRef}
                className={
                  matchItems.length > 40
                    ? 'divide-y divide-[var(--line)] rounded-lg border border-[var(--line)] max-h-[420px] overflow-y-auto vera-scroll'
                    : 'divide-y divide-[var(--line)] rounded-lg border border-[var(--line)]'
                }
              >
                {matchVirtual.paddingTop > 0 && (
                  <div aria-hidden="true" className="!border-0" style={{ height: matchVirtual.paddingTop }} />
                )}
                {matchItems.slice(matchVirtual.startIndex, matchVirtual.endIndex).map((f) => (
                  <div key={f.id} ref={matchVirtual.getItemRef(f.id)}>
                    <MinuteCard
                      readOnly
                      fact={f}
                      revision={match.revision}
                      api={api}
                      base={base}
                      onLocate={onLocate}
                      onChange={noopChange}
                    />
                  </div>
                ))}
                {matchVirtual.paddingBottom > 0 && (
                  <div aria-hidden="true" style={{ height: matchVirtual.paddingBottom }} />
                )}
              </div>
              {match.next_cursor && (
                <button
                  type="button"
                  className="mac-btn-secondary !h-[28px] !px-2.5 text-[12px]"
                  disabled={busy}
                  onClick={() => void find(true)}
                >
                  查看更多匹配事实
                </button>
              )}
            </div>
          )}
        </div>
      )}
    </div>
  )
})

function createMinuteEditor() {
  return createDraft({
    edit: false, field: 'condition', sourceIndex: '', value: '',
    message: '', busy: false, lineage: '',
  })
}

const MinuteCard = memo(function MinuteCard({
  fact: f,
  editor: providedEditor,
  readOnly,
  compact = false,
  revision,
  api,
  base,
  onLocate,
  onChange,
}: {
  fact: MinuteItem
  editor?: ReturnType<typeof createMinuteEditor>
  compact?: boolean
  readOnly: boolean
  revision: number
  api: LocalApi
  base: string
  onLocate: (id: string, revision?: number) => void
  onChange: () => void
}) {
  const editor = useMemo(() => providedEditor ?? createMinuteEditor(), [providedEditor])
  const { edit, field, sourceIndex, value, message, busy, lineage } = useSyncExternalStore(
    editor.subscribe, editor.read,
  )
  const refs = f.source_refs ?? []
  const event = f.revisions?.at(-1)?.id ?? ''
  const baseline = getFactFieldValue(f, field, sourceIndex).trim()
  const trimmedValue = value.trim()
  const hasFieldChange = trimmedValue.length > 0 && trimmedValue !== baseline

  async function apply(undo = false) {
    if (
      readOnly ||
      editor.read().busy ||
      (!undo && (!trimmedValue || !hasFieldChange || (field === 'speaker' && sourceIndex === '')))
    ) {
      return
    }
    editor.update({ busy: true, message: '' })
    try {
      const result = await api<{ event_id?: string }>(base + '/minutes/events', {
        method: 'POST',
        body: {
          key: crypto.randomUUID(),
          expected_revision: revision,
          fact_id: f.id,
          action: undo ? 'undo' : 'confirm',
          field,
          value: trimmedValue,
          ...(!undo && field === 'speaker' ? { source_index: Number(sourceIndex) } : {}),
          ...(undo ? { target_event: event } : {}),
        },
      })
      if (result.event_id) {
        editor.update({ edit: false })
        onChange()
      } else {
        editor.update({ message: '修改尚未取得回执，请刷新核对。' })
      }
    } catch (e) {
      editor.update({ message: errorMessage(e) })
    } finally {
      editor.update({ busy: false })
    }
  }

  async function decide(key: string, index?: number) {
    if (readOnly || editor.read().busy) return
    editor.update({ busy: true, message: '' })
    try {
      const out = await api<{ event_id?: string }>(base + '/minutes/events', {
        method: 'POST',
        body: {
          key: crypto.randomUUID(),
          expected_revision: revision,
          fact_id: f.id,
          field: key,
          action: index === undefined ? 'keep_variants' : 'choose_variant',
          ...(index === undefined ? {} : { variant_index: index }),
        },
      })
      if (out.event_id) onChange()
    } catch (e) {
      editor.update({ message: errorMessage(e) })
    } finally {
      editor.update({ busy: false })
    }
  }

  async function rebind() {
    if (
      readOnly ||
      editor.read().busy ||
      !f.requires_rebind ||
      !lineage ||
      (lineage !== 'new' && !f.ancestor_options?.some((o) => o.id === lineage))
    ) {
      return
    }
    editor.update({ busy: true, message: '' })
    try {
      const r = await api<{ event_id: string }>(base + '/minutes/events', {
        method: 'POST',
        body: {
          key: crypto.randomUUID(),
          expected_revision: revision,
          fact_id: f.id,
          action: 'rebind_task',
          field: 'task_lineage',
          value: lineage,
        },
      })
      if (r.event_id) {
        editor.update({ lineage: '' })
        onChange()
      } else {
        editor.update({ message: '没有收到确认回执，请重新核对后再继续。' })
      }
    } catch (e) {
      editor.update({ lineage: '', message: errorMessage(e) })
    } finally {
      editor.update({ busy: false })
    }
  }

  const rawDetails = new Map<string, unknown>()
  for (const [k, v] of [...Object.entries(f.fields ?? {}), ...Object.entries(f.roles ?? {})]) {
    if (labels[k] && readable(v)) rawDetails.set(k, v)
  }
  for (const [k, rev] of Object.entries(f.field_revisions ?? {})) {
    if (k !== 'text' && k !== 'status' && labels[k] && !rawDetails.has(k) && readable(rev.revised_value)) {
      rawDetails.set(k, rev.revised_value)
    }
  }
  const details = Array.from(rawDetails.entries())

  const fieldSourceKeys = Array.from(
    new Set([...Object.keys(f.field_sources ?? {}), ...Object.keys(f.field_revisions ?? {})]),
  ).filter((k) => {
    if (!labels[k]) return false
    const rows = f.field_sources?.[k]
    const rev = f.field_revisions?.[k]
    return (Array.isArray(rows) && rows.length > 0) || Boolean(rev)
  })

  if (f.local_material_only) {
    return (
      <article className="px-5 py-3.5 space-y-1.5">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <p className="text-[13.5px] font-medium text-[var(--text)]">{f.text}</p>
          {f.basis_stale && <BasisStaleBadge />}
        </div>
        {f.document_locator?.doc_id && f.document_locator.chunk_id ? (
          <MinuteLocalAttachment api={api} base={base} locator={f.document_locator} />
        ) : (
          <p className="text-[12.5px] text-[var(--muted)]">此附件已没有可核对的位置。</p>
        )}
      </article>
    )
  }

  const headline = compact ? f.display_text?.trim() : ''
  const wide = (val: string) =>
    Array.from(val).reduce((n, c) => n + (c.codePointAt(0)! <= 0x7f ? 0.5 : 1), 0)

  // Skip compact single-line early exit when f.basis_stale === true so stale warning & details are directly visible (§11.2.3)
  if (!f.basis_stale && headline && headline !== f.text && wide(headline) <= 90) {
    return (
      <article className="px-5 py-3.5 space-y-1.5">
        <p className="text-[13.5px] font-medium text-[var(--text)] whitespace-pre-wrap leading-relaxed">
          {headline}
        </p>
        <LazyDetails
          summary="完整事实、限定与原话"
          summaryClassName="text-[12px] text-[var(--accent-ink)] cursor-pointer"
        >
          {() => (
            <div className="mt-2 rounded-xl border border-[var(--line)] bg-[var(--panel)]/45">
              <MinuteCard
                fact={f}
                editor={editor}
                readOnly={readOnly}
                revision={revision}
                api={api}
                base={base}
                onChange={onChange}
                onLocate={onLocate}
              />
            </div>
          )}
        </LazyDetails>
      </article>
    )
  }

  const statusRev = f.field_revisions?.status
  const textRev = f.field_revisions?.text

  return (
    <article className="px-5 py-3.5 space-y-2">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0 flex-1 space-y-1">
          <p className="whitespace-pre-wrap text-[13.5px] font-medium text-[var(--text)] leading-relaxed">
            {f.text}
          </p>
          {textRev && (
            <p className="text-[12px] text-[var(--muted)]">
              表述经{textRev.source_label || '会后修订'}
              {readable(textRev.original_value)
                ? `（原提取表述：${readable(textRev.original_value)}）`
                : ''}
            </p>
          )}
        </div>
        <div className="flex flex-wrap items-center gap-1.5 shrink-0">
          {f.basis_stale && <BasisStaleBadge />}
          {f.status && states[f.status] && (
            <span className="rounded-full px-2.5 py-0.5 text-[11.5px] font-medium bg-[var(--panel)] text-[var(--muted)] border border-[var(--line)]">
              {states[f.status]}
            </span>
          )}
          {statusRev && (
            <span className="text-[11.5px] text-[var(--muted)]">
              （
              {readable(statusRev.original_value)
                ? `原状态：${readable(statusRev.original_value)} · `
                : ''}
              来源：{statusRev.source_label || '会后修订'}）
            </span>
          )}
        </div>
      </div>

      {compact && wide(f.text) > 90 && (
        <p className="text-[12px] text-[var(--muted)]">
          这条判断较长。为保留条件和否定，已显示完整表述。
        </p>
      )}

      {details.length > 0 && (
        <dl className="flex flex-wrap gap-x-4 gap-y-1 text-[12.5px] text-[var(--body-ink)]">
          {details.map(([k, v], i) => {
            const rev = f.field_revisions?.[k]
            const origText = rev ? readable(rev.original_value) : ''
            return (
              <div key={k + i}>
                <dt className="inline text-[var(--muted)]">{labels[k]}：</dt>
                <dd className="inline">
                  {readable(v)}
                  {rev
                    ? `（${origText ? '原值：' + origText + ' · ' : ''}来源：${rev.source_label || '会后修订'}）`
                    : ''}
                </dd>
              </div>
            )
          })}
        </dl>
      )}

      {f.requires_rebind && (
        <LazyDetails
          className="rounded-xl border border-[var(--warning-line)] bg-[var(--warning-bg)] p-3 text-[12.5px]"
          summaryClassName="font-medium text-[var(--warning)] cursor-pointer"
          summary="任务来源有变动，尚未确认是否延续"
        >
          {() => (
            <>
              <p className="mt-1.5 text-[var(--body-ink)]">
                未确认时不新增待办勾选框。只确认工作沿革，不导入旧勾选或负责人。
              </p>
              {!readOnly && (
                <div className="mt-2 flex flex-wrap items-center gap-2">
                  <label className="inline-flex items-center gap-2">
                    <span>任务沿革</span>
                    <select
                      className="vera-select !h-[30px] !text-[12px]"
                      value={lineage}
                      disabled={busy}
                      onChange={(e) => editor.update({ lineage: e.target.value })}
                    >
                      <option value="">先核对具体工作，再选择</option>
                      {(f.ancestor_options ?? [])
                        .filter((o) => o.id && o.text)
                        .map((o) => (
                          <option key={o.id} value={o.id}>
                            延续：{o.text}
                            {o.scope ? ' · ' + o.scope : ''}
                            {o.deliverable ? ' · 交付：' + o.deliverable : ''}
                          </option>
                        ))}
                      <option value="new">确认为独立新任务，不沿用旧任务</option>
                    </select>
                  </label>
                  <button
                    type="button"
                    className="mac-btn-primary !h-[30px] !px-3 text-[12px]"
                    disabled={busy || !lineage}
                    onClick={() => void rebind()}
                  >
                    确认这项任务的沿革
                  </button>
                </div>
              )}
            </>
          )}
        </LazyDetails>
      )}

      {f.replaces && (
        <p className="text-[12px] text-[var(--muted)]">这是对原有事项的修订；旧结论保留在历史分区。</p>
      )}
      {f.related && (
        <p className="text-[12px] text-[var(--muted)]">
          本场另有相关表述，不代表增加了一个人或一项工作。
        </p>
      )}
      {f.possible_predecessors?.length ? (
        <p className="text-[12px] text-[var(--warning)]">
          有多个可能被更正的既有事项，不能确定是哪一项。
        </p>
      ) : null}

      {!!f.verified_sources?.length && (
        <LazyDetails
          className="text-[12.5px]"
          summaryClassName="cursor-pointer text-[var(--accent-ink)]"
          summary="外部核验来源与日期"
        >
          {() => (
            <div className="mt-1.5 space-y-1 pl-2 text-[var(--body-ink)]">
              {f.verified_sources?.map((src, i) => (
                <div key={i} className="break-all">
                  <p>
                    {src.title || '已核对来源'} · {src.retrieved_at}
                  </p>
                  <p className="text-[12px] text-[var(--muted)]">{src.url}</p>
                </div>
              ))}
            </div>
          )}
        </LazyDetails>
      )}

      {fieldSourceKeys.length > 0 && (
        <LazyDetails
          className="text-[12px]"
          summaryClassName="cursor-pointer text-[var(--muted)] hover:text-[var(--text)]"
          summary="逐字段核对依据"
        >
          {() => (
            <div className="mt-1.5 space-y-2 pl-2">
              {fieldSourceKeys.map((k) => {
                const rev = f.field_revisions?.[k]
                const rows =
                  (Array.isArray(f.field_sources?.[k]) && f.field_sources![k].length > 0
                    ? f.field_sources![k]
                    : rev?.original_source_refs) ?? []
                const currentRaw =
                  k === 'status'
                    ? f.status
                    : k === 'text'
                      ? f.text
                      : (editableRoleFields.has(k) ? f.roles?.[k] : f.fields?.[k]) ?? rev?.revised_value
                const currentText = readable(currentRaw)
                const originalText = rev ? readable(rev.original_value) : ''
                return (
                  <div key={k} className="text-[12.5px] space-y-0.5">
                    <div className="flex flex-wrap items-center gap-2">
                      <strong className="text-[var(--text)]">{labels[k]}</strong>
                      {rev && (
                        <span className="text-[12px] text-[var(--muted)]">
                          {currentText ? `现行值：${currentText} · ` : ''}
                          来源：{rev.source_label || '会后修订'}
                          {originalText ? ` · 原话提取值：${originalText}` : ''}
                        </span>
                      )}
                    </div>
                    {rows.map((r, i) => (
                      <p key={i} className="text-[var(--body-ink)]">
                        {rev ? '原话记录：' : ''}
                        {r.quote}{' '}
                        <button
                          type="button"
                          className="text-[12px] text-[var(--accent-ink)] hover:underline"
                          onClick={() => onLocate(r.segment_id, r.revision)}
                        >
                          查看原话
                        </button>
                      </p>
                    ))}
                  </div>
                )
              })}
            </div>
          )}
        </LazyDetails>
      )}

      {Object.entries(f.variants ?? {})
        .filter(([k, vals]) => ['quantity', 'due', 'polarity'].includes(k) && vals.length > 1)
        .map(([k, vals]) => (
          <details
            key={k}
            className="rounded-xl border border-[var(--warning-line)] bg-[var(--warning-bg)] p-3 text-[12.5px]"
          >
            <summary className="font-medium text-[var(--warning)] cursor-pointer">
              {labels[k]}有不同表述
            </summary>
            <div className="mt-2 space-y-2 text-[var(--body-ink)]">
              {!!f.variant_decisions?.[k] && (
                <p>
                  {f.variant_decisions[k] === 'choose_variant'
                    ? '已人工选择此字段的值。'
                    : '已人工决定保留并列。'}
                </p>
              )}
              <p>可以回到每一条原话选择，也可以保留并列。不会改写原录音、转写或其他事实。</p>
              {vals.map((v, i) => (
                <div key={i} className="flex flex-wrap items-center gap-2">
                  <strong className="text-[var(--text)]">{v.value}</strong>
                  {v.source_refs.map((r, j) => (
                    <button
                      key={j}
                      type="button"
                      className="text-[12px] text-[var(--accent-ink)] hover:underline"
                      onClick={() => onLocate(r.segment_id, r.revision)}
                    >
                      {r.quote}
                    </button>
                  ))}
                  {!readOnly && (
                    <button
                      type="button"
                      className="mac-btn-secondary !h-[26px] !px-2.5 text-[12px]"
                      disabled={busy}
                      onClick={() => void decide(k, i)}
                    >
                      采用「{v.value}」
                    </button>
                  )}
                </div>
              ))}
              {!readOnly && (
                <button
                  type="button"
                  className="mac-btn-secondary !h-[26px] !px-2.5 text-[12px]"
                  disabled={busy}
                  onClick={() => void decide(k)}
                >
                  保留{labels[k]}并列
                </button>
              )}
            </div>
          </details>
        ))}

      {/* Footer metadata & actions */}
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1.5 text-[12px]">
        {typeof f.mentions === 'number' && f.mentions > 0 && (
          <span className="text-[var(--muted)] tabular">
            全场可核实 {f.mentions} 次（不代表个人次数）
          </span>
        )}
        {!!f.mention_sources?.length && (
          <LazyDetails
            className="inline"
            summaryClassName="cursor-pointer text-[var(--muted)] hover:text-[var(--text)]"
            summary="查看计数依据"
          >
            {() => (
              <div className="mt-1 space-y-1 pl-2">
                {f.mention_sources?.map((r, i) => (
                  <p key={i} className="text-[12.5px]">
                    {r.quote}{' '}
                    <button
                      type="button"
                      className="text-[12px] text-[var(--accent-ink)] hover:underline"
                      onClick={() => onLocate(r.segment_id, r.revision)}
                    >
                      定位
                    </button>
                  </p>
                ))}
              </div>
            )}
          </LazyDetails>
        )}
        {!!refs.length && (
          <LazyDetails
            className="w-full"
            summaryClassName="cursor-pointer text-[12px] text-[var(--accent-ink)] font-medium"
            summary={`出处 · ${refs.length} 条`}
          >
            {() => (
              <ul className="mt-2 space-y-2 pl-3">
                {refs.map((r, i) => (
                  <li
                    key={r.segment_id + '-' + i}
                    className="rounded-lg border border-[var(--line)] bg-[var(--panel)]/65 p-2.5 space-y-1"
                  >
                    <blockquote className="text-[12.5px] text-[var(--body-ink)] whitespace-pre-wrap">
                      {r.quote}
                    </blockquote>
                    <div className="flex flex-wrap items-center gap-2 text-[11.5px] text-[var(--muted)]">
                      {r.confirmed_speaker && <span>本条已确认的发言人：{r.confirmed_speaker}</span>}
                      {r.disputed && <span>有转录分歧</span>}
                      {r.relation && labels[r.relation] && <span>{labels[r.relation]}</span>}
                      <button
                        type="button"
                        className="text-[var(--accent-ink)] font-medium hover:underline cursor-pointer tabular"
                        onClick={() => onLocate(r.segment_id, r.revision)}
                      >
                        定位原话{typeof r.start_ms === 'number' ? ' · ' + time(r.start_ms) : ''}
                      </button>
                    </div>
                  </li>
                ))}
              </ul>
            )}
          </LazyDetails>
        )}
        {!readOnly && f.kind !== 'source' && (
          <button
            type="button"
            className="text-[12px] text-[var(--muted)] hover:text-[var(--text)] hover:underline cursor-pointer"
            onClick={() => {
              const next = !edit
              editor.update({ edit: next, message: '', value: next ? getFactFieldValue(f, field, sourceIndex) : '' })
            }}
          >
            {edit ? '跳过确认' : '会后确认或更正'}
          </button>
        )}
        {!readOnly && event && (
          <button
            type="button"
            className="mac-btn-secondary !h-[26px] !px-2.5 text-[12px]"
            disabled={busy}
            onClick={() => void apply(true)}
          >
            撤回本次确认
          </button>
        )}
      </div>

      {!readOnly && edit && (
        <div className="rounded-xl border border-[var(--line)] bg-[var(--panel)]/65 p-3.5 space-y-2.5 text-[12.5px]">
          <p className="text-[var(--muted)]">
            只更正这项事实，不改录音或全场身份。发言人不等于被指派人；没有把握可跳过。
          </p>
          <div className="flex flex-wrap items-center gap-2">
            <label className="inline-flex items-center gap-1.5">
              <span>仅修改此项</span>
              <select
                className="vera-select !h-[32px] !text-[12.5px]"
                value={field}
                onChange={(e) => {
                  const nextField = e.target.value
                  editor.update({ field: nextField, sourceIndex: '', value: getFactFieldValue(f, nextField, '') })
                }}
              >
                {Object.entries({
                  condition: '条件',
                  scope: '范围',
                  text: '事实表述',
                  status: '状态',
                  quantity: '数量',
                  polarity: '肯定或否定',
                  due: '期限',
                  speaker: '某条原话的发言人',
                  assigned: '被指派人',
                  accepted: '认领人',
                  lead: '牵头人',
                  assist: '协助人',
                  team: '团队',
                  initiated: '发起人',
                  recipient: '接收方',
                }).map(([k, v]) => (
                  <option key={k} value={k}>
                    {v}
                  </option>
                ))}
              </select>
            </label>
            {field === 'speaker' && (
              <label className="inline-flex items-center gap-1.5">
                <span>依据的原话</span>
                <select
                  value={sourceIndex}
                  className="vera-select !h-[32px] !text-[12.5px]"
                  onChange={(e) => {
                    const nextIdx = e.target.value
                    const prevDefault = getFactFieldValue(f, 'speaker', sourceIndex)
                    editor.update({
                      sourceIndex: nextIdx,
                      value: !value.trim() || value === prevDefault ? getFactFieldValue(f, 'speaker', nextIdx) : value,
                    })
                  }}
                >
                  <option value="">请明确选择一条原话</option>
                  {f.source_refs?.map((r, i) =>
                    !r.disputed &&
                    ['direct', 'qualified', 'changes', 'repeat'].includes(r.relation ?? 'direct') &&
                    r.quote ? (
                      <option key={i} value={String(i)}>
                        {r.quote}
                      </option>
                    ) : null,
                  )}
                </select>
              </label>
            )}
            {field === 'status' ? (
              <select
                aria-label="确认内容"
                className="vera-select !h-[32px] !text-[12.5px]"
                value={value}
                onChange={(e) => editor.update({ value: e.target.value })}
              >
                <option value="">选择状态</option>
                {[
                  'stated',
                  'proposed',
                  'assigned',
                  'accepted',
                  'conditional',
                  'done',
                  'cancelled',
                  'superseded',
                  'disputed',
                ].map((x) => (
                  <option key={x} value={x}>
                    {states[x]}
                  </option>
                ))}
              </select>
            ) : (
              <input
                className="vera-field !h-[32px] !w-[200px]"
                aria-label="确认内容"
                value={value}
                onChange={(e) => editor.update({ value: e.target.value })}
                placeholder={field === 'speaker' ? '本人或有依据的发言人' : '填写有依据的值'}
              />
            )}
            <span role="status" className="text-[12px] text-[var(--muted)]">
              {hasFieldChange ? '已修改' : '未修改'}
            </span>
            <button
              type="button"
              className="mac-btn-primary !h-[32px] !px-3 text-[12.5px]"
              disabled={
                busy || !trimmedValue || !hasFieldChange || (field === 'speaker' && sourceIndex === '')
              }
              onClick={() => void apply()}
            >
              确认本项
            </button>
          </div>
        </div>
      )}

      {message && (
        <p role="alert" className="text-[12.5px] text-[var(--danger)]">
          {message}
        </p>
      )}
    </article>
  )
})

export function LivePersonalNotes({ api, meetingId, displayShared = false }: { api: LocalApi; meetingId: string; displayShared?: boolean }) {
  const [open, setOpen] = useState(false)
  if (displayShared) return null
  return (
    <div className="mb-3 space-y-2">
      <button
        type="button"
        className="mac-btn-secondary !h-[30px] !px-3 text-[12.5px]"
        aria-expanded={open}
        onClick={() => setOpen(!open)}
      >
        写我的手记
      </button>
      {open && (
        <div className="rounded-[14px] border border-[var(--line)] bg-[var(--raised)] p-4">
          <PersonalNotes api={api} base={'/live/v2/meetings/' + encodeURIComponent(meetingId)} />
        </div>
      )}
    </div>
  )
}

const PERSONAL_BRIEF_VIRTUAL_THRESHOLD = 40

const PersonalBriefSectionList = memo(function PersonalBriefSectionList({
  sectionKey,
  items,
  onLocate,
}: {
  sectionKey: string
  items: MinuteItem[]
  onLocate: (sid: string, revision?: number) => void
}) {
  const listRef = useRef<HTMLDivElement | null>(null)
  const [noScrollContainer, setNoScrollContainer] = useState(false)
  const wantsVirtualization = items.length > PERSONAL_BRIEF_VIRTUAL_THRESHOLD
  const getItemKey = useCallback((idx: number) => items[idx]?.id ?? String(idx), [items])
  const virtual = useVirtualWindow({
    count: wantsVirtualization && !noScrollContainer ? items.length : 0,
    estimateSize: 34,
    listRef,
    overscan: 8,
    threshold: PERSONAL_BRIEF_VIRTUAL_THRESHOLD,
    resetKey: `${sectionKey}:${items.length}`,
    resetScroll: false,
    measureVariable: true,
    getItemKey,
  })
  const bindScroll = virtual.scrollRef
  useLayoutEffect(() => {
    if (!wantsVirtualization) {
      setNoScrollContainer(false)
      return
    }
    const target = findScrollableAncestor(listRef.current)
    bindScroll(target)
    setNoScrollContainer(target === null)
  }, [wantsVirtualization, bindScroll])

  return (
    <div ref={listRef} className="flex flex-col">
      {virtual.paddingTop > 0 && (
        <div aria-hidden="true" className="shrink-0" style={{ height: virtual.paddingTop }} />
      )}
      {(virtual.isVirtualized ? items.slice(virtual.startIndex, virtual.endIndex) : items).map(
        (row) => (
          <div
            key={row.id}
            ref={virtual.isVirtualized ? virtual.getItemRef(row.id) : undefined}
            className="text-[13px] py-1 whitespace-pre-wrap text-[var(--body-ink)] flex flex-wrap items-center gap-2"
          >
            <span>
              {row.text}
              {row.status && states[row.status] ? ' · ' + states[row.status] : ''}
            </span>
            {row.basis_stale && <BasisStaleBadge />}
            {row.source_refs?.[0] && (
              <button
                type="button"
                className="text-[12px] text-[var(--accent-ink)] hover:underline"
                onClick={() => onLocate(row.source_refs![0].segment_id, row.source_refs![0].revision)}
              >
                出处
              </button>
            )}
          </div>
        ),
      )}
      {virtual.paddingBottom > 0 && (
        <div aria-hidden="true" className="shrink-0" style={{ height: virtual.paddingBottom }} />
      )}
    </div>
  )
})

function PersonalBrief({
  api,
  base,
  onLocate,
}: {
  api: LocalApi
  base: string
  onLocate: (sid: string, revision?: number) => void
}) {
  const [data, setData] = useState<{
    complete?: boolean
    sections?: Record<string, MinuteItem[]>
  } | null>(null)
  const [err, setErr] = useState('')

  useEffect(() => {
    let live = true
    api<typeof data>(base + '/personal-brief', { fresh: true })
      .then((v) => {
        if (live) setData(v)
      })
      .catch((e) => {
        if (live) setErr(errorMessage(e))
      })
    return () => {
      live = false
    }
  }, [api, base])

  if (err) {
    return (
      <p role="alert" className="text-[12.5px] text-[var(--danger)]">
        {err}
      </p>
    )
  }
  if (!data) {
    return (
      <p role="status" className="text-[12.5px] text-[var(--muted)]">
        正在读取个人会议笔记…
      </p>
    )
  }

  return (
    <div className="space-y-3 text-[13px]">
      <p className="text-[12px] text-[var(--muted)]">
        自动整理的本人工作页，与手工输入的手记分开保存。若本人身份未核实，「与我相关」可能为空；请查「全部工作」。
      </p>
      {!data.complete && <p className="text-[12.5px] text-[var(--warning)]">个人会议笔记尚未完整生成。</p>}
      {Object.entries(data.sections ?? {}).map(([k, items]) => (
        <LazyDetails
          key={k}
          defaultOpen={k === 'focus' || k === 'personal'}
          className="space-y-1.5"
          summaryClassName="text-[13px] font-semibold text-[var(--text)] cursor-pointer"
          summary={`${sections[k as Section] ?? (k === 'personal' ? '与我相关' : '其他')} · ${Array.isArray(items) ? items.length : 0} 项`}
        >
          {() =>
            Array.isArray(items) ? (
              <PersonalBriefSectionList sectionKey={k} items={items} onLocate={onLocate} />
            ) : null
          }
        </LazyDetails>
      ))}
    </div>
  )
}

interface PreparedNote {
  note: Note
  summary: string
}

const PersonalNoteRow = memo(function PersonalNoteRow({
  note,
  summary,
  isOpen,
  isRemoving,
  hasDraft,
  busy,
  itemRef,
  onToggleOpen,
  onEdit,
  onRequestRemove,
  onCancelRemove,
  onConfirmRemove,
}: {
  note: Note
  summary: string
  isOpen: boolean
  isRemoving: boolean
  hasDraft: boolean
  busy: boolean
  itemRef?: (el: HTMLElement | null) => void
  onToggleOpen: (noteId: string, nextOpen: boolean) => void
  onEdit: (note: Note) => void
  onRequestRemove: (noteId: string) => void
  onCancelRemove: () => void
  onConfirmRemove: (note: Note) => void
}) {
  return (
    <div ref={itemRef}>
      <details
        open={isOpen}
        onToggle={(e) => {
          const next = e.currentTarget.open
          if (next !== isOpen) onToggleOpen(note.id, next)
        }}
        className="rounded-lg border border-[var(--line)] bg-[var(--raised)] px-3 py-2"
      >
        <summary
          className="cursor-pointer font-medium text-[var(--text)]"
          onClick={(e) => {
            e.preventDefault()
            onToggleOpen(note.id, !isOpen)
          }}
        >
          {summary}
        </summary>
        {isOpen ? (
          <>
            <p className="mt-1.5 whitespace-pre-wrap text-[var(--body-ink)]">{note.text}</p>
            <div className="mt-2 flex flex-wrap items-center gap-2">
              <button
                type="button"
                className="mac-btn-secondary !h-[26px] !px-2.5 text-[12px]"
                disabled={hasDraft}
                onClick={() => onEdit(note)}
              >
                编辑这条手记
              </button>
              <button
                type="button"
                className="mac-btn-secondary !h-[26px] !px-2.5 text-[12px]"
                disabled={hasDraft || busy}
                onClick={() => onRequestRemove(note.id)}
              >
                删除这条手记…
              </button>
            </div>
            {isRemoving && (
              <div className="mt-2 rounded-lg border border-[var(--danger-line)] bg-[var(--danger-bg)] p-2.5 space-y-2 text-[12px]">
                <p className="text-[var(--danger)]">只删除本机这条手记。库中已写出的副本不会被删除。</p>
                <div className="flex items-center gap-2">
                  <button
                    type="button"
                    className="mac-btn-danger !h-[26px] !px-2.5 text-[12px]"
                    disabled={busy}
                    onClick={() => onConfirmRemove(note)}
                  >
                    确认删除本机手记
                  </button>
                  <button
                    type="button"
                    className="mac-btn-secondary !h-[26px] !px-2.5 text-[12px]"
                    onClick={onCancelRemove}
                  >
                    保留
                  </button>
                </div>
              </div>
            )}
          </>
        ) : null}
      </details>
    </div>
  )
})

const PersonalNotesList = memo(function PersonalNotesList({
  entries,
  openNoteIds,
  hasDraft,
  busy,
  removeId,
  onToggleOpen,
  onEdit,
  onRequestRemove,
  onCancelRemove,
  onConfirmRemove,
}: {
  entries: PreparedNote[]
  openNoteIds: Set<string>
  hasDraft: boolean
  busy: boolean
  removeId: string
  onToggleOpen: (noteId: string, nextOpen: boolean) => void
  onEdit: (note: Note) => void
  onRequestRemove: (noteId: string) => void
  onCancelRemove: () => void
  onConfirmRemove: (note: Note) => void
}) {
  const getItemKey = useCallback((idx: number) => entries[idx].note.id, [entries])
  const virtual = useVirtualWindow({
    count: entries.length,
    estimateSize: 44,
    itemGap: 10,
    threshold: 40,
    overscan: 6,
    measureVariable: true,
    getItemKey,
  })

  if (entries.length === 0) return null

  const visible = virtual.isVirtualized
    ? entries.slice(virtual.startIndex, virtual.endIndex)
    : entries

  const rows = visible.map(({ note: n, summary }) => (
    <PersonalNoteRow
      key={n.id}
      note={n}
      summary={summary}
      isOpen={openNoteIds.has(n.id)}
      isRemoving={removeId === n.id}
      hasDraft={hasDraft}
      busy={busy}
      itemRef={virtual.isVirtualized ? virtual.getItemRef(n.id) : undefined}
      onToggleOpen={onToggleOpen}
      onEdit={onEdit}
      onRequestRemove={onRequestRemove}
      onCancelRemove={onCancelRemove}
      onConfirmRemove={onConfirmRemove}
    />
  ))

  if (virtual.isVirtualized) {
    return (
      <div
        ref={virtual.scrollRef}
        className="max-h-[360px] overflow-y-auto vera-scroll pr-1"
      >
        <div
          className="space-y-2.5"
          style={{ paddingTop: virtual.paddingTop, paddingBottom: virtual.paddingBottom }}
        >
          {rows}
        </div>
      </div>
    )
  }

  return <div className="space-y-2.5">{rows}</div>
})

export function PersonalNotes({ api, base }: { api: LocalApi; base: string }) {
  const [removeId, setRemoveId] = useState('')
  const [openNoteIds, setOpenNoteIds] = useState<Set<string>>(() => new Set())
  const [offset, setOffset] = useState('')
  const [notes, setNotes] = useState<Note[]>([])
  const [draft, setDraft] = useState('')
  const [selected, setSelected] = useState<Note | null>(null)
  const [message, setMessage] = useState('')
  const [busy, setBusy] = useState(false)
  const [refresh, setRefresh] = useState(0)
  const busyRef = useRef(busy)
  busyRef.current = busy
  const removeIdRef = useRef(removeId)
  removeIdRef.current = removeId

  useEffect(() => {
    setOpenNoteIds(new Set())
  }, [base])

  useEffect(() => {
    let live = true
    api<{ notes: Note[] }>(base + '/personal-notes', { fresh: true })
      .then((v) => {
        if (live) setNotes(v.notes)
      })
      .catch((e) => {
        if (live) setMessage(errorMessage(e))
      })
    return () => {
      live = false
    }
  }, [api, base, refresh])

  const preparedNotes = useMemo<PreparedNote[]>(
    () =>
      notes.map((n) => {
        const nl = n.text.indexOf('\n')
        const firstLine = nl === -1 ? n.text : n.text.slice(0, nl)
        return {
          note: n,
          summary: `${n.offset_ms != null ? time(n.offset_ms) + ' · ' : ''}${firstLine}`,
        }
      }),
    [notes],
  )

  async function save() {
    if (!draft.trim() || busy) return
    const stamp = offset.trim()
    if (stamp && !/^\d{1,4}:[0-5]\d:[0-5]\d$/.test(stamp)) {
      setMessage('时间点请写为 时:分:秒，例如 00:12:30。')
      return
    }
    const offset_ms = stamp
      ? stamp.split(':').map(Number).reduce((n, x) => n * 60 + x, 0) * 1000
      : null
    setBusy(true)
    setMessage('')
    try {
      await api(base + '/personal-notes/' + encodeURIComponent(selected?.id ?? crypto.randomUUID()), {
        method: 'PUT',
        body: { text: draft, expected_revision: selected?.revision ?? 0, offset_ms },
      })
      setDraft('')
      setOffset('')
      setSelected(null)
      setRefresh((n) => n + 1)
      setMessage('手记已保存在本机。')
    } catch (e) {
      setMessage(
        e instanceof ApiError && e.status === 409
          ? '此条手记已更新；草稿已保留，请核对后再编辑。'
          : errorMessage(e),
      )
    } finally {
      setBusy(false)
    }
  }

  const remove = useCallback(async (n: Note) => {
    if (busyRef.current || removeIdRef.current !== n.id) return
    setBusy(true)
    setMessage('')
    try {
      await api(base + '/personal-notes/' + encodeURIComponent(n.id), {
        method: 'DELETE',
        body: { expected_revision: n.revision },
      })
      setRemoveId('')
      setOpenNoteIds((prev) => {
        if (!prev.has(n.id)) return prev
        const next = new Set(prev)
        next.delete(n.id)
        return next
      })
      setRefresh((r) => r + 1)
      setMessage('已删除本机手记；不会删除之前已导出的文件或第三方副本。')
    } catch (e) {
      setMessage(
        e instanceof ApiError && e.status === 409
          ? '手记已更改，没有删除。请重新核对。'
          : errorMessage(e),
      )
    } finally {
      setBusy(false)
    }
  }, [api, base])

  const handleToggleNoteOpen = useCallback((noteId: string, nextOpen: boolean) => {
    setOpenNoteIds((prev) => {
      if (prev.has(noteId) === nextOpen) return prev
      const next = new Set(prev)
      if (nextOpen) next.add(noteId)
      else next.delete(noteId)
      return next
    })
  }, [])

  const handleEditNote = useCallback((n: Note) => {
    setSelected(n)
    setDraft(n.text)
    setOffset(n.offset_ms != null ? time(n.offset_ms) : '')
    setMessage('')
  }, [])

  const handleRequestRemove = useCallback((id: string) => {
    setRemoveId(id)
  }, [])

  const handleCancelRemove = useCallback(() => {
    setRemoveId('')
  }, [])

  const hasDraft = Boolean(draft)

  return (
    <div className="space-y-2.5 text-[13px]">
      <p className="text-[12px] text-[var(--muted)]">
        手记单独保存在 Vera，不计入会议原话，也不随纪要写入笔记库。
      </p>
      <PersonalNotesList
        entries={preparedNotes}
        openNoteIds={openNoteIds}
        hasDraft={hasDraft}
        busy={busy}
        removeId={removeId}
        onToggleOpen={handleToggleNoteOpen}
        onEdit={handleEditNote}
        onRequestRemove={handleRequestRemove}
        onCancelRemove={handleCancelRemove}
        onConfirmRemove={remove}
      />
      <label className="block space-y-1">
        <span className="text-[12.5px] font-medium text-[var(--body-ink)]">
          {selected ? '编辑手记' : '新手记'}
        </span>
        <textarea
          className="vera-field !h-auto block w-full py-2"
          rows={3}
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
        />
      </label>
      <label className="block space-y-1">
        <span className="text-[12.5px] font-medium text-[var(--body-ink)]">时间点（可选）</span>
        <input
          className="vera-field !h-[32px] max-w-[180px]"
          value={offset}
          onChange={(e) => setOffset(e.target.value)}
          placeholder="00:12:30"
        />
      </label>
      <div className="flex items-center gap-2">
        <button
          type="button"
          className="mac-btn-primary !h-[30px] !px-3 text-[12.5px]"
          disabled={busy || !draft.trim()}
          onClick={() => void save()}
        >
          保存手记
        </button>
        {selected && (
          <button
            type="button"
            className="mac-btn-secondary !h-[30px] !px-3 text-[12.5px]"
            onClick={() => {
              setDraft('')
              setOffset('')
              setSelected(null)
            }}
          >
            取消编辑
          </button>
        )}
      </div>
      {message && (
        <p role="status" className="text-[12.5px] text-[var(--body-ink)]">
          {message}
        </p>
      )}
    </div>
  )
}
