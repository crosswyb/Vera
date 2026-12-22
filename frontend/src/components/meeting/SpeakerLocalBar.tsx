import { useState } from 'react'
import {
  Download,
  Loader2,
  Lock,
  Sparkles,
  Undo2,
  Users,
} from 'lucide-react'
import { downloadMarkdownFile } from '../../lib/nativeBridge'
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
  onOpenSpeakerSettings: () => void
  onNamedExport: () => Promise<SpeakerLocalNamedExportResponse>
  onNotify?: (message: string) => void
}

export function SpeakerLocalBar({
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
  onOpenSpeakerSettings,
  onNamedExport,
  onNotify,
}: SpeakerLocalBarProps) {
  const [busyAction, setBusyAction] = useState<'toggle' | 'analyze' | 'undo' | 'export' | null>(null)
  const [inlineError, setInlineError] = useState('')

  if (!view || !view.feature_enabled) return null

  const analysisState = view.analysis?.state ?? 'idle'
  const isAnalyzing = analysisState === 'queued' || analysisState === 'running'
  const hasOverlap = Object.values(view.segments).some((s) => s.state === 'overlap')
  const hasConfirmed =
    view.groups.some((g) => g.confirmed) ||
    Object.values(view.segments).some((s) => s.state === 'confirmed')

  const run = async (
    kind: 'toggle' | 'analyze' | 'undo' | 'export',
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
                      <Sparkles className="w-3 h-3" strokeWidth={1.7} />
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
                  const res = await onNamedExport()
                  downloadMarkdownFile(res.filename, res.content)
                  onNotify?.(`已导出「${res.filename}」（仅含已确认称呼）`)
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
            const label = g.confirmed
              ? g.label_display
              : g.suggested_name
                ? `${g.label_display} · 建议:${g.suggested_name}`
                : g.label_display
            return (
              <button
                key={g.group_id}
                type="button"
                onClick={() => onFilterChange(active ? 'all' : key)}
                className={`rounded-full px-2.5 py-0.5 text-[11.5px] font-medium border transition cursor-pointer inline-flex items-center gap-1 ${
                  active
                    ? 'border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent-ink)]'
                    : g.confirmed
                      ? 'border-[var(--success-line)] bg-[var(--success-bg)]/60 text-[var(--success)] hover:bg-[var(--success-bg)]'
                      : g.suggested_name
                        ? 'border-[var(--warning-line)] bg-[var(--warning-bg)]/60 text-[var(--warning)] hover:bg-[var(--warning-bg)]'
                        : 'border-[var(--line)] bg-[var(--raised)] text-[var(--body-ink)] hover:bg-[var(--nav-hover)]'
                }`}
              >
                <span>{label}</span>
                <span className="mono-num tabular-nums opacity-75">{g.segment_count}</span>
              </button>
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
