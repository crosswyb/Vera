import { memo, useState } from 'react'
import type {
  MinutesSyncMemoryCorrectionPayload,
  MinutesSyncMemoryCorrectionResponse,
} from '../../../lib/memoryV31Types'
import type { LocalApi } from '../LocalMeetingMaterials'

export interface MinutesSyncMemoryPreview {
  baselineText: string
  editedText: string
  diff: NonNullable<MinutesSyncMemoryCorrectionResponse['diff']>
}

export interface MinutesSyncMemoryBannerProps {
  api: LocalApi
  meetingId: string
  preview: MinutesSyncMemoryPreview | null
  displayShared?: boolean
  onDismiss: () => void
  onSynced: (res: MinutesSyncMemoryCorrectionResponse) => void
}

export const MinutesSyncMemoryBanner = memo(function MinutesSyncMemoryBanner({
  api,
  meetingId,
  preview,
  displayShared = false,
  onDismiss,
  onSynced,
}: MinutesSyncMemoryBannerProps) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  if (!preview || displayShared) return null

  const { diff } = preview
  const subjectLabel =
    (typeof diff.subject === 'string' && diff.subject) || '相关事项'
  const scopeLabel = typeof diff.scope === 'string' && diff.scope ? `（${diff.scope}）` : ''
  const beforeText =
    (typeof diff.previous_value === 'string' && diff.previous_value) ||
    (typeof diff.before === 'string' && diff.before) ||
    '原有历史定案'
  const afterText =
    (typeof diff.proposed_value === 'string' && diff.proposed_value) ||
    (typeof diff.after === 'string' && diff.after) ||
    ''

  const handleConfirmSync = async () => {
    if (busy) return
    setBusy(true)
    setError('')
    try {
      const payload: MinutesSyncMemoryCorrectionPayload = {
        issue_id: typeof diff.issue_id === 'string' ? diff.issue_id : undefined,
        aspect_key: typeof diff.aspect_key === 'string' ? diff.aspect_key : undefined,
        scope: typeof diff.scope === 'string' ? diff.scope : undefined,
        baseline_text: preview.baselineText,
        edited_text: preview.editedText,
        dry_run: false,
      }
      const res = await api<MinutesSyncMemoryCorrectionResponse>(
        `/live/v2/meetings/${encodeURIComponent(meetingId)}/minutes/sync-memory-correction`,
        { method: 'POST', body: payload },
      )
      onSynced(res)
    } catch (err) {
      setError(err instanceof Error ? err.message : '同步更正记忆失败，本场纪要已保留')
    } finally {
      setBusy(false)
    }
  }

  return (
    <div
      role="region"
      aria-label="同步更正长期记忆确认"
      data-testid="minutes-sync-memory-banner"
      className="mt-3 rounded-[12px] border border-[var(--accent-ring)] bg-[var(--accent-soft)] px-4 py-3 space-y-2.5 text-[12.5px]"
    >
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0 flex-1 space-y-1">
          <div className="font-semibold text-[var(--text)]">
            检测到「{subjectLabel}{scopeLabel}」结论有实质改动
          </div>
          <div className="text-[var(--body-ink)] leading-relaxed">
            原定案：{beforeText}（保留历史不变） → 拟追加新版本：{afterText}
          </div>
        </div>
        <div className="flex items-center gap-2 shrink-0">
          <button
            type="button"
            disabled={busy}
            onClick={onDismiss}
            className="mac-btn-secondary"
          >
            只改本场纪要
          </button>
          <button
            type="button"
            disabled={busy}
            onClick={() => void handleConfirmSync()}
            className="mac-btn-primary"
          >
            {busy ? '正在同步…' : '同时更正这项记忆'}
          </button>
        </div>
      </div>
      {error && (
        <p role="alert" className="text-[12px] text-[var(--danger)]">
          {error}
        </p>
      )}
    </div>
  )
})
