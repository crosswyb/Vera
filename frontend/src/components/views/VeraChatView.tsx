import React, { useEffect, useRef, useState } from 'react'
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
import type {
  AskCitation,
  AskModelProfile,
  AskSessionSummary,
  AskTurn,
  MeetingRecord,
} from '../../lib/types'
import { formatTime } from '../../lib/format'

export interface VeraChatViewProps {
  api: <T = unknown>(path: string, opts?: { method?: 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE'; body?: unknown }) => Promise<T>
  meetings: MeetingRecord[]
  initialSessionId?: string | null
  initialMeetingId?: string | null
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

export function VeraChatView({
  api,
  meetings,
  initialSessionId,
  initialMeetingId,
  onNotify,
  onOpenSettingsAI,
  onOpenTranscriptSource,
  onOpenSummaryRevision,
  onOpenAnswerFeedback,
  onOpenManualQuestion,
}: VeraChatViewProps) {
  const [sessionsOpen, setSessionsOpen] = useState(true)
  const [sessions, setSessions] = useState<AskSessionSummary[]>([])
  const [currentSessionId, setCurrentSessionId] = useState<string | null>(initialSessionId ?? null)
  const [turns, setTurns] = useState<AskTurn[]>([])
  const [scopeMeetingId, setScopeMeetingId] = useState<string>(initialMeetingId || '')
  const [scopeOpen, setScopeOpen] = useState(false)
  const [scopeSearch, setScopeSearch] = useState('')

  const [models, setModels] = useState<AskModelProfile[]>([])
  const [selectedModelId, setSelectedModelId] = useState<string>('')
  const [selectedEffort, setSelectedEffort] = useState<string>('')
  const [modelPickerOpen, setModelPickerOpen] = useState(false)

  const [draft, setDraft] = useState('')
  const [busy, setBusy] = useState(false)
  const [statusMsg, setStatusMsg] = useState('')
  const chatEndRef = useRef<HTMLDivElement | null>(null)
  const mountedRef = useRef(true)

  useEffect(() => {
    mountedRef.current = true
    return () => {
      mountedRef.current = false
    }
  }, [])

  const loadSessionsAndModels = async () => {
    try {
      const [sessRes, modelRes] = await Promise.all([
        api<{ sessions?: AskSessionSummary[] }>('/live/v2/ask/sessions'),
        api<{ profiles?: AskModelProfile[]; default_id?: string }>('/live/v2/ask/models'),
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
      if (!currentSessionId && list.length > 0) {
        await openSession(list[0].session_id)
      }
    } catch (err) {
      if (mountedRef.current) {
        setStatusMsg(err instanceof Error ? err.message : '加载会话失败')
      }
    }
  }

  const openSession = async (sid: string) => {
    setStatusMsg('')
    try {
      const data = await api<{ session_id: string; meeting_id?: string | null; turns?: AskTurn[] }>(
        `/live/v2/ask/session/${encodeURIComponent(sid)}`,
      )
      if (!mountedRef.current) return
      setCurrentSessionId(data.session_id)
      setTurns(data.turns ?? [])
      if (data.meeting_id) setScopeMeetingId(data.meeting_id)
    } catch (err) {
      if (mountedRef.current) {
        setStatusMsg(err instanceof Error ? err.message : '读取会话失败')
      }
    }
  }

  useEffect(() => {
    void loadSessionsAndModels()
  }, [])

  useEffect(() => {
    const profile = models.find((m) => m.id === selectedModelId)
    if (profile?.efforts?.length) {
      setSelectedEffort((prev) =>
        prev && profile.efforts!.includes(prev) ? prev : profile.default_effort || profile.efforts![0],
      )
    } else {
      setSelectedEffort('')
    }
  }, [selectedModelId, models])

  useEffect(() => {
    chatEndRef.current?.scrollIntoView({ behavior: 'smooth' })
  }, [turns.length])

  const handleNewSession = async () => {
    setBusy(true)
    setStatusMsg('')
    try {
      const created = await api<{ session_id: string }>('/live/v2/ask/session', {
        method: 'POST',
        body: scopeMeetingId ? { meeting_id: scopeMeetingId } : {},
      })
      if (!mountedRef.current) return
      setCurrentSessionId(created.session_id)
      setTurns([])
      const listRes = await api<{ sessions?: AskSessionSummary[] }>('/live/v2/ask/sessions')
      if (mountedRef.current) setSessions(listRes.sessions ?? [])
    } catch (err) {
      if (mountedRef.current) setStatusMsg(err instanceof Error ? err.message : '新建会话失败')
    } finally {
      if (mountedRef.current) setBusy(false)
    }
  }

  const handleDeleteSession = async () => {
    if (!currentSessionId || busy) return
    setBusy(true)
    try {
      await api(`/live/v2/ask/session/${encodeURIComponent(currentSessionId)}`, {
        method: 'DELETE',
        body: {},
      })
      if (!mountedRef.current) return
      setCurrentSessionId(null)
      setTurns([])
      const listRes = await api<{ sessions?: AskSessionSummary[] }>('/live/v2/ask/sessions')
      if (mountedRef.current) {
        const list = listRes.sessions ?? []
        setSessions(list)
        if (list[0]) await openSession(list[0].session_id)
      }
      onNotify('已删除会话')
    } catch (err) {
      if (mountedRef.current) setStatusMsg(err instanceof Error ? err.message : '删除会话失败')
    } finally {
      if (mountedRef.current) setBusy(false)
    }
  }

  const ensureSession = async (): Promise<string> => {
    if (currentSessionId) return currentSessionId
    const created = await api<{ session_id: string }>('/live/v2/ask/session', {
      method: 'POST',
      body: scopeMeetingId ? { meeting_id: scopeMeetingId } : {},
    })
    setCurrentSessionId(created.session_id)
    return created.session_id
  }

  const sendAskPayload = async (
    extra: Record<string, unknown>,
    opts: { isFollowupAction?: boolean; clearDraft?: boolean } = {},
  ) => {
    setBusy(true)
    setStatusMsg('')
    try {
      const sid = await ensureSession()
      const activeProfile = models.find((m) => m.id === selectedModelId)
      const body: Record<string, unknown> = {
        session_id: sid,
        ...extra,
      }
      // AskRequest.one_action forbids scope_meeting_id and model_profile_* on turn_id follow-up actions
      if (!opts.isFollowupAction) {
        if (scopeMeetingId) body.scope_meeting_id = scopeMeetingId
        if (activeProfile) {
          body.model_profile_id = activeProfile.id
          body.model_profile_version = activeProfile.version
          if (selectedEffort) body.reasoning_effort = selectedEffort
        }
      }
      const res = await api<AskTurn>('/live/v2/ask', { method: 'POST', body })
      if (!mountedRef.current) return
      if (opts.clearDraft) setDraft('')
      const turnId = res.turn_id || res.id || String(Date.now())
      const normalizedTurn: AskTurn = { ...res, turn_id: turnId }
      // Interactive choose/approve turns are not persisted in GET /session yet — merge directly!
      if (normalizedTurn.status === 'choose' || normalizedTurn.status === 'approve') {
        setTurns((prev) => {
          const idx = prev.findIndex((t) => t.turn_id === turnId)
          if (idx >= 0) {
            const copy = [...prev]
            copy[idx] = normalizedTurn
            return copy
          }
          return [...prev, normalizedTurn]
        })
      } else {
        const sess = await api<{ turns?: AskTurn[] }>(`/live/v2/ask/session/${encodeURIComponent(sid)}`)
        if (mountedRef.current) {
          setTurns(sess.turns ?? [normalizedTurn])
        }
      }
      const listRes = await api<{ sessions?: AskSessionSummary[] }>('/live/v2/ask/sessions')
      if (mountedRef.current) setSessions(listRes.sessions ?? [])
    } catch (err) {
      if (mountedRef.current) {
        setStatusMsg(err instanceof Error ? err.message : '提问失败')
      }
    } finally {
      if (mountedRef.current) setBusy(false)
    }
  }

  const handleSubmit = async (e?: React.FormEvent) => {
    e?.preventDefault()
    const question = draft.trim()
    if (!question || busy) return
    await sendAskPayload({ question }, { isFollowupAction: false, clearDraft: true })
  }

  const activeModel = models.find((m) => m.id === selectedModelId) ?? null
  const efforts = activeModel?.efforts ?? []
  const effortIndex = Math.max(0, efforts.indexOf(selectedEffort))
  const scopeMeeting = meetings.find((m) => m.id === scopeMeetingId) ?? null
  const filteredScopeMeetings = meetings.filter(
    (m) =>
      !scopeSearch.trim() ||
      m.title.toLowerCase().includes(scopeSearch.trim().toLowerCase()),
  )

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
                    onClick={() => void openSession(s.session_id)}
                    className={`w-full text-left rounded-xl px-3 py-2 text-[12.5px] transition ${
                      active
                        ? 'bg-[var(--surface)] border border-[var(--border)] text-[var(--text)] font-medium shadow-[0_1px_2px_rgba(15,23,42,0.05)]'
                        : 'text-[var(--body-ink)] hover:bg-[var(--hover)]'
                    }`}
                  >
                    <div className="truncate">{s.title || '新对话'}</div>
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

        {/* Conversation stream */}
        <div
          id="ask-chat"
          role="region"
          aria-label="当前会话"
          className="flex-1 min-h-0 overflow-y-auto vera-scroll px-6 py-5 space-y-5"
        >
          {turns.length === 0 ? (
            <div className="max-w-[540px] mx-auto py-16 text-center space-y-2">
              <p className="text-[15px] font-semibold text-[var(--text)]">
                向 Vera 追问会议结论、历史口径与依据
              </p>
              <p className="text-[13px] text-[var(--muted)] leading-relaxed">
                支持跨会议综合回答，点击回答中的引用可直接定位原话或纪要段落。
              </p>
            </div>
          ) : (
            turns.map((turn) => {
              const citedMeetingIds = Array.from(
                new Set((turn.citations ?? []).map((c) => c.meeting_id).filter(Boolean)),
              )
              const feedbackSourceMeetingId =
                turn.source_meeting_id || citedMeetingIds[0] || scopeMeetingId || ''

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
                                  { isFollowupAction: true },
                                )
                              }
                              className="rounded-xl border border-[var(--border)] bg-[var(--surface)] px-3 py-2 text-left hover:border-[var(--accent)] transition"
                            >
                              <div className="text-[13px] font-medium text-[var(--text)]">
                                {cand.title}
                              </div>
                              {cand.reason && (
                                <div className="text-[11.5px] text-[var(--muted)] mt-0.5">
                                  {cand.reason}
                                </div>
                              )}
                            </button>
                          ))}
                        </div>
                      </div>
                    )}

                    {turn.status === 'approve' && (
                      <div className="space-y-3">
                        <div className="text-[13.5px] font-medium text-[var(--text)]">
                          发送往期会议摘录前请确认授权
                        </div>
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
                        {((turn.citations && turn.citations.length > 0) ||
                          (turn.excerpts && turn.excerpts.length > 0)) && (
                          <div className="space-y-1.5 max-h-40 overflow-y-auto vera-scroll">
                            {(turn.citations ?? []).map((cit, idx) => (
                              <div
                                key={idx}
                                className="rounded-xl border border-[var(--line)] bg-[var(--surface)] px-3 py-2 text-[12.5px]"
                              >
                                {cit.meeting_title && (
                                  <div className="text-[11.5px] font-medium text-[var(--muted)] mb-0.5">
                                    {cit.meeting_title}
                                  </div>
                                )}
                                <p className="text-[var(--body-ink)]">{cit.quote || cit.label || ''}</p>
                              </div>
                            ))}
                            {(turn.excerpts ?? []).map((ex, idx) => (
                              <div
                                key={`ex-${idx}`}
                                className="rounded-xl border border-[var(--line)] bg-[var(--surface)] px-3 py-2 text-[12.5px]"
                              >
                                {ex.meeting_title && (
                                  <div className="text-[11.5px] font-medium text-[var(--muted)] mb-0.5">
                                    {ex.meeting_title}
                                  </div>
                                )}
                                <p className="text-[var(--body-ink)]">{ex.text}</p>
                              </div>
                            ))}
                          </div>
                        )}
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
                                { isFollowupAction: true },
                              )
                            }
                            className="mac-btn-primary !h-[32px] !px-3.5 text-[12.5px]"
                          >
                            仅允许本次发送
                          </button>
                          <button
                            type="button"
                            disabled={busy}
                            onClick={() =>
                              void sendAskPayload(
                                {
                                  turn_id: turn.turn_id,
                                  use_available: true,
                                },
                                { isFollowupAction: true },
                              )
                            }
                            className="mac-btn-secondary !h-[32px] !px-3.5 text-[12.5px]"
                          >
                            仅用已授权会议回答
                          </button>
                          <button
                            type="button"
                            disabled={busy}
                            onClick={() =>
                              void sendAskPayload(
                                {
                                  turn_id: turn.turn_id,
                                  cancel: true,
                                },
                                { isFollowupAction: true },
                              )
                            }
                            className="mac-btn-ghost !h-[32px] !px-3 text-[12.5px] hover:!text-[var(--danger)]"
                          >
                            取消本轮
                          </button>
                        </div>
                      </div>
                    )}

                    {turn.answer && <MarkdownView content={turn.answer} />}

                    {turn.citations && turn.citations.length > 0 && (
                      <div className="flex flex-wrap gap-1.5 pt-1 border-t border-[var(--line)]">
                        {turn.citations.map((cit, idx) => (
                          <button
                            key={idx}
                            type="button"
                            onClick={() => handleCitationClick(cit)}
                            className="rounded-full border border-[var(--border)] bg-[var(--surface)] px-2.5 py-0.5 text-[11.5px] text-[var(--accent-ink)] hover:bg-[var(--accent-soft)] transition"
                          >
                            {cit.label || cit.meeting_title || `引用 ${idx + 1}`}
                          </button>
                        ))}
                      </div>
                    )}

                    {turn.answer && currentSessionId && feedbackSourceMeetingId && (
                      <div className="flex items-center justify-between pt-1 text-[12px] text-[var(--muted)]">
                        <span>{turn.coverage?.label || ''}</span>
                        <button
                          type="button"
                          onClick={() =>
                            onOpenAnswerFeedback({
                              meetingId: feedbackSourceMeetingId,
                              sessionId: currentSessionId,
                              turnId: turn.turn_id,
                              sourceMeetingId: feedbackSourceMeetingId,
                            })
                          }
                          className="inline-flex items-center gap-1 hover:text-[var(--text)] transition"
                        >
                          <MessageSquarePlus className="w-3.5 h-3.5" />
                          反馈写法
                        </button>
                      </div>
                    )}
                  </div>
                </div>
              )
            })
          )}
          <div ref={chatEndRef} />
        </div>

        {/* Composer */}
        <form
          id="ask-form"
          onSubmit={handleSubmit}
          className="px-6 py-4 border-t border-[var(--line)] bg-[var(--surface)] shrink-0"
        >
          <div className="max-w-[780px] mx-auto space-y-2.5">
            {statusMsg && (
              <p role="status" className="text-[12.5px] text-[var(--danger)]">
                {statusMsg}
              </p>
            )}
            <textarea
              id="ask-input"
              rows={2}
              maxLength={1000}
              value={draft}
              disabled={busy}
              placeholder="输入问题…（Enter 发送，Shift+Enter 换行）"
              onChange={(e) => setDraft(e.target.value)}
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
                <div className="relative">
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
                        value={scopeSearch}
                        onChange={(e) => setScopeSearch(e.target.value)}
                        placeholder="搜索会议名称…"
                        className="vera-field !py-1.5 text-[12.5px]"
                      />
                      <div className="max-h-52 overflow-y-auto vera-scroll space-y-0.5">
                        <button
                          type="button"
                          onClick={() => {
                            setScopeMeetingId('')
                            setScopeOpen(false)
                          }}
                          className={`w-full text-left px-2.5 py-1.5 rounded-lg text-[12.5px] ${
                            !scopeMeetingId
                              ? 'bg-[var(--accent-soft)] text-[var(--accent-ink)] font-medium'
                              : 'hover:bg-[var(--hover)]'
                          }`}
                        >
                          全部会议
                        </button>
                        {filteredScopeMeetings.map((m) => (
                          <button
                            key={m.id}
                            type="button"
                            onClick={() => {
                              setScopeMeetingId(m.id)
                              setScopeOpen(false)
                            }}
                            className={`w-full text-left px-2.5 py-1.5 rounded-lg text-[12.5px] truncate ${
                              scopeMeetingId === m.id
                                ? 'bg-[var(--accent-soft)] text-[var(--accent-ink)] font-medium'
                                : 'hover:bg-[var(--hover)]'
                            }`}
                          >
                            {m.title}
                          </button>
                        ))}
                      </div>
                    </div>
                  )}
                </div>

                {/* Model & reasoning effort picker */}
                <div className="relative">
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
                              onClick={() => setSelectedModelId(prof.id)}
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
                              onChange={(v) => setSelectedEffort(efforts[Math.round(v)] || '')}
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
                aria-label="发送"
                className="mac-btn-primary"
              >
                <Send className="w-3.5 h-3.5" />
                <span>{busy ? '正在整理…' : '发送'}</span>
              </button>
            </div>
          </div>
        </form>
      </div>
    </section>
  )
}
