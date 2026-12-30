import React, { useEffect, useRef, useState } from 'react'
import {
  ArrowLeft,
  Columns2,
  Columns3,
  Download,
  Eye,
  EyeOff,
  Mic,
  Monitor,
  Moon,
  Search,
  Sun,
} from 'lucide-react'
import { GlassCard, GlassLayer, GlassTabs } from '../liquid-glass'
import { GlassInput } from '../liquid-glass/glass-input'
import { DataFlowCapsule } from '../meeting/continuity'
import type {
  AudioSourceKind,
  LayoutPreference,
  LocalOnlyStatusResponse,
  LocalOnlySwitchNativeState,
  MeetingRecord,
  MeetingSearchResult,
  NativeState,
  RouteKind,
  ThemePreference,
} from '../../lib/types'
import { formatShortClock, questionStateLabel, segmentTime, SPEECH_SOURCE_LABELS } from '../../lib/format'
import { postNative } from '../../lib/nativeBridge'
import { POPOVER_GLASS_OPTICS, TOPBAR_GLASS_OPTICS } from '../../lib/glassOptics'
import { useAudioLevels } from '../../hooks/useNativeState'

const AudioLevelMeters = React.memo(function AudioLevelMeters({
  fallbackLevels,
}: {
  fallbackLevels?: Record<string, number>
}) {
  const live = useAudioLevels(true)
  const levels = live !== null ? live.sourceLevels : fallbackLevels
  const sysLevel = Math.min(1, Math.max(0, levels?.system ?? 0))
  const micLevel = Math.min(1, Math.max(0, levels?.microphone ?? 0))

  return (
    <div className="space-y-2.5 text-[12px]">
      <div className="space-y-1">
        <div className="flex items-center justify-between text-[var(--body-ink)]">
          <span className="inline-flex items-center gap-1.5">
            <Monitor className="w-3.5 h-3.5 text-[var(--muted)]" /> 电脑声音
          </span>
          <span className="tabular text-[var(--muted)]">
            {Math.round(sysLevel * 100)}%
          </span>
        </div>
        <div className="h-1.5 rounded-full bg-black/[0.08] dark:bg-white/[0.12] overflow-hidden">
          <div
            className="h-full rounded-full bg-[var(--accent)] transition-[width] duration-150"
            style={{ width: `${Math.round(sysLevel * 100)}%` }}
          />
        </div>
      </div>

      <div className="space-y-1">
        <div className="flex items-center justify-between text-[var(--body-ink)]">
          <span className="inline-flex items-center gap-1.5">
            <Mic className="w-3.5 h-3.5 text-[var(--muted)]" /> 麦克风
          </span>
          <span className="tabular text-[var(--muted)]">
            {Math.round(micLevel * 100)}%
          </span>
        </div>
        <div className="h-1.5 rounded-full bg-black/[0.08] dark:bg-white/[0.12] overflow-hidden">
          <div
            className="h-full rounded-full bg-[var(--success)] transition-[width] duration-150"
            style={{ width: `${Math.round(micLevel * 100)}%` }}
          />
        </div>
      </div>
    </div>
  )
})

export interface TopBarProps {
  route: RouteKind
  meeting: MeetingRecord | null
  effectiveTheme: 'light' | 'dark'
  themePreference: ThemePreference
  layout: LayoutPreference
  nativeState: NativeState | null
  searchQuery: string
  searchInputRef: React.RefObject<HTMLInputElement | null>
  meetingSearchResult: MeetingSearchResult | null
  meetingSearchLoading: boolean
  meetingSearchOpen: boolean
  onSearchChange: (q: string) => void
  onSearchOpenChange: (open: boolean) => void
  onSelectSearchSegment: (segmentId: string) => void
  onSelectSearchQuestion: (questionId: string) => void
  onOpenFullMeetingSearch: () => void
  onBackToMeetings: () => void
  onLayoutChange: (layout: LayoutPreference) => void
  onToggleTheme: () => void
  onOpenUpdateSettings: () => void
  onSelectAudioSource: (source: AudioSourceKind) => void
  displayShared?: boolean
  onToggleDisplayShared?: () => void
  flowTargetMeeting?: MeetingRecord | null
  isControllingBackgroundRecording?: boolean
  liveSpeechProvider?: string
  modelRecipientName?: string
  modelRecipientUrl?: string
  searchEnabled?: boolean
  localOnlyNativeSwitch?: LocalOnlySwitchNativeState | null
  localOnlyBackendStatus?: LocalOnlyStatusResponse | null
  pendingLocalOnlySwitchMeetingId?: string | null
  localOnlyActionBusy?: boolean
  onSwitchToLocalOnly?: (meeting: MeetingRecord) => void
  onReverifyLocalOnly?: (meeting: MeetingRecord) => void
  onResumeFromLocalOnly?: (
    meeting: MeetingRecord,
    opts: { resumeTextModel: boolean; resumeCloudAudio: boolean },
  ) => Promise<void>
}

export const TopBar = React.memo(function TopBar({
  route,
  meeting,
  effectiveTheme,
  layout,
  nativeState,
  searchQuery,
  searchInputRef,
  meetingSearchResult,
  meetingSearchLoading,
  meetingSearchOpen,
  onSearchChange,
  onSearchOpenChange,
  onSelectSearchSegment,
  onSelectSearchQuestion,
  onOpenFullMeetingSearch,
  onBackToMeetings,
  onLayoutChange,
  onToggleTheme,
  onOpenUpdateSettings,
  onSelectAudioSource,
  displayShared = false,
  onToggleDisplayShared,
  flowTargetMeeting = null,
  isControllingBackgroundRecording = false,
  liveSpeechProvider,
  modelRecipientName,
  modelRecipientUrl,
  searchEnabled = false,
  localOnlyNativeSwitch,
  localOnlyBackendStatus,
  pendingLocalOnlySwitchMeetingId = null,
  localOnlyActionBusy = false,
  onSwitchToLocalOnly,
  onReverifyLocalOnly,
  onResumeFromLocalOnly,
}: TopBarProps) {
  const [audioOpen, setAudioOpen] = useState(false)
  const [compactSearchOpen, setCompactSearchOpen] = useState(false)
  const popoverRef = useRef<HTMLDivElement | null>(null)
  const searchBoxRef = useRef<HTMLDivElement | null>(null)
  const searchTriggerRef = useRef<HTMLButtonElement | null>(null)
  const audioBoxRef = useRef<HTMLDivElement | null>(null)
  const previousFocusRef = useRef<HTMLElement | null>(null)

  const breadcrumb =
    route === 'meetings'
      ? '全部会议'
      : route === 'materials'
        ? '全部资料'
        : route === 'vera'
          ? 'Vera 对话'
          : route === 'guide'
            ? '如何使用'
            : route === 'settings'
              ? '设置'
              : displayShared
                ? '当前会议（共享展示）'
                : meeting?.title || '会议工作台'

  const updateInfo = nativeState?.updates
  const showUpdateBadge = Boolean(
    updateInfo &&
      (updateInfo.state === 'ready' ||
        updateInfo.state === 'downloading' ||
        updateInfo.available),
  )

  const isListening = nativeState?.captureState === 'listening'
  const changingDevice = isListening && Object.keys(nativeState?.routeStates ?? {}).length > 0
  const audioLabel = changingDevice && Object.values(nativeState?.routeStates ?? {}).includes('waiting') ? '等待音源'
    : changingDevice ? '音源切换中'
    : isListening ? '收音中'
    : nativeState?.captureState === 'stopping' ? '正在停止'
    : nativeState?.captureState === 'error' || nativeState?.captureState === 'stopped' ? '已停止收听'
    : '音频就绪'
  const currentAudioSource = nativeState?.audioSource || 'system'
  const controlTint = effectiveTheme === 'dark' ? 0.56 : 0.76

  // Focus search input when compact overlay search opens on narrow viewports
  useEffect(() => {
    if (!compactSearchOpen) return
    searchInputRef.current?.focus()
    searchInputRef.current?.select()
  }, [compactSearchOpen, searchInputRef])

  // Close compact search bar when entering shared display mode
  useEffect(() => {
    if (displayShared) setCompactSearchOpen(false)
  }, [displayShared])

  // Open compact search on ⌘K / Ctrl+K when viewport is below xl (< 1280px)
  useEffect(() => {
    const handleShortcut = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
        if (typeof window !== 'undefined' && window.matchMedia?.('(max-width: 1279px)').matches) {
          setCompactSearchOpen(true)
        }
      }
    }
    window.addEventListener('keydown', handleShortcut, true)
    return () => window.removeEventListener('keydown', handleShortcut, true)
  }, [])

  // Close search and audio popovers on outside click / Escape
  useEffect(() => {
    if (!meetingSearchOpen && !audioOpen && !compactSearchOpen) return
    const handlePointerDown = (e: MouseEvent) => {
      const target = e.target as Node
      if (
        (meetingSearchOpen || compactSearchOpen) &&
        searchBoxRef.current &&
        !searchBoxRef.current.contains(target) &&
        !searchTriggerRef.current?.contains(target)
      ) {
        onSearchOpenChange(false)
        setCompactSearchOpen(false)
      }
      if (audioOpen && audioBoxRef.current && !audioBoxRef.current.contains(target)) {
        setAudioOpen(false)
      }
    }
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        if (audioOpen) setAudioOpen(false)
        if (compactSearchOpen) {
          setCompactSearchOpen(false)
          onSearchOpenChange(false)
        }
      }
    }
    document.addEventListener('mousedown', handlePointerDown)
    window.addEventListener('keydown', handleKeyDown)
    return () => {
      document.removeEventListener('mousedown', handlePointerDown)
      window.removeEventListener('keydown', handleKeyDown)
    }
  }, [meetingSearchOpen, audioOpen, compactSearchOpen, onSearchOpenChange])

  const handleSearchKeyDown = (e: React.KeyboardEvent<HTMLInputElement>) => {
    if (e.key === 'Escape') {
      e.preventDefault()
      onSearchOpenChange(false)
      if (compactSearchOpen) {
        setCompactSearchOpen(false)
        searchTriggerRef.current?.focus()
        return
      }
      const prev = previousFocusRef.current
      if (prev && document.contains(prev) && prev !== searchInputRef.current) {
        prev.focus()
      } else {
        searchInputRef.current?.blur()
      }
    } else if (e.key === 'ArrowDown' && meetingSearchOpen && popoverRef.current) {
      e.preventDefault()
      const first = popoverRef.current.querySelector<HTMLButtonElement>('button[data-search-hit]')
      first?.focus()
    } else if (e.key === 'Enter' && route === 'meeting' && searchQuery.trim()) {
      e.preventDefault()
      setCompactSearchOpen(false)
      onOpenFullMeetingSearch()
    }
  }

  const handlePopoverKeyDown = (e: React.KeyboardEvent<HTMLDivElement>) => {
    const items = Array.from(
      popoverRef.current?.querySelectorAll<HTMLButtonElement>('button[data-search-hit]') ?? [],
    )
    const idx = items.indexOf(document.activeElement as HTMLButtonElement)
    if (e.key === 'ArrowDown') {
      e.preventDefault()
      items[Math.min(items.length - 1, idx + 1)]?.focus()
    } else if (e.key === 'ArrowUp') {
      e.preventDefault()
      if (idx <= 0) searchInputRef.current?.focus()
      else items[idx - 1]?.focus()
    } else if (e.key === 'Escape') {
      e.preventDefault()
      onSearchOpenChange(false)
      searchInputRef.current?.focus()
    } else if (e.key === 'Tab') {
      onSearchOpenChange(false)
    }
  }

  return (
    <header className="vera-topbar-wash h-[56px] min-w-0 w-full px-3 xl:px-4 border-b border-[var(--line)] flex items-center justify-between gap-2.5 shrink-0 z-30 relative select-none">
      {/* Leading context: Back navigation + permanent DataFlowCapsule (never shrunk/hidden on narrow windows) */}
      <div className="flex items-center gap-2.5 min-w-0 shrink-0">
        {route === 'meeting' ? (
          <button
            id="back-library"
            type="button"
            onClick={onBackToMeetings}
            aria-label="返回全部会议"
            title="返回全部会议"
            className="inline-flex items-center justify-center gap-1.5 h-8 w-8 px-0 min-[1400px]:w-auto min-[1400px]:px-2.5 rounded-[9px] text-[13px] font-medium text-[var(--body-ink)] hover:text-[var(--text)] hover:bg-[var(--nav-hover)] transition-colors duration-150 cursor-pointer shrink-0 outline-none focus-visible:ring-2 focus-visible:ring-[var(--accent)]"
          >
            <ArrowLeft className="w-3.5 h-3.5 shrink-0" strokeWidth={1.9} />
            <span className="hidden min-[1400px]:inline">全部会议</span>
          </button>
        ) : null}
        {flowTargetMeeting && onSwitchToLocalOnly && onReverifyLocalOnly && onResumeFromLocalOnly && (
          <DataFlowCapsule
            targetMeeting={flowTargetMeeting}
            isControllingBackgroundRecording={isControllingBackgroundRecording}
            liveSpeechProvider={liveSpeechProvider}
            modelRecipientName={modelRecipientName}
            modelRecipientUrl={modelRecipientUrl}
            searchEnabled={searchEnabled}
            effectiveTheme={effectiveTheme}
            displayShared={displayShared}
            nativeSwitch={localOnlyNativeSwitch}
            backendStatus={localOnlyBackendStatus}
            pendingSwitchMeetingId={pendingLocalOnlySwitchMeetingId}
            busyAction={localOnlyActionBusy}
            onSwitchToLocalOnly={onSwitchToLocalOnly}
            onReverifyLocalOnly={onReverifyLocalOnly}
            onResumeFromLocalOnly={onResumeFromLocalOnly}
          />
        )}
        <span id="breadcrumb" className="sr-only">
          {breadcrumb}
        </span>
      </div>

      {/* Center: inline 40px GlassInput on xl+, or clean full-width floating bar below TopBar when expanded on < xl */}
      <div
        ref={searchBoxRef}
        id="topbar-search-container"
        data-compact-open={compactSearchOpen ? 'true' : 'false'}
        className={
          compactSearchOpen
            ? 'absolute left-3 right-3 top-[calc(100%+8px)] z-50 rounded-[18px] p-1.5 bg-[var(--raised)]/96 backdrop-blur-2xl border border-[var(--border)] shadow-[0_18px_46px_rgba(15,23,42,0.18)] xl:relative xl:left-auto xl:right-auto xl:top-auto xl:z-auto xl:rounded-none xl:p-0 xl:bg-transparent xl:backdrop-blur-none xl:border-0 xl:shadow-none xl:min-w-[176px] xl:flex-1 xl:max-w-[300px]'
            : 'hidden xl:block relative min-w-[176px] flex-1 max-w-[300px]'
        }
      >
        <GlassInput
          ref={searchInputRef}
          id="library-search"
          type="search"
          size="md"
          tint={controlTint}
          blur={6}
          backdrop="header"
          optics={TOPBAR_GLASS_OPTICS}
          value={searchQuery}
          maxLength={200}
          autoComplete="off"
          aria-controls="meeting-search-popover"
          aria-label={route === 'meeting' ? '搜索本场转写或查证问题' : '搜索会议或资料'}
          clearLabel="清除搜索"
          placeholder={route === 'meeting' ? '搜索本场发言或问题' : '搜索会议或资料'}
          onFocus={() => {
            if (document.activeElement !== searchInputRef.current) {
              previousFocusRef.current = document.activeElement as HTMLElement | null
            }
            if (route === 'meeting' && searchQuery.trim()) {
              onSearchOpenChange(true)
            }
          }}
          onValueChange={(val) => {
            onSearchChange(val)
            if (route === 'meeting') {
              onSearchOpenChange(Boolean(val.trim()))
            }
          }}
          onKeyDown={handleSearchKeyDown}
          start={<Search className="w-4 h-4 text-[var(--muted)]" strokeWidth={1.8} />}
          end={!searchQuery ? <kbd className="mac-kbd hidden sm:inline-flex">⌘K</kbd> : undefined}
          className="w-full"
          inputClassName="!text-[13px]"
        />

        {/* In-meeting live search results popover */}
        {route === 'meeting' && !displayShared && meetingSearchOpen && searchQuery.trim() && (
          <div
            ref={popoverRef}
            id="meeting-search-popover"
            role="region"
            aria-label="本场会议搜索结果"
            onKeyDown={handlePopoverKeyDown}
            className="absolute left-0 right-0 top-[calc(100%+8px)] rounded-[16px] border border-[var(--border)] bg-[var(--raised)]/96 backdrop-blur-2xl shadow-[0_18px_46px_rgba(15,23,42,0.18)] overflow-hidden z-50"
          >
            <div className="px-3.5 py-2 border-b border-[var(--line)] flex items-center justify-between text-[12px] text-[var(--muted)]">
              <span role="status" aria-live="polite">
                {meetingSearchLoading
                  ? '正在检索本场会议…'
                  : meetingSearchResult
                    ? `找到 ${meetingSearchResult.segment_total} 条发言 · ${meetingSearchResult.question_total} 个问题`
                    : '输入关键词检索本场会议'}
              </span>
              <button
                id="search-library"
                type="button"
                onClick={() => {
                  onSearchOpenChange(false)
                  setCompactSearchOpen(false)
                  onOpenFullMeetingSearch()
                }}
                className="text-[var(--accent-ink)] hover:underline font-medium cursor-pointer"
              >
                查看本场全部结果
              </button>
            </div>
            <div className="max-h-[340px] overflow-y-auto vera-scroll p-2 space-y-1">
              {!meetingSearchLoading &&
                meetingSearchResult &&
                meetingSearchResult.segments.length === 0 &&
                meetingSearchResult.questions.length === 0 && (
                  <p className="py-6 text-center text-[13px] text-[var(--muted)]">
                    本场未找到匹配「{searchQuery.trim()}」的内容
                  </p>
                )}

              {meetingSearchResult?.questions.slice(0, 4).map((q) => (
                <button
                  key={q.id}
                  type="button"
                  data-search-hit="question"
                  onClick={() => {
                    onSearchOpenChange(false)
                    setCompactSearchOpen(false)
                    onSelectSearchQuestion(q.id)
                  }}
                  className="w-full text-left px-3 py-2 rounded-[10px] hover:bg-[var(--nav-hover)] focus:bg-[var(--nav-hover)] outline-none transition cursor-pointer"
                >
                  <div className="flex items-center justify-between gap-2 text-[12px] text-[var(--accent-ink)] font-medium">
                    <span>查证问题</span>
                    <span className="text-[var(--muted)]">{questionStateLabel(q.state)}</span>
                  </div>
                  <div className="text-[13px] text-[var(--text)] truncate mt-0.5">{q.title}</div>
                </button>
              ))}

              {meetingSearchResult?.segments.slice(0, 6).map((seg, idx) => {
                const segId = seg.segment_id || seg.id || String(idx)
                return (
                  <button
                    key={`${segId}-${idx}`}
                    type="button"
                    data-search-hit="segment"
                    onClick={() => {
                      onSearchOpenChange(false)
                      setCompactSearchOpen(false)
                      onSelectSearchSegment(segId)
                    }}
                    className="w-full text-left px-3 py-2 rounded-[10px] hover:bg-[var(--nav-hover)] focus:bg-[var(--nav-hover)] outline-none transition cursor-pointer"
                  >
                    <div className="flex items-center gap-2 text-[12px] text-[var(--muted)]">
                      <span className="mono-num">{formatShortClock(segmentTime(seg))}</span>
                      <span>{SPEECH_SOURCE_LABELS[seg.source] || seg.source}</span>
                    </div>
                    <div className="text-[13px] text-[var(--body-ink)] line-clamp-2 mt-0.5">
                      {seg.text}
                    </div>
                  </button>
                )
              })}
            </div>
          </div>
        )}
      </div>

      {/* Trailing controls — STRICT 40px uniform height & 10px (gap-2.5) spacing */}
      <div className="flex items-center justify-end gap-2.5 shrink-0">
        {/* Compact 40x40 search trigger below xl (< 1280px) so DataFlowCapsule never gets squeezed */}
        <button
          ref={searchTriggerRef}
          id="topbar-search-trigger"
          type="button"
          data-glass-host=""
          aria-expanded={compactSearchOpen}
          aria-controls="topbar-search-container"
          aria-label={
            compactSearchOpen
              ? '收起搜索框'
              : route === 'meeting'
                ? '打开本场搜索'
                : '打开会议或资料搜索'
          }
          title={route === 'meeting' ? '搜索本场发言或问题（⌘K）' : '搜索会议或资料（⌘K）'}
          onClick={() => {
            if (compactSearchOpen) {
              setCompactSearchOpen(false)
              onSearchOpenChange(false)
            } else {
              setCompactSearchOpen(true)
            }
          }}
          className="relative inline-flex xl:hidden h-10 w-10 shrink-0 cursor-pointer items-center justify-center rounded-full text-[var(--text)] outline-none select-none focus-visible:ring-2 focus-visible:ring-[var(--accent)]"
        >
          <GlassLayer
            material="clear"
            tint={controlTint}
            blur={6}
            backdrop="header"
            optics={TOPBAR_GLASS_OPTICS}
          />
          <Search
            className={`w-4 h-4 relative z-10 ${searchQuery.trim() ? 'text-[var(--accent-ink)]' : 'text-[var(--text)]'}`}
            strokeWidth={1.85}
          />
          {searchQuery.trim() && (
            <span
              className="absolute top-2 right-2 z-20 w-1.5 h-1.5 rounded-full bg-[var(--accent)]"
              aria-hidden="true"
            />
          )}
        </button>

        {onToggleDisplayShared && (
          <button
            id="btn-display-shared-toggle"
            type="button"
            data-glass-host=""
            aria-pressed={displayShared}
            aria-label={displayShared ? '当前为共享展示，点击切回私人视图' : '当前为私人视图，点击切换共享展示'}
            title={displayShared ? '共享展示中（私人历史已隐藏）' : '切至共享展示以隐藏私人历史'}
            onClick={onToggleDisplayShared}
            className={`inline-flex h-10 w-10 px-0 min-[1400px]:w-auto min-[1400px]:px-3 shrink-0 cursor-pointer items-center justify-center gap-1.5 rounded-full text-[12.5px] font-medium whitespace-nowrap outline-none select-none focus-visible:ring-2 focus-visible:ring-[var(--accent)] ${
              displayShared
                ? 'border border-[var(--warning-line)] bg-[var(--warning-bg)] text-[var(--warning)]'
                : 'text-[var(--text)]'
            }`}
          >
            {!displayShared && (
              <GlassLayer
                material="clear"
                tint={controlTint}
                blur={6}
                backdrop="header"
                optics={TOPBAR_GLASS_OPTICS}
              />
            )}
            {displayShared ? (
              <EyeOff className="w-3.5 h-3.5 relative z-10 shrink-0" strokeWidth={1.85} />
            ) : (
              <Eye className="w-3.5 h-3.5 relative z-10 shrink-0 text-[var(--muted)]" strokeWidth={1.85} />
            )}
            <span className="hidden min-[1400px]:inline relative z-10">
              {displayShared ? '共享展示中' : '私人视图'}
            </span>
          </button>
        )}

        {showUpdateBadge && (
          <button
            type="button"
            data-glass-host=""
            aria-label={
              updateInfo?.state === 'ready'
                ? '安装更新'
                : updateInfo?.state === 'downloading'
                  ? '下载更新中'
                  : '发现新版本'
            }
            title={
              updateInfo?.state === 'ready'
                ? '安装更新'
                : updateInfo?.state === 'downloading'
                  ? '下载更新中'
                  : '发现新版本'
            }
            onClick={onOpenUpdateSettings}
            className="inline-flex h-10 w-10 px-0 min-[1400px]:w-auto min-[1400px]:px-3.5 shrink-0 cursor-pointer items-center justify-center gap-1.5 rounded-full text-[12.5px] font-medium whitespace-nowrap text-[var(--accent-ink)] outline-none select-none focus-visible:ring-2 focus-visible:ring-[var(--accent)]"
          >
            <GlassLayer
              material="clear"
              tint={controlTint}
              blur={6}
              backdrop="header"
              optics={TOPBAR_GLASS_OPTICS}
            />
            <Download className="w-3.5 h-3.5 relative z-10 shrink-0" strokeWidth={1.9} />
            <span className="hidden min-[1400px]:inline relative z-10">
              {updateInfo?.state === 'ready'
                ? '安装更新'
                : updateInfo?.state === 'downloading'
                  ? '下载更新中'
                  : '发现新版本'}
            </span>
          </button>
        )}

        {/* Audio Monitor Liquid Glass Button + GlassCard Popover */}
        {(nativeState !== null || route === 'meeting') && (
          <div ref={audioBoxRef} className="relative">
            <button
              type="button"
              data-glass-host=""
              aria-label="收听音源与实时电平"
              title={audioLabel}
              aria-expanded={audioOpen}
              onClick={() => setAudioOpen((v) => !v)}
              className="inline-flex h-10 w-10 px-0 min-[1400px]:w-auto min-[1400px]:px-3.5 shrink-0 cursor-pointer items-center justify-center gap-2 rounded-full text-[12.5px] font-medium whitespace-nowrap text-[var(--text)] outline-none select-none focus-visible:ring-2 focus-visible:ring-[var(--accent)]"
            >
              <GlassLayer
                material="clear"
                tint={controlTint}
                blur={6}
                backdrop="header"
                optics={TOPBAR_GLASS_OPTICS}
              />
              {isListening && !changingDevice ? (
                <span
                  className="inline-flex items-end gap-[2px] h-3.5 w-3.5 justify-center relative z-10"
                  aria-hidden="true"
                >
                  <span className="w-[2.5px] h-full rounded-full bg-[var(--success)] eq-bar" />
                  <span className="w-[2.5px] h-full rounded-full bg-[var(--success)] eq-bar [animation-delay:180ms]" />
                  <span className="w-[2.5px] h-full rounded-full bg-[var(--success)] eq-bar [animation-delay:340ms]" />
                </span>
              ) : (
                <Mic className="w-4 h-4 text-[var(--muted)] relative z-10" strokeWidth={1.8} />
              )}
              <span className="hidden min-[1400px]:inline relative z-10">
                {audioLabel}
              </span>
            </button>

            {audioOpen && (
              <div className="absolute right-0 top-[calc(100%+10px)] z-50">
                <GlassCard
                  tint={0.92}
                  blur={20}
                  optics={POPOVER_GLASS_OPTICS}
                  className="w-[308px] max-w-[calc(100vw-2rem)] rounded-[18px] p-4 space-y-3.5 shadow-[0_18px_46px_rgba(15,23,42,0.18)]"
                >
                  <div className="flex items-center justify-between gap-2">
                    <div className="min-w-0">
                      <div className="text-[13.5px] font-semibold text-[var(--text)]">
                        本机收音监测
                      </div>
                      <div className="text-[12px] text-[var(--muted)] mt-0.5 truncate">
                        {nativeState?.status || '等待开始收听'}
                      </div>
                    </div>
                    {isListening && (
                      <span className="inline-flex items-center gap-1.5 text-[12px] font-medium text-[var(--success)] shrink-0">
                        <span className="w-1.5 h-1.5 rounded-full bg-[var(--success)] live-dot" />
                        正常输入
                      </span>
                    )}
                  </div>

                  {nativeState?.inputDevice && currentAudioSource !== 'system' && (
                    <p className="text-[12px] text-[var(--muted)] break-all">麦克风 · {nativeState.inputDevice}</p>
                  )}
                  {nativeState?.outputDevice && currentAudioSource !== 'microphone' && (
                    <p className="text-[12px] text-[var(--muted)] break-all">输出 · {nativeState.outputDevice}</p>
                  )}
                  <AudioLevelMeters fallbackLevels={nativeState?.sourceLevels} />

                  <div className="pt-2.5 border-t border-[var(--line)] space-y-1.5">
                    <label
                      htmlFor="topbar-audio-source"
                      className="block text-[12px] font-medium text-[var(--muted)]"
                    >
                      收听音源
                    </label>
                    <select
                      id="topbar-audio-source"
                      value={currentAudioSource}
                      disabled={nativeState ? !nativeState.canSelectSource : false}
                      onChange={(e) => onSelectAudioSource(e.target.value as AudioSourceKind)}
                      className="mac-select w-full"
                    >
                      <option value="system">电脑声音</option>
                      <option value="microphone">麦克风</option>
                      <option value="both">电脑声音＋麦克风</option>
                    </select>
                  </div>

                  {nativeState?.captureProblem && (
                    <div className="rounded-[12px] border border-[var(--warning-line)] bg-[var(--warning-bg)] px-3 py-2 text-[12px] text-[var(--warning)] space-y-1.5">
                      <p>{nativeState.captureProblem}</p>
                      <div className="flex gap-3">
                        <button
                          type="button"
                          onClick={() => postNative({ action: 'openMicrophoneSettings' })}
                          className="underline font-medium cursor-pointer"
                        >
                          麦克风权限
                        </button>
                        <button
                          type="button"
                          onClick={() => postNative({ action: 'openSystemAudioSettings' })}
                          className="underline font-medium cursor-pointer"
                        >
                          系统音频权限
                        </button>
                      </div>
                    </div>
                  )}
                </GlassCard>
              </div>
            )}
          </div>
        )}

        {/* Contextual View Mode: ONLY shown inside a Meeting Workspace (macOS HIG contextual toolbar) */}
        {route === 'meeting' && (
          <GlassTabs
            aria-label="界面布局"
            size="md"
            value={layout}
            onValueChange={(val) => onLayoutChange(val === 'b' ? 'b' : 'a')}
            className="vera-glass-tabs"
            highlightClassName="bg-white dark:bg-[#364156] shadow-[0_1px_2px_rgba(15,23,42,0.08)]"
            options={[
              { value: 'a', label: '静阅', icon: <Columns2 className="w-3.5 h-3.5" /> },
              { value: 'b', label: '全景', icon: <Columns3 className="w-3.5 h-3.5" /> },
            ]}
          />
        )}

        {/* Circular Theme Toggle: 40x40 matching exact TopBar GlassLayer optics */}
        <button
          type="button"
          data-glass-host=""
          onClick={onToggleTheme}
          aria-label={effectiveTheme === 'dark' ? '切换浅色外观' : '切换暗色外观'}
          title={effectiveTheme === 'dark' ? '切换浅色外观' : '切换暗色外观'}
          className="inline-flex h-10 w-10 shrink-0 cursor-pointer items-center justify-center rounded-full text-[var(--text)] outline-none select-none focus-visible:ring-2 focus-visible:ring-[var(--accent)]"
        >
          <GlassLayer
            material="clear"
            tint={controlTint}
            blur={6}
            backdrop="header"
            optics={TOPBAR_GLASS_OPTICS}
          />
          {effectiveTheme === 'dark' ? (
            <Sun className="w-4 h-4 relative z-10" strokeWidth={1.8} />
          ) : (
            <Moon className="w-4 h-4 relative z-10" strokeWidth={1.8} />
          )}
        </button>
      </div>
    </header>
  )
})
