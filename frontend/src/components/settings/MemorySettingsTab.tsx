import React, { memo, useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react'
import { ArrowLeft, Check, ChevronRight, Pause, Pencil, Play, Plus, RefreshCw, RotateCcw, Square, Trash2 } from 'lucide-react'
import { Switch } from '../liquid-glass/controls/Switch'
import { LazyDetails } from '../common/LazyDetails'
import { createDraft } from '../../lib/viewDraft'
import { useVirtualWindow } from '../../hooks/useVirtualWindow'
import type { BusinessMemoryEntry, BusinessMemorySnapshot } from '../../lib/types'
import { formatTime } from '../../lib/format'
import {
  collectCuratedMemoryHotwordSuggestions,
  extractDraftHotwordCandidates,
} from '../../lib/memoryHotwords'
import { MAX_CUSTOM_HOTWORDS } from './AudioSettingsTab'
import { MeetingLearning } from '../meeting/MeetingLearning'
import { BusinessMemoryConfirmDialog, type MemoryConfirmMode } from '../dialogs/BusinessMemoryConfirmDialog'

const EMPTY_MEMORY_SOURCES: NonNullable<BusinessMemorySnapshot['sources']> = []

const MemorySourceMeetingSelect = memo(function MemorySourceMeetingSelect({
  sources,
  value,
  onChange,
}: {
  sources: NonNullable<BusinessMemorySnapshot['sources']>
  value: string
  onChange: (meetingId: string) => void
}) {
  return (
    <select
      value={value}
      onChange={(e) => onChange(e.target.value)}
      className="vera-select"
    >
      <option value="">全部来源会议</option>
      {sources.map((src) => (
        <option key={src.meeting_id} value={src.meeting_id}>
          {src.title}
        </option>
      ))}
    </select>
  )
})

type MemoryEntryKind = 'term' | 'rule' | 'verification'

interface MemoryEditDraft {
  id: string
  version: number
  pinned: boolean
  kind: MemoryEntryKind
  subject: string
  key: string
  scope: string
  aliasesText: string
  effective_on: string
  text: string
}

type ManualDraft = Omit<MemoryEditDraft, 'id' | 'version' | 'pinned'>

const EMPTY_MANUAL_DRAFT: ManualDraft = {
  kind: 'term', subject: '', key: '', scope: '', aliasesText: '', effective_on: '', text: '',
}

function createSettingsDrafts() {
  return {
    manual: createDraft(EMPTY_MANUAL_DRAFT),
    exclusions: createDraft({ filter: '', status: 'all' as 'all' | 'included' | 'excluded' }),
    history: createDraft({ filter: '', status: 'all' as 'all' | 'allowed' | 'excluded' | 'ask' }),
  }
}

type SettingsDrafts = ReturnType<typeof createSettingsDrafts>

const MEMORY_KIND_LABELS: Record<string, string> = {
  term: '术语',
  rule: '业务口径',
  verification: '查证依据',
}

const LEARNING_JOB_STATUS_LABELS: Record<string, string> = {
  queued: '排队中',
  running: '正在学习',
  processing: '正在整理',
  paused: '已暂停',
  failed: '学习未完成',
  partial: '部分完成',
  interrupted: '已中断',
  done: '已完成',
  completed: '已完成',
  cancelled: '已停止',
  stopped: '已停止',
}

function formatLearningJobStatus(status?: string): string {
  if (!status) return '处理中'
  return LEARNING_JOB_STATUS_LABELS[status] || '处理中'
}

const LEARNING_ERROR_LABELS: Record<string, string> = {
  stopped: '已停止',
  interrupted: '学习中断',
  collection_limit: '已达到学习内容采集上限',
  outcome_unknown: '学习结果待确认',
  request_failed: '模型请求失败',
  timeout: '模型响应超时',
  retry_authorization_changed: '重试已停止，需重新核对授权',
}

function formatLearningError(error: string): string {
  if (LEARNING_ERROR_LABELS[error]) return LEARNING_ERROR_LABELS[error]
  return /^[a-z][a-z0-9_.-]*$/i.test(error) ? '学习任务异常' : error
}

function canResumePausedJob(
  job: { paused_by_user?: boolean } | undefined | null,
  snapshot: BusinessMemorySnapshot | null,
): boolean {
  if (!job || !snapshot?.enabled) return false
  // Manual history jobs can resume without opting into automatic learning.
  if (typeof job.paused_by_user === 'boolean') return job.paused_by_user
  return snapshot.learning_consent !== false && Boolean(snapshot.learning_paused)
}

interface NormalizedMemorySource {
  meeting_id: string
  title: string
  segment_id?: string
  summary_anchor?: string
}

function getEntrySources(
  entry: BusinessMemoryEntry,
  meetingTitles?: Map<string, string>,
): NormalizedMemorySource[] {
  const out: NormalizedMemorySource[] = []
  const seen = new Set<string>()
  const push = (
    meetingId?: string | null,
    title?: string | null,
    segmentId?: string | null,
    summaryAnchor?: string | null,
  ) => {
    if (!meetingId) return
    const key = `${meetingId}|${segmentId || ''}|${summaryAnchor || ''}`
    if (seen.has(key)) return
    seen.add(key)
    out.push({
      meeting_id: meetingId,
      title: (title && title.trim()) || meetingTitles?.get(meetingId) || meetingId,
      segment_id: segmentId || undefined,
      summary_anchor: summaryAnchor || undefined,
    })
  }
  for (const src of entry.sources ?? []) {
    push(src.meeting_id, src.title || src.meeting_title, src.segment_id, src.summary_anchor)
  }
  if (out.length === 0) {
    push(
      entry.source_meeting_id || entry.meeting_id,
      entry.source_meeting_title,
      entry.source_segment_id,
      entry.source_anchor,
    )
  }
  return out
}

function normalizeEntryKind(kind?: string): MemoryEntryKind {
  if (kind === 'rule' || kind === 'verification') return kind
  return 'term'
}

function parseAliasesInput(raw: string): string[] {
  return Array.from(
    new Set(
      raw
        .split(/[,，、]/)
        .map((s) => s.trim())
        .filter(Boolean),
    ),
  )
}

function createDraftFromEntry(entry: BusinessMemoryEntry): MemoryEditDraft {
  return {
    id: entry.id,
    version: entry.version ?? 1,
    pinned: Boolean(entry.pinned),
    kind: normalizeEntryKind(entry.kind),
    subject: entry.subject ?? '',
    key: entry.key ?? '',
    scope: entry.scope ?? '',
    aliasesText: (entry.aliases ?? []).join('，'),
    effective_on: entry.effective_on ?? '',
    text: entry.text ?? '',
  }
}

function getChangedMemoryFields(entry: BusinessMemoryEntry, draft: MemoryEditDraft): string[] {
  const changed: string[] = []
  if (normalizeEntryKind(entry.kind) !== draft.kind) changed.push('分类')
  if ((entry.subject ?? '').trim() !== draft.subject.trim()) changed.push('对象')
  if ((entry.key ?? '').trim() !== draft.key.trim()) changed.push('名称')
  if ((entry.scope ?? '').trim() !== draft.scope.trim()) changed.push('适用范围')
  const origAliases = parseAliasesInput((entry.aliases ?? []).join(','))
  const nextAliases = parseAliasesInput(draft.aliasesText)
  if (origAliases.length !== nextAliases.length || origAliases.some((a, i) => a !== nextAliases[i])) {
    changed.push('别名')
  }
  if ((entry.effective_on ?? '').trim() !== draft.effective_on.trim()) changed.push('生效日期')
  if ((entry.text ?? '').trim() !== draft.text.trim()) changed.push('内容')
  return changed
}

function validateMemoryDraft(draft: {
  subject: string
  key: string
  scope: string
  aliasesText: string
  effective_on: string
  text: string
}): string | null {
  const subject = draft.subject.trim()
  const key = draft.key.trim()
  const text = draft.text.trim()
  const scope = draft.scope.trim()
  const effectiveOn = draft.effective_on.trim()
  const aliases = parseAliasesInput(draft.aliasesText)
  if (subject.length < 2 || subject.length > 80) return '项目或对象需 2–80 字。'
  if (key.length < 2 || key.length > 80) return '记忆名称需 2–80 字。'
  if (text.length < 4 || text.length > 400) return '记忆内容需 4–400 字。'
  if (scope.length > 120) return '适用范围不能超过 120 字。'
  if (aliases.length > 6) return '别名最多填写 6 个。'
  if (aliases.some((a) => a.length < 2 || a.length > 80)) return '每个别名需 2–80 字。'
  if (effectiveOn && !/^\d{4}-\d{2}-\d{2}$/.test(effectiveOn)) return '生效日期格式应为 YYYY-MM-DD。'
  return null
}

export interface MemorySettingsTabProps {
  api: <T = unknown>(path: string, opts?: { method?: 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE'; body?: unknown }) => Promise<T>
  effectiveTheme?: 'light' | 'dark'
  customHotwords?: string[]
  customHotwordCount?: number
  onPromoteCustomHotwords?: (terms: string[]) => Promise<{ addedCount: number; totalCount: number }>
  onOpenCustomHotwords?: () => void
  onOpenTranscriptSource: (meetingId: string, segmentId: string) => void
  onOpenSummaryRevision: (meetingId: string, anchor?: string) => void
}

interface HistoryGrantItem {
  meeting_id: string
  title: string
  allowed?: boolean
  excluded?: boolean
}

interface LearningJobRow {
  id: string
  meeting_id?: string
  meeting_title?: string
  status?: string
  state?: string
  paused_by_user?: boolean
  error?: string
  retryable?: boolean
  partial?: boolean
}

const LearningRecordsList = memo(function LearningRecordsList({
  jobs,
  snap,
  recipientId,
  retryMeeting,
  busy,
  api,
  onSelectRetryMeeting,
}: {
  jobs: LearningJobRow[]
  snap: BusinessMemorySnapshot | null
  recipientId: string
  retryMeeting: string | null
  busy: boolean
  api: MemorySettingsTabProps['api']
  onSelectRetryMeeting: (meetingId: string) => void
}) {
  const getJobKey = useCallback((i: number) => jobs[i]?.id ?? String(i), [jobs])
  const virtual = useVirtualWindow({
    count: jobs.length,
    estimateSize: 56,
    itemGap: 8,
    measureVariable: true,
    getItemKey: getJobKey,
    overscan: 6,
    threshold: 40,
    resetKey: recipientId,
    viewportHeightOverride: 320,
  })
  const visibleJobs = virtual.isVirtualized
    ? jobs.slice(virtual.startIndex, virtual.endIndex)
    : jobs

  return (
    <div
      ref={virtual.scrollRef}
      className={
        jobs.length > 40
          ? 'mt-2.5 max-h-80 overflow-y-auto vera-scroll'
          : 'mt-2.5'
      }
    >
      <div className="flex flex-col">
        {virtual.paddingTop > 0 && <div aria-hidden="true" className="shrink-0" style={{ height: virtual.paddingTop }} />}
        {visibleJobs.map((job, offset) => {
          const absIdx = virtual.isVirtualized ? virtual.startIndex + offset : offset
          const jobStatus = job.status || job.state
          const jobStatusLabel =
            jobStatus === 'paused' && !canResumePausedJob(job, snap)
              ? !snap?.enabled
                ? '记忆已停用 · 已暂停'
                : '自动学习已关闭 · 已暂停'
              : jobStatus === 'needs_source_authorization'
                ? '等待本场授权'
                : formatLearningJobStatus(jobStatus)
          return (
            <div
              key={job.id}
              ref={virtual.getItemRef(job.id)}
              className={`${absIdx < jobs.length - 1 ? 'mb-2 ' : ''}rounded-xl border border-[var(--line)] bg-[var(--surface)] px-3 py-2 flex items-center justify-between gap-2`}
            >
              <div className="min-w-0">
                <div className="font-medium text-[var(--text)] truncate">
                  {job.meeting_title || job.meeting_id || '学习任务'}
                </div>
                <div className="text-[11.5px] text-[var(--muted)]">
                  {jobStatusLabel}
                  {job.error ? ` · ${formatLearningError(job.error)}` : ''}
                </div>
              </div>
              {(job.retryable || job.partial) && job.meeting_id && (
                retryMeeting === job.meeting_id ? (
                  <MeetingLearning key={recipientId + ':' + job.meeting_id} meetingId={job.meeting_id} api={api} />
                ) : (
                  <button
                    type="button"
                    disabled={busy}
                    onClick={() => onSelectRetryMeeting(job.meeting_id!)}
                    className="text-[12px] text-[var(--accent-ink)] hover:underline shrink-0"
                  >
                    {jobStatus === 'needs_source_authorization' ? '核对本场学习授权' : '查看重试范围'}
                  </button>
                )
              )}
            </div>
          )
        })}
        {virtual.paddingBottom > 0 && <div aria-hidden="true" className="shrink-0" style={{ height: virtual.paddingBottom }} />}
      </div>
    </div>
  )
})

const ExcludedMeetingsList = memo(function ExcludedMeetingsList({
  draftStore,
  meetingsList,
  busy,
  onToggleExclusion,
}: {
  draftStore: SettingsDrafts['exclusions']
  meetingsList: Array<{ meeting_id: string; title: string; excluded?: boolean }>
  busy: boolean
  onToggleExclusion: (meetingId: string, excluded: boolean) => Promise<void>
}) {
  const { filter: exclFilter, status: exclStatus } = useSyncExternalStore(draftStore.subscribe, draftStore.read)
  const trimmed = exclFilter.trim().toLowerCase()

  const filteredExclMeetings = useMemo(
    () =>
      meetingsList.filter((m) => {
        if (exclStatus === 'included' && m.excluded) return false
        if (exclStatus === 'excluded' && !m.excluded) return false
        if (trimmed && !m.title.toLowerCase().includes(trimmed)) return false
        return true
      }),
    [meetingsList, exclStatus, trimmed],
  )

  const virtual = useVirtualWindow({
    count: filteredExclMeetings.length,
    estimateSize: 30,
    itemGap: 4,
    overscan: 8,
    threshold: 40,
    resetKey: `${exclStatus}:${trimmed}`,
    viewportHeightOverride: 192,
  })
  const visible = virtual.isVirtualized
    ? filteredExclMeetings.slice(virtual.startIndex, virtual.endIndex)
    : filteredExclMeetings

  return (
    <div className="mt-2.5 space-y-2">
      <div className="flex gap-2">
        <select
          value={exclStatus}
          onChange={(e) => draftStore.update({ status: e.target.value as typeof exclStatus })}
          className="vera-select"
        >
          <option value="all">全部会议</option>
          <option value="included">参与学习</option>
          <option value="excluded">已排除</option>
        </select>
        <input
          type="search"
          value={exclFilter}
          onChange={(e) => draftStore.update({ filter: e.target.value })}
          placeholder="筛选会议名称…"
          className="vera-field !py-1.5 flex-1 text-[12.5px]"
        />
      </div>
      <div ref={virtual.scrollRef} className="max-h-48 overflow-y-auto vera-scroll">
        <div className="flex flex-col">
          {virtual.paddingTop > 0 && <div aria-hidden="true" className="shrink-0" style={{ height: virtual.paddingTop }} />}
          {visible.map((m, offset) => {
            const absIdx = virtual.isVirtualized ? virtual.startIndex + offset : offset
            return (
              <div
                key={m.meeting_id}
                className={`${absIdx < filteredExclMeetings.length - 1 ? 'mb-1 ' : ''}flex items-center justify-between gap-2 px-2.5 py-1.5 rounded-lg hover:bg-[var(--panel)] text-[12.5px]`}
              >
                <span className="truncate text-[var(--text)]">{m.title}</span>
                <button
                  type="button"
                  disabled={busy}
                  onClick={() => void onToggleExclusion(m.meeting_id, !m.excluded)}
                  className="text-[12px] text-[var(--accent-ink)] hover:underline shrink-0"
                >
                  {m.excluded ? '取消排除' : '排除学习'}
                </button>
              </div>
            )
          })}
          {virtual.paddingBottom > 0 && <div aria-hidden="true" className="shrink-0" style={{ height: virtual.paddingBottom }} />}
        </div>
      </div>
    </div>
  )
})

const HistoryGrantsList = memo(function HistoryGrantsList({
  draftStore,
  historyGrants,
  busy,
  onHistoryGrant,
}: {
  draftStore: SettingsDrafts['history']
  historyGrants: HistoryGrantItem[]
  busy: boolean
  onHistoryGrant: (meetingId: string, allowed: boolean, excluded?: boolean) => Promise<void>
}) {
  const { filter: histFilter, status: histStatus } = useSyncExternalStore(draftStore.subscribe, draftStore.read)
  const trimmed = histFilter.trim().toLowerCase()

  const filteredHistGrants = useMemo(
    () =>
      historyGrants.filter((h) => {
        if (histStatus === 'allowed' && !h.allowed) return false
        if (histStatus === 'excluded' && !h.excluded) return false
        if (histStatus === 'ask' && (h.allowed || h.excluded)) return false
        if (trimmed && !h.title.toLowerCase().includes(trimmed)) return false
        return true
      }),
    [historyGrants, histStatus, trimmed],
  )

  const virtual = useVirtualWindow({
    count: filteredHistGrants.length,
    estimateSize: 30,
    itemGap: 4,
    overscan: 8,
    threshold: 40,
    resetKey: `${histStatus}:${trimmed}`,
    viewportHeightOverride: 192,
  })
  const visible = virtual.isVirtualized
    ? filteredHistGrants.slice(virtual.startIndex, virtual.endIndex)
    : filteredHistGrants

  return (
    <div className="mt-2.5 space-y-2">
      <div className="flex gap-2">
        <select
          value={histStatus}
          onChange={(e) => draftStore.update({ status: e.target.value as typeof histStatus })}
          className="vera-select"
        >
          <option value="all">全部会议</option>
          <option value="allowed">已允许</option>
          <option value="excluded">已排除</option>
          <option value="ask">逐次确认</option>
        </select>
        <input
          type="search"
          value={histFilter}
          onChange={(e) => draftStore.update({ filter: e.target.value })}
          placeholder="筛选会议…"
          className="vera-field !py-1.5 flex-1 text-[12.5px]"
        />
      </div>
      <div ref={virtual.scrollRef} className="max-h-48 overflow-y-auto vera-scroll">
        <div className="flex flex-col">
          {virtual.paddingTop > 0 && <div aria-hidden="true" className="shrink-0" style={{ height: virtual.paddingTop }} />}
          {visible.map((h, offset) => {
            const absIdx = virtual.isVirtualized ? virtual.startIndex + offset : offset
            return (
              <div
                key={h.meeting_id}
                className={`${absIdx < filteredHistGrants.length - 1 ? 'mb-1 ' : ''}flex items-center justify-between gap-2 px-2.5 py-1.5 rounded-lg hover:bg-[var(--panel)] text-[12.5px]`}
              >
                <span className="truncate text-[var(--text)]">{h.title}</span>
                <button
                  type="button"
                  disabled={busy}
                  onClick={() => void onHistoryGrant(h.meeting_id, !h.allowed, Boolean(h.allowed))}
                  className="text-[12px] text-[var(--accent-ink)] hover:underline shrink-0"
                >
                  {h.allowed ? '撤回授权' : '允许往期问答'}
                </button>
              </div>
            )
          })}
          {virtual.paddingBottom > 0 && <div aria-hidden="true" className="shrink-0" style={{ height: virtual.paddingBottom }} />}
        </div>
      </div>
    </div>
  )
})

const ManualMemoryEntryForm = memo(function ManualMemoryEntryForm({
  draftStore,
  busy,
  promotingHotword,
  effectiveHotwords,
  remainingHotwordSlots,
  hasPromoteHandler,
  onPromoteTerms,
  onSubmitEntry,
}: {
  draftStore: SettingsDrafts['manual']
  busy: boolean
  promotingHotword: boolean
  effectiveHotwords: string[]
  remainingHotwordSlots: number
  hasPromoteHandler: boolean
  onPromoteTerms: (terms: string[]) => Promise<void>
  onSubmitEntry: (draft: ManualDraft) => Promise<boolean>
}) {
  const draft = useSyncExternalStore(draftStore.subscribe, draftStore.read)
  const { kind: entryKind, subject: entrySubject, key: entryKey, scope: entryScope,
    aliasesText: entryAliases, effective_on: entryEffective, text: entryText } = draft

  const manualHotwordCandidates = useMemo(
    () =>
      entrySubject.trim().length >= 2 || entryAliases.trim().length >= 2
        ? extractDraftHotwordCandidates(
            {
              kind: entryKind,
              subject: entrySubject,
              key: entryKey,
              aliases: parseAliasesInput(entryAliases),
              text: entryText,
            },
            effectiveHotwords,
          )
        : null,
    [entryKind, entrySubject, entryKey, entryAliases, entryText, effectiveHotwords],
  )

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault()
    const ok = await onSubmitEntry(draft)
    if (ok && draftStore.read() === draft) {
      draftStore.update({ ...EMPTY_MANUAL_DRAFT, kind: entryKind })
    }
  }

  return (
    <form onSubmit={handleSubmit} className="mt-3 space-y-2.5">
      <div className="grid grid-cols-1 md:grid-cols-3 gap-2.5">
        <select
          value={entryKind}
          onChange={(e) => draftStore.update({ kind: e.target.value as MemoryEntryKind })}
          className="vera-select"
        >
          <option value="term">术语</option>
          <option value="rule">业务口径</option>
          <option value="verification">查证依据</option>
        </select>
        <input
          required
          minLength={2}
          maxLength={80}
          value={entrySubject}
          onChange={(e) => draftStore.update({ subject: e.target.value })}
          placeholder="项目或对象"
          className="vera-field !py-1.5 text-[12.5px]"
        />
        <input
          required
          minLength={2}
          maxLength={80}
          value={entryKey}
          onChange={(e) => draftStore.update({ key: e.target.value })}
          placeholder="记忆名称"
          className="vera-field !py-1.5 text-[12.5px]"
        />
        <input
          maxLength={120}
          value={entryScope}
          onChange={(e) => draftStore.update({ scope: e.target.value })}
          placeholder="适用范围（可选）"
          className="vera-field !py-1.5 text-[12.5px]"
        />
        <input
          maxLength={240}
          value={entryAliases}
          onChange={(e) => draftStore.update({ aliasesText: e.target.value })}
          placeholder="别名，逗号分隔"
          className="vera-field !py-1.5 text-[12.5px]"
        />
        <input
          type="date"
          value={entryEffective}
          onChange={(e) => draftStore.update({ effective_on: e.target.value })}
          className="vera-field !py-1.5 text-[12.5px]"
        />
      </div>
      <textarea
        required
        minLength={4}
        maxLength={400}
        rows={2}
        value={entryText}
        onChange={(e) => draftStore.update({ text: e.target.value })}
        placeholder="记忆内容（4-400 字）"
        className="mac-textarea text-[12.5px]"
      />
      {hasPromoteHandler &&
        manualHotwordCandidates &&
        remainingHotwordSlots > 0 &&
        manualHotwordCandidates.toAdd.length > 0 && (
          <div className="flex flex-wrap items-center gap-1.5 text-[11.5px]">
            <span className="text-[var(--muted)]">顺手加入常驻热词：</span>
            {manualHotwordCandidates.toAdd.slice(0, remainingHotwordSlots).map((term) => (
              <button
                key={term}
                type="button"
                disabled={promotingHotword || busy}
                onClick={() => void onPromoteTerms([term])}
                className="inline-flex items-center gap-0.5 rounded-full border border-[var(--border)] bg-[var(--panel)] px-2 py-0.5 text-[11.5px] font-medium text-[var(--accent-ink)] hover:bg-[var(--accent-soft)] transition cursor-pointer disabled:opacity-50"
              >
                <Plus className="w-3 h-3" />
                <span>{term}</span>
              </button>
            ))}
          </div>
        )}
      <div className="flex items-center gap-2">
        <button
          type="submit"
          disabled={busy}
          className="mac-btn-primary !h-[32px] !px-3.5 text-[12px]"
        >
          添加记忆
        </button>
      </div>
    </form>
  )
})

const EMPTY_HOTWORDS: string[] = []
const EMPTY_ENTRIES: BusinessMemoryEntry[] = []

export const MemorySettingsTab = memo(function MemorySettingsTab({
  api,
  effectiveTheme = 'light',
  customHotwords,
  customHotwordCount = 0,
  onPromoteCustomHotwords,
  onOpenCustomHotwords,
  onOpenTranscriptSource,
  onOpenSummaryRevision,
}: MemorySettingsTabProps) {
  const [snap, setSnap] = useState<BusinessMemorySnapshot | null>(null)
  const [historyGrants, setHistoryGrants] = useState<HistoryGrantItem[]>([])
  const [historyRecipient, setHistoryRecipient] = useState<{ id?: string; label?: string; defaultAllowed?: boolean }>({})
  const [view, setView] = useState<'home' | 'library'>('home')
  const [dirQuery, setDirQuery] = useState('')
  const [dirMeeting, setDirMeeting] = useState('')
  const [selectedEntryId, setSelectedEntryId] = useState<string | null>(null)
  const [libraryLocateKey, setLibraryLocateKey] = useState<string | null>(null)
  const libraryLocateSeqRef = useRef(0)
  const libraryScrollRef = useRef<HTMLDivElement | null>(null)
  const libraryListRef = useRef<HTMLDivElement | null>(null)

  // In-place editor for selected entry in library view
  const [inlineDraft, setInlineDraft] = useState<MemoryEditDraft | null>(null)
  const [inlineError, setInlineError] = useState('')

  const [retryMeeting, setRetryMeeting] = useState<string | null>(null)
  const [confirmMode, setConfirmMode] = useState<MemoryConfirmMode | null>(null)
  const [busy, setBusy] = useState(false)
  const [promotingHotword, setPromotingHotword] = useState(false)
  const [statusMsg, setStatusMsg] = useState('')

  const effectiveHotwords = customHotwords ?? EMPTY_HOTWORDS
  const effectiveHotwordCount = customHotwords ? customHotwords.length : customHotwordCount
  const remainingHotwordSlots = Math.max(0, MAX_CUSTOM_HOTWORDS - effectiveHotwordCount)

  const handlePromoteTerms = useCallback(async (terms: string[]) => {
    if (!onPromoteCustomHotwords || promotingHotword || terms.length === 0) return
    setPromotingHotword(true)
    setStatusMsg('')
    try {
      const res = await onPromoteCustomHotwords(terms)
      if (res.addedCount > 0) {
        const preview = terms.length === 1 ? `「${terms[0]}」` : ` ${res.addedCount} 个专名`
        setStatusMsg(`已将${preview}加入本机常驻热词（${res.totalCount} / ${MAX_CUSTOM_HOTWORDS}）。`)
      } else {
        setStatusMsg('该专名已在常驻热词列表中。')
      }
    } catch (err) {
      setStatusMsg(err instanceof Error ? err.message : '加入常驻热词失败')
    } finally {
      setPromotingHotword(false)
    }
  }, [onPromoteCustomHotwords, promotingHotword])

  const loadAll = async () => {
    try {
      const [bmRes, histRes] = await Promise.allSettled([
        api<BusinessMemorySnapshot>('/live/v2/settings/business-memory'),
        api<{ recipient?: { recipient_id?: string; id?: string; label?: string; name?: string }; meetings?: HistoryGrantItem[]; default_allowed?: boolean }>(
          '/live/v2/settings/memory/history',
        ),
      ])
      if (bmRes.status === 'fulfilled') setSnap(bmRes.value)
      if (histRes.status === 'fulfilled') {
        setHistoryGrants(histRes.value.meetings ?? [])
        setHistoryRecipient({
          id: histRes.value.recipient?.recipient_id || histRes.value.recipient?.id,
          label: histRes.value.recipient?.label || histRes.value.recipient?.name,
          defaultAllowed: histRes.value.default_allowed === true,
        })
      }
    } catch (err) {
      setStatusMsg(err instanceof Error ? err.message : '读取记忆失败')
    }
  }

  useEffect(() => {
    void loadAll()
  }, [])

  // Derive active learning progress and job records from backend sources[] (plus optional progress/jobs)
  const sourceJobs = useMemo(
    () =>
      (snap?.sources ?? []).filter(
        (s) =>
          ['queued', 'running', 'processing', 'paused', 'failed', 'partial', 'interrupted'].includes(
            s.status || s.state || '',
          ) ||
          s.partial ||
          s.requires_source_authorization ||
          Boolean(s.error),
      ),
    [snap?.sources],
  )
  const activeSourceJob = useMemo(
    () =>
      sourceJobs.find((s) => ['running', 'processing'].includes(s.status || s.state || '')) ??
      sourceJobs.find((s) => (s.status || s.state) === 'queued') ??
      sourceJobs.find((s) => (s.status || s.state) === 'paused' && canResumePausedJob(s, snap)) ??
      sourceJobs.find((s) => (s.status || s.state) === 'paused'),
    [sourceJobs, snap],
  )
  const isActiveJobPaused = Boolean(
    activeSourceJob &&
      (snap?.learning_paused || (activeSourceJob.status || activeSourceJob.state) === 'paused'),
  )
  const canResumeActivePausedJob = isActiveJobPaused && canResumePausedJob(activeSourceJob, snap)
  const isMemoryDisabledPause = Boolean(isActiveJobPaused && !canResumeActivePausedJob && !snap?.enabled)
  const derivedProgress = useMemo(
    () =>
      snap?.progress ??
      (activeSourceJob
        ? {
            active: true,
            paused: isActiveJobPaused,
            interrupted: false,
            phase: isActiveJobPaused
              ? canResumeActivePausedJob
                ? '已暂停'
                : isMemoryDisabledPause
                  ? '业务记忆已停用'
                  : '自动学习已关闭'
              : formatLearningJobStatus(activeSourceJob.status || activeSourceJob.state),
            message: isActiveJobPaused
              ? canResumeActivePausedJob
                ? `学习已暂停：${activeSourceJob.title}`
                : isMemoryDisabledPause
                  ? `业务记忆已停用，任务已暂停：${activeSourceJob.title}`
                  : `自动学习已关闭，任务已暂停：${activeSourceJob.title}`
              : `${formatLearningJobStatus(activeSourceJob.status || activeSourceJob.state)}：${activeSourceJob.title}`,
            meeting_title: activeSourceJob.title,
            current: activeSourceJob.review_completed ?? 0,
            total: (activeSourceJob.review_completed ?? 0) + (activeSourceJob.review_pending ?? 0),
          }
        : null),
    [snap?.progress, activeSourceJob, isActiveJobPaused, canResumeActivePausedJob, isMemoryDisabledPause],
  )

  const learningJobRows = useMemo<LearningJobRow[]>(
    () =>
      snap?.jobs && snap.jobs.length > 0
        ? snap.jobs
        : sourceJobs.map((s) => ({
            id: s.meeting_id,
            meeting_id: s.meeting_id,
            meeting_title: s.title,
            status: s.status || s.state,
            state: s.state,
            paused_by_user: s.paused_by_user,
            error: s.error || undefined,
            retryable: Boolean(s.error || s.partial || s.requires_source_authorization),
            partial: s.partial,
          })),
    [snap?.jobs, sourceJobs],
  )

  // Poll while learning is active
  useEffect(() => {
    if (!derivedProgress?.active || derivedProgress.paused) return
    const t = window.setInterval(() => {
      void loadAll()
    }, 3000)
    return () => window.clearInterval(t)
  }, [derivedProgress?.active, derivedProgress?.paused])

  const recipientId = snap?.recipient?.recipient_id || snap?.recipient?.id || historyRecipient.id || ''
  const settingsDrafts = useMemo(createSettingsDrafts, [recipientId])
  const recipientMismatch = Boolean(snap?.enabled && snap?.recipient_match === false)

  const handleToggleMaster = async (next: boolean) => {
    if (!snap || busy) return
    if (next) {
      setConfirmMode({ kind: 'enable' })
      return
    }
    setBusy(true)
    setStatusMsg('')
    try {
      const res = await api<BusinessMemorySnapshot>('/live/v2/settings/business-memory', {
        method: 'PUT',
        body: { recipient_id: recipientId, enabled: false },
      })
      setSnap(res)
      setStatusMsg('已停用业务记忆。')
    } catch (err) {
      setStatusMsg(err instanceof Error ? err.message : '停用失败')
    } finally {
      setBusy(false)
    }
  }

  const handleLearningControl = async (action: 'pause' | 'resume' | 'stop') => {
    if (!snap || busy) return
    setBusy(true)
    try {
      const res = await api<BusinessMemorySnapshot>('/live/v2/settings/business-memory/learning', {
        method: 'POST',
        body: { recipient_id: recipientId, action },
      })
      setSnap(res)
    } catch (err) {
      setStatusMsg(err instanceof Error ? err.message : '控制学习任务失败')
    } finally {
      setBusy(false)
    }
  }

  const handleToggleMeetingExclusion = useCallback(async (meetingId: string, excluded: boolean) => {
    setBusy(true)
    try {
      const res = await api<BusinessMemorySnapshot>(
        `/live/v2/settings/business-memory/meetings/${encodeURIComponent(meetingId)}`,
        { method: 'PUT', body: { excluded } },
      )
      setSnap(res)
      setStatusMsg(excluded ? '已排除本场学习。' : '已取消排除。未发送本场资料，需另行核对学习授权。')
    } catch (err) {
      setStatusMsg(err instanceof Error ? err.message : '更新排除状态失败')
    } finally {
      setBusy(false)
    }
  }, [api])

  const handleHistoryGrant = useCallback(async (meetingId: string, allowed: boolean, excluded = false) => {
    setBusy(true)
    try {
      await api(`/live/v2/settings/memory/history/${encodeURIComponent(meetingId)}`, {
        method: 'PUT',
        body: { allowed, excluded, recipient_id: historyRecipient.id || recipientId },
      })
      await loadAll()
    } catch (err) {
      setStatusMsg(err instanceof Error ? err.message : '更新往期授权失败')
    } finally {
      setBusy(false)
    }
  }, [api, historyRecipient.id, recipientId])

  const handleEntryAction = async (entry: BusinessMemoryEntry, action: 'forget' | 'only_meeting') => {
    setBusy(true)
    try {
      const body: Record<string, unknown> = { action, expected_version: entry.version ?? 1 }
      const sourceMeetingId = entry.source_meeting_id || entry.meeting_id || entry.sources?.[0]?.meeting_id
      if (action === 'only_meeting' && sourceMeetingId) {
        body.meeting_id = sourceMeetingId
      }
      const res = await api<BusinessMemorySnapshot>(
        `/live/v2/settings/business-memory/entries/${encodeURIComponent(entry.id)}/action`,
        { method: 'POST', body },
      )
      setSnap(res)
      if (inlineDraft?.id === entry.id) {
        setInlineDraft(null)
        setInlineError('')
      }
      setStatusMsg(action === 'forget' ? '已忘掉该条记忆。' : '已设为仅来源会议适用。')
    } catch (err) {
      setStatusMsg(err instanceof Error ? err.message : '操作失败')
    } finally {
      setBusy(false)
    }
  }

  const requestLibraryLocate = useCallback((entryId: string) => {
    libraryLocateSeqRef.current += 1
    setLibraryLocateKey(`${libraryLocateSeqRef.current}:${entryId}`)
  }, [])

  const isLibraryEntryVisible = useCallback((index: number, buttonEl?: HTMLElement | null): boolean => {
    const scroller = libraryScrollRef.current
    if (!scroller) return true
    if (buttonEl) {
      const scrollerRect = scroller.getBoundingClientRect()
      const btnRect = buttonEl.getBoundingClientRect()
      if (scrollerRect.height > 0 && btnRect.height > 0) {
        return btnRect.top >= scrollerRect.top - 1 && btnRect.bottom <= scrollerRect.bottom + 1
      }
    }
    const vpHeight = scroller.clientHeight > 0 ? scroller.clientHeight : 380
    const top = scroller.scrollTop
    const bottom = top + vpHeight
    const stride = 52 + 4
    const itemTop = index * stride
    const itemBottom = itemTop + 52
    return itemTop >= top - 1 && itemBottom <= bottom + 1
  }, [])

  const startInlineEdit = (entry: BusinessMemoryEntry) => {
    if (entry.status === 'forgotten' || entry.status === 'unavailable') return
    const enteringLibrary = view !== 'library'
    if (enteringLibrary) {
      setDirQuery('')
      setDirMeeting('')
    }
    setSelectedEntryId(entry.id)
    if (enteringLibrary) {
      requestLibraryLocate(entry.id)
    } else {
      const idx = filteredEntries.findIndex((e) => e.id === entry.id)
      if (idx >= 0 && !isLibraryEntryVisible(idx)) {
        requestLibraryLocate(entry.id)
      }
    }
    setView('library')
    setInlineDraft(createDraftFromEntry(entry))
    setInlineError('')
    setStatusMsg('')
  }

  const cancelInlineEdit = () => {
    setInlineDraft(null)
    setInlineError('')
  }

  const handleSaveInlineEdit = async (e?: React.FormEvent) => {
    e?.preventDefault()
    if (!inlineDraft || !selectedEntry || inlineDraft.id !== selectedEntry.id || busy) return
    const validationError = validateMemoryDraft(inlineDraft)
    if (validationError) {
      setInlineError(validationError)
      return
    }
    const changedFields = getChangedMemoryFields(selectedEntry, inlineDraft)
    if (changedFields.length === 0) {
      setInlineDraft(null)
      setInlineError('')
      return
    }
    setBusy(true)
    setInlineError('')
    setStatusMsg('')
    try {
      const res = await api<BusinessMemorySnapshot>(
        `/live/v2/settings/business-memory/entries/${encodeURIComponent(inlineDraft.id)}`,
        {
          method: 'PATCH',
          body: {
            kind: inlineDraft.kind,
            subject: inlineDraft.subject.trim(),
            key: inlineDraft.key.trim(),
            scope: inlineDraft.scope.trim(),
            aliases: parseAliasesInput(inlineDraft.aliasesText),
            effective_on: inlineDraft.effective_on.trim() || null,
            text: inlineDraft.text.trim(),
            pinned: inlineDraft.pinned,
            expected_version: inlineDraft.version,
          },
        },
      )
      setSnap(res)
      setInlineDraft(null)
      setStatusMsg('记忆修改已保存，已标记为人工修订。')
    } catch (err) {
      setInlineError(err instanceof Error ? err.message : '保存修改失败')
    } finally {
      setBusy(false)
    }
  }

  const handleSaveManualEntry = useCallback(async (draft: ManualDraft): Promise<boolean> => {
    if (busy) return false
    const validationError = validateMemoryDraft(draft)
    if (validationError) {
      setStatusMsg(validationError)
      return false
    }
    setBusy(true)
    setStatusMsg('')
    try {
      const body = {
        kind: draft.kind,
        subject: draft.subject.trim(),
        key: draft.key.trim(),
        scope: draft.scope.trim(),
        aliases: parseAliasesInput(draft.aliasesText),
        effective_on: draft.effective_on.trim() || null,
        text: draft.text.trim(),
        pinned: true,
      }
      const res = await api<BusinessMemorySnapshot>('/live/v2/settings/business-memory/entries', {
        method: 'POST',
        body,
      })
      setSnap(res)
      setStatusMsg('记忆条目已保存。')
      return true
    } catch (err) {
      setStatusMsg(err instanceof Error ? err.message : '保存记忆条目失败')
      return false
    } finally {
      setBusy(false)
    }
  }, [api, busy])

  const entries = snap?.entries ?? EMPTY_ENTRIES
  const meetingTitleMap = useMemo(() => {
    const map = new Map<string, string>()
    for (const src of snap?.sources ?? []) {
      if (src.meeting_id && src.title) map.set(src.meeting_id, src.title)
    }
    for (const m of snap?.meetings ?? []) {
      if (m.meeting_id && m.title && !map.has(m.meeting_id)) {
        map.set(m.meeting_id, m.title)
      }
    }
    return map
  }, [snap?.sources, snap?.meetings])

  const indexedEntries = useMemo(() => {
    const list = new Array<{
      entry: BusinessMemoryEntry
      meetingIds: Set<string>
      hayLower: string
    }>(entries.length)
    for (let i = 0; i < entries.length; i++) {
      const ent = entries[i]
      const meetingIds = new Set<string>()
      if (ent.meeting_id) meetingIds.add(ent.meeting_id)
      const entrySources = getEntrySources(ent, meetingTitleMap)
      for (let j = 0; j < entrySources.length; j++) {
        meetingIds.add(entrySources[j].meeting_id)
      }
      list[i] = {
        entry: ent,
        meetingIds,
        hayLower: `${ent.subject} ${ent.key} ${ent.text} ${(ent.aliases || []).join(' ')}`.toLowerCase(),
      }
    }
    return list
  }, [entries, meetingTitleMap])

  const filteredEntries = useMemo(() => {
    if (view !== 'library') return entries
    const q = dirQuery.trim().toLowerCase()
    if (!dirMeeting && !q) return entries
    const out: BusinessMemoryEntry[] = []
    for (let i = 0; i < indexedEntries.length; i++) {
      const item = indexedEntries[i]
      if (dirMeeting && !item.meetingIds.has(dirMeeting)) continue
      if (q && !item.hayLower.includes(q)) continue
      out.push(item.entry)
    }
    return out
  }, [view, entries, indexedEntries, dirMeeting, dirQuery])

  const memorySources = snap?.sources ?? EMPTY_MEMORY_SOURCES
  const handleDirMeetingChange = useCallback((nextMeeting: string) => {
    setLibraryLocateKey(null)
    setDirMeeting(nextMeeting)
  }, [])

  const selectedEntryIdx = useMemo(() => {
    if (filteredEntries.length === 0) return -1
    if (!selectedEntryId) return 0
    const idx = filteredEntries.findIndex((e) => e.id === selectedEntryId)
    return idx >= 0 ? idx : 0
  }, [filteredEntries, selectedEntryId])

  const selectedEntry = selectedEntryIdx >= 0 ? filteredEntries[selectedEntryIdx] : null
  const selectedEntrySources = useMemo(
    () => (selectedEntry ? getEntrySources(selectedEntry, meetingTitleMap) : []),
    [selectedEntry, meetingTitleMap],
  )
  const getFilteredEntryKey = useCallback(
    (i: number) => filteredEntries[i]?.id ?? String(i),
    [filteredEntries],
  )
  const libraryVirtual = useVirtualWindow({
    count: view === 'library' ? filteredEntries.length : 0,
    estimateSize: 52,
    itemGap: 4,
    scrollRef: libraryScrollRef,
    listRef: libraryListRef,
    measureVariable: true,
    getItemKey: getFilteredEntryKey,
    overscan: 8,
    threshold: 40,
    locateIndex: selectedEntryIdx,
    locateKey: view === 'library' && filteredEntries.length > 40 ? libraryLocateKey : null,
    resetKey: `${view}:${dirQuery}:${dirMeeting}`,
    viewportHeightOverride: 380,
  })
  const activeInlineDraft =
    inlineDraft && selectedEntry && inlineDraft.id === selectedEntry.id ? inlineDraft : null
  const inlineChangedFields =
    activeInlineDraft && selectedEntry ? getChangedMemoryFields(selectedEntry, activeInlineDraft) : []
  const inlineValidationError = activeInlineDraft ? validateMemoryDraft(activeInlineDraft) : null
  const canEditSelectedEntry = Boolean(
    selectedEntry && selectedEntry.status !== 'forgotten' && selectedEntry.status !== 'unavailable',
  )
  const curatedHotwordSuggestions = useMemo(
    () => collectCuratedMemoryHotwordSuggestions(entries, effectiveHotwords, 8),
    [entries, effectiveHotwords],
  )
  const inlineHotwordCandidates = activeInlineDraft
    ? extractDraftHotwordCandidates(
        {
          kind: activeInlineDraft.kind,
          subject: activeInlineDraft.subject,
          key: activeInlineDraft.key,
          aliases: parseAliasesInput(activeInlineDraft.aliasesText),
          text: activeInlineDraft.text,
        },
        effectiveHotwords,
        selectedEntry,
      )
    : null
  const detailHotwordCandidates =
    selectedEntry &&
    !activeInlineDraft &&
    (selectedEntry.origin === 'corrected' || selectedEntry.origin === 'manual') &&
    selectedEntry.status !== 'forgotten' &&
    selectedEntry.status !== 'unavailable'
      ? extractDraftHotwordCandidates(
          {
            kind: selectedEntry.kind,
            subject: selectedEntry.subject ?? '',
            key: selectedEntry.key ?? '',
            aliases: selectedEntry.aliases ?? [],
            text: '',
          },
          effectiveHotwords,
        )
      : null

  const meetingsList = useMemo(
    () => snap?.meetings ?? snap?.sources ?? [],
    [snap?.meetings, snap?.sources],
  )
  const excludedMeetingCount = useMemo(() => {
    let count = 0
    for (let i = 0; i < meetingsList.length; i++) {
      if (meetingsList[i].excluded) count += 1
    }
    return count
  }, [meetingsList])

  return (
    <section
      id="memory-view"
      data-glass-skip=""
      className="rounded-[14px] border border-[var(--line)] bg-[var(--raised)] shadow-[0_1px_2px_rgba(15,23,42,0.035)] dark:shadow-[inset_0_1px_0_rgba(255,255,255,0.04)] p-5 space-y-5"
    >
      {/* Header + Master WebGL2 Switch */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h2 className="text-[15.5px] font-semibold text-[var(--text)]">业务记忆</h2>
          <p className="text-[12.5px] text-[var(--muted)] mt-0.5">
            {snap?.recipient?.label || snap?.recipient?.name
              ? `当前学习接收模型：${snap.recipient.label || snap.recipient.name}`
              : '用于检索、核对与纠错；综合理解历史结论请直接使用 Vera 对话。'}
          </p>
        </div>
        <div className="flex items-center gap-3">
          <span className="text-[12.5px] font-medium text-[var(--body-ink)]">使用记忆</span>
          <Switch
            checked={Boolean(snap?.enabled && !recipientMismatch)}
            disabled={!snap || busy}
            theme={effectiveTheme}
            color={effectiveTheme === 'dark' ? '#0a84ff' : '#0071e3'}
            label=""
            onChange={(v) => void handleToggleMaster(v)}
          />
        </div>
      </div>

      {snap?.artifact_ask_available === false && <p className="text-sm text-[var(--muted)]">当前版本已暂停向模型发送成品记忆，本地卡片未删除。</p>}
      {(recipientMismatch || (snap?.enabled && snap?.artifact_authorized === false)) && (
        <div
          role="alert"
          className="rounded-xl border border-amber-500/35 bg-amber-500/10 p-3.5 flex flex-wrap items-center justify-between gap-3 text-[12.5px]"
        >
          <div className="space-y-0.5 min-w-0 flex-1">
            <div className="font-semibold text-[var(--text)]">
              {recipientMismatch ? '当前文字模型尚未授权使用业务记忆' : '允许当前模型在「问 Vera」中使用已整理记忆？'}
            </div>
            <p className="text-[var(--body-ink)] leading-relaxed">
              授权后，相关成品记忆可以直接用于答题；不会因此发送往期原话或补学往期会议
              {(snap?.reauth_candidate_ids?.length ?? 0) > 0
                ? `（含 ${snap?.reauth_candidate_ids?.length} 场可单独核对的往期会议）`
                : ''}
              。
            </p>
          </div>
          <div className="flex items-center gap-2 shrink-0">
            <button
              type="button"
              disabled={busy}
              onClick={() => void handleToggleMaster(false)}
              className="mac-btn-secondary !h-[30px] !px-3 text-[12px]"
            >
              停用记忆
            </button>
            <button
              type="button"
              disabled={busy}
              onClick={() => setConfirmMode({ kind: 'enable' })}
              className="mac-btn-primary !h-[30px] !px-3.5 text-[12px]"
            >
              授权当前模型
            </button>
          </div>
        </div>
      )}

      {statusMsg && (
        <p role="status" className="text-[12.5px] text-[var(--body-ink)]">
          {statusMsg}
        </p>
      )}

      {snap?.enabled && snap.learning_paused && !(derivedProgress?.active || derivedProgress?.interrupted) && (
        <button type="button" className="mac-btn-secondary" disabled={busy}
          onClick={() => void handleLearningControl('resume')}>
          恢复学习队列
        </button>
      )}

      {/* Learning progress bar */}
      {derivedProgress && (derivedProgress.active || derivedProgress.interrupted) && (
        <div className="rounded-xl border border-[var(--line)] bg-[var(--panel)] p-4 space-y-2.5">
          <div className="flex flex-wrap items-center justify-between gap-2 text-[13px]">
            <span className="font-medium text-[var(--text)]">
              {derivedProgress.message ||
                `${derivedProgress.phase || '正在学习'}${derivedProgress.meeting_title ? ` · ${derivedProgress.meeting_title}` : ''}`}
            </span>
            <div className="flex items-center gap-2">
              {derivedProgress.paused ? (
                (!activeSourceJob || canResumeActivePausedJob) ? (
                  <button
                    type="button"
                    disabled={busy}
                    onClick={() => void handleLearningControl('resume')}
                    className="mac-btn-primary !h-[30px] !px-3 text-[12px]"
                  >
                    <Play className="w-3 h-3" />
                    恢复学习队列
                  </button>
                ) : (
                  <button
                    type="button"
                    disabled={busy}
                    onClick={() => setConfirmMode({ kind: 'enable', ...(isMemoryDisabledPause ? {} : { futureRecipient: recipientId }) })}
                    className="mac-btn-primary !h-[30px] !px-3 text-[12px]"
                  >
                    {isMemoryDisabledPause ? '启用业务记忆' : '开启自动学习'}
                  </button>
                )
              ) : (
                <button
                  type="button"
                  disabled={busy}
                  onClick={() => void handleLearningControl('pause')}
                  className="mac-btn-secondary !h-[30px] !px-3 text-[12px]"
                >
                  <Pause className="w-3 h-3" />
                  暂停
                </button>
              )}
              <button
                type="button"
                disabled={busy}
                onClick={() => void handleLearningControl('stop')}
                className="mac-btn-danger !h-[30px] !px-3 text-[12px]"
              >
                <Square className="w-3 h-3" />
                立即停止
              </button>
            </div>
          </div>
          {typeof derivedProgress.total === 'number' && derivedProgress.total > 0 && (
            <div className="h-1.5 rounded-full bg-[var(--line)] overflow-hidden">
              <div
                className="h-full rounded-full bg-[var(--accent)] transition-[width]"
                style={{
                  width: `${Math.min(100, Math.round(((derivedProgress.current ?? 0) / derivedProgress.total) * 100))}%`,
                }}
              />
            </div>
          )}
        </div>
      )}

      {view === 'home' ? (
        <div className="space-y-4">
          {/* Index overview */}
          <div className="rounded-xl border border-[var(--line)] bg-[var(--panel)]/60 p-4 space-y-2.5">
            <div className="flex items-center justify-between gap-2">
              <h3 className="text-[14px] font-semibold text-[var(--text)]">记忆索引</h3>
              {snap?.updated_at && (
                <span className="text-[11.5px] text-[var(--muted)] mono-num">
                  更新于 {formatTime(snap.updated_at)}
                </span>
              )}
            </div>
            {entries.length === 0 ? (
              <p className="text-[13px] text-[var(--muted)]">
                暂无已整理的业务记忆。开启记忆后，会议中的术语、口径和查证依据会自动汇总到这里。
              </p>
            ) : (
              <div className="space-y-1.5">
                {entries.slice(0, 5).map((ent) => (
                  <div
                    key={ent.id}
                    className="rounded-lg bg-[var(--surface)] border border-[var(--line)] px-3 py-2 flex items-start justify-between gap-3 text-[12.5px]"
                  >
                    <div className="min-w-0">
                      <span className="font-medium text-[var(--text)]">
                        {ent.subject} · {ent.key}
                      </span>
                      <p className="text-[var(--body-ink)] mt-0.5 line-clamp-2">{ent.text}</p>
                    </div>
                    <div className="flex items-center gap-1.5 shrink-0">
                      {ent.status !== 'forgotten' && ent.status !== 'unavailable' && (
                        <button
                          type="button"
                          onClick={() => startInlineEdit(ent)}
                          className="text-[var(--muted)] hover:text-[var(--accent-ink)]"
                          title="编辑"
                          aria-label={`编辑 ${ent.subject} · ${ent.key}`}
                        >
                          <Pencil className="w-3.5 h-3.5" />
                        </button>
                      )}
                      <button
                        type="button"
                        onClick={() => void handleEntryAction(ent, 'forget')}
                        className="text-[var(--muted)] hover:text-[var(--danger)]"
                        title="忘掉"
                        aria-label={`忘掉 ${ent.subject} · ${ent.key}`}
                      >
                        <Trash2 className="w-3.5 h-3.5" />
                      </button>
                    </div>
                  </div>
                ))}
              </div>
            )}
            <button
              type="button"
              onClick={() => {
                if (selectedEntryId) {
                  requestLibraryLocate(selectedEntryId)
                } else {
                  setLibraryLocateKey(null)
                }
                setView('library')
              }}
              className="w-full rounded-xl border border-[var(--border)] bg-[var(--surface)] px-4 py-2 text-[13px] font-medium text-[var(--accent-ink)] hover:bg-[var(--hover)] transition"
            >
              查看全部记忆（{entries.length} 条） →
            </button>
          </div>

          {onOpenCustomHotwords && (
            <div
              id="memory-hotwords-bridge"
              className="rounded-xl border border-[var(--line)] bg-[var(--panel)]/45 px-4 py-3 space-y-2.5"
            >
              <div className="flex flex-wrap items-center justify-between gap-3">
                <div className="min-w-0 flex-1">
                  <div className="flex items-center gap-2 flex-wrap">
                    <span className="text-[13px] font-medium text-[var(--text)]">
                      本机常驻专名热词
                    </span>
                    <span className="inline-flex items-center rounded-full border border-[var(--line)] bg-[var(--surface)] px-2 py-0.5 text-[11.5px] font-medium text-[var(--muted)] mono-num">
                      {effectiveHotwordCount > 0 ? `已配置 ${effectiveHotwordCount} 个` : '未配置'}
                    </span>
                  </div>
                  <p className="text-[12px] text-[var(--muted)] mt-0.5">
                    独立于上方业务记忆开关，仅存本机私有配置，始终优先用于语音识别热词与纪要专名纠偏。
                  </p>
                </div>
                <button
                  id="open-custom-hotwords-from-memory"
                  type="button"
                  onClick={onOpenCustomHotwords}
                  className="inline-flex items-center gap-1 rounded-lg border border-[var(--border)] bg-[var(--surface)] px-3 py-1.5 text-[12.5px] font-medium text-[var(--accent-ink)] hover:bg-[var(--hover)] transition shrink-0 cursor-pointer"
                >
                  <span>去语音转写管理</span>
                  <ChevronRight className="w-3.5 h-3.5" />
                </button>
              </div>

              {onPromoteCustomHotwords &&
                remainingHotwordSlots > 0 &&
                curatedHotwordSuggestions.length > 0 && (
                  <div
                    id="memory-curated-hotword-suggestions"
                    className="pt-2 border-t border-[var(--line)] flex flex-wrap items-center gap-1.5"
                  >
                    <span className="text-[11.5px] text-[var(--muted)] mr-0.5">
                      已精调记忆可加入热词：
                    </span>
                    {curatedHotwordSuggestions.slice(0, remainingHotwordSlots).map((item) => (
                      <button
                        key={item.term}
                        type="button"
                        disabled={promotingHotword || busy}
                        title={`来自已精调记忆「${item.entrySubject}」，点击加入本机常驻热词`}
                        onClick={() => void handlePromoteTerms([item.term])}
                        className="inline-flex items-center gap-1 rounded-full border border-[var(--border)] bg-[var(--surface)] px-2.5 py-0.5 text-[12px] font-medium text-[var(--accent-ink)] hover:bg-[var(--accent-soft)] transition cursor-pointer disabled:opacity-50"
                      >
                        <Plus className="w-3 h-3" />
                        <span>{item.term}</span>
                      </button>
                    ))}
                    {curatedHotwordSuggestions.length >= 2 &&
                      curatedHotwordSuggestions.length <= remainingHotwordSlots && (
                        <button
                          id="promote-all-curated-hotwords"
                          type="button"
                          disabled={promotingHotword || busy}
                          onClick={() =>
                            void handlePromoteTerms(curatedHotwordSuggestions.map((s) => s.term))
                          }
                          className="ml-1 text-[11.5px] font-medium text-[var(--accent-ink)] hover:underline cursor-pointer disabled:opacity-50"
                        >
                          全部加入
                        </button>
                      )}
                  </div>
                )}
            </div>
          )}

          {/* Learning records (from explicit jobs or sources[]) */}
          {learningJobRows.length > 0 &&
            (learningJobRows.length > 20 ? (
              <LazyDetails
                className="rounded-xl border border-[var(--line)] bg-[var(--panel)]/45 p-3.5 text-[12.5px]"
                summaryClassName="cursor-pointer font-medium text-[var(--text)] select-none"
                summary={`学习记录 (${learningJobRows.length})`}
              >
                {() => (
                  <LearningRecordsList
                    jobs={learningJobRows}
                    snap={snap}
                    recipientId={recipientId}
                    retryMeeting={retryMeeting}
                    busy={busy}
                    api={api}
                    onSelectRetryMeeting={setRetryMeeting}
                  />
                )}
              </LazyDetails>
            ) : (
              <details className="rounded-xl border border-[var(--line)] bg-[var(--panel)]/45 p-3.5 text-[12.5px]">
                <summary className="cursor-pointer font-medium text-[var(--text)] select-none">
                  学习记录 ({learningJobRows.length})
                </summary>
                <LearningRecordsList
                  jobs={learningJobRows}
                  snap={snap}
                  recipientId={recipientId}
                  retryMeeting={retryMeeting}
                  busy={busy}
                  api={api}
                  onSelectRetryMeeting={setRetryMeeting}
                />
              </details>
            ))}

          {/* Memory Settings Fold */}
          <LazyDetails
            className="rounded-xl border border-[var(--line)] bg-[var(--panel)]/45 p-4 space-y-3 text-[13px]"
            summaryClassName="cursor-pointer font-medium text-[var(--text)] select-none"
            summary="记忆设置与授权管理"
          >
            {() => (
              <>
                <div className="pt-2 flex flex-wrap gap-2">
                  <button
                    type="button"
                    disabled={!snap?.enabled}
                    onClick={() => setConfirmMode({ kind: 'backfill' })}
                    className="mac-btn-secondary !h-[32px] !px-3.5 text-[12.5px]"
                  >
                    选择往期会议加入学习
                  </button>
                  <button
                    type="button"
                    onClick={() => void loadAll()}
                    className="mac-btn-ghost !h-[32px] !px-3 text-[12.5px]"
                  >
                    <RefreshCw className="w-3.5 h-3.5" />
                    刷新
                  </button>
                </div>

                {/* Excluded meetings */}
                <LazyDetails
                  className="rounded-xl border border-[var(--line)] bg-[var(--surface)] p-3"
                  summaryClassName="cursor-pointer font-medium text-[var(--body-ink)] text-[12.5px]"
                  summary={`排除学习的会议 (${excludedMeetingCount})`}
                >
                  {() => (
                    <ExcludedMeetingsList
                      draftStore={settingsDrafts.exclusions}
                      meetingsList={meetingsList}
                      busy={busy}
                      onToggleExclusion={handleToggleMeetingExclusion}
                    />
                  )}
                </LazyDetails>

                {/* History Ask Grants */}
                <LazyDetails
                  className="rounded-xl border border-[var(--line)] bg-[var(--surface)] p-3"
                  summaryClassName="cursor-pointer font-medium text-[var(--body-ink)] text-[12.5px]"
                  summary={`往期问答授权范围 (${historyGrants.length})`}
                >
                  {() => (
                    <HistoryGrantsList
                      draftStore={settingsDrafts.history}
                      historyGrants={historyGrants}
                      busy={busy}
                      onHistoryGrant={handleHistoryGrant}
                    />
                  )}
                </LazyDetails>

                {/* Manual Entry Form */}
                <LazyDetails
                  className="rounded-xl border border-[var(--line)] bg-[var(--surface)] p-3"
                  summaryClassName="cursor-pointer font-medium text-[var(--body-ink)] text-[12.5px]"
                  summary="手动添加记忆"
                >
                  {() => (
                    <ManualMemoryEntryForm
                      draftStore={settingsDrafts.manual}
                      busy={busy}
                      promotingHotword={promotingHotword}
                      effectiveHotwords={effectiveHotwords}
                      remainingHotwordSlots={remainingHotwordSlots}
                      hasPromoteHandler={Boolean(onPromoteCustomHotwords)}
                      onPromoteTerms={handlePromoteTerms}
                      onSubmitEntry={handleSaveManualEntry}
                    />
                  )}
                </LazyDetails>
              </>
            )}
          </LazyDetails>
        </div>
      ) : (
        /* Library Sub-View */
        <div className="space-y-4">
          <div className="flex items-center justify-between gap-2">
            <button
              type="button"
              onClick={() => {
                cancelInlineEdit()
                setView('home')
              }}
              className="inline-flex items-center gap-1 text-[13px] font-medium text-[var(--accent-ink)] hover:underline"
            >
              <ArrowLeft className="w-3.5 h-3.5" />
              返回记忆首页
            </button>
            <span className="text-[12px] text-[var(--muted)]">
              匹配 {filteredEntries.length} / {entries.length} 条
            </span>
          </div>

          <div className="flex flex-wrap gap-2">
            <input
              type="search"
              value={dirQuery}
              onChange={(e) => {
                setLibraryLocateKey(null)
                setDirQuery(e.target.value)
              }}
              placeholder="搜索术语、口径或关键词…"
              className="vera-field flex-1 min-w-[200px]"
            />
            <MemorySourceMeetingSelect
              sources={memorySources}
              value={dirMeeting}
              onChange={handleDirMeetingChange}
            />
          </div>

          <div className="grid grid-cols-1 md:grid-cols-[260px_minmax(0,1fr)] gap-3 min-h-[300px]">
            <div
              ref={libraryVirtual.scrollRef}
              className="rounded-xl border border-[var(--line)] bg-[var(--panel)]/45 p-2 max-h-[380px] overflow-y-auto vera-scroll"
            >
              <div ref={libraryListRef} className="flex flex-col">
                {libraryVirtual.paddingTop > 0 && (
                  <div aria-hidden="true" className="shrink-0" style={{ height: libraryVirtual.paddingTop }} />
                )}
                {(libraryVirtual.isVirtualized
                  ? filteredEntries.slice(libraryVirtual.startIndex, libraryVirtual.endIndex)
                  : filteredEntries
                ).map((ent, offset) => {
                  const absIdx = libraryVirtual.isVirtualized ? libraryVirtual.startIndex + offset : offset
                  return (
                    <button
                      key={ent.id}
                      ref={libraryVirtual.getItemRef(ent.id)}
                      type="button"
                      onClick={(e) => {
                        if (inlineDraft && inlineDraft.id !== ent.id) cancelInlineEdit()
                        setSelectedEntryId(ent.id)
                        if (!isLibraryEntryVisible(absIdx, e.currentTarget)) {
                          requestLibraryLocate(ent.id)
                        }
                      }}
                      className={`${absIdx < filteredEntries.length - 1 ? 'mb-1 ' : ''}w-full text-left rounded-lg px-2.5 py-2 text-[12.5px] transition ${
                        selectedEntry?.id === ent.id
                          ? 'bg-[var(--accent-soft)] text-[var(--accent-ink)] font-medium'
                          : 'hover:bg-[var(--hover)] text-[var(--body-ink)]'
                      }`}
                    >
                      <div className="truncate">{ent.subject} · {ent.key}</div>
                      <div className="text-[11px] text-[var(--muted)] truncate mt-0.5">{ent.text}</div>
                    </button>
                  )
                })}
                {libraryVirtual.paddingBottom > 0 && (
                  <div aria-hidden="true" className="shrink-0" style={{ height: libraryVirtual.paddingBottom }} />
                )}
              </div>
            </div>

            <div className="rounded-xl border border-[var(--line)] bg-[var(--surface)] p-4">
              {selectedEntry ? (
                activeInlineDraft ? (
                  <form
                    onSubmit={handleSaveInlineEdit}
                    onKeyDown={(e) => {
                      if (e.key === 'Escape') {
                        e.preventDefault()
                        cancelInlineEdit()
                      } else if ((e.metaKey || e.ctrlKey) && e.key === 'Enter') {
                        e.preventDefault()
                        void handleSaveInlineEdit()
                      }
                    }}
                    className="space-y-3"
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <span className="text-[13px] font-semibold text-[var(--text)]">编辑记忆条目</span>
                      <span className="text-[11.5px] text-[var(--muted)]">
                        保存后将标记为人工修订，并保留原有来源依据
                      </span>
                    </div>

                    <div className="grid grid-cols-1 sm:grid-cols-3 gap-2">
                      <label className="space-y-1">
                        <span className="text-[11.5px] text-[var(--muted)]">分类</span>
                        <select
                          aria-label="记忆分类"
                          value={activeInlineDraft.kind}
                          onChange={(e) => {
                            setInlineError('')
                            setInlineDraft({ ...activeInlineDraft, kind: e.target.value as MemoryEntryKind })
                          }}
                          className="vera-select w-full !py-1.5 text-[12.5px]"
                        >
                          <option value="term">术语</option>
                          <option value="rule">业务口径</option>
                          <option value="verification">查证依据</option>
                        </select>
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11.5px] text-[var(--muted)]">项目或对象</span>
                        <input
                          aria-label="项目或对象"
                          required
                          minLength={2}
                          maxLength={80}
                          value={activeInlineDraft.subject}
                          onChange={(e) => {
                            setInlineError('')
                            setInlineDraft({ ...activeInlineDraft, subject: e.target.value })
                          }}
                          className="vera-field w-full !py-1.5 text-[12.5px]"
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11.5px] text-[var(--muted)]">记忆名称</span>
                        <input
                          aria-label="记忆名称"
                          required
                          minLength={2}
                          maxLength={80}
                          value={activeInlineDraft.key}
                          onChange={(e) => {
                            setInlineError('')
                            setInlineDraft({ ...activeInlineDraft, key: e.target.value })
                          }}
                          className="vera-field w-full !py-1.5 text-[12.5px]"
                        />
                      </label>
                    </div>

                    <label className="block space-y-1">
                      <div className="flex items-center justify-between text-[11.5px] text-[var(--muted)]">
                        <span>记忆内容</span>
                        <span className="mono-num">{activeInlineDraft.text.trim().length} / 400</span>
                      </div>
                      <textarea
                        aria-label="记忆内容"
                        required
                        minLength={4}
                        maxLength={400}
                        rows={4}
                        autoFocus
                        value={activeInlineDraft.text}
                        onChange={(e) => {
                          setInlineError('')
                          setInlineDraft({ ...activeInlineDraft, text: e.target.value })
                        }}
                        className="mac-textarea w-full text-[13px] leading-relaxed"
                      />
                    </label>

                    <div className="grid grid-cols-1 sm:grid-cols-3 gap-2">
                      <label className="space-y-1">
                        <span className="text-[11.5px] text-[var(--muted)]">适用范围（可选）</span>
                        <input
                          aria-label="适用范围"
                          maxLength={120}
                          value={activeInlineDraft.scope}
                          onChange={(e) => {
                            setInlineError('')
                            setInlineDraft({ ...activeInlineDraft, scope: e.target.value })
                          }}
                          placeholder="如：政府类业务与产品定位"
                          className="vera-field w-full !py-1.5 text-[12.5px]"
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11.5px] text-[var(--muted)]">别名（逗号分隔，最多 6 个）</span>
                        <input
                          aria-label="别名"
                          maxLength={240}
                          value={activeInlineDraft.aliasesText}
                          onChange={(e) => {
                            setInlineError('')
                            setInlineDraft({ ...activeInlineDraft, aliasesText: e.target.value })
                          }}
                          placeholder="可选"
                          className="vera-field w-full !py-1.5 text-[12.5px]"
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11.5px] text-[var(--muted)]">生效日期</span>
                        <input
                          aria-label="生效日期"
                          type="date"
                          value={activeInlineDraft.effective_on}
                          onChange={(e) => {
                            setInlineError('')
                            setInlineDraft({ ...activeInlineDraft, effective_on: e.target.value })
                          }}
                          className="vera-field w-full !py-1.5 text-[12.5px]"
                        />
                      </label>
                    </div>

                    <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg bg-[var(--panel)]/65 px-3 py-2 text-[12px]">
                      <span className={inlineChangedFields.length > 0 ? 'text-[var(--accent-ink)] font-medium' : 'text-[var(--muted)]'}>
                        {inlineChangedFields.length > 0
                          ? `已修改 ${inlineChangedFields.length} 项：${inlineChangedFields.join('、')}`
                          : '尚未修改内容'}
                      </span>
                      {inlineChangedFields.length > 0 && (
                        <button
                          type="button"
                          disabled={busy}
                          onClick={() => {
                            setInlineDraft(createDraftFromEntry(selectedEntry))
                            setInlineError('')
                          }}
                          className="inline-flex items-center gap-1 text-[12px] text-[var(--muted)] hover:text-[var(--text)]"
                        >
                          <RotateCcw className="w-3 h-3" />
                          还原改动
                        </button>
                      )}
                    </div>

                    {onPromoteCustomHotwords &&
                      inlineHotwordCandidates &&
                      (inlineHotwordCandidates.toAdd.length > 0 ||
                        inlineHotwordCandidates.alreadySaved.length > 0) && (
                        <div
                          id="inline-edit-hotword-candidates"
                          className="flex flex-wrap items-center gap-1.5 rounded-lg border border-[var(--line)] bg-[var(--panel)]/45 px-3 py-2 text-[11.5px]"
                        >
                          {remainingHotwordSlots > 0 && inlineHotwordCandidates.toAdd.length > 0 && (
                            <>
                              <span className="text-[var(--muted)]">顺手沉淀到常驻热词：</span>
                              {inlineHotwordCandidates.toAdd
                                .slice(0, remainingHotwordSlots)
                                .map((term) => (
                                  <button
                                    key={term}
                                    type="button"
                                    disabled={promotingHotword || busy}
                                    onClick={() => void handlePromoteTerms([term])}
                                    className="inline-flex items-center gap-0.5 rounded-full border border-[var(--border)] bg-[var(--surface)] px-2.5 py-0.5 text-[12px] font-medium text-[var(--accent-ink)] hover:bg-[var(--accent-soft)] transition cursor-pointer disabled:opacity-50"
                                  >
                                    <Plus className="w-3 h-3" />
                                    <span>{term}</span>
                                  </button>
                                ))}
                            </>
                          )}
                          {inlineHotwordCandidates.alreadySaved.map((term) => (
                            <span
                              key={term}
                              className="inline-flex items-center gap-0.5 rounded-full border border-[var(--line)] bg-[var(--surface)]/75 px-2 py-0.5 text-[11.5px] text-[var(--muted)]"
                            >
                              <Check className="w-3 h-3 text-[var(--success)]" />
                              <span>{term} 已在热词</span>
                            </span>
                          ))}
                        </div>
                      )}

                    {(inlineError || inlineValidationError) && (
                      <p role="alert" className="text-[12px] text-[var(--danger)]">
                        {inlineError || inlineValidationError}
                      </p>
                    )}

                    <div className="flex flex-wrap items-center gap-2 pt-1">
                      <button
                        type="submit"
                        disabled={busy || inlineChangedFields.length === 0 || Boolean(inlineValidationError)}
                        className="mac-btn-primary !h-[30px] !px-3.5 text-[12px]"
                      >
                        {busy ? '保存中…' : '保存修改'}
                      </button>
                      <button
                        type="button"
                        disabled={busy}
                        onClick={cancelInlineEdit}
                        className="mac-btn-secondary !h-[30px] !px-3 text-[12px]"
                      >
                        取消
                      </button>
                    </div>
                  </form>
                ) : (
                  <div className="space-y-3">
                    <div>
                      <div className="flex flex-wrap items-center gap-1.5 text-[11.5px] text-[var(--muted)]">
                        <span>{MEMORY_KIND_LABELS[selectedEntry.kind] || selectedEntry.kind}</span>
                        {selectedEntry.scope && <span>· {selectedEntry.scope}</span>}
                        {selectedEntry.origin === 'corrected' && (
                          <span className="rounded-full border border-[var(--line)] bg-[var(--panel)] px-2 py-0.5 text-[11px] text-[var(--accent-ink)]">
                            已人工修订
                          </span>
                        )}
                        {selectedEntry.origin === 'manual' && (
                          <span className="rounded-full border border-[var(--line)] bg-[var(--panel)] px-2 py-0.5 text-[11px] text-[var(--body-ink)]">
                            手动录入
                          </span>
                        )}
                      </div>
                      <h3 className="text-[15px] font-semibold text-[var(--text)] mt-0.5">
                        {selectedEntry.subject} · {selectedEntry.key}
                      </h3>
                    </div>
                    <p className="text-[13.5px] text-[var(--body-ink)] leading-relaxed whitespace-pre-wrap">
                      {selectedEntry.artifact_notice || selectedEntry.text}
                    </p>
                    {((selectedEntry.aliases?.length ?? 0) > 0 || selectedEntry.effective_on) && (
                      <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[11.5px] text-[var(--muted)]">
                        {(selectedEntry.aliases?.length ?? 0) > 0 && (
                          <span>别名：{(selectedEntry.aliases ?? []).join('、')}</span>
                        )}
                        {selectedEntry.effective_on && (
                          <span className="mono-num">生效日期：{selectedEntry.effective_on}</span>
                        )}
                      </div>
                    )}
                    {onPromoteCustomHotwords &&
                      detailHotwordCandidates &&
                      (detailHotwordCandidates.toAdd.length > 0 ||
                        detailHotwordCandidates.alreadySaved.length > 0) && (
                        <div
                          id="detail-curated-hotword-candidates"
                          className="flex flex-wrap items-center gap-1.5 pt-1 text-[11.5px]"
                        >
                          {remainingHotwordSlots > 0 && detailHotwordCandidates.toAdd.length > 0 && (
                            <>
                              <span className="text-[var(--muted)]">可加入常驻热词：</span>
                              {detailHotwordCandidates.toAdd
                                .slice(0, remainingHotwordSlots)
                                .map((term) => (
                                  <button
                                    key={term}
                                    type="button"
                                    disabled={promotingHotword || busy}
                                    onClick={() => void handlePromoteTerms([term])}
                                    className="inline-flex items-center gap-0.5 rounded-full border border-[var(--border)] bg-[var(--panel)]/65 px-2.5 py-0.5 text-[12px] font-medium text-[var(--accent-ink)] hover:bg-[var(--accent-soft)] transition cursor-pointer disabled:opacity-50"
                                  >
                                    <Plus className="w-3 h-3" />
                                    <span>{term}</span>
                                  </button>
                                ))}
                            </>
                          )}
                          {detailHotwordCandidates.alreadySaved.map((term) => (
                            <span
                              key={term}
                              className="inline-flex items-center gap-0.5 rounded-full border border-[var(--line)] bg-[var(--panel)]/45 px-2 py-0.5 text-[11.5px] text-[var(--muted)]"
                            >
                              <Check className="w-3 h-3 text-[var(--success)]" />
                              <span>{term} 已在常驻热词</span>
                            </span>
                          ))}
                        </div>
                      )}
                    {selectedEntrySources.length > 0 && (
                      <div className="space-y-1.5 text-[12px] pt-2 border-t border-[var(--line)]">
                        {selectedEntrySources.map((src, idx) => (
                          <div
                            key={`${src.meeting_id}-${src.segment_id || src.summary_anchor || idx}`}
                            className="flex flex-wrap items-center gap-x-3 gap-y-1"
                          >
                            <span className="text-[var(--muted)]">
                              来源：{src.title}
                            </span>
                            {src.segment_id && (
                              <button
                                type="button"
                                onClick={() =>
                                  onOpenTranscriptSource(src.meeting_id, src.segment_id!)
                                }
                                className="text-[var(--accent-ink)] hover:underline cursor-pointer"
                              >
                                查看原话
                              </button>
                            )}
                            {src.summary_anchor && (
                              <button
                                type="button"
                                onClick={() =>
                                  onOpenSummaryRevision(src.meeting_id, src.summary_anchor)
                                }
                                className="text-[var(--accent-ink)] hover:underline cursor-pointer"
                              >
                                查看纪要修订
                              </button>
                            )}
                          </div>
                        ))}
                      </div>
                    )}
                    <div className="flex flex-wrap gap-2 pt-2">
                      {canEditSelectedEntry && (
                        <button
                          type="button"
                          disabled={busy}
                          onClick={() => startInlineEdit(selectedEntry)}
                          className="mac-btn-secondary !h-[30px] !px-3 text-[12px]"
                        >
                          <Pencil className="w-3 h-3" />
                          编辑
                        </button>
                      )}
                      <button
                        type="button"
                        disabled={busy}
                        onClick={() => void handleEntryAction(selectedEntry, 'only_meeting')}
                        className="mac-btn-secondary !h-[30px] !px-3 text-[12px]"
                      >
                        仅来源会议适用
                      </button>
                      <button
                        type="button"
                        disabled={busy}
                        onClick={() => void handleEntryAction(selectedEntry, 'forget')}
                        className="mac-btn-danger !h-[30px] !px-3 text-[12px]"
                      >
                        忘掉这条记忆
                      </button>
                    </div>
                  </div>
                )
              ) : (
                <p className="text-[13px] text-[var(--muted)]">选择左侧条目查看详情。</p>
              )}
            </div>
          </div>
        </div>
      )}

      <BusinessMemoryConfirmDialog
        key={recipientId}
        existingHistory={historyRecipient.id === recipientId && historyRecipient.defaultAllowed === true}
        open={confirmMode !== null}
        mode={confirmMode}
        snapshot={snap}
        api={api}
        effectiveTheme={effectiveTheme}
        onClose={() => setConfirmMode(null)}
        onUpdated={(nextSnap, message) => {
          setSnap(nextSnap)
          setConfirmMode(null)
          setStatusMsg(message || '业务记忆授权已更新。')
          void loadAll()
        }}
      />
    </section>
  )
})
