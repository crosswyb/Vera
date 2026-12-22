import { useEffect, useMemo, useRef, useState } from 'react'
import {
  AudioLines,
  Check,
  ChevronDown,
  ChevronUp,
  Download,
  Fingerprint,
  Info,
  Loader2,
  Lock,
  PenLine,
  Undo2,
  Users,
  X,
} from 'lucide-react'
import { saveMarkdownFileWithReceipt } from '../../lib/nativeBridge'
import type {
  SpeakerEnrollPayload,
  SpeakerEnrollResult,
  SpeakerLabelPayload,
} from './SpeakerSegmentControl'
import type {
  SpeakerLocalMeetingView,
  SpeakerLocalNamedExportResponse,
  SpeakerLocalProfile,
  TranscriptSegment,
} from '../../lib/types'

export type SpeakerFilterValue = 'all' | 'overlap' | `group:${string}`

const DEFAULT_VISIBLE_GROUPS = 8

function formatSegmentPreviewTime(seg: TranscriptSegment): string {
  if (typeof seg.occurred_at === 'string') {
    const match = seg.occurred_at.match(/(\d{2}:\d{2}:\d{2})/)
    if (match) return match[1]
  } else if (typeof seg.occurred_at === 'number' && Number.isFinite(seg.occurred_at)) {
    const ms = seg.occurred_at > 1e11 ? seg.occurred_at : seg.occurred_at * 1000
    const d = new Date(ms)
    if (!Number.isNaN(d.getTime())) {
      const hh = String(d.getHours()).padStart(2, '0')
      const mm = String(d.getMinutes()).padStart(2, '0')
      const ss = String(d.getSeconds()).padStart(2, '0')
      return `${hh}:${mm}:${ss}`
    }
  }
  const startMs = (seg as { audio_start_ms?: unknown }).audio_start_ms
  if (typeof startMs === 'number' && Number.isFinite(startMs) && startMs >= 0) {
    const totalSec = Math.floor(startMs / 1000)
    const mm = String(Math.floor(totalSec / 60)).padStart(2, '0')
    const ss = String(totalSec % 60).padStart(2, '0')
    return `${mm}:${ss}`
  }
  return ''
}

export interface SpeakerLocalBarProps {
  meetingId: string
  view: SpeakerLocalMeetingView | null
  profiles?: SpeakerLocalProfile[]
  segments?: TranscriptSegment[]
  loading: boolean
  modelsInstalled: boolean
  isListening: boolean
  isImporting: boolean
  selectedFilter: SpeakerFilterValue
  filteredVisibleCount?: number
  hasMoreOlder?: boolean
  loadingOlder?: boolean
  onLoadOlder?: () => void
  onFilterChange: (filter: SpeakerFilterValue) => void
  onToggleMeetingEnabled: (next: boolean) => Promise<void>
  onAnalyze: () => Promise<void>
  onUndo: () => Promise<void>
  onApplyLabel?: (payload: SpeakerLabelPayload) => Promise<void>
  onEnrollVoiceprint?: (payload: SpeakerEnrollPayload) => Promise<SpeakerEnrollResult>
  onOpenSpeakerSettings: () => void
  onNamedExport: () => Promise<SpeakerLocalNamedExportResponse>
  onNotify?: (message: string) => void
}

export function SpeakerLocalBar({
  meetingId,
  view,
  profiles = [],
  segments = [],
  loading,
  modelsInstalled,
  isListening,
  isImporting,
  selectedFilter,
  filteredVisibleCount,
  hasMoreOlder = false,
  loadingOlder = false,
  onLoadOlder,
  onFilterChange,
  onToggleMeetingEnabled,
  onAnalyze,
  onUndo,
  onApplyLabel,
  onEnrollVoiceprint,
  onOpenSpeakerSettings,
  onNamedExport,
  onNotify,
}: SpeakerLocalBarProps) {
  const [busyAction, setBusyAction] = useState<
    'toggle' | 'analyze' | 'undo' | 'export' | 'confirm' | 'rename' | 'enroll' | null
  >(null)
  const [inlineError, setInlineError] = useState('')
  const [showAllGroups, setShowAllGroups] = useState(false)
  const [inlinePanel, setInlinePanel] = useState<'rename' | 'enroll' | null>(null)
  const [renameInput, setRenameInput] = useState('')
  const [renameProfileId, setRenameProfileId] = useState('')
  const [enrollMode, setEnrollMode] = useState<'new' | 'existing'>('new')
  const [enrollName, setEnrollName] = useState('')
  const [enrollProfileId, setEnrollProfileId] = useState('')
  const [enrollExpiry, setEnrollExpiry] = useState<30 | 90 | 180 | 365>(180)
  const [enrollConsent, setEnrollConsent] = useState(false)
  const [alsoLabelOnEnroll, setAlsoLabelOnEnroll] = useState(false)
  const [enrolledRetryContext, setEnrolledRetryContext] = useState<{
    displayName: string
    profileId?: string
  } | null>(null)

  const activeMeetingIdRef = useRef(meetingId)
  activeMeetingIdRef.current = meetingId

  useEffect(() => {
    setInlineError('')
    setShowAllGroups(false)
    setInlinePanel(null)
    setEnrolledRetryContext(null)
  }, [meetingId])

  useEffect(() => {
    setInlinePanel(null)
    setInlineError('')
    setEnrolledRetryContext(null)
  }, [selectedFilter])

  const sortedGroups = useMemo(() => {
    if (!view?.groups?.length) return []
    return [...view.groups].sort((a, b) => {
      if (b.segment_count !== a.segment_count) return b.segment_count - a.segment_count
      return a.group_number - b.group_number
    })
  }, [view?.groups])

  const selectedGroupId = selectedFilter.startsWith('group:') ? selectedFilter.slice(6) : null
  const selectedGroup = useMemo(
    () => (selectedGroupId ? sortedGroups.find((g) => g.group_id === selectedGroupId) ?? null : null),
    [selectedGroupId, sortedGroups],
  )

  const activeProfiles = useMemo(
    () => profiles.filter((p) => p.state !== 'forgotten'),
    [profiles],
  )

  // Pick the longest clean enrollable segment in the selected group for direct top-bar voiceprint enrollment.
  const bestEnrollCandidate = useMemo(() => {
    if (!selectedGroupId || !view?.segments) return null
    let bestId: string | null = null
    let bestVoiced = -1
    for (const [sid, info] of Object.entries(view.segments)) {
      if (info.group !== selectedGroupId) continue
      if (!info.can_enroll || info.state === 'overlap') continue
      const v = info.voiced_ms ?? 0
      if (v > bestVoiced) {
        bestVoiced = v
        bestId = sid
      }
    }
    if (!bestId) return null
    const matchedSeg = segments.find((s) => s.segment_id === bestId) ?? null
    return { segmentId: bestId, voicedMs: Math.max(0, bestVoiced), segment: matchedSeg }
  }, [selectedGroupId, view?.segments, segments])
  const bestEnrollSegmentId = bestEnrollCandidate?.segmentId ?? null

  if (!view || !view.feature_enabled) return null

  const analysisState = view.analysis?.state ?? 'idle'
  const isAnalyzing = analysisState === 'queued' || analysisState === 'running'
  const hasOverlap = Object.values(view.segments).some((s) => s.state === 'overlap')
  const hasConfirmed =
    sortedGroups.some((g) => g.confirmed || (g.confirmed_count ?? 0) > 0) ||
    Object.values(view.segments).some((s) => s.state === 'confirmed')

  const hiddenGroupCount = Math.max(0, sortedGroups.length - DEFAULT_VISIBLE_GROUPS)
  const visibleGroups = (() => {
    if (showAllGroups || sortedGroups.length <= DEFAULT_VISIBLE_GROUPS) return sortedGroups
    const head = sortedGroups.slice(0, DEFAULT_VISIBLE_GROUPS)
    if (selectedGroup && !head.some((g) => g.group_id === selectedGroup.group_id)) {
      return [...head, selectedGroup]
    }
    return head
  })()

  const run = async (
    kind: 'toggle' | 'analyze' | 'undo' | 'export' | 'confirm' | 'rename' | 'enroll',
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

  const openRenamePanel = () => {
    if (!selectedGroup) return
    if (inlinePanel === 'rename') {
      setInlinePanel(null)
      return
    }
    const seedName = selectedGroup.confirmed
      ? selectedGroup.label_display
      : selectedGroup.suggested_name || ''
    setRenameInput(seedName)
    setRenameProfileId(selectedGroup.profile_id || selectedGroup.suggested_profile_id || '')
    setInlineError('')
    setInlinePanel('rename')
  }

  const openEnrollPanel = () => {
    if (!selectedGroup) return
    if (inlinePanel === 'enroll') {
      setInlinePanel(null)
      return
    }
    const seedName = selectedGroup.confirmed
      ? selectedGroup.label_display
      : selectedGroup.suggested_name || ''
    const seedPid = selectedGroup.profile_id || selectedGroup.suggested_profile_id || ''
    setEnrollMode(activeProfiles.length > 0 && seedPid ? 'existing' : 'new')
    setEnrollName(seedName)
    setEnrollProfileId(seedPid || activeProfiles[0]?.profile_id || '')
    setEnrollExpiry(180)
    setEnrollConsent(false)
    setAlsoLabelOnEnroll(false)
    setEnrolledRetryContext(null)
    setInlineError('')
    setInlinePanel('enroll')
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
                      <span>{sortedGroups.length > 0 ? '重新分析发言人' : '本机分析发言人'}</span>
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

          {view.enabled && (sortedGroups.length > 0 || hasConfirmed) && (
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
                    const shownName = receipt.filename || res.filename
                    onNotify?.(`已导出「${shownName}」（仅含已确认称呼）`)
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

      {/* Bounded Speaker Filter Chips — capped at DEFAULT_VISIBLE_GROUPS by default & scrollable when expanded */}
      {view.enabled && sortedGroups.length > 0 && (
        <div
          data-testid="speaker-filter-chips"
          className={`flex items-center gap-1.5 flex-wrap ${
            showAllGroups ? 'max-h-[112px] overflow-y-auto vera-scroll pr-1' : ''
          }`}
          role="group"
          aria-label="按发言人筛选"
        >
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
          {visibleGroups.map((g) => {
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
          {hiddenGroupCount > 0 && (
            <button
              type="button"
              id="speaker-local-toggle-more-btn"
              onClick={() => setShowAllGroups((cur) => !cur)}
              className="inline-flex items-center gap-1 rounded-full border border-[var(--line)] bg-[var(--raised)] px-2.5 py-0.5 text-[11.5px] font-medium text-[var(--muted)] hover:text-[var(--text)] hover:bg-[var(--nav-hover)] transition cursor-pointer"
            >
              {showAllGroups ? (
                <>
                  <ChevronUp className="w-3 h-3" strokeWidth={1.8} />
                  <span>收起</span>
                </>
              ) : (
                <>
                  <ChevronDown className="w-3 h-3" strokeWidth={1.8} />
                  <span>更多 +{hiddenGroupCount} 个声音</span>
                </>
              )}
            </button>
          )}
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

      {/* Contextual Action Strip when a speaker group chip is selected */}
      {view.enabled && selectedGroup && (
        <div
          id="speaker-selected-group-strip"
          className="rounded-[10px] border border-[var(--line)] bg-[var(--raised)]/90 px-3 py-2 space-y-2 text-[12px]"
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex flex-wrap items-center gap-2 min-w-0">
              <span className="font-medium text-[var(--text)]">
                已筛选「{selectedGroup.label_display}」
              </span>
              <span className="mono-num tabular-nums text-[11.5px] text-[var(--muted)]">
                共 {selectedGroup.segment_count} 句
              </span>
              {filteredVisibleCount === 0 && hasMoreOlder && onLoadOlder && (
                <button
                  type="button"
                  disabled={loadingOlder}
                  onClick={onLoadOlder}
                  className="text-[11.5px] font-medium text-[var(--accent-ink)] hover:underline cursor-pointer"
                >
                  {loadingOlder ? '正在加载更早发言…' : '当前页无命中 · 加载更早发言'}
                </button>
              )}
            </div>

            <div className="flex flex-wrap items-center gap-1.5">
              {onApplyLabel &&
                !selectedGroup.confirmed &&
                selectedGroup.suggested_name &&
                selectedGroup.suggested_profile_id &&
                selectedGroup.group_state_token && (
                  <>
                    <button
                      type="button"
                      disabled={busyAction !== null}
                      onClick={() =>
                        void run('confirm', () =>
                          onApplyLabel({
                            action: 'confirm_suggestion',
                            group_id: selectedGroup.group_id,
                            profile_id: selectedGroup.suggested_profile_id!,
                            expected_group_token: selectedGroup.group_state_token,
                          }),
                        )
                      }
                      className="inline-flex items-center gap-1 rounded-[7px] border border-[var(--success-line)] bg-[var(--success-bg)] px-2 py-0.5 text-[11.5px] font-medium text-[var(--success)] hover:brightness-95 disabled:opacity-50 transition cursor-pointer"
                    >
                      <Check className="w-3 h-3" strokeWidth={2} />
                      <span>确认是「{selectedGroup.suggested_name}」</span>
                    </button>
                    <button
                      type="button"
                      disabled={busyAction !== null}
                      onClick={() =>
                        void run('confirm', () =>
                          onApplyLabel({
                            action: 'reject_suggestion',
                            group_id: selectedGroup.group_id,
                            expected_group_token: selectedGroup.group_state_token,
                          }),
                        )
                      }
                      className="mac-btn-secondary !h-[24px] !px-2 text-[11.5px]"
                    >
                      <X className="w-3 h-3" strokeWidth={1.8} />
                      <span>不是此人</span>
                    </button>
                  </>
                )}

              {onApplyLabel && selectedGroup.group_state_token && (
                <button
                  type="button"
                  id="speaker-bar-rename-btn"
                  disabled={busyAction !== null}
                  onClick={openRenamePanel}
                  className={`inline-flex items-center gap-1 rounded-[7px] border px-2 py-0.5 text-[11.5px] font-medium transition cursor-pointer ${
                    inlinePanel === 'rename'
                      ? 'border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent-ink)]'
                      : 'border-[var(--line)] bg-[var(--panel)] text-[var(--body-ink)] hover:border-[var(--accent)] hover:text-[var(--accent-ink)]'
                  }`}
                >
                  <PenLine className="w-3 h-3" strokeWidth={1.7} />
                  <span>{selectedGroup.confirmed ? '修改名称' : '命名此声音'}</span>
                </button>
              )}

              {onEnrollVoiceprint && (
                <button
                  type="button"
                  id="speaker-bar-enroll-btn"
                  disabled={busyAction !== null || !modelsInstalled || !bestEnrollSegmentId}
                  onClick={openEnrollPanel}
                  title={
                    !modelsInstalled
                      ? '请先在「设置 → 发言人识别」安装本机声纹模型'
                      : !bestEnrollSegmentId
                        ? '该声音暂无 ≥2.5 秒清晰单人原话可供登记声纹'
                        : '选取该声音最清晰的原话登记本机加密声纹'
                  }
                  className={`inline-flex items-center gap-1 rounded-[7px] border px-2 py-0.5 text-[11.5px] font-medium transition cursor-pointer disabled:opacity-50 disabled:cursor-not-allowed ${
                    inlinePanel === 'enroll'
                      ? 'border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent-ink)]'
                      : 'border-[var(--line)] bg-[var(--panel)] text-[var(--body-ink)] hover:border-[var(--accent)] hover:text-[var(--accent-ink)]'
                  }`}
                >
                  <Fingerprint className="w-3 h-3" strokeWidth={1.7} />
                  <span>记住TA的声纹</span>
                </button>
              )}

              <button
                type="button"
                onClick={() => onFilterChange('all')}
                className="text-[11.5px] text-[var(--muted)] hover:text-[var(--text)] px-1.5 py-0.5 cursor-pointer"
              >
                显示全部
              </button>
            </div>
          </div>

          {/* Inline Group Rename Panel */}
          {inlinePanel === 'rename' && onApplyLabel && selectedGroup.group_state_token && (
            <div className="pt-2 border-t border-[var(--line)] space-y-2">
              <div className="flex flex-wrap items-center gap-1.5">
                <input
                  type="text"
                  value={renameInput}
                  maxLength={40}
                  autoFocus
                  placeholder="输入发言人称呼（如：张工）"
                  onChange={(e) => {
                    setRenameInput(e.target.value)
                    setRenameProfileId('')
                  }}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter' && renameInput.trim()) {
                      e.preventDefault()
                      void run('rename', async () => {
                        await onApplyLabel({
                          action: 'name_group',
                          group_id: selectedGroup.group_id,
                          display_name: renameInput.trim(),
                          ...(renameProfileId ? { profile_id: renameProfileId } : {}),
                          expected_group_token: selectedGroup.group_state_token,
                        })
                        setInlinePanel(null)
                      })
                    }
                  }}
                  className="flex-1 min-w-[160px] h-[28px] rounded-[7px] border border-[var(--line)] bg-[var(--surface)] px-2.5 text-[12px] text-[var(--text)] focus:outline-none focus:border-[var(--accent)]"
                />
                <button
                  type="button"
                  disabled={busyAction !== null || !renameInput.trim()}
                  onClick={() =>
                    void run('rename', async () => {
                      await onApplyLabel({
                        action: 'name_group',
                        group_id: selectedGroup.group_id,
                        display_name: renameInput.trim(),
                        ...(renameProfileId ? { profile_id: renameProfileId } : {}),
                        expected_group_token: selectedGroup.group_state_token,
                      })
                      setInlinePanel(null)
                    })
                  }
                  className="mac-btn-primary !h-[28px] !px-3 text-[11.5px]"
                >
                  保存本组命名
                </button>
                {selectedGroup.confirmed && (
                  <button
                    type="button"
                    disabled={busyAction !== null}
                    onClick={() =>
                      void run('rename', async () => {
                        await onApplyLabel({
                          action: 'clear_group',
                          group_id: selectedGroup.group_id,
                          expected_group_token: selectedGroup.group_state_token,
                        })
                        setInlinePanel(null)
                      })
                    }
                    className="mac-btn-secondary !h-[28px] !px-2.5 text-[11.5px]"
                  >
                    恢复匿名
                  </button>
                )}
              </div>
              {activeProfiles.length > 0 && (
                <div className="flex flex-wrap items-center gap-1">
                  <span className="text-[11px] text-[var(--muted)] mr-1">已保存声纹：</span>
                  {activeProfiles.slice(0, 8).map((p) => (
                    <button
                      key={p.profile_id}
                      type="button"
                      onClick={() => {
                        setRenameInput(p.display_name)
                        setRenameProfileId(p.profile_id)
                      }}
                      className={`rounded-full border px-2 py-0.5 text-[11px] transition cursor-pointer ${
                        renameProfileId === p.profile_id
                          ? 'border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent-ink)]'
                          : 'border-[var(--line)] bg-[var(--panel)] text-[var(--body-ink)] hover:border-[var(--accent)]'
                      }`}
                    >
                      {p.display_name}
                    </button>
                  ))}
                </div>
              )}
            </div>
          )}

          {/* Inline Consent-Gated Voiceprint Enrollment Panel (strict F03 / G1 / G3 invariants) */}
          {inlinePanel === 'enroll' && onEnrollVoiceprint && bestEnrollSegmentId && (
            <div className="pt-2 border-t border-[var(--line)] space-y-2">
              {bestEnrollCandidate && (
                <div
                  data-testid="speaker-bar-enroll-preview"
                  className="rounded-[7px] border border-[var(--line)] bg-[var(--panel)]/70 px-2.5 py-1.5 text-[11.5px] text-[var(--muted)] leading-relaxed"
                >
                  <span className="font-medium text-[var(--body-ink)]">采样原话：</span>
                  {bestEnrollCandidate.segment ? (
                    <>
                      {formatSegmentPreviewTime(bestEnrollCandidate.segment) && (
                        <span className="mono-num tabular-nums mr-1.5">
                          [{formatSegmentPreviewTime(bestEnrollCandidate.segment)}]
                        </span>
                      )}
                      <span className="text-[var(--body-ink)]">
                        {bestEnrollCandidate.segment.text.trim().slice(0, 72)}
                        {bestEnrollCandidate.segment.text.trim().length > 72 ? '…' : ''}
                      </span>
                    </>
                  ) : (
                    <span>
                      已选取本组最长清晰原话（约 {(bestEnrollCandidate.voicedMs / 1000).toFixed(1)} 秒，位于更早发言页）
                    </span>
                  )}
                </div>
              )}
              <div className="flex flex-wrap items-center gap-2">
                <div className="inline-flex rounded-[7px] border border-[var(--line)] bg-[var(--panel)] p-0.5 text-[11.5px]">
                  <button
                    type="button"
                    onClick={() => setEnrollMode('new')}
                    className={`rounded-[5px] px-2 py-0.5 cursor-pointer transition ${
                      enrollMode === 'new'
                        ? 'bg-[var(--raised)] font-medium text-[var(--text)] shadow-xs'
                        : 'text-[var(--muted)]'
                    }`}
                  >
                    新建档案
                  </button>
                  {activeProfiles.length > 0 && (
                    <button
                      type="button"
                      onClick={() => {
                        setEnrollMode('existing')
                        if (!enrollProfileId && activeProfiles[0]) {
                          setEnrollProfileId(activeProfiles[0].profile_id)
                        }
                      }}
                      className={`rounded-[5px] px-2 py-0.5 cursor-pointer transition ${
                        enrollMode === 'existing'
                          ? 'bg-[var(--raised)] font-medium text-[var(--text)] shadow-xs'
                          : 'text-[var(--muted)]'
                      }`}
                    >
                      补充到已有档案
                    </button>
                  )}
                </div>

                {enrollMode === 'new' ? (
                  <input
                    type="text"
                    value={enrollName}
                    maxLength={40}
                    placeholder="声纹档案称呼（如：张工）"
                    onChange={(e) => setEnrollName(e.target.value)}
                    className="flex-1 min-w-[150px] h-[28px] rounded-[7px] border border-[var(--line)] bg-[var(--surface)] px-2.5 text-[12px] text-[var(--text)] focus:outline-none focus:border-[var(--accent)]"
                  />
                ) : (
                  <div className="relative flex-1 min-w-[150px]">
                    <select
                      aria-label="选择已有声纹档案"
                      value={enrollProfileId}
                      onChange={(e) => setEnrollProfileId(e.target.value)}
                      className="w-full h-[28px] rounded-[7px] border border-[var(--line)] bg-[var(--surface)] pl-2.5 pr-7 text-[12px] text-[var(--text)] appearance-none focus:outline-none focus:border-[var(--accent)]"
                    >
                      {activeProfiles.map((p) => (
                        <option key={p.profile_id} value={p.profile_id}>
                          {p.display_name}（已存 {p.active_samples} 条）
                        </option>
                      ))}
                    </select>
                    <ChevronDown
                      className="w-3.5 h-3.5 text-[var(--muted)] pointer-events-none absolute right-2 top-1/2 -translate-y-1/2"
                      strokeWidth={1.8}
                    />
                  </div>
                )}

                <div className="relative">
                  <select
                    aria-label="声纹保管期限"
                    value={enrollExpiry}
                    onChange={(e) => setEnrollExpiry(Number(e.target.value) as 30 | 90 | 180 | 365)}
                    className="h-[28px] rounded-[7px] border border-[var(--line)] bg-[var(--surface)] pl-2.5 pr-7 text-[11.5px] text-[var(--body-ink)] appearance-none focus:outline-none focus:border-[var(--accent)]"
                  >
                    <option value={30}>30 天后过期</option>
                    <option value={90}>90 天后过期</option>
                    <option value={180}>180 天后过期</option>
                    <option value={365}>365 天后过期</option>
                  </select>
                  <ChevronDown
                    className="w-3.5 h-3.5 text-[var(--muted)] pointer-events-none absolute right-2 top-1/2 -translate-y-1/2"
                    strokeWidth={1.8}
                  />
                </div>
              </div>

              <label className="flex items-start gap-2 text-[11.5px] text-[var(--body-ink)] cursor-pointer select-none">
                <input
                  type="checkbox"
                  checked={enrollConsent}
                  onChange={(e) => setEnrollConsent(e.target.checked)}
                  className="mt-0.5 rounded border-[var(--line)] accent-[var(--accent)]"
                />
                <span>我确认已告知发言人并仅在本机加密保存其声纹特征（后续仅作跨场建议展示）。</span>
              </label>

              {onApplyLabel && selectedGroup.group_state_token && (
                <label className="flex items-start gap-2 text-[11.5px] text-[var(--muted)] cursor-pointer select-none">
                  <input
                    type="checkbox"
                    checked={alsoLabelOnEnroll}
                    onChange={(e) => setAlsoLabelOnEnroll(e.target.checked)}
                    className="mt-0.5 rounded border-[var(--line)] accent-[var(--accent)]"
                  />
                  <span>
                    同时将本场该组（{selectedGroup.segment_count} 句）标注为此称呼（默认仅建档不改名）
                  </span>
                </label>
              )}

              <div className="flex items-center justify-end gap-2">
                <button
                  type="button"
                  onClick={() => {
                    setEnrolledRetryContext(null)
                    setInlinePanel(null)
                  }}
                  className="mac-btn-secondary !h-[26px] !px-2.5 text-[11.5px]"
                >
                  {enrolledRetryContext ? '稍后处理' : '取消'}
                </button>
                {enrolledRetryContext && onApplyLabel && selectedGroup.group_state_token ? (
                  <button
                    type="button"
                    disabled={busyAction !== null}
                    onClick={() =>
                      void run('enroll', async () => {
                        await onApplyLabel({
                          action: 'name_group',
                          group_id: selectedGroup.group_id,
                          display_name: enrolledRetryContext.displayName,
                          ...(enrolledRetryContext.profileId
                            ? { profile_id: enrolledRetryContext.profileId }
                            : {}),
                          expected_group_token: selectedGroup.group_state_token,
                        })
                        setEnrolledRetryContext(null)
                        setInlinePanel(null)
                      })
                    }
                    className="mac-btn-primary !h-[26px] !px-3 text-[11.5px]"
                  >
                    重试标注本场
                  </button>
                ) : (
                  <button
                    type="button"
                    disabled={
                      busyAction !== null ||
                      !enrollConsent ||
                      (enrollMode === 'new' ? !enrollName.trim() : !enrollProfileId)
                    }
                    onClick={() =>
                      void run('enroll', async () => {
                        const targetName =
                          enrollMode === 'existing'
                            ? activeProfiles.find((p) => p.profile_id === enrollProfileId)
                                ?.display_name || enrollName.trim()
                            : enrollName.trim()
                        let targetPid = enrollMode === 'existing' ? enrollProfileId : undefined
                        const created = await onEnrollVoiceprint({
                          meeting_id: meetingId,
                          segment_id: bestEnrollSegmentId,
                          ...(enrollMode === 'existing'
                            ? { profile_id: enrollProfileId }
                            : { display_name: enrollName.trim() }),
                          expiry_days: enrollExpiry,
                          consent_confirmed: true,
                        })
                        if (
                          !targetPid &&
                          created &&
                          typeof created.profile_id === 'string' &&
                          created.profile_id
                        ) {
                          targetPid = created.profile_id
                        }
                        if (
                          alsoLabelOnEnroll &&
                          targetName &&
                          onApplyLabel &&
                          selectedGroup.group_state_token
                        ) {
                          try {
                            await onApplyLabel({
                              action: 'name_group',
                              group_id: selectedGroup.group_id,
                              display_name: targetName,
                              ...(targetPid ? { profile_id: targetPid } : {}),
                              expected_group_token: selectedGroup.group_state_token,
                            })
                          } catch (labelErr) {
                            setEnrolledRetryContext({
                              displayName: targetName,
                              profileId: targetPid,
                            })
                            throw labelErr
                          }
                        }
                        setEnrolledRetryContext(null)
                        setInlinePanel(null)
                      })
                    }
                    className="mac-btn-primary !h-[26px] !px-3 text-[11.5px]"
                  >
                    保存本机声纹
                  </button>
                )}
              </div>
            </div>
          )}
        </div>
      )}
    </div>
  )
}
