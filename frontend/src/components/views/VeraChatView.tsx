import {LocalVaultLookup} from '../meeting/LocalVaultLookup'
import {useSpeakerLease,validStamp} from '../../lib/speakerViewLease'
import React, { forwardRef, useCallback, useEffect, useImperativeHandle, useLayoutEffect, useMemo, useRef, useState } from 'react'
import {
  ChevronDown,
  MessageSquarePlus,
  PanelLeft,
  Plus,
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
  scopeMeetingId: string
  scopeMeeting: MeetingRecord | null
  models: AskModelProfile[]
  selectedModelId: string
  selectedEffort: string
  onSelectScope: (meetingId: string) => void
  onSelectModel: (modelId: string) => void
  onSelectEffort: (effort: string) => void
  onSubmitQuestion: (question: string) => Promise<void>
  onOpenManualQuestion?: (meetingId: string, prefill: string) => void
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
      if (!question || busy || submittingRef.current?.sessionId === sessionId) return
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
                  aria-expanded={scopeOpen}
                  onClick={() => {
                    setScopeOpen((v) => !v)
                    setModelPickerOpen(false)
                  }}
                  className="mac-btn-secondary !h-[32px] !px-3 text-[12.5px]"
                >
                  <span className="max-w-[180px] truncate">
                    {scopeMeeting ? scopeMeeting.title : '全部会议'}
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
                          !scopeMeetingId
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

              {scopeMeetingId && onOpenManualQuestion && (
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
              disabled={busy || !draft.trim()}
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

export function VeraChatView({
  allowLocalVault,
  api,
  meetings,
  initialSessionId,
  initialMeetingId,
  meetingEntryId,
  onNotify,
  onOpenSettingsAI,
  onOpenTranscriptSource,
  onOpenSummaryRevision,
  onOpenAnswerFeedback,
  onOpenManualQuestion,
}: VeraChatViewProps) {
  const effectiveEntryMeetingId = meetingEntryId || null
  const initialScope = effectiveEntryMeetingId || initialMeetingId || ''
  const [sessionsOpen, setSessionsOpen] = useState(true)
  const [sessions, setSessions] = useState<AskSessionSummary[]>([])
  const [currentSessionId, setCurrentSessionId] = useState<string | null>(initialSessionId ?? null)
  const [sessionOriginMeetingId, setSessionOriginMeetingId] = useState<string | null>(initialScope || null)
  const [turns, setTurns] = useState<AskTurn[]>([])
  const [scopeMeetingId, setScopeMeetingId] = useState<string>(initialScope)

  const [models, setModels] = useState<AskModelProfile[]>([])
  const [selectedModelId, setSelectedModelId] = useState<string>('')
  const [selectedEffort, setSelectedEffort] = useState<string>('')

  const [vaultTurn,setVaultTurn]=useState(0)
  const composerRef = useRef<VeraChatComposerHandle | null>(null)
  const [pendingQuestion, setPendingQuestion] = useState<string | null>(null)
  const [recoveredAnswer, setRecoveredAnswer] = useState<(AskPendingAnswer & { sessionId: string }) | null>(null)
  const [busy, setBusy] = useState(false)
  const [speakerTransient,setSpeakerTransient]=useState<{sid:string;scope:string;stamp:string;turn:AskTurn}|null>(null)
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
  const apiRef = useRef(api)
  apiRef.current = api
  const mountedRef = useRef(true)
  const busyRef = useRef(false)
  const requestSeqRef = useRef(0)
  const entrySessionRef = useRef(initialSessionId)
  const awaitingDisplayRef = useRef<{ sessionId: string; turnId: string; question?: string } | null>(null)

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
    setSessions(listRes.sessions ?? [])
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
    if (autoOpen && composerRef.current?.getDraft()) return
    setCurrentSessionId(data.session_id)
    setSessionOriginMeetingId(data.meeting_id ?? null)
    setTurns(data.turns ?? [])
    setRecoveredAnswer(data.pending_answer ? { ...data.pending_answer, sessionId: sid } : null)
    setScopeMeetingId(data.meeting_id || '')
  }

  const openSession = async (sid: string, fromRoute = false) => {
    clearPrivate()
    if (busyRef.current && !fromRoute) return
    const seq = ++requestSeqRef.current
    awaitingDisplayRef.current = null
    setPendingQuestion(null)
    setStatus('')
    setBusyState(true)
    try {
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
      setSessions(list)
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
    if (initialSessionId) void openSession(initialSessionId, true)
  }, [initialSessionId])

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

  useEffect(() => {
    chatEndRef.current?.scrollIntoView?.({ behavior: 'smooth' })
  }, [turns.length, pendingQuestion])

  const createSessionForScope = async (seq: number): Promise<string | null> => {
    // Only bind meeting_entry=True when explicitly entered from a meeting detail view.
    // Global Vera view must always use /live/v2/ask/session so history exclusion & approval boundaries hold.
    const useMeetingEntry = Boolean(effectiveEntryMeetingId && scopeMeetingId === effectiveEntryMeetingId)
    const route = useMeetingEntry
      ? `/live/v2/meetings/${encodeURIComponent(scopeMeetingId)}/ask/workspace-session`
      : '/live/v2/ask/session'
    const body = useMeetingEntry ? {} : scopeMeetingId ? { meeting_id: scopeMeetingId } : {}
    const created = await apiRef.current<{ session_id: string }>(route, {
      method: 'POST',
      body,
    })
    if (!mountedRef.current || requestSeqRef.current !== seq) return null
    setCurrentSessionId(created.session_id)
    setRecoveredAnswer(null)
    setSessionOriginMeetingId(scopeMeetingId || null)
    return created.session_id
  }

  const handleNewSession = async () => {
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
      if (mountedRef.current && requestSeqRef.current === seq) setSessions(listRes.sessions ?? [])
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
      if (!mountedRef.current || requestSeqRef.current !== seq) return
      setCurrentSessionId(null)
      setRecoveredAnswer(null)
      setSessionOriginMeetingId(null)
      setTurns([])
      const listRes = await apiRef.current<{ sessions?: AskSessionSummary[] }>('/live/v2/ask/sessions')
      if (mountedRef.current && requestSeqRef.current === seq) {
        const list = listRes.sessions ?? []
        setSessions(list)
        if (list[0]) await loadSessionWithSeq(list[0].session_id, seq)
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
    const seq = ++requestSeqRef.current
    awaitingDisplayRef.current = null
    setBusyState(true)
    setStatus('')
    if (opts.questionText) {
      clearPrivate()
      // Starting a new question supersedes any unresolved choose/approve turn on the backend.
      setTurns((prev) => prev.filter((t) => t.status !== 'choose' && t.status !== 'approve'))
      setVaultTurn(n=>n+1)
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

  const handleSubmitQuestion = useCallback(async (question: string) => {
    await sendAskPayloadRef.current({ question }, { isFollowupAction: false, questionText: question })
  }, [])

  const scopeMeeting = useMemo(
    () => meetings.find((m) => m.id === scopeMeetingId) ?? null,
    [meetings, scopeMeetingId],
  )

  const canLocateCitation = (cit: AskCitation): boolean => {
    const mid = cit.meeting_id || scopeMeetingId
    return Boolean(mid && (cit.kind === 'summary' || cit.anchor || cit.segment_id))
  }

  const handleCitationClick = (cit: AskCitation) => {
    const mid = cit.meeting_id || scopeMeetingId
    if (!mid) return
    if (cit.kind === 'summary' || cit.anchor) {
      onOpenSummaryRevision(mid, cit.anchor)
    } else if (cit.segment_id) {
      onOpenTranscriptSource(mid, cit.segment_id)
    }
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
          <div className="flex-1 min-h-0 overflow-y-auto vera-scroll p-2 space-y-1">
            {sessions.length === 0 ? (
              <p className="py-8 text-center text-[12.5px] text-[var(--muted)]">暂无历史会话</p>
            ) : (
              sessions.map((s) => {
                const active = s.session_id === currentSessionId
                return (
                  <button
                    key={s.session_id}
                    type="button"
                    disabled={busy}
                    onClick={() => void openSession(s.session_id)}
                    className={`w-full text-left rounded-xl px-3 py-2 text-[12.5px] transition disabled:opacity-60 ${
                      active
                        ? 'bg-[var(--surface)] border border-[var(--border)] text-[var(--text)] font-medium shadow-[0_1px_2px_rgba(15,23,42,0.05)]'
                        : 'text-[var(--body-ink)] hover:bg-[var(--hover)]'
                    }`}
                  >
                    <div className="truncate">
                      {s.title || '新对话'}
                      {s.pending_answer && (
                        <span className="ml-1 text-[11px] text-[var(--muted)]">
                          · {s.pending_answer === 'ready' ? '有待查看回答' : '回答生成中'}
                        </span>
                      )}
                    </div>
                    {s.updated_at && (
                      <div className="text-[11px] text-[var(--muted)] mono-num mt-0.5">
                        {formatTime(s.updated_at)}
                      </div>
                    )}
                  </button>
                )
              })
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
              onClick={() => setSessionsOpen((v) => !v)}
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
              <p className="text-[12px] text-[var(--muted)] truncate">
                范围：{scopeMeeting ? scopeMeeting.title : '全部会议与已授权记忆'}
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
        {allowLocalVault&&<LocalVaultLookup key={(currentSessionId??"new")+":"+scopeMeetingId+":"+vaultTurn} api={api} purpose="ask" meetingId={scopeMeetingId||undefined} getInitialQuery={()=>composerRef.current?.getDraft()??''}/>}

        {/* Conversation stream */}
        <div
          id="ask-chat"
          data-glass-skip={turns.length > 40 ? '' : undefined}
          role="region"
          aria-label="当前会话"
          className="flex-1 min-h-0 overflow-y-auto vera-scroll px-6 py-5 space-y-5"
        >
          {recoveredAnswer?.sessionId === currentSessionId && (
            <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-[var(--line)] bg-[var(--surface)] px-3.5 py-2.5">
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
          ) : (
            turns.map((stored) => {
              const turn=speakerTransient&&stored.turn_id===speakerTransient.turn.turn_id&&
                speakerTransient.sid===currentSessionId&&speakerTransient.scope===scopeMeetingId&&
                privateLease.gate.valid(speakerTransient.stamp)?speakerTransient.turn:stored
              const citedMeetingIds = Array.from(
                new Set((turn.citations ?? []).map((c) => c.meeting_id).filter(Boolean)),
              )
              const feedbackSourceMeetingId =
                turn.source_meeting_id || citedMeetingIds[0] || ''
              const canSubmitFeedback = Boolean(
                turn.status === 'answered' &&
                  turn.answer &&
                  currentSessionId &&
                  sessionOriginMeetingId &&
                  feedbackSourceMeetingId,
              )
              const coverageLabel = formatCoverageLabel(turn)
              const approveMeetings = (turn.meetings ?? []).map((m) => m.title).filter(Boolean)
              const showCitations = Boolean(
                turn.status !== 'approve' && turn.citations && turn.citations.length > 0,
              )

              return (
                <div key={turn.turn_id} className="max-w-[780px] mx-auto space-y-3">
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
                              disabled={busy}
                              onClick={() =>
                                void sendAskPayload(
                                  {
                                    turn_id: turn.turn_id,
                                    meeting_id: cand.meeting_id,
                                  },
                                  { isFollowupAction: true, followupTurnId: turn.turn_id },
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
                            disabled={busy}
                            onClick={() =>
                              void sendAskPayload(
                                {
                                  turn_id: turn.turn_id,
                                  cancel: true,
                                },
                                { isFollowupAction: true, followupTurnId: turn.turn_id },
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
                        {((turn.citations && turn.citations.length > 0) ||
                          (turn.excerpts && turn.excerpts.length > 0)) && (
                          <div className="space-y-1.5 max-h-44 overflow-y-auto vera-scroll">
                            {(turn.citations ?? []).map((cit, idx) => {
                              const title = citationTitle(cit, '')
                              const ts = citationTimestamp(cit)
                              const quote = citationQuote(cit)
                              return (
                                <div
                                  key={idx}
                                  className="rounded-xl border border-[var(--line)] bg-[var(--surface)] px-3 py-2 text-[12.5px]"
                                >
                                  {(title || ts) && (
                                    <div className="text-[11.5px] font-medium text-[var(--muted)] mb-0.5">
                                      {[title, ts].filter(Boolean).join(' · ')}
                                    </div>
                                  )}
                                  <p className="text-[var(--body-ink)] leading-relaxed">{quote}</p>
                                </div>
                              )
                            })}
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
                            disabled={busy}
                            onClick={() =>
                              void sendAskPayload(
                                {
                                  turn_id: turn.turn_id,
                                  approval_id: turn.approval_id,
                                },
                                { isFollowupAction: true, followupTurnId: turn.turn_id },
                              )
                            }
                            className="mac-btn-primary !h-[32px] !px-3.5 text-[12.5px]"
                          >
                            仅允许本次发送
                          </button>
                          {turn.can_use_available && (
                            <button
                              type="button"
                              disabled={busy}
                              onClick={() =>
                                void sendAskPayload(
                                  {
                                    turn_id: turn.turn_id,
                                    use_available: true,
                                  },
                                  { isFollowupAction: true, followupTurnId: turn.turn_id },
                                )
                              }
                              className="mac-btn-secondary !h-[32px] !px-3.5 text-[12.5px]"
                            >
                              仅用已授权会议回答
                            </button>
                          )}
                          <button
                            type="button"
                            disabled={busy}
                            onClick={() =>
                              void sendAskPayload(
                                {
                                  turn_id: turn.turn_id,
                                  cancel: true,
                                },
                                { isFollowupAction: true, followupTurnId: turn.turn_id },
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
                        {turn.memory_basis.length > 0 && <details className="text-sm">
                          <summary>依据：业务记忆（不是会议原话）</summary>
                          {turn.memory_basis.map(card => <div key={card.id} className="py-2">
                            <p>{card.text}</p><small>{card.scope || '通用'} · 生效 {card.effective_on} · 版本 {card.version}</small>
                          </div>)}
                        </details>}
                      </div>
                    )}
                    {turn.answer && !turn.memory_basis && (
                      <MarkdownView content={turn.answer} literalRanges={turn.answer_literals} literalText={answerTitles(turn)} />
                    )}

                    {turn.uncertainty && turn.uncertainty.length > 0 && (
                      <ul className="rounded-xl border border-[var(--line)] bg-[var(--surface)] px-3.5 py-2.5 space-y-1 text-[12.5px] text-[var(--muted)]">
                        {turn.uncertainty.map((item, idx) => (
                          <li key={idx} className="leading-relaxed">
                            {item}
                          </li>
                        ))}
                      </ul>
                    )}

                    {showCitations && (
                      <div className="space-y-1.5 pt-2 border-t border-[var(--line)]">
                        {(turn.citations ?? []).map((cit, idx) => {
                          const title = citationTitle(cit, `引用 ${idx + 1}`)
                          const ts = citationTimestamp(cit)
                          const quote = citationQuote(cit)
                          const clickable = canLocateCitation(cit)
                          return (
                            <div
                              key={idx}
                              className="rounded-xl border border-[var(--line)] bg-[var(--surface)] px-3 py-2 space-y-1"
                            >
                              {clickable ? (
                                <button
                                  type="button"
                                  onClick={() => handleCitationClick(cit)}
                                  className="inline-flex items-center gap-1.5 text-left text-[12px] font-medium text-[var(--accent-ink)] hover:underline"
                                >
                                  <span>{title}</span>
                                  {ts && <span className="text-[11px] text-[var(--muted)] mono-num">· {ts}</span>}
                                </button>
                              ) : (
                                <div className="inline-flex items-center gap-1.5 text-[12px] font-medium text-[var(--text)]">
                                  <span>{title}</span>
                                  {ts && <span className="text-[11px] text-[var(--muted)] mono-num">· {ts}</span>}
                                </div>
                              )}
                              {cit.transcript_disputed ? (
                                <p className="text-[12px] text-[var(--muted)] leading-relaxed">
                                  转写存在分歧，点击上方出处核对原音。
                                </p>
                              ) : (
                                quote && (
                                  <p className="text-[12px] text-[var(--muted)] leading-relaxed line-clamp-2">
                                    {quote}
                                  </p>
                                )
                              )}
                            </div>
                          )
                        })}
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
          )}
          {pendingQuestion && (
            <div className="max-w-[780px] mx-auto space-y-3">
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
          onSelectScope={setScopeMeetingId}
          onSelectModel={setSelectedModelId}
          onSelectEffort={setSelectedEffort}
          onSubmitQuestion={handleSubmitQuestion}
          onOpenManualQuestion={onOpenManualQuestion}
        />
      </div>
    </section>
  )
}
