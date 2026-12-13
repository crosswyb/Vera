import { useEffect, useState } from 'react'
import {
  AlertTriangle,
  ArrowLeft,
  Download,
  ExternalLink,
  Loader2,
  MapPin,
  MessageSquareQuote,
  MoreHorizontal,
} from 'lucide-react'
import { GlassTabs } from '../liquid-glass'
import { EvidenceStatusBadge, QuestionStateBadge } from '../common/EvidenceBadge'
import { MarkdownView } from '../common/MarkdownView'
import type { DetailTabKey, DocumentRecord, QuestionRecord } from '../../lib/types'
import { isWorkingQuestion, meetingClock, safeURL } from '../../lib/format'
import { downloadMarkdownFile } from '../../lib/nativeBridge'

export interface DossierPaneProps {
  question: QuestionRecord | null
  document: DocumentRecord | null
  documentContent: string | null
  documentLoading: boolean
  detailTab: DetailTabKey
  showBackButton: boolean
  effectiveTheme: 'light' | 'dark'
  serverOffsetMs: number
  nowMs: number
  onBack: () => void
  onDetailTabChange: (tab: DetailTabKey) => void
  onLocateSegment: (segmentId: string) => void
  onInspectTranscriptSource: (segmentId: string) => void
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

export function DossierPane({
  question,
  document,
  documentContent,
  documentLoading,
  detailTab,
  showBackButton,
  effectiveTheme,
  serverOffsetMs,
  nowMs,
  onBack,
  onDetailTabChange,
  onLocateSegment,
  onInspectTranscriptSource,
  onQuestionAction,
  onEditQuestion,
  onSetPublicQuery,
  onMemoryEntryAction,
}: DossierPaneProps) {
  const [busyAction, setBusyAction] = useState<string | null>(null)
  const [menuOpen, setMenuOpen] = useState(false)

  useEffect(() => {
    setMenuOpen(false)
  }, [question?.id])

  if (!question) {
    return (
      <section
        id="results-panel"
        aria-label="参考资料"
        className="h-full min-h-0 flex flex-col items-center justify-center bg-[var(--surface)] px-8 text-center"
      >
        <p className="text-[14px] font-medium text-[var(--text)] text-balance">选择一个查证问题查看案卷</p>
        <p className="text-[12.5px] text-[var(--muted)] mt-1.5 max-w-[300px] text-balance">
          参考回答、核验原文、引用来源与 Markdown 归档将展示在这里。
        </p>
      </section>
    )
  }

  const working = isWorkingQuestion(question.state)
  const result = question.result ?? null
  const evidenceStatus = result?.evidence_status ?? question.evidence_status
  const brief = result?.brief ?? question.brief
  const shortAnswer = brief?.short_answer ?? result?.short_answer ?? question.short_answer
  const answerText = result?.answer ?? question.answer
  const claims = result?.claims ?? question.claims ?? []
  const uncertainty = result?.uncertainty ?? question.uncertainty ?? []
  const sources = result?.sources ?? question.sources ?? question.progress?.sources ?? []
  const failureInfo = question.error_details ?? question.failure ?? null
  const usedMemory = question.memory_used ?? question.used_memory ?? []
  const elapsedLabel = computeResearchElapsedLabel(question, serverOffsetMs, nowMs)
  const originalHref = safeURL(result?.original_evidence?.url ?? question.original_url)?.href
  const originalLabel = result?.original_evidence?.label ?? question.original_label ?? '查看原文'
  const firstRefSegmentId = question.source_refs?.[0]?.segment_id
  const canApprove = ['candidate', 'needs_approval'].includes(question.state)
  const canSetQuery = ['candidate', 'needs_approval', 'needs_query', 'failed'].includes(question.state)
  const canPrioritize = ['queued', 'candidate', 'needs_approval'].includes(question.state)
  const canRetry = ['failed', 'cancelled', 'paused', 'answered', 'completed', 'done', 'insufficient', 'outcome_unknown'].includes(
    question.state,
  )
  const canCancel = !['cancelled', 'answered', 'completed', 'done', 'insufficient'].includes(question.state)

  const runAction = async (action: 'approve' | 'retry' | 'prioritize' | 'cancel') => {
    setBusyAction(action)
    try {
      await onQuestionAction(question, action)
      setMenuOpen(false)
    } catch {
      // Parent displays toast feedback
    } finally {
      setBusyAction(null)
    }
  }

  const markdownBody = documentContent ?? document?.content ?? ''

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
              <span>全部问题</span>
            </button>
          )}
        </div>
        <GlassTabs
          key={`detail-tabs-${effectiveTheme}`}
          aria-label="问题资料"
          size="sm"
          value={detailTab}
          onValueChange={(v) => onDetailTabChange(v)}
          className="vera-glass-tabs"
          highlightClassName="bg-white dark:bg-[#364156] shadow-[0_1px_2px_rgba(15,23,42,0.08)]"
          options={[
            { value: 'answer', label: '参考回答' },
            { value: 'sources', label: `来源 ${sources.length}` },
            { value: 'document', label: 'Markdown' },
          ]}
        />
      </header>

      {/* Independently scrollable reading body */}
      <div className="flex-1 min-h-0 overflow-y-auto vera-scroll px-5 py-4 space-y-4">
        {/* Heading & badges */}
        <div className="space-y-2.5">
          <div className="flex items-center justify-between gap-2 flex-wrap">
            <div className="flex items-center gap-1.5 flex-wrap">
              <QuestionStateBadge state={question.state} />
              <EvidenceStatusBadge status={evidenceStatus} />
              {elapsedLabel && (
                <span className="text-[11.5px] text-[var(--muted)] mono-num">
                  耗时 {elapsedLabel}
                </span>
              )}
            </div>
            {originalHref && (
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

          <h2 className="text-[16px] font-semibold text-[var(--text)] leading-snug">
            {question.title}
          </h2>

          {/* Trigger origin & question action controls */}
          <div className="flex flex-wrap items-center gap-2 pt-0.5">
            {canApprove && (
              <button
                type="button"
                disabled={busyAction !== null}
                onClick={() => void runAction('approve')}
                className="mac-btn-primary !h-[28px] !px-3 text-[12px]"
              >
                {busyAction === 'approve' ? '正在提交…' : '确认查证'}
              </button>
            )}
            {canSetQuery && (
              <button
                type="button"
                onClick={() => onSetPublicQuery(question)}
                className="mac-btn-secondary !h-[28px] !px-3 text-[12px]"
              >
                设置检索词
              </button>
            )}
            {firstRefSegmentId && (
              <>
                <button
                  type="button"
                  onClick={() => onLocateSegment(firstRefSegmentId)}
                  className="mac-btn-secondary !h-[28px] !px-2.5 text-[12px]"
                >
                  <MapPin className="w-3 h-3" />
                  在转写中定位
                </button>
                <button
                  type="button"
                  onClick={() => onInspectTranscriptSource(firstRefSegmentId)}
                  className="mac-btn-secondary !h-[28px] !px-2.5 text-[12px]"
                >
                  <MessageSquareQuote className="w-3 h-3" />
                  查看原话
                </button>
              </>
            )}

            <div className="relative ml-auto">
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
            </div>
          </div>

          {(question.trigger_text || question.trigger_quote) && (
            <details className="rounded-xl border border-[var(--line)] bg-[var(--panel)]/60 px-3 py-2 text-[12.5px]">
              <summary className="cursor-pointer font-medium text-[var(--muted)] select-none">
                问题从哪里来
              </summary>
              <p className="mt-1.5 text-[var(--body-ink)] leading-relaxed">
                {question.trigger_quote || question.trigger_text}
              </p>
            </details>
          )}
        </div>

        {/* Structured Failure Panel (supports PR #43 local LiveError label/message + legacy heading/error) */}
        {(failureInfo || question.error) && (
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
        {detailTab === 'answer' && (
          <div id="answer-panel" className="space-y-4">
            {/* Short Answer Brief FIRST (answer before process invariant!) */}
            {shortAnswer && (
              <div className="short-answer rounded-[14px] border border-[var(--line)] bg-[var(--raised)] shadow-[0_1px_2px_rgba(15,23,42,0.035)] dark:shadow-[inset_0_1px_0_rgba(255,255,255,0.04)] p-4 space-y-2.5">
                <p className="text-[14.5px] font-medium text-[var(--text)] leading-relaxed">
                  {shortAnswer}
                </p>
                {brief?.key_points && brief.key_points.length > 0 && (
                  <ul className="space-y-1.5 text-[13px] text-[var(--body-ink)] list-disc pl-4">
                    {brief.key_points.map((pt, idx) => (
                      <li key={idx}>{pt.text}</li>
                    ))}
                  </ul>
                )}
                {brief?.caveat && (
                  <p className="text-[12px] text-[var(--warning)] bg-[var(--warning-bg)] border border-[var(--warning-line)] rounded-xl px-3 py-1.5">
                    {brief.caveat}
                  </p>
                )}
              </div>
            )}

            {/* Full Answer body */}
            {answerText && (
              <div className="rounded-2xl border border-[var(--line)] bg-[var(--surface)] p-4">
                <MarkdownView content={answerText} />
              </div>
            )}

            {/* Structured Claims with verbatim quotes */}
            {claims.length > 0 && (
              <div className="space-y-2">
                <h3 className="text-[12px] font-medium text-[var(--muted)]">
                  核验依据
                </h3>
                <div className="space-y-2">
                  {claims.map((c, idx) => (
                    <div
                      key={idx}
                      className="rounded-xl border border-[var(--line)] bg-[var(--panel)]/55 p-3 space-y-1.5"
                    >
                      <div className="text-[13px] text-[var(--text)] font-medium">{c.text}</div>
                      {c.quote && (
                        <blockquote className="text-[12.5px] text-[var(--body-ink)] rounded-lg border border-[var(--line)] bg-[var(--surface)] px-3 py-1.5">
                          「{c.quote}」
                        </blockquote>
                      )}
                    </div>
                  ))}
                </div>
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
            {(working || question.progress) && (
              <section
                id="research-progress"
                aria-label="查证进度"
                className="rounded-2xl border border-[var(--line)] bg-[var(--panel)]/65 p-3.5 space-y-2 text-[12.5px]"
              >
                <div className="flex items-center justify-between gap-2">
                  <div className="flex items-center gap-2 font-medium text-[var(--text)]">
                    {working && <Loader2 className="w-3.5 h-3.5 text-[var(--accent)] animate-spin" />}
                    <span>
                      {question.progress?.status_title ||
                        question.progress?.title ||
                        (working ? '正在查证中…' : '查证过程记录')}
                    </span>
                  </div>
                  {elapsedLabel && (
                    <span className="mono-num text-[var(--muted)]">{elapsedLabel}</span>
                  )}
                </div>

                {question.progress?.query && (
                  <p className="text-[var(--muted)]">
                    检索词：<span className="text-[var(--body-ink)]">{question.progress.query}</span>
                  </p>
                )}
                {question.progress?.wait_reason && (
                  <p className="text-[var(--warning)]">{question.progress.wait_reason}</p>
                )}
                {question.progress?.draft_text && (
                  <div className="rounded-xl border border-[var(--line)] bg-[var(--surface)] p-3 space-y-1">
                    <div className="text-[11.5px] font-medium text-[var(--muted)]">
                      {question.progress.draft_label || '回答草稿 · 待核验'}
                    </div>
                    <p className="text-[var(--body-ink)] whitespace-pre-wrap">
                      {question.progress.draft_text}
                    </p>
                  </div>
                )}

                {((question.progress?.events?.length ?? 0) > 0 || question.progress?.thinking) && (
                  <details className="pt-1">
                    <summary className="cursor-pointer text-[var(--muted)] select-none">
                      查证步骤 ({question.progress?.events?.length ?? 0})
                    </summary>
                    <ol className="mt-2 space-y-1 pl-4 list-decimal text-[var(--body-ink)]">
                      {question.progress?.events?.map((ev, idx) => (
                        <li key={idx}>{ev.text || ev.message || ev.stage}</li>
                      ))}
                    </ol>
                    {question.progress?.thinking && (
                      <details className="mt-2">
                        <summary className="cursor-pointer text-[var(--muted)]">模型处理过程</summary>
                        <p className="mt-1 whitespace-pre-wrap text-[12px] text-[var(--muted)]">
                          {question.progress.thinking}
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
            {sources.length === 0 ? (
              <p className="py-10 text-center text-[13px] text-[var(--muted)]">暂无外部引用来源。</p>
            ) : (
              <div className="space-y-2.5">
                {sources.map((src, idx) => {
                  const href = safeURL(src.url)?.href
                  return (
                    <div
                      key={src.id || src.source_id || idx}
                      className="rounded-2xl border border-[var(--line)] bg-[var(--panel)]/55 p-3.5 space-y-1.5"
                    >
                      <div className="flex items-start justify-between gap-2">
                        <div className="text-[13.5px] font-medium text-[var(--text)]">
                          {src.title || src.domain || `来源 ${idx + 1}`}
                        </div>
                        {href && (
                          <a
                            href={href}
                            target="_blank"
                            rel="noopener noreferrer"
                            className="inline-flex items-center gap-1 text-[12px] text-[var(--accent-ink)] hover:underline shrink-0"
                          >
                            打开
                            <ExternalLink className="w-3 h-3" />
                          </a>
                        )}
                      </div>
                      {(src.domain || src.published_at) && (
                        <div className="text-[11.5px] text-[var(--muted)]">
                          {[src.domain, src.published_at].filter(Boolean).join(' · ')}
                        </div>
                      )}
                      {(src.quote || src.snippet || src.excerpt) && (
                        <p className="text-[12.5px] text-[var(--body-ink)] leading-relaxed">
                          {src.quote || src.snippet || src.excerpt}
                        </p>
                      )}
                    </div>
                  )
                })}
              </div>
            )}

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
        {detailTab === 'document' && (
          <div id="document-panel" className="space-y-3">
            <div className="flex items-center justify-between gap-2">
              <span className="text-[12.5px] text-[var(--muted)]">
                {documentLoading
                  ? '正在读取文档…'
                  : document?.state || question.document_state || '查证资料 Markdown'}
              </span>
              <button
                id="download-document"
                type="button"
                disabled={!markdownBody}
                onClick={() =>
                  downloadMarkdownFile(
                    `${question.title.slice(0, 40) || 'vera-research'}.md`,
                    markdownBody,
                  )
                }
                className="mac-btn-secondary !h-[28px] !px-3 text-[12px]"
              >
                <Download className="w-3.5 h-3.5" />
                另存 .md
              </button>
            </div>

            {(document?.path || question.document_path) && (
              <details className="rounded-xl border border-[var(--line)] bg-[var(--panel)] px-3 py-2 text-[12px]">
                <summary className="cursor-pointer text-[var(--muted)]">查看保存位置</summary>
                <p className="mt-1 font-mono text-[var(--body-ink)] break-all">
                  {document?.path || question.document_path}
                </p>
              </details>
            )}

            <pre className="rounded-2xl border border-[var(--line)] bg-[var(--panel)] p-4 text-[12.5px] font-mono text-[var(--body-ink)] whitespace-pre-wrap overflow-x-auto leading-relaxed">
              {markdownBody || (documentLoading ? '正在加载…' : '暂无已生成的 Markdown 文档。')}
            </pre>
          </div>
        )}
      </div>
    </section>
  )
}
