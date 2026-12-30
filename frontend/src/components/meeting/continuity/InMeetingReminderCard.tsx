import { memo, useCallback, useEffect, useRef, useState } from 'react'
import { EyeOff, RotateCcw } from 'lucide-react'
import { ApiError } from '../../../lib/api'
import type {
  ActiveInMeetingReminder,
  ContinuitySourceRef,
  MemoryCorrectionPayload,
  MemoryCorrectionResponse,
  PendingUndoRecord,
} from '../../../lib/memoryV31Types'
import type { LocalApi } from '../LocalMeetingMaterials'

interface UndoState {
  undoToken: string
  initialSeconds: number
  label: string
  targetId: string
  issueId?: string
  segmentId?: string
  quotes: ContinuitySourceRef[]
}

/**
 * Isolated countdown component so the 1-second tick updates ONLY this small leaf,
 * never rebuilding parent reminder DOM or stealing keyboard focus.
 */
const UndoCountdownBar = memo(function UndoCountdownBar({
  undo,
  busy,
  onUndo,
  onExpired,
}: {
  undo: UndoState
  busy: boolean
  onUndo: () => void
  onExpired: () => void
}) {
  const [secondsLeft, setSecondsLeft] = useState<number>(() =>
    Math.max(1, Math.ceil(undo.initialSeconds)),
  )
  const expiredCalledRef = useRef(false)
  const onExpiredRef = useRef(onExpired)
  onExpiredRef.current = onExpired

  // Strict primitive effect dependencies: parent polling re-renders never reset the 5s timer!
  useEffect(() => {
    expiredCalledRef.current = false
    setSecondsLeft(Math.max(1, Math.ceil(undo.initialSeconds)))
    const timer = window.setInterval(() => {
      setSecondsLeft((prev) => {
        if (prev <= 1) {
          window.clearInterval(timer)
          return 0
        }
        return prev - 1
      })
    }, 1000)
    return () => window.clearInterval(timer)
  }, [undo.undoToken, undo.initialSeconds])

  // Trigger parent expiration callback strictly outside state updaters (zero render-phase setState).
  useEffect(() => {
    if (secondsLeft === 0 && !expiredCalledRef.current) {
      expiredCalledRef.current = true
      onExpiredRef.current()
    }
  }, [secondsLeft])

  const pct = Math.max(0, Math.min(100, (secondsLeft / 5) * 100))

  return (
    <div
      role="status"
      aria-live="polite"
      data-testid="reminder-undo-bar"
      className="rounded-[12px] border border-[var(--border)] bg-[var(--panel)] p-3 space-y-2"
    >
      <div className="flex items-center justify-between gap-2">
        <div className="min-w-0 text-[12.5px] text-[var(--text)] leading-snug">
          <span>{undo.label}</span>
          <span className="ml-1.5 text-[var(--muted)] tabular">
            {secondsLeft} 秒后生效
          </span>
        </div>
        <button
          type="button"
          disabled={busy}
          onClick={onUndo}
          className="mac-btn-primary shrink-0"
        >
          <RotateCcw className="w-3.5 h-3.5" />
          <span>{busy ? '正在撤销…' : '撤销'}</span>
        </button>
      </div>
      <div
        aria-hidden="true"
        className="h-1 rounded-full bg-[var(--line)] overflow-hidden"
      >
        <div
          className="h-full rounded-full bg-[var(--accent)] transition-[width] duration-300"
          style={{ width: `${pct}%` }}
        />
      </div>
    </div>
  )
})

export interface InMeetingReminderCardProps {
  api?: LocalApi
  meetingId?: string
  reminders: ActiveInMeetingReminder[]
  pendingUndo?: PendingUndoRecord | null
  displayShared?: boolean
  onInspectQuotes: (opts: {
    title: string
    subtitle?: string
    quotes: ContinuitySourceRef[]
    triggerEl?: HTMLElement | null
    relinkAction?: {
      label: string
      busy?: boolean
      onRelink: () => void
    } | null
  }) => void
  onRefreshContinuity?: () => void
  onNotify?: (msg: string, sharedMsg?: string) => void
}

export const InMeetingReminderCard = memo(function InMeetingReminderCard({
  api,
  meetingId,
  reminders,
  pendingUndo,
  displayShared = false,
  onInspectQuotes,
  onRefreshContinuity,
  onNotify,
}: InMeetingReminderCardProps) {
  const [busy, setBusy] = useState(false)
  const [dismissedIds, setDismissedIds] = useState<string[]>([])
  const [localUndo, setLocalUndo] = useState<UndoState | null>(null)
  const [expiredInfo, setExpiredInfo] = useState<{
    targetId: string
    issueId?: string
    segmentId?: string
    label: string
    quotes: ContinuitySourceRef[]
  } | null>(null)
  const [feedbackError, setFeedbackError] = useState('')
  const [relinkBusy, setRelinkBusy] = useState(false)
  const localUndoRef = useRef<UndoState | null>(null)
  localUndoRef.current = localUndo
  const dismissedUndoTokensRef = useRef<Set<string>>(new Set())

  // Reset transient state when switching meetings
  useEffect(() => {
    setDismissedIds([])
    setLocalUndo(null)
    setExpiredInfo(null)
    setFeedbackError('')
    setBusy(false)
    setRelinkBusy(false)
    dismissedUndoTokensRef.current.clear()
  }, [meetingId])

  // Sync server-provided pending_undo (strictly filtering locally expired/consumed tokens against poll resurrection)
  const serverUndoToken = pendingUndo?.undo_token ?? ''
  const serverUndoSeconds =
    typeof pendingUndo?.remaining_seconds === 'number'
      ? pendingUndo.remaining_seconds
      : typeof pendingUndo?.seconds_left === 'number'
        ? (pendingUndo.seconds_left as number)
        : 5
  const serverUndoLabel = pendingUndo?.label ?? ''
  const serverUndoTargetId = String(pendingUndo?.target_id || pendingUndo?.issue_id || '')
  const serverUndoIssueId = pendingUndo?.issue_id ?? ''

  useEffect(() => {
    if (!serverUndoToken || dismissedUndoTokensRef.current.has(serverUndoToken)) return
    setLocalUndo((prev) => {
      if (prev && prev.undoToken === serverUndoToken) return prev
      return {
        undoToken: serverUndoToken,
        initialSeconds: Math.max(1, Math.min(5, Math.ceil(serverUndoSeconds))),
        label: serverUndoLabel || '已断开本条发言与历史事项的关联',
        targetId: serverUndoTargetId,
        issueId: serverUndoIssueId || undefined,
        quotes: [],
      }
    })
  }, [serverUndoToken, serverUndoSeconds, serverUndoLabel, serverUndoTargetId, serverUndoIssueId])

  const handleUndoExpired = useCallback(() => {
    const curr = localUndoRef.current
    if (!curr) return
    dismissedUndoTokensRef.current.add(curr.undoToken)
    setLocalUndo(null)
    setExpiredInfo({
      targetId: curr.targetId,
      issueId: curr.issueId,
      segmentId: curr.segmentId,
      label: '已排除本次错误关联。',
      quotes: curr.quotes,
    })
  }, [])

  if (displayShared) {
    return (
      <div
        role="status"
        data-testid="reminder-shared-hidden"
        className="rounded-[12px] border border-[var(--line)] bg-[var(--panel)] px-3.5 py-2.5 flex items-center gap-2 text-[12.5px] text-[var(--muted)]"
      >
        <EyeOff className="w-3.5 h-3.5 shrink-0" />
        <span>共享展示模式已隐藏跨会提醒</span>
      </div>
    )
  }

  // Enforce strict max-1 active reminder on screen at any time
  const activeReminder =
    reminders.find((r) => !dismissedIds.includes(r.reminder_id || r.id)) ?? null

  const postCorrection = async (payload: MemoryCorrectionPayload) => {
    if (!api) return null
    return api<MemoryCorrectionResponse>('/live/v2/business-memory/corrections', {
      method: 'POST',
      body: payload,
    })
  }

  const handleIgnore = async (rem: ActiveInMeetingReminder) => {
    if (!api || !meetingId || busy) return
    const key = rem.reminder_id || rem.id
    setBusy(true)
    setFeedbackError('')
    try {
      await postCorrection({
        action: 'ignore',
        issue_id: rem.issue_id,
        aspect_key: rem.aspect_key,
        scope: rem.scope,
        meeting_id: meetingId,
        reminder_id: key,
        alert_kind: rem.alert_kind,
        expected_version:
          typeof rem.active_version === 'number' ? rem.active_version : undefined,
      })
      setDismissedIds((prev) => [...prev, key])
      onNotify?.('已在本场忽略该差异，历史记录保持不变', '已忽略提示')
      onRefreshContinuity?.()
    } catch (err) {
      setFeedbackError(err instanceof Error ? err.message : '忽略提醒失败，请稍后重试')
    } finally {
      setBusy(false)
    }
  }

  const handleWrongLink = async (rem: ActiveInMeetingReminder) => {
    if (!api || !meetingId || busy) return
    const key = rem.reminder_id || rem.id
    const targetId = rem.issue_id || rem.id
    const segId = rem.trigger_segment_id ?? rem.source_refs?.[0]?.segment_id ?? undefined
    setBusy(true)
    setFeedbackError('')
    try {
      const res = await postCorrection({
        action: 'wrong_link',
        target_id: targetId,
        issue_id: rem.issue_id,
        aspect_key: rem.aspect_key,
        scope: rem.scope,
        meeting_id: meetingId,
        segment_id: segId,
        reminder_id: key,
      })
      setDismissedIds((prev) => [...prev, key])
      setExpiredInfo(null)
      if (res?.undo_token) {
        setLocalUndo({
          undoToken: res.undo_token,
          initialSeconds: 5,
          label: '已断开本条发言与历史事项的关联',
          targetId,
          issueId: rem.issue_id,
          segmentId: segId,
          quotes: rem.source_refs ?? [],
        })
      }
      onRefreshContinuity?.()
    } catch (err) {
      setFeedbackError(err instanceof Error ? err.message : '标记误关联失败，请稍后重试')
    } finally {
      setBusy(false)
    }
  }

  const handleUndo = async () => {
    if (!api || !localUndo || busy) return
    const tok = localUndo.undoToken
    setBusy(true)
    setFeedbackError('')
    try {
      await postCorrection({
        action: 'undo_correction',
        undo_token: tok,
      })
      dismissedUndoTokensRef.current.add(tok)
      setLocalUndo(null)
      setDismissedIds([])
      onNotify?.('已撤销“记错了”，恢复本次关联', '已撤销')
      onRefreshContinuity?.()
    } catch (err) {
      dismissedUndoTokensRef.current.add(tok)
      setLocalUndo(null)
      if (err instanceof ApiError && err.status === 409) {
        setFeedbackError(err.message || '记录已变化，暂时无法恢复')
      } else {
        setFeedbackError(err instanceof Error ? err.message : '记录已变化，暂时无法恢复')
      }
    } finally {
      setBusy(false)
    }
  }

  const handleRelink = async (info: NonNullable<typeof expiredInfo>) => {
    if (!api || !meetingId || relinkBusy) return
    setRelinkBusy(true)
    setFeedbackError('')
    try {
      await postCorrection({
        action: 'relink',
        target_id: info.targetId,
        issue_id: info.issueId,
        meeting_id: meetingId,
        segment_id: info.segmentId,
      })
      setExpiredInfo(null)
      setDismissedIds([])
      onNotify?.('已在来源详情中重新指定关联关系', '已更新关联')
      onRefreshContinuity?.()
    } catch (err) {
      setFeedbackError(err instanceof Error ? err.message : '重新指定关联失败')
    } finally {
      setRelinkBusy(false)
    }
  }

  if (!activeReminder && !localUndo && !expiredInfo && !feedbackError) {
    return null
  }

  const remTitle =
    activeReminder?.headline || activeReminder?.title || '内容与上次定案不同'
  const remBody = activeReminder?.body || activeReminder?.summary || ''
  const remRefs = activeReminder?.source_refs ?? []
  const remMeta = remRefs[0]
    ? [remRefs[0].meeting_date, remRefs[0].meeting_title, activeReminder?.scope]
        .filter(Boolean)
        .join(' · ')
    : activeReminder?.scope || ''

  return (
    <div className="space-y-2 mb-2">
      {feedbackError && (
        <div
          role="alert"
          data-testid="reminder-feedback-error"
          className="rounded-[12px] border border-[var(--warning-line)] bg-[var(--warning-bg)] px-3 py-2 text-[12.5px] text-[var(--warning)]"
        >
          {feedbackError}
        </div>
      )}

      {localUndo && (
        <UndoCountdownBar
          undo={localUndo}
          busy={busy}
          onUndo={() => void handleUndo()}
          onExpired={handleUndoExpired}
        />
      )}

      {!localUndo && expiredInfo && (
        <div
          role="status"
          data-testid="reminder-excluded-bar"
          className="rounded-[12px] border border-[var(--line)] bg-[var(--panel)] p-3 flex flex-wrap items-center justify-between gap-2 text-[12.5px]"
        >
          <span className="text-[var(--body-ink)]">{expiredInfo.label}</span>
          <button
            type="button"
            disabled={relinkBusy}
            onClick={(e) =>
              onInspectQuotes({
                title: '来源详情 · 重新指定关联关系',
                subtitle: '超出 5 秒撤销窗口后可在此恢复关联',
                quotes: expiredInfo.quotes,
                triggerEl: e.currentTarget,
                relinkAction: {
                  label: '恢复该事项关联',
                  busy: relinkBusy,
                  onRelink: () => void handleRelink(expiredInfo),
                },
              })
            }
            className="mac-btn-secondary shrink-0"
          >
            在来源详情中重新指定关系
          </button>
        </div>
      )}

      {activeReminder && !localUndo && (
        <article
          aria-label="跨会差异提醒"
          data-testid="in-meeting-reminder-card"
          className="rounded-[12px] border border-[var(--warning-line)] bg-[var(--warning-bg)] p-3.5 space-y-2.5"
        >
          <div className="flex items-center justify-between gap-2">
            <div className="flex items-center gap-2 min-w-0 text-[13.5px] font-semibold text-[var(--text)]">
              <span
                aria-hidden="true"
                className="w-2 h-2 rounded-full bg-[var(--warning)] shrink-0"
              />
              <span className="truncate">{remTitle}</span>
            </div>
            <span className="inline-flex items-center rounded-full border border-[var(--warning-line)] bg-[var(--surface)] px-2 py-0.5 text-[11px] font-medium text-[var(--warning)] shrink-0">
              仅本人可见
            </span>
          </div>

          {remBody && (
            <p className="text-[13px] text-[var(--body-ink)] leading-relaxed">{remBody}</p>
          )}

          {remMeta && (
            <p className="text-[12px] text-[var(--muted)]">依据：{remMeta}</p>
          )}

          <div className="flex flex-wrap items-center gap-2 pt-0.5">
            <button
              type="button"
              disabled={busy}
              onClick={(e) =>
                onInspectQuotes({
                  title: remTitle,
                  subtitle: remMeta || '跨会差异提醒依据',
                  quotes: remRefs,
                  triggerEl: e.currentTarget,
                })
              }
              className="mac-btn-secondary"
            >
              看原话
            </button>
            <button
              type="button"
              disabled={busy}
              onClick={() => void handleIgnore(activeReminder)}
              className="mac-btn-ghost"
            >
              忽略
            </button>
            <button
              type="button"
              disabled={busy}
              onClick={() => void handleWrongLink(activeReminder)}
              className="mac-btn-ghost text-[var(--danger)] hover:!text-[var(--danger)]"
            >
              记错了
            </button>
          </div>
        </article>
      )}
    </div>
  )
})
