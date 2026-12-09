import { AlertTriangle, BookOpen, CheckCircle2, HelpCircle, Loader2, MinusCircle } from 'lucide-react'
import { evidenceStateLabel, questionStateLabel } from '../../lib/format'

export function QuestionStateBadge({ state }: { state?: string }) {
  const label = questionStateLabel(state)
  let tone = 'bg-[var(--panel)] text-[var(--muted)] border-[var(--line)]'
  let icon = <HelpCircle className="w-3.5 h-3.5" strokeWidth={1.7} />

  if (['answered', 'completed', 'done'].includes(state || '')) {
    tone = 'bg-[var(--success-bg)] text-[var(--success)] border-[var(--success-line)]'
    icon = <CheckCircle2 className="w-3.5 h-3.5" strokeWidth={1.7} />
  } else if (
    ['candidate', 'needs_approval', 'needs_query', 'needs_review', 'paused', 'outcome_unknown'].includes(
      state || '',
    )
  ) {
    tone = 'bg-[var(--warning-bg)] text-[var(--warning)] border-[var(--warning-line)]'
    icon = <AlertTriangle className="w-3.5 h-3.5" strokeWidth={1.7} />
  } else if (['backlog', 'queued', 'running', 'searching', 'synthesizing'].includes(state || '')) {
    tone = 'bg-[var(--accent-soft)] text-[var(--accent-ink)] border-transparent'
    icon = <Loader2 className="w-3.5 h-3.5 animate-spin" strokeWidth={1.7} />
  } else if (state === 'failed') {
    tone = 'bg-[var(--danger-bg)] text-[var(--danger)] border-[var(--danger-line)]'
    icon = <MinusCircle className="w-3.5 h-3.5" strokeWidth={1.7} />
  }

  return (
    <span
      className={`inline-flex items-center gap-1 rounded-full border px-2.5 py-0.5 text-[12px] font-medium leading-4 whitespace-nowrap ${tone}`}
    >
      {icon}
      {label}
    </span>
  )
}

export function EvidenceStatusBadge({ status }: { status?: string }) {
  const label = evidenceStateLabel(status)
  if (!label) return null

  let tone = 'bg-[var(--panel)] text-[var(--muted)] border-[var(--line)]'
  let icon = <BookOpen className="w-3.5 h-3.5" strokeWidth={1.7} />

  if (status === 'supported' || status === 'meeting_context') {
    tone = 'bg-[var(--success-bg)] text-[var(--success)] border-[var(--success-line)]'
    icon = <CheckCircle2 className="w-3.5 h-3.5" strokeWidth={1.7} />
  } else if (status === 'mixed') {
    tone = 'bg-[var(--warning-bg)] text-[var(--warning)] border-[var(--warning-line)]'
    icon = <AlertTriangle className="w-3.5 h-3.5" strokeWidth={1.7} />
  } else if (status === 'insufficient') {
    tone = 'bg-[var(--panel)] text-[var(--muted)] border-[var(--border)]'
    icon = <MinusCircle className="w-3.5 h-3.5" strokeWidth={1.7} />
  }

  return (
    <span
      className={`inline-flex items-center gap-1 rounded-full border px-2.5 py-0.5 text-[12px] font-medium leading-4 whitespace-nowrap ${tone}`}
    >
      {icon}
      {label}
    </span>
  )
}
