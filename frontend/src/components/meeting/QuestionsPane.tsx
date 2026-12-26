import {LocalVaultLookup} from './LocalVaultLookup'
import type {VaultApi} from '../../lib/vaultTypes'
import { memo, useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { ChevronDown, ChevronRight, Plus } from 'lucide-react'
import {
  buildQuestionQueueView,
  computeAutoExpandTriggers,
  groupPresentedQuestionClusters,
  isAutoExpandActive,
  type AutoExpandTriggers,
  type EvidenceContext,
  type PresentedQuestionRow,
  type QuestionDisplayCluster,
  type QuestionTabKey,
} from './questionPresentation'
import { GlassTabs } from '../liquid-glass'
import { EvidenceStatusBadge, QuestionStateBadge } from '../common/EvidenceBadge'
import { useVirtualWindow } from '../../hooks/useVirtualWindow'
import type { QuestionRecord } from '../../lib/types'
import { formatShortClock } from '../../lib/format'

export type QueueFilterKind = QuestionTabKey

export interface QuestionsPaneProps {
  vaultApi?:VaultApi
  questions: QuestionRecord[]
  meetingId?: string
  evidenceContext?: EvidenceContext
  selectedQuestionId: string | null
  questionLocateSeq?: number
  filter: QueueFilterKind
  isEnded: boolean
  isOwner?: boolean
  isListening?: boolean
  isStarting?: boolean
  isImporting?: boolean
  isAudioFile?: boolean
  researchPaused?: boolean
  snapshotFailed?: boolean
  searchQuery?: string
  effectiveTheme: 'light' | 'dark'
  onFilterChange: (filter: QueueFilterKind) => void
  onSelectQuestion: (id: string) => void
  onAddQuestion: () => void
  onOpenFeishuSettings?: () => void
}

function emptyQueueStatusCopy(opts: {
  totalCount: number
  isEnded: boolean
  isListening: boolean
  isStarting: boolean
  isImporting: boolean
  isAudioFile: boolean
  researchPaused: boolean
  snapshotFailed: boolean
}): { title: string; detail: string; liveDot: boolean } {
  if (opts.totalCount > 0) {
    return {
      title: '当前筛选下没有问题',
      detail: `可切换其他页签查看本场其余 ${opts.totalCount} 个查证问题。`,
      liveDot: false,
    }
  }
  if (opts.snapshotFailed) {
    return {
      title: '同步失败，暂无法确认查证问题',
      detail: '网络或本地服务连接异常，请稍候或重试同步。',
      liveDot: false,
    }
  }
  if (opts.isEnded) {
    return {
      title: '会议已结束 · 尚无查证问题',
      detail: '本场会议未记录到查证问题。',
      liveDot: false,
    }
  }
  if (opts.researchPaused) {
    return {
      title: '自动查证已暂停',
      detail: '当前不会自动识别或查证新问题，可恢复自动查证或点击右上角手动提问。',
      liveDot: false,
    }
  }
  if (opts.isListening) {
    return {
      title: '正在实时收听 · 尚无查证问题',
      detail: '讨论中提出明确查证请求时会自动出现在这里，也可点击右上角手动提问。',
      liveDot: true,
    }
  }
  if (opts.isStarting) {
    return {
      title: '正在连接音频采集…',
      detail: '音频就绪后将自动识别讨论中的查证问题，也可点击右上角手动提问。',
      liveDot: false,
    }
  }
  if (opts.isImporting) {
    return {
      title: '正在转写音频 · 尚无查证问题',
      detail: '转写完成后会按本场授权自动识别问题，也可点击右上角手动提问。',
      liveDot: true,
    }
  }
  if (opts.isAudioFile) {
    return {
      title: '等待音频转写 · 尚无查证问题',
      detail: '导入录音或点击右上角手动提问后，查证进度将显示在这里。',
      liveDot: false,
    }
  }
  return {
    title: '当前未在收听 · 等待开始采集',
    detail: '点击「开始收听」采集会议声音，或点击右上角手动提问。',
    liveDot: false,
  }
}

const QuestionCard = memo(function QuestionCard({
  row,
  active,
  isOwner,
  onSelectQuestion,
}: {
  row: PresentedQuestionRow
  active: boolean
  isOwner: boolean
  onSelectQuestion: (id: string) => void
}) {
  const { q, state, shortAnswer, evidenceStatus, invalid, feishuPendingJobs } = row
  const hasFeishuUnknown = feishuPendingJobs.some((job) => job.state === 'unknown')
  const showFeishuBadge = isOwner && feishuPendingJobs.length > 0
  const showPriorityBadge = typeof q.priority === 'number' && q.priority > 0

  return (
    <button
      type="button"
      data-question-id={q.id}
      data-question-state={state}
      data-collapsible={row.canCollapse ? 'true' : 'false'}
      onClick={() => onSelectQuestion(q.id)}
      className={`w-full text-left rounded-[12px] border p-3 transition-colors duration-150 cursor-pointer ${
        active
          ? 'border-[var(--accent)] bg-[var(--accent-soft)]'
          : 'border-[var(--line)] bg-[var(--raised)] hover:bg-[var(--nav-hover)]'
      }`}
    >
      <div className="flex items-center justify-between gap-2 mb-1.5">
        <div className="flex items-center gap-1.5 flex-wrap">
          <QuestionStateBadge state={state} />
          {!invalid && <EvidenceStatusBadge status={evidenceStatus} />}
          {showPriorityBadge && (
            <span className="inline-flex items-center rounded-full bg-[var(--accent-soft)] px-2 py-0.5 text-[11px] font-medium text-[var(--accent-ink)] whitespace-nowrap">
              优先
            </span>
          )}
          {showFeishuBadge && (
            <span className="inline-flex items-center rounded-full border border-[var(--warning-line)] bg-[var(--warning-bg)] px-2 py-0.5 text-[11px] font-medium text-[var(--warning)] whitespace-nowrap">
              {hasFeishuUnknown ? '飞书待核对' : '飞书待确认'}
            </span>
          )}
        </div>
        <span className="text-[12px] text-[var(--muted)] mono-num tabular-nums shrink-0">
          {formatShortClock(q.created_at)}
        </span>
      </div>
      <div className="text-[13px] font-medium text-[var(--text)] leading-snug">
        {q.title}
      </div>
      {shortAnswer && (
        <p className="text-[12px] text-[var(--body-ink)] line-clamp-2 mt-1">
          {shortAnswer}
        </p>
      )}
    </button>
  )
})

const QuestionClusterItem = memo(function QuestionClusterItem({
  cluster,
  selectedIdInCluster,
  locateKey,
  isOwner,
  manualCollapsed,
  hasSearch,
  scrollRef,
  resetKey,
  onToggleCluster,
  onSelectQuestion,
}: {
  cluster: QuestionDisplayCluster
  selectedIdInCluster: string | null
  locateKey: string | null
  isOwner: boolean
  manualCollapsed: boolean
  hasSearch: boolean
  scrollRef: React.RefObject<HTMLElement | null>
  resetKey: string
  onToggleCluster: (clusterId: string) => void
  onSelectQuestion: (id: string) => void
}) {
  const innerListRef = useRef<HTMLDivElement | null>(null)
  const isExpanded = !manualCollapsed || hasSearch
  const selectedRowIdx = useMemo(() => {
    if (!selectedIdInCluster) return null
    const idx = cluster.rows.findIndex((r) => r.q.id === selectedIdInCluster)
    return idx >= 0 ? idx : null
  }, [cluster.rows, selectedIdInCluster])

  const getRowKey = useCallback(
    (index: number) => {
      const r = cluster.rows[index]
      return r ? `${r.q.meeting_id ?? ''}:${r.q.id}` : String(index)
    },
    [cluster.rows],
  )

  const jsdomFallbackViewport =
    typeof document !== 'undefined' && (document.documentElement?.clientHeight ?? 0) === 0
      ? 600
      : undefined

  const innerVirtual = useVirtualWindow({
    count: isExpanded && cluster.rows.length > 1 ? cluster.rows.length : 0,
    estimateSize: 96,
    itemGap: 6,
    scrollRef,
    listRef: innerListRef,
    overscan: 6,
    threshold: 50,
    measureVariable: true,
    getItemKey: getRowKey,
    locateIndex: selectedRowIdx,
    locateKey: isExpanded && cluster.rows.length > 50 ? locateKey : null,
    resetKey: `${resetKey}:${cluster.id}`,
    resetScroll: false,
    viewportHeightOverride: jsdomFallbackViewport,
  })

  const selectedMember = selectedRowIdx !== null ? cluster.rows[selectedRowIdx] : undefined
  const leadRow = selectedMember ?? cluster.rows[0]
  const hiddenCount = cluster.rows.length - 1
  const renderedRows = innerVirtual.isVirtualized
    ? cluster.rows.slice(innerVirtual.startIndex, innerVirtual.endIndex)
    : cluster.rows

  return (
    <div
      data-question-cluster={cluster.id}
      data-cluster-size={cluster.rows.length}
      data-cluster-expanded={isExpanded ? 'true' : 'false'}
      className="rounded-[14px] border border-[var(--line)] bg-[var(--panel)]/55 p-1.5 space-y-1.5"
    >
      <button
        type="button"
        aria-expanded={isExpanded}
        onClick={() => onToggleCluster(cluster.id)}
        className="w-full px-2 py-1 rounded-[9px] hover:bg-[var(--nav-hover)] transition-colors flex items-center justify-between gap-2 text-[11.5px] cursor-pointer"
      >
        <span className="inline-flex items-center gap-1.5 min-w-0 font-medium text-[var(--body-ink)]">
          {isExpanded ? (
            <ChevronDown className="w-3.5 h-3.5 text-[var(--muted)] shrink-0" />
          ) : (
            <ChevronRight className="w-3.5 h-3.5 text-[var(--muted)] shrink-0" />
          )}
          <span className="truncate">同议题 · {cluster.topicLabel}</span>
          <span className="text-[var(--muted)] font-normal mono-num tabular-nums shrink-0">
            {cluster.rows.length} 项
          </span>
        </span>
        <span className="text-[var(--accent-ink)] shrink-0 whitespace-nowrap">
          {isExpanded ? '收起' : `展开其余 ${hiddenCount} 项`}
        </span>
      </button>
      {isExpanded ? (
        <div ref={innerListRef} className="flex flex-col">
          {innerVirtual.paddingTop > 0 && (
            <div aria-hidden="true" className="shrink-0" style={{ height: innerVirtual.paddingTop }} />
          )}
          {renderedRows.map((row, offset) => {
            const absIdx = innerVirtual.isVirtualized ? innerVirtual.startIndex + offset : offset
            const key = `${row.q.meeting_id ?? ''}:${row.q.id}`
            return (
              <div
                key={key}
                ref={innerVirtual.getItemRef(key)}
                className={absIdx < cluster.rows.length - 1 ? 'mb-1.5' : undefined}
              >
                <QuestionCard
                  row={row}
                  active={selectedIdInCluster === row.q.id}
                  isOwner={isOwner}
                  onSelectQuestion={onSelectQuestion}
                />
              </div>
            )
          })}
          {innerVirtual.paddingBottom > 0 && (
            <div aria-hidden="true" className="shrink-0" style={{ height: innerVirtual.paddingBottom }} />
          )}
        </div>
      ) : (
        <QuestionCard
          row={leadRow}
          active={selectedIdInCluster === leadRow.q.id}
          isOwner={isOwner}
          onSelectQuestion={onSelectQuestion}
        />
      )}
    </div>
  )
})

export const QuestionsPane = memo(function QuestionsPane({
  vaultApi,
  questions,
  meetingId,
  evidenceContext,
  selectedQuestionId,
  questionLocateSeq = 0,
  filter,
  isEnded,
  isOwner = false,
  isListening = false,
  isStarting = false,
  isImporting = false,
  isAudioFile = false,
  researchPaused = false,
  snapshotFailed = false,
  searchQuery = '',
  effectiveTheme,
  onFilterChange,
  onSelectQuestion,
  onAddQuestion,
  onOpenFeishuSettings,
}: QuestionsPaneProps) {
  const meetingScopeKey = meetingId ?? evidenceContext?.meetingId ?? '__default__'
  const [expandedForMeeting, setExpandedForMeeting] = useState<string | null>(null)
  const [dismissedAuto, setDismissedAuto] = useState<AutoExpandTriggers>({ sel: '', search: '' })
  const [collapsedClusters, setCollapsedClusters] = useState<Record<string, boolean>>({})
  const listRef = useRef<HTMLDivElement | null>(null)
  const visibleListRef = useRef<HTMLDivElement | null>(null)
  const collapsedListRef = useRef<HTMLDivElement | null>(null)
  const trimmedSearch = searchQuery.trim()

  // Reset manual/temporary collapse state whenever the active meeting changes.
  useEffect(() => {
    setExpandedForMeeting(null)
    setDismissedAuto({ sel: '', search: '' })
    setCollapsedClusters({})
  }, [meetingScopeKey])

  useEffect(() => {
    setDismissedAuto((prev) => (prev.sel ? { ...prev, sel: '' } : prev))
  }, [selectedQuestionId])

  useEffect(() => {
    setDismissedAuto((prev) => (prev.search ? { ...prev, search: '' } : prev))
  }, [trimmedSearch])

  const view = useMemo(
    () => buildQuestionQueueView(evidenceContext, questions, filter),
    [evidenceContext, questions, filter],
  )
  const visibleClusters = useMemo(
    () => groupPresentedQuestionClusters(view.visible, evidenceContext?.segments ?? []),
    [view.visible, evidenceContext?.segments],
  )
  const manualExpanded = expandedForMeeting === meetingScopeKey
  const autoTriggers = computeAutoExpandTriggers(
    meetingScopeKey,
    view.collapsed,
    selectedQuestionId,
    trimmedSearch,
  )
  const selectedInCollapsed = autoTriggers.sel !== ''
  const tempExpanded = isAutoExpandActive(autoTriggers, dismissedAuto)
  const isCollapsedExpanded = manualExpanded || tempExpanded

  useEffect(() => {
    if (!selectedQuestionId || !isCollapsedExpanded || !selectedInCollapsed || !listRef.current) {
      return
    }
    const target = listRef.current.querySelector<HTMLElement>(
      `[data-question-id="${CSS.escape(selectedQuestionId)}"]`,
    )
    target?.scrollIntoView?.({ block: 'nearest' })
  }, [meetingScopeKey, selectedQuestionId, questionLocateSeq, isCollapsedExpanded, selectedInCollapsed])

  const handleToggleCollapsed = () => {
    if (isCollapsedExpanded) {
      setExpandedForMeeting(null)
      if (autoTriggers.sel || autoTriggers.search) {
        setDismissedAuto(autoTriggers)
      }
    } else {
      setExpandedForMeeting(meetingScopeKey)
      setDismissedAuto({ sel: '', search: '' })
    }
  }

  const showFeishuUnknownNotice =
    isOwner && evidenceContext?.feishuPendingStatus === 'unknown'

  const emptyCopy = emptyQueueStatusCopy({
    totalCount: view.counts.all,
    isEnded,
    isListening,
    isStarting,
    isImporting,
    isAudioFile,
    researchPaused,
    snapshotFailed,
  })

  const toggleCluster = useCallback((clusterId: string) => {
    setCollapsedClusters((prev) => ({ ...prev, [clusterId]: !prev[clusterId] }))
  }, [])

  const selectedClusterIdx = useMemo(() => {
    if (!selectedQuestionId) return null
    for (let i = 0; i < visibleClusters.length; i++) {
      const rows = visibleClusters[i].rows
      for (let j = 0; j < rows.length; j++) {
        if (rows[j].q.id === selectedQuestionId) return i
      }
    }
    return null
  }, [visibleClusters, selectedQuestionId])

  const selectedCollapsedIdx = useMemo(() => {
    if (!selectedQuestionId || !isCollapsedExpanded) return null
    const idx = view.collapsed.findIndex((r) => r.q.id === selectedQuestionId)
    return idx >= 0 ? idx : null
  }, [view.collapsed, selectedQuestionId, isCollapsedExpanded])

  const queueResetKey = `${meetingScopeKey}:${filter}:${trimmedSearch}`
  const selectionKey = selectedQuestionId ? `${questionLocateSeq}:${selectedQuestionId}` : null

  const getClusterKey = useCallback(
    (index: number) => visibleClusters[index]?.id ?? String(index),
    [visibleClusters],
  )
  const getCollapsedKey = useCallback(
    (index: number) => {
      const r = view.collapsed[index]
      return r ? `${r.q.meeting_id ?? ''}:${r.q.id}` : String(index)
    },
    [view.collapsed],
  )

  const jsdomFallbackViewport =
    typeof document !== 'undefined' && (document.documentElement?.clientHeight ?? 0) === 0
      ? 600
      : undefined

  const visibleVirtual = useVirtualWindow({
    count: visibleClusters.length,
    estimateSize: 100,
    itemGap: 8,
    scrollRef: listRef,
    listRef: visibleListRef,
    overscan: 6,
    threshold: 50,
    measureVariable: true,
    getItemKey: getClusterKey,
    locateIndex: selectedClusterIdx,
    locateKey: visibleClusters.length > 50 && selectedClusterIdx !== null ? selectionKey : null,
    resetKey: queueResetKey,
    resetScroll: selectedClusterIdx === null && selectedCollapsedIdx === null,
    viewportHeightOverride: jsdomFallbackViewport,
  })

  const collapsedVirtual = useVirtualWindow({
    count: isCollapsedExpanded ? view.collapsed.length : 0,
    estimateSize: 96,
    itemGap: 8,
    scrollRef: listRef,
    listRef: collapsedListRef,
    overscan: 6,
    threshold: 50,
    measureVariable: true,
    getItemKey: getCollapsedKey,
    locateIndex: selectedCollapsedIdx,
    locateKey: view.collapsed.length > 50 && selectedCollapsedIdx !== null ? selectionKey : null,
    resetKey: `${queueResetKey}:collapsed`,
    resetScroll: false,
    viewportHeightOverride: jsdomFallbackViewport,
  })

  const renderedVisibleClusters = visibleVirtual.isVirtualized
    ? visibleClusters.slice(visibleVirtual.startIndex, visibleVirtual.endIndex)
    : visibleClusters
  const renderedCollapsedRows = collapsedVirtual.isVirtualized
    ? view.collapsed.slice(collapsedVirtual.startIndex, collapsedVirtual.endIndex)
    : view.collapsed

  const renderedCardCount =
    visibleClusters.reduce(
      (sum, cluster) =>
        sum + (cluster.rows.length > 1 && collapsedClusters[cluster.id] && !trimmedSearch ? 1 : cluster.rows.length),
      0,
    ) + (isCollapsedExpanded ? view.collapsed.length : 0)
  const skipGlassWalk = renderedCardCount > 40

  return (
    <section
      id="questions-panel"
      aria-label="查证问题"
      className="h-full min-h-0 flex flex-col bg-[var(--surface)]"
    >
      <div className="h-12 px-4 border-b border-[var(--line)] flex items-center justify-between gap-2 shrink-0">
        <h2 className="text-[14px] font-semibold text-[var(--text)]">
          查证问题{' '}
          <span className="text-[var(--muted)] font-normal mono-num tabular-nums">
            {view.counts.all}
          </span>
        </h2>
        <button
          id="new-question"
          type="button"
          disabled={isEnded}
          onClick={onAddQuestion}
          className="mac-btn-primary"
        >
          <Plus className="w-3.5 h-3.5" />
          <span>问 Vera</span>
        </button>
      </div>

      {vaultApi&&<LocalVaultLookup key={meetingScopeKey} api={vaultApi} purpose="verify" meetingId={meetingId} initialQuery={questions.find(q=>q.id===selectedQuestionId)?.title}/>}
      <div className="px-3 py-2 border-b border-[var(--line)] shrink-0">
        <GlassTabs
          key={`queue-filter-${effectiveTheme}`}
          aria-label="按查证状态筛选"
          size="sm"
          value={filter}
          onValueChange={(v) => onFilterChange(v)}
          className="vera-glass-tabs w-full [&_[role=radio]]:flex-1 [&_[role=radio]]:!px-1.5 [&_[role=radio]]:!text-[12px]"
          highlightClassName="bg-white dark:bg-[#2c3342] shadow-[0_1px_2px_rgba(0,0,0,0.08)]"
          options={[
            { value: 'all', label: `全部 ${view.counts.all}` },
            { value: 'action', label: `待办 ${view.counts.action}` },
            { value: 'working', label: `查证 ${view.counts.working}` },
            { value: 'done', label: `完成 ${view.counts.done}` },
          ]}
        />
      </div>

      {showFeishuUnknownNotice && (
        <div
          id="feishu-pending-unknown-notice"
          role="status"
          className="mx-3 mt-2 rounded-[10px] border border-[var(--warning-line)] bg-[var(--warning-bg)] px-3 py-2 flex items-center justify-between gap-2 text-[12px] shrink-0"
        >
          <span className="text-[var(--warning)] leading-snug">
            飞书待审状态暂时无法读取，已展开全部问题以免遗漏。
          </span>
          {onOpenFeishuSettings && (
            <button
              type="button"
              onClick={onOpenFeishuSettings}
              className="text-[var(--accent-ink)] font-medium hover:underline shrink-0 cursor-pointer"
            >
              前往核对
            </button>
          )}
        </div>
      )}

      <div
        ref={listRef}
        data-glass-skip={skipGlassWalk ? '' : undefined}
        className="flex-1 min-h-0 overflow-y-auto vera-scroll p-3 space-y-2"
      >
        {view.filtered.length === 0 ? (
          <div className="py-12 px-4 text-center space-y-1.5" role="status">
            <p className="text-[13px] font-medium text-[var(--text)] inline-flex items-center justify-center gap-1.5">
              {emptyCopy.liveDot && (
                <span className="w-1.5 h-1.5 rounded-full bg-[var(--success)] live-dot shrink-0" />
              )}
              <span>{emptyCopy.title}</span>
            </p>
            <p className="text-[12px] text-[var(--muted)]">{emptyCopy.detail}</p>
          </div>
        ) : (
          <>
            <div ref={visibleListRef} className="flex flex-col">
              {visibleVirtual.paddingTop > 0 && (
                <div aria-hidden="true" className="shrink-0" style={{ height: visibleVirtual.paddingTop }} />
              )}
              {renderedVisibleClusters.map((cluster, offset) => {
                const absIdx = visibleVirtual.isVirtualized ? visibleVirtual.startIndex + offset : offset
                const selectedInThis = selectedClusterIdx === absIdx ? selectedQuestionId : null
                const key = cluster.rows.length <= 1
                  ? `${cluster.rows[0].q.meeting_id ?? ''}:${cluster.rows[0].q.id}`
                  : `cluster:${cluster.id}`
                const itemNode = cluster.rows.length === 1 ? (
                  <QuestionCard
                    row={cluster.rows[0]}
                    active={selectedInThis !== null}
                    isOwner={isOwner}
                    onSelectQuestion={onSelectQuestion}
                  />
                ) : (
                  <QuestionClusterItem
                    cluster={cluster}
                    selectedIdInCluster={selectedInThis}
                    locateKey={selectedInThis ? selectionKey : null}
                    isOwner={isOwner}
                    manualCollapsed={Boolean(collapsedClusters[cluster.id])}
                    hasSearch={Boolean(trimmedSearch)}
                    scrollRef={listRef}
                    resetKey={queueResetKey}
                    onToggleCluster={toggleCluster}
                    onSelectQuestion={onSelectQuestion}
                  />
                )
                return (
                  <div
                    key={key}
                    ref={visibleVirtual.getItemRef(cluster.id)}
                    className={absIdx < visibleClusters.length - 1 ? 'mb-2' : undefined}
                  >
                    {itemNode}
                  </div>
                )
              })}
              {visibleVirtual.paddingBottom > 0 && (
                <div aria-hidden="true" className="shrink-0" style={{ height: visibleVirtual.paddingBottom }} />
              )}
            </div>

            {view.collapsed.length > 0 && (
              <div
                id="collapsed-inferred-group"
                data-collapsed-count={view.collapsed.length}
                data-expanded={isCollapsedExpanded ? 'true' : 'false'}
                className="pt-1 space-y-2"
              >
                <button
                  id="toggle-collapsed-inferred"
                  type="button"
                  aria-expanded={isCollapsedExpanded}
                  onClick={handleToggleCollapsed}
                  className="w-full rounded-[10px] border border-[var(--line)] bg-[var(--panel)] hover:bg-[var(--nav-hover)] px-3 py-2 flex items-center justify-between gap-2 text-[12px] transition-colors duration-150 cursor-pointer"
                >
                  <span className="inline-flex items-center gap-1.5 min-w-0 text-[var(--body-ink)] font-medium">
                    {isCollapsedExpanded ? (
                      <ChevronDown className="w-3.5 h-3.5 text-[var(--muted)] shrink-0" />
                    ) : (
                      <ChevronRight className="w-3.5 h-3.5 text-[var(--muted)] shrink-0" />
                    )}
                    <span className="truncate">
                      系统推断{' '}
                      <span className="mono-num tabular-nums">{view.collapsed.length}</span>
                    </span>
                    {view.collapsedFailedCount > 0 && (
                      <span
                        data-collapsed-badge="failed"
                        className="inline-flex items-center rounded-full border border-[var(--danger-line)] bg-[var(--danger-bg)] px-1.5 py-0.5 text-[11px] font-medium text-[var(--danger)] mono-num tabular-nums whitespace-nowrap"
                      >
                        失败 {view.collapsedFailedCount}
                      </span>
                    )}
                    {view.collapsedNeedsQueryCount > 0 && (
                      <span
                        data-collapsed-badge="needs_query"
                        className="inline-flex items-center rounded-full border border-[var(--warning-line)] bg-[var(--warning-bg)] px-1.5 py-0.5 text-[11px] font-medium text-[var(--warning)] mono-num tabular-nums whitespace-nowrap"
                      >
                        待填词 {view.collapsedNeedsQueryCount}
                      </span>
                    )}
                    {!isCollapsedExpanded && view.collapsedWorkingCount > 0 && (
                      <span className="text-[11px] text-[var(--muted)] mono-num tabular-nums whitespace-nowrap">
                        查证中 {view.collapsedWorkingCount}
                      </span>
                    )}
                  </span>
                  <span className="text-[11.5px] text-[var(--accent-ink)] shrink-0 whitespace-nowrap">
                    {isCollapsedExpanded
                      ? tempExpanded && !manualExpanded
                        ? '已临时展开 · 收起'
                        : '收起'
                      : '展开全部'}
                  </span>
                </button>

                {isCollapsedExpanded && (
                  <div ref={collapsedListRef} className="flex flex-col">
                    {collapsedVirtual.paddingTop > 0 && (
                      <div aria-hidden="true" className="shrink-0" style={{ height: collapsedVirtual.paddingTop }} />
                    )}
                    {renderedCollapsedRows.map((row, offset) => {
                      const absIdx = collapsedVirtual.isVirtualized ? collapsedVirtual.startIndex + offset : offset
                      const key = `${row.q.meeting_id ?? ''}:${row.q.id}`
                      return (
                        <div
                          key={key}
                          ref={collapsedVirtual.getItemRef(key)}
                          className={absIdx < view.collapsed.length - 1 ? 'mb-2' : undefined}
                        >
                          <QuestionCard
                            row={row}
                            active={selectedQuestionId === row.q.id}
                            isOwner={isOwner}
                            onSelectQuestion={onSelectQuestion}
                          />
                        </div>
                      )
                    })}
                    {collapsedVirtual.paddingBottom > 0 && (
                      <div aria-hidden="true" className="shrink-0" style={{ height: collapsedVirtual.paddingBottom }} />
                    )}
                  </div>
                )}
              </div>
            )}
          </>
        )}
      </div>
    </section>
  )
})
