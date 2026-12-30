import { memo, useCallback, useEffect, useMemo, useRef, useState } from 'react'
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
  User,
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

import { RememberVoice, useVoiceConsent } from './RememberVoice'

export interface SpeakerLocalBarProps {
  onCancelVoice?: (profileId: string, sampleId: string) => Promise<void>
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

export const SpeakerLocalBar = memo(function SpeakerLocalBar({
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
  onCancelVoice,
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
  const [opsMenuOpen, setOpsMenuOpen] = useState(false)
  const [exportPromptOpen, setExportPromptOpen] = useState(false)
  const [chipsFade, setChipsFade] = useState<{ left: boolean; right: boolean }>({ left: false, right: false })

  const barRef = useRef<HTMLDivElement | null>(null)
  const chipsScrollRef = useRef<HTMLDivElement | null>(null)
  const activeMeetingIdRef = useRef(meetingId)
  activeMeetingIdRef.current = meetingId

  const updateChipsFade = useCallback(() => {
    const el = chipsScrollRef.current
    if (!el || showAllGroups) {
      setChipsFade((cur) => (cur.left || cur.right ? { left: false, right: false } : cur))
      return
    }
    const left = el.scrollLeft > 2
    const right = el.scrollLeft + el.clientWidth < el.scrollWidth - 2
    setChipsFade((cur) => (cur.left === left && cur.right === right ? cur : { left, right }))
  }, [showAllGroups])

  useEffect(() => {
    setInlineError('')
    setShowAllGroups(false)
    setInlinePanel(null)
    setOriginalGroup(null)
    setOriginalPreview(undefined)
    setHistory(null)
    setOpsMenuOpen(false)
    setExportPromptOpen(false)
    setBusyAction(null)
  }, [meetingId])

  useEffect(() => {
    setInlinePanel(null)
    setInlineError('')
    setOriginalGroup(null)
    setOpsMenuOpen(false)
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

  const enrollPanelOpen = inlinePanel === 'enroll'
  const renamePanelOpen = inlinePanel === 'rename'

  // Fast short-circuit check when a speaker group chip is selected without building/sorting
  // the entire 5,000-segment sample list until the user actually opens the enroll panel.
  const hasEnrollableSample = useMemo(() => {
    if (!selectedGroupId || !view) return false
    const segMap = view.segments
    for (let i = 0; i < segments.length; i++) {
      const segment = segments[i]
      const id = segment.segment_id
      if (!id || segment.interim || segment.retracted || segment.transcript_disputed) continue
      const info = segMap[id]
      if (info?.group === selectedGroupId && info.can_enroll && info.state !== 'overlap') {
        return true
      }
    }
    return false
  }, [selectedGroupId, view?.segments, segments])

  // Keep every eligible utterance. The form pages options and pins the selection.
  const samples = useMemo(() => {
    const candidates: SpeakerSample[] = []
    if (!enrollPanelOpen || !selectedGroupId || !view) return candidates
    const segMap = view.segments
    for (let i = 0; i < segments.length; i++) {
      const segment = segments[i]
      const id = segment.segment_id
      if (!id || segment.interim || segment.retracted || segment.transcript_disputed) continue
      const info = segMap[id]
      if (info?.group !== selectedGroupId || !info.can_enroll || info.state === 'overlap') continue
      const candidate: SpeakerSample = {
        id,
        token: info.segment_state_token,
        voicedMs: info.voiced_ms,
        segment,
      }
      candidates.push(candidate)
    }
    return candidates.sort((a, b) => b.voicedMs - a.voicedMs)
  }, [enrollPanelOpen, selectedGroupId, view?.segments, segments])

  const preview = useMemo(() => {
    if (!renamePanelOpen || !selectedGroup || !view) return undefined
    const segMap = view.segments
    const gid = selectedGroup.group_id
    for (let i = 0; i < segments.length; i++) {
      const s = segments[i]
      if (s.segment_id && segMap[s.segment_id]?.group === gid) return s
    }
    return undefined
  }, [renamePanelOpen, selectedGroup, segments, view?.segments])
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
  const { hasOverlap, totalConfirmedCount } = useMemo(() => {
    const segMap = view?.segments
    if (!segMap) return { hasOverlap: false, totalConfirmedCount: 0 }
    let overlap = false
    let confirmed = 0
    for (const key in segMap) {
      if (!Object.hasOwn(segMap, key)) continue
      const state = segMap[key]?.state
      if (state === 'overlap') overlap = true
      else if (state === 'confirmed') confirmed += 1
    }
    return { hasOverlap: overlap, totalConfirmedCount: confirmed }
  }, [view?.segments])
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
  useEffect(() => {
    if (!view?.enabled) {
      setOpsMenuOpen(false)
      setHistory(null)
      setInlinePanel(null)
    }
  }, [view?.enabled])

  useEffect(() => {
    updateChipsFade()
    const el = chipsScrollRef.current
    const ro = el && typeof ResizeObserver !== 'undefined' ? new ResizeObserver(updateChipsFade) : null
    if (el && ro) {
      ro.observe(el)
      // A rename or a new count can widen a chip without resizing the strip.
      if (!showAllGroups) for (const chip of el.children) ro.observe(chip)
    }
    window.addEventListener('resize', updateChipsFade)
    return () => {
      ro?.disconnect()
      window.removeEventListener('resize', updateChipsFade)
    }
  }, [updateChipsFade, showAllGroups, sortedGroups, hasOverlap, selectedFilter, modelsInstalled,
    view?.feature_enabled, view?.enabled, view?.can_undo, isListening, liveFollowMode])

  const hasFloatingPopover =
    opsMenuOpen || exportPromptOpen || Boolean(history) || inlinePanel === 'enroll'
  useEffect(() => {
    if (!hasFloatingPopover) return
    const closeFloatingPopovers = () => {
      setOpsMenuOpen(false)
      setExportPromptOpen(false)
      setHistory(null)
      setInlinePanel((cur) => (cur === 'enroll' ? null : cur))
    }
    const onMouseDown = (e: MouseEvent) => {
      const target = e.target as Node | null
      if (target && barRef.current?.contains(target)) return
      closeFloatingPopovers()
    }
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        closeFloatingPopovers()
      }
    }
    document.addEventListener('mousedown', onMouseDown)
    document.addEventListener('keydown', onKeyDown)
    return () => {
      document.removeEventListener('mousedown', onMouseDown)
      document.removeEventListener('keydown', onKeyDown)
    }
  }, [hasFloatingPopover])

  const visibleGroups = useMemo(() => {
    if (showAllGroups || sortedGroups.length <= DEFAULT_VISIBLE_GROUPS) return sortedGroups
    const head = sortedGroups.slice(0, DEFAULT_VISIBLE_GROUPS)
    if (selectedGroup && !head.some((g) => g.group_id === selectedGroup.group_id)) {
      return [...head, selectedGroup]
    }
    return head
  }, [showAllGroups, sortedGroups, selectedGroup])

  const hiddenTentativeCount = useMemo(() => {
    if (tentativeGroups.length === 0) return 0
    const visibleIds = new Set<string>()
    for (let i = 0; i < visibleGroups.length; i++) {
      visibleIds.add(visibleGroups[i].group_id)
    }
    let hidden = 0
    for (let i = 0; i < tentativeGroups.length; i++) {
      if (!visibleIds.has(tentativeGroups[i].group_id)) hidden += 1
    }
    return hidden
  }, [tentativeGroups, visibleGroups])

  const voiceRows = selectedGroup && inlinePanel === 'rename'
    ? Object.values(view?.segments ?? {}).filter(row => row.group === selectedGroup.group_id) : []
  const ranges = voiceRows.flatMap(row => row.voice_range ? [row.voice_range] : [])
  const canRemember = modelsInstalled && voiceRows.every(row => row.voice_supported !== false)
    && (!ranges.length || ranges.some(([a, b]) => b - a >= 2500))
  const consent = useVoiceConsent(canRemember && inlinePanel === 'rename'
    ? JSON.stringify([meetingId, selectedGroup?.group_state_token, renameInput, renameProfileId])
    : '')
  if (!view || !view.feature_enabled) return null

  const analysisState = view.analysis?.state ?? 'idle'
  const isAnalyzing = analysisState === 'queued' || analysisState === 'running'
  const changed = originalGroup && selectedGroup && groupChanged(originalGroup, selectedGroup)
  const hasConfirmed =
    sortedGroups.some((g) => g.confirmed || (g.confirmed_count ?? 0) > 0) ||
    totalConfirmedCount > 0

  const showGroupToggle = sortedGroups.length > 0 && (
    showAllGroups || sortedGroups.length > visibleGroups.length || chipsFade.left || chipsFade.right
  )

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

  const triggerAnalyzeAction = () => {
    setOpsMenuOpen(false)
    setExportPromptOpen(false)
    setInlinePanel((cur) => (cur === 'enroll' ? null : cur))
    if (historyRequired) {
      if (historyToken) setHistory({ token: historyToken, checked: false })
    } else {
      setHistory(null)
      void run('analyze', () => onAnalyze())
    }
  }

  const triggerExportAction = () => {
    setOpsMenuOpen(false)
    setHistory(null)
    setInlinePanel((cur) => (cur === 'enroll' ? null : cur))
    if (exportPromptAllowed) {
      setInlineError('')
      setExportPromptOpen((cur) => !cur)
    } else {
      void run('export', performExport)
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
    const initialPreview =
      preview ??
      (view
        ? segments.find((s) => s.segment_id && view.segments[s.segment_id]?.group === selectedGroup.group_id)
        : undefined)
    setOriginalGroup(selectedGroup)
    setOriginalPreview(initialPreview)
    setRenameInput(seedName)
    setRenameProfileId(selectedGroup.profile_id || selectedGroup.suggested_profile_id || '')
    setInlineError('')
    setOpsMenuOpen(false)
    setExportPromptOpen(false)
    setHistory(null)
    setInlinePanel('rename')
  }

  const openEnrollPanel = () => {
    if (!selectedGroup) return
    setOriginalGroup(selectedGroup)
    setInlineError('')
    setOpsMenuOpen(false)
    setExportPromptOpen(false)
    setHistory(null)
    setInlinePanel(inlinePanel === 'enroll' ? null : 'enroll')
  }

  const saveGroup = (clear = false) => {
    const accepted = changed ? selectedGroup : originalGroup
    if (!panelActive || !accepted?.group_state_token || !onApplyLabel || (!clear && !renameInput.trim())) return
    const name = clear ? {} : {
      display_name: renameInput.trim(),
      ...(consent.checked ? { remember_days: consent.days } : {}),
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

  const chipsMaskStyle =
    !showAllGroups && chipsFade.left && chipsFade.right
      ? 'linear-gradient(to right, transparent 0px, black 16px, black calc(100% - 20px), transparent 100%)'
      : !showAllGroups && chipsFade.right
        ? 'linear-gradient(to right, black 0px, black calc(100% - 20px), transparent 100%)'
        : !showAllGroups && chipsFade.left
          ? 'linear-gradient(to right, transparent 0px, black 16px, black 100%)'
          : undefined

  return (
    <div
      ref={barRef}
      id="speaker-local-bar"
      data-glass-skip=""
      className="relative border-b border-[var(--line)] bg-[var(--surface)] shrink-0 z-20"
    >
      {view.voice_pending?.map(item => (
        <div key={item.sample_id} role="status" className="flex items-center gap-2 px-5 py-1 text-[12px] text-[var(--muted)]">
          <span>{item.name} · {item.message}</span>
          {onCancelVoice && <button type="button" className="text-[var(--accent)]"
            onClick={() => void onCancelVoice(item.profile_id, item.sample_id)}>取消登记</button>}
        </div>
      ))}
      {/* Primary Single Row (~40px) */}
      <div className="relative px-5 min-h-[40px] py-1.5 flex items-center justify-between gap-2">
        {!modelsInstalled ? (
          <>
            <div className="flex items-center gap-2 text-[12px] text-[var(--muted)] min-w-0">
              <Users className="w-3.5 h-3.5 text-[var(--muted)] shrink-0" strokeWidth={1.7} />
              <span className="font-medium text-[var(--text)] shrink-0">本机发言人</span>
              <span className="truncate">尚未安装本机声纹模型（约 60 MB）</span>
            </div>
            <button
              type="button"
              onClick={onOpenSpeakerSettings}
              className="mac-btn-secondary !h-[26px] !px-2.5 text-[11.5px] shrink-0"
            >
              去设置下载
            </button>
          </>
        ) : !view.enabled ? (
          <>
            <div className="flex items-center gap-2 min-w-0">
              <Users className="w-3.5 h-3.5 text-[var(--muted)] shrink-0" strokeWidth={1.7} />
              <span className="text-[12px] font-medium text-[var(--text)]">本机发言人</span>
              <button
                id="speaker-local-toggle-btn"
                type="button"
                disabled={loading || busyAction !== null}
                onClick={() => void run('toggle', () => onToggleMeetingEnabled(true))}
                className="inline-flex items-center rounded-full border border-[var(--line)] bg-[var(--raised)] px-2.5 h-[26px] text-[11.5px] font-medium text-[var(--muted)] hover:text-[var(--text)] transition cursor-pointer"
              >
                本场未开启 · 点此开启
              </button>
            </div>
            <span
              className="inline-flex items-center gap-1 text-[11px] text-[var(--muted)] shrink-0"
              title="发言人标注与声纹匹配仅保存在本机，不会自动写入纪要或发送云端"
            >
              <Lock className="w-3 h-3" strokeWidth={1.7} />
              <span>仅本机</span>
            </span>
          </>
        ) : (
          <>
            {/* Left: Quiet icon + inline filter pills directly on the single bar */}
            <div className="flex items-center gap-1.5 flex-nowrap min-w-0 flex-1">
              <span
                className="inline-flex items-center gap-1 pr-0.5 text-[12px] text-[var(--muted)] shrink-0"
                title="本机发言人（声纹与标注仅保存在本机，不自动写入纪要或发送云端）"
              >
                <Users className="w-3.5 h-3.5 shrink-0" strokeWidth={1.7} />
                {sortedGroups.length === 0 && (
                  <span className="font-medium text-[var(--body-ink)] whitespace-nowrap">本机发言人</span>
                )}
              </span>

              {sortedGroups.length === 0 ? (
                <span className="text-[11.5px] text-[var(--muted)] truncate">
                  {isAnalyzing
                    ? '本机分析中…'
                    : isListening && !liveUnavailable
                      ? '实时收听中 · 逐句本机分人'
                      : '暂无发言人分组'}
                </span>
              ) : (
                <div
                  ref={chipsScrollRef}
                  data-testid="speaker-filter-chips"
                  onScroll={updateChipsFade}
                  onWheel={(e) => {
                    if (
                      !showAllGroups &&
                      Math.abs(e.deltaY) > Math.abs(e.deltaX) &&
                      e.currentTarget.scrollWidth > e.currentTarget.clientWidth + 1
                    ) {
                      e.currentTarget.scrollLeft += e.deltaY
                    }
                  }}
                  style={
                    chipsMaskStyle
                      ? { maskImage: chipsMaskStyle, WebkitMaskImage: chipsMaskStyle }
                      : undefined
                  }
                  className={`flex items-center gap-1.5 min-w-0 flex-1 ${
                    showAllGroups
                      ? 'flex-wrap max-h-[154px] overflow-y-auto vera-scroll pr-1'
                      : 'flex-nowrap overflow-x-auto overflow-y-hidden vera-no-scrollbar'
                  }`}
                  role="group"
                  aria-label="按发言人筛选"
                >
                  <button
                    type="button"
                    onClick={() => onFilterChange('all')}
                    className={`h-[26px] shrink-0 whitespace-nowrap rounded-full px-2.5 text-[11.5px] font-medium border transition cursor-pointer ${
                      selectedFilter === 'all'
                        ? 'border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent-ink)]'
                        : 'border-[var(--line)] bg-transparent text-[var(--body-ink)] hover:bg-[var(--nav-hover)]'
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
                      <span key={g.group_id} className="inline-flex items-center gap-1 shrink-0">
                        <button
                          type="button"
                          title={chipTitle}
                          onClick={() => onFilterChange(active ? 'all' : key)}
                          className={`h-[26px] shrink-0 whitespace-nowrap rounded-full text-[11.5px] font-medium border transition cursor-pointer inline-flex items-center ${
                            named && liveFollowMode && tentativeCount > 0 && !active
                              ? 'pl-2 pr-1.5 gap-1'
                              : 'pl-2.5 pr-1.5 gap-1.5'
                          } ${
                            active
                              ? 'border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent-ink)]'
                              : lockedChip
                                ? 'border-[var(--success-line)] bg-[var(--success-bg)]/60 text-[var(--success)] hover:bg-[var(--success-bg)]'
                                : named && liveFollowMode && tentativeCount > 0
                                  ? 'border-[var(--border)] bg-[var(--raised)] text-[var(--text)] hover:bg-[var(--nav-hover)]'
                                  : g.suggested_name || showTentativeReview || (g.legacy_review_name && legacyCount > 0)
                                    ? 'border-[var(--warning-line)] bg-[var(--warning-bg)]/60 text-[var(--warning)] hover:bg-[var(--warning-bg)]'
                                    : 'border-[var(--line)] bg-transparent text-[var(--muted)] hover:text-[var(--text)] hover:bg-[var(--nav-hover)]'
                          }`}
                        >
                          {named && liveFollowMode && tentativeCount > 0 && !active && (
                            <User className="w-3 h-3 text-[var(--muted)] shrink-0" strokeWidth={1.8} />
                          )}
                          <span>{label}</span>
                          <span className="mono-num tabular-nums rounded-full bg-black/[0.06] dark:bg-white/[0.12] px-1.5 py-[0.5px] text-[10.5px] leading-tight">
                            {g.segment_count}
                          </span>
                        </button>
                        {onApplyLabel &&
                          !named &&
                          g.suggested_name &&
                          g.suggested_profile_id &&
                          g.group_state_token && (
                            <button
                              type="button"
                              disabled={busyAction !== null}
                              aria-label={`确认声音组为${g.suggested_name}`}
                              title={`确认本组为「${g.suggested_name}」`}
                              onClick={() =>
                                void run('confirm', () =>
                                  onApplyLabel({
                                    action: 'confirm_suggestion',
                                    group_id: g.group_id,
                                    profile_id: g.suggested_profile_id!,
                                    expected_group_token: g.group_state_token,
                                  }),
                                )
                              }
                              className="inline-flex items-center justify-center shrink-0 w-[22px] h-[22px] rounded-full border border-[var(--success-line)] bg-[var(--success-bg)] text-[var(--success)] hover:brightness-95 disabled:opacity-50 transition cursor-pointer"
                            >
                              <Check className="w-3 h-3" strokeWidth={2.1} />
                            </button>
                          )}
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
                            className="inline-flex items-center gap-0.5 shrink-0 whitespace-nowrap rounded-full border border-[var(--success-line)] bg-[var(--success-bg)] px-2 h-[24px] text-[11px] font-medium text-[var(--success)] hover:brightness-95 disabled:opacity-50 transition cursor-pointer"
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
                            className="inline-flex items-center gap-0.5 shrink-0 whitespace-nowrap rounded-full border border-[var(--success-line)] bg-[var(--success-bg)] px-2 h-[24px] text-[11px] font-medium text-[var(--success)] hover:brightness-95 disabled:opacity-50 transition cursor-pointer"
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
                            className="shrink-0 whitespace-nowrap rounded-full px-2 py-0.5 text-[11px] hover:underline disabled:opacity-50"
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
                  {hasOverlap && (
                    <button
                      type="button"
                      onClick={() => onFilterChange(selectedFilter === 'overlap' ? 'all' : 'overlap')}
                      className={`h-[26px] shrink-0 whitespace-nowrap rounded-full px-2.5 text-[11.5px] font-medium border transition cursor-pointer ${
                        selectedFilter === 'overlap'
                          ? 'border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent-ink)]'
                          : 'border-[var(--line)] bg-transparent text-[var(--muted)] hover:text-[var(--text)]'
                      }`}
                    >
                      多人同时发言
                    </button>
                  )}
                </div>
              )}
            </div>

            {/* Right: Quiet secondary controls — ZERO solid blue primary button in live bar */}
            <div className="flex items-center gap-1.5 shrink-0">
              {showGroupToggle && (
                <button
                  type="button"
                  id="speaker-local-toggle-more-btn"
                  aria-expanded={showAllGroups}
                  onClick={() => setShowAllGroups((cur) => !cur)}
                  className="inline-flex items-center gap-1 shrink-0 whitespace-nowrap h-[26px] rounded-full border border-[var(--line)] bg-[var(--raised)] px-2.5 text-[11.5px] font-medium text-[var(--body-ink)] hover:text-[var(--text)] hover:bg-[var(--nav-hover)] transition cursor-pointer"
                >
                  {showAllGroups ? <ChevronUp className="w-3 h-3" /> : <ChevronDown className="w-3 h-3" />}
                  <span>{showAllGroups ? '收起' : `展开全部（${sortedGroups.length}）`}</span>
                </button>
              )}
              {isAnalyzing && (
                <span className="inline-flex items-center gap-1 text-[11.5px] text-[var(--muted)] pr-1">
                  <Loader2 className="w-3 h-3 animate-spin" />
                  <span>分析中…</span>
                </span>
              )}

              {view.can_undo && (
                <button
                  id="speaker-local-undo-btn"
                  type="button"
                  disabled={busyAction !== null}
                  onClick={() => void run('undo', onUndo)}
                  className="inline-flex items-center gap-1 rounded-[7px] border border-[var(--line)] bg-transparent hover:bg-[var(--nav-hover)] px-2 h-[26px] text-[11.5px] font-medium text-[var(--body-ink)] disabled:opacity-50 transition cursor-pointer"
                  title="撤销上一次发言人标注操作"
                >
                  <Undo2 className="w-3 h-3" strokeWidth={1.7} />
                  <span>撤销</span>
                </button>
              )}

              <button
                id="speaker-local-ops-btn"
                type="button"
                aria-label="发言人操作菜单"
                aria-expanded={opsMenuOpen}
                disabled={loading || busyAction !== null}
                onClick={() => {
                  setExportPromptOpen(false)
                  setHistory(null)
                  setInlinePanel((cur) => (cur === 'enroll' ? null : cur))
                  setOpsMenuOpen((cur) => !cur)
                }}
                className={`inline-flex items-center gap-1 rounded-[7px] border px-2.5 h-[26px] text-[11.5px] font-medium transition cursor-pointer disabled:opacity-50 ${
                  opsMenuOpen
                    ? 'border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent-ink)]'
                    : 'border-[var(--border)] bg-[var(--panel)] text-[var(--body-ink)] hover:text-[var(--text)]'
                }`}
              >
                <span>操作</span>
                <ChevronDown className="w-3 h-3" strokeWidth={1.9} />
              </button>
            </div>
          </>
        )}
      {/* Anchored Floating [操作 ▾] Menu (anchored directly below primary row) */}
      {modelsInstalled && view.enabled && opsMenuOpen && (
        <div
          role="menu"
          aria-label="发言人操作"
          className="absolute right-5 top-full mt-1.5 w-[232px] rounded-[11px] border border-[var(--border)] bg-[var(--raised)] shadow-[0_12px_32px_rgba(15,23,42,0.16)] dark:shadow-[0_16px_36px_rgba(0,0,0,0.48)] p-1.5 z-40 text-[12px]"
        >
          {canAnalyze && (
            <button
              id="speaker-local-analyze-btn"
              type="button"
              disabled={loading || isAnalyzing || busyAction !== null || Boolean(historyRequired && !historyToken)}
              aria-expanded={historyRequired ? Boolean(history) : undefined}
              onClick={triggerAnalyzeAction}
              className="w-full px-2.5 py-1.5 rounded-[7px] flex items-center gap-2 text-left text-[var(--text)] hover:bg-[var(--nav-hover)] disabled:opacity-50 transition cursor-pointer"
            >
              <AudioLines className="w-3.5 h-3.5 text-[var(--muted)] shrink-0" strokeWidth={1.7} />
              <span>{sortedGroups.length > 0 ? '重新分析发言人' : '本机分析发言人'}</span>
            </button>
          )}

          {(sortedGroups.length > 0 || hasConfirmed) && (
            <button
              id="speaker-local-export-btn"
              type="button"
              disabled={busyAction !== null}
              aria-expanded={exportPromptAllowed ? exportPromptOpen : undefined}
              onClick={triggerExportAction}
              className="w-full px-2.5 py-1.5 rounded-[7px] flex items-center gap-2 text-left text-[var(--text)] hover:bg-[var(--nav-hover)] disabled:opacity-50 transition cursor-pointer"
            >
              <Download className="w-3.5 h-3.5 text-[var(--muted)] shrink-0" strokeWidth={1.7} />
              <span>导出实名阅读稿</span>
            </button>
          )}

          {(canAnalyze || sortedGroups.length > 0 || hasConfirmed) && (
            <div className="my-1 border-t border-[var(--line)]" />
          )}

          <button
            id="speaker-local-toggle-btn"
            type="button"
            disabled={loading || busyAction !== null}
            onClick={() => {
              setOpsMenuOpen(false)
              void run('toggle', () => onToggleMeetingEnabled(false))
            }}
            className="w-full px-2.5 py-1.5 rounded-[7px] flex items-center justify-between gap-2 text-left text-[var(--body-ink)] hover:bg-[var(--nav-hover)] disabled:opacity-50 transition cursor-pointer"
          >
            <span>本场发言人识别</span>
            <span className="px-2 py-0.5 rounded-full text-[11px] font-medium bg-[var(--success-bg)] text-[var(--success)]">
              已开启
            </span>
          </button>

          <div
            className="px-2.5 pt-1.5 pb-0.5 flex items-center gap-1.5 text-[11px] text-[var(--muted)]"
            title="发言人标注与声纹匹配仅保存在本机，不会自动写入纪要或发送云端"
          >
            <Lock className="w-3 h-3 shrink-0" strokeWidth={1.7} />
            <span>声纹与标注仅保存在本机</span>
          </div>
        </div>
      )}

      {/* Anchored Floating Read-Only Export Scope Guard (anchored directly below primary row) */}
      {exportPromptAllowed && exportPromptOpen && (
        <div
          role="group"
          aria-label="实名阅读稿导出范围确认"
          className="absolute right-5 top-full mt-1.5 w-[336px] max-w-[calc(100%-40px)] rounded-[11px] border border-[var(--border)] bg-[var(--raised)] shadow-[0_12px_32px_rgba(15,23,42,0.16)] dark:shadow-[0_16px_36px_rgba(0,0,0,0.48)] p-3 z-40 space-y-2.5 text-[12px] text-[var(--body-ink)]"
        >
          <div className="flex items-center justify-between gap-2">
            <span className="font-semibold text-[var(--text)]">导出实名阅读稿</span>
            <button
              type="button"
              aria-label="关闭导出范围确认"
              onClick={() => setExportPromptOpen(false)}
              className="text-[var(--muted)] hover:text-[var(--text)] p-0.5 cursor-pointer"
            >
              <X className="w-3.5 h-3.5" />
            </button>
          </div>
          <p className="leading-relaxed">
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

      {/* Anchored Floating Full-History Analysis Consent Popover (anchored directly below primary row) */}
      {history && history.token === historyToken && !isAnalyzing && (
        <div
          role="group"
          aria-label="整场录音分析授权"
          className="absolute right-5 top-full mt-1.5 w-[352px] max-w-[calc(100%-40px)] rounded-[11px] border border-[var(--border)] bg-[var(--raised)] shadow-[0_12px_32px_rgba(15,23,42,0.16)] dark:shadow-[0_16px_36px_rgba(0,0,0,0.48)] p-3 z-40 space-y-2.5 text-[12px] text-[var(--body-ink)]"
        >
          <p className="leading-relaxed">
            此次本机分析将处理整场录音，包括曾关闭发言人识别或未记录授权的时段。只用于本次分析。
          </p>
          <div className="flex flex-wrap items-center gap-2">
            <label className="mr-auto inline-flex items-center gap-2 cursor-pointer">
              <input
                type="checkbox"
                className="mac-checkbox"
                checked={history.checked}
                onChange={e => setHistory({ token: history.token, checked: e.target.checked })}
              />
              我同意本次处理整场录音
            </label>
            <button
              type="button"
              className="mac-btn-secondary !h-[28px] text-[12px]"
              onClick={() => setHistory(null)}
            >
              取消
            </button>
            <button
              type="button"
              className="mac-btn-primary !h-[28px] text-[12px]"
              disabled={loading || busyAction !== null || !history.checked}
              onClick={() => {
                if (!history.checked || history.token !== historyToken) return
                setHistory(null)
                void run('analyze', () => onAnalyze(history.token))
              }}
            >
              确认分析整场录音
            </button>
          </div>
        </div>
      )}
      </div>

      {/* Anchored Floating Group Voiceprint Enrollment Popover (zero transcript pushdown) */}
      {inlinePanel === 'enroll' && panelActive && selectedGroup && modelsInstalled && onEnrollVoiceprint && (
        <div className="absolute right-5 top-full mt-1 w-[368px] max-w-[calc(100%-40px)] max-h-[min(440px,calc(100vh-140px))] overflow-y-auto vera-scroll rounded-[12px] border border-[var(--border)] bg-[var(--raised)] shadow-[0_12px_32px_rgba(15,23,42,0.16)] dark:shadow-[0_16px_36px_rgba(0,0,0,0.48)] p-3 z-40">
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

      {/* Compact Conditional Alerts (only when actually triggered) */}
      {historyRequired && !historyToken && (
        <p role="alert" className="px-5 pb-1.5 text-[12px] text-[var(--warning)]">
          录音授权范围尚未同步，请刷新后重试。
        </p>
      )}
      {view.suggestions_stale && (
        <p className="px-5 pb-1.5 inline-flex items-center gap-1.5 text-[11.5px] text-[var(--muted)] dark:text-slate-300/85">
          <Info className="w-3.5 h-3.5 shrink-0" strokeWidth={1.7} />
          <span>声纹库已更新，重新分析可刷新建议</span>
        </p>
      )}
      {view.enabled && view.match_enabled && Boolean(view.vault_warning) && (
        <div
          role="status"
          data-testid="speaker-vault-warning"
          className="mx-5 mb-1.5 flex flex-wrap items-center justify-between gap-2 rounded-[8px] border border-[var(--warning-line)] bg-[var(--warning-bg)]/60 px-2.5 py-1.5 text-[11.5px] text-[var(--warning)]"
        >
          <span className="inline-flex items-center gap-1.5 min-w-0 flex-1">
            <Info className="w-3.5 h-3.5 shrink-0" strokeWidth={1.7} />
            <span className="leading-snug">{view.vault_warning}</span>
          </span>
          <button
            type="button"
            onClick={onOpenSpeakerSettings}
            className="mac-btn-secondary !h-[24px] !px-2 text-[11.5px] shrink-0"
          >
            前往设置
          </button>
        </div>
      )}
      {analysisState === 'failed' && view.analysis?.error && (
        <p role="alert" className="px-5 pb-1.5 text-[12px] text-[var(--danger)]">
          发言人分析未能完成。{speakerError(view.analysis.error, '请核对本机录音后重试。')}
        </p>
      )}
      {inlineError && (
        <p role="alert" className="px-5 pb-1.5 text-[12px] text-[var(--danger)]">
          {inlineError}
        </p>
      )}

      {/* Compact 1-Line Post-Meeting Consolidated Sign-Off Strip */}
      {view.enabled && !liveFollowMode && tentativeGroups.length > 0 && onApplyLabel && (() => {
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
            className="px-5 py-1.5 border-t border-[var(--line)] bg-[var(--panel)]/65 flex flex-wrap items-center justify-between gap-2 text-[12px] text-[var(--body-ink)]"
          >
            <span className="min-w-0">
              {isAnalyzing
                ? '正在重新分析校准发言人分组，完成后可一键锁定实名…'
                : `本场有 ${tentativeGroups.length} 组共 ${totalTentativeCount} 句同组跟随发言待锁定实名（${pendingPreview}）${suggestReanalyzeFirst ? '；建议先点「重新分析发言人」校准分组' : ''}`}
            </span>
            <div className="flex flex-wrap items-center gap-1.5 shrink-0">
              {hiddenTentativeCount > 0 && (
                <button
                  type="button"
                  onClick={() => setShowAllGroups(true)}
                  className="text-[11.5px] font-medium text-[var(--accent-ink)] hover:underline cursor-pointer"
                >
                  展开全部声音组
                </button>
              )}
              {suggestReanalyzeFirst && (
                <button
                  type="button"
                  disabled={loading || busyAction !== null || Boolean(historyRequired && !historyToken)}
                  onClick={triggerAnalyzeAction}
                  className="mac-btn-secondary !h-[26px] !px-2.5 text-[11.5px]"
                >
                  <AudioLines className="w-3 h-3" strokeWidth={1.7} />
                  <span>重新分析</span>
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

      {/* Slim 1-Line Contextual Strip when a speaker group chip is selected */}
      {view.enabled && selectedGroup && (
        <div
          id="speaker-selected-group-strip"
          className="px-5 py-1.5 border-t border-[var(--line)] bg-[var(--panel)]/65 space-y-1.5 text-[12px]"
        >
          {!selectedGroup.group_state_token && (
            <p role="alert" className="text-[var(--warning)]">声音组尚未同步，请刷新后再操作。</p>
          )}

          {inlinePanel === 'rename' && panelActive && originalGroup && onApplyLabel ? (
            <div className="space-y-1.5">
              {canRemember && <RememberVoice consent={consent} ranges={ranges} count={selectedGroup.segment_count} disabled={busyAction !== null} />}
              {changed && <GroupChangeNotice original={originalGroup} current={selectedGroup} />}
              {changed && originalPreview?.segment_id !== preview?.segment_id && (
                <SpeakerExcerpt label="原组发言" segment={originalPreview} />
              )}
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex flex-wrap items-center gap-1.5 flex-1 min-w-0">
                  <span className="text-[11.5px] text-[var(--muted)] shrink-0 tabular-nums">
                    重命名（{selectedGroup.segment_count} 句）
                  </span>
                  <input
                    type="text"
                    value={renameInput}
                    maxLength={40}
                    autoFocus
                    aria-label="输入发言人称呼"
                    placeholder="输入发言人称呼…"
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
                    className="w-[180px] sm:w-[200px] h-[26px] rounded-[7px] border border-[var(--border)] bg-[var(--surface)] px-2.5 text-[12px] text-[var(--text)] focus:outline-none focus:border-[var(--accent)]"
                  />
                  <button
                    type="button"
                    aria-label={!changed && busyAction !== 'rename' ? '保存本组命名' : undefined}
                    disabled={busyAction !== null || !renameInput.trim() || !selectedGroup.group_state_token}
                    onClick={() => saveGroup()}
                    className="mac-btn-primary !h-[26px] !px-2.5 text-[11.5px]"
                  >
                    {busyAction === 'rename'
                      ? '保存中…'
                      : changed
                        ? `按最新 ${selectedGroup.segment_count} 句保存`
                        : '保存'}
                  </button>
                  {isGroupNamed(selectedGroup) && (
                    <button
                      type="button"
                      disabled={busyAction !== null || !selectedGroup.group_state_token}
                      onClick={() => saveGroup(true)}
                      className="h-[26px] px-2 rounded-[7px] text-[11.5px] text-[var(--muted)] hover:text-[var(--danger)] disabled:opacity-50 transition cursor-pointer"
                    >
                      {changed ? `按最新 ${selectedGroup.segment_count} 句恢复匿名` : '恢复匿名'}
                    </button>
                  )}
                  {activeProfiles.length > 0 && (
                    <div className="flex items-center gap-1 flex-wrap">
                      {activeProfiles.slice(0, 5).map((p) => (
                        <button
                          key={p.profile_id}
                          type="button"
                          onClick={() => {
                            setRenameInput(p.display_name)
                            setRenameProfileId(p.profile_id)
                          }}
                          className={`h-[22px] rounded-full border px-2 text-[11px] transition cursor-pointer ${
                            renameProfileId === p.profile_id
                              ? 'border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent-ink)]'
                              : 'border-[var(--line)] bg-[var(--surface)] text-[var(--body-ink)] hover:border-[var(--accent)]'
                          }`}
                        >
                          {p.display_name}
                        </button>
                      ))}
                    </div>
                  )}
                </div>
                <button
                  type="button"
                  onClick={() => setInlinePanel(null)}
                  className="text-[11.5px] text-[var(--muted)] hover:text-[var(--text)] px-1.5 py-0.5 cursor-pointer shrink-0"
                >
                  取消
                </button>
              </div>
            </div>
          ) : (
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex flex-wrap items-center gap-2 min-w-0">
                <span className="font-medium text-[var(--text)]">
                  已筛选「{selectedGroup.label_display}」
                </span>
                <span className="mono-num tabular-nums text-[11.5px] text-[var(--muted)]">
                  {isGroupNamed(selectedGroup) && (selectedGroup.tentative_count ?? 0) > 0
                    ? `已锁定 ${selectedGroup.confirmed_count ?? 0} 句 · 同组跟随 ${selectedGroup.tentative_count} 句`
                    : `共 ${selectedGroup.segment_count} 句`}
                </span>
                {(filteredVisibleCount === 0 || !hasEnrollableSample) && hasMoreOlder && onLoadOlder && (
                  <button
                    type="button"
                    disabled={loadingOlder}
                    onClick={onLoadOlder}
                    className="text-[11.5px] font-medium text-[var(--accent-ink)] hover:underline cursor-pointer"
                  >
                    {loadingOlder
                      ? '正在加载更早发言…'
                      : filteredVisibleCount === 0
                        ? '当前页无命中 · 加载更早发言'
                        : '加载更早发言以选择样本'}
                  </button>
                )}
              </div>

              <div className="flex flex-wrap items-center gap-1.5 shrink-0">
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
                        className="inline-flex items-center gap-1 rounded-[7px] border border-[var(--success-line)] bg-[var(--success-bg)] px-2 h-[24px] text-[11.5px] font-medium text-[var(--success)] hover:brightness-95 disabled:opacity-50 transition cursor-pointer"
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
                    aria-label={isGroupNamed(selectedGroup) ? '修改名称' : '命名此声音'}
                    disabled={busyAction !== null}
                    onClick={openRenamePanel}
                    className="inline-flex items-center gap-1 rounded-[6px] border border-[var(--border)] bg-[var(--raised)] px-2 h-[24px] text-[11.5px] font-medium text-[var(--body-ink)] hover:border-[var(--accent)] hover:text-[var(--accent-ink)] transition cursor-pointer"
                  >
                    <PenLine className="w-3 h-3" strokeWidth={1.7} />
                    <span>{isGroupNamed(selectedGroup) ? '改名' : '命名'}</span>
                  </button>
                )}

                {onEnrollVoiceprint && (
                  <button
                    type="button"
                    id="speaker-bar-enroll-btn"
                    aria-label="记住TA的声纹"
                    disabled={busyAction !== null || !modelsInstalled || !hasEnrollableSample || !selectedGroup.group_state_token}
                    onClick={openEnrollPanel}
                    title={
                      !modelsInstalled
                        ? '请先在「设置 → 发言人识别」安装本机声纹模型'
                        : !hasEnrollableSample
                          ? '当前页暂无至少 2.5 秒的清晰单人原话，可加载更早发言后再试'
                          : '选取该声音最清晰的原话登记本机加密声纹'
                    }
                    className={`inline-flex items-center gap-1 rounded-[6px] border px-2 h-[24px] text-[11.5px] font-medium transition cursor-pointer disabled:opacity-50 disabled:cursor-not-allowed ${
                      inlinePanel === 'enroll'
                        ? 'border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent-ink)]'
                        : 'border-[var(--border)] bg-[var(--raised)] text-[var(--body-ink)] hover:border-[var(--accent)] hover:text-[var(--accent-ink)]'
                    }`}
                  >
                    <Fingerprint className="w-3 h-3" strokeWidth={1.7} />
                    <span>记声纹</span>
                  </button>
                )}

                <button
                  type="button"
                  onClick={() => onFilterChange('all')}
                  className="text-[11.5px] text-[var(--muted)] hover:text-[var(--text)] px-1.5 py-0.5 cursor-pointer"
                >
                  显示全部 ×
                </button>
              </div>
            </div>
          )}
        </div>
      )}
    </div>
  )
})
