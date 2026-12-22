import { useEffect, useRef, useState } from 'react'
import {
  AudioLines,
  Check,
  Download,
  Info,
  Loader2,
  Lock,
  Undo2,
  Users,
} from 'lucide-react'
import { saveMarkdownFileWithReceipt } from '../../lib/nativeBridge'
import type { SpeakerLabelPayload } from './SpeakerSegmentControl'
import type {
  SpeakerLocalMeetingView,
  SpeakerLocalNamedExportResponse,
} from '../../lib/types'

export type SpeakerFilterValue = 'all' | 'overlap' | `group:${string}`

export interface SpeakerLocalBarProps {
  meetingId: string
  view: SpeakerLocalMeetingView | null
  loading: boolean
  modelsInstalled: boolean
  isListening: boolean
  isImporting: boolean
  selectedFilter: SpeakerFilterValue
  onFilterChange: (filter: SpeakerFilterValue) => void
  onToggleMeetingEnabled: (next: boolean) => Promise<void>
  onAnalyze: () => Promise<void>
  onUndo: () => Promise<void>
  onApplyLabel?: (payload: SpeakerLabelPayload) => Promise<void>
  onOpenSpeakerSettings: () => void
  onNamedExport: () => Promise<SpeakerLocalNamedExportResponse>
  onNotify?: (message: string) => void
}

export function SpeakerLocalBar({
  meetingId,
  view,
  loading,
  modelsInstalled,
  isListening,
  isImporting,
  selectedFilter,
  onFilterChange,
  onToggleMeetingEnabled,
  onAnalyze,
  onUndo,
  onApplyLabel,
  onOpenSpeakerSettings,
  onNamedExport,
  onNotify,
}: SpeakerLocalBarProps) {
  const [busyAction, setBusyAction] = useState<'toggle' | 'analyze' | 'undo' | 'export' | 'confirm' | null>(null)
  const [inlineError, setInlineError] = useState('')
  const activeMeetingIdRef = useRef(meetingId)
  activeMeetingIdRef.current = meetingId

  useEffect(() => {
    setInlineError('')
  }, [meetingId])

  if (!view || !view.feature_enabled) return null

  const analysisState = view.analysis?.state ?? 'idle'
  const isAnalyzing = analysisState === 'queued' || analysisState === 'running'
  const hasOverlap = Object.values(view.segments).some((s) => s.state === 'overlap')
  const hasConfirmed =
    view.groups.some((g) => g.confirmed || (g.confirmed_count ?? 0) > 0) ||
    Object.values(view.segments).some((s) => s.state === 'confirmed')

  const run = async (
    kind: 'toggle' | 'analyze' | 'undo' | 'export' | 'confirm',
    fn: () => Promise<void>,
  ) => {
    if (busyAction) return
    setBusyAction(kind)
    setInlineError('')
    try {
      await fn()
    } catch (err) {
      setInlineError(err instanceof Error ? err.message : '操作失败，请重试')
    } finally {
      setBusyAction(null)
    }
  }

  return (
    <div
      id="speaker-local-bar"
      className="px-5 py-2 border-b border-[var(--line)] bg-[var(--panel)]/55 space-y-2 shrink-0"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2 min-w-0">
          <span className="inline-flex items-center gap-1.5 text-[12px] font-medium text-[var(--text)]">
            <Users className="w-3.5 h-3.5 text-[var(--accent-ink)]" strokeWidth={1.7} />
            <span>本机发言人</span>
          </span>

          {!modelsInstalled ? (
            <div className="flex items-center gap-2 text-[12px] text-[var(--muted)]">
              <span>尚未安装本机声纹模型（约 60 MB）</span>
              <button
                type="button"
                onClick={onOpenSpeakerSettings}
                className="mac-btn-secondary !h-[26px] !px-2.5 text-[11.5px]"
              >
                去设置下载
              </button>
            </div>
          ) : (
            <>
              <button
                id="speaker-local-toggle-btn"
                type="button"
                disabled={loading || busyAction !== null}
                onClick={() =>
                  void run('toggle', () => onToggleMeetingEnabled(!view.enabled))
                }
                className={`inline-flex items-center rounded-full border px-2.5 h-[26px] text-[11.5px] font-medium transition cursor-pointer ${
                  view.enabled
                    ? 'border-[var(--accent)]/40 bg-[var(--accent-soft)] text-[var(--accent-ink)]'
                    : 'border-[var(--line)] bg-[var(--raised)] text-[var(--muted)] hover:text-[var(--text)]'
                }`}
              >
                {view.enabled ? '本场已开启' : '本场未开启 · 点此开启'}
              </button>

              {view.can_analyze && !isListening && !isImporting && (
                <button
                  id="speaker-local-analyze-btn"
                  type="button"
                  disabled={loading || isAnalyzing || busyAction !== null}
                  onClick={() => void run('analyze', onAnalyze)}
                  className="mac-btn-primary !h-[26px] !px-2.5 text-[11.5px]"
                >
                  {isAnalyzing ? (
                    <>
                      <Loader2 className="w-3 h-3 animate-spin" />
                      <span>本机分析中…</span>
                    </>
                  ) : (
                    <>
                      <AudioLines className="w-3 h-3" strokeWidth={1.7} />
                      <span>{view.groups.length > 0 ? '重新分析发言人' : '本机分析发言人'}</span>
                    </>
                  )}
                </button>
              )}

              {view.enabled && isListening && (
                <span className="text-[11.5px] text-[var(--muted)]">
                  实时收听中 · 逐句本机分人
                </span>
              )}
            </>
          )}
        </div>

        <div className="flex items-center gap-1.5 shrink-0">
          {view.can_undo && (
            <button
              id="speaker-local-undo-btn"
              type="button"
              disabled={busyAction !== null}
              onClick={() => void run('undo', onUndo)}
              className="mac-btn-secondary !h-[26px] !px-2 text-[11.5px]"
              title="撤销上一次发言人标注操作"
            >
              <Undo2 className="w-3 h-3" strokeWidth={1.7} />
              <span>撤销</span>
            </button>
          )}

          {view.enabled && (view.groups.length > 0 || hasConfirmed) && (
            <button
              id="speaker-local-export-btn"
              type="button"
              disabled={busyAction !== null}
              onClick={() =>
                void run('export', async () => {
                  const targetMid = meetingId
                  const res = await onNamedExport()
                  const receipt = await saveMarkdownFileWithReceipt(
                    targetMid,
                    res.filename,
                    res.content,
                  )
                  if (activeMeetingIdRef.current !== targetMid) return
                  if (receipt.status === 'saved' || receipt.status === 'browser_download') {
                    onNotify?.(`已导出「${res.filename}」（仅含已确认称呼）`)
                  } else if (receipt.status === 'failed') {
                    setInlineError(receipt.error || '实名阅读稿保存失败，请重试')
                  }
                })
              }
              className="mac-btn-secondary !h-[26px] !px-2.5 text-[11.5px]"
            >
              <Download className="w-3 h-3" strokeWidth={1.7} />
              <span>导出实名阅读稿</span>
            </button>
          )}

          <span
            className="inline-flex items-center gap-1 text-[11px] text-[var(--muted)] pl-1"
            title="发言人标注与声纹匹配仅保存在本机，不会自动写入纪要或发送云端"
          >
            <Lock className="w-3 h-3" strokeWidth={1.7} />
            <span>仅本机</span>
          </span>
        </div>
      </div>

      {view.suggestions_stale && (
        <p className="inline-flex items-center gap-1.5 text-[11.5px] text-[var(--muted)] dark:text-slate-300/85">
          <Info className="w-3.5 h-3.5 shrink-0" strokeWidth={1.7} />
          <span>声纹库已更新，重新分析可刷新建议</span>
        </p>
      )}
      {analysisState === 'failed' && view.analysis?.error && (
        <p role="alert" className="text-[12px] text-[var(--danger)]">
          发言人分析未能完成：{view.analysis.error}
        </p>
      )}
      {inlineError && (
        <p role="alert" className="text-[12px] text-[var(--danger)]">
          {inlineError}
        </p>
      )}

      {/* Speaker Filter Chips */}
      {view.enabled && view.groups.length > 0 && (
        <div className="flex items-center gap-1.5 flex-wrap" role="group" aria-label="按发言人筛选">
          <button
            type="button"
            onClick={() => onFilterChange('all')}
            className={`rounded-full px-2.5 py-0.5 text-[11.5px] font-medium border transition cursor-pointer ${
              selectedFilter === 'all'
                ? 'border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent-ink)]'
                : 'border-[var(--line)] bg-[var(--raised)] text-[var(--body-ink)] hover:bg-[var(--nav-hover)]'
            }`}
          >
            全部
          </button>
          {view.groups.map((g) => {
            const key: SpeakerFilterValue = `group:${g.group_id}`
            const active = selectedFilter === key
            const tentativeCount = g.tentative_count ?? 0
            const legacyCount = g.legacy_review_count ?? 0
            const label = g.confirmed
              ? g.label_display
              : tentativeCount > 0
                ? `${g.label_display} · 待核对 ${tentativeCount}`
                : g.legacy_review_name
                  ? `${g.label_display} · 历史待复核：${g.legacy_review_name}`
                  : g.suggested_name
                    ? `${g.label_display} · 建议：${g.suggested_name}`
                    : g.label_display
            return (
              <span key={g.group_id} className="inline-flex items-center gap-1">
                <button
                  type="button"
                  onClick={() => onFilterChange(active ? 'all' : key)}
                  className={`rounded-full pl-2.5 pr-1.5 py-0.5 text-[11.5px] font-medium border transition cursor-pointer inline-flex items-center gap-1.5 ${
                    active
                      ? 'border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent-ink)]'
                      : g.confirmed
                        ? 'border-[var(--success-line)] bg-[var(--success-bg)]/60 text-[var(--success)] hover:bg-[var(--success-bg)]'
                        : g.suggested_name || tentativeCount > 0 || g.legacy_review_name
                          ? 'border-[var(--warning-line)] bg-[var(--warning-bg)]/60 text-[var(--warning)] hover:bg-[var(--warning-bg)]'
                          : 'border-[var(--line)] bg-[var(--raised)] text-[var(--body-ink)] hover:bg-[var(--nav-hover)]'
                  }`}
                >
                  <span>{label}</span>
                  <span className="mono-num tabular-nums rounded-full bg-black/[0.06] dark:bg-white/[0.12] px-1.5 py-[1px] text-[10.5px] leading-tight">
                    {g.segment_count}
                  </span>
                </button>
                {onApplyLabel && tentativeCount > 0 && g.group_state_token && (
                  <button
                    type="button"
                    disabled={busyAction !== null}
                    onClick={() =>
                      void run('confirm', () =>
                        onApplyLabel({
                          action: 'name_group',
                          group_id: g.group_id,
                          display_name: g.label_display,
                          ...(g.profile_id ? { profile_id: g.profile_id } : {}),
                          expected_group_token: g.group_state_token,
                        }),
                      )
                    }
                    className="inline-flex items-center gap-0.5 rounded-full border border-[var(--success-line)] bg-[var(--success-bg)] px-2 py-0.5 text-[11px] font-medium text-[var(--success)] hover:brightness-95 disabled:opacity-50 transition cursor-pointer"
                    title={`确认将本组当前全部 ${g.segment_count} 句纳入「${g.label_display}」`}
                  >
                    <Check className="w-3 h-3" strokeWidth={2} />
                    <span>确认新增 {tentativeCount} 句</span>
                  </button>
                )}
                {onApplyLabel && g.legacy_review_name && legacyCount > 0 && g.group_state_token && (
                  <button
                    type="button"
                    disabled={busyAction !== null}
                    onClick={() =>
                      void run('confirm', () =>
                        onApplyLabel({
                          action: 'confirm_legacy_group',
                          group_id: g.group_id,
                          expected_group_token: g.group_state_token,
                        }),
                      )
                    }
                    className="inline-flex items-center gap-0.5 rounded-full border border-[var(--success-line)] bg-[var(--success-bg)] px-2 py-0.5 text-[11px] font-medium text-[var(--success)] hover:brightness-95 disabled:opacity-50 transition cursor-pointer"
                    title={`确认历史标注「${g.legacy_review_name}」`}
                  >
                    <Check className="w-3 h-3" strokeWidth={2} />
                    <span>确认复核</span>
                  </button>
                )}
              </span>
            )
          })}
          {hasOverlap && (
            <button
              type="button"
              onClick={() => onFilterChange(selectedFilter === 'overlap' ? 'all' : 'overlap')}
              className={`rounded-full px-2.5 py-0.5 text-[11.5px] font-medium border transition cursor-pointer ${
                selectedFilter === 'overlap'
                  ? 'border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent-ink)]'
                  : 'border-[var(--line)] bg-[var(--raised)] text-[var(--muted)] hover:text-[var(--text)]'
              }`}
            >
              多人同时发言
            </button>
          )}
        </div>
      )}
    </div>
  )
}
