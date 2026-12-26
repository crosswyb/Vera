import { useState } from 'react'
import {
  ArrowRight,
  ArrowUpDown,
  AudioWaveform,
  FileAudio2,
  MoreHorizontal,
  Pencil,
  Play,
  Plus,
  RefreshCw,
  Trash2,
} from 'lucide-react'
import { GlassTabs } from '../liquid-glass'
import {
  GlassDropdownMenu,
  GlassDropdownMenuContent,
  GlassDropdownMenuItem,
  GlassDropdownMenuTrigger,
} from '../liquid-glass/glass-dropdown-menu'
import type { MeetingRecord } from '../../lib/types'
import { formatTime, libraryCurrentMetaText, meetingDurationInfo } from '../../lib/format'
import { useLiveClockMs } from '../../hooks/useLiveClock'

export type MeetingListFilter = 'all' | 'active' | 'ended' | 'import'

export interface MeetingsViewProps {
  meetings: MeetingRecord[]
  deletionStatus?: MeetingRecord[]
  isOwner: boolean
  searchQuery: string
  refreshFailed: boolean
  effectiveTheme: 'light' | 'dark'
  serverOffsetMs: number
  nowMs?: number
  onRetryRefresh: () => void
  onOpenMeeting: (meetingId: string) => void
  onOpenNewMeeting: () => void
  onOpenImportAudio: () => void
  onTryDemo: () => void
  onOpenFirstSetup: () => void
  onRenameMeeting: (meeting: MeetingRecord) => void
  onDeleteMeeting: (meeting: MeetingRecord) => void
  onSaveDeletedOriginal?: (meetingId: string) => void
}

export function MeetingsView({
  meetings,
  deletionStatus = [],
  isOwner,
  searchQuery,
  refreshFailed,
  effectiveTheme,
  serverOffsetMs,
  nowMs,
  onRetryRefresh,
  onOpenMeeting,
  onOpenNewMeeting,
  onOpenImportAudio,
  onTryDemo,
  onOpenFirstSetup,
  onRenameMeeting,
  onDeleteMeeting,
  onSaveDeletedOriginal,
}: MeetingsViewProps) {
  const [filter, setFilter] = useState<MeetingListFilter>('all')
  const effectiveNowMs = useLiveClockMs(
    meetings.some((m) => m.state === 'active'),
    nowMs,
  )
  const [sortAsc, setSortAsc] = useState(false)

  const activeMeeting = meetings.find((m) => m.state === 'active') ?? null
  const activeCount = meetings.filter((m) => m.state === 'active').length
  const endedCount = meetings.filter((m) => m.state === 'ended').length
  const importCount = meetings.filter((m) => m.input_kind === 'audio_file').length
  const q = searchQuery.trim().toLowerCase()

  const filtered = meetings
    .filter((m) => {
      if (filter === 'active') return m.state === 'active'
      if (filter === 'ended') return m.state === 'ended'
      if (filter === 'import') return m.input_kind === 'audio_file'
      return true
    })
    .filter((m) => !q || m.title.toLowerCase().includes(q))
    .sort((a, b) => {
      const ta = a.updated_at ?? a.created_at ?? 0
      const tb = b.updated_at ?? b.created_at ?? 0
      return sortAsc ? ta - tb : tb - ta
    })

  return (
    <section
      id="library-view"
      aria-labelledby="library-title"
      className="h-full min-h-0 overflow-y-auto vera-scroll px-7 py-6 space-y-5 bg-[var(--settings-canvas)]"
    >
      {/* Heading */}
      <header className="flex flex-wrap items-end justify-between gap-4">
        <div>
          <h1 id="library-title" className="text-[22px] font-semibold text-[var(--text)]">
            全部会议
          </h1>
          <p className="text-[13px] text-[var(--muted)] mt-0.5">
            从一次会议开始，把讨论中的问题变成有依据的资料。
          </p>
        </div>
        <div className="flex items-center gap-2">
          <button
            type="button"
            onClick={onTryDemo}
            className="mac-btn-secondary"
          >
            <Play className="w-3.5 h-3.5" />
            <span>体验示例会议</span>
          </button>
          <button
            type="button"
            onClick={onOpenImportAudio}
            className="mac-btn-secondary"
          >
            <FileAudio2 className="w-3.5 h-3.5" />
            <span>导入音频</span>
          </button>
        </div>
      </header>

      {refreshFailed && (
        <div className="rounded-xl border border-[var(--warning-line)] bg-[var(--warning-bg)] px-4 py-2.5 flex items-center justify-between gap-3 text-[13px]">
          <span className="text-[var(--warning)]">会议列表未能更新，下方显示上次加载的内容。</span>
          <button
            type="button"
            onClick={onRetryRefresh}
            className="inline-flex items-center gap-1 font-medium text-[var(--accent-ink)] hover:underline"
          >
            <RefreshCw className="w-3.5 h-3.5" />
            重试更新
          </button>
        </div>
      )}

      {isOwner && deletionStatus.length > 0 && (
        <section aria-label="未完成的会议删除" className="rounded-xl border border-[var(--warning-line)] bg-[var(--warning-bg)] px-4 py-3 space-y-3">
          {deletionStatus.map((item) => (
            <div key={item.id} className="flex flex-wrap items-center justify-between gap-3 text-[13px]">
              <div>
                <p className="font-medium text-[var(--text)]">{item.title} · {formatTime(item.created_at)}</p>
                <p className="text-[var(--body-ink)]">
                  {item.state === 'delete_failed'
                    ? '会议内容已停止访问。检查本机目录权限或文件占用后，可重试清理剩余文件。'
                    : '会议内容已停止访问。正在清理本机文件。'}
                </p>
              </div>
              {item.state === 'delete_failed' && (
                <div className="flex items-center gap-2">
                  {onSaveDeletedOriginal && (
                    <button type="button" className="mac-btn-secondary" onClick={() => onSaveDeletedOriginal(item.id)}>
                      另存原始录音…
                    </button>
                  )}
                  <button type="button" className="mac-btn-secondary" onClick={() => onDeleteMeeting(item)}>
                    重试删除
                  </button>
                </div>
              )}
            </div>
          ))}
        </section>
      )}

      {/* Active meeting spotlight */}
      {activeMeeting && (
        <section
          aria-label="进行中的会议"
          className="rounded-[14px] border border-[var(--success-line)] bg-[var(--success-bg)] px-5 py-4 flex flex-wrap items-center justify-between gap-4"
        >
          <div className="flex items-center gap-3.5 min-w-0">
            <span className="w-10 h-10 rounded-[12px] bg-[var(--raised)] border border-[var(--success-line)] text-[var(--success)] flex items-center justify-center shrink-0">
              <AudioWaveform className="w-5 h-5" />
            </span>
            <div className="min-w-0">
              <div className="flex items-center gap-2 text-[11.5px] font-medium text-[var(--success)]">
                <span className="w-1.5 h-1.5 rounded-full bg-[var(--success)] live-dot" />
                进行中
              </div>
              <h2 className="text-[15.5px] font-semibold text-[var(--text)] truncate">
                {activeMeeting.title}
              </h2>
              <p className="text-[12.5px] text-[var(--body-ink)] mono-num">
                {libraryCurrentMetaText(activeMeeting, serverOffsetMs, effectiveNowMs)}
              </p>
            </div>
          </div>
          <button
            type="button"
            onClick={() => onOpenMeeting(activeMeeting.id)}
            className="mac-btn-primary"
          >
            <span>回到会议</span>
            <ArrowRight className="w-4 h-4" />
          </button>
        </section>
      )}

      {/* Filters & sort */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <GlassTabs
          key={`meetings-filter-${effectiveTheme}-${meetings.length}`}
          aria-label="按会议筛选"
          size="sm"
          value={filter}
          onValueChange={(v) => setFilter(v)}
          className="vera-glass-tabs"
          highlightClassName="bg-white dark:bg-[#364156] shadow-[0_1px_2px_rgba(15,23,42,0.08)]"
          options={[
            { value: 'all' as MeetingListFilter, label: `全部 ${meetings.length}` },
            { value: 'active' as MeetingListFilter, label: `进行中 ${activeCount}` },
            { value: 'ended' as MeetingListFilter, label: `已结束 ${endedCount}` },
            { value: 'import' as MeetingListFilter, label: `音频导入 ${importCount}` },
          ]}
        />

        <button
          id="library-sort"
          type="button"
          onClick={() => setSortAsc((v) => !v)}
          className="mac-btn-secondary !h-[32px] !px-3 text-[12.5px]"
        >
          <ArrowUpDown className="w-3.5 h-3.5" />
          {sortAsc ? '最早更新 ↑' : '最近更新 ↓'}
        </button>
      </div>

      {/* Table or Empty state */}
      {meetings.length === 0 ? (
        <div className="rounded-[16px] border border-[var(--line)] bg-[var(--raised)] shadow-[0_1px_2px_rgba(15,23,42,0.035)] py-16 px-6 text-center space-y-3">
          <h2 className="text-[16px] font-semibold text-[var(--text)]">还没有会议</h2>
          <p className="text-[13px] text-[var(--muted)]">
            点击「开始会议」，收听电脑声音并实时转写。
          </p>
          <div className="flex items-center justify-center gap-2.5 pt-2">
            <button
              type="button"
              onClick={onOpenFirstSetup}
              className="mac-btn-secondary"
            >
              首次设置
            </button>
            <button
              type="button"
              onClick={onOpenNewMeeting}
              className="mac-btn-primary"
            >
              <Plus className="w-4 h-4" />
              <span>开始第一场会议</span>
            </button>
          </div>
        </div>
      ) : filtered.length === 0 ? (
        <div className="rounded-[14px] border border-[var(--line)] bg-[var(--raised)] py-12 text-center text-[13px] text-[var(--muted)]">
          当前筛选条件下没有匹配的会议。
        </div>
      ) : (
        <div className="rounded-[14px] border border-[var(--line)] bg-[var(--raised)] overflow-hidden">
          <div className="grid grid-cols-[minmax(0,1fr)_128px_132px_112px_132px_48px] gap-3 px-4 py-2.5 border-b border-[var(--line)] bg-[var(--panel)]/65 text-[12px] font-medium text-[var(--muted)]">
            <span>会议名称</span>
            <span>状态</span>
            <span>时长</span>
            <span>文件 / 问题</span>
            <span>最近更新</span>
            <span className="text-right">{isOwner ? '操作' : ''}</span>
          </div>
          <div role="list" className="divide-y divide-[var(--line)]">
            {filtered.map((m) => {
              const dur = meetingDurationInfo(m, serverOffsetMs, effectiveNowMs)
              const isLive = m.state === 'active'
              return (
                <div
                  key={m.id}
                  role="listitem"
                  className="grid grid-cols-[minmax(0,1fr)_128px_132px_112px_132px_48px] gap-3 items-center px-4 py-3 hover:bg-[var(--panel)]/70 transition-colors duration-150"
                >
                  <button
                    type="button"
                    onClick={() => onOpenMeeting(m.id)}
                    className="min-w-0 text-left group cursor-pointer"
                  >
                    <div className="flex items-center gap-2">
                      <span className="text-[14px] font-medium text-[var(--text)] group-hover:text-[var(--accent-ink)] truncate transition-colors">
                        {m.title}
                      </span>
                      {m.data_scope === 'synthetic' && (
                        <span className="rounded-[6px] bg-[var(--panel)] border border-[var(--line)] px-2 py-0.5 text-[12px] text-[var(--muted)] shrink-0">
                          示例
                        </span>
                      )}
                      {m.input_kind === 'audio_file' && (
                        <span className="rounded-[6px] bg-[var(--panel)] border border-[var(--line)] px-2 py-0.5 text-[12px] text-[var(--muted)] shrink-0">
                          音频导入
                        </span>
                      )}
                    </div>
                  </button>

                  <div className="flex items-center gap-1.5 text-[12.5px]">
                    <span
                      className={`w-2 h-2 rounded-full shrink-0 ${
                        isLive
                          ? 'bg-[var(--success)] live-dot'
                          : 'bg-[var(--muted)]/40'
                      }`}
                    />
                    <span className={isLive ? 'text-[var(--success)] font-medium' : 'text-[var(--muted)]'}>
                      {isLive ? '进行中' : '已结束'}
                    </span>
                  </div>

                  <div
                    data-live-duration-id={dur?.live ? m.id : undefined}
                    className={`text-[12.5px] mono-num ${
                      dur?.live ? 'text-[var(--success)] font-medium' : 'text-[var(--body-ink)]'
                    }`}
                  >
                    {dur ? dur.label : '—'}
                  </div>

                  <div className="text-[12.5px] text-[var(--muted)] mono-num">
                    {m.file_count ?? m.document_count ?? 0} 份 · {m.question_count ?? 0} 问
                  </div>

                  <div className="text-[12px] text-[var(--muted)] mono-num">
                    {formatTime(m.updated_at ?? m.created_at)}
                  </div>

                  <div className="flex justify-end">
                    {isOwner && (
                      <GlassDropdownMenu>
                        <GlassDropdownMenuTrigger asChild>
                          <button
                            type="button"
                            aria-label={`更多操作：${m.title}`}
                            className="w-7 h-7 rounded-lg flex items-center justify-center text-[var(--muted)] hover:text-[var(--text)] hover:bg-[var(--hover)] transition"
                          >
                            <MoreHorizontal className="w-4 h-4" />
                          </button>
                        </GlassDropdownMenuTrigger>
                        <GlassDropdownMenuContent align="end" sideOffset={6}>
                          <GlassDropdownMenuItem onSelect={() => onRenameMeeting(m)}>
                            <Pencil className="w-3.5 h-3.5 mr-2" />
                            重命名
                          </GlassDropdownMenuItem>
                          <GlassDropdownMenuItem
                            onSelect={() => onDeleteMeeting(m)}
                            className="text-[var(--danger)]"
                          >
                            <Trash2 className="w-3.5 h-3.5 mr-2" />
                            删除会议…
                          </GlassDropdownMenuItem>
                        </GlassDropdownMenuContent>
                      </GlassDropdownMenu>
                    )}
                  </div>
                </div>
              )
            })}
          </div>
        </div>
      )}
    </section>
  )
}
