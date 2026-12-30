import { memo, useEffect, useRef, useState } from 'react'
import { EyeOff, Lock } from 'lucide-react'
import type {
  ContinuitySourceRef,
  MeetingContinuityPayload,
  PrivateContinuityDeltaItem,
} from '../../../lib/memoryV31Types'
import type { LocalApi } from '../LocalMeetingMaterials'

export interface PrivateContinuityDeltaProps {
  api: LocalApi
  meetingId: string
  isEnded: boolean
  isOwner: boolean
  displayShared?: boolean
  refreshKey?: string | number
  onExitDisplayShared?: () => void
  onInspectQuotes?: (opts: {
    title: string
    subtitle?: string
    quotes: ContinuitySourceRef[]
    triggerEl?: HTMLElement | null
  }) => void
}

function resolveDeltaBadge(item: PrivateContinuityDeltaItem): {
  label: string
  tone: 'warning' | 'accent' | 'neutral'
} {
  // R4-M2: Source invalidation badge strictly overrides efficacy badges!
  if (item.source_invalidated || item.status === 'source_invalidated') {
    return { label: '依据失效 · 当前无法确认', tone: 'warning' }
  }
  if (item.is_backfill || item.status === 'backfill') {
    return { label: '补录', tone: 'neutral' }
  }
  if (item.status === 'progress_pending') {
    return { label: item.badge || '待确认', tone: 'warning' }
  }
  if (item.status === 'changed') {
    return { label: item.badge || '本场变更', tone: 'accent' }
  }
  return { label: item.badge || '未正式变更', tone: 'neutral' }
}

const BADGE_CLASSES: Record<'warning' | 'accent' | 'neutral', string> = {
  warning: 'border-[var(--warning-line)] bg-[var(--warning-bg)] text-[var(--warning)]',
  accent: 'border-[var(--accent-ring)] bg-[var(--accent-soft)] text-[var(--accent-ink)]',
  neutral: 'border-[var(--line)] bg-[var(--panel)] text-[var(--muted)]',
}

export const PrivateContinuityDelta = memo(function PrivateContinuityDelta({
  api,
  meetingId,
  isEnded,
  isOwner,
  displayShared = false,
  refreshKey = 0,
  onExitDisplayShared,
  onInspectQuotes,
}: PrivateContinuityDeltaProps) {
  const [deltas, setDeltas] = useState<PrivateContinuityDeltaItem[]>([])
  const [loadError, setLoadError] = useState('')
  const seqRef = useRef(0)

  useEffect(() => {
    if (!isEnded || !isOwner || displayShared || !meetingId) {
      setDeltas([])
      setLoadError('')
      return
    }
    const id = ++seqRef.current
    const ctrl = new AbortController()
    const path = `/live/v2/meetings/${encodeURIComponent(meetingId)}/continuity?display_shared=0`
    api<MeetingContinuityPayload>(path, { fresh: true, signal: ctrl.signal })
      .then((data) => {
        if (ctrl.signal.aborted || id !== seqRef.current) return
        if (!data || data.display_shared || data.consent_mode !== 'enabled') {
          setDeltas([])
          setLoadError('')
          return
        }
        setDeltas(Array.isArray(data.private_delta) ? data.private_delta : [])
        setLoadError('')
      })
      .catch((err) => {
        if (ctrl.signal.aborted || id !== seqRef.current) return
        setDeltas([])
        setLoadError(err instanceof Error ? err.message : '读取跨会变化失败')
      })
    return () => {
      ctrl.abort()
    }
  }, [api, meetingId, isEnded, isOwner, displayShared, refreshKey])

  if (!isEnded || !isOwner) return null

  if (displayShared) {
    return (
      <div
        role="status"
        data-testid="minutes-private-delta-shared-hidden"
        className="mt-6 rounded-[12px] border border-[var(--line)] bg-[var(--panel)] px-4 py-3 flex items-center justify-between gap-3 text-[12.5px] text-[var(--muted)]"
      >
        <span className="inline-flex items-center gap-2 min-w-0">
          <EyeOff className="w-4 h-4 shrink-0" />
          <span>共享展示中 · 仅本人可见的「与上次相比」已隐藏</span>
        </span>
        {onExitDisplayShared && (
          <button
            type="button"
            onClick={onExitDisplayShared}
            className="mac-btn-ghost text-[var(--accent-ink)] shrink-0"
          >
            切回私人视图
          </button>
        )}
      </div>
    )
  }

  if (loadError) {
    return (
      <div
        role="status"
        className="mt-6 rounded-[12px] border border-[var(--warning-line)] bg-[var(--warning-bg)] px-4 py-2.5 text-[12.5px] text-[var(--warning)]"
      >
        暂无法读取「与上次相比」：{loadError}（本场正式纪要不受影响）
      </div>
    )
  }

  if (deltas.length === 0) return null

  return (
    <section
      aria-label="与上次相比（仅本人可见）"
      data-testid="minutes-private-continuity-delta"
      className="mt-6 rounded-[14px] border border-[var(--line)] bg-[var(--raised)] overflow-hidden"
    >
      <div className="px-4 py-3 border-b border-[var(--line)] flex flex-wrap items-center justify-between gap-2">
        <div className="space-y-0.5 min-w-0">
          <div className="flex items-center gap-2 flex-wrap">
            <Lock className="w-3.5 h-3.5 text-[var(--muted)] shrink-0" />
            <h3 className="text-[14px] font-semibold text-[var(--text)]">与上次相比</h3>
            <span className="inline-flex items-center rounded-full border border-[var(--line)] bg-[var(--panel)] px-2 py-0.5 text-[11px] font-medium text-[var(--muted)]">
              仅本人可见
            </span>
          </div>
          <p className="text-[12px] text-[var(--muted)]">
            不写入本场正文，不随复制、打印、导出、飞书或共享笔记发出。
          </p>
        </div>
      </div>

      <div className="divide-y divide-[var(--line)]">
        {deltas.map((item, idx) => {
          const badge = resolveDeltaBadge(item)
          const prevQuotes = item.previous_quotes ?? []
          const currQuotes = item.current_quotes ?? []
          return (
            <div key={`${item.issue_id}-${idx}`} className="p-4 space-y-2.5">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex items-center gap-2 flex-wrap min-w-0">
                  <span className="text-[13.5px] font-semibold text-[var(--text)]">
                    {item.subject || '相关事项'}
                  </span>
                  <span
                    className={`inline-flex items-center rounded-full border px-2 py-0.5 text-[11px] font-medium ${BADGE_CLASSES[badge.tone]}`}
                  >
                    {badge.label}
                  </span>
                </div>
                {onInspectQuotes && (prevQuotes.length > 0 || currQuotes.length > 0) && (
                  <div className="flex items-center gap-2 shrink-0">
                    {prevQuotes.length > 0 && (
                      <button
                        type="button"
                        onClick={(e) =>
                          onInspectQuotes({
                            title: `${item.subject || '事项'} · 上次原话`,
                            subtitle: '仅本人可见历史对比依据',
                            quotes: prevQuotes,
                            triggerEl: e.currentTarget,
                          })
                        }
                        className="mac-btn-secondary"
                      >
                        上次原话
                      </button>
                    )}
                    {currQuotes.length > 0 && (
                      <button
                        type="button"
                        onClick={(e) =>
                          onInspectQuotes({
                            title: `${item.subject || '事项'} · 本场原话`,
                            subtitle: '本场会议依据',
                            quotes: currQuotes,
                            triggerEl: e.currentTarget,
                          })
                        }
                        className="mac-btn-secondary"
                      >
                        本场原话
                      </button>
                    )}
                  </div>
                )}
              </div>

              <div className="grid grid-cols-1 md:grid-cols-3 gap-2.5">
                <div className="rounded-[10px] border border-[var(--line)] bg-[var(--panel)] p-2.5 space-y-1">
                  <div className="text-[11.5px] font-medium text-[var(--muted)]">上次</div>
                  <div className="text-[12.5px] text-[var(--body-ink)] leading-relaxed">
                    {item.previous || '此前暂无已确认定案'}
                  </div>
                </div>
                <div className="rounded-[10px] border border-[var(--line)] bg-[var(--panel)] p-2.5 space-y-1">
                  <div className="text-[11.5px] font-medium text-[var(--muted)]">本次</div>
                  <div className="text-[12.5px] text-[var(--text)] leading-relaxed">
                    {item.current || '本场未形成正式变更'}
                  </div>
                </div>
                <div className="rounded-[10px] border border-[var(--line)] bg-[var(--panel)] p-2.5 space-y-1">
                  <div className="text-[11.5px] font-medium text-[var(--muted)]">尚未确认</div>
                  <div className="text-[12.5px] text-[var(--body-ink)] leading-relaxed">
                    {item.unconfirmed || '无'}
                  </div>
                </div>
              </div>
            </div>
          )
        })}
      </div>
    </section>
  )
})
