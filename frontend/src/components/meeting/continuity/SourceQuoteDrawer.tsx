import { useEffect, useRef } from 'react'
import { FileText, Quote, X } from 'lucide-react'
import type { ContinuitySourceRef } from '../../../lib/memoryV31Types'

export interface SourceQuoteDrawerProps {
  open: boolean
  title: string
  subtitle?: string
  quotes: ContinuitySourceRef[]
  isRecordingLive?: boolean
  recordingLabel?: string
  displayShared?: boolean
  returnFocusTo?: HTMLElement | null
  relinkAction?: {
    label: string
    busy?: boolean
    onRelink: () => void
  } | null
  onLocateSegment?: (meetingId: string, segmentId: string) => void
  onClose: () => void
}

function formatProvenance(ref: ContinuitySourceRef): string {
  const parts: string[] = []
  if (ref.meeting_title) parts.push(ref.meeting_title)
  else if (ref.doc_title) parts.push(ref.doc_title)
  if (ref.meeting_date) parts.push(ref.meeting_date)
  else if (typeof ref.occurred_at === 'string' && ref.occurred_at.trim()) {
    parts.push(ref.occurred_at.trim().slice(0, 10))
  }
  if (ref.page !== undefined && ref.page !== null && String(ref.page).trim()) {
    parts.push(`第 ${String(ref.page)} 页`)
  }
  if (ref.time_trusted === false) {
    parts.push('原会议日期未核实')
  }
  return parts.join(' · ') || '已保存原话出处'
}

export function SourceQuoteDrawer({
  open,
  title,
  subtitle,
  quotes,
  isRecordingLive = false,
  recordingLabel,
  displayShared = false,
  returnFocusTo,
  relinkAction,
  onLocateSegment,
  onClose,
}: SourceQuoteDrawerProps) {
  const closeBtnRef = useRef<HTMLButtonElement | null>(null)
  const wasOpenRef = useRef(false)

  useEffect(() => {
    if (open && displayShared) {
      onClose()
    }
  }, [open, displayShared, onClose])

  useEffect(() => {
    if (open) {
      wasOpenRef.current = true
      closeBtnRef.current?.focus()
    } else if (wasOpenRef.current) {
      wasOpenRef.current = false
      if (returnFocusTo && document.contains(returnFocusTo)) {
        returnFocusTo.focus()
      }
    }
  }, [open, returnFocusTo])

  useEffect(() => {
    if (!open) return
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.preventDefault()
        onClose()
      }
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [open, onClose])

  if (!open || displayShared) return null

  return (
    <aside
      role="dialog"
      aria-modal="false"
      aria-label={title || '原话依据'}
      data-testid="source-quote-drawer"
      className="fixed right-3 top-[66px] bottom-3 z-40 w-[396px] max-w-[calc(100vw-24px)] rounded-[16px] border border-[var(--border)] bg-[var(--raised)] shadow-[0_20px_54px_rgba(15,23,42,0.22)] flex flex-col overflow-hidden"
    >
      <div className="px-4 py-3 border-b border-[var(--line)] flex items-start justify-between gap-2 shrink-0">
        <div className="min-w-0">
          <h3 className="text-[14.5px] font-semibold text-[var(--text)] leading-snug truncate">
            {title || '当时原话'}
          </h3>
          {subtitle && (
            <p className="text-[12px] text-[var(--muted)] mt-0.5 truncate">{subtitle}</p>
          )}
        </div>
        <button
          ref={closeBtnRef}
          type="button"
          aria-label="关闭原话抽屉"
          onClick={onClose}
          className="mac-btn-ghost !h-8 !w-8 !px-0 shrink-0"
        >
          <X className="w-4 h-4" />
        </button>
      </div>

      {isRecordingLive && (
        <div
          role="status"
          className="mx-4 mt-3 rounded-[10px] border border-[var(--success-line)] bg-[var(--success-bg)] px-3 py-2 flex items-center gap-2 text-[12px] text-[var(--success)] shrink-0"
        >
          <span className="w-2 h-2 rounded-full bg-[var(--success)] live-dot shrink-0" />
          <span className="truncate">
            {recordingLabel ? `正在后台收音：${recordingLabel} · 查看原话不中断录音` : '正在持续收音 · 查看原话不中断录音'}
          </span>
        </div>
      )}

      <div className="flex-1 min-h-0 overflow-y-auto vera-scroll p-4 space-y-3">
        {quotes.length === 0 ? (
          <div className="rounded-[12px] border border-[var(--warning-line)] bg-[var(--warning-bg)] p-3.5 text-[13px] text-[var(--warning)]">
            该条记录的原话来源已删除或无权读取，正文已撤下。
          </div>
        ) : (
          quotes.map((ref, idx) => {
            const isDoc = Boolean(ref.doc_title && !ref.meeting_id)
            const deleted = ref.source_deleted === true
            return (
              <div
                key={`${ref.meeting_id ?? 'doc'}-${ref.segment_id ?? idx}-${idx}`}
                className="rounded-[12px] border border-[var(--line)] bg-[var(--panel)] p-3.5 space-y-2"
              >
                <div className="flex items-center justify-between gap-2 text-[12px] text-[var(--muted)]">
                  <span className="inline-flex items-center gap-1.5 min-w-0 truncate font-medium text-[var(--body-ink)]">
                    {isDoc ? (
                      <FileText className="w-3.5 h-3.5 shrink-0 text-[var(--muted)]" />
                    ) : (
                      <Quote className="w-3.5 h-3.5 shrink-0 text-[var(--muted)]" />
                    )}
                    <span className="truncate">{formatProvenance(ref)}</span>
                  </span>
                  {deleted && (
                    <span className="inline-flex items-center rounded-full border border-[var(--warning-line)] bg-[var(--warning-bg)] px-2 py-0.5 text-[11px] font-medium text-[var(--warning)] shrink-0">
                      依据失效 · 当前无法确认
                    </span>
                  )}
                </div>

                {deleted ? (
                  <p className="text-[13px] text-[var(--muted)] leading-relaxed">
                    原话来源已删除，正文已撤下。
                  </p>
                ) : (
                  <blockquote className="text-[13.5px] text-[var(--text)] leading-relaxed [overflow-wrap:anywhere]">
                    “{ref.quote || '（无摘录正文）'}”
                  </blockquote>
                )}

                {!deleted && ref.meeting_id && ref.segment_id && onLocateSegment && (
                  <div className="pt-1">
                    <button
                      type="button"
                      onClick={() => onLocateSegment(ref.meeting_id!, ref.segment_id!)}
                      className="mac-btn-secondary"
                    >
                      打开来源会议位置
                    </button>
                  </div>
                )}
              </div>
            )
          })
        )}

        {relinkAction && (
          <div className="rounded-[12px] border border-[var(--line)] bg-[var(--surface)] p-3.5 space-y-2.5">
            <p className="text-[12.5px] text-[var(--body-ink)] leading-relaxed">
              此前已排除该条发言与历史事项的关联。如需恢复核对，可在此重新指定关联关系。
            </p>
            <button
              type="button"
              disabled={relinkAction.busy}
              onClick={relinkAction.onRelink}
              className="mac-btn-primary"
            >
              {relinkAction.busy ? '正在保存…' : relinkAction.label}
            </button>
          </div>
        )}
      </div>
    </aside>
  )
}
