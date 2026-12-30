import { memo, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import {
  AlertTriangle,
  ArrowLeft,
  Download,
  ExternalLink,
  Loader2,
  MessageSquareQuote,
  MoreHorizontal,
} from 'lucide-react'
import { EvidenceNavigator } from './EvidenceNavigator'
import {
  evidenceScope,
  findRelatedDiscussionQuestions,
  hasActiveSummaryTermCorrection,
  loaded,
  questionPresentation,
  validAnchorRef,
  type EvidenceContext,
} from './questionPresentation'
import { GlassTabs } from '../liquid-glass'
import { EvidenceStatusBadge, QuestionStateBadge } from '../common/EvidenceBadge'
import { MarkdownView } from '../common/MarkdownView'
import type { DetailTabKey, DocumentRecord, QuestionRecord, QuestionResultPayload, SummaryStatusInfo } from '../../lib/types'
import { isWorkingQuestion, meetingClock, safeURL } from '../../lib/format'
import { downloadMarkdownFile } from '../../lib/nativeBridge'
import { useLiveClock } from '../../hooks/useLiveClock'
import { useVirtualWindow } from '../../hooks/useVirtualWindow'
import { findScrollableAncestor } from '../../lib/scrollAncestor'

const CLAIMS_VIRTUAL_THRESHOLD = 40

const ClaimsList = memo(function ClaimsList({
  claims,
  resetKey,
  scrollContainerRef,
}: {
  claims: NonNullable<QuestionResultPayload['claims']>
  resetKey: string
  scrollContainerRef?: React.RefObject<HTMLElement | null>
}) {
  const listRef = useRef<HTMLDivElement | null>(null)
  const virtual = useVirtualWindow({
    count: claims.length,
    estimateSize: 84,
    itemGap: 8,
    scrollRef: scrollContainerRef,
    listRef,
    overscan: 8,
    threshold: CLAIMS_VIRTUAL_THRESHOLD,
    resetKey,
    resetScroll: false,
    measureVariable: true,
  })

  const bindScroll = virtual.scrollRef
  useLayoutEffect(() => {
    if (!virtual.isVirtualized) return
    const target = scrollContainerRef?.current ?? findScrollableAncestor(listRef.current)
    if (target && (!scrollContainerRef || target === scrollContainerRef.current)) {
      bindScroll(target)
    }
  }, [virtual.isVirtualized, scrollContainerRef, bindScroll])

  return (
    <div ref={listRef} className="flex flex-col">
      {virtual.paddingTop > 0 && (
        <div aria-hidden="true" className="shrink-0" style={{ height: virtual.paddingTop }} />
      )}
      {(virtual.isVirtualized
        ? claims.slice(virtual.startIndex, virtual.endIndex)
        : claims
      ).map((c, offset) => {
        const idx = virtual.isVirtualized ? virtual.startIndex + offset : offset
        return (
          <div
            key={idx}
            ref={virtual.isVirtualized ? virtual.getItemRef(String(idx)) : undefined}
            className={`${idx < claims.length - 1 ? 'mb-2 ' : ''}rounded-xl border border-[var(--line)] bg-[var(--panel)]/55 p-3 space-y-1.5`}
          >
            <div className="text-[13px] text-[var(--text)] font-medium">{c.text}</div>
            {c.quote && (
              <blockquote className="text-[12.5px] text-[var(--body-ink)] rounded-lg border border-[var(--line)] bg-[var(--surface)] px-3 py-1.5">
                「{c.quote}」
              </blockquote>
            )}
          </div>
        )
      })}
      {virtual.paddingBottom > 0 && (
        <div aria-hidden="true" className="shrink-0" style={{ height: virtual.paddingBottom }} />
      )}
    </div>
  )
})

export interface DossierPaneProps {
  question: QuestionRecord | null
  allQuestions?: QuestionRecord[]
  meetingTitle?: string
  meetingSummary?: SummaryStatusInfo | null
  document: DocumentRecord | null
  detailTab: DetailTabKey
  showBackButton: boolean
  backLabel?: string
  effectiveTheme: 'light' | 'dark'
  serverOffsetMs: number
  nowMs?: number
  onBack: () => void
  onDetailTabChange: (tab: DetailTabKey) => void
  evidenceContext?: EvidenceContext
  readOnly?: boolean
  isOwner?: boolean
  questionFeedback?: string
  onOpenFeishuSettings?: () => void
  onSelectQuestion?: (questionId: string) => void
  onLocateSegment?: (segmentId: string) => void
  onQuestionAction: (
    q: QuestionRecord,
    action: 'approve' | 'retry' | 'prioritize' | 'cancel',
  ) => Promise<void>
  onEditQuestion: (q: QuestionRecord) => void
  onSetPublicQuery: (q: QuestionRecord) => void
  onMemoryEntryAction: (
    entryId: string,
    action: 'only_meeting' | 'forget' | 'irrelevant',
    questionId: string,
  ) => Promise<void>
}

export function computeResearchElapsedLabel(
  q: QuestionRecord,
  serverOffsetMs: number,
  nowMs: number,
): string {
  const prog = q.progress
  if (typeof prog?.elapsed_ms === 'number' && prog.elapsed_ms >= 0) {
    return meetingClock(Math.floor(prog.elapsed_ms / 1000))
  }
  const started = prog?.started_at ?? q.started_at
  if (typeof started !== 'number') return ''
  const finished = prog?.finished_at ?? q.finished_at
  if (!isWorkingQuestion(q.state) && typeof finished === 'number' && finished >= started) {
    return meetingClock(Math.floor(finished - started))
  }
  if (isWorkingQuestion(q.state)) {
    const serverNowSec = (nowMs - serverOffsetMs) / 1000
    return meetingClock(Math.max(0, Math.floor(serverNowSec - started)))
  }
  return ''
}

const ResearchElapsedText = memo(function ResearchElapsedText({
  question,
  serverOffsetMs,
  nowMs,
  prefix = '',
  className,
}: {
  question: QuestionRecord
  serverOffsetMs: number
  nowMs?: number
  prefix?: string
  className?: string
}) {
  const prog = question.progress
  const hasExplicitElapsed = typeof prog?.elapsed_ms === 'number' && prog.elapsed_ms >= 0
  const hasStarted = typeof (prog?.started_at ?? question.started_at) === 'number'
  const needsLiveTick = !hasExplicitElapsed && hasStarted && isWorkingQuestion(question.state)
  const liveNowMs = useLiveClock(needsLiveTick, nowMs)
  const label = computeResearchElapsedLabel(question, serverOffsetMs, liveNowMs)
  if (!label) return null
  return (
    <span className={className}>
      {prefix}
      {label}
    </span>
  )
})

export const DossierPane = memo(function DossierPane({
  question,
  allQuestions,
  meetingTitle,
  meetingSummary,
  document,
  detailTab,
  showBackButton,
  backLabel = '全部问题',
  effectiveTheme,
  serverOffsetMs,
  nowMs,
  onBack,
  onDetailTabChange,
  evidenceContext,
  readOnly = false,
  isOwner = false,
  questionFeedback,
  onOpenFeishuSettings,
  onSelectQuestion,
  onLocateSegment,
  onQuestionAction,
  onEditQuestion,
  onSetPublicQuery,
  onMemoryEntryAction,
}: DossierPaneProps) {
  const [originGroup, setOriginGroup] = useState<'meeting_evidence' | 'source_refs'>('meeting_evidence')
  const [busyAction, setBusyAction] = useState<string | null>(null)
  const [menuOpen, setMenuOpen] = useState(false)
  const dossierScrollRef = useRef<HTMLDivElement | null>(null)

  useEffect(() => {
    setMenuOpen(false)
  }, [question?.id, question?.generation, evidenceContext?.authGeneration, evidenceContext?.available])

  const presented = useMemo(
    () => (question ? questionPresentation(evidenceContext, question) : null),
    [evidenceContext, question],
  )

  const relatedQuestionRows = useMemo(() => {
    if (!question || !presented?.readable || !allQuestions?.length) return []
    return findRelatedDiscussionQuestions(
      allQuestions,
      question,
      evidenceContext?.segments ?? [],
    ).map((sibling) => {
      const siblingPresented = questionPresentation(evidenceContext, sibling)
      return {
        q: sibling,
        state: siblingPresented.state,
        shortAnswer: siblingPresented.shortAnswer,
      }
    })
  }, [question, presented?.readable, allQuestions, evidenceContext])

  if (!question || !presented) {
    return (
      <section
        id="results-panel"
        aria-label="参考资料"
        data-glass-skip=""
        className="h-full min-h-0 flex flex-col items-center justify-center bg-[var(--surface)] px-8 text-center"
      >
        <p className="text-[14px] font-medium text-[var(--text)] text-balance">选择一个查证问题查看案卷</p>
        <p className="text-[12.5px] text-[var(--muted)] mt-1.5 max-w-[300px] text-balance">
          参考回答、核验原文、引用来源与 Markdown 归档将展示在这里。
        </p>
      </section>
    )
  }

  const {
    state,
    answer: result,
    evidenceStatus,
    shortAnswer,
    invalid,
    pending,
    progress,
    readable,
    feishuPendingStatus,
    feishuPendingJobs,
  } = presented
  const working = isWorkingQuestion(state)
  const brief = result?.brief
  const answerText = result?.answer
  const claims = result?.claims ?? []
  const uncertainty = result?.uncertainty ?? []
  const normalizeDisplayText = (value?: string | null) => (value ?? '').replace(/\s+/g, ' ').trim()
  const shortAnswerNorm = normalizeDisplayText(shortAnswer)
  const uncertaintyNorms = new Set(uncertainty.map((item) => normalizeDisplayText(item)).filter(Boolean))
  const briefCaveatNorm = normalizeDisplayText(brief?.caveat)
  const showBriefCaveat = Boolean(brief?.caveat && briefCaveatNorm && !uncertaintyNorms.has(briefCaveatNorm))
  const seenKeyPoints = new Set<string>()
  const isTruncatedPrefixOf = (candidate: string, full: string) =>
    candidate.length >= 138 && full.length > candidate.length && full.startsWith(candidate)
  const briefKeyPoints = (brief?.key_points ?? []).filter((pt) => {
    const pointNorm = normalizeDisplayText(pt.text)
    if (!pointNorm || seenKeyPoints.has(pointNorm)) return false
    const duplicatesKnown =
      pointNorm === shortAnswerNorm ||
      pointNorm === briefCaveatNorm ||
      uncertaintyNorms.has(pointNorm) ||
      isTruncatedPrefixOf(pointNorm, shortAnswerNorm) ||
      isTruncatedPrefixOf(pointNorm, briefCaveatNorm) ||
      Array.from(uncertaintyNorms).some((u) => isTruncatedPrefixOf(pointNorm, u))
    if (duplicatesKnown) return false
    seenKeyPoints.add(pointNorm)
    return true
  })
  const showFullAnswerBody = Boolean(answerText && normalizeDisplayText(answerText) !== shortAnswerNorm)
  const failureInfo = question.error_details ?? question.failure ?? null
  const usedMemory = result ? question.memory_used ?? [] : []
  const showElapsed = Boolean(progress || result)
  const originalHref = safeURL(result?.original_evidence?.url)?.href
  const originalLabel = result?.original_evidence?.label ?? '查看原文'
  const canApprove = ['candidate', 'needs_approval'].includes(question.state)
  const canSetQuery = ['candidate', 'needs_approval', 'needs_query', 'failed'].includes(question.state)
  const canPrioritize =
    !invalid &&
    !question.basis_stale &&
    ['backlog', 'queued', 'candidate', 'needs_approval', 'needs_query'].includes(question.state)
  const canRetry = ['failed', 'cancelled', 'paused', 'answered', 'completed', 'done', 'insufficient', 'outcome_unknown'].includes(
    question.state,
  )
  const canCancel = !['cancelled', 'answered', 'completed', 'done', 'insufficient'].includes(question.state)
  const anchorRef = validAnchorRef(evidenceContext, question)
  const canLocateAnchor = Boolean(
    readable &&
      !pending &&
      anchorRef &&
      evidenceContext &&
      loaded(evidenceContext, anchorRef) &&
      onLocateSegment,
  )
  const hasFeishuUnknownJob = feishuPendingJobs.some((job) => job.state === 'unknown')
  const showRelatedQuestions = Boolean(onSelectQuestion) && relatedQuestionRows.length > 0

  const runAction = async (action: 'approve' | 'retry' | 'prioritize' | 'cancel') => {
    setBusyAction(action)
    try {
      await onQuestionAction(question, action)
      setMenuOpen(false)
    } catch {
      // Parent displays scoped feedback in the dossier.
    } finally {
      setBusyAction(null)
    }
  }

  return (
    <section
      id="results-panel"
      aria-label="参考资料"
      className="h-full min-h-0 flex flex-col bg-[var(--surface)]"
    >
      {/* Top detail bar */}
      <header className="px-4 py-2.5 border-b border-[var(--line)] flex items-center justify-between gap-2 shrink-0 bg-[var(--surface)]/85 backdrop-blur-md">
        <div className="flex items-center gap-2">
          {showBackButton && (
            <button
              id="back-questions"
              type="button"
              onClick={onBack}
              className="mac-btn-ghost !h-[28px] !px-2.5 text-[12px]"
            >
              <ArrowLeft className="w-3.5 h-3.5" />
              <span>{backLabel}</span>
            </button>
          )}
        </div>
        <GlassTabs
          aria-label="问题资料"
          size="sm"
          value={detailTab}
          onValueChange={(v) => { setOriginGroup('meeting_evidence'); onDetailTabChange(v) }}
          className="vera-glass-tabs"
          highlightClassName="bg-white dark:bg-[#364156] shadow-[0_1px_2px_rgba(15,23,42,0.08)]"
          options={[
            { value: 'answer', label: '参考回答' },
            { value: 'sources', label: '证据来源' },
            { value: 'document', label: 'Markdown' },
          ]}
        />
      </header>

      {readable && questionFeedback && (
        <div role="alert" className="shrink-0 flex items-start gap-2 px-4 py-2 text-[13px] font-medium text-[var(--warning)] bg-[var(--warning-bg)] border-b border-[var(--warning-line)]">
          <AlertTriangle aria-hidden="true" className="w-4 h-4 shrink-0 mt-0.5" />
          <span>{questionFeedback}</span>
        </div>
      )}

      {/* Independently scrollable reading body */}
      <div
        ref={dossierScrollRef}
        id="dossier-reader"
        data-glass-skip=""
        className="flex-1 min-h-0 overflow-y-auto vera-scroll px-5 py-4 space-y-4"
      >
        {/* Heading & badges */}
        <div className="space-y-2.5">
          <div className="flex items-center justify-between gap-2 flex-wrap">
            <div className="flex items-center gap-1.5 flex-wrap">
              <QuestionStateBadge state={state} />
              {!invalid && <EvidenceStatusBadge status={evidenceStatus} />}
              {showElapsed && (
                <ResearchElapsedText
                  question={question}
                  serverOffsetMs={serverOffsetMs}
                  nowMs={nowMs}
                  prefix="耗时 "
                  className="text-[11.5px] text-[var(--muted)] mono-num"
                />
              )}
            </div>
            {originalHref && !invalid && (
              <a
                href={originalHref}
                target="_blank"
                rel="noopener noreferrer"
                className="inline-flex items-center gap-1 text-[12px] font-medium text-[var(--accent-ink)] hover:underline"
              >
                {originalLabel}
                <ExternalLink className="w-3 h-3" />
              </a>
            )}
          </div>

          <h2 id="dossier-heading" tabIndex={-1} className="text-[16px] font-semibold text-[var(--text)] leading-snug">
            {question.title}
          </h2>

          {/* Trigger origin & question action controls */}
          {readable && !pending && <div className="flex flex-wrap items-center gap-2 pt-0.5">
            {!readOnly && canApprove && (
              <button
                type="button"
                disabled={busyAction !== null}
                onClick={() => void runAction('approve')}
                className="mac-btn-primary !h-[28px] !px-3 text-[12px]"
              >
                {busyAction === 'approve' ? '正在提交…' : '确认查证'}
              </button>
            )}
            {!readOnly && canSetQuery && (
              <button
                type="button"
                onClick={() => onSetPublicQuery(question)}
                className="mac-btn-secondary !h-[28px] !px-3 text-[12px]"
              >
                设置检索词
              </button>
            )}
            {detailTab !== 'sources' && Array.isArray(question.source_refs) && question.source_refs.length > 0 && (
              <button type="button" className="mac-btn-secondary !h-[28px] !px-2.5 text-[12px]"
                onClick={() => { setOriginGroup('source_refs'); onDetailTabChange('sources') }}>
                <MessageSquareQuote className="w-3 h-3" />
                提问出处 {question.source_refs.length}
              </button>
            )}
            {canLocateAnchor && anchorRef && (
              <button
                type="button"
                onClick={() => onLocateSegment?.(anchorRef.segment_id)}
                className="mac-btn-secondary !h-[28px] !px-2.5 text-[12px]"
              >
                定位原话
              </button>
            )}

            {!readOnly && <div className="relative ml-auto">
              <button
                type="button"
                onClick={() => setMenuOpen((v) => !v)}
                className="mac-btn-secondary !h-[28px] !px-2.5 text-[12px]"
              >
                <MoreHorizontal className="w-3.5 h-3.5" />
                修改与操作
              </button>
              {menuOpen && (
                <div className="absolute right-0 top-9 w-40 rounded-xl border border-[var(--border)] bg-[var(--surface)] shadow-[0_12px_32px_rgba(15,23,42,0.16)] p-1 z-30 space-y-0.5 text-[12.5px]">
                  <button
                    type="button"
                    onClick={() => {
                      setMenuOpen(false)
                      onEditQuestion(question)
                    }}
                    className="w-full text-left px-2.5 py-1.5 rounded-lg hover:bg-[var(--hover)] text-[var(--text)]"
                  >
                    修改问题
                  </button>
                  {canPrioritize && (
                    <button
                      type="button"
                      disabled={busyAction !== null}
                      onClick={() => void runAction('prioritize')}
                      className="w-full text-left px-2.5 py-1.5 rounded-lg hover:bg-[var(--hover)] text-[var(--text)]"
                    >
                      优先处理
                    </button>
                  )}
                  {canRetry && (
                    <button
                      type="button"
                      disabled={busyAction !== null}
                      onClick={() => void runAction('retry')}
                      className="w-full text-left px-2.5 py-1.5 rounded-lg hover:bg-[var(--hover)] text-[var(--text)]"
                    >
                      重新查证
                    </button>
                  )}
                  {canCancel && (
                    <button
                      type="button"
                      disabled={busyAction !== null}
                      onClick={() => void runAction('cancel')}
                      className="w-full text-left px-2.5 py-1.5 rounded-lg hover:bg-[var(--danger-bg)] text-[var(--danger)]"
                    >
                      取消查证
                    </button>
                  )}
                </div>
              )}
            </div>}
          </div>}

          {pending && <p role="status" className="text-[13px] text-[var(--muted)]">等待确认本轮查证状态，未自动重试。</p>}
          {invalid && <p role="status" className="text-[13px] text-[var(--muted)]">原回答依据已变化或无法确认，请重新核对。</p>}
          {isOwner && readable && feishuPendingJobs.length > 0 && (
            <div
              role="status"
              className="rounded-xl border border-[var(--warning-line)] bg-[var(--warning-bg)] px-3 py-2 flex items-center justify-between gap-2 text-[12px]"
            >
              <span className="text-[var(--warning)]">
                {hasFeishuUnknownJob
                  ? '本题存在飞书同步结果待核对，请前往飞书设置确认。'
                  : '本题存在待确认的飞书发送任务，请前往飞书设置核对后再发送。'}
              </span>
              {onOpenFeishuSettings && (
                <button
                  type="button"
                  onClick={onOpenFeishuSettings}
                  className="text-[var(--accent-ink)] font-medium hover:underline shrink-0 cursor-pointer"
                >
                  前往飞书设置
                </button>
              )}
            </div>
          )}
          {isOwner && readable && feishuPendingJobs.length === 0 && feishuPendingStatus === 'unknown' && (
            <div
              role="status"
              className="rounded-xl border border-[var(--warning-line)] bg-[var(--warning-bg)] px-3 py-2 flex items-center justify-between gap-2 text-[12px]"
            >
              <span className="text-[var(--warning)]">
                飞书待确认状态暂时无法读取，请前往飞书设置核对。
              </span>
              {onOpenFeishuSettings && (
                <button
                  type="button"
                  onClick={onOpenFeishuSettings}
                  className="text-[var(--accent-ink)] font-medium hover:underline shrink-0 cursor-pointer"
                >
                  前往飞书设置
                </button>
              )}
            </div>
          )}
          {isOwner && readable && feishuPendingJobs.length === 0 && feishuPendingStatus !== 'unknown' && question.feishu_review_required && (
            <p className="text-[12px] text-[var(--muted)]">
              本题结果需人工复核后才会发送到飞书。
            </p>
          )}
          {isOwner && readable && hasActiveSummaryTermCorrection(question, state) && (
            <p
              id="summary-term-correction-notice"
              className="text-[12px] text-[var(--muted)]"
            >
              {meetingSummary?.term_corrections?.some(
                (item) => item.question_id === question.id && item.version === question.version,
              )
                ? '本次生成已向模型提供该术语更正，请核对正文（保留原始转写与录音）。'
                : meetingSummary?.state === 'completed' || meetingSummary?.visible_hash
                  ? '术语更正已保存，将在重新生成本场纪要时提供给模型（请核对正文，保留原始转写与录音）。'
                  : '术语更正已保存，将在下次生成本场纪要时提供给模型（请核对正文，保留原始转写与录音）。'}
            </p>
          )}
          {showRelatedQuestions && onSelectQuestion && (
            <div
              id="related-discussion-questions"
              className="rounded-xl border border-[var(--line)] bg-[var(--panel)] px-3 py-2.5 space-y-1.5"
            >
              <div className="flex flex-wrap items-center justify-between gap-x-2 gap-y-0.5 text-[11.5px]">
                <span className="font-medium text-[var(--body-ink)] whitespace-nowrap">
                  同段讨论关联问题{' '}
                  <span className="text-[var(--muted)] font-normal mono-num tabular-nums">
                    共 {relatedQuestionRows.length + 1} 项
                  </span>
                </span>
                <span className="text-[var(--muted)] whitespace-nowrap">保留各自证据 · 点击切换</span>
              </div>
              <div className="space-y-1">
                {relatedQuestionRows.map(({ q: sibling, state: siblingState, shortAnswer: siblingAnswer }) => (
                  <button
                    key={sibling.id}
                    type="button"
                    onClick={() => onSelectQuestion(sibling.id)}
                    className="w-full text-left rounded-lg px-2 py-1.5 hover:bg-[var(--nav-hover)] transition-colors flex flex-col items-start gap-1 text-[12px] cursor-pointer"
                  >
                    <div className="w-full flex items-start gap-2 min-w-0">
                      <span className="shrink-0 mt-0.5">
                        <QuestionStateBadge state={siblingState} />
                      </span>
                      <span className="line-clamp-2 font-medium text-[var(--text)] leading-snug">{sibling.title}</span>
                    </div>
                    {siblingAnswer && (
                      <span className="w-full text-[11.5px] text-[var(--muted)] line-clamp-1 pl-0.5">
                        {siblingAnswer}
                      </span>
                    )}
                  </button>
                ))}
              </div>
            </div>
          )}
        </div>

        {/* Structured Failure Panel (supports PR #43 local LiveError label/message + legacy heading/error) */}
        {!pending && (failureInfo || question.error) && (
          <section
            id="question-failure"
            role="status"
            aria-live="polite"
            className="rounded-[14px] border border-[var(--danger-line)] bg-[var(--danger-bg)] p-4 space-y-2 text-[13px]"
          >
            <div className="flex items-center gap-2 font-semibold text-[var(--danger)]">
              <AlertTriangle className="w-4 h-4 shrink-0" />
              <span>{failureInfo?.heading || failureInfo?.label || '本次查证未完成'}</span>
            </div>
            <p className="text-[var(--text)]">
              {failureInfo?.error || failureInfo?.message || question.error}
            </p>
            {failureInfo?.suggestion && (
              <p className="text-[var(--body-ink)] text-[13px]">{failureInfo.suggestion}</p>
            )}
            {failureInfo?.note && (
              <p className="text-[var(--muted)] text-[12px]">{failureInfo.note}</p>
            )}
            {failureInfo?.facts && Object.keys(failureInfo.facts).length > 0 && (
              <details className="pt-1 text-[12px]">
                <summary className="cursor-pointer text-[var(--muted)]">错误详情</summary>
                <dl className="mt-1.5 grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 text-[var(--body-ink)]">
                  {Object.entries(failureInfo.facts).map(([k, v]) => (
                    <div key={k} className="contents">
                      <dt className="text-[var(--muted)]">{k}</dt>
                      <dd className="font-mono break-all">{String(v)}</dd>
                    </div>
                  ))}
                </dl>
              </details>
            )}
          </section>
        )}

        {/* Answer Tab */}
        {detailTab === 'answer' && !invalid && (
          <div id="answer-panel" className="space-y-4">
            {/* Short Answer Brief FIRST (answer before process invariant!) */}
            {shortAnswer && (
              <div className="short-answer rounded-[14px] border border-[var(--line)] bg-[var(--raised)] shadow-[0_1px_2px_rgba(15,23,42,0.035)] dark:shadow-[inset_0_1px_0_rgba(255,255,255,0.04)] p-4 space-y-2.5">
                <p className="text-[14.5px] font-medium text-[var(--text)] leading-relaxed">
                  {shortAnswer}
                </p>
                {briefKeyPoints.length > 0 && (
                  <ul className="space-y-1.5 text-[13px] text-[var(--body-ink)] list-disc pl-4">
                    {briefKeyPoints.map((pt, idx) => (
                      <li key={idx}>{pt.text}</li>
                    ))}
                  </ul>
                )}
                {showBriefCaveat && brief?.caveat && (
                  <p className="text-[12px] text-[var(--warning)] bg-[var(--warning-bg)] border border-[var(--warning-line)] rounded-xl px-3 py-1.5">
                    {brief.caveat}
                  </p>
                )}
              </div>
            )}

            {/* Full Answer body */}
            {showFullAnswerBody && answerText && (
              <div className="rounded-2xl border border-[var(--line)] bg-[var(--surface)] p-4">
                <MarkdownView
                  content={answerText}
                  scrollContainerRef={dossierScrollRef}
                  literalText={[
                    meetingTitle, question.title, result?.original_evidence?.title,
                    ...(result?.sources ?? []).map((source) => source.title),
                  ]}
                />
              </div>
            )}

            {/* Structured Claims with verbatim quotes */}
            {claims.length > 0 && (
              <div className="space-y-2">
                <h3 className="text-[12px] font-medium text-[var(--muted)]">
                  核验依据
                </h3>
                <ClaimsList
                  claims={claims}
                  resetKey={`${question.id}:${question.version ?? 0}:${question.generation ?? 0}`}
                  scrollContainerRef={dossierScrollRef}
                />
              </div>
            )}

            {/* Uncertainty / Caveats */}
            {uncertainty.length > 0 && (
              <div className="rounded-xl border border-[var(--warning-line)] bg-[var(--warning-bg)] p-3.5 space-y-1.5">
                <h3 className="text-[12px] font-semibold text-[var(--warning)]">待核实与边界</h3>
                <ul className="list-disc pl-4 text-[12.5px] text-[var(--body-ink)] space-y-1">
                  {uncertainty.map((u, idx) => (
                    <li key={idx}>{u}</li>
                  ))}
                </ul>
              </div>
            )}

            {/* Research Progress (placed AFTER short-answer!) */}
            {(working || progress) && (
              <section
                id="research-progress"
                aria-label="查证进度"
                className="rounded-2xl border border-[var(--line)] bg-[var(--panel)]/65 p-3.5 space-y-2 text-[12.5px]"
              >
                <div className="flex items-center justify-between gap-2">
                  <div className="flex items-center gap-2 font-medium text-[var(--text)]">
                    {working && <Loader2 className="w-3.5 h-3.5 text-[var(--accent)] animate-spin" />}
                    <span>
                      {progress?.status_title ||
                        progress?.title ||
                        (working ? '正在查证中…' : '查证过程记录')}
                    </span>
                  </div>
                  {showElapsed && (
                    <ResearchElapsedText
                      question={question}
                      serverOffsetMs={serverOffsetMs}
                      nowMs={nowMs}
                      className="mono-num text-[var(--muted)]"
                    />
                  )}
                </div>

                {progress?.query && (
                  <p className="text-[var(--muted)]">
                    检索词：<span className="text-[var(--body-ink)]">{progress.query}</span>
                  </p>
                )}
                {progress?.wait_reason && (
                  <p className="text-[var(--warning)]">{progress.wait_reason}</p>
                )}
                {progress?.draft_text && (
                  <div className="rounded-xl border border-[var(--line)] bg-[var(--surface)] p-3 space-y-1">
                    <div className="text-[11.5px] font-medium text-[var(--muted)]">
                      {progress.draft_label || '回答草稿 · 待核验'}
                    </div>
                    <p className="text-[var(--body-ink)] whitespace-pre-wrap">
                      {progress.draft_text}
                    </p>
                  </div>
                )}

                {((progress?.events?.length ?? 0) > 0 || progress?.thinking) && (
                  <details className="pt-1">
                    <summary className="cursor-pointer text-[var(--muted)] select-none">
                      查证步骤 ({progress?.events?.length ?? 0})
                    </summary>
                    <ol className="mt-2 space-y-1 pl-4 list-decimal text-[var(--body-ink)]">
                      {progress?.events?.map((ev, idx) => (
                        <li key={idx}>{ev.text || ev.message || ev.stage}</li>
                      ))}
                    </ol>
                    {progress?.thinking && (
                      <details className="mt-2">
                        <summary className="cursor-pointer text-[var(--muted)]">模型处理过程</summary>
                        <p className="mt-1 whitespace-pre-wrap text-[12px] text-[var(--muted)]">
                          {progress.thinking}
                        </p>
                      </details>
                    )}
                  </details>
                )}
              </section>
            )}
          </div>
        )}

        {/* Sources Tab */}
        {detailTab === 'sources' && (
          <div id="sources-panel" className="space-y-4">
            <EvidenceNavigator
              key={JSON.stringify([evidenceContext?.meetingId, evidenceContext?.authGeneration,
                question.meeting_id, question.id, question.version, question.generation])}
              context={evidenceContext}
              question={question}
              initialGroup={originGroup}
              scrollContainerRef={dossierScrollRef}
            />

            {/* Business memory used by this question */}
            {usedMemory.length > 0 && (
              <section className="space-y-2 pt-2 border-t border-[var(--line)]">
                <h3 className="text-[12.5px] font-semibold text-[var(--muted)]">本题引用的业务记忆</h3>
                {usedMemory.map((mem, idx) => {
                  const memId = mem.id || mem.entry_id || String(idx)
                  return (
                    <div
                      key={memId}
                      className="rounded-xl border border-[var(--line)] bg-[var(--surface)] p-3 space-y-2"
                    >
                      <div className="text-[13px] font-medium text-[var(--text)]">
                        {[mem.subject, mem.key].filter(Boolean).join(' · ')}
                      </div>
                      <p className="text-[12.5px] text-[var(--body-ink)]">{mem.text}</p>
                      <div className="flex flex-wrap gap-2 pt-0.5 text-[11.5px]">
                        <button
                          type="button"
                          onClick={() => void onMemoryEntryAction(memId, 'only_meeting', question.id).catch(() => {})}
                          className="text-[var(--accent-ink)] hover:underline"
                        >
                          仅本场适用
                        </button>
                        <button
                          type="button"
                          onClick={() => void onMemoryEntryAction(memId, 'irrelevant', question.id).catch(() => {})}
                          className="text-[var(--muted)] hover:text-[var(--text)]"
                        >
                          与本场无关
                        </button>
                        <button
                          type="button"
                          onClick={() => void onMemoryEntryAction(memId, 'forget', question.id).catch(() => {})}
                          className="text-[var(--danger)] hover:underline"
                        >
                          忘掉这条记忆
                        </button>
                      </div>
                    </div>
                  )
                })}
              </section>
            )}
          </div>
        )}

        {/* Document Markdown Tab */}
        {detailTab === 'document' && !invalid && (
          result && document && evidenceContext && matchesDocument(document, question, evidenceContext)
            ? <CurrentDocument key={JSON.stringify([evidenceScope(evidenceContext, question), document.id, document.hash])}
                question={question} document={document} context={evidenceContext} />
            : <p role="status" className="text-[13px] text-[var(--muted)]">本轮暂无可核对的 Markdown 文档。</p>
        )}
      </div>
    </section>
  )
})

function matchesDocument(doc: DocumentRecord, question: QuestionRecord, context: EvidenceContext) {
  return doc.state === 'saved' && doc.basis_stale === false &&
    typeof doc.id === 'string' && !!doc.id && doc.id === question.artifact_id &&
    doc.meeting_id === context.meetingId && doc.question_id === question.id &&
    doc.question_version === question.version && typeof doc.hash === 'string' && !!doc.hash &&
    (doc.question_generation === undefined || doc.question_generation === question.generation)
}

// No shared ID cache: a successful retry reuses both artifact ID and question
// version. The slim snapshot lacks generation; only the full artifact proves it.
function CurrentDocument({ context, document, question }: {
  context: EvidenceContext; document: DocumentRecord; question: QuestionRecord
}) {
  const [content, setContent] = useState<string | null>(null)
  const serial = useRef(0)
  const current = () => context.current(context.meetingId, context.authGeneration) &&
    !!questionPresentation(context, question).answer && matchesDocument(document, question, context)
  useLayoutEffect(() => {
    const seq = ++serial.current
    const controller = new AbortController()
    const active = () => serial.current === seq && current()
    async function read() {
      const path = '/live/v2/artifacts/' + encodeURIComponent(document.id)
      const data = await context.api<{ document?: DocumentRecord; content?: string }>(
        path, { signal: controller.signal, fresh: true, isCurrent: active, onAccessDenied: context.accessDenied })
      if (!active()) return
      const doc = data?.document
      if (!doc || !matchesDocument(doc, question, context) || doc.question_generation !== question.generation ||
          doc.on_disk !== true || doc.externally_modified !== false || doc.hash !== document.hash ||
          typeof data.content !== 'string' || !data.content || doc.content !== data.content) {
        setContent('')
        return
      }
      const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(data.content))
      const hash = Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, '0')).join('')
      if (active()) setContent(hash === doc.hash ? data.content : '')
    }
    if (active()) void read().catch(() => { if (active()) setContent('') })
    return () => {
      ++serial.current
      controller.abort()
    }
  }, []) // Parent remounts this reader on every scope, revision or hash change.
  if (!current() || !content) {
    return <p role="status" className="text-[13px] text-[var(--muted)]">
      {content === null ? '正在核对本轮文档…' : '无法核对本轮 Markdown 文档，请确认文件已保存且未被改写。'}
    </p>
  }
  return (
    <div id="document-panel" className="space-y-3">
      <div className="flex items-center justify-between gap-2">
        <span className="text-[12.5px] text-[var(--muted)]">
          查证资料 Markdown
        </span>
        <button
          id="download-document"
          type="button"
          onClick={() =>
            current() && downloadMarkdownFile(
              `${question.title.slice(0, 40) || 'vera-research'}.md`,
              content,
            )
          }
          className="mac-btn-secondary !h-[28px] !px-3 text-[12px]"
        >
          <Download className="w-3.5 h-3.5" />
          另存 .md
        </button>
      </div>

      {document.path && (
        <details className="rounded-xl border border-[var(--line)] bg-[var(--panel)] px-3 py-2 text-[12px]">
          <summary className="cursor-pointer text-[var(--muted)]">查看保存位置</summary>
          <p className="mt-1 font-mono text-[var(--body-ink)] break-all">
            {document.path}
          </p>
        </details>
      )}

      <pre className="rounded-2xl border border-[var(--line)] bg-[var(--panel)] p-4 text-[12.5px] font-mono text-[var(--body-ink)] whitespace-pre-wrap overflow-x-auto leading-relaxed">
        {content}
      </pre>
    </div>
  )
}
