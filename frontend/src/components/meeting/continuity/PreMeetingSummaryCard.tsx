import { memo, useState } from 'react'
import { EyeOff } from 'lucide-react'
import type { ContinuitySourceRef, MeetingContinuityPayload } from '../../../lib/memoryV31Types'

export interface PreMeetingSummaryCardProps {
  continuity: MeetingContinuityPayload | null | undefined
  displayShared?: boolean
  onExitDisplayShared?: () => void
  onInspectQuotes: (opts: {
    title: string
    subtitle?: string
    quotes: ContinuitySourceRef[]
    triggerEl?: HTMLElement | null
  }) => void
}

export const PreMeetingSummaryCard = memo(function PreMeetingSummaryCard({
  continuity,
  displayShared = false,
  onExitDisplayShared,
  onInspectQuotes,
}: PreMeetingSummaryCardProps) {
  const [collapsed, setCollapsed] = useState(false)

  if (displayShared) {
    return (
      <div
        role="status"
        data-testid="pre-meeting-shared-hidden"
        className="mx-4 mt-3 rounded-[12px] border border-[var(--line)] bg-[var(--panel)] px-3.5 py-2 flex items-center justify-between gap-3 text-[12.5px] text-[var(--muted)] shrink-0"
      >
        <span className="inline-flex items-center gap-2 min-w-0">
          <EyeOff className="w-3.5 h-3.5 shrink-0" />
          <span className="truncate">共享展示中 · 私人历史已隐藏</span>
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

  if (!continuity || continuity.display_shared) return null

  if (continuity.consent_mode === 'revoked') {
    return (
      <div
        role="status"
        className="mx-4 mt-3 rounded-[12px] border border-[var(--warning-line)] bg-[var(--warning-bg)] px-3.5 py-2 text-[12.5px] text-[var(--warning)] shrink-0"
      >
        跨会辅助已撤权，本场已停止读取私人历史；本机录音与转写正常进行。
      </div>
    )
  }

  const summary = continuity.pre_meeting_summary
  if (!summary || !Array.isArray(summary.lines) || summary.lines.length === 0) {
    return null
  }

  const headingName =
    (typeof summary.initiative === 'string' && summary.initiative) ||
    continuity.initiative ||
    '当前项目'

  if (summary.status === 'cleaning') {
    return (
      <div
        role="status"
        className="mx-4 mt-3 rounded-[12px] border border-[var(--warning-line)] bg-[var(--warning-bg)] px-3.5 py-2 text-[12.5px] text-[var(--warning)] shrink-0"
      >
        {summary.lines[0]}
      </div>
    )
  }

  if (summary.status === 'source_invalidated') {
    return (
      <div
        role="status"
        data-testid="pre-meeting-source-invalidated"
        className="mx-4 mt-3 rounded-[12px] border border-[var(--warning-line)] bg-[var(--warning-bg)] px-3.5 py-2.5 flex flex-wrap items-center justify-between gap-2 text-[12.5px] shrink-0"
      >
        <span className="text-[var(--body-ink)]">{summary.lines[0]}</span>
        <span className="inline-flex items-center rounded-full border border-[var(--warning-line)] bg-[var(--surface)] px-2 py-0.5 text-[11px] font-medium text-[var(--warning)] shrink-0">
          依据失效 · 当前无法确认
        </span>
      </div>
    )
  }

  const lines = summary.lines.slice(0, 3)
  const refs = summary.source_refs ?? []

  return (
    <section
      aria-label={`${headingName}上次进展`}
      data-testid="pre-meeting-summary-card"
      className="mx-4 mt-3 rounded-[12px] border border-[var(--line)] bg-[var(--panel)] px-4 py-2.5 shrink-0"
    >
      {/* Row 1: Initiative + current settled summary + collapse toggle */}
      <div className="flex items-center justify-between gap-3 min-h-[28px]">
        <div className="min-w-0 text-[13px] text-[var(--text)] truncate">
          <strong className="font-semibold">{headingName} · 上次进展</strong>
          <span className="ml-2 text-[var(--body-ink)]">{lines[0]}</span>
        </div>
        <button
          type="button"
          aria-expanded={!collapsed}
          onClick={() => setCollapsed((v) => !v)}
          className="mac-btn-ghost text-[var(--muted)] shrink-0"
        >
          {collapsed ? '展开' : '收起'}
        </button>
      </div>

      {/* Row 2 & Row 3 (max 3 total rows) */}
      {!collapsed && (
        <>
          {lines.slice(1, 2).map((line, i) => (
            <p
              key={i}
              className="mt-1 text-[12.5px] text-[var(--muted)] leading-snug truncate"
            >
              {line}
            </p>
          ))}
          {refs.length > 0 && (
            <div className="mt-1.5 flex items-center gap-2">
              <button
                type="button"
                onClick={(e) =>
                  onInspectQuotes({
                    title: `${headingName} · 当时原话`,
                    subtitle: '会前摘要依据（查看原话不中断本场录音）',
                    quotes: refs,
                    triggerEl: e.currentTarget,
                  })
                }
                className="mac-btn-ghost !px-2 -ml-2 text-[var(--accent-ink)]"
              >
                看当时原话
              </button>
            </div>
          )}
        </>
      )}
    </section>
  )
})
