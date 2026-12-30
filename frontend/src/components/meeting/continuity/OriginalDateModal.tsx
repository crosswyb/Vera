import { useEffect, useRef, useState } from 'react'
import { Calendar, X } from 'lucide-react'
import type { LocalApi } from '../LocalMeetingMaterials'

export interface OriginalDateModalProps {
  open: boolean
  api: LocalApi
  meetingId: string
  meetingTitle: string
  initialOccurredAt?: string | null
  returnFocusTo?: HTMLElement | null
  onUpdated: () => void
  onClose: () => void
}

function toDateInputValue(raw?: string | null): string {
  if (!raw) return ''
  const trimmed = String(raw).trim()
  const m = trimmed.match(/^(\d{4}-\d{2}-\d{2})/)
  return m ? m[1] : ''
}

export function OriginalDateModal({
  open,
  api,
  meetingId,
  meetingTitle,
  initialOccurredAt,
  returnFocusTo,
  onUpdated,
  onClose,
}: OriginalDateModalProps) {
  const [dateVal, setDateVal] = useState<string>(() => toDateInputValue(initialOccurredAt))
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const inputRef = useRef<HTMLInputElement | null>(null)
  const wasOpenRef = useRef(false)

  useEffect(() => {
    if (open) {
      wasOpenRef.current = true
      setDateVal(toDateInputValue(initialOccurredAt))
      setError('')
      inputRef.current?.focus()
    } else if (wasOpenRef.current) {
      wasOpenRef.current = false
      if (returnFocusTo && document.contains(returnFocusTo)) {
        returnFocusTo.focus()
      }
    }
  }, [open, initialOccurredAt, returnFocusTo])

  useEffect(() => {
    if (!open) return
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !busy) {
        e.preventDefault()
        onClose()
      }
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [open, busy, onClose])

  if (!open) return null

  const handleSave = async () => {
    if (busy) return
    setBusy(true)
    setError('')
    try {
      const trimmed = dateVal.trim()
      const body = trimmed
        ? {
            occurred_at: trimmed,
            time_source: 'user_confirmed',
            time_trusted: true,
            time_precision: 'day',
          }
        : {
            occurred_at: null,
            time_source: 'unknown',
            time_trusted: false,
            time_precision: 'unknown',
          }
      await api(`/live/v2/meetings/${encodeURIComponent(meetingId)}/original-date`, {
        method: 'POST',
        body,
      })
      onUpdated()
      onClose()
    } catch (err) {
      setError(err instanceof Error ? err.message : '更新原始会议日期失败')
    } finally {
      setBusy(false)
    }
  }

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-label="修正会议日期"
      data-testid="original-date-modal"
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/35 backdrop-blur-xs p-4"
      onMouseDown={(e) => {
        if (e.target === e.currentTarget && !busy) onClose()
      }}
    >
      <div className="w-full max-w-[430px] rounded-[16px] border border-[var(--border)] bg-[var(--raised)] shadow-[0_24px_64px_rgba(15,23,42,0.28)] overflow-hidden">
        <div className="px-5 py-3.5 border-b border-[var(--line)] flex items-center justify-between gap-2">
          <h2 className="text-[15px] font-semibold text-[var(--text)] inline-flex items-center gap-2">
            <Calendar className="w-4 h-4 text-[var(--muted)]" />
            <span>修正原始会议日期</span>
          </h2>
          <button
            type="button"
            aria-label="关闭日期修正弹窗"
            disabled={busy}
            onClick={onClose}
            className="mac-btn-ghost !h-8 !w-8 !px-0"
          >
            <X className="w-4 h-4" />
          </button>
        </div>

        <div className="p-5 space-y-3.5 text-[13px] text-[var(--body-ink)]">
          <p className="leading-relaxed">
            「{meetingTitle}」目前未核实原始开会日期，相关记录仅留在历史查阅中，不覆盖其他已确认的现行定案。留空将继续保持日期未核实。
          </p>

          <div className="space-y-1.5">
            <label htmlFor="meeting-original-date-input" className="block text-[12px] font-medium text-[var(--muted)]">
              原始会议日期（选填）
            </label>
            <input
              ref={inputRef}
              id="meeting-original-date-input"
              type="date"
              value={dateVal}
              disabled={busy}
              onChange={(e) => setDateVal(e.target.value)}
              className="mac-field"
            />
          </div>

          <div className="rounded-[10px] border border-[var(--line)] bg-[var(--panel)] px-3 py-2 text-[12px] text-[var(--muted)] leading-relaxed">
            {dateVal
              ? `确认后将按 ${dateVal} 重新核算跨会时间顺序；同日仅有日期精度时不强行推断先后。`
              : '未填写日期时绝不自动填入今天，保持「日期未核实 · 仅历史可核实」。'}
          </div>

          {error && (
            <p role="alert" className="text-[12.5px] text-[var(--danger)]">
              {error}
            </p>
          )}
        </div>

        <div className="px-5 py-3.5 border-t border-[var(--line)] flex items-center justify-end gap-2">
          <button
            type="button"
            disabled={busy}
            onClick={onClose}
            className="mac-btn-secondary"
          >
            取消
          </button>
          <button
            type="button"
            disabled={busy}
            onClick={() => void handleSave()}
            className="mac-btn-primary"
          >
            {busy ? '正在保存…' : '保存并重算'}
          </button>
        </div>
      </div>
    </div>
  )
}
