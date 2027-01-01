import { memo, useMemo, type ReactNode } from 'react'
import {
  AudioWaveform,
  BookOpen,
  CalendarDays,
  ChevronRight,
  FileAudio2,
  HelpCircle,
  PanelLeftClose,
  PanelLeftOpen,
  Plus,
  Radio,
  Settings,
  SlidersHorizontal,
} from 'lucide-react'
import type { MeetingRecord, NativeState, RouteKind } from '../../lib/types'
import { formatDurationCompactZh, meetingClock, meetingDurationInfo } from '../../lib/format'
import { useLiveClock } from '../../hooks/useLiveClock'

export interface SidebarProps {
  collapsed: boolean
  onToggleCollapsed: () => void
  route: RouteKind
  activeMeetingId: string
  isOwner: boolean
  appVersion: string
  meetings: MeetingRecord[]
  recentIds: string[]
  nativeState: NativeState | null
  serverOffsetMs: number
  nowMs?: number
  onNavigate: (route: RouteKind, meetingId?: string) => void
  onOpenNewMeeting: () => void
  onCustomizeNewMeeting?: () => void
  directStartSummary?: string | null
  directStartBusy?: boolean
  onOpenImportAudio: () => void
  displayShared?: boolean
}

const SidebarLiveStatus = memo(function SidebarLiveStatus({
  meeting,
  isCapturingLive,
  serverOffsetMs,
  nowMs,
}: {
  meeting: MeetingRecord
  isCapturingLive: boolean
  serverOffsetMs: number
  nowMs?: number
}) {
  const liveNowMs = useLiveClock(
    meeting.state === 'active' && meeting.input_kind !== 'audio_file',
    nowMs,
  )
  const liveDuration = meetingDurationInfo(meeting, serverOffsetMs, liveNowMs)
  const liveStatusText = liveDuration
    ? isCapturingLive && liveDuration.seconds !== null
      ? `收音中 · ${meetingClock(liveDuration.seconds)}`
      : liveDuration.label
    : isCapturingLive
      ? '收音中'
      : '进行中'
  return (
    <div className="text-[12px] font-medium text-[var(--success)] tabular leading-tight mt-0.5 truncate">
      {liveStatusText}
    </div>
  )
})

const SidebarRecentDuration = memo(function SidebarRecentDuration({
  meeting,
  isSelected,
  serverOffsetMs,
  nowMs,
}: {
  meeting: MeetingRecord
  isSelected: boolean
  serverOffsetMs: number
  nowMs?: number
}) {
  const liveNowMs = useLiveClock(
    meeting.state === 'active' && meeting.input_kind !== 'audio_file',
    nowMs,
  )
  const dur = meetingDurationInfo(meeting, serverOffsetMs, liveNowMs)
  const compactDur = formatDurationCompactZh(dur?.seconds)
  if (!compactDur) return null
  return (
    <span
      className={`text-[12px] tabular shrink-0 ${
        isSelected ? 'text-[var(--accent-ink)]' : 'text-[var(--muted)]'
      }`}
    >
      {compactDur}
    </span>
  )
})

interface NavRowProps {
  id?: string
  active?: boolean
  collapsed: boolean
  icon: ReactNode
  label: string
  trailing?: ReactNode
  onClick: () => void
  title?: string
}

/**
 * macOS 26 Tahoe Sidebar Row:
 * - Borderless translucent accent fill for active state (no hard 1px web-form border).
 * - Fixed 18px icon column so EVERY icon across actions/workspace/recent/footer shares one exact axis.
 */
function NavRow({ id, active = false, collapsed, icon, label, trailing, onClick, title }: NavRowProps) {
  return (
    <button
      id={id}
      type="button"
      onClick={onClick}
      aria-current={active ? 'page' : undefined}
      data-active={active ? 'true' : undefined}
      title={title ?? label}
      className={`group w-full flex items-center h-8 rounded-[8px] text-[13px] transition-[background-color,color] duration-150 cursor-pointer select-none outline-none focus-visible:ring-2 focus-visible:ring-[var(--accent)] ${
        collapsed ? 'justify-center px-0' : 'gap-2.5 px-2.5'
      } ${
        active
          ? 'bg-[var(--accent-soft)] text-[var(--accent-ink)] font-medium'
          : 'bg-transparent text-[var(--body-ink)] font-normal hover:bg-[var(--nav-hover)] hover:text-[var(--text)]'
      }`}
    >
      <span
        className={`w-[18px] h-[18px] flex items-center justify-center shrink-0 transition-colors duration-150 ${
          active ? 'text-[var(--accent)]' : 'text-[var(--muted)] group-hover:text-[var(--body-ink)]'
        }`}
      >
        {icon}
      </span>
      {!collapsed && <span className="truncate flex-1 text-left leading-none">{label}</span>}
      {!collapsed && trailing}
    </button>
  )
}

export const Sidebar = memo(function Sidebar({
  collapsed,
  onToggleCollapsed,
  route,
  activeMeetingId,
  isOwner,
  appVersion,
  meetings,
  recentIds,
  nativeState,
  serverOffsetMs,
  nowMs,
  onNavigate,
  onOpenNewMeeting,
  onCustomizeNewMeeting,
  directStartSummary = null,
  directStartBusy = false,
  onOpenImportAudio,
  displayShared = false,
}: SidebarProps) {
  const { liveMeeting, bgMeeting, fallbackRecent } = useMemo(() => {
    const byId = new Map<string, MeetingRecord>()
    let firstActive: MeetingRecord | null = null
    let boundActive: MeetingRecord | null = null
    const nativeMid = nativeState?.meetingId
    for (let i = 0; i < meetings.length; i++) {
      const m = meetings[i]
      byId.set(m.id, m)
      if (m.state === 'active') {
        if (!firstActive) firstActive = m
        if (nativeMid && m.id === nativeMid) boundActive = m
      }
    }
    const live = boundActive ?? firstActive
    const bgMid = nativeState?.backgroundRecording?.meetingId
    const bg = bgMid ? byId.get(bgMid) ?? null : null

    const recent: MeetingRecord[] = []
    for (let i = 0; i < recentIds.length && recent.length < 4; i++) {
      const m = byId.get(recentIds[i])
      if (m && m.id !== live?.id) recent.push(m)
    }
    if (recent.length === 0) {
      for (let i = 0; i < meetings.length && recent.length < 4; i++) {
        const m = meetings[i]
        if (m.id !== live?.id) recent.push(m)
      }
    }
    return { liveMeeting: live, bgMeeting: bg, fallbackRecent: recent }
  }, [meetings, recentIds, nativeState?.meetingId, nativeState?.backgroundRecording?.meetingId])

  const bgRec = nativeState?.backgroundRecording
  const showSeparateBgBanner = Boolean(
    bgRec &&
      !(route === 'meeting' && bgRec.meetingId === activeMeetingId) &&
      bgRec.meetingId !== liveMeeting?.id,
  )

  const isLiveSelected = Boolean(liveMeeting && route === 'meeting' && activeMeetingId === liveMeeting.id)
  const isCapturingLive = Boolean(
    liveMeeting &&
      nativeState?.captureState === 'listening' &&
      (!nativeState.meetingId || nativeState.meetingId === liveMeeting.id),
  )

  return (
    <aside
      id="app-navigation"
      aria-label="主导航"
      data-active-route={route}
      className={`shrink-0 h-full flex flex-col rounded-[16px] bg-[var(--sidebar)] backdrop-blur-xl border border-[var(--line)] transition-[width] duration-200 select-none overflow-hidden ${
        collapsed ? 'w-[64px]' : 'w-[248px]'
      }`}
    >
      {/* Brand header — quiet monochrome mark + crisp two-line lockup */}
      <div
        className={`h-[56px] flex items-center shrink-0 ${
          collapsed ? 'justify-center px-2' : 'justify-between px-3.5'
        }`}
      >
        {!collapsed && (
          <button
            type="button"
            onClick={() => onNavigate('meetings')}
            className="flex items-center gap-2.5 min-w-0 text-left cursor-pointer group outline-none rounded-lg focus-visible:ring-2 focus-visible:ring-[var(--accent)]"
            title="返回全部会议"
          >
            <span className="w-8 h-8 rounded-[8px] bg-[var(--panel)] border border-[var(--line)] text-[var(--text)] flex items-center justify-center shrink-0">
              <AudioWaveform className="w-4 h-4" strokeWidth={1.7} />
            </span>
            <span className="min-w-0 flex flex-col">
              <span className="text-[14px] font-semibold text-[var(--text)] leading-[1.25] truncate">
                真实交互
              </span>
              {appVersion && (
                <span className="text-[12px] font-normal text-[var(--muted)] tabular leading-[1.2] mt-0.5 truncate">
                  {appVersion}
                </span>
              )}
            </span>
          </button>
        )}
        <button
          id="rail-toggle"
          type="button"
          onClick={onToggleCollapsed}
          aria-label={collapsed ? '展开侧栏' : '收起侧栏'}
          title={collapsed ? '展开侧栏' : '收起侧栏'}
          className="w-8 h-8 rounded-[8px] flex items-center justify-center text-[var(--muted)] hover:text-[var(--text)] hover:bg-[var(--nav-hover)] transition-colors duration-150 cursor-pointer shrink-0 outline-none focus-visible:ring-2 focus-visible:ring-[var(--accent)]"
        >
          {collapsed ? (
            <PanelLeftOpen className="w-4 h-4" strokeWidth={1.65} />
          ) : (
            <PanelLeftClose className="w-4 h-4" strokeWidth={1.65} />
          )}
        </button>
      </div>

      {/* Primary action (40px Tier M) + quick entries (32px Tier S) */}
      <div className="px-3 pb-2 space-y-1 shrink-0">
        <div className={collapsed ? 'flex flex-col items-center gap-1 pb-1.5' : 'space-y-1 pb-1.5'}>
          <div className={collapsed ? 'flex justify-center' : 'flex items-center gap-1.5'}>
            <button
              type="button"
              aria-label="开始会议"
              title={directStartSummary ? `开始会议（${directStartSummary}）` : '开始会议'}
              disabled={directStartBusy}
              onClick={onOpenNewMeeting}
              className={`mac-btn-primary mac-btn-lg ${
                collapsed ? 'w-10 !px-0' : 'flex-1 min-w-0'
              }`}
            >
              <Plus className="w-4 h-4 shrink-0" strokeWidth={1.9} />
              {!collapsed && <span>{directStartBusy ? '创建中…' : '开始会议'}</span>}
            </button>
            {!collapsed && directStartSummary && onCustomizeNewMeeting && (
              <button
                type="button"
                aria-label="开录前调整"
                title="开录前调整会议名称、音源或本场模式"
                disabled={directStartBusy}
                onClick={onCustomizeNewMeeting}
                className="mac-btn-secondary !h-10 !w-10 !p-0 shrink-0 flex items-center justify-center"
              >
                <SlidersHorizontal className="w-4 h-4" strokeWidth={1.7} />
              </button>
            )}
          </div>
          {collapsed && directStartSummary && onCustomizeNewMeeting && (
            <button
              type="button"
              aria-label="开录前调整"
              title={`开录前调整（当前常用：${directStartSummary}）`}
              disabled={directStartBusy}
              onClick={onCustomizeNewMeeting}
              className="mac-btn-secondary !h-7 !w-10 !p-0 shrink-0 flex items-center justify-center"
            >
              <SlidersHorizontal className="w-3.5 h-3.5" strokeWidth={1.7} />
            </button>
          )}
          {!collapsed && directStartSummary && (
            <p className="px-1 text-[11.5px] leading-snug text-[var(--muted)] truncate" title={directStartSummary}>
              {directStartSummary}
            </p>
          )}
        </div>

        <NavRow
          id="import-audio"
          collapsed={collapsed}
          icon={<FileAudio2 className="w-4 h-4" strokeWidth={1.7} />}
          label="导入音频"
          onClick={onOpenImportAudio}
        />

        {isOwner && (
          <NavRow
            active={route === 'vera'}
            collapsed={collapsed}
            icon={
              <img
                src="/static/vera-icon.png"
                alt=""
                className="w-[16px] h-[16px] rounded-[4px] object-cover"
              />
            }
            label="Vera"
            title="Vera 对话"
            onClick={() => onNavigate('vera')}
          />
        )}
      </div>

      {/* Scrollable workspace navigation (24px inter-group gap, 2px intra-group gap, 12px section captions) */}
      <div className="flex-1 min-h-0 overflow-y-auto vera-scroll px-3 pb-3">
        {/* Workspace section */}
        <div className="pt-4">
          {!collapsed && (
            <div className="px-2.5 pb-2 text-[12px] font-medium text-[var(--muted)]">
              工作区
            </div>
          )}
          <nav className="space-y-0.5" aria-label="工作区">
            <NavRow
              active={route === 'meetings'}
              collapsed={collapsed}
              icon={<CalendarDays className="w-4 h-4" strokeWidth={1.7} />}
              label="全部会议"
              onClick={() => onNavigate('meetings')}
            />
            <NavRow
              active={route === 'materials'}
              collapsed={collapsed}
              icon={<BookOpen className="w-4 h-4" strokeWidth={1.7} />}
              label="全部资料"
              onClick={() => onNavigate('materials')}
            />
          </nav>
        </div>

        {/* Live meeting section */}
        {liveMeeting && (
          <div className="pt-6">
            {!collapsed && (
              <div className="px-2.5 pb-2 text-[12px] font-medium text-[var(--muted)]">
                当前会议
              </div>
            )}
            <button
              type="button"
              onClick={() => onNavigate('meeting', liveMeeting.id)}
              title={displayShared ? '当前进行中的会议' : liveMeeting.title}
              aria-current={isLiveSelected ? 'page' : undefined}
              className={`w-full flex items-center rounded-[10px] text-left cursor-pointer transition-[background-color,color] duration-150 outline-none focus-visible:ring-2 focus-visible:ring-[var(--accent)] ${
                collapsed ? 'justify-center px-0 py-2' : 'gap-2.5 px-2.5 py-2'
              } ${
                isLiveSelected
                  ? 'bg-[var(--accent-soft)]'
                  : 'bg-[var(--success-bg)] hover:brightness-[0.98]'
              }`}
            >
              <span className="w-[18px] h-[18px] flex items-center justify-center shrink-0">
                <span className="w-2 h-2 rounded-full bg-[var(--success)] live-dot" />
              </span>
              {!collapsed && (
                <>
                  <div className="min-w-0 flex-1">
                    <div
                      className={`text-[13px] font-medium leading-tight truncate ${
                        isLiveSelected ? 'text-[var(--accent-ink)]' : 'text-[var(--text)]'
                      }`}
                    >
                      {displayShared ? '当前进行中的会议' : liveMeeting.title}
                    </div>
                    <SidebarLiveStatus
                      meeting={liveMeeting}
                      isCapturingLive={isCapturingLive}
                      serverOffsetMs={serverOffsetMs}
                      nowMs={nowMs}
                    />
                  </div>
                  <ChevronRight
                    className={`w-3.5 h-3.5 shrink-0 ${
                      isLiveSelected ? 'text-[var(--accent)]' : 'text-[var(--muted)]'
                    }`}
                  />
                </>
              )}
            </button>
          </div>
        )}

        {/* Background recording banner (when recording a meeting other than liveMeeting) */}
        {showSeparateBgBanner && bgRec && (
          <div className="pt-5">
            {!collapsed && (
              <div className="px-2.5 pb-2 text-[12px] font-medium text-[var(--record)]">
                后台录音
              </div>
            )}
            <button
              type="button"
              onClick={() => onNavigate('meeting', bgRec.meetingId)}
              title={displayShared ? '正在后台录音' : bgMeeting?.title || '回到录音会议'}
              className={`w-full flex items-center rounded-[10px] border border-[var(--danger-line)] bg-[var(--danger-bg)] text-left cursor-pointer transition-colors duration-150 outline-none focus-visible:ring-2 focus-visible:ring-[var(--accent)] ${
                collapsed ? 'justify-center px-0 py-2' : 'gap-2.5 px-2.5 py-2'
              }`}
            >
              <span className="w-[18px] h-[18px] flex items-center justify-center shrink-0">
                <Radio className="w-3.5 h-3.5 text-[var(--record)]" strokeWidth={1.7} />
              </span>
              {!collapsed && (
                <div className="min-w-0 flex-1">
                  <div className="text-[13px] font-medium text-[var(--text)] leading-tight truncate">
                    {displayShared ? '正在后台录音' : bgMeeting?.title || '正在后台录音'}
                  </div>
                  <div className="text-[12px] text-[var(--danger)] tabular leading-tight mt-0.5 truncate">
                    {bgRec.status} · {bgRec.elapsed}
                  </div>
                </div>
              )}
            </button>
          </div>
        )}

        {/* Recent meetings — unified all-Chinese compact durations */}
        {!collapsed && fallbackRecent.length > 0 && (
          <div className="pt-6">
            <div className="px-2.5 pb-2 text-[12px] font-medium text-[var(--muted)]">
              最近打开
            </div>
            <div className="space-y-0.5">
              {fallbackRecent.map((m, idx) => {
                const isSelected = route === 'meeting' && activeMeetingId === m.id
                const rowLabel = displayShared ? `最近会议 ${idx + 1}` : m.title
                return (
                  <NavRow
                    key={m.id}
                    active={isSelected}
                    collapsed={false}
                    icon={<AudioWaveform className="w-4 h-4" strokeWidth={1.6} />}
                    label={rowLabel}
                    title={rowLabel}
                    trailing={
                      <SidebarRecentDuration
                        meeting={m}
                        isSelected={isSelected}
                        serverOffsetMs={serverOffsetMs}
                        nowMs={nowMs}
                      />
                    }
                    onClick={() => onNavigate('meeting', m.id)}
                  />
                )
              })}
            </div>
          </div>
        )}
      </div>

      {/* Bottom utility navigation — generous bottom margin */}
      <nav
        aria-label="辅助导航"
        className="px-2.5 pt-2.5 pb-3.5 border-t border-[var(--line)] space-y-0.5 shrink-0"
      >
        <NavRow
          active={route === 'guide'}
          collapsed={collapsed}
          icon={<HelpCircle className="w-4 h-4" strokeWidth={1.7} />}
          label="如何使用"
          onClick={() => onNavigate('guide')}
        />
        <NavRow
          active={route === 'settings'}
          collapsed={collapsed}
          icon={<Settings className="w-4 h-4" strokeWidth={1.7} />}
          label="设置"
          onClick={() => onNavigate('settings')}
        />
      </nav>
    </aside>
  )
})
