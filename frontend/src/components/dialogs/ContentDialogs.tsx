import { detectionStatus } from '../../lib/detectionStatus'
import React, { useCallback, useEffect, useMemo, useState, type ReactNode } from 'react'
import {
  Activity,
  AudioLines,
  HelpCircle,
  Info,
  MapPin,
  PencilLine,
  Play,
  RotateCcw,
  Search,
  SlidersHorizontal,
  X,
} from 'lucide-react'
import {
  GlassDialog,
  GlassDialogContent,
  GlassDialogDescription,
  GlassDialogTitle,
} from '../liquid-glass/glass-dialog'
import type {
  AuditPromoteContext,
  MeetingSnapshot,
  MemoryPreferencesResponse,
  QuestionRecord,
  SummaryRevisionsResponse,
  TranscriptSourceDetail,
} from '../../lib/types'
import {
  audioTime,
  computeTextDiff,
  formatTime,
  meetingDurationInfo,
  SPEECH_GAP_REASONS,
  SPEECH_SOURCE_LABELS,
} from '../../lib/format'
import { hasActiveSummaryTermCorrection } from '../meeting/questionPresentation'
import { postNative } from '../../lib/nativeBridge'
import { DIALOG_GLASS_OPTICS, useQuietDialogFocus } from '../../lib/glassOptics'
import { useLiveClock } from '../../hooks/useLiveClock'
import { useVirtualWindow } from '../../hooks/useVirtualWindow'

function SheetHeader({
  title,
  description,
  onClose,
}: {
  icon?: ReactNode
  title: ReactNode
  description?: ReactNode
  onClose: () => void
}) {
  return (
    <div className="flex items-start justify-between gap-3">
      <div className="min-w-0 flex-1">
        <GlassDialogTitle className="text-[16px] leading-[22px] font-semibold text-[var(--text)]">
          {title}
        </GlassDialogTitle>
        {description && (
          <GlassDialogDescription
            style={{ textWrap: 'wrap' }}
            className="!mt-1 text-[13px] leading-[1.55] text-[var(--muted)] !opacity-100"
          >
            {description}
          </GlassDialogDescription>
        )}
      </div>
      <button
        type="button"
        onClick={onClose}
        aria-label="关闭"
        className="w-8 h-8 rounded-full flex items-center justify-center text-[var(--muted)] hover:text-[var(--text)] hover:bg-[var(--nav-hover)] transition-colors cursor-pointer shrink-0 outline-none focus-visible:ring-2 focus-visible:ring-[var(--accent)]"
      >
        <X className="w-4 h-4" />
      </button>
    </div>
  )
}

/* 1. Meeting Info Dialog */
function MeetingInfoDialogInner({
  open,
  effectiveTheme = 'light',
  onOpenChange,
  snapshot,
  snapshotFailed,
  detectionPending,
  serverOffsetMs,
  nowMs,
  lastSyncLabel,
}: {
  open: boolean
  effectiveTheme?: 'light' | 'dark'
  onOpenChange: (open: boolean) => void
  snapshot: MeetingSnapshot | null
  snapshotFailed?: boolean
  detectionPending?: boolean
  serverOffsetMs: number
  nowMs?: number
  lastSyncLabel: string
}) {
  const meeting = snapshot?.meeting
  const liveNowMs = useLiveClock(
    Boolean(open && meeting?.state === 'active' && meeting.input_kind !== 'audio_file'),
    nowMs,
  )
  const duration = meeting ? meetingDurationInfo(meeting, serverOffsetMs, liveNowMs) : null
  const detection = detectionStatus(snapshot, snapshotFailed, detectionPending)
  const focusRef = useQuietDialogFocus(open)

  return (
    <GlassDialog open={open} onOpenChange={onOpenChange}>
      <GlassDialogContent
        dim={effectiveTheme === 'dark' ? 0.56 : 0.34}
        tint={0.92}
        blur={24}
        optics={DIALOG_GLASS_OPTICS}
        className="max-w-[472px] !rounded-[22px] !p-6"
      >
        <div ref={focusRef} tabIndex={-1} className="outline-none">
          <div className="flex flex-col gap-4">
            <SheetHeader
              icon={<Info className="w-5 h-5" strokeWidth={1.75} />}
              title="会议信息"
              description={meeting?.state === 'ended'
                ? '会议已结束，识别进度仅反映本场发言的问题识别状态。'
                : '暂停不影响已开始的查证。重试问题识别前，请先恢复自动查证。'}
              onClose={() => onOpenChange(false)}
            />
            <dl className="rounded-[12px] border border-[var(--line)] bg-[var(--panel)] p-3.5 grid grid-cols-[88px_minmax(0,1fr)] gap-x-3 gap-y-2.5 text-[13px]">
              <dt className="text-[var(--muted)]">会议时间</dt>
              <dd className="text-[var(--text)] tabular">
                {duration?.detail || (meeting?.created_at ? formatTime(meeting.created_at, true) : '—')}
              </dd>
              <dt className="text-[var(--muted)]">识别进度</dt>
              <dd className="text-[var(--text)]">{detection.label}</dd>
              <dt className="text-[var(--muted)]">会议文件夹</dt>
              <dd className="text-[var(--body-ink)] font-mono [overflow-wrap:anywhere] text-[12px]">
                {snapshot?.output_directory || meeting?.output_directory || meeting?.directory || '—'}
              </dd>
              <dt className="text-[var(--muted)]">同步状态</dt>
              <dd className="text-[var(--body-ink)]">{lastSyncLabel}</dd>
              {(snapshot?.speech_gaps?.length ?? 0) > 0 && (
                <>
                  <dt className="text-[var(--muted)]">转写记录</dt>
                  <dd className="text-[var(--body-ink)] space-y-1 text-[12px]">
                    <div>共 {snapshot?.speech_gaps?.length} 段未实时完成转写</div>
                    {(snapshot?.speech_gaps ?? []).slice(0, 5).map((gap, idx) => {
                      const startMs = gap.start_ms ?? gap.audio_start_ms
                      const endMs = gap.end_ms ?? gap.audio_end_ms
                      const range =
                        typeof startMs === 'number' && typeof endMs === 'number' && endMs >= startMs
                          ? `${audioTime(startMs)} - ${audioTime(endMs)}`
                          : ''
                      const reason =
                        (gap.code && SPEECH_GAP_REASONS[gap.code]) ||
                        gap.reason ||
                        gap.detail ||
                        '语音识别短暂中断'
                      return (
                        <div key={gap.id || `${gap.capture_epoch || 'gap'}-${startMs ?? idx}-${idx}`} className="text-[var(--muted)]">
                          {gap.source ? `[${SPEECH_SOURCE_LABELS[gap.source] || gap.source}] ` : ''}
                          {range ? `${range} · ` : ''}
                          {reason}
                        </div>
                      )
                    })}
                    {(snapshot?.speech_gaps?.length ?? 0) > 5 && (
                      <div className="text-[var(--muted)]">其余 {(snapshot?.speech_gaps?.length ?? 0) - 5} 段略</div>
                    )}
                  </dd>
                </>
              )}
            </dl>
            <div className="flex items-center justify-end pt-3 border-t border-[var(--line)]">
              <button
                type="button"
                onClick={() => onOpenChange(false)}
                className="mac-btn-secondary !px-4"
              >
                关闭
              </button>
            </div>
          </div>
        </div>
      </GlassDialogContent>
    </GlassDialog>
  )
}

/* 2. Activity Log Dialog */
export function MeetingInfoDialog(props: React.ComponentProps<typeof MeetingInfoDialogInner>) {
  return props.open ? <MeetingInfoDialogInner {...props} /> : null
}

function ActivityDialogInner({
  open,
  effectiveTheme = 'light',
  onOpenChange,
  snapshot,
}: {
  open: boolean
  effectiveTheme?: 'light' | 'dark'
  onOpenChange: (open: boolean) => void
  snapshot: MeetingSnapshot | null
}) {
  const items = snapshot?.activity ?? []
  const focusRef = useQuietDialogFocus(open)
  const getItemKey = useCallback(
    (idx: number) => String(items[idx]?.id || idx),
    [items],
  )
  const virtual = useVirtualWindow({
    count: items.length,
    estimateSize: 64,
    itemGap: 8,
    threshold: 40,
    overscan: 6,
    measureVariable: true,
    getItemKey,
    viewportHeightOverride: 360,
  })
  const visibleItems = virtual.isVirtualized
    ? items.slice(virtual.startIndex, virtual.endIndex)
    : items

  return (
    <GlassDialog open={open} onOpenChange={onOpenChange}>
      <GlassDialogContent
        dim={effectiveTheme === 'dark' ? 0.56 : 0.34}
        tint={0.92}
        blur={24}
        optics={DIALOG_GLASS_OPTICS}
        className="max-w-[520px] !rounded-[22px] !p-6"
      >
        <div ref={focusRef} tabIndex={-1} className="outline-none">
          <div className="flex flex-col gap-4">
            <SheetHeader
              icon={<Activity className="w-5 h-5" strokeWidth={1.75} />}
              title="运行记录"
              description="本场会议的自动转写、查证与归档事件"
              onClose={() => onOpenChange(false)}
            />
            <div
              ref={virtual.scrollRef}
              className="max-h-[360px] overflow-y-auto vera-scroll"
            >
              <ol
                className="space-y-2 text-[12.5px]"
                style={
                  virtual.isVirtualized
                    ? { paddingTop: virtual.paddingTop, paddingBottom: virtual.paddingBottom }
                    : undefined
                }
              >
                {items.length === 0 ? (
                  <li className="py-8 text-center text-[var(--muted)]">暂无运行记录。</li>
                ) : (
                  visibleItems.map((item, offset) => {
                    const idx = virtual.isVirtualized ? virtual.startIndex + offset : offset
                    const key = String(item.id || idx)
                    return (
                      <li
                        key={key}
                        ref={virtual.isVirtualized ? virtual.getItemRef(key) : undefined}
                        className="rounded-[12px] border border-[var(--line)] bg-[var(--panel)] px-3.5 py-2.5 space-y-0.5"
                      >
                        <div className="flex items-center justify-between gap-2 text-[11.5px] text-[var(--muted)]">
                          <span className="font-medium text-[var(--text)]">{item.title || item.kind || '事件'}</span>
                          <span className="tabular">{formatTime(item.at ?? item.timestamp, true)}</span>
                        </div>
                        {(item.message || item.detail) && (
                          <p className="text-[var(--body-ink)] leading-relaxed">{item.message || item.detail}</p>
                        )}
                      </li>
                    )
                  })
                )}
              </ol>
            </div>
            <div className="flex items-center justify-end pt-3 border-t border-[var(--line)]">
              <button
                type="button"
                onClick={() => onOpenChange(false)}
                className="mac-btn-secondary !px-4"
              >
                关闭
              </button>
            </div>
          </div>
        </div>
      </GlassDialogContent>
    </GlassDialog>
  )
}

interface RelatedPreview {
  anchor: string
  expected_revision: number
  preview_id: string
  section: 'decisions' | 'actions'
  before: string
  after: string
}

interface RevisionResult {
  preview?: RelatedPreview[]
  archive_pending?: boolean
}

const SECTION_LABELS: Record<string, string> = {
  topics: '讨论要点', decisions: '明确决定', actions: '后续行动', open_questions: '未决问题',
}

const RevisionDiff = React.memo(function RevisionDiff({
  before,
  after,
}: {
  before: string
  after: string
}) {
  const tokens = useMemo(() => computeTextDiff(before, after), [before, after])
  return (
    <>
      {tokens.map((tok, idx) => {
        if (tok.type === 'del') {
          return (
            <del
              key={idx}
              className="bg-[var(--diff-del-bg)] text-[var(--danger)] px-0.5 rounded line-through"
            >
              {tok.text}
            </del>
          )
        }
        if (tok.type === 'add') {
          return (
            <ins
              key={idx}
              className="bg-[var(--diff-add-bg)] text-[var(--success)] px-0.5 rounded no-underline font-medium"
            >
              {tok.text}
            </ins>
          )
        }
        return <span key={idx}>{tok.text}</span>
      })}
    </>
  )
})


export function ActivityDialog(props: React.ComponentProps<typeof ActivityDialogInner>) {
  return props.open ? <ActivityDialogInner {...props} /> : null
}

type EditableSummaryItem = {
  anchor: string
  section: string
  originalText: string
  currentText: string
  revision: number
  hasRevision: boolean
  stale: boolean
}

const SummaryAnchorSelect = React.memo(function SummaryAnchorSelect({
  items,
  value,
  disabled,
  onSelect,
}: {
  items: EditableSummaryItem[]
  value: string
  disabled: boolean
  onSelect: (anchor: string) => void
}) {
  return (
    <select
      id="summary-revision-select"
      disabled={disabled}
      value={value}
      onChange={(e) => onSelect(e.target.value)}
      className="mac-select w-full !border-[var(--border-strong)]"
    >
      {items.map((item) => (
        <option key={item.anchor} value={item.anchor}>
          {item.hasRevision ? '【已修订】' : ''}[{SECTION_LABELS[item.section] ?? '已修订'}] {item.currentText.slice(0, 44)}
        </option>
      ))}
    </select>
  )
})

function SummaryRevisionDialogInner({
  open,
  effectiveTheme = 'light',
  onOpenChange,
  meetingId,
  initialAnchor,
  api,
  onSaved,
}: {
  open: boolean
  effectiveTheme?: 'light' | 'dark'
  onOpenChange: (open: boolean) => void
  meetingId: string
  initialAnchor?: string
  api: <T = unknown>(path: string, opts?: { method?: 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE'; body?: unknown }) => Promise<T>
  onSaved: (archivePending?: boolean) => void
}) {
  const [listing, setListing] = useState<SummaryRevisionsResponse | null>(null)
  const [anchor, setAnchor] = useState('')
  const [draft, setDraft] = useState('')
  const deferredDraft = React.useDeferredValue(draft)
  const [loading, setLoading] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [preview, setPreview] = useState<RelatedPreview[]>([])
  const [checked, setChecked] = useState<string[]>([])
  const session = React.useRef(0)
  const focusRef = useQuietDialogFocus(open)

  // Backend moves revised anchors from `points` into `revisions` (mutually exclusive) — combine both!
  const { allEditableItems, editableByAnchor } = useMemo(() => {
    const items: EditableSummaryItem[] = [
      ...(listing?.revisions ?? []).map((rev) => ({
        anchor: rev.anchor,
        section: rev.section || '已修订',
        originalText: rev.original_text ?? rev.text,
        currentText: rev.text,
        revision: rev.revision,
        hasRevision: true,
        stale: rev.current_basis === false || Boolean(rev.stale),
      })),
      ...(listing?.points ?? []).map((pt) => ({
        anchor: pt.anchor,
        section: pt.section,
        originalText: pt.original_text ?? pt.text,
        currentText: pt.current_text ?? pt.text,
        revision: pt.revision ?? 0,
        hasRevision: false,
        stale: Boolean(pt.stale),
      })),
    ]
    const byAnchor = new Map<string, EditableSummaryItem>()
    for (let i = 0; i < items.length; i++) {
      if (!byAnchor.has(items[i].anchor)) byAnchor.set(items[i].anchor, items[i])
    }
    return { allEditableItems: items, editableByAnchor: byAnchor }
  }, [listing])

  const loadListing = async (id: number) => {
    setListing(null)
    setAnchor('')
    setDraft('')
    setPreview([])
    setChecked([])
    setBusy(false)
    if (!meetingId) return
    setLoading(true)
    setError('')
    try {
      const res = await api<SummaryRevisionsResponse>(
        `/live/v2/meetings/${encodeURIComponent(meetingId)}/summary-revisions`,
      )
      if (id !== session.current) return
      setListing(res)
      const combined = [
        ...(res.revisions ?? []).map((rev) => ({
          anchor: rev.anchor,
          text: rev.text,
        })),
        ...(res.points ?? []).map((pt) => ({
          anchor: pt.anchor,
          text: pt.current_text ?? pt.text,
        })),
      ]
      const first =
        (initialAnchor && combined.find((c) => c.anchor === initialAnchor)) || combined[0]
      setAnchor(first?.anchor || '')
      setDraft(first?.text || '')
    } catch (err) {
      if (id === session.current) setError(err instanceof Error ? err.message : '读取纪要段落失败')
    } finally {
      if (id === session.current) setLoading(false)
    }
  }

  useEffect(() => {
    if (open) void loadListing(session.current)
    return () => { session.current += 1 }
  }, [open, meetingId, initialAnchor])

  const selectedItem = editableByAnchor.get(anchor)
  const originalText = selectedItem?.originalText ?? ''
  const baselineText = selectedItem?.currentText ?? originalText
  const isReadOnly = Boolean(selectedItem?.stale || listing?.history_only)
  const existingRev = selectedItem?.hasRevision ? selectedItem : undefined
  const hasChangedFromBaseline = draft.trim() !== baselineText.trim()
  const hasChangedFromOriginal = draft.trim() !== originalText.trim()

  const handleSelectAnchor = React.useCallback((nextAnchor: string) => {
    setAnchor(nextAnchor)
    setError('')
    const item = editableByAnchor.get(nextAnchor)
    setDraft(item?.currentText ?? '')
  }, [editableByAnchor])

  const handleSave = async (onlyThis = false) => {
    const id = session.current
    const reviewing = preview.length > 0
    if (reviewing && !onlyThis && !checked.length) return
    const related = onlyThis ? [] : preview
      .filter((item) => checked.includes(item.anchor))
      .map(({ anchor, expected_revision, preview_id }) => ({ anchor, expected_revision, preview_id }))
    if (!anchor || !draft.trim() || !hasChangedFromBaseline || isReadOnly || busy) return
    setBusy(true)
    setError('')
    try {
      const result = await api<RevisionResult>(
        `/live/v2/meetings/${encodeURIComponent(meetingId)}/summary-revisions/${encodeURIComponent(anchor)}`,
        {
          method: 'PUT',
          body: {
            expected_revision: selectedItem?.revision ?? 0,
            ...(listing?.summary_version ? { summary_version: listing.summary_version } : {}),
            text: draft.trim(),
            ...(!reviewing && !existingRev && selectedItem?.section === 'topics' ? { preview_if_related: true } : {}),
            ...(related.length ? { related } : {}),
          },
        },
      )
      if (id !== session.current) return
      if (result.preview?.length) {
        setChecked([])
        setPreview(result.preview)
        return
      }
      onSaved(result.archive_pending)
      onOpenChange(false)
    } catch (err) {
      if (id === session.current) setError(err instanceof Error ? err.message : '保存修订失败')
    } finally {
      if (id === session.current) setBusy(false)
    }
  }

  const handleWithdraw = async () => {
    const id = session.current
    if (!anchor || !existingRev || busy) return
    setBusy(true)
    setError('')
    try {
      const result = await api<RevisionResult>(
        `/live/v2/meetings/${encodeURIComponent(meetingId)}/summary-revisions/${encodeURIComponent(anchor)}`,
        {
          method: 'DELETE',
          body: { expected_revision: existingRev.revision },
        },
      )
      if (id !== session.current) return
      onSaved(result.archive_pending)
      onOpenChange(false)
    } catch (err) {
      if (id === session.current) setError(err instanceof Error ? err.message : '撤回修订失败')
    } finally {
      if (id === session.current) setBusy(false)
    }
  }

  return (
    <GlassDialog open={open} onOpenChange={onOpenChange}>
      <GlassDialogContent
        dim={effectiveTheme === 'dark' ? 0.56 : 0.34}
        tint={0.92}
        blur={24}
        optics={DIALOG_GLASS_OPTICS}
        className="max-w-[580px] !rounded-[22px] !p-6"
      >
        <div ref={focusRef} tabIndex={-1} className="min-h-0 flex flex-col outline-none">
          <form id="summary-revision-form" onSubmit={(e) => { e.preventDefault(); void handleSave() }} className="flex min-h-0 flex-col gap-4">
            <SheetHeader
              icon={<PencilLine className="w-5 h-5" strokeWidth={1.75} />}
              title={listing?.history_only ? '旧版人工修订' : preview.length ? '核对关联段落' : '修订纪要'}
              description={listing?.history_only ? '旧版修订可以查看和撤回。当前纪要请在正文中编辑。' : preview.length
                ? '尚未保存。这些段落引用了同一段原话，请确认是否指同一事物。只同步你勾选的段落。'
                : '原始转写不变。首次更正讨论要点中的术语时，可核对同源的决定和行动。已授权的会后学习会使用修订。'}
              onClose={() => onOpenChange(false)}
            />

            {preview.length > 0 ? (
              <div className="min-h-0 overflow-y-auto vera-scroll space-y-3 text-[13px] break-words leading-relaxed">
                <p className="font-medium">讨论要点</p>
                <p><RevisionDiff before={baselineText} after={draft.trim()} /></p>
                {preview.map((item) => (
                  <label key={item.anchor} className="flex cursor-pointer items-start gap-2 border-t border-[var(--line)] pt-3">
                    <input
                      className="mt-1 shrink-0"
                      type="checkbox"
                      disabled={busy}
                      checked={checked.includes(item.anchor)}
                      onChange={(e) => setChecked(e.target.checked
                        ? [...checked, item.anchor]
                        : checked.filter((value) => value !== item.anchor))}
                    />
                    <span className="min-w-0">
                      <span className="block font-medium">{SECTION_LABELS[item.section]}</span>
                      <RevisionDiff before={item.before} after={item.after} />
                    </span>
                  </label>
                ))}
              </div>
            ) : loading ? (
              <p className="text-[13px] text-[var(--muted)] py-6">正在加载可修订段落…</p>
            ) : allEditableItems.length === 0 ? (
              <p className="text-[13px] text-[var(--muted)] py-6">当前会议尚无可修订的纪要段落。</p>
            ) : (
              <div className="min-h-0 overflow-y-auto vera-scroll space-y-3.5 text-[13px]">
                <div className="space-y-1.5">
                  <label
                    htmlFor="summary-revision-select"
                    className="block text-[12.5px] font-medium text-[var(--body-ink)]"
                  >
                    选择段落
                  </label>
                  <SummaryAnchorSelect
                    items={allEditableItems}
                    value={anchor}
                    disabled={busy}
                    onSelect={handleSelectAnchor}
                  />
                </div>

                <div className="space-y-1.5">
                  <div className="flex items-center justify-between gap-2">
                    <label
                      htmlFor="summary-revision-text"
                      className="text-[12.5px] font-medium text-[var(--body-ink)]"
                    >
                      修订内容
                    </label>
                    <span className="text-[11.5px] text-[var(--muted)] tabular">{draft.length} 字</span>
                  </div>
                  <textarea
                    id="summary-revision-text"
                    rows={4}
                    maxLength={1200}
                    readOnly={isReadOnly || busy}
                    value={draft}
                    onChange={(e) => setDraft(e.target.value)}
                    className="mac-textarea"
                  />
                </div>

                {!listing?.history_only && <div className="rounded-[12px] border border-[var(--line)] bg-[var(--panel)] p-3.5 space-y-1.5">
                  <div className="flex items-center justify-between text-[11.5px] text-[var(--muted)]">
                    <span>改动对比</span>
                    <span>{hasChangedFromOriginal ? '已修改' : '未改动'}</span>
                  </div>
                  <div className="text-[13px] leading-relaxed whitespace-pre-wrap text-[var(--body-ink)] max-h-36 overflow-y-auto vera-scroll">
                    <RevisionDiff before={originalText} after={deferredDraft} />
                  </div>
                </div>}
              </div>
            )}
            {error && <p role="alert" className="text-[12.5px] text-[var(--danger)]">{error}</p>}

            {preview.length ? (
              <div className="flex flex-wrap items-center justify-end gap-2.5 pt-3 border-t border-[var(--line)]">
                <button type="button" className="mr-auto mac-btn-ghost" disabled={busy}
                  onClick={() => { setPreview([]); setChecked([]); setError('') }}>
                  返回修改
                </button>
                <button type="button" className="mac-btn-secondary" disabled={busy} onClick={() => void handleSave(true)}>
                  只保存讨论要点
                </button>
                <button type="submit" className="mac-btn-primary" disabled={busy || !checked.length}>
                  {busy ? '保存中…' : `保存并同步 ${checked.length} 项`}
                </button>
              </div>
            ) : (
              <div className="flex flex-wrap items-center justify-end gap-2.5 pt-3 border-t border-[var(--line)]">
                {!isReadOnly && (
                  <button
                    type="button"
                    disabled={!hasChangedFromOriginal || busy}
                    onClick={() => setDraft(originalText)}
                    className="mr-auto mac-btn-ghost !text-[12.5px]"
                  >
                    <RotateCcw className="w-3.5 h-3.5" />
                    恢复原文
                  </button>
                )}
                {existingRev && (
                  <button
                    type="button"
                    disabled={busy}
                    onClick={() => void handleWithdraw()}
                    className="mac-btn-secondary !text-[var(--danger)] !border-[var(--danger-line)]"
                  >
                    撤回修订
                  </button>
                )}
                <button
                  type="button"
                  onClick={() => onOpenChange(false)}
                  className="mac-btn-secondary !px-4"
                >
                  关闭
                </button>
                {!isReadOnly && (
                  <button
                    type="submit"
                    disabled={busy || !hasChangedFromBaseline || !draft.trim()}
                    className="mac-btn-primary !px-4"
                  >
                    {busy ? '保存中…' : '保存修订'}
                  </button>
                )}
              </div>
            )}
          </form>
        </div>
      </GlassDialogContent>
    </GlassDialog>
  )
}

/* 4. Transcript Source Dialog (Relisten Audio + Locate + Edit Correction) */
export function SummaryRevisionDialog(props: React.ComponentProps<typeof SummaryRevisionDialogInner>) {
  return props.open ? <SummaryRevisionDialogInner {...props} /> : null
}

function TranscriptSourceDialogInner({
  open,
  effectiveTheme = 'light',
  onOpenChange,
  meetingId,
  segmentId,
  expectedRevision,
  isOwner,
  nativeAvailable,
  api,
  onLocate,
  onCorrected,
}: {
  open: boolean
  effectiveTheme?: 'light' | 'dark'
  onOpenChange: (open: boolean) => void
  meetingId: string
  segmentId: string
  expectedRevision?: number
  isOwner: boolean
  nativeAvailable: boolean
  api: <T = unknown>(path: string, opts?: { method?: 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE'; body?: unknown; fresh?: boolean }) => Promise<T>
  onLocate: (segmentId: string) => void
  onCorrected: () => void
}) {
  const [detail, setDetail] = useState<TranscriptSourceDetail | null>(null)
  const playbackRequest = React.useRef<string | null>(null)
  const [editing, setEditing] = useState(false)
  const [draft, setDraft] = useState('')
  const [loading, setLoading] = useState(false)
  const [busy, setBusy] = useState(false)
  const [status, setStatus] = useState('')
  const focusRef = useQuietDialogFocus(open)

  // Replaying replaces the previous native request. Only retire the latest
  // request sent by this dialog when its audio or revision becomes unavailable.
  React.useLayoutEffect(() => () => {
    const requestId = playbackRequest.current
    if (!requestId) return
    playbackRequest.current = null
    postNative({ action: 'stopTranscriptSource', requestId })
  }, [detail?.revision, detail?.recording_id, detail?.audio_unavailable_reason, nativeAvailable])

  useEffect(() => {
    if (!open || !meetingId || !segmentId) return
    let active = true
    setDetail(null)
    setDraft('')
    setEditing(false)
    setStatus('')
    setLoading(true)
    void (async () => {
      try {
        const res = await api<TranscriptSourceDetail>(
          `/live/v2/meetings/${encodeURIComponent(meetingId)}/transcript/${encodeURIComponent(segmentId)}`,
          ...(expectedRevision !== undefined ? [{ fresh:true }] : []),
        )
        if (!active) return
        if (expectedRevision !== undefined && res.revision !== expectedRevision) { setStatus("原话已更正；当前版本与纪要所引版本不同，不能当作同一条依据。"); return }
        setDetail(res)
        setDraft(res.text || '')
      } catch (err) {
        if (active) setStatus(err instanceof Error ? err.message : '读取会议原话失败')
      } finally {
        if (active) setLoading(false)
      }
    })()
    return () => { active = false }
  }, [open, meetingId, segmentId, expectedRevision, api])

  const handleSave = async (e: React.FormEvent) => {
    e.preventDefault()
    if (expectedRevision !== undefined || !isOwner || !detail || !draft.trim() || busy) return
    setBusy(true)
    setStatus('')
    try {
      const res = await api<TranscriptSourceDetail>(
        `/live/v2/meetings/${encodeURIComponent(meetingId)}/transcript/${encodeURIComponent(segmentId)}`,
        {
          method: 'PUT',
          body: { expected_revision: detail.revision, text: draft.trim() },
        },
      )
      setDetail(res)
      setDraft(res.text)
      setEditing(false)
      setStatus('已保存原话更正。')
      onCorrected()
    } catch (err) {
      setStatus(err instanceof Error ? err.message : '保存更正失败')
    } finally {
      setBusy(false)
    }
  }

  return (
    <GlassDialog open={open} onOpenChange={onOpenChange}>
      <GlassDialogContent
        dim={effectiveTheme === 'dark' ? 0.56 : 0.34}
        tint={0.92}
        blur={24}
        optics={DIALOG_GLASS_OPTICS}
        className="max-w-[540px] !rounded-[22px] !p-6"
      >
        <div ref={focusRef} tabIndex={-1} className="outline-none">
          <form onSubmit={handleSave} className="flex flex-col gap-4">
            <SheetHeader
              icon={<AudioLines className="w-5 h-5" strokeWidth={1.75} />}
              title="会议原话"
              description={
                detail
                  ? [
                      detail.source ? SPEECH_SOURCE_LABELS[detail.source] || detail.source : '',
                      formatTime(detail.occurred_at ?? detail.received_at, true),
                      `版本 v${detail.revision}`,
                    ]
                      .filter(Boolean)
                      .join(' · ')
                  : loading
                    ? '正在读取…'
                    : undefined
              }
              onClose={() => onOpenChange(false)}
            />

            <textarea
              rows={5}
              maxLength={5000}
              readOnly={!editing}
              value={draft}
              onChange={(e) => setDraft(e.target.value)}
              className="mac-textarea"
            />

            {status && <p role="status" className="text-[12.5px] text-[var(--body-ink)]">{status}</p>}

            <div className="flex flex-wrap items-center justify-end gap-2 pt-3 border-t border-[var(--line)]">
              {nativeAvailable && detail && (!detail.recording_id || detail.audio_unavailable_reason) && (
                <span role="status" className="mr-auto text-xs text-[var(--muted)]">{detail.audio_unavailable_reason||'此条原话没有可核对的本机音轨，不能回听。'}</span>
              )}
              {nativeAvailable && detail?.recording_id && !detail.audio_unavailable_reason && (
                <button
                  type="button"
                  title={detail.playback_via === 'merged_audio' ? '从完整会议录音播放此片段' : undefined}
                  onClick={() => {
                    const requestId = crypto.randomUUID()
                    if (postNative({
                      action: 'playTranscriptSource', meetingId, segmentId, revision: detail.revision, requestId,
                    })) playbackRequest.current = requestId
                  }}
                  className="mac-btn-secondary"
                >
                  <Play className="w-3.5 h-3.5" />
                  听这一段
                </button>
              )}
              <button
                type="button"
                disabled={!detail}
                onClick={() => {
                  if(!detail)return
                  onOpenChange(false)
                  onLocate(segmentId)
                }}
                className="mac-btn-secondary"
              >
                <MapPin className="w-3.5 h-3.5" />
                定位转写
              </button>
              {isOwner && expectedRevision === undefined && detail && detail.can_correct !== false && !editing && (
                <button
                  type="button"
                  onClick={() => setEditing(true)}
                  className="mac-btn-secondary"
                >
                  更正原话
                </button>
              )}
              {editing && (
                <button
                  type="submit"
                  disabled={busy || !draft.trim()}
                  className="mac-btn-primary !px-4"
                >
                  {busy ? '保存中…' : '保存更正'}
                </button>
              )}
              <button
                type="button"
                onClick={() => onOpenChange(false)}
                className="mac-btn-secondary !px-4"
              >
                关闭
              </button>
            </div>
          </form>
        </div>
      </GlassDialogContent>
    </GlassDialog>
  )
}

/* 5. Question Add / Edit Dialog */
export function TranscriptSourceDialog(props: React.ComponentProps<typeof TranscriptSourceDialogInner>) {
  if (!props.open) return null
  // A late correction from the previous source must not replace the new one's audio.
  const key = JSON.stringify([props.meetingId, props.segmentId, props.expectedRevision])
  return <TranscriptSourceDialogInner key={key} {...props} />
}

function QuestionDialogInner({
  open,
  effectiveTheme = 'light',
  onOpenChange,
  prefill,
  editingQuestion,
  auditPromoteContext = null,
  isOwner = true,
  otherConfirmedTermCount = 0,
  hasExistingSummary = false,
  onSubmit,
}: {
  open: boolean
  effectiveTheme?: 'light' | 'dark'
  onOpenChange: (open: boolean) => void
  prefill: string
  editingQuestion: QuestionRecord | null
  auditPromoteContext?: AuditPromoteContext | null
  isOwner?: boolean
  otherConfirmedTermCount?: number
  hasExistingSummary?: boolean
  onSubmit: (opts: {
    title: string
    publicQuery: string
    forceWeb: boolean
    applyTermsToSummary: boolean
  }) => Promise<void>
}) {
  const [title, setTitle] = useState('')
  const [publicQuery, setPublicQuery] = useState('')
  const [forceWeb, setForceWeb] = useState(false)
  const [applyTermsToSummary, setApplyTermsToSummary] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const focusRef = useQuietDialogFocus(open)

  useEffect(() => {
    if (open) {
      if (auditPromoteContext) {
        setTitle(auditPromoteContext.initialTitle)
        setPublicQuery('')
        setForceWeb(false)
        setApplyTermsToSummary(false)
      } else {
        setTitle(editingQuestion?.title ?? prefill ?? '')
        setPublicQuery(editingQuestion?.public_query ?? '')
        setForceWeb(Boolean(editingQuestion?.web_search_requested))
        setApplyTermsToSummary(hasActiveSummaryTermCorrection(editingQuestion))
      }
      setError('')
    }
  }, [
    open,
    prefill,
    editingQuestion?.id,
    editingQuestion?.version,
    auditPromoteContext?.itemId,
    auditPromoteContext?.generation,
  ])

  const publicQueryRequired = Boolean(
    auditPromoteContext &&
      (auditPromoteContext.route === 'public' || auditPromoteContext.route === 'mixed' || forceWeb),
  )

  const originTitle = (editingQuestion?.original_title ?? editingQuestion?.title ?? '').trim()
  const titleChangedFromOrigin = Boolean(editingQuestion) && title.trim() !== '' && title.trim() !== originTitle
  const hasTranscriptBasis = Boolean(
    editingQuestion &&
      Array.isArray(editingQuestion.source_refs) &&
      editingQuestion.source_refs.length > 0 &&
      !editingQuestion.basis_stale,
  )
  const hasActiveTermCorrection = hasActiveSummaryTermCorrection(editingQuestion)
  const atTermLimit = !hasActiveTermCorrection && otherConfirmedTermCount >= 12
  const canToggleSummaryTerm = Boolean(
    isOwner && editingQuestion && titleChangedFromOrigin && hasTranscriptBasis && !atTermLimit,
  )
  const showSummaryTermOption = Boolean(
    isOwner && editingQuestion && (titleChangedFromOrigin || applyTermsToSummary),
  )

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!title.trim() || busy) return
    if (publicQueryRequired && !publicQuery.trim()) {
      setError('请先填写允许发往搜索服务的脱敏公开检索词')
      return
    }
    setBusy(true)
    setError('')
    try {
      await onSubmit({
        title: title.trim(),
        publicQuery: publicQuery.trim(),
        forceWeb,
        applyTermsToSummary: canToggleSummaryTerm ? applyTermsToSummary : false,
      })
      onOpenChange(false)
    } catch (err) {
      setError(err instanceof Error ? err.message : '提交问题失败')
    } finally {
      setBusy(false)
    }
  }

  return (
    <GlassDialog open={open} onOpenChange={onOpenChange}>
      <GlassDialogContent
        dim={effectiveTheme === 'dark' ? 0.56 : 0.34}
        tint={0.92}
        blur={24}
        optics={DIALOG_GLASS_OPTICS}
        className="max-w-[492px] !rounded-[22px] !p-6"
      >
        <div ref={focusRef} tabIndex={-1} className="outline-none">
          <form id="question-form" onSubmit={handleSubmit} className="flex flex-col gap-4">
            <SheetHeader
              icon={<HelpCircle className="w-5 h-5" strokeWidth={1.75} />}
              title={
                auditPromoteContext
                  ? '转为查证问题'
                  : editingQuestion
                    ? '修改查证问题'
                    : '添加查证问题'
              }
              description={
                auditPromoteContext
                  ? '核对问题标题与可公开检索词后，将作为独立查证任务加入队列'
                  : '提交后 Vera 会检索可靠依据并整理带出处的参考回答'
              }
              onClose={() => onOpenChange(false)}
            />
            <div className="space-y-3.5 text-[13px]">
              {auditPromoteContext && auditPromoteContext.sourceRefs.length > 0 && (
                <div className="rounded-xl border border-[var(--line)] bg-[var(--panel)] px-3 py-2.5 space-y-1.5">
                  <p className="text-[11.5px] font-medium text-[var(--body-ink)]/85">关联原话依据（只读）</p>
                  <div className="max-h-[128px] overflow-y-auto vera-scroll space-y-2 pr-1.5 pb-1.5 text-[12px] text-[var(--body-ink)]">
                    {auditPromoteContext.sourceRefs.map((ref, idx) => (
                      <p key={`${ref.segment_id}-${idx}`} className="border-l-2 border-[var(--line)] pl-2.5 leading-[20px]">
                        {ref.quote || '（无原话摘录）'}
                      </p>
                    ))}
                  </div>
                </div>
              )}
              <div className="space-y-1.5">
                <label htmlFor="question-input" className="block text-[12.5px] font-medium text-[var(--body-ink)]">
                  想查证什么？
                </label>
                <textarea
                  id="question-input"
                  rows={3}
                  maxLength={300}
                  required
                  value={title}
                  onChange={(e) => setTitle(e.target.value)}
                  placeholder="例如：当前对工作流有哪些定义？请给出可靠来源和适用范围。"
                  className="mac-textarea !bg-[var(--surface)]"
                />
              </div>
              <div className="space-y-1.5">
                <label
                  htmlFor="new-public-query"
                  className={`block text-[12.5px] ${
                    publicQueryRequired
                      ? 'font-medium text-[var(--body-ink)]'
                      : 'text-[var(--body-ink)]/85'
                  }`}
                >
                  可公开的搜索词
                  <span className="font-normal text-[var(--muted)]">
                    {publicQueryRequired
                      ? '（必填，仅填写允许外发的脱敏内容）'
                      : '（可选，仅填写允许外发的内容）'}
                  </span>
                </label>
                <input
                  id="new-public-query"
                  maxLength={128}
                  required={publicQueryRequired}
                  value={publicQuery}
                  onChange={(e) => setPublicQuery(e.target.value)}
                  placeholder={
                    publicQueryRequired
                      ? '请填写允许发往搜索服务的脱敏公开检索词'
                      : auditPromoteContext
                        ? '勾选下方「本次必须联网查证」后填写，留空则按内部记录核验'
                        : '留空则按会议权限自动处理'
                  }
                  className="mac-field !bg-[var(--surface)]"
                />
              </div>
              <label className="flex items-center gap-2.5 text-[12.5px] text-[var(--body-ink)] cursor-pointer select-none">
                <input
                  type="checkbox"
                  checked={forceWeb}
                  onChange={(e) => setForceWeb(e.target.checked)}
                  className="mac-checkbox"
                />
                <span>本次必须联网查证</span>
              </label>
              {showSummaryTermOption && (
                <div className="space-y-1 rounded-xl border border-[var(--line)] bg-[var(--panel)] px-3 py-2.5">
                  <label
                    className={`flex items-center gap-2.5 text-[12.5px] select-none ${
                      canToggleSummaryTerm
                        ? 'text-[var(--body-ink)] cursor-pointer'
                        : 'text-[var(--muted)] cursor-not-allowed'
                    }`}
                  >
                    <input
                      id="apply-terms-to-summary"
                      type="checkbox"
                      disabled={!canToggleSummaryTerm}
                      checked={canToggleSummaryTerm ? applyTermsToSummary : false}
                      onChange={(e) => setApplyTermsToSummary(e.target.checked)}
                      className="mac-checkbox"
                    />
                    <span>
                      将修正后的术语/型号用于本场纪要
                      {hasTranscriptBasis && otherConfirmedTermCount > 0 && (
                        <span className="ml-1 text-[11.5px] text-[var(--muted)] mono-num">
                          （本场已有 {otherConfirmedTermCount}/12 条）
                        </span>
                      )}
                    </span>
                  </label>
                  <p className="pl-6 text-[11.5px] text-[var(--muted)] leading-relaxed">
                    {!hasTranscriptBasis
                      ? '仅关联本场有效原话的问题支持同步到本场纪要；无原话来源的手动问题不会进入纪要。'
                      : atTermLimit
                        ? '本场已确认 12 条纪要术语更正（已达上限），请先取消其他问题上的确认后再启用。'
                        : hasExistingSummary
                          ? '已保存的纪要不会自动改写；确认后将在下次重新生成本场纪要时提供给模型参考（请核对正文），保留原始转写与录音，不写入全局记忆。'
                          : '仅在下次生成本场纪要时提供给模型参考（请核对正文），保留原始转写与录音，不写入全局记忆。'}
                  </p>
                </div>
              )}
              {error && <p className="text-[12.5px] text-[var(--danger)]">{error}</p>}
            </div>
            <div className="flex items-center justify-end gap-2.5 pt-3 border-t border-[var(--line)]">
              <button
                type="button"
                onClick={() => onOpenChange(false)}
                className="mac-btn-secondary !px-4"
              >
                取消
              </button>
              <button
                type="submit"
                disabled={busy || !title.trim() || (publicQueryRequired && !publicQuery.trim())}
                className="mac-btn-primary !px-4 disabled:!bg-[var(--accent-soft)] disabled:!text-[var(--accent-ink)]/70 disabled:!border-[var(--accent-line,var(--line))]"
              >
                {busy
                  ? '提交中…'
                  : auditPromoteContext
                    ? '确认转为查证'
                    : editingQuestion
                      ? '保存修改'
                      : '开始查证'}
              </button>
            </div>
          </form>
        </div>
      </GlassDialogContent>
    </GlassDialog>
  )
}

/* 6. Public Search Query Dialog */
export function QuestionDialog(props: React.ComponentProps<typeof QuestionDialogInner>) {
  return props.open ? <QuestionDialogInner {...props} /> : null
}

function SearchQueryDialogInner({
  open,
  effectiveTheme = 'light',
  onOpenChange,
  question,
  onSubmit,
}: {
  open: boolean
  effectiveTheme?: 'light' | 'dark'
  onOpenChange: (open: boolean) => void
  question: QuestionRecord | null
  onSubmit: (q: QuestionRecord, publicQuery: string) => Promise<void>
}) {
  const [query, setQuery] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const focusRef = useQuietDialogFocus(open)

  useEffect(() => {
    if (open && question) {
      setQuery(question.public_query || '')
      setError('')
    }
  }, [open, question?.id])

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!question || !query.trim() || busy) return
    setBusy(true)
    setError('')
    try {
      await onSubmit(question, query.trim())
      onOpenChange(false)
    } catch (err) {
      setError(err instanceof Error ? err.message : '提交检索词失败')
    } finally {
      setBusy(false)
    }
  }

  return (
    <GlassDialog open={open} onOpenChange={onOpenChange}>
      <GlassDialogContent
        dim={effectiveTheme === 'dark' ? 0.56 : 0.34}
        tint={0.92}
        blur={24}
        optics={DIALOG_GLASS_OPTICS}
        className="max-w-[472px] !rounded-[22px] !p-6"
      >
        <div ref={focusRef} tabIndex={-1} className="outline-none">
          <form id="search-query-form" onSubmit={handleSubmit} className="flex flex-col gap-4">
            <SheetHeader
              icon={<Search className="w-5 h-5" strokeWidth={1.75} />}
              title="公开检索词"
              description={question?.title}
              onClose={() => onOpenChange(false)}
            />
            <div className="space-y-1.5">
              <label htmlFor="public-query-input" className="block text-[12.5px] font-medium text-[var(--body-ink)]">
                允许发送到搜索服务的内容
              </label>
              <textarea
                id="public-query-input"
                rows={3}
                maxLength={128}
                required
                value={query}
                onChange={(e) => setQuery(e.target.value)}
                placeholder="使用可公开的表述"
                className="mac-textarea"
              />
              {error && <p className="text-[12.5px] text-[var(--danger)]">{error}</p>}
            </div>
            <div className="flex items-center justify-end gap-2.5 pt-3 border-t border-[var(--line)]">
              <button
                type="button"
                onClick={() => onOpenChange(false)}
                className="mac-btn-secondary !px-4"
              >
                取消
              </button>
              <button
                type="submit"
                disabled={busy || !query.trim()}
                className="mac-btn-primary !px-4"
              >
                用此词联网查证
              </button>
            </div>
          </form>
        </div>
      </GlassDialogContent>
    </GlassDialog>
  )
}

/* 7. Memory Feedback Dialog */
export function SearchQueryDialog(props: React.ComponentProps<typeof SearchQueryDialogInner>) {
  return props.open ? <SearchQueryDialogInner {...props} /> : null
}

function MemoryFeedbackDialogInner({
  open,
  effectiveTheme = 'light',
  onOpenChange,
  target,
  api,
  onSubmitted,
}: {
  open: boolean
  effectiveTheme?: 'light' | 'dark'
  onOpenChange: (open: boolean) => void
  target: {
    meetingId: string
    surface: 'summary' | 'answer'
    sessionId?: string
    turnId?: string
    sourceMeetingId?: string
  } | null
  api: <T = unknown>(path: string, opts?: { method?: 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE'; body?: unknown }) => Promise<T>
  onSubmitted: () => void
}) {
  const [styles, setStyles] = useState<Array<{ key: string; value: string; label: string }>>([])
  const [choice, setChoice] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const focusRef = useQuietDialogFocus(open)

  useEffect(() => {
    if (!open) return
    let cancelled = false
    setError('')
    void (async () => {
      try {
        const res = await api<MemoryPreferencesResponse>('/live/v2/settings/memory')
        if (cancelled) return
        const list = (res.styles ?? []).flatMap((group) =>
          group.options && group.options.length > 0
            ? group.options.map((opt) => ({
                key: group.key,
                value: opt.value,
                label: `${group.label} · ${opt.label}`,
              }))
            : [
                {
                  key: group.key || group.id || 'style',
                  value: group.value || group.key || group.label,
                  label: group.label,
                },
              ],
        )
        setStyles(list)
        if (list[0]) setChoice(`${list[0].key}::${list[0].value}`)
      } catch (err) {
        if (cancelled) return
        setError(err instanceof Error ? err.message : '加载写法选项失败')
      }
    })()
    return () => {
      cancelled = true
    }
  }, [open])

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!target || !choice || busy) return
    const [key, value] = choice.split('::')
    setBusy(true)
    setError('')
    try {
      await api(`/live/v2/meetings/${encodeURIComponent(target.meetingId)}/memory-feedback`, {
        method: 'POST',
        body: {
          key,
          value,
          surface: target.surface,
          ...(target.sessionId ? { session_id: target.sessionId } : {}),
          ...(target.turnId ? { turn_id: target.turnId } : {}),
          ...(target.sourceMeetingId ? { source_meeting_id: target.sourceMeetingId } : {}),
        },
      })
      onSubmitted()
      onOpenChange(false)
    } catch (err) {
      setError(err instanceof Error ? err.message : '提交反馈失败')
    } finally {
      setBusy(false)
    }
  }

  return (
    <GlassDialog open={open} onOpenChange={onOpenChange}>
      <GlassDialogContent
        dim={effectiveTheme === 'dark' ? 0.56 : 0.34}
        tint={0.92}
        blur={24}
        optics={DIALOG_GLASS_OPTICS}
        className="max-w-[448px] !rounded-[22px] !p-6"
      >
        <div ref={focusRef} tabIndex={-1} className="outline-none">
          <form id="memory-feedback-form" onSubmit={handleSubmit} className="flex flex-col gap-4">
            <SheetHeader
              icon={<SlidersHorizontal className="w-5 h-5" strokeWidth={1.75} />}
              title="反馈写法"
              description="反馈只保存在本机。多次反馈同一偏好后，可到「设置 → 记忆 → 写作偏好与习惯」确认。"
              onClose={() => onOpenChange(false)}
            />
            <div className="space-y-1.5">
              <label htmlFor="memory-feedback-choice" className="block text-[12.5px] font-medium text-[var(--body-ink)]">
                希望怎样写？
              </label>
              <select
                id="memory-feedback-choice"
                required
                value={choice}
                onChange={(e) => setChoice(e.target.value)}
                className="mac-select w-full"
              >
                {styles.map((s) => (
                  <option key={`${s.key}::${s.value}`} value={`${s.key}::${s.value}`}>
                    {s.label}
                  </option>
                ))}
              </select>
              {error && <p className="text-[12.5px] text-[var(--danger)]">{error}</p>}
            </div>
            <div className="flex items-center justify-end gap-2.5 pt-3 border-t border-[var(--line)]">
              <button
                type="button"
                onClick={() => onOpenChange(false)}
                className="mac-btn-secondary !px-4"
              >
                取消
              </button>
              <button
                type="submit"
                disabled={busy || !choice}
                className="mac-btn-primary !px-4"
              >
                提交反馈
              </button>
            </div>
          </form>
        </div>
      </GlassDialogContent>
    </GlassDialog>
  )
}

export function MemoryFeedbackDialog(props: React.ComponentProps<typeof MemoryFeedbackDialogInner>) {
  return props.open ? <MemoryFeedbackDialogInner {...props} /> : null
}
