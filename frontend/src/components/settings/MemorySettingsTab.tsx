import React, { useEffect, useState } from 'react'
import { ArrowLeft, ChevronRight, Pause, Play, RefreshCw, Square, Trash2 } from 'lucide-react'
import { Switch } from '../liquid-glass/controls/Switch'
import type { BusinessMemoryEntry, BusinessMemorySnapshot } from '../../lib/types'
import { formatTime } from '../../lib/format'
import { BusinessMemoryConfirmDialog, type MemoryConfirmMode } from '../dialogs/BusinessMemoryConfirmDialog'

export interface MemorySettingsTabProps {
  api: <T = unknown>(path: string, opts?: { method?: 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE'; body?: unknown }) => Promise<T>
  effectiveTheme?: 'light' | 'dark'
  customHotwordCount?: number
  onOpenCustomHotwords?: () => void
  onOpenTranscriptSource: (meetingId: string, segmentId: string) => void
  onOpenSummaryRevision: (meetingId: string, anchor?: string) => void
}

interface HistoryGrantItem {
  meeting_id: string
  title: string
  allowed?: boolean
  excluded?: boolean
}

export function MemorySettingsTab({
  api,
  effectiveTheme = 'light',
  customHotwordCount = 0,
  onOpenCustomHotwords,
  onOpenTranscriptSource,
  onOpenSummaryRevision,
}: MemorySettingsTabProps) {
  const [snap, setSnap] = useState<BusinessMemorySnapshot | null>(null)
  const [historyGrants, setHistoryGrants] = useState<HistoryGrantItem[]>([])
  const [historyRecipient, setHistoryRecipient] = useState<{ id?: string; label?: string }>({})
  const [view, setView] = useState<'home' | 'library'>('home')
  const [dirQuery, setDirQuery] = useState('')
  const [dirMeeting, setDirMeeting] = useState('')
  const [selectedEntryId, setSelectedEntryId] = useState<string | null>(null)
  const [exclFilter, setExclFilter] = useState('')
  const [exclStatus, setExclStatus] = useState<'all' | 'included' | 'excluded'>('all')
  const [histFilter, setHistFilter] = useState('')
  const [histStatus, setHistStatus] = useState<'all' | 'allowed' | 'excluded' | 'ask'>('all')

  // Manual entry form
  const [editingEntryId, setEditingEntryId] = useState<string | null>(null)
  const [editingVersion, setEditingVersion] = useState<number>(1)
  const [entryKind, setEntryKind] = useState<'term' | 'rule' | 'verification'>('term')
  const [entrySubject, setEntrySubject] = useState('')
  const [entryKey, setEntryKey] = useState('')
  const [entryScope, setEntryScope] = useState('')
  const [entryAliases, setEntryAliases] = useState('')
  const [entryEffective, setEntryEffective] = useState('')
  const [entryText, setEntryText] = useState('')

  const [confirmMode, setConfirmMode] = useState<MemoryConfirmMode | null>(null)
  const [busy, setBusy] = useState(false)
  const [statusMsg, setStatusMsg] = useState('')

  const loadAll = async () => {
    try {
      const [bmRes, histRes] = await Promise.allSettled([
        api<BusinessMemorySnapshot>('/live/v2/settings/business-memory'),
        api<{ recipient?: { recipient_id?: string; id?: string; label?: string; name?: string }; meetings?: HistoryGrantItem[] }>(
          '/live/v2/settings/memory/history',
        ),
      ])
      if (bmRes.status === 'fulfilled') setSnap(bmRes.value)
      if (histRes.status === 'fulfilled') {
        setHistoryGrants(histRes.value.meetings ?? [])
        setHistoryRecipient({
          id: histRes.value.recipient?.recipient_id || histRes.value.recipient?.id,
          label: histRes.value.recipient?.label || histRes.value.recipient?.name,
        })
      }
    } catch (err) {
      setStatusMsg(err instanceof Error ? err.message : '读取记忆失败')
    }
  }

  useEffect(() => {
    void loadAll()
  }, [])

  // Derive active learning progress and job records from backend sources[] (plus optional progress/jobs)
  const sourceJobs = (snap?.sources ?? []).filter((s) =>
    ['queued', 'running', 'processing', 'failed', 'partial', 'interrupted'].includes(
      s.status || s.state || '',
    ) || s.partial || Boolean(s.error),
  )
  const activeSourceJob = sourceJobs.find((s) =>
    ['queued', 'running', 'processing'].includes(s.status || s.state || ''),
  )
  const derivedProgress = snap?.progress ?? (activeSourceJob
    ? {
        active: true,
        paused: Boolean(snap?.learning_paused),
        interrupted: false,
        phase: activeSourceJob.status || activeSourceJob.state || '学习中',
        message: `正在学习：${activeSourceJob.title}`,
        meeting_title: activeSourceJob.title,
        current: activeSourceJob.review_completed ?? 0,
        total: (activeSourceJob.review_completed ?? 0) + (activeSourceJob.review_pending ?? 0),
      }
    : null)

  // Poll while learning is active
  useEffect(() => {
    if (!derivedProgress?.active || derivedProgress.paused) return
    const t = window.setInterval(() => {
      void loadAll()
    }, 3000)
    return () => window.clearInterval(t)
  }, [derivedProgress?.active, derivedProgress?.paused])

  const recipientId = snap?.recipient?.recipient_id || snap?.recipient?.id || historyRecipient.id || ''
  const recipientMismatch = Boolean(snap?.enabled && snap?.recipient_match === false)

  const handleToggleMaster = async (next: boolean) => {
    if (!snap || busy) return
    if (next) {
      setConfirmMode({ kind: 'enable' })
      return
    }
    setBusy(true)
    setStatusMsg('')
    try {
      const res = await api<BusinessMemorySnapshot>('/live/v2/settings/business-memory', {
        method: 'PUT',
        body: { recipient_id: recipientId, enabled: false },
      })
      setSnap(res)
      setStatusMsg('已停用业务记忆。')
    } catch (err) {
      setStatusMsg(err instanceof Error ? err.message : '停用失败')
    } finally {
      setBusy(false)
    }
  }

  const handleLearningControl = async (action: 'pause' | 'resume' | 'stop') => {
    if (!snap || busy) return
    setBusy(true)
    try {
      const res = await api<BusinessMemorySnapshot>('/live/v2/settings/business-memory/learning', {
        method: 'POST',
        body: { recipient_id: recipientId, action },
      })
      setSnap(res)
    } catch (err) {
      setStatusMsg(err instanceof Error ? err.message : '控制学习任务失败')
    } finally {
      setBusy(false)
    }
  }

  const handleToggleMeetingExclusion = async (meetingId: string, excluded: boolean) => {
    setBusy(true)
    try {
      const res = await api<BusinessMemorySnapshot>(
        `/live/v2/settings/business-memory/meetings/${encodeURIComponent(meetingId)}`,
        { method: 'PUT', body: { excluded } },
      )
      setSnap(res)
    } catch (err) {
      setStatusMsg(err instanceof Error ? err.message : '更新排除状态失败')
    } finally {
      setBusy(false)
    }
  }

  const handleHistoryGrant = async (meetingId: string, allowed: boolean, excluded = false) => {
    setBusy(true)
    try {
      await api(`/live/v2/settings/memory/history/${encodeURIComponent(meetingId)}`, {
        method: 'PUT',
        body: { allowed, excluded, recipient_id: historyRecipient.id || recipientId },
      })
      await loadAll()
    } catch (err) {
      setStatusMsg(err instanceof Error ? err.message : '更新往期授权失败')
    } finally {
      setBusy(false)
    }
  }

  const handleEntryAction = async (entry: BusinessMemoryEntry, action: 'forget' | 'only_meeting') => {
    setBusy(true)
    try {
      const body: Record<string, unknown> = { action, expected_version: entry.version ?? 1 }
      if (action === 'only_meeting' && entry.source_meeting_id) {
        body.meeting_id = entry.source_meeting_id
      }
      const res = await api<BusinessMemorySnapshot>(
        `/live/v2/settings/business-memory/entries/${encodeURIComponent(entry.id)}/action`,
        { method: 'POST', body },
      )
      setSnap(res)
      setStatusMsg(action === 'forget' ? '已忘掉该条记忆。' : '已设为仅来源会议适用。')
    } catch (err) {
      setStatusMsg(err instanceof Error ? err.message : '操作失败')
    } finally {
      setBusy(false)
    }
  }

  const handleSaveManualEntry = async (e: React.FormEvent) => {
    e.preventDefault()
    if (busy) return
    setBusy(true)
    setStatusMsg('')
    try {
      const aliases = entryAliases
        .split(/[,，]/)
        .map((s) => s.trim())
        .filter(Boolean)
      const body = {
        kind: entryKind,
        subject: entrySubject.trim(),
        key: entryKey.trim(),
        scope: entryScope.trim(),
        aliases,
        effective_on: entryEffective.trim(),
        text: entryText.trim(),
        pinned: true,
        ...(editingEntryId ? { expected_version: editingVersion } : {}),
      }
      const res = editingEntryId
        ? await api<BusinessMemorySnapshot>(
            `/live/v2/settings/business-memory/entries/${encodeURIComponent(editingEntryId)}`,
            { method: 'PATCH', body },
          )
        : await api<BusinessMemorySnapshot>('/live/v2/settings/business-memory/entries', {
            method: 'POST',
            body,
          })
      setSnap(res)
      setEditingEntryId(null)
      setEntrySubject('')
      setEntryKey('')
      setEntryScope('')
      setEntryAliases('')
      setEntryEffective('')
      setEntryText('')
      setStatusMsg('记忆条目已保存。')
    } catch (err) {
      setStatusMsg(err instanceof Error ? err.message : '保存记忆条目失败')
    } finally {
      setBusy(false)
    }
  }

  const handleRecheckJob = async (meetingId: string) => {
    setBusy(true)
    try {
      const res = await api<BusinessMemorySnapshot>('/live/v2/settings/business-memory/recheck', {
        method: 'POST',
        body: { recipient_id: recipientId, meeting_ids: [meetingId] },
      })
      setSnap(res)
      setStatusMsg('已发起重新整理。')
    } catch (err) {
      setStatusMsg(err instanceof Error ? err.message : '重新整理失败')
    } finally {
      setBusy(false)
    }
  }

  const entries = snap?.entries ?? []
  const filteredEntries = entries.filter((ent) => {
    if (dirMeeting && ent.source_meeting_id !== dirMeeting) return false
    if (dirQuery.trim()) {
      const hay = `${ent.subject} ${ent.key} ${ent.text} ${(ent.aliases || []).join(' ')}`.toLowerCase()
      return hay.includes(dirQuery.trim().toLowerCase())
    }
    return true
  })
  const selectedEntry = filteredEntries.find((e) => e.id === selectedEntryId) ?? filteredEntries[0] ?? null

  const meetingsList = snap?.meetings ?? snap?.sources ?? []
  const filteredExclMeetings = meetingsList.filter((m) => {
    if (exclStatus === 'included' && m.excluded) return false
    if (exclStatus === 'excluded' && !m.excluded) return false
    if (exclFilter.trim() && !m.title.toLowerCase().includes(exclFilter.trim().toLowerCase())) return false
    return true
  })

  const filteredHistGrants = historyGrants.filter((h) => {
    if (histStatus === 'allowed' && !h.allowed) return false
    if (histStatus === 'excluded' && !h.excluded) return false
    if (histStatus === 'ask' && (h.allowed || h.excluded)) return false
    if (histFilter.trim() && !h.title.toLowerCase().includes(histFilter.trim().toLowerCase())) return false
    return true
  })

  return (
    <section
      id="memory-view"
      className="rounded-[14px] border border-[var(--line)] bg-[var(--raised)] shadow-[0_1px_2px_rgba(15,23,42,0.035)] dark:shadow-[inset_0_1px_0_rgba(255,255,255,0.04)] p-5 space-y-5"
    >
      {/* Header + Master WebGL2 Switch */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h2 className="text-[15.5px] font-semibold text-[var(--text)]">业务记忆</h2>
          <p className="text-[12.5px] text-[var(--muted)] mt-0.5">
            {snap?.recipient?.label || snap?.recipient?.name
              ? `当前学习接收模型：${snap.recipient.label || snap.recipient.name}`
              : '用于检索、核对与纠错；综合理解历史结论请直接使用 Vera 对话。'}
          </p>
        </div>
        <div className="flex items-center gap-3">
          <span className="text-[12.5px] font-medium text-[var(--body-ink)]">使用记忆</span>
          <Switch
            checked={Boolean(snap?.enabled && !recipientMismatch)}
            disabled={!snap || busy}
            theme={effectiveTheme}
            color={effectiveTheme === 'dark' ? '#0a84ff' : '#0071e3'}
            label=""
            onChange={(v) => void handleToggleMaster(v)}
          />
        </div>
      </div>

      {recipientMismatch && (
        <div
          role="alert"
          className="rounded-xl border border-amber-500/35 bg-amber-500/10 p-3.5 flex flex-wrap items-center justify-between gap-3 text-[12.5px]"
        >
          <div className="space-y-0.5 min-w-0 flex-1">
            <div className="font-semibold text-[var(--text)]">
              当前文字模型尚未授权使用业务记忆
            </div>
            <p className="text-[var(--body-ink)] leading-relaxed">
              文字模型配置已切换，会后自动学习与跨会记忆召回已暂停。确认对当前模型授权后即可恢复学习
              {(snap?.reauth_candidate_ids?.length ?? 0) > 0
                ? `（含 ${snap?.reauth_candidate_ids?.length} 场待补学会议）`
                : ''}
              。
            </p>
          </div>
          <div className="flex items-center gap-2 shrink-0">
            <button
              type="button"
              disabled={busy}
              onClick={() => void handleToggleMaster(false)}
              className="mac-btn-secondary !h-[30px] !px-3 text-[12px]"
            >
              停用记忆
            </button>
            <button
              type="button"
              disabled={busy}
              onClick={() => setConfirmMode({ kind: 'enable' })}
              className="mac-btn-primary !h-[30px] !px-3.5 text-[12px]"
            >
              授权当前模型
            </button>
          </div>
        </div>
      )}

      {statusMsg && (
        <p role="status" className="text-[12.5px] text-[var(--body-ink)]">
          {statusMsg}
        </p>
      )}

      {/* Learning progress bar */}
      {derivedProgress && (derivedProgress.active || derivedProgress.interrupted) && (
        <div className="rounded-xl border border-[var(--line)] bg-[var(--panel)] p-4 space-y-2.5">
          <div className="flex flex-wrap items-center justify-between gap-2 text-[13px]">
            <span className="font-medium text-[var(--text)]">
              {derivedProgress.message ||
                `${derivedProgress.phase || '正在学习'}${derivedProgress.meeting_title ? ` · ${derivedProgress.meeting_title}` : ''}`}
            </span>
            <div className="flex items-center gap-2">
              {derivedProgress.paused ? (
                <button
                  type="button"
                  disabled={busy}
                  onClick={() => void handleLearningControl('resume')}
                  className="mac-btn-primary !h-[30px] !px-3 text-[12px]"
                >
                  <Play className="w-3 h-3" />
                  继续
                </button>
              ) : (
                <button
                  type="button"
                  disabled={busy}
                  onClick={() => void handleLearningControl('pause')}
                  className="mac-btn-secondary !h-[30px] !px-3 text-[12px]"
                >
                  <Pause className="w-3 h-3" />
                  暂停
                </button>
              )}
              <button
                type="button"
                disabled={busy}
                onClick={() => void handleLearningControl('stop')}
                className="mac-btn-danger !h-[30px] !px-3 text-[12px]"
              >
                <Square className="w-3 h-3" />
                立即停止
              </button>
            </div>
          </div>
          {typeof derivedProgress.total === 'number' && derivedProgress.total > 0 && (
            <div className="h-1.5 rounded-full bg-[var(--line)] overflow-hidden">
              <div
                className="h-full rounded-full bg-[var(--accent)] transition-[width]"
                style={{
                  width: `${Math.min(100, Math.round(((derivedProgress.current ?? 0) / derivedProgress.total) * 100))}%`,
                }}
              />
            </div>
          )}
        </div>
      )}

      {view === 'home' ? (
        <div className="space-y-4">
          {/* Index overview */}
          <div className="rounded-xl border border-[var(--line)] bg-[var(--panel)]/60 p-4 space-y-2.5">
            <div className="flex items-center justify-between gap-2">
              <h3 className="text-[14px] font-semibold text-[var(--text)]">记忆索引</h3>
              {snap?.updated_at && (
                <span className="text-[11.5px] text-[var(--muted)] mono-num">
                  更新于 {formatTime(snap.updated_at)}
                </span>
              )}
            </div>
            {entries.length === 0 ? (
              <p className="text-[13px] text-[var(--muted)]">
                暂无已整理的业务记忆。开启记忆后，会议中的术语、口径和查证依据会自动汇总到这里。
              </p>
            ) : (
              <div className="space-y-1.5">
                {entries.slice(0, 5).map((ent) => (
                  <div
                    key={ent.id}
                    className="rounded-lg bg-[var(--surface)] border border-[var(--line)] px-3 py-2 flex items-start justify-between gap-3 text-[12.5px]"
                  >
                    <div className="min-w-0">
                      <span className="font-medium text-[var(--text)]">
                        {ent.subject} · {ent.key}
                      </span>
                      <p className="text-[var(--body-ink)] mt-0.5 line-clamp-2">{ent.text}</p>
                    </div>
                    <button
                      type="button"
                      onClick={() => void handleEntryAction(ent, 'forget')}
                      className="text-[var(--muted)] hover:text-[var(--danger)] shrink-0"
                      title="忘掉"
                    >
                      <Trash2 className="w-3.5 h-3.5" />
                    </button>
                  </div>
                ))}
              </div>
            )}
            <button
              type="button"
              onClick={() => setView('library')}
              className="w-full rounded-xl border border-[var(--border)] bg-[var(--surface)] px-4 py-2 text-[13px] font-medium text-[var(--accent-ink)] hover:bg-[var(--hover)] transition"
            >
              查看全部记忆（{entries.length} 条） →
            </button>
          </div>

          {onOpenCustomHotwords && (
            <div
              id="memory-hotwords-bridge"
              className="rounded-xl border border-[var(--line)] bg-[var(--panel)]/45 px-4 py-3 flex flex-wrap items-center justify-between gap-3"
            >
              <div className="min-w-0 flex-1">
                <div className="flex items-center gap-2 flex-wrap">
                  <span className="text-[13px] font-medium text-[var(--text)]">
                    本机常驻专名热词
                  </span>
                  <span className="inline-flex items-center rounded-full border border-[var(--line)] bg-[var(--surface)] px-2 py-0.5 text-[11.5px] font-medium text-[var(--muted)] mono-num">
                    {customHotwordCount > 0 ? `已配置 ${customHotwordCount} 个` : '未配置'}
                  </span>
                </div>
                <p className="text-[12px] text-[var(--muted)] mt-0.5">
                  独立于上方业务记忆开关，仅存本机私有配置，始终优先用于语音识别热词与纪要专名纠偏。
                </p>
              </div>
              <button
                id="open-custom-hotwords-from-memory"
                type="button"
                onClick={onOpenCustomHotwords}
                className="inline-flex items-center gap-1 rounded-lg border border-[var(--border)] bg-[var(--surface)] px-3 py-1.5 text-[12.5px] font-medium text-[var(--accent-ink)] hover:bg-[var(--hover)] transition shrink-0 cursor-pointer"
              >
                <span>去语音转写管理</span>
                <ChevronRight className="w-3.5 h-3.5" />
              </button>
            </div>
          )}

          {/* Learning records (from explicit jobs or sources[]) */}
          {((snap?.jobs?.length ?? 0) > 0 || sourceJobs.length > 0) && (
            <details className="rounded-xl border border-[var(--line)] bg-[var(--panel)]/45 p-3.5 text-[12.5px]">
              <summary className="cursor-pointer font-medium text-[var(--text)] select-none">
                学习记录 ({(snap?.jobs?.length ?? 0) || sourceJobs.length})
              </summary>
              <div className="mt-2.5 space-y-2">
                {(snap?.jobs && snap.jobs.length > 0
                  ? snap.jobs
                  : sourceJobs.map((s) => ({
                      id: s.meeting_id,
                      meeting_id: s.meeting_id,
                      meeting_title: s.title,
                      status: s.status || s.state,
                      state: s.state,
                      error: s.error || undefined,
                      retryable: Boolean(s.error || s.partial),
                      partial: s.partial,
                    }))
                ).map((job) => (
                  <div
                    key={job.id}
                    className="rounded-xl border border-[var(--line)] bg-[var(--surface)] px-3 py-2 flex items-center justify-between gap-2"
                  >
                    <div className="min-w-0">
                      <div className="font-medium text-[var(--text)] truncate">
                        {job.meeting_title || job.meeting_id || '学习任务'}
                      </div>
                      <div className="text-[11.5px] text-[var(--muted)]">
                        {job.status || job.state}
                        {job.error ? ` · ${job.error}` : ''}
                      </div>
                    </div>
                    {(job.retryable || job.partial) && job.meeting_id && (
                      <button
                        type="button"
                        disabled={busy}
                        onClick={() => void handleRecheckJob(job.meeting_id!)}
                        className="text-[12px] text-[var(--accent-ink)] hover:underline shrink-0"
                      >
                        重试学习
                      </button>
                    )}
                  </div>
                ))}
              </div>
            </details>
          )}

          {/* Memory Settings Fold */}
          <details className="rounded-xl border border-[var(--line)] bg-[var(--panel)]/45 p-4 space-y-3 text-[13px]">
            <summary className="cursor-pointer font-medium text-[var(--text)] select-none">
              记忆设置与授权管理
            </summary>

            <div className="pt-2 flex flex-wrap gap-2">
              <button
                type="button"
                disabled={!snap?.enabled}
                onClick={() => setConfirmMode({ kind: 'backfill' })}
                className="mac-btn-secondary !h-[32px] !px-3.5 text-[12.5px]"
              >
                选择往期会议加入学习
              </button>
              <button
                type="button"
                onClick={() => void loadAll()}
                className="mac-btn-ghost !h-[32px] !px-3 text-[12.5px]"
              >
                <RefreshCw className="w-3.5 h-3.5" />
                刷新
              </button>
            </div>

            {/* Excluded meetings */}
            <details className="rounded-xl border border-[var(--line)] bg-[var(--surface)] p-3">
              <summary className="cursor-pointer font-medium text-[var(--body-ink)] text-[12.5px]">
                排除学习的会议 ({meetingsList.filter((m) => m.excluded).length})
              </summary>
              <div className="mt-2.5 space-y-2">
                <div className="flex gap-2">
                  <select
                    value={exclStatus}
                    onChange={(e) => setExclStatus(e.target.value as typeof exclStatus)}
                    className="vera-select"
                  >
                    <option value="all">全部会议</option>
                    <option value="included">参与学习</option>
                    <option value="excluded">已排除</option>
                  </select>
                  <input
                    type="search"
                    value={exclFilter}
                    onChange={(e) => setExclFilter(e.target.value)}
                    placeholder="筛选会议名称…"
                    className="vera-field !py-1.5 flex-1 text-[12.5px]"
                  />
                </div>
                <div className="max-h-48 overflow-y-auto vera-scroll space-y-1">
                  {filteredExclMeetings.map((m) => (
                    <div
                      key={m.meeting_id}
                      className="flex items-center justify-between gap-2 px-2.5 py-1.5 rounded-lg hover:bg-[var(--panel)] text-[12.5px]"
                    >
                      <span className="truncate text-[var(--text)]">{m.title}</span>
                      <button
                        type="button"
                        disabled={busy}
                        onClick={() => void handleToggleMeetingExclusion(m.meeting_id, !m.excluded)}
                        className="text-[12px] text-[var(--accent-ink)] hover:underline shrink-0"
                      >
                        {m.excluded ? '恢复参与' : '排除学习'}
                      </button>
                    </div>
                  ))}
                </div>
              </div>
            </details>

            {/* History Ask Grants */}
            <details className="rounded-xl border border-[var(--line)] bg-[var(--surface)] p-3">
              <summary className="cursor-pointer font-medium text-[var(--body-ink)] text-[12.5px]">
                往期问答授权范围 ({historyGrants.length})
              </summary>
              <div className="mt-2.5 space-y-2">
                <div className="flex gap-2">
                  <select
                    value={histStatus}
                    onChange={(e) => setHistStatus(e.target.value as typeof histStatus)}
                    className="vera-select"
                  >
                    <option value="all">全部会议</option>
                    <option value="allowed">已允许</option>
                    <option value="excluded">已排除</option>
                    <option value="ask">逐次确认</option>
                  </select>
                  <input
                    type="search"
                    value={histFilter}
                    onChange={(e) => setHistFilter(e.target.value)}
                    placeholder="筛选会议…"
                    className="vera-field !py-1.5 flex-1 text-[12.5px]"
                  />
                </div>
                <div className="max-h-48 overflow-y-auto vera-scroll space-y-1">
                  {filteredHistGrants.map((h) => (
                    <div
                      key={h.meeting_id}
                      className="flex items-center justify-between gap-2 px-2.5 py-1.5 rounded-lg hover:bg-[var(--panel)] text-[12.5px]"
                    >
                      <span className="truncate text-[var(--text)]">{h.title}</span>
                      <button
                        type="button"
                        disabled={busy}
                        onClick={() => void handleHistoryGrant(h.meeting_id, !h.allowed, Boolean(h.allowed))}
                        className="text-[12px] text-[var(--accent-ink)] hover:underline shrink-0"
                      >
                        {h.allowed ? '撤回授权' : '允许往期问答'}
                      </button>
                    </div>
                  ))}
                </div>
              </div>
            </details>

            {/* Manual Entry Form */}
            <details className="rounded-xl border border-[var(--line)] bg-[var(--surface)] p-3">
              <summary className="cursor-pointer font-medium text-[var(--body-ink)] text-[12.5px]">
                {editingEntryId ? '编辑记忆条目' : '手动添加记忆'}
              </summary>
              <form onSubmit={handleSaveManualEntry} className="mt-3 space-y-2.5">
                <div className="grid grid-cols-1 md:grid-cols-3 gap-2.5">
                  <select
                    value={entryKind}
                    onChange={(e) => setEntryKind(e.target.value as typeof entryKind)}
                    className="vera-select"
                  >
                    <option value="term">术语</option>
                    <option value="rule">业务口径</option>
                    <option value="verification">查证依据</option>
                  </select>
                  <input
                    required
                    minLength={2}
                    maxLength={80}
                    value={entrySubject}
                    onChange={(e) => setEntrySubject(e.target.value)}
                    placeholder="项目或对象"
                    className="vera-field !py-1.5 text-[12.5px]"
                  />
                  <input
                    required
                    minLength={2}
                    maxLength={80}
                    value={entryKey}
                    onChange={(e) => setEntryKey(e.target.value)}
                    placeholder="记忆名称"
                    className="vera-field !py-1.5 text-[12.5px]"
                  />
                  <input
                    maxLength={120}
                    value={entryScope}
                    onChange={(e) => setEntryScope(e.target.value)}
                    placeholder="适用范围（可选）"
                    className="vera-field !py-1.5 text-[12.5px]"
                  />
                  <input
                    maxLength={240}
                    value={entryAliases}
                    onChange={(e) => setEntryAliases(e.target.value)}
                    placeholder="别名，逗号分隔"
                    className="vera-field !py-1.5 text-[12.5px]"
                  />
                  <input
                    type="date"
                    value={entryEffective}
                    onChange={(e) => setEntryEffective(e.target.value)}
                    className="vera-field !py-1.5 text-[12.5px]"
                  />
                </div>
                <textarea
                  required
                  minLength={4}
                  maxLength={240}
                  rows={2}
                  value={entryText}
                  onChange={(e) => setEntryText(e.target.value)}
                  placeholder="记忆内容（4-240 字）"
                  className="mac-textarea text-[12.5px]"
                />
                <div className="flex items-center gap-2">
                  <button
                    type="submit"
                    disabled={busy}
                    className="mac-btn-primary !h-[32px] !px-3.5 text-[12px]"
                  >
                    {editingEntryId ? '保存修改' : '添加记忆'}
                  </button>
                  {editingEntryId && (
                    <button
                      type="button"
                      onClick={() => setEditingEntryId(null)}
                      className="text-[12px] text-[var(--muted)]"
                    >
                      取消
                    </button>
                  )}
                </div>
              </form>
            </details>
          </details>
        </div>
      ) : (
        /* Library Sub-View */
        <div className="space-y-4">
          <div className="flex items-center justify-between gap-2">
            <button
              type="button"
              onClick={() => setView('home')}
              className="inline-flex items-center gap-1 text-[13px] font-medium text-[var(--accent-ink)] hover:underline"
            >
              <ArrowLeft className="w-3.5 h-3.5" />
              返回记忆首页
            </button>
            <span className="text-[12px] text-[var(--muted)]">
              匹配 {filteredEntries.length} / {entries.length} 条
            </span>
          </div>

          <div className="flex flex-wrap gap-2">
            <input
              type="search"
              value={dirQuery}
              onChange={(e) => setDirQuery(e.target.value)}
              placeholder="搜索术语、口径或关键词…"
              className="vera-field flex-1 min-w-[200px]"
            />
            <select
              value={dirMeeting}
              onChange={(e) => setDirMeeting(e.target.value)}
              className="vera-select"
            >
              <option value="">全部来源会议</option>
              {(snap?.sources ?? []).map((src) => (
                <option key={src.meeting_id} value={src.meeting_id}>
                  {src.title}
                </option>
              ))}
            </select>
          </div>

          <div className="grid grid-cols-1 md:grid-cols-[260px_minmax(0,1fr)] gap-3 min-h-[300px]">
            <div className="rounded-xl border border-[var(--line)] bg-[var(--panel)]/45 p-2 space-y-1 max-h-[380px] overflow-y-auto vera-scroll">
              {filteredEntries.map((ent) => (
                <button
                  key={ent.id}
                  type="button"
                  onClick={() => setSelectedEntryId(ent.id)}
                  className={`w-full text-left rounded-lg px-2.5 py-2 text-[12.5px] transition ${
                    selectedEntry?.id === ent.id
                      ? 'bg-[var(--accent-soft)] text-[var(--accent-ink)] font-medium'
                      : 'hover:bg-[var(--hover)] text-[var(--body-ink)]'
                  }`}
                >
                  <div className="truncate">{ent.subject} · {ent.key}</div>
                  <div className="text-[11px] text-[var(--muted)] truncate mt-0.5">{ent.text}</div>
                </button>
              ))}
            </div>

            <div className="rounded-xl border border-[var(--line)] bg-[var(--surface)] p-4">
              {selectedEntry ? (
                <div className="space-y-3">
                  <div>
                    <div className="text-[11.5px] text-[var(--muted)]">
                      {selectedEntry.kind} {selectedEntry.scope ? `· ${selectedEntry.scope}` : ''}
                    </div>
                    <h3 className="text-[15px] font-semibold text-[var(--text)] mt-0.5">
                      {selectedEntry.subject} · {selectedEntry.key}
                    </h3>
                  </div>
                  <p className="text-[13.5px] text-[var(--body-ink)] leading-relaxed">
                    {selectedEntry.text}
                  </p>
                  {selectedEntry.source_meeting_id && (
                    <div className="flex flex-wrap gap-3 text-[12px] pt-2 border-t border-[var(--line)]">
                      <span className="text-[var(--muted)]">
                        来源：{selectedEntry.source_meeting_title || selectedEntry.source_meeting_id}
                      </span>
                      {selectedEntry.source_segment_id && (
                        <button
                          type="button"
                          onClick={() =>
                            onOpenTranscriptSource(
                              selectedEntry.source_meeting_id!,
                              selectedEntry.source_segment_id!,
                            )
                          }
                          className="text-[var(--accent-ink)] hover:underline"
                        >
                          查看原话
                        </button>
                      )}
                      {selectedEntry.source_anchor && (
                        <button
                          type="button"
                          onClick={() =>
                            onOpenSummaryRevision(
                              selectedEntry.source_meeting_id!,
                              selectedEntry.source_anchor,
                            )
                          }
                          className="text-[var(--accent-ink)] hover:underline"
                        >
                          查看纪要修订
                        </button>
                      )}
                    </div>
                  )}
                  <div className="flex flex-wrap gap-2 pt-2">
                    <button
                      type="button"
                      onClick={() => void handleEntryAction(selectedEntry, 'only_meeting')}
                      className="mac-btn-secondary !h-[30px] !px-3 text-[12px]"
                    >
                      仅来源会议适用
                    </button>
                    <button
                      type="button"
                      onClick={() => void handleEntryAction(selectedEntry, 'forget')}
                      className="mac-btn-danger !h-[30px] !px-3 text-[12px]"
                    >
                      忘掉这条记忆
                    </button>
                  </div>
                </div>
              ) : (
                <p className="text-[13px] text-[var(--muted)]">选择左侧条目查看详情。</p>
              )}
            </div>
          </div>
        </div>
      )}

      <BusinessMemoryConfirmDialog
        open={confirmMode !== null}
        mode={confirmMode}
        snapshot={snap}
        api={api}
        effectiveTheme={effectiveTheme}
        onClose={() => setConfirmMode(null)}
        onUpdated={(nextSnap) => {
          setSnap(nextSnap)
          setConfirmMode(null)
          setStatusMsg('业务记忆授权已更新。')
        }}
      />
    </section>
  )
}
