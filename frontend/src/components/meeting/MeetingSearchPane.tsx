import { ArrowLeft, Search } from 'lucide-react'
import { GlassTabs } from '../liquid-glass'
import { QuestionStateBadge } from '../common/EvidenceBadge'
import { questionPresentation, selectCurrentQuestionById, type EvidenceContext } from './questionPresentation'
import type { MeetingSearchResult, QuestionRecord } from '../../lib/types'
import { formatShortClock, segmentTime, SPEECH_SOURCE_LABELS } from '../../lib/format'

export type SearchFilterKind = 'all' | 'segments' | 'questions'

export interface MeetingSearchPaneProps {
  query: string
  filter: SearchFilterKind
  result: MeetingSearchResult | null
  questions?: QuestionRecord[]
  evidenceContext?: EvidenceContext
  isOwner?: boolean
  loading: boolean
  effectiveTheme: 'light' | 'dark'
  onFilterChange: (filter: SearchFilterKind) => void
  onLoadMore: () => void
  onSelectSegment: (segmentId: string) => void
  onSelectQuestion: (questionId: string) => void
  onClose: () => void
}

export function MeetingSearchPane({
  query,
  filter,
  result,
  questions = [],
  evidenceContext,
  isOwner = false,
  loading,
  effectiveTheme,
  onFilterChange,
  onLoadMore,
  onSelectSegment,
  onSelectQuestion,
  onClose,
}: MeetingSearchPaneProps) {
  const segCount = result?.segment_total ?? 0
  const qCount = result?.question_total ?? 0
  const total = segCount + qCount
  const showSegments = filter === 'all' || filter === 'segments'
  const showQuestions = filter === 'all' || filter === 'questions'
  const canLoadMore = Boolean(
    (showSegments && result?.more_segments) || (showQuestions && result?.more_questions),
  )

  return (
    <section
      id="meeting-search-panel"
      aria-labelledby="meeting-search-heading"
      className="h-full min-h-0 flex flex-col bg-[var(--surface)]"
    >
      <div className="px-5 py-3 border-b border-[var(--line)] flex items-center justify-between gap-3 shrink-0">
        <div className="min-w-0">
          <div className="flex items-center gap-2">
            <Search className="w-4 h-4 text-[var(--accent)]" />
            <h2 id="meeting-search-heading" tabIndex={-1} className="text-[14.5px] font-semibold text-[var(--text)]">
              本场搜索
            </h2>
          </div>
          <p className="text-[12.5px] text-[var(--muted)] truncate mt-0.5 tabular-nums">
            关键词：「{query}」 · 共 {total} 条匹配
          </p>
        </div>
        <button
          id="close-meeting-search"
          type="button"
          onClick={onClose}
          className="mac-btn-secondary !h-[30px] !px-3 text-[12px] shrink-0"
        >
          <ArrowLeft className="w-3.5 h-3.5" />
          返回转写
        </button>
      </div>

      <div className="px-5 py-2.5 border-b border-[var(--line)] flex items-center justify-between gap-3 shrink-0">
        <GlassTabs
          key={`search-filter-${effectiveTheme}`}
          aria-label="结果类型"
          size="sm"
          value={filter}
          onValueChange={(v) => onFilterChange(v)}
          className="vera-glass-tabs"
          highlightClassName="bg-white dark:bg-[#364156] shadow-[0_1px_2px_rgba(15,23,42,0.08)]"
          options={[
            { value: 'all', label: `全部 ${total}` },
            { value: 'segments', label: `转写 ${segCount}` },
            { value: 'questions', label: `查证问题 ${qCount}` },
          ]}
        />
        <span role="status" aria-live="polite" className="text-[12px] text-[var(--muted)]">
          {loading ? '正在检索…' : ''}
        </span>
      </div>

      <div data-glass-skip="" className="flex-1 min-h-0 overflow-y-auto vera-scroll px-5 py-4 space-y-3">
        {!loading && total === 0 && (
          <div className="py-16 text-center text-[13.5px] text-[var(--muted)]">
            本场会议未找到与「{query}」匹配的发言或问题。
          </div>
        )}

        {showQuestions && (result?.questions ?? []).length > 0 && (
          <div className="space-y-2">
            <div className="text-[11.5px] font-medium text-[var(--muted)] px-1">查证问题</div>
            {result!.questions.map((q) => {
              const fullCard = selectCurrentQuestionById(questions, q.id, evidenceContext?.meetingId) ?? q
              const presented = evidenceContext ? questionPresentation(evidenceContext, fullCard) : null
              const displayState = presented ? presented.state : q.state
              const feishuJobs = presented?.feishuPendingJobs ?? []
              const hasFeishuUnknown = feishuJobs.some((job) => job.state === 'unknown')
              return (
                <button
                  key={`${q.meeting_id ?? ''}:${q.id}`}
                  type="button"
                  onClick={() => onSelectQuestion(q.id)}
                  className="w-full text-left rounded-2xl border border-[var(--line)] bg-[var(--panel)]/60 hover:bg-[var(--hover)] p-3.5 transition-colors cursor-pointer"
                >
                  <div className="flex items-center justify-between gap-2 mb-1">
                    <div className="flex items-center gap-1.5 flex-wrap">
                      <QuestionStateBadge state={displayState} />
                      {presented?.canCollapse && (
                        <span className="inline-flex items-center rounded-full border border-[var(--line)] bg-[var(--surface)] px-2 py-0.5 text-[11px] text-[var(--muted)]">
                          系统推断
                        </span>
                      )}
                      {isOwner && feishuJobs.length > 0 && (
                        <span className="inline-flex items-center rounded-full border border-[var(--warning-line)] bg-[var(--warning-bg)] px-2 py-0.5 text-[11px] font-medium text-[var(--warning)]">
                          {hasFeishuUnknown ? '飞书待核对' : '飞书待确认'}
                        </span>
                      )}
                    </div>
                    <span className="text-[11.5px] text-[var(--accent-ink)]">打开案卷 →</span>
                  </div>
                  <div className="text-[13.5px] font-medium text-[var(--text)]">{q.title}</div>
                </button>
              )
            })}
          </div>
        )}

        {showSegments && (result?.segments ?? []).length > 0 && (
          <div className="space-y-2">
            <div className="text-[11.5px] font-medium text-[var(--muted)] px-1">会议发言</div>
            {result!.segments.map((seg, idx) => {
              const segId = seg.segment_id || seg.id || String(idx)
              return (
                <button
                  key={`${segId}-${idx}`}
                  type="button"
                  onClick={() => onSelectSegment(segId)}
                  className="w-full text-left rounded-2xl border border-[var(--line)] bg-[var(--surface)] hover:bg-[var(--panel)] p-3.5 transition-colors"
                >
                  <div className="flex items-center justify-between gap-2 text-[11.5px] text-[var(--muted)] mb-1">
                    <span className="mono-num">
                      {formatShortClock(segmentTime(seg))} · {SPEECH_SOURCE_LABELS[seg.source] || seg.source}
                    </span>
                    <span className="text-[var(--accent-ink)]">定位到转写 →</span>
                  </div>
                  <p className="text-[13.5px] text-[var(--body-ink)] leading-relaxed">{seg.text}</p>
                </button>
              )
            })}
          </div>
        )}

        {canLoadMore && (
          <div className="pt-2 text-center">
            <button
              id="meeting-search-load-more"
              type="button"
              disabled={loading}
              onClick={onLoadMore}
              className="mac-btn-secondary !h-[32px] !px-4 text-[12.5px]"
            >
              {loading ? '正在加载…' : '加载更多'}
            </button>
          </div>
        )}
      </div>
    </section>
  )
}
