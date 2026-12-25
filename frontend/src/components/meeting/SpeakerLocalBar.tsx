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
import { GroupChangeNotice, groupChanged, isGroupNamed, SpeakerExcerpt, speakerError } from './SpeakerEditScope'
import { SpeakerVoiceprintForm, type SpeakerSample } from './SpeakerVoiceprintForm'
import { saveMarkdownFileWithReceipt } from '../../lib/nativeBridge'
import type {
  SpeakerEnrollPayload,
  SpeakerEnrollResult,
  SpeakerLabelPayload,
} from './SpeakerSegmentControl'
import type {
  SpeakerLocalGroup,
  SpeakerLocalMeetingView,
  SpeakerLocalNamedExportResponse,
  SpeakerLocalProfile,
  TranscriptSegment,
} from '../../lib/types'

export type SpeakerFilterValue = 'all' | 'overlap' | `group:${string}`

const DEFAULT_VISIBLE_GROUPS = 8

export interface SpeakerLocalBarProps {
  meetingId: string
  view: SpeakerLocalMeetingView | null
  profiles?: SpeakerLocalProfile[]
  segments?: TranscriptSegment[]
  loading: boolean
  modelsInstalled: boolean
  isListening: boolean
  liveUnavailable?: boolean
  liveFollowMode?: boolean
  isImporting: boolean
  selectedFilter: SpeakerFilterValue
  filteredVisibleCount?: number
  hasMoreOlder?: boolean
  loadingOlder?: boolean
  onLoadOlder?: () => void
  onFilterChange: (filter: SpeakerFilterValue) => void
  onToggleMeetingEnabled: (next: boolean) => Promise<void>
  onAnalyze: (historyConsentToken?: string) => Promise<void>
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
  liveUnavailable = false,
  liveFollowMode = false,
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
    'toggle' | 'analyze' | 'undo' | 'export' | 'confirm' | 'rename' | null
  >(null)
  const [inlineError, setInlineError] = useState('')
  const [showAllGroups, setShowAllGroups] = useState(false)
  const [inlinePanel, setInlinePanel] = useState<'rename' | 'enroll' | null>(null)
  const [renameInput, setRenameInput] = useState('')
  const [renameProfileId, setRenameProfileId] = useState('')
  const [originalGroup, setOriginalGroup] = useState<SpeakerLocalGroup | null>(null)
  const [originalPreview, setOriginalPreview] = useState<TranscriptSegment>()
  const [history, setHistory] = useState<{ token: string; checked: boolean } | null>(null)
  const [exportPromptOpen, setExportPromptOpen] = useState(false)

  const activeMeetingIdRef = useRef(meetingId)
  activeMeetingIdRef.current = meetingId

  useEffect(() => {
    setInlineError('')
    setShowAllGroups(false)
    setInlinePanel(null)
    setOriginalGroup(null)
    setOriginalPreview(undefined)
    setHistory(null)
    setExportPromptOpen(false)
    setBusyAction(null)
  }, [meetingId])

  useEffect(() => {
    setInlinePanel(null)
    setInlineError('')
    setOriginalGroup(null)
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

  // Enrollment needs a visible utterance. Keep the selected ID even if a longer one arrives.
  const samples = useMemo(() => {
    const candidates: SpeakerSample[] = []
    if (!selectedGroupId || !view) return candidates
    for (const segment of segments) {
      const id = segment.segment_id
      if (!id || segment.interim || segment.retracted || segment.transcript_disputed) continue
      const info = view.segments[id]
      if (info?.group !== selectedGroupId || !info.can_enroll || info.state === 'overlap') continue
      candidates.push({ id, token: info.segment_state_token, voicedMs: info.voiced_ms, segment })
    }
    return candidates.sort((a, b) => b.voicedMs - a.voicedMs)
  }, [selectedGroupId, view?.segments, segments])
  const preview = selectedGroup
    ? segments.find(s => s.segment_id && view?.segments[s.segment_id]?.group === selectedGroup.group_id)
    : undefined
  const canAnalyze = view?.feature_enabled && view.enabled && view.can_analyze && modelsInstalled && !isListening && !isImporting
  const historyRequired = canAnalyze && view.history_consent_required
  const historyToken = historyRequired ? view.consent_token : undefined
  const panelActive = view?.enabled && view.feature_enabled && selectedGroup && originalGroup?.group_id === selectedGroup.group_id

  const tentativeGroups = useMemo(
    () => sortedGroups.filter((g) => (g.tentative_count ?? 0) > 0),
    [sortedGroups],
  )
  const totalTentativeCount = useMemo(
    () => tentativeGroups.reduce((sum, g) => sum + (g.tentative_count ?? 0), 0),
    [tentativeGroups],
  )
  const exportPromptAllowed =
    Boolean(view?.feature_enabled && view?.enabled && onApplyLabel) && totalTentativeCount > 0

  useEffect(() => {
    if (inlinePanel && !panelActive) {
      setInlinePanel(null)
      setOriginalGroup(null)
      setInlineError('原声音组已不可用，操作已取消。')
    }
  }, [inlinePanel, panelActive])
  useEffect(() => {
    setHistory(null)
  }, [historyToken])
  useEffect(() => {
    if (!exportPromptAllowed) setExportPromptOpen(false)
  }, [exportPromptAllowed])

  if (!view || !view.feature_enabled) return null

  const analysisState = view.analysis?.state ?? 'idle'
  const isAnalyzing = analysisState === 'queued' || analysisState === 'running'
  const changed = originalGroup && selectedGroup && groupChanged(originalGroup, selectedGroup)
  const hasOverlap = Object.values(view.segments).some((s) => s.state === 'overlap')
  const totalConfirmedCount = Object.values(view.segments).filter((s) => s.state === 'confirmed').length
  const hasConfirmed =
    sortedGroups.some((g) => g.confirmed || (g.confirmed_count ?? 0) > 0) ||
    totalConfirmedCount > 0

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
    kind: 'toggle' | 'analyze' | 'undo' | 'export' | 'confirm' | 'rename',
    fn: () => Promise<void>,
  ) => {
    if (busyAction) return
    setBusyAction(kind)
    setInlineError('')
    try {
      await fn()
    } catch (err) {
      if (activeMeetingIdRef.current === meetingId) setInlineError(speakerError(err, '操作失败，请刷新后重试。'))
    } finally {
      if (activeMeetingIdRef.current === meetingId) setBusyAction(null)
    }
  }

  const performExport = async () => {
    const targetMid = meetingId
    const res = await onNamedExport()
    const receipt = await saveMarkdownFileWithReceipt(targetMid, res.filename, res.content)
    if (activeMeetingIdRef.current !== targetMid) return
    if (receipt.status === 'saved' || receipt.status === 'browser_download') {
      const shownName = receipt.filename || res.filename
      onNotify?.(`已导出「${shownName}」（仅含已确认称呼）`)
    } else if (receipt.status === 'failed') {
      setInlineError(receipt.error || '实名阅读稿保存失败，请重试')
    }
  }

  const openRenamePanel = () => {
    if (!selectedGroup) return
    if (inlinePanel === 'rename') {
      setInlinePanel(null)
      return
    }
    const seedName = isGroupNamed(selectedGroup)
      ? selectedGroup.label_display
      : selectedGroup.suggested_name || ''
    setOriginalGroup(selectedGroup)
    setOriginalPreview(preview)
    setRenameInput(seedName)
    setRenameProfileId(selectedGroup.profile_id || selectedGroup.suggested_profile_id || '')
    setInlineError('')
    setInlinePanel('rename')
  }

  const openEnrollPanel = () => {
    if (!selectedGroup) return
    setOriginalGroup(selectedGroup)
    setInlineError('')
    setInlinePanel(inlinePanel === 'enroll' ? null : 'enroll')
  }

  const saveGroup = (clear = false) => {
    const accepted = changed ? selectedGroup : originalGroup
    if (!panelActive || !accepted?.group_state_token || !onApplyLabel || (!clear && !renameInput.trim())) return
    const name = clear ? {} : {
      display_name: renameInput.trim(),
      ...(renameProfileId ? { profile_id: renameProfileId } : {}),
    }
    void run('rename', async () => {
      await onApplyLabel({
        action: clear ? 'clear_group' : 'name_group',
        group_id: accepted.group_id,
        expected_group_token: accepted.group_state_token,
        ...name,
      })
      if (activeMeetingIdRef.current === meetingId) setInlinePanel(null)
    })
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

              {canAnalyze && (
                <button
                  id="speaker-local-analyze-btn"
                  type="button"
                  disabled={loading || isAnalyzing || busyAction !== null || Boolean(historyRequired && !historyToken)}
                  aria-expanded={historyRequired ? Boolean(history) : undefined}
                  onClick={() => {
                    if (historyRequired) {
                      if (historyToken) setHistory({ token: historyToken, checked: false })
                    } else {
                      void run('analyze', () => onAnalyze())
                    }
                  }}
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

              {view.enabled && isListening && !liveUnavailable && (
                <span className="text-[11.5px] text-[var(--muted)]">
                  实时收听中 · 逐句本机分人
                </span>
              )}
            </>
          )}
        </div>

        <div className="flex items-center gap-1.5 shrink-0">
          {view.enabled && view.can_undo && (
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
              aria-expanded={exportPromptAllowed ? exportPromptOpen : undefined}
              onClick={() => {
                if (exportPromptAllowed) {
                  setInlineError('')
                  setExportPromptOpen((cur) => !cur)
                } else {
                  void run('export', performExport)
                }
              }}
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

      {historyRequired && !historyToken && (
        <p role="alert" className="text-[12px] text-[var(--warning)]">录音授权范围尚未同步，请刷新后重试。</p>
      )}
      {history && history.token === historyToken && !isAnalyzing && (
        <div role="group" aria-label="整场录音分析授权" className="space-y-2 rounded-[10px] border border-[var(--line)] bg-[var(--raised)] px-3 py-2 text-[12px] text-[var(--body-ink)]">
          <p>此次本机分析将处理整场录音，包括曾关闭发言人识别或未记录授权的时段。只用于本次分析。</p>
          <div className="flex flex-wrap items-center gap-2">
            <label className="mr-auto inline-flex items-center gap-2 cursor-pointer">
              <input type="checkbox" className="mac-checkbox" checked={history.checked}
                onChange={e => setHistory({ token: history.token, checked: e.target.checked })} />
              我同意本次处理整场录音
            </label>
            <button type="button" className="mac-btn-secondary !h-[28px] text-[12px]" onClick={() => setHistory(null)}>取消</button>
            <button type="button" className="mac-btn-primary !h-[28px] text-[12px]"
              disabled={loading || busyAction !== null || !history.checked}
              onClick={() => {
                if (!history.checked || history.token !== historyToken) return
                setHistory(null)
                void run('analyze', () => onAnalyze(history.token))
              }}
            >确认分析整场录音</button>
          </div>
        </div>
      )}
      {exportPromptAllowed && exportPromptOpen && (
        <div
          role="group"
          aria-label="实名阅读稿导出范围确认"
          className="space-y-2 rounded-[10px] border border-[var(--line)] bg-[var(--raised)] px-3 py-2 text-[12px] text-[var(--body-ink)]"
        >
          <p>
            {liveFollowMode
              ? `本场有 ${tentativeGroups.length} 组共 ${totalTentativeCount} 句同组跟随发言尚未锁定实名（实时会议进行中暂不批量锁定，以便散会后校准分组）。本次导出仅将已确认的 ${totalConfirmedCount} 句记为实名，其余按「声音 N」匿名导出。`
              : isAnalyzing
                ? `本场仍有 ${tentativeGroups.length} 组共 ${totalTentativeCount} 句同组跟随发言未锁定实名。待离线分析校准完成后可点击下方「一键确认全部」锁定后再导出，或直接仅导出已确认部分。`
                : `本场仍有 ${tentativeGroups.length} 组共 ${totalTentativeCount} 句同组跟随发言未锁定实名。如需全部记为实名，请先点击下方「一键确认全部 ${totalTentativeCount} 句」锁定后再导出，或直接仅导出已确认部分。`}
          </p>
          <div className="flex flex-wrap items-center justify-end gap-2">
            <button
              type="button"
              className="mac-btn-secondary !h-[28px] text-[12px]"
              onClick={() => setExportPromptOpen(false)}
            >
              取消
            </button>
            <button
              type="button"
              disabled={busyAction !== null}
              className={
                liveFollowMode
                  ? 'mac-btn-primary !h-[28px] text-[12px]'
                  : 'mac-btn-secondary !h-[28px] text-[12px]'
              }
              onClick={() => {
                setExportPromptOpen(false)
                void run('export', performExport)
              }}
            >
              {totalConfirmedCount > 0
                ? `仅导出已确认的 ${totalConfirmedCount} 句（其余匿名）`
                : '直接按匿名导出'}
            </button>
          </div>
        </div>
      )}
      {view.suggestions_stale && (
        <p className="inline-flex items-center gap-1.5 text-[11.5px] text-[var(--muted)] dark:text-slate-300/85">
          <Info className="w-3.5 h-3.5 shrink-0" strokeWidth={1.7} />
          <span>声纹库已更新，重新分析可刷新建议</span>
        </p>
      )}
      {analysisState === 'failed' && view.analysis?.error && (
        <p role="alert" className="text-[12px] text-[var(--danger)]">
          发言人分析未能完成。{speakerError(view.analysis.error, '请核对本机录音后重试。')}
        </p>
      )}
      {inlineError && (
        <p role="alert" className="text-[12px] text-[var(--danger)]">
          {inlineError}
        </p>
      )}

      {view.enabled && !liveFollowMode && tentativeGroups.length > 0 && onApplyLabel && (() => {
        const hiddenTentativeCount = tentativeGroups.filter(
          (g) => !visibleGroups.some((v) => v.group_id === g.group_id),
        ).length
        const pendingPreview =
          tentativeGroups
            .slice(0, 4)
            .map((g) => `${g.label_display} ${g.tentative_count ?? 0} 句`)
            .join('、') + (tentativeGroups.length > 4 ? ` 等 ${tentativeGroups.length} 组` : '')
        const suggestReanalyzeFirst = Boolean(
          canAnalyze && !isAnalyzing && view.analysis?.state !== 'completed',
        )
        return (
          <div
            data-testid="speaker-post-meeting-confirm-bar"
            className="flex flex-wrap items-center justify-between gap-2 rounded-[10px] border border-[var(--line)] bg-[var(--raised)] px-3 py-2 text-[12px] text-[var(--body-ink)]"
          >
            <span className="min-w-0">
              {isAnalyzing
                ? '正在重新分析校准发言人分组，完成后可一键锁定实名…'
                : `本场有 ${tentativeGroups.length} 组共 ${totalTentativeCount} 句同组跟随发言待锁定实名（${pendingPreview}）${suggestReanalyzeFirst ? '；建议先点上方「重新分析发言人」校准分组' : ''}`}
            </span>
            <div className="flex flex-wrap items-center gap-2 shrink-0">
              {hiddenTentativeCount > 0 && (
                <button
                  type="button"
                  onClick={() => setShowAllGroups(true)}
                  className="text-[11.5px] font-medium text-[var(--accent-ink)] hover:underline cursor-pointer"
                >
                  展开全部声音组
                </button>
              )}
              <button
                type="button"
                disabled={busyAction !== null || isAnalyzing || !view.tentative_state_token}
                onClick={() => {
                  const tok = view.tentative_state_token
                  if (!tok) return
                  void run('confirm', () =>
                    onApplyLabel({
                      action: 'confirm_all_tentative',
                      expected_tentative_token: tok,
                    }),
                  )
                }}
                className={
                  suggestReanalyzeFirst
                    ? 'mac-btn-secondary !h-[26px] !px-2.5 text-[11.5px]'
                    : 'mac-btn-primary !h-[26px] !px-2.5 text-[11.5px]'
                }
              >
                <Check className="w-3 h-3" strokeWidth={2} />
                <span>一键确认全部 {totalTentativeCount} 句</span>
              </button>
            </div>
          </div>
        )
      })()}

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
            const named = isGroupNamed(g)
            const lockedChip = g.confirmed || (named && tentativeCount === 0 && (g.confirmed_count ?? 0) > 0)
            const showTentativeReview = !liveFollowMode && tentativeCount > 0
            const label =
              lockedChip || (named && liveFollowMode)
                ? g.label_display
                : showTentativeReview
                  ? `${g.label_display} · 待核对 ${tentativeCount}`
                  : g.legacy_review_name && legacyCount > 0
                    ? `${g.label_display} · 历史待复核：${g.legacy_review_name}`
                    : g.suggested_name
                      ? `${g.label_display} · 建议：${g.suggested_name}`
                      : g.label_display
            const chipTitle =
              named && tentativeCount > 0
                ? `${g.label_display}：已锁定 ${g.confirmed_count ?? 0} 句，同组自动跟随 ${tentativeCount} 句${liveFollowMode ? '（结束会议后可统一核对）' : '（待确认锁定）'}`
                : undefined
            return (
              <span key={g.group_id} className="inline-flex items-center gap-1">
                <button
                  type="button"
                  title={chipTitle}
                  onClick={() => onFilterChange(active ? 'all' : key)}
                  className={`rounded-full pl-2.5 pr-1.5 py-0.5 text-[11.5px] font-medium border transition cursor-pointer inline-flex items-center gap-1.5 ${
                    active
                      ? 'border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent-ink)]'
                      : lockedChip
                        ? 'border-[var(--success-line)] bg-[var(--success-bg)]/60 text-[var(--success)] hover:bg-[var(--success-bg)]'
                        : named && liveFollowMode && tentativeCount > 0
                          ? 'border-[var(--accent)]/35 bg-[var(--accent-soft)] text-[var(--accent-ink)] hover:brightness-95'
                          : g.suggested_name || showTentativeReview || (g.legacy_review_name && legacyCount > 0)
                            ? 'border-[var(--warning-line)] bg-[var(--warning-bg)]/60 text-[var(--warning)] hover:bg-[var(--warning-bg)]'
                            : 'border-[var(--line)] bg-[var(--raised)] text-[var(--body-ink)] hover:bg-[var(--nav-hover)]'
                  }`}
                >
                  <span>{label}</span>
                  <span className="mono-num tabular-nums rounded-full bg-black/[0.06] dark:bg-white/[0.12] px-1.5 py-[1px] text-[10.5px] leading-tight">
                    {g.segment_count}
                  </span>
                </button>
                {onApplyLabel && showTentativeReview && g.group_state_token && (
                  <button
                    type="button"
                    disabled={busyAction !== null}
                    onClick={() =>
                      void run('confirm', () =>
                        onApplyLabel({
                          action: 'confirm_tentative_group',
                          group_id: g.group_id,
                          expected_group_token: g.group_state_token,
                        }),
                      )
                    }
                    className="inline-flex items-center gap-0.5 rounded-full border border-[var(--success-line)] bg-[var(--success-bg)] px-2 py-0.5 text-[11px] font-medium text-[var(--success)] hover:brightness-95 disabled:opacity-50 transition cursor-pointer"
                    title={`仅确认新增的 ${tentativeCount} 句为「${g.label_display}」`}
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
                {onApplyLabel && g.legacy_review_name && legacyCount > 0 && g.group_state_token && (
                  <button
                    type="button"
                    disabled={busyAction !== null}
                    aria-label={'忽略整组历史标注' + g.legacy_review_name}
                    title="仅忽略本组继承的历史称呼，保留单句标注"
                    className="rounded-full px-2 py-0.5 text-[11px] hover:underline disabled:opacity-50"
                    onClick={() => void run('confirm', () => onApplyLabel({
                      action: 'clear_legacy_group',
                      group_id: g.group_id,
                      expected_group_token: g.group_state_token,
                    }))}
                  >
                    忽略整组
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
              {isGroupNamed(selectedGroup) && (selectedGroup.tentative_count ?? 0) > 0 && (
                <span className="mono-num tabular-nums text-[11.5px] text-[var(--muted)]">
                  （已锁定 {selectedGroup.confirmed_count ?? 0} 句 · 同组跟随 {selectedGroup.tentative_count} 句）
                </span>
              )}
              {(filteredVisibleCount === 0 || !samples.length) && hasMoreOlder && onLoadOlder && (
                <button
                  type="button"
                  disabled={loadingOlder}
                  onClick={onLoadOlder}
                  className="text-[11.5px] font-medium text-[var(--accent-ink)] hover:underline cursor-pointer"
                >
                  {loadingOlder ? '正在加载更早发言…' : filteredVisibleCount === 0 ? '当前页无命中 · 加载更早发言' : '加载更早发言以选择样本'}
                </button>
              )}
            </div>

            <div className="flex flex-wrap items-center gap-1.5">
              {onApplyLabel &&
                !isGroupNamed(selectedGroup) &&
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
                  <span>{isGroupNamed(selectedGroup) ? '修改名称' : '命名此声音'}</span>
                </button>
              )}

              {onEnrollVoiceprint && (
                <button
                  type="button"
                  id="speaker-bar-enroll-btn"
                  disabled={busyAction !== null || !modelsInstalled || !samples.length || !selectedGroup.group_state_token}
                  onClick={openEnrollPanel}
                  title={
                    !modelsInstalled
                      ? '请先在「设置 → 发言人识别」安装本机声纹模型'
                      : !samples.length
                        ? '当前页暂无至少 2.5 秒的清晰单人原话，可加载更早发言后再试'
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

          {!selectedGroup.group_state_token && (
            <p role="alert" className="text-[var(--warning)]">声音组尚未同步，请刷新后再操作。</p>
          )}
          {/* Inline Group Rename Panel */}
          {inlinePanel === 'rename' && panelActive && originalGroup && onApplyLabel && (
            <div className="pt-2 border-t border-[var(--line)] space-y-2">
              <GroupChangeNotice original={originalGroup} current={selectedGroup} />
              {changed && originalPreview?.segment_id !== preview?.segment_id &&
                <SpeakerExcerpt label="原组发言" segment={originalPreview} />}
              <SpeakerExcerpt label="组内原话" segment={preview} />
              <div className="flex flex-wrap items-center gap-1.5">
                <input
                  type="text"
                  value={renameInput}
                  maxLength={40}
                  autoFocus
                  aria-label="输入发言人称呼"
                  placeholder="输入发言人称呼（如：张工）"
                  onChange={(e) => {
                    setRenameInput(e.target.value)
                    setRenameProfileId('')
                  }}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter' && !e.nativeEvent.isComposing) {
                      e.preventDefault()
                      if (!changed) saveGroup()
                    }
                    if (e.key === 'Escape') setInlinePanel(null)
                  }}
                  className="flex-1 min-w-[160px] h-[28px] rounded-[7px] border border-[var(--line)] bg-[var(--surface)] px-2.5 text-[12px] text-[var(--text)] focus:outline-none focus:border-[var(--accent)]"
                />
                <button
                  type="button"
                  disabled={busyAction !== null || !renameInput.trim() || !selectedGroup.group_state_token}
                  onClick={() => saveGroup()}
                  className="mac-btn-primary !h-[28px] !px-3 text-[11.5px]"
                >
                  {busyAction === 'rename' ? '保存中…' : changed ? `按最新 ${selectedGroup.segment_count} 句保存` : '保存本组命名'}
                </button>
                {isGroupNamed(selectedGroup) && (
                  <button
                    type="button"
                    disabled={busyAction !== null || !selectedGroup.group_state_token}
                    onClick={() => saveGroup(true)}
                    className="mac-btn-secondary !h-[28px] !px-2.5 text-[11.5px]"
                  >
                    {changed ? `按最新 ${selectedGroup.segment_count} 句恢复匿名` : '恢复匿名'}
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

          {inlinePanel === 'enroll' && panelActive && modelsInstalled && onEnrollVoiceprint && (
            <div className="pt-2 border-t border-[var(--line)]">
              <SpeakerVoiceprintForm
                key={JSON.stringify([meetingId, selectedGroup.group_id])}
                meetingId={meetingId}
                group={selectedGroup}
                samples={samples}
                profiles={activeProfiles}
                initialName={isGroupNamed(selectedGroup) ? selectedGroup.label_display : selectedGroup.suggested_name || ''}
                initialProfileId={selectedGroup.profile_id || selectedGroup.suggested_profile_id || ''}
                onEnroll={onEnrollVoiceprint}
                onApplyLabel={onApplyLabel}
                onClose={reason => {
                  setInlinePanel(null)
                  if (reason) setInlineError(reason)
                }}
              />
            </div>
          )}
        </div>
      )}
    </div>
  )
}
