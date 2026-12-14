import { questionPresentation, type EvidenceContext } from './questionPresentation'
import { Plus } from 'lucide-react'
import { GlassTabs } from '../liquid-glass'
import { EvidenceStatusBadge, QuestionStateBadge } from '../common/EvidenceBadge'
import type { QuestionRecord } from '../../lib/types'
import {
  formatShortClock,
  isActionableQuestion,
  isDoneQuestion,
  isWorkingQuestion,
} from '../../lib/format'

export type QueueFilterKind = 'all' | 'action' | 'working' | 'done'

export interface QuestionsPaneProps {
  questions: QuestionRecord[]
  evidenceContext?: EvidenceContext
  selectedQuestionId: string | null
  filter: QueueFilterKind
  isEnded: boolean
  effectiveTheme: 'light' | 'dark'
  onFilterChange: (filter: QueueFilterKind) => void
  onSelectQuestion: (id: string) => void
  onAddQuestion: () => void
}

export function QuestionsPane({
  questions,
  evidenceContext,
  selectedQuestionId,
  filter,
  isEnded,
  effectiveTheme,
  onFilterChange,
  onSelectQuestion,
  onAddQuestion,
}: QuestionsPaneProps) {
  const rows = questions.map(q => ({ q, ...questionPresentation(evidenceContext, q) }))
  const actionCount = rows.filter((q) => isActionableQuestion(q.state)).length
  const workingCount = rows.filter((q) => isWorkingQuestion(q.state)).length
  const doneCount = rows.filter((q) => isDoneQuestion(q.state)).length

  const filtered = rows.filter((q) => {
    if (filter === 'action') return isActionableQuestion(q.state)
    if (filter === 'working') return isWorkingQuestion(q.state)
    if (filter === 'done') return isDoneQuestion(q.state)
    return true
  })

  return (
    <section
      id="questions-panel"
      aria-label="查证问题"
      className="h-full min-h-0 flex flex-col bg-[var(--surface)]"
    >
      <div className="h-12 px-4 border-b border-[var(--line)] flex items-center justify-between gap-2 shrink-0">
        <h2 className="text-[14px] font-semibold text-[var(--text)]">
          查证问题 <span className="text-[var(--muted)] font-normal mono-num">{questions.length}</span>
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
            { value: 'all', label: `全部 ${questions.length}` },
            { value: 'action', label: `待办 ${actionCount}` },
            { value: 'working', label: `查证 ${workingCount}` },
            { value: 'done', label: `完成 ${doneCount}` },
          ]}
        />
      </div>

      <div className="flex-1 min-h-0 overflow-y-auto vera-scroll p-3 space-y-2">
        {filtered.length === 0 ? (
          <div className="py-12 px-4 text-center space-y-1.5">
            <p className="text-[13px] font-medium text-[var(--text)]">
              {questions.length === 0 ? '尚无查证问题' : '当前筛选下没有问题'}
            </p>
            <p className="text-[12px] text-[var(--muted)]">
              讨论中提出明确查证请求时会自动出现在这里，也可点击右上角手动提问。
            </p>
          </div>
        ) : (
          filtered.map(({ q, state, shortAnswer, evidenceStatus }) => {
            const active = selectedQuestionId === q.id
            return (
              <button
                key={q.id}
                type="button"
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
                    <EvidenceStatusBadge status={evidenceStatus} />
                  </div>
                  <span className="text-[12px] text-[var(--muted)] mono-num shrink-0">
                    {formatShortClock(q.created_at)}
                  </span>
                </div>
                <div className="text-[13px] font-medium text-[var(--text)] leading-snug text-balance">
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
        )}
      </div>
    </section>
  )
}
