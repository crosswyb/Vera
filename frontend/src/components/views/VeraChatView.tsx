import {LocalVaultLookup} from '../meeting/LocalVaultLookup'
import {useSpeakerLease,validStamp} from '../../lib/speakerViewLease'
import React, { forwardRef, useCallback, useEffect, useImperativeHandle, useLayoutEffect, useMemo, useRef, useState } from 'react'
import {
  ChevronDown,
  EyeOff,
  FileText,
  MessageSquarePlus,
  PanelLeft,
  Plus,
  Quote,
  Send,
  SlidersHorizontal,
  Trash2,
} from 'lucide-react'
import { RangeSlider } from '../liquid-glass/controls/RangeSlider'
import { MarkdownView } from '../common/MarkdownView'
import { useVirtualWindow } from '../../hooks/useVirtualWindow'
import type {
  AskCitation,
  AskCoverageMeeting,
  AskModelProfile,
  AskPendingAnswer,
  AskSessionDetail,
  AskSessionSummary,
  AskTurn,
  MeetingRecord,
} from '../../lib/types'
import { audioTime, formatShortClock, formatTime, segmentTime } from '../../lib/format'

function citationTitle(cit: AskCitation, fallback: string): string {
  return cit.title || cit.meeting_title || cit.label || fallback
}

// A session's origin is immutable. Newer turns record a separate user choice.
// '' selects all meetings. null means we cannot safely infer that choice.
function savedScope(session: AskSessionDetail): string | null {
  if (session.pending_answer) return null
  const turn = session.turns?.at(-1)
  // Revising evidence retains the meeting. Deleting it redacts the ID, even
  // though scope_explicit can still be true. Never interpret that as "all".
  if (turn?.status === 'forgotten' || turn?.state === 'forgotten') return turn.meeting_id || null
  if (turn?.scope_explicit === true) return turn.meeting_id === null ? '' : turn.meeting_id || null
  // Legacy implicit turns follow the session origin, not an earlier turn.
  return session.meeting_id || turn?.meeting_id || (session.meeting_id === null ? '' : null)
}

const PRE_SESSION_DRAFT = 'draft:new'

function citationQuote(cit: AskCitation): string {
  return cit.text || cit.quote || ''
}

function citationTimestamp(cit: AskCitation): string {
  if (cit.source === 'file' && typeof cit.audio_start_ms === 'number' && Number.isFinite(cit.audio_start_ms)) {
    return audioTime(cit.audio_start_ms)
  }
  const rawTime = segmentTime({
    source: cit.source || '',
    occurred_at: cit.occurred_at,
    received_at: cit.received_at,
  })
  if (rawTime !== undefined && rawTime !== null && rawTime !== '') {
    const formatted = formatShortClock(rawTime)
    if (formatted !== '--:--:--') return formatted
  }
  if (typeof cit.audio_start_ms === 'number' && Number.isFinite(cit.audio_start_ms)) {
    return audioTime(cit.audio_start_ms)
  }
  return ''
}

function answerTitles(turn: AskTurn): string[] {
  const coverage = Array.isArray(turn.coverage) ? turn.coverage : turn.coverage?.meetings ?? []
  return [
    ...coverage.map((source) => source.title),
    ...(turn.citations ?? []).map((source) => source.title || source.meeting_title || ''),
  ]
}

function formatCoverageLabel(turn: AskTurn): string {
  const citedTitles: string[] = []
  const seenIds = new Set<string>()
  for (const cit of turn.citations ?? []) {
    const title = cit.title || cit.meeting_title
    const key = cit.meeting_id || title
    if (key && title && !seenIds.has(key)) {
      seenIds.add(key)
      citedTitles.push(title)
    }
  }
  if (citedTitles.length > 0) {
    return `回答依据 · ${citedTitles.join('、')}`
  }
  const cov = turn.coverage
  if (Array.isArray(cov) && cov.length > 0) {
    const names = cov.map((m: AskCoverageMeeting) => m.title).filter(Boolean)
    if (names.length > 0) return `已查阅 · ${names.join('、')}`
  } else if (cov && !Array.isArray(cov)) {
    if (cov.label) return cov.label
    if (cov.meetings && cov.meetings.length > 0) {
      const names = cov.meetings.map((m) => m.title).filter(Boolean)
      if (names.length > 0) return `已查阅 · ${names.join('、')}`
    }
  }
  return ''
}

export interface VeraChatViewProps {
  allowLocalVault?:boolean
  api: <T = unknown>(path: string, opts?: { method?: 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE'; body?: unknown }) => Promise<T>
  meetings: MeetingRecord[]
  initialSessionId?: string | null
  initialMeetingId?: string | null
  meetingEntryId?: string | null
  onNotify: (msg: string) => void
  onOpenSettingsAI: () => void
  onOpenTranscriptSource: (meetingId: string, segmentId: string) => void
  onOpenSummaryRevision: (meetingId: string, anchor?: string) => void
  onOpenAnswerFeedback: (opts: {
    meetingId: string
    sessionId: string
    turnId: string
    sourceMeetingId?: string
  }) => void
  onOpenManualQuestion?: (meetingId: string, prefill: string) => void
  displayShared?: boolean
  onExitDisplayShared?: () => void
}

interface VeraChatComposerHandle {
  getDraft: () => string
  clearDraft: (sessionId: string) => void
  restoreDraftIfEmpty: (sessionId: string | null, value: string) => void
}

interface VeraChatComposerProps {
  sessionId: string | null
  busy: boolean
  statusMsg: string
  statusIsError: boolean
  meetings: MeetingRecord[]
  scopeMeetingId: string | null
  scopeMeeting: MeetingRecord | null
  models: AskModelProfile[]
  selectedModelId: string
  selectedEffort: string
  onSelectScope: (meetingId: string) => void
  onSelectModel: (modelId: string) => void
  onSelectEffort: (effort: string) => void
  onSubmitQuestion: (question: string) => Promise<void>
  onOpenManualQuestion?: (meetingId: string, prefill: string) => void
  displayShared?: boolean
  onExitDisplayShared?: () => void
}

const VeraChatComposer = React.memo(
  forwardRef<VeraChatComposerHandle, VeraChatComposerProps>(function VeraChatComposer(
    {
      sessionId,
      busy,
      statusMsg,
      statusIsError,
      meetings,
      scopeMeetingId,
      scopeMeeting,
      models,
      selectedModelId,
      selectedEffort,
      onSelectScope,
      onSelectModel,
      onSelectEffort,
      onSubmitQuestion,
      onOpenManualQuestion,
    },
    ref,
  ) {
    // Keep unsent text local to this mounted view, including the pre-session draft.
    const [drafts, setDrafts] = useState(() => new Map<string | null, string>())
    const draft = drafts.get(sessionId) ?? ''
    const scopeUnavailable = scopeMeetingId !== '' && !scopeMeeting
    const writeDraft = useCallback((id: string | null, value: string, onlyIfEmpty = false) => {
      setDrafts((previous) => {
        const current = previous.get(id) ?? ''
        if (current === value || (onlyIfEmpty && current.trim())) return previous
        const next = new Map(previous)
        if (value) next.set(id, value)
        else next.delete(id)
        return next
      })
    }, [])
    const [scopeOpen, setScopeOpen] = useState(false)
    const [scopeSearch, setScopeSearch] = useState('')
    const [modelPickerOpen, setModelPickerOpen] = useState(false)
    const draftRef = useRef(draft)
    draftRef.current = draft
    const submittingRef = useRef<{ sessionId: string | null } | null>(null)
    const scopePopoverRef = useRef<HTMLDivElement | null>(null)
    const modelPopoverRef = useRef<HTMLDivElement | null>(null)
    const scopeListRef = useRef<HTMLDivElement | null>(null)
    const scopeItemsRef = useRef<HTMLDivElement | null>(null)

    useImperativeHandle(
      ref,
      () => ({
        getDraft: () => draftRef.current,
        clearDraft: (id: string) => writeDraft(id, ''),
        restoreDraftIfEmpty: (id: string | null, value: string) => writeDraft(id, value, true),
      }),
      [writeDraft],
    )

    useEffect(() => {
      if (!scopeOpen && !modelPickerOpen) return
      const handleMouseDown = (event: MouseEvent) => {
        const target = event.target as Node | null
        if (scopeOpen && scopePopoverRef.current && target && !scopePopoverRef.current.contains(target)) {
          setScopeOpen(false)
        }
        if (modelPickerOpen && modelPopoverRef.current && target && !modelPopoverRef.current.contains(target)) {
          setModelPickerOpen(false)
        }
      }
      const handleKeyDown = (event: KeyboardEvent) => {
        if (event.key === 'Escape') {
          setScopeOpen(false)
          setModelPickerOpen(false)
        }
      }
      document.addEventListener('mousedown', handleMouseDown)
      document.addEventListener('keydown', handleKeyDown)
      return () => {
        document.removeEventListener('mousedown', handleMouseDown)
        document.removeEventListener('keydown', handleKeyDown)
      }
    }, [scopeOpen, modelPickerOpen])

    const filteredScopeMeetings = useMemo(() => {
      if (!scopeOpen) return []
      const q = scopeSearch.trim().toLowerCase()
      if (!q) return meetings
      return meetings.filter((m) => m.title.toLowerCase().includes(q))
    }, [scopeOpen, meetings, scopeSearch])

    const scopeVirtual = useVirtualWindow({
      count: filteredScopeMeetings.length,
      estimateSize: 30,
      itemGap: 2,
      scrollRef: scopeListRef,
      listRef: scopeItemsRef,
      overscan: 8,
      threshold: 80,
      resetKey: `${scopeOpen ? 1 : 0}:${scopeSearch}`,
    })

    const activeModel = useMemo(
      () => models.find((m) => m.id === selectedModelId) ?? null,
      [models, selectedModelId],
    )
    const efforts = activeModel?.efforts ?? []
    const effortIndex = Math.max(0, efforts.indexOf(selectedEffort))

    const handleSubmit = async (e?: React.FormEvent) => {
      e?.preventDefault()
      const question = draftRef.current.trim()
      if (!question || busy || scopeUnavailable || submittingRef.current?.sessionId === sessionId) return
      const attempt = { sessionId }
      submittingRef.current = attempt
      writeDraft(sessionId, '')
      try {
        await onSubmitQuestion(question)
      } finally {
        if (submittingRef.current === attempt) submittingRef.current = null
      }
    }

    return (
      <form
        id="ask-form"
        onSubmit={handleSubmit}
        className="px-6 py-4 border-t border-[var(--line)] bg-[var(--surface)] shrink-0"
      >
        <div className="max-w-[780px] mx-auto space-y-2.5">
          {statusMsg && (
            <p
              role="status"
              className={`text-[12.5px] ${statusIsError ? 'text-[var(--danger)]' : 'text-[var(--muted)]'}`}
            >
              {statusMsg}
            </p>
          )}
          <textarea
            id="ask-input"
            aria-label="向 Vera 提问"
            rows={2}
            maxLength={1000}
            value={draft}
            disabled={busy}
            placeholder="输入问题…（Enter 发送，Shift+Enter 换行）"
            onChange={(e) => writeDraft(sessionId, e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
                e.preventDefault()
                void handleSubmit()
              }
            }}
            className="mac-textarea resize-none"
          />
          <div className="flex flex-wrap items-center justify-between gap-2 relative">
            <div className="flex items-center gap-2">
              {/* Scope picker */}
              <div ref={scopePopoverRef} className="relative">
                <button
                  id="ask-scope-button"
                  type="button"
                  disabled={busy}
                  aria-expanded={scopeOpen}
                  onClick={() => {
                    setScopeOpen((v) => !v)
                    setModelPickerOpen(false)
                  }}
                  className="mac-btn-secondary !h-[32px] !px-3 text-[12.5px]"
                >
                  <span className="max-w-[180px] truncate">
                    {scopeUnavailable ? '请选择范围' : scopeMeeting?.title ?? '全部会议'}
                  </span>
                  <ChevronDown className="w-3.5 h-3.5 text-[var(--muted)]" />
                </button>
                {scopeOpen && (
                  <div className="absolute left-0 bottom-10 w-[280px] rounded-2xl border border-[var(--border)] bg-[var(--surface)] shadow-[0_16px_40px_rgba(15,23,42,0.18)] p-2.5 space-y-2 z-40">
                    <input
                      type="search"
                      aria-label="搜索会议名称"
                      value={scopeSearch}
                      onChange={(e) => setScopeSearch(e.target.value)}
                      placeholder="搜索会议名称…"
                      className="vera-field !py-1.5 text-[12.5px]"
                    />
                    <div
                      ref={scopeVirtual.scrollRef}
                      className="max-h-52 overflow-y-auto vera-scroll"
                    >
                      <button
                        type="button"
                        onClick={() => {
                          onSelectScope('')
                          setScopeOpen(false)
                        }}
                        className={`w-full mb-0.5 text-left px-2.5 py-1.5 rounded-lg text-[12.5px] ${
                          scopeMeetingId === ''
                            ? 'bg-[var(--accent-soft)] text-[var(--accent-ink)] font-medium'
                            : 'hover:bg-[var(--hover)]'
                        }`}
                      >
                        全部会议
                      </button>
                      <div ref={scopeItemsRef} className="flex flex-col">
                        {scopeVirtual.paddingTop > 0 && (
                          <div aria-hidden="true" className="shrink-0" style={{ height: scopeVirtual.paddingTop }} />
                        )}
                        {filteredScopeMeetings
                          .slice(scopeVirtual.startIndex, scopeVirtual.endIndex)
                          .map((m, offset) => {
                            const idx = scopeVirtual.startIndex + offset
                            return (
                              <button
                                key={m.id}
                                type="button"
                                onClick={() => {
                                  onSelectScope(m.id)
                                  setScopeOpen(false)
                                }}
                                className={`${idx < filteredScopeMeetings.length - 1 ? 'mb-0.5 ' : ''}w-full text-left px-2.5 py-1.5 rounded-lg text-[12.5px] truncate ${
                                  scopeMeetingId === m.id
                                    ? 'bg-[var(--accent-soft)] text-[var(--accent-ink)] font-medium'
                                    : 'hover:bg-[var(--hover)]'
                                }`}
                              >
                                {m.title}
                              </button>
                            )
                          })}
                        {scopeVirtual.paddingBottom > 0 && (
                          <div aria-hidden="true" className="shrink-0" style={{ height: scopeVirtual.paddingBottom }} />
                        )}
                      </div>
                    </div>
                  </div>
                )}
              </div>

              {/* Model & reasoning effort picker */}
              <div ref={modelPopoverRef} className="relative">
                <button
                  id="ask-model-button"
                  type="button"
                  aria-expanded={modelPickerOpen}
                  onClick={() => {
                    setModelPickerOpen((v) => !v)
                    setScopeOpen(false)
                  }}
                  className="mac-btn-secondary !h-[32px] !px-3 text-[12.5px]"
                >
                  <SlidersHorizontal className="w-3.5 h-3.5 text-[var(--muted)]" />
                  <span>
                    {activeModel ? activeModel.name : '默认模型'}
                    {selectedEffort ? ` · ${selectedEffort}` : ''}
                  </span>
                </button>
                {modelPickerOpen && (
                  <div className="absolute left-0 bottom-10 w-[290px] rounded-2xl border border-[var(--border)] bg-[var(--surface)] shadow-[0_16px_40px_rgba(15,23,42,0.18)] p-3.5 space-y-3 z-40">
                    <div className="space-y-1">
                      <div className="text-[11.5px] font-medium text-[var(--muted)]">选择模型</div>
                      {models.length === 0 ? (
                        <p className="text-[12px] text-[var(--muted)]">暂无可用模型配置</p>
                      ) : (
                        models.map((prof) => (
                          <button
                            key={prof.id}
                            type="button"
                            onClick={() => {
                              onSelectModel(prof.id)
                              if (!prof.efforts || prof.efforts.length <= 1) {
                                setModelPickerOpen(false)
                              }
                            }}
                            className={`w-full text-left px-2.5 py-1.5 rounded-lg text-[12.5px] ${
                              prof.id === selectedModelId
                                ? 'bg-[var(--accent-soft)] text-[var(--accent-ink)] font-medium'
                                : 'hover:bg-[var(--hover)]'
                            }`}
                          >
                            {prof.name}
                          </button>
                        ))
                      )}
                    </div>
                    {efforts.length > 1 && (
                      <div className="space-y-1.5 pt-2 border-t border-[var(--line)]">
                        <div className="flex items-center justify-between text-[12px]">
                          <span className="text-[var(--muted)]">推理强度</span>
                          <span className="font-medium text-[var(--text)]">{selectedEffort}</span>
                        </div>
                        <div className="rounded-xl bg-[var(--panel)] px-3 py-2">
                          <RangeSlider
                            min={0}
                            max={efforts.length - 1}
                            step={1}
                            value={effortIndex}
                            restFrost={0.35}
                            label="推理强度"
                            onChange={(v) => onSelectEffort(efforts[Math.round(v)] || '')}
                          />
                        </div>
                      </div>
                    )}
                  </div>
                )}
              </div>

              {scopeMeetingId && scopeMeeting && onOpenManualQuestion && (
                <button
                  type="button"
                  onClick={() => onOpenManualQuestion(scopeMeetingId, draft.trim())}
                  className="text-[12px] text-[var(--accent-ink)] hover:underline px-1.5"
                >
                  转为本场查证问题
                </button>
              )}
            </div>

            <button
              type="submit"
              disabled={busy || scopeUnavailable || !draft.trim()}
              className="mac-btn-primary"
            >
              <Send className="w-3.5 h-3.5" />
              <span>{busy ? '正在整理…' : '发送'}</span>
            </button>
          </div>
        </div>
      </form>
    )
  }),
)

const EMPTY_APPROVE_CITATIONS: Array<{ title: string; ts: string; quote: string }> = []
const EMPTY_DISPLAY_CITATIONS: Array<{
  cit: AskCitation
  title: string
  ts: string
  quote: string
  clickable: boolean
}> = []

interface VeraSessionItemProps {
  session: AskSessionSummary
  active: boolean
  busy: boolean
  onSelect: (sessionId: string, buttonEl: HTMLButtonElement) => void
}

const VeraSessionItem = React.memo(function VeraSessionItem({
  session,
  active,
  busy,
  onSelect,
}: VeraSessionItemProps) {
  const formattedTime = useMemo(
    () => (session.updated_at ? formatTime(session.updated_at) : ''),
    [session.updated_at],
  )
  return (
    <button
      type="button"
      disabled={busy}
      onClick={(e) => onSelect(session.session_id, e.currentTarget)}
      className={`w-full text-left rounded-xl px-3 py-2 text-[12.5px] transition disabled:opacity-60 ${
        active
          ? 'bg-[var(--surface)] border border-[var(--border)] text-[var(--text)] font-medium shadow-[0_1px_2px_rgba(15,23,42,0.05)]'
          : 'text-[var(--body-ink)] hover:bg-[var(--hover)]'
      }`}
    >
      <div className="truncate">
        {session.title || '新对话'}
        {session.pending_answer && (
          <span className="ml-1 text-[11px] text-[var(--muted)]">
            · {session.pending_answer === 'ready' ? '有待查看回答' : '回答生成中'}
          </span>
        )}
      </div>
      {formattedTime && (
        <div className="text-[11px] text-[var(--muted)] mono-num mt-0.5">
          {formattedTime}
        </div>
      )}
    </button>
  )
})

interface V31QuoteRef {
  meeting_id?: string
  meeting_title?: string
  date?: string
  segment_id?: string
  revision?: number
  quote?: string
}

interface V31PendingGrant {
  meeting_id: string
  title: string
  purpose?: string
  turn_id?: string
}

interface V31TimelineItem {
  fact_id?: string
  date?: string
  modality?: string
  status_badge?: string
  source_invalidated?: boolean
  summary?: string
  quotes?: V31QuoteRef[]
}

interface V31CrossCase {
  initiative: string
  initiative_id?: string
  fact_id?: string
  meeting_id?: string
  summary: string
  quotes?: V31QuoteRef[]
}

interface V31RecurringPattern {
  pattern_key?: string
  label: string
  independent_case_count: number
  cases: V31CrossCase[]
}

function asArray<T>(val: unknown): T[] {
  return Array.isArray(val) ? (val as T[]) : []
}

function resolveTurnDynamicScopeLabel(
  latestTurn: AskTurn | undefined,
  scopeUnavailable: boolean,
  scopeMeetingTitle: string | null | undefined,
): string {
  if (latestTurn) {
    if (
      typeof latestTurn.authorization_scope_label === 'string' &&
      latestTurn.authorization_scope_label.trim()
    ) {
      return latestTurn.authorization_scope_label.trim()
    }
    const kind = typeof latestTurn.ask_kind === 'string' ? latestTurn.ask_kind : ''
    if (kind === 'evolution_excluded') return '相关历史会议已排除（禁止引用原话）'
    if (kind === 'consent_revoked') return '跨会辅助已撤权（已停止读取跨会历史）'
    if (kind === 'cross_project_blocked_consent' || kind === 'evolution_blocked_consent') {
      return '当前沿用原有范围（未启用跨会辅助）'
    }
    if (kind === 'cleaning_blocked') return '该事项已停止使用，正在清理'
    if (kind === 'disambiguate') return '待明确项目归属（未引用历史记录）'
  }
  if (scopeUnavailable) return '请重新选择范围'
  return scopeMeetingTitle ?? '全部会议与已授权记忆'
}

function VeraV31StructuredBody({
  turn,
  interactiveBusy,
  onFollowupAction,
  onCitationClick,
}: {
  turn: AskTurn
  interactiveBusy: boolean
  onFollowupAction: (payload: Record<string, unknown>, followupTurnId: string) => void
  onCitationClick: (cit: AskCitation) => void
}) {
  const askKind = typeof turn.ask_kind === 'string' ? turn.ask_kind : ''
  if (!askKind) return null

  const pendingGrants = asArray<V31PendingGrant>(turn.pending_grant_meetings)
  const turnPurpose = typeof turn.purpose === 'string' ? turn.purpose : 'ask'

  const renderQuoteChip = (q: V31QuoteRef, label: string, key: string) => (
    <button
      key={key}
      type="button"
      onClick={() =>
        onCitationClick({
          meeting_id: q.meeting_id,
          title: q.meeting_title,
          date: q.date,
          segment_id: q.segment_id,
          revision: q.revision,
          quote: q.quote,
        })
      }
      className="mac-btn-secondary shrink-0"
    >
      <Quote className="w-3.5 h-3.5 text-[var(--muted)]" />
      <span>{label}</span>
    </button>
  )

  const renderPendingGrants = () =>
    pendingGrants.length > 0 ? (
      <div className="space-y-2" data-testid={`turn-pending-grants-${turn.turn_id}`}>
        {pendingGrants.map((pm) => (
          <div
            key={`${pm.meeting_id}-${pm.purpose ?? turnPurpose}`}
            className="rounded-[10px] border border-[var(--line)] bg-[var(--panel)] px-3 py-2.5 flex flex-wrap items-center justify-between gap-2 text-[12.5px]"
          >
            <span className="text-[var(--body-ink)]">
              「{pm.title}」设为「每次询问」，当前未纳入本条回答。
            </span>
            <button
              type="button"
              disabled={interactiveBusy}
              data-grant-meeting-id={pm.meeting_id}
              data-grant-turn-id={turn.turn_id}
              onClick={() =>
                onFollowupAction(
                  {
                    turn_id: turn.turn_id,
                    grant_meeting_id: pm.meeting_id,
                    grant_purpose: pm.purpose || turnPurpose,
                  },
                  turn.turn_id,
                )
              }
              className="mac-btn-secondary shrink-0"
            >
              本次允许纳入「{pm.title}」
            </button>
          </div>
        ))}
      </div>
    ) : null

  if (askKind === 'evolution') {
    const timeline = asArray<V31TimelineItem>(turn.timeline)
    const sourceInvalidated = turn.source_invalidated === true
    const primaryBadge = sourceInvalidated
      ? '依据失效 · 当前无法确认'
      : typeof turn.status_badge === 'string'
        ? turn.status_badge
        : ''

    return (
      <div className="space-y-2.5" data-testid="vera-v31-evolution">
        {primaryBadge && (
          <div>
            <span
              className={`inline-flex items-center rounded-full border px-2.5 py-0.5 text-[11.5px] font-medium ${
                sourceInvalidated
                  ? 'border-[var(--warning-line)] bg-[var(--warning-bg)] text-[var(--warning)]'
                  : primaryBadge === '已作废'
                    ? 'border-[var(--danger-line)] bg-[var(--danger-bg)] text-[var(--danger)]'
                    : primaryBadge.startsWith('现行')
                      ? 'border-[var(--success-line)] bg-[var(--success-bg)] text-[var(--success)]'
                      : 'border-[var(--line)] bg-[var(--panel)] text-[var(--muted)]'
              }`}
            >
              {primaryBadge}
            </span>
          </div>
        )}
        {timeline.length > 0 && (
          <div className="space-y-2">
            {timeline.map((item, idx) => {
              const invalid = item.source_invalidated === true
              // R4-M2: Source invalidation badge strictly overrides active/superseded/revoked!
              const badgeText = invalid ? '依据失效 · 当前无法确认' : item.status_badge || ''
              const quotes = asArray<V31QuoteRef>(item.quotes)
              return (
                <div
                  key={`${item.fact_id ?? idx}-${idx}`}
                  className="rounded-[12px] border border-[var(--line)] bg-[var(--panel)] p-3 space-y-1.5"
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <span className="text-[12.5px] font-semibold text-[var(--text)]">
                      {item.date || '日期未核实'}
                      {item.modality === 'proposed'
                        ? ' · 备选提议'
                        : item.modality === 'progress'
                          ? ' · 阶段进展'
                          : ' · 正式定案'}
                    </span>
                    {badgeText && (
                      <span
                        className={`inline-flex items-center rounded-full border px-2 py-0.5 text-[11px] font-medium ${
                          invalid
                            ? 'border-[var(--warning-line)] bg-[var(--warning-bg)] text-[var(--warning)]'
                            : badgeText === '已作废'
                              ? 'border-[var(--danger-line)] bg-[var(--danger-bg)] text-[var(--danger)]'
                              : badgeText.startsWith('现行')
                                ? 'border-[var(--success-line)] bg-[var(--success-bg)] text-[var(--success)]'
                                : 'border-[var(--line)] bg-[var(--surface)] text-[var(--muted)]'
                        }`}
                      >
                        {badgeText}
                      </span>
                    )}
                  </div>
                  <p className="text-[13px] text-[var(--body-ink)] leading-relaxed">
                    {invalid
                      ? '该条记录所依赖的原话来源已删除或失效，正文已撤下。'
                      : item.summary}
                  </p>
                  {!invalid && quotes.length > 0 && (
                    <div className="pt-1 flex flex-wrap gap-2">
                      {quotes.slice(0, 1).map((q, qi) =>
                        renderQuoteChip(q, q.date ? `看 ${q.date} 原话` : '看当时原话', `${idx}-${qi}`),
                      )}
                    </div>
                  )}
                </div>
              )
            })}
          </div>
        )}
        {renderPendingGrants()}
      </div>
    )
  }

  if (askKind === 'multisource_comparison') {
    const docEv = turn.document_evidence as
      | { file_name?: string; quote?: string; chunk_id?: string }
      | null
      | undefined
    const meetEv = turn.meeting_evidence as
      | { summary?: string; quote?: V31QuoteRef; revoked?: boolean }
      | null
      | undefined
    const caveat = typeof turn.legal_boundary_caveat === 'string' ? turn.legal_boundary_caveat : ''

    return (
      <div className="space-y-2.5" data-testid="vera-v31-multisource">
        <div className="grid grid-cols-1 md:grid-cols-2 gap-2.5">
          {docEv && (
            <div className="rounded-[12px] border border-[var(--line)] bg-[var(--panel)] p-3 space-y-1.5">
              <div className="flex items-center gap-1.5 text-[12.5px] font-semibold text-[var(--text)]">
                <FileText className="w-3.5 h-3.5 text-[var(--muted)] shrink-0" />
                <span className="truncate">{docEv.file_name || '本场文档'}</span>
              </div>
              <p className="text-[13px] text-[var(--body-ink)] leading-relaxed">{docEv.quote}</p>
            </div>
          )}
          {meetEv ? (
            <div className="rounded-[12px] border border-[var(--line)] bg-[var(--panel)] p-3 space-y-1.5">
              <div className="flex items-center justify-between gap-2">
                <span className="text-[12.5px] font-semibold text-[var(--text)] truncate">
                  {meetEv.quote?.meeting_title || '历史会议记录'}
                </span>
                {meetEv.revoked && (
                  <span className="inline-flex items-center rounded-full border border-[var(--danger-line)] bg-[var(--danger-bg)] px-2 py-0.5 text-[11px] font-medium text-[var(--danger)] shrink-0">
                    已作废
                  </span>
                )}
              </div>
              <p className="text-[13px] text-[var(--body-ink)] leading-relaxed">{meetEv.summary}</p>
              {meetEv.quote && (
                <div className="pt-1">
                  {renderQuoteChip(
                    meetEv.quote,
                    meetEv.quote.date ? `看 ${meetEv.quote.date} 原话` : '看当时原话',
                    'ms-meet',
                  )}
                </div>
              )}
            </div>
          ) : (
            <div className="rounded-[12px] border border-[var(--line)] bg-[var(--panel)] p-3 text-[12.5px] text-[var(--muted)]">
              跨会会议来源已被排除、待询问或已失效，当前仅展示文档摘录。
            </div>
          )}
        </div>
        {caveat && (
          <div className="rounded-[10px] border border-[var(--line)] bg-[var(--panel)] px-3 py-2 text-[12px] text-[var(--muted)]">
            {caveat}
          </div>
        )}
        {renderPendingGrants()}
      </div>
    )
  }

  if (askKind === 'cross_project_review') {
    const authInits = asArray<string>(turn.authorized_initiatives)
    const includedInits = asArray<string>(turn.included_initiatives)
    const patterns = asArray<V31RecurringPattern>(turn.recurring_patterns)
    const singleCases = asArray<V31CrossCase>(turn.single_cases)
    const counterexamples = asArray<V31CrossCase>(turn.counterexamples)
    const cleaningNotices = asArray<string>(turn.cleaning_notices)
    const isAllIncluded =
      authInits.length > 0 && authInits.every((name) => includedInits.includes(name))

    return (
      <div className="space-y-2.5" data-testid="vera-v31-crossproject">
        {authInits.length >= 2 && (
          <div className="flex flex-wrap items-center gap-2 pb-2 border-b border-[var(--line)] text-[12px]">
            <span className="text-[var(--muted)]">本次整理范围：</span>
            <button
              type="button"
              disabled={interactiveBusy}
              onClick={() =>
                onFollowupAction(
                  { turn_id: turn.turn_id, scope_initiatives: authInits },
                  turn.turn_id,
                )
              }
              className={isAllIncluded ? 'mac-btn-primary' : 'mac-btn-secondary'}
            >
              全部已获准（{authInits.length} 个项目）
            </button>
            {authInits.length >= 3 && (
              <button
                type="button"
                disabled={interactiveBusy}
                onClick={() =>
                  onFollowupAction(
                    { turn_id: turn.turn_id, scope_initiatives: authInits.slice(0, 2) },
                    turn.turn_id,
                  )
                }
                className={!isAllIncluded ? 'mac-btn-primary' : 'mac-btn-secondary'}
              >
                仅 {authInits.slice(0, 2).join(' + ')}
              </button>
            )}
          </div>
        )}

        {cleaningNotices.map((msg, i) => (
          <div
            key={i}
            className="rounded-[10px] border border-[var(--warning-line)] bg-[var(--warning-bg)] px-3 py-2 text-[12px] text-[var(--warning)]"
          >
            {msg}
          </div>
        ))}

        {renderPendingGrants()}

        {patterns.map((pat, pIdx) => (
          <div
            key={`${pat.pattern_key ?? pIdx}`}
            className="rounded-[12px] border border-[var(--line)] bg-[var(--panel)] p-3 space-y-2"
          >
            <div className="flex flex-wrap items-center justify-between gap-2">
              <span className="text-[13px] font-semibold text-[var(--text)]">{pat.label}</span>
              <span className="inline-flex items-center rounded-full border border-[var(--accent-ring)] bg-[var(--accent-soft)] px-2 py-0.5 text-[11px] font-medium text-[var(--accent-ink)]">
                {pat.independent_case_count} 个独立案例
              </span>
            </div>
            <div className="divide-y divide-[var(--line)]">
              {pat.cases.map((c, cIdx) => (
                <div
                  key={`${c.fact_id ?? cIdx}`}
                  className="pt-2 first:pt-0 flex flex-wrap items-center justify-between gap-2 text-[12.5px]"
                >
                  <div className="min-w-0 flex-1 text-[var(--body-ink)]">
                    <strong className="font-semibold text-[var(--text)]">{c.initiative}：</strong>
                    {c.summary}
                  </div>
                  {c.quotes?.[0] && renderQuoteChip(c.quotes[0], `${c.initiative}依据`, `p-${pIdx}-${cIdx}`)}
                </div>
              ))}
            </div>
          </div>
        ))}

        {singleCases.length > 0 && patterns.length === 0 && (
          <div className="rounded-[12px] border border-[var(--line)] bg-[var(--panel)] p-3 space-y-1.5 text-[12.5px]">
            <div className="font-semibold text-[var(--text)]">单项目记录（不足 2 例不作归纳）</div>
            {singleCases.map((c, i) => (
              <div key={i} className="flex flex-wrap items-center justify-between gap-2 text-[var(--body-ink)]">
                <span>
                  <strong className="font-semibold text-[var(--text)]">{c.initiative}：</strong>
                  {c.summary}
                </span>
                {c.quotes?.[0] && renderQuoteChip(c.quotes[0], `${c.initiative}依据`, `s-${i}`)}
              </div>
            ))}
          </div>
        )}

        {counterexamples.length > 0 && (
          <div className="rounded-[12px] border border-[var(--line)] bg-[var(--panel)] p-3 space-y-2">
            <div className="flex items-center justify-between gap-2">
              <span className="text-[13px] font-semibold text-[var(--text)]">反例（分项目单列）</span>
              <span className="inline-flex items-center rounded-full border border-[var(--line)] bg-[var(--surface)] px-2 py-0.5 text-[11px] font-medium text-[var(--muted)]">
                {counterexamples.length} 项反例
              </span>
            </div>
            {counterexamples.map((c, i) => (
              <div
                key={`${c.fact_id ?? i}`}
                className="flex flex-wrap items-center justify-between gap-2 text-[12.5px] text-[var(--body-ink)]"
              >
                <span>
                  <strong className="font-semibold text-[var(--text)]">{c.initiative}：</strong>
                  {c.summary}
                </span>
                {c.quotes?.[0] && renderQuoteChip(c.quotes[0], `${c.initiative}依据`, `ce-${i}`)}
              </div>
            ))}
          </div>
        )}

        <div className="rounded-[10px] border border-[var(--line)] bg-[var(--panel)] px-3 py-2 text-[12px] text-[var(--muted)]">
          本次整理仅响应当前主动提问，不写入永久经验池，也不会自动带入其他会议提醒或纪要。
        </div>
      </div>
    )
  }

  if (askKind === 'evolution_approval_required') {
    return renderPendingGrants()
  }

  return renderPendingGrants()
}

interface VeraChatTurnCardProps {
  turn: AskTurn
  interactiveBusy: boolean
  currentSessionId: string | null
  sessionOriginMeetingId: string | null
  scopeMeetingId: string
  onFollowupAction: (payload: Record<string, unknown>, followupTurnId: string) => void
  onReaskQuestion?: (question: string) => void
  onCitationClick: (cit: AskCitation) => void
  onOpenAnswerFeedback: (opts: {
    meetingId: string
    sessionId: string
    turnId: string
    sourceMeetingId?: string
  }) => void
}

const VeraChatTurnCard = React.memo(function VeraChatTurnCard({
  turn,
  interactiveBusy,
  currentSessionId,
  sessionOriginMeetingId,
  scopeMeetingId,
  onFollowupAction,
  onReaskQuestion,
  onCitationClick,
  onOpenAnswerFeedback,
}: VeraChatTurnCardProps) {
  const literalTitles = useMemo(() => answerTitles(turn), [turn])
  const coverageLabel = useMemo(() => formatCoverageLabel(turn), [turn])
  const approveMeetings = useMemo(
    () => (turn.meetings ?? []).map((m) => m.title).filter(Boolean),
    [turn.meetings],
  )
  const approveCitations = useMemo(() => {
    if (turn.status !== 'approve' || !turn.citations || turn.citations.length === 0) {
      return EMPTY_APPROVE_CITATIONS
    }
    return turn.citations.map((cit) => ({
      title: citationTitle(cit, ''),
      ts: citationTimestamp(cit),
      quote: citationQuote(cit),
    }))
  }, [turn.status, turn.citations])
  const displayCitations = useMemo(() => {
    if (turn.status === 'approve' || !turn.citations || turn.citations.length === 0) {
      return EMPTY_DISPLAY_CITATIONS
    }
    return turn.citations.map((cit, idx) => {
      const mid = cit.meeting_id || scopeMeetingId
      return {
        cit,
        title: citationTitle(cit, `引用 ${idx + 1}`),
        ts: citationTimestamp(cit),
        quote: citationQuote(cit),
        clickable: Boolean(mid && (cit.kind === 'summary' || cit.anchor || cit.segment_id)),
      }
    })
  }, [turn.status, turn.citations, scopeMeetingId])
  const feedbackSourceMeetingId = useMemo(() => {
    if (turn.source_meeting_id) return turn.source_meeting_id
    for (const c of turn.citations ?? []) {
      if (c.meeting_id) return c.meeting_id
    }
    return ''
  }, [turn.source_meeting_id, turn.citations])

  const canSubmitFeedback = Boolean(
    turn.status === 'answered' &&
      turn.answer &&
      currentSessionId &&
      sessionOriginMeetingId &&
      feedbackSourceMeetingId,
  )

  return (
    <div data-turn-id={turn.turn_id} className="max-w-[780px] mx-auto space-y-3">
      {turn.question && (
        <div className="flex justify-end">
          <div className="max-w-[86%] rounded-[18px] rounded-tr-[6px] bg-[var(--accent-solid)] text-white px-4 py-2.5 text-[14px] leading-relaxed [text-wrap:pretty]">
            {turn.question}
          </div>
        </div>
      )}

      <div className="rounded-[14px] border border-[var(--line)] bg-[var(--raised)] shadow-[0_1px_2px_rgba(15,23,42,0.035)] dark:shadow-[inset_0_1px_0_rgba(255,255,255,0.04)] p-4 space-y-3">
        {turn.status === 'choose' && turn.candidates && (
          <div className="space-y-2.5">
            <p className="text-[13.5px] font-medium text-[var(--text)]">
              请选择要纳入本次回答的往期会议：
            </p>
            <div className="flex flex-wrap gap-2">
              {turn.candidates.map((cand) => (
                <button
                  key={cand.meeting_id}
                  type="button"
                  disabled={interactiveBusy}
                  onClick={() =>
                    onFollowupAction(
                      {
                        turn_id: turn.turn_id,
                        meeting_id: cand.meeting_id,
                      },
                      turn.turn_id,
                    )
                  }
                  className="rounded-xl border border-[var(--border)] bg-[var(--surface)] px-3 py-2 text-left hover:border-[var(--accent)] transition"
                >
                  <div className="text-[13px] font-medium text-[var(--text)]">
                    {cand.title}
                  </div>
                  {(cand.date || cand.reason) && (
                    <div className="text-[11.5px] text-[var(--muted)] mono-num mt-0.5">
                      {cand.reason || cand.date}
                    </div>
                  )}
                </button>
              ))}
            </div>
            <div>
              <button
                type="button"
                disabled={interactiveBusy}
                onClick={() =>
                  onFollowupAction(
                    {
                      turn_id: turn.turn_id,
                      cancel: true,
                    },
                    turn.turn_id,
                  )
                }
                className="mac-btn-ghost !h-[30px] !px-2.5 text-[12px] hover:!text-[var(--danger)]"
              >
                取消本轮
              </button>
            </div>
          </div>
        )}

        {turn.status === 'approve' && (
          <div className="space-y-3">
            <div className="text-[13.5px] font-medium text-[var(--text)]">
              发送往期会议摘录前请确认授权
            </div>
            {approveMeetings.length > 0 && (
              <p className="text-[12.5px] text-[var(--muted)]">
                涉及会议：{approveMeetings.join('、')}
              </p>
            )}
            {turn.recipient && (
              <p className="text-[12.5px] text-[var(--muted)]">
                接收模型服务：
                {typeof turn.recipient === 'string'
                  ? turn.recipient
                  : [turn.recipient.name || turn.recipient.label, turn.recipient.base_url]
                      .filter(Boolean)
                      .join(' · ')}
              </p>
            )}
            {turn.topic && (
              <p className="text-[12px] text-[var(--muted)]">
                沿用议题：{turn.topic}
              </p>
            )}
            {(approveCitations.length > 0 || (turn.excerpts && turn.excerpts.length > 0)) && (
              <div className="space-y-1.5 max-h-44 overflow-y-auto vera-scroll">
                {approveCitations.map((cit, idx) => (
                  <div
                    key={idx}
                    className="rounded-xl border border-[var(--line)] bg-[var(--surface)] px-3 py-2 text-[12.5px]"
                  >
                    {(cit.title || cit.ts) && (
                      <div className="text-[11.5px] font-medium text-[var(--muted)] mb-0.5">
                        {[cit.title, cit.ts].filter(Boolean).join(' · ')}
                      </div>
                    )}
                    <p className="text-[var(--body-ink)] leading-relaxed">{cit.quote}</p>
                  </div>
                ))}
                {(turn.excerpts ?? []).map((ex, idx) => (
                  <div
                    key={`ex-${idx}`}
                    className="rounded-xl border border-[var(--line)] bg-[var(--surface)] px-3 py-2 text-[12.5px]"
                  >
                    {(ex.title || ex.meeting_title) && (
                      <div className="text-[11.5px] font-medium text-[var(--muted)] mb-0.5">
                        {ex.title || ex.meeting_title}
                      </div>
                    )}
                    <p className="text-[var(--body-ink)] leading-relaxed">{ex.text}</p>
                  </div>
                ))}
              </div>
            )}
            <p className="text-[11.5px] text-[var(--muted)]">
              如需纠正回答格式，本轮可用相同摘录再请求一次。
            </p>
            <div className="flex flex-wrap gap-2">
              <button
                type="button"
                disabled={interactiveBusy}
                onClick={() =>
                  onFollowupAction(
                    {
                      turn_id: turn.turn_id,
                      approval_id: turn.approval_id,
                    },
                    turn.turn_id,
                  )
                }
                className="mac-btn-primary !h-[32px] !px-3.5 text-[12.5px]"
              >
                仅允许本次发送
              </button>
              {turn.can_use_available && (
                <button
                  type="button"
                  disabled={interactiveBusy}
                  onClick={() =>
                    onFollowupAction(
                      {
                        turn_id: turn.turn_id,
                        use_available: true,
                      },
                      turn.turn_id,
                    )
                  }
                  className="mac-btn-secondary !h-[32px] !px-3.5 text-[12.5px]"
                >
                  仅用已授权会议回答
                </button>
              )}
              <button
                type="button"
                disabled={interactiveBusy}
                onClick={() =>
                  onFollowupAction(
                    {
                      turn_id: turn.turn_id,
                      cancel: true,
                    },
                    turn.turn_id,
                  )
                }
                className="mac-btn-ghost !h-[32px] !px-3 text-[12.5px] hover:!text-[var(--danger)]"
              >
                取消本轮
              </button>
            </div>
          </div>
        )}

        {turn.memory_basis && turn.answer && (
          <div className="space-y-2">
            <p className="whitespace-pre-line">{turn.answer}</p>
            {turn.memory_basis.length > 0 && (
              <details className="text-sm">
                <summary>依据：业务记忆（不是会议原话）</summary>
                {turn.memory_basis.map((card) => (
                  <div key={card.id} className="py-2">
                    <p>{card.text}</p>
                    <small>
                      {card.scope || '通用'} · 生效 {card.effective_on} · 版本 {card.version}
                    </small>
                  </div>
                ))}
              </details>
            )}
          </div>
        )}
        {turn.answer && !turn.memory_basis && (
          <MarkdownView
            content={turn.answer}
            literalRanges={turn.answer_literals}
            literalText={literalTitles}
            virtualize={false}
          />
        )}

        <VeraV31StructuredBody
          turn={turn}
          interactiveBusy={interactiveBusy}
          onFollowupAction={onFollowupAction}
          onCitationClick={onCitationClick}
        />

        {turn.uncertainty && turn.uncertainty.length > 0 && (
          <ul className="rounded-xl border border-[var(--line)] bg-[var(--surface)] px-3.5 py-2.5 space-y-1 text-[12.5px] text-[var(--muted)]">
            {turn.uncertainty.map((item, idx) => (
              <li key={idx} className="leading-relaxed">
                {item}
              </li>
            ))}
          </ul>
        )}

        {displayCitations.length > 0 && (
          <div className="space-y-1.5 pt-2 border-t border-[var(--line)]">
            {displayCitations.map((item, idx) => (
              <div
                key={idx}
                className="rounded-xl border border-[var(--line)] bg-[var(--surface)] px-3 py-2 space-y-1"
              >
                {item.clickable ? (
                  <button
                    type="button"
                    onClick={() => onCitationClick(item.cit)}
                    className="inline-flex items-center gap-1.5 text-left text-[12px] font-medium text-[var(--accent-ink)] hover:underline"
                  >
                    <span>{item.title}</span>
                    {item.ts && (
                      <span className="text-[11px] text-[var(--muted)] mono-num">· {item.ts}</span>
                    )}
                  </button>
                ) : (
                  <div className="inline-flex items-center gap-1.5 text-[12px] font-medium text-[var(--text)]">
                    <span>{item.title}</span>
                    {item.ts && (
                      <span className="text-[11px] text-[var(--muted)] mono-num">· {item.ts}</span>
                    )}
                  </div>
                )}
                {item.cit.transcript_disputed ? (
                  <p className="text-[12px] text-[var(--muted)] leading-relaxed">
                    转写存在分歧，点击上方出处核对原音。
                  </p>
                ) : (
                  item.quote && (
                    <p className="text-[12px] text-[var(--muted)] leading-relaxed line-clamp-2">
                      {item.quote}
                    </p>
                  )
                )}
              </div>
            ))}
          </div>
        )}

        {(turn.status === 'forgotten' || turn.state === 'forgotten') &&
          turn.question?.trim() &&
          onReaskQuestion && (
            <div className="pt-1">
              <button
                type="button"
                disabled={interactiveBusy}
                onClick={() => onReaskQuestion(turn.question!)}
                className="mac-btn-secondary !h-[30px] !px-3 text-[12px]"
              >
                按新版原话重问
              </button>
            </div>
          )}

        {(coverageLabel || canSubmitFeedback) && (
          <div className="flex items-center justify-between gap-3 pt-1 text-[12px] text-[var(--muted)]">
            <span className="truncate">{coverageLabel}</span>
            {canSubmitFeedback && currentSessionId && sessionOriginMeetingId && (
              <button
                type="button"
                onClick={() =>
                  onOpenAnswerFeedback({
                    meetingId: sessionOriginMeetingId,
                    sessionId: currentSessionId,
                    turnId: turn.turn_id,
                    sourceMeetingId: feedbackSourceMeetingId,
                  })
                }
                className="inline-flex items-center gap-1 shrink-0 hover:text-[var(--text)] transition"
              >
                <MessageSquarePlus className="w-3.5 h-3.5" />
                反馈写法
              </button>
            )}
          </div>
        )}
      </div>
    </div>
  )
})

export function VeraChatView({
  allowLocalVault,
  api,
  meetings: allMeetings,
  initialSessionId,
  initialMeetingId,
  meetingEntryId,
  onNotify,
  onOpenSettingsAI,
  onOpenTranscriptSource,
  onOpenSummaryRevision,
  onOpenAnswerFeedback,
  onOpenManualQuestion,
  displayShared = false,
  onExitDisplayShared,
}: VeraChatViewProps) {
  const meetings = useMemo(() => allMeetings.filter(m => m.mode !== 'demo'), [allMeetings])
  const effectiveEntryMeetingId = meetingEntryId || null
  const initialScope = effectiveEntryMeetingId || initialMeetingId || ''
  const [sessionsOpen, setSessionsOpen] = useState(true)
  const [history, setHistory] = useState<AskSessionSummary[]>([])
  const [draftIds, setDraftIds] = useState<Array<string | null>>([])
  const localScopes = useRef(new Map<string | null, string | null>())
  const sessions = useMemo(() => {
    if (!draftIds.length) return history
    // The API intentionally omits sessions with no saved turns. Only add
    // local handles to the virtualized rail, never the unsent question text.
    const listed = new Set(history.map(item => item.session_id))
    const drafts = draftIds
      .filter(id => id === null || !listed.has(id))
      .map((id, i) => ({ session_id: id ?? PRE_SESSION_DRAFT, title: `未发送草稿 ${i + 1}` }))
    return [...drafts, ...history]
  }, [draftIds, history])
  const [currentSessionId, setCurrentSessionId] = useState<string | null>(initialSessionId ?? null)
  const [sessionOriginMeetingId, setSessionOriginMeetingId] = useState<string | null>(initialScope || null)
  const [turns, setTurns] = useState<AskTurn[]>([])
  const [scopeMeetingId, setScopeMeetingId] = useState<string | null>(initialSessionId ? null : initialScope)
  const scopeMeeting = useMemo(
    () => meetings.find((m) => m.id === scopeMeetingId) ?? null,
    [meetings, scopeMeetingId],
  )
  const scopeUnavailable = scopeMeetingId !== '' && !scopeMeeting
  const selectScope = useCallback((id: string) => {
    localScopes.current.set(currentSessionId, id)
    setScopeMeetingId(id)
  }, [currentSessionId])

  const [models, setModels] = useState<AskModelProfile[]>([])
  const [selectedModelId, setSelectedModelId] = useState<string>('')
  const [selectedEffort, setSelectedEffort] = useState<string>('')

  const [vaultTurn,setVaultTurn]=useState(0)
  const composerRef = useRef<VeraChatComposerHandle | null>(null)
  const [pendingQuestion, setPendingQuestion] = useState<string | null>(null)
  const [recoveredAnswer, setRecoveredAnswer] = useState<(AskPendingAnswer & { sessionId: string }) | null>(null)
  const [busy, setBusy] = useState(false)
  const [speakerTransient,setSpeakerTransient]=useState<{sid:string;scope:string|null;stamp:string;turn:AskTurn}|null>(null)
  const privacyEpoch=useRef(0),verifiedPrivate=useRef(false)
  const clearPrivate=()=>{privacyEpoch.current++;verifiedPrivate.current=false;setSpeakerTransient(null)}
  const privateLease=useSpeakerLease(api,!!speakerTransient)
  // Never copy the protected question or answer into ordinary history. Pending text exists only in this active view.
  useLayoutEffect(()=>{
    const clear=()=>{clearPrivate();setPendingQuestion(null)},hidden=()=>{if(document.hidden)clear()}
    window.addEventListener('blur',clear);document.addEventListener('visibilitychange',hidden)
    return ()=>{window.removeEventListener('blur',clear);document.removeEventListener('visibilitychange',hidden)}
  },[])
  useLayoutEffect(()=>{clearPrivate()},[api,scopeMeetingId,effectiveEntryMeetingId,initialSessionId])
  useLayoutEffect(()=>{
    if(!speakerTransient)return
    if(privateLease.gate.valid(speakerTransient.stamp))verifiedPrivate.current=true
    if(verifiedPrivate.current&&!privateLease.gate.valid(speakerTransient.stamp)||privateLease.state.stamp&&privateLease.state.stamp!==speakerTransient.stamp){clearPrivate();return}
    // The answer may arrive before the first status GET. It is not rendered while unverified,
    // and a failed/revoked read cannot reappear after the service later recovers.
    const expire=window.setTimeout(()=>{if(!privateLease.gate.valid(speakerTransient.stamp))clearPrivate()},850)
    return ()=>window.clearTimeout(expire)
  },[speakerTransient,privateLease.gate,privateLease.state])
  const [statusMsg, setStatusMsg] = useState('')
  const [statusIsError, setStatusIsError] = useState(false)
  const chatEndRef = useRef<HTMLDivElement | null>(null)
  const chatScrollRef = useRef<HTMLDivElement | null>(null)
  const turnsListRef = useRef<HTMLDivElement | null>(null)
  const sessionsScrollRef = useRef<HTMLDivElement | null>(null)
  const sessionsListRef = useRef<HTMLDivElement | null>(null)
  const stickToBottomRef = useRef(true)
  const prevSessionIdRef = useRef<string | null>(initialSessionId ?? null)
  const sessionLocateSeqRef = useRef(0)
  const [sessionLocateKey, setSessionLocateKey] = useState<string | null>(() =>
    initialSessionId ? `0:${initialSessionId}` : null,
  )
  const apiRef = useRef(api)
  apiRef.current = api
  const scopeMeetingIdRef = useRef(scopeMeetingId)
  scopeMeetingIdRef.current = scopeMeetingId
  const onOpenSummaryRevisionRef = useRef(onOpenSummaryRevision)
  onOpenSummaryRevisionRef.current = onOpenSummaryRevision
  const onOpenTranscriptSourceRef = useRef(onOpenTranscriptSource)
  onOpenTranscriptSourceRef.current = onOpenTranscriptSource
  const onOpenAnswerFeedbackRef = useRef(onOpenAnswerFeedback)
  onOpenAnswerFeedbackRef.current = onOpenAnswerFeedback
  const mountedRef = useRef(true)
  const busyRef = useRef(false)
  const requestSeqRef = useRef(0)
  const entrySessionRef = useRef(initialSessionId)
  const awaitingDisplayRef = useRef<{ sessionId: string; turnId: string; question?: string } | null>(null)

  const requestSessionLocate = useCallback((sid: string) => {
    sessionLocateSeqRef.current += 1
    setSessionLocateKey(`${sessionLocateSeqRef.current}:${sid}`)
  }, [])

  const isSessionItemVisible = useCallback((index: number, buttonEl?: HTMLElement | null): boolean => {
    const scroller = sessionsScrollRef.current
    if (!scroller) return true
    if (buttonEl) {
      const scrollerRect = scroller.getBoundingClientRect()
      const btnRect = buttonEl.getBoundingClientRect()
      if (scrollerRect.height > 0 && btnRect.height > 0) {
        return btnRect.top >= scrollerRect.top - 1 && btnRect.bottom <= scrollerRect.bottom + 1
      }
    }
    const vpHeight = scroller.clientHeight > 0 ? scroller.clientHeight : 640
    const top = scroller.scrollTop
    const bottom = top + vpHeight
    const stride = 54 + 4
    const itemTop = index * stride
    const itemBottom = itemTop + 54
    return itemTop >= top - 1 && itemBottom <= bottom + 1
  }, [])

  useEffect(() => {
    mountedRef.current = true
    return () => {
      mountedRef.current = false
    }
  }, [])

  const setStatus = (msg: string, isError = false) => {
    setStatusMsg(msg)
    setStatusIsError(isError)
  }

  const setBusyState = (next: boolean) => {
    busyRef.current = next
    setBusy(next)
  }

  // Keep typing isolated in the composer. Snapshot only the presence and
  // scope of an unsent draft when leaving its session.
  const rememberDraft = () => {
    const hasDraft = !!composerRef.current?.getDraft().trim()
    if (hasDraft) localScopes.current.set(currentSessionId, scopeMeetingId)
    else if (currentSessionId === null) localScopes.current.delete(null)
    setDraftIds(ids => {
      if (hasDraft === ids.includes(currentSessionId)) return ids
      return hasDraft ? [...ids, currentSessionId] : ids.filter(id => id !== currentSessionId)
    })
  }

  const upsertTurn = (turn: AskTurn) => {
    setTurns((prev) => {
      const idx = prev.findIndex((t) => t.turn_id === turn.turn_id)
      if (idx >= 0) {
        const copy = [...prev]
        copy[idx] = { ...copy[idx], ...turn, question: turn.question || copy[idx].question }
        return copy
      }
      return [...prev, turn]
    })
  }

  const syncSessionAndList = async (sid: string, seq: number, fallbackTurn?: AskTurn) => {
    const [sess, listRes] = await Promise.all([
      apiRef.current<AskSessionDetail>(
        `/live/v2/ask/session/${encodeURIComponent(sid)}`,
      ),
      apiRef.current<{ sessions?: AskSessionSummary[] }>('/live/v2/ask/sessions'),
    ])
    if (!mountedRef.current || requestSeqRef.current !== seq) return
    if ('meeting_id' in sess) {
      setSessionOriginMeetingId(sess.meeting_id ?? null)
    }
    if (sess.turns && sess.turns.length > 0) {
      setTurns(sess.turns)
    } else if (fallbackTurn) {
      upsertTurn(fallbackTurn)
    }
    setHistory(listRes.sessions ?? [])
  }

  const confirmDisplay = async (sid: string, turnId: string, seq: number, question?: string) => {
    // Backend /live/v2/ask uses a two-step display protocol: an initial 'answered'
    // response omits the answer and waits for display=true to recheck authorization and persist.
    const displayed = await apiRef.current<AskTurn>('/live/v2/ask', {
      method: 'POST',
      body: { session_id: sid, turn_id: turnId, display: true },
    })
    if (!mountedRef.current || requestSeqRef.current !== seq) return
    awaitingDisplayRef.current = null
    setRecoveredAnswer(null)
    const normalized: AskTurn = {
      ...displayed,
      turn_id: displayed.turn_id || turnId,
      question: displayed.question || question,
    }
    // Commit confirmed answer immediately before refreshing history so a transient GET error never loses it.
    if (scopeMeetingIdRef.current === null) {
      localScopes.current.delete(sid)
      setScopeMeetingId(savedScope({ session_id: sid, meeting_id: sessionOriginMeetingId, turns: [normalized] }))
    }
    upsertTurn(normalized)
    try {
      await syncSessionAndList(sid, seq, normalized)
    } catch {
      // Answer is already persisted and rendered; keep UI intact if history list refresh fails transiently.
    }
  }

  const loadSessionWithSeq = async (sid: string, seq: number, autoOpen = false) => {
    const data = await apiRef.current<AskSessionDetail>(
      `/live/v2/ask/session/${encodeURIComponent(sid)}`,
    )
    if (!mountedRef.current || requestSeqRef.current !== seq) return
    // A draft started during cold loading belongs to a fresh conversation.
    if (autoOpen && (composerRef.current?.getDraft() || localScopes.current.has(null))) return
    if (data.session_id !== sid) throw new Error('会话已变化，请重新打开。')
    setCurrentSessionId(data.session_id)
    setSessionOriginMeetingId(data.meeting_id ?? null)
    setTurns(data.turns ?? [])
    setRecoveredAnswer(data.pending_answer ? { ...data.pending_answer, sessionId: sid } : null)
    const local = localScopes.current.get(sid)
    const saved = savedScope(data)
    // A cached "all" must not override a missing meeting or pending turn.
    const staleAll = local === '' && saved !== '' && !meetings.some(m => m.id === saved)
    setScopeMeetingId(local === undefined || staleAll ? saved : local)
  }

  const openSession = async (sid: string, fromRoute = false) => {
    clearPrivate()
    if (busyRef.current && !fromRoute) return
    rememberDraft()
    const seq = ++requestSeqRef.current
    awaitingDisplayRef.current = null
    setPendingQuestion(null)
    setStatus('')
    setBusyState(true)
    try {
      if (sid === PRE_SESSION_DRAFT) {
        setCurrentSessionId(null)
        setSessionOriginMeetingId(null)
        setScopeMeetingId(localScopes.current.get(null) ?? null)
        setRecoveredAnswer(null)
        setTurns([])
        return
      }
      await loadSessionWithSeq(sid, seq)
    } catch (err) {
      if (mountedRef.current && requestSeqRef.current === seq) {
        setStatus(err instanceof Error ? err.message : '读取会话失败', true)
      }
    } finally {
      if (mountedRef.current && requestSeqRef.current === seq) {
        setBusyState(false)
      }
    }
  }

  const recoverAnswer = async () => {
    const pending = recoveredAnswer
    if (!pending || pending.sessionId !== currentSessionId || document.hidden ||
        !mountedRef.current || busyRef.current) return
    if (pending.status === 'working') {
      await openSession(pending.sessionId)
      return
    }
    const seq = ++requestSeqRef.current
    setBusyState(true)
    setStatus('')
    try {
      await confirmDisplay(pending.sessionId, pending.turn_id, seq)
    } catch (err) {
      if (mountedRef.current && requestSeqRef.current === seq) {
        setStatus(err instanceof Error ? err.message : '无法显示这条回答，请检查当前授权后再试。', true)
      }
    } finally {
      if (mountedRef.current && requestSeqRef.current === seq) setBusyState(false)
    }
  }

  const loadSessionsAndModels = async () => {
    const seq = requestSeqRef.current
    try {
      const [sessRes, modelRes] = await Promise.all([
        apiRef.current<{ sessions?: AskSessionSummary[] }>('/live/v2/ask/sessions'),
        apiRef.current<{ profiles?: AskModelProfile[]; default_id?: string }>('/live/v2/ask/models'),
      ])
      if (!mountedRef.current) return
      const list = sessRes.sessions ?? []
      setHistory(list)
      const profiles = modelRes.profiles ?? []
      setModels(profiles)
      setSelectedModelId((prev) => {
        if (prev && profiles.some((p) => p.id === prev)) return prev
        return modelRes.default_id || profiles[0]?.id || ''
      })
      // Do not hijack requestSeqRef if the user already started an action while initial load was in flight.
      if (requestSeqRef.current !== seq || busyRef.current) return
      if (initialSessionId) {
        await loadSessionWithSeq(initialSessionId, seq)
      } else if (!initialScope && list.length > 0) {
        await loadSessionWithSeq(list[0].session_id, seq, true)
      }
    } catch (err) {
      if (mountedRef.current && requestSeqRef.current === seq) {
        setStatus(err instanceof Error ? err.message : '加载会话失败', true)
      }
    }
  }

  useEffect(() => {
    void loadSessionsAndModels()
  }, [])

  useLayoutEffect(() => {
    if (entrySessionRef.current === initialSessionId) return
    entrySessionRef.current = initialSessionId
    // Route changes supersede the older request even while its controls are disabled.
    if (initialSessionId) {
      requestSessionLocate(initialSessionId)
      void openSession(initialSessionId, true)
    }
  }, [initialSessionId, requestSessionLocate])

  useEffect(() => {
    const handleVisibilityChange = () => {
      const waiting = awaitingDisplayRef.current
      if (document.hidden || !waiting || busyRef.current || !mountedRef.current) return
      const seq = ++requestSeqRef.current
      setBusyState(true)
      setStatus('')
      void confirmDisplay(waiting.sessionId, waiting.turnId, seq, waiting.question)
        .catch((err) => {
          if (mountedRef.current && requestSeqRef.current === seq) {
            awaitingDisplayRef.current = null
            setStatus(err instanceof Error ? err.message : '显示回答失败', true)
          }
        })
        .finally(() => {
          if (mountedRef.current && requestSeqRef.current === seq) {
            setPendingQuestion(null)
            setBusyState(false)
          }
        })
    }
    document.addEventListener('visibilitychange', handleVisibilityChange)
    return () => document.removeEventListener('visibilitychange', handleVisibilityChange)
  }, [])

  useEffect(() => {
    const profile = models.find((m) => m.id === selectedModelId)
    if (profile?.efforts?.length) {
      const validDefault =
        profile.default_effort && profile.efforts.includes(profile.default_effort)
          ? profile.default_effort
          : profile.efforts[0]
      setSelectedEffort((prev) => (prev && profile.efforts!.includes(prev) ? prev : validDefault))
    } else {
      setSelectedEffort('')
    }
  }, [selectedModelId, models])

  const getSessionKey = useCallback(
    (index: number) => sessions[index]?.session_id ?? String(index),
    [sessions],
  )
  const selectedSessionIdx = useMemo(() => {
    if (!currentSessionId) return null
    const idx = sessions.findIndex((s) => s.session_id === currentSessionId)
    return idx >= 0 ? idx : null
  }, [sessions, currentSessionId])

  const sessionsVirtual = useVirtualWindow({
    count: sessionsOpen ? sessions.length : 0,
    estimateSize: 54,
    itemGap: 4,
    scrollRef: sessionsScrollRef,
    listRef: sessionsListRef,
    overscan: 5,
    threshold: 30,
    measureVariable: true,
    getItemKey: getSessionKey,
    locateIndex: selectedSessionIdx,
    locateKey: sessionsOpen && sessions.length > 30 ? sessionLocateKey : null,
    locateAlign: 'start',
    resetKey: sessionsOpen ? 'open' : 'closed',
  })

  const getTurnKey = useCallback(
    (index: number) => turns[index]?.turn_id ?? String(index),
    [turns],
  )
  const turnsVirtual = useVirtualWindow({
    count: turns.length,
    estimateSize: 180,
    itemGap: 20,
    scrollRef: chatScrollRef,
    listRef: turnsListRef,
    overscan: 4,
    threshold: 24,
    measureVariable: true,
    getItemKey: getTurnKey,
    resetKey: currentSessionId ?? '__new__',
    initialAlign: 'bottom',
  })

  const lastTurn = turns.length > 0 ? turns[turns.length - 1] : null
  const lastTurnKey = lastTurn
    ? `${lastTurn.turn_id}:${lastTurn.status ?? ''}:${lastTurn.answer?.length ?? 0}:${lastTurn.citations?.length ?? 0}`
    : ''
  const turnsScrollToEndRef = useRef(turnsVirtual.scrollToEnd)
  turnsScrollToEndRef.current = turnsVirtual.scrollToEnd
  const turnsVirtualizedRef = useRef(turnsVirtual.isVirtualized)
  turnsVirtualizedRef.current = turnsVirtual.isVirtualized

  useLayoutEffect(() => {
    if (prevSessionIdRef.current !== currentSessionId) {
      prevSessionIdRef.current = currentSessionId
      stickToBottomRef.current = true
    }
    if (!stickToBottomRef.current) return
    if (turns.length === 0 && !pendingQuestion) return

    if (turnsVirtualizedRef.current) {
      turnsScrollToEndRef.current()
    }
    chatEndRef.current?.scrollIntoView?.({ behavior: 'smooth' })
  }, [currentSessionId, turns.length, lastTurnKey, pendingQuestion])

  const handleChatScroll = useCallback((e: React.UIEvent<HTMLDivElement>) => {
    const el = e.currentTarget
    const maxScroll = Math.max(0, el.scrollHeight - el.clientHeight)
    if (maxScroll <= 0) {
      stickToBottomRef.current = true
      return
    }
    stickToBottomRef.current = maxScroll - el.scrollTop <= 120
  }, [])

  const createSessionForScope = async (seq: number): Promise<string | null> => {
    // New is always available. Creating an empty session sends no question
    // and must not silently authorize "all" for an unresolved scope.
    const creationScope = scopeUnavailable ? '' : scopeMeetingId ?? ''
    // Only bind meeting_entry=True when explicitly entered from a meeting detail view.
    // Global Vera view must always use /live/v2/ask/session so history exclusion & approval boundaries hold.
    const useMeetingEntry = Boolean(effectiveEntryMeetingId && creationScope === effectiveEntryMeetingId)
    const route = useMeetingEntry
      ? `/live/v2/meetings/${encodeURIComponent(creationScope)}/ask/workspace-session`
      : '/live/v2/ask/session'
    const body = useMeetingEntry ? {} : creationScope ? { meeting_id: creationScope } : {}
    const created = await apiRef.current<{ session_id: string }>(route, {
      method: 'POST',
      body,
    })
    if (!mountedRef.current || requestSeqRef.current !== seq) return null
    setCurrentSessionId(created.session_id)
    requestSessionLocate(created.session_id)
    setRecoveredAnswer(null)
    setSessionOriginMeetingId(creationScope || null)
    if (scopeUnavailable) setScopeMeetingId(null)
    return created.session_id
  }

  const handleNewSession = async () => {
    rememberDraft()
    clearPrivate()
    const seq = ++requestSeqRef.current
    awaitingDisplayRef.current = null
    setPendingQuestion(null)
    setBusyState(true)
    setStatus('')
    try {
      const sid = await createSessionForScope(seq)
      if (!sid || !mountedRef.current || requestSeqRef.current !== seq) return
      setTurns([])
      const listRes = await apiRef.current<{ sessions?: AskSessionSummary[] }>('/live/v2/ask/sessions')
      if (mountedRef.current && requestSeqRef.current === seq) setHistory(listRes.sessions ?? [])
    } catch (err) {
      if (mountedRef.current && requestSeqRef.current === seq) {
        setStatus(err instanceof Error ? err.message : '新建会话失败', true)
      }
    } finally {
      if (mountedRef.current && requestSeqRef.current === seq) setBusyState(false)
    }
  }

  const handleDeleteSession = async () => {
    if (!currentSessionId || busyRef.current) return
    const seq = ++requestSeqRef.current
    awaitingDisplayRef.current = null
    setPendingQuestion(null)
    setBusyState(true)
    setStatus('')
    try {
      await apiRef.current(`/live/v2/ask/session/${encodeURIComponent(currentSessionId)}`, {
        method: 'DELETE',
        body: {},
      })
      composerRef.current?.clearDraft(currentSessionId)
      localScopes.current.delete(currentSessionId)
      setDraftIds(ids => ids.filter(id => id !== currentSessionId))
      if (!mountedRef.current || requestSeqRef.current !== seq) return
      setCurrentSessionId(null)
      const preSessionScope = localScopes.current.get(null)
      setScopeMeetingId(preSessionScope === undefined ? scopeMeetingId : preSessionScope)
      setRecoveredAnswer(null)
      setSessionOriginMeetingId(null)
      setTurns([])
      const listRes = await apiRef.current<{ sessions?: AskSessionSummary[] }>('/live/v2/ask/sessions')
      if (mountedRef.current && requestSeqRef.current === seq) {
        const list = listRes.sessions ?? []
        setHistory(list)
        if (list[0]) {
          requestSessionLocate(list[0].session_id)
          await loadSessionWithSeq(list[0].session_id, seq)
        }
      }
      onNotify('已删除会话')
    } catch (err) {
      if (mountedRef.current && requestSeqRef.current === seq) {
        setStatus(err instanceof Error ? err.message : '删除会话失败', true)
      }
    } finally {
      if (mountedRef.current && requestSeqRef.current === seq) setBusyState(false)
    }
  }

  const ensureSession = async (seq: number): Promise<string | null> => {
    if (currentSessionId) return currentSessionId
    return createSessionForScope(seq)
  }

  const sendAskPayload = async (
    extra: Record<string, unknown>,
    opts: { isFollowupAction?: boolean; questionText?: string; followupTurnId?: string } = {},
  ) => {
    if (busyRef.current) return
    const seq = ++requestSeqRef.current
    awaitingDisplayRef.current = null
    setBusyState(true)
    setStatus('')
    if (opts.questionText) {
      localScopes.current.delete(currentSessionId)
      setDraftIds(ids => ids.includes(currentSessionId) ? ids.filter(id => id !== currentSessionId) : ids)
      clearPrivate()
      // Starting a new question supersedes any unresolved choose/approve turn on the backend.
      setTurns((prev) => prev.filter((t) => t.status !== 'choose' && t.status !== 'approve'))
      setVaultTurn(n=>n+1)
      // Start following on submit. A reply arriving after the reader has scrolled up
      // must not turn following back on, even when it adds a new card.
      stickToBottomRef.current = true
      setPendingQuestion(opts.questionText)
    }
    const scopeEpoch=privacyEpoch.current
    let draftSessionId = currentSessionId
    try {
      const sid = await ensureSession(seq)
      if (!sid || !mountedRef.current || requestSeqRef.current !== seq) return
      draftSessionId = sid
      const activeProfile = models.find((m) => m.id === selectedModelId)
      const body: Record<string, unknown> = {
        session_id: sid,
        ...(displayShared ? { display_shared: true } : {}),
        ...extra,
      }
      // AskRequest.one_action forbids scope_meeting_id and model_profile_* on turn_id follow-up actions
      if (!opts.isFollowupAction) {
        body.scope_meeting_id = scopeMeetingId || null
        if (activeProfile) {
          body.model_profile_id = activeProfile.id
          body.model_profile_version = activeProfile.version
          if (selectedEffort && activeProfile.efforts?.includes(selectedEffort)) {
            body.reasoning_effort = selectedEffort
          }
        }
      }
      const res = await apiRef.current<AskTurn>('/live/v2/ask', { method: 'POST', body })
      if (!mountedRef.current || requestSeqRef.current !== seq) return
      setRecoveredAnswer(null)
      const turnId = res.turn_id || res.id || String(Date.now())
      const normalizedTurn: AskTurn = {
        ...res,
        turn_id: turnId,
        question: res.question || opts.questionText,
      }
      if (normalizedTurn.private_speaker_read===true){
        const placeholder:AskTurn={turn_id:turnId,status:'local',private_speaker_read:true,question:'本机人物原话（未联网）',answer:'本机私密内容未保存在通用历史，请在当前授权下重新核对。'}
        upsertTurn(placeholder)
        if(!document.hidden&&scopeEpoch===privacyEpoch.current&&validStamp(res.speaker_view_stamp)){
          setSpeakerTransient({sid,scope:scopeMeetingId,stamp:res.speaker_view_stamp,turn:{...normalizedTurn,
            citations:[],memory_basis:undefined,coverage:[],source_meeting_id:undefined}})
        }else clearPrivate()
        try{await syncSessionAndList(sid,seq,placeholder)}catch{if(mountedRef.current&&requestSeqRef.current===seq)clearPrivate()}
      } else if (normalizedTurn.status === 'answered') {
        if (document.hidden) {
          awaitingDisplayRef.current = {
            sessionId: sid,
            turnId,
            question: normalizedTurn.question,
          }
          setStatus('回答已就绪，切回窗口后自动显示。', false)
          return
        }
        await confirmDisplay(sid, turnId, seq, normalizedTurn.question)
      } else if (normalizedTurn.status === 'choose' || normalizedTurn.status === 'approve') {
        upsertTurn(normalizedTurn)
      } else if (normalizedTurn.status === 'cancelled') {
        setTurns((prev) => prev.filter((t) => t.turn_id !== turnId))
        setStatus('已取消，可以继续提问。', false)
      } else {
        upsertTurn(normalizedTurn)
        try {
          await syncSessionAndList(sid, seq, normalizedTurn)
        } catch {
          // Keep locally returned turn visible if list refresh fails transiently.
        }
      }
    } catch (err) {
      if (mountedRef.current && requestSeqRef.current === seq) {
        if (opts.questionText && scopeEpoch===privacyEpoch.current && !document.hidden) {
          composerRef.current?.restoreDraftIfEmpty(draftSessionId, opts.questionText)
        }
        if (opts.followupTurnId && !extra.cancel) {
          // Backend transitions choose/approve out of interactive state before failing; drop stale card.
          setTurns((prev) => prev.filter((t) => t.turn_id !== opts.followupTurnId))
        }
        setStatus(err instanceof Error ? err.message : '提问失败', true)
      }
    } finally {
      if (mountedRef.current && requestSeqRef.current === seq) {
        setPendingQuestion(null)
        setBusyState(false)
      }
    }
  }

  const sendAskPayloadRef = useRef(sendAskPayload)
  sendAskPayloadRef.current = sendAskPayload
  const openSessionRef = useRef(openSession)
  openSessionRef.current = openSession
  const sessionsRef = useRef(sessions)
  sessionsRef.current = sessions

  const handleSubmitQuestion = useCallback(async (question: string) => {
    await sendAskPayloadRef.current({ question }, { isFollowupAction: false, questionText: question })
  }, [])

  const handleReaskQuestion = useCallback((question: string) => {
    void sendAskPayloadRef.current({ question }, { isFollowupAction: false, questionText: question })
  }, [])

  const handleFollowupAction = useCallback(
    (payload: Record<string, unknown>, followupTurnId: string) => {
      void sendAskPayloadRef.current(payload, { isFollowupAction: true, followupTurnId })
    },
    [],
  )

  const handleCitationClick = useCallback((cit: AskCitation) => {
    const mid = cit.meeting_id || scopeMeetingIdRef.current
    if (!mid) return
    if (cit.kind === 'summary' || cit.anchor) {
      onOpenSummaryRevisionRef.current(mid, cit.anchor)
    } else if (cit.segment_id) {
      onOpenTranscriptSourceRef.current(mid, cit.segment_id)
    }
  }, [])

  const handleAnswerFeedback = useCallback(
    (opts: {
      meetingId: string
      sessionId: string
      turnId: string
      sourceMeetingId?: string
    }) => {
      onOpenAnswerFeedbackRef.current(opts)
    },
    [],
  )

  const handleSelectSession = useCallback(
    (sid: string, buttonEl: HTMLButtonElement) => {
      const idx = sessionsRef.current.findIndex((item) => item.session_id === sid)
      if (idx >= 0 && !isSessionItemVisible(idx, buttonEl)) {
        requestSessionLocate(sid)
      }
      void openSessionRef.current(sid)
    },
    [isSessionItemVisible, requestSessionLocate],
  )

  const activeSpeakerTurn =
    speakerTransient &&
    speakerTransient.sid === currentSessionId &&
    speakerTransient.scope === scopeMeetingId &&
    privateLease.gate.valid(speakerTransient.stamp)
      ? speakerTransient.turn
      : null

  const renderedSessions = sessionsVirtual.isVirtualized
    ? sessions.slice(sessionsVirtual.startIndex, sessionsVirtual.endIndex)
    : sessions
  const renderedTurns = turnsVirtual.isVirtualized
    ? turns.slice(turnsVirtual.startIndex, turnsVirtual.endIndex)
    : turns

  const latestTurn = turns.length > 0 ? turns[turns.length - 1] : undefined
  const dynamicScopeLabel = useMemo(
    () => resolveTurnDynamicScopeLabel(latestTurn, scopeUnavailable, scopeMeeting?.title),
    [latestTurn, scopeUnavailable, scopeMeeting?.title],
  )

  if (displayShared) {
    return (
      <section
        id="vera-view"
        aria-labelledby="ask-heading"
        data-testid="vera-chat-shared-hidden"
        className="h-full min-h-0 flex flex-col bg-[var(--surface)]"
      >
        <header className="px-5 py-3 border-b border-[var(--line)] flex items-center justify-between gap-3 shrink-0">
          <h1 id="ask-heading" className="text-[15.5px] font-semibold text-[var(--text)] flex items-center gap-2">
            <img
              src="/static/vera-icon.png"
              alt=""
              className="w-5 h-5 rounded-[5px] object-contain shrink-0"
            />
            Vera 对话
          </h1>
        </header>
        <div className="flex-1 flex items-center justify-center p-6">
          <div className="max-w-[440px] w-full rounded-[16px] border border-[var(--line)] bg-[var(--raised)] p-6 text-center space-y-3">
            <div className="w-10 h-10 mx-auto rounded-full bg-[var(--panel)] border border-[var(--line)] flex items-center justify-center text-[var(--muted)]">
              <EyeOff className="w-5 h-5" />
            </div>
            <h2 className="text-[15px] font-semibold text-[var(--text)]">
              共享展示中，私人跨会对话已隐藏
            </h2>
            <p className="text-[13px] text-[var(--muted)] leading-relaxed">
              已暂停显示历史会话、项目范围与原话出处。切回私人视图后可继续查阅。
            </p>
            {onExitDisplayShared && (
              <div className="pt-1">
                <button
                  type="button"
                  onClick={onExitDisplayShared}
                  className="mac-btn-primary"
                >
                  切回私人视图
                </button>
              </div>
            )}
          </div>
        </div>
      </section>
    )
  }

  return (
    <section
      id="vera-view"
      aria-labelledby="ask-heading"
      className="h-full min-h-0 flex bg-[var(--surface)]"
    >
      {/* Left collapsible sessions rail */}
      {sessionsOpen && (
        <aside className="w-[248px] shrink-0 border-r border-[var(--line)] bg-[var(--settings-canvas)] flex flex-col min-h-0">
          <div className="p-3 border-b border-[var(--line)] flex items-center justify-between gap-2">
            <span className="text-[12.5px] font-semibold text-[var(--text)]">历史会话</span>
            <button
              id="ask-new"
              type="button"
              disabled={busy}
              onClick={() => void handleNewSession()}
              className="mac-btn-primary !h-[28px] !px-2.5 text-[12px]"
            >
              <Plus className="w-3.5 h-3.5" />
              新建
            </button>
          </div>
          <div
            ref={sessionsVirtual.scrollRef}
            data-glass-skip={sessions.length > 40 ? '' : undefined}
            className="flex-1 min-h-0 overflow-y-auto vera-scroll p-2"
          >
            {sessions.length === 0 ? (
              <p className="py-8 text-center text-[12.5px] text-[var(--muted)]">暂无历史会话</p>
            ) : (
              <div ref={sessionsListRef} className="flex flex-col">
                {sessionsVirtual.paddingTop > 0 && (
                  <div
                    aria-hidden="true"
                    className="shrink-0"
                    style={{ height: sessionsVirtual.paddingTop }}
                  />
                )}
                {renderedSessions.map((s, offset) => {
                  const absIdx = sessionsVirtual.isVirtualized
                    ? sessionsVirtual.startIndex + offset
                    : offset
                  return (
                    <div
                      key={s.session_id}
                      ref={sessionsVirtual.getItemRef(s.session_id)}
                      className={absIdx < sessions.length - 1 ? 'mb-1' : undefined}
                    >
                      <VeraSessionItem
                        session={s}
                        active={s.session_id === (currentSessionId ?? PRE_SESSION_DRAFT)}
                        busy={busy}
                        onSelect={handleSelectSession}
                      />
                    </div>
                  )
                })}
                {sessionsVirtual.paddingBottom > 0 && (
                  <div
                    aria-hidden="true"
                    className="shrink-0"
                    style={{ height: sessionsVirtual.paddingBottom }}
                  />
                )}
              </div>
            )}
          </div>
        </aside>
      )}

      {/* Main conversation column */}
      <div className="flex-1 min-w-0 min-h-0 flex flex-col">
        <header className="px-5 py-3 border-b border-[var(--line)] flex items-center justify-between gap-3 shrink-0">
          <div className="flex items-center gap-2.5 min-w-0">
            <button
              type="button"
              onClick={() => {
                const next = !sessionsOpen
                setSessionsOpen(next)
                if (next && currentSessionId) {
                  requestSessionLocate(currentSessionId)
                }
              }}
              aria-label="切换会话列表"
              aria-expanded={sessionsOpen}
              className="w-8 h-8 rounded-lg flex items-center justify-center text-[var(--muted)] hover:bg-[var(--hover)] hover:text-[var(--text)]"
            >
              <PanelLeft className="w-4 h-4" />
            </button>
            <div className="min-w-0">
              <h1 id="ask-heading" className="text-[15.5px] font-semibold text-[var(--text)] flex items-center gap-2">
                <img
                  src="/static/vera-icon.png"
                  alt=""
                  className="w-5 h-5 rounded-[5px] object-contain shrink-0"
                />
                Vera 对话
              </h1>
              <p data-testid="ask-scope-label" className="text-[12px] text-[var(--muted)] truncate">
                范围：{dynamicScopeLabel}
              </p>
            </div>
          </div>
          <div className="flex items-center gap-2 shrink-0">
            <button
              type="button"
              onClick={onOpenSettingsAI}
              className="mac-btn-ghost !h-[30px] !px-2.5 text-[12px]"
            >
              模型设置
            </button>
            {currentSessionId && (
              <button
                id="ask-clear"
                type="button"
                disabled={busy}
                onClick={() => void handleDeleteSession()}
                className="mac-btn-secondary !h-[30px] !px-2.5 text-[12px] hover:!text-[var(--danger)] hover:!border-[var(--danger-line)]"
              >
                <Trash2 className="w-3.5 h-3.5" />
                删除会话
              </button>
            )}
          </div>
        </header>
        {allowLocalVault&&!scopeUnavailable&&<LocalVaultLookup key={(currentSessionId??"new")+":"+scopeMeetingId+":"+vaultTurn} api={api} purpose="ask" meetingId={scopeMeetingId||undefined} getInitialQuery={()=>composerRef.current?.getDraft()??''}/>}

        {/* Conversation stream */}
        <div
          id="ask-chat"
          ref={turnsVirtual.scrollRef}
          onScroll={handleChatScroll}
          data-glass-skip={turns.length > 40 ? '' : undefined}
          role="region"
          aria-label="当前会话"
          className="flex-1 min-h-0 overflow-y-auto vera-scroll px-6 py-5"
        >
          {recoveredAnswer?.sessionId === currentSessionId && (
            <div className="mb-5 flex flex-wrap items-center justify-between gap-2 rounded-xl border border-[var(--line)] bg-[var(--surface)] px-3.5 py-2.5">
              <span className="text-[12.5px] text-[var(--muted)]">
                {recoveredAnswer.status === 'ready'
                  ? '这条回答已生成。查看时会再次核对会议授权。'
                  : '这场会话有一条回答正在生成。'}
              </span>
              <button type="button" disabled={busy} onClick={() => void recoverAnswer()} className="mac-btn-secondary">
                {recoveredAnswer.status === 'ready' ? '查看已生成的回答' : '检查回答进度'}
              </button>
            </div>
          )}
          {turns.length === 0 && !pendingQuestion && !recoveredAnswer ? (
            <div className="max-w-[540px] mx-auto py-16 text-center space-y-2">
              <p className="text-[15px] font-semibold text-[var(--text)]">
                向 Vera 追问会议结论、历史口径与依据
              </p>
              <p className="text-[13px] text-[var(--muted)] leading-relaxed">
                支持跨会议综合回答，点击回答中的引用可直接定位原话或纪要段落。
              </p>
            </div>
          ) : turns.length > 0 ? (
            <div ref={turnsListRef} className="flex flex-col">
              {turnsVirtual.paddingTop > 0 && (
                <div
                  aria-hidden="true"
                  className="shrink-0"
                  style={{ height: turnsVirtual.paddingTop }}
                />
              )}
              {renderedTurns.map((stored, offset) => {
                const absIdx = turnsVirtual.isVirtualized ? turnsVirtual.startIndex + offset : offset
                const turn =
                  activeSpeakerTurn && stored.turn_id === activeSpeakerTurn.turn_id
                    ? activeSpeakerTurn
                    : stored
                const interactiveBusy =
                  turn.status === 'choose' ||
                  turn.status === 'approve' ||
                  turn.status === 'forgotten' ||
                  turn.state === 'forgotten'
                    ? busy
                    : false
                return (
                  <div
                    key={stored.turn_id}
                    ref={turnsVirtual.getItemRef(stored.turn_id)}
                    className={absIdx < turns.length - 1 ? 'mb-5' : undefined}
                  >
                    <VeraChatTurnCard
                      turn={turn}
                      interactiveBusy={interactiveBusy}
                      currentSessionId={currentSessionId}
                      sessionOriginMeetingId={sessionOriginMeetingId}
                      scopeMeetingId={scopeMeetingId ?? ''}
                      onFollowupAction={handleFollowupAction}
                      onReaskQuestion={
                        !scopeUnavailable ? handleReaskQuestion : undefined
                      }
                      onCitationClick={handleCitationClick}
                      onOpenAnswerFeedback={handleAnswerFeedback}
                    />
                  </div>
                )
              })}
              {turnsVirtual.paddingBottom > 0 && (
                <div
                  aria-hidden="true"
                  className="shrink-0"
                  style={{ height: turnsVirtual.paddingBottom }}
                />
              )}
            </div>
          ) : null}
          {pendingQuestion && (
            <div className={`max-w-[780px] mx-auto space-y-3${turns.length > 0 ? ' mt-5' : ''}`}>
              <div className="flex justify-end">
                <div className="max-w-[86%] rounded-[18px] rounded-tr-[6px] bg-[var(--accent-solid)] text-white px-4 py-2.5 text-[14px] leading-relaxed [text-wrap:pretty]">
                  {pendingQuestion}
                </div>
              </div>
              <div className="rounded-[14px] border border-[var(--line)] bg-[var(--raised)] shadow-[0_1px_2px_rgba(15,23,42,0.035)] dark:shadow-[inset_0_1px_0_rgba(255,255,255,0.04)] p-4">
                <p className="text-[13px] text-[var(--muted)]">正在检索会议依据并整理回答…</p>
              </div>
            </div>
          )}
          <div ref={chatEndRef} />
        </div>

        {/* Isolated Composer */}
        <VeraChatComposer
          ref={composerRef}
          sessionId={currentSessionId}
          busy={busy}
          statusMsg={statusMsg}
          statusIsError={statusIsError}
          meetings={meetings}
          scopeMeetingId={scopeMeetingId}
          scopeMeeting={scopeMeeting}
          models={models}
          selectedModelId={selectedModelId}
          selectedEffort={selectedEffort}
          onSelectScope={selectScope}
          onSelectModel={setSelectedModelId}
          onSelectEffort={setSelectedEffort}
          onSubmitQuestion={handleSubmitQuestion}
          onOpenManualQuestion={onOpenManualQuestion}
        />
      </div>
    </section>
  )
}
