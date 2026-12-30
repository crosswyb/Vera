import type { ReactNode } from 'react'
import { createDraft } from '../../../lib/viewDraft'
import type { BusinessMemoryEntry, BusinessMemorySnapshot } from '../../../lib/types'
import type {
  BusinessMemoryIssueRecord, ContinuitySourceRef, IssueTimelineEntry, MemoryRecoveryItem, RecipientIdentityInfo,
} from '../../../lib/memoryV31Types'

export type MemoryApi = <T = unknown>(
  path: string,
  opts?: { method?: 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE'; body?: unknown; signal?: AbortSignal },
) => Promise<T>
export type MemoryEntryKind = 'term' | 'rule' | 'verification'
export interface MemoryEditDraft {
  id: string; version: number; pinned: boolean; kind: MemoryEntryKind
  subject: string; key: string; scope: string; aliasesText: string; effective_on: string; text: string
}
export type ManualDraft = Omit<MemoryEditDraft, 'id' | 'version' | 'pinned'>
export interface HistoryGrantItem { meeting_id: string; title: string; allowed?: boolean; excluded?: boolean }
export interface LearningJobRow {
  id: string; meeting_id?: string; meeting_title?: string; status?: string; state?: string
  paused_by_user?: boolean; error?: string; retryable?: boolean; partial?: boolean
}
export interface NormalizedMemorySource { meeting_id: string; title: string; segment_id?: string; summary_anchor?: string }
export const EMPTY_MANUAL_DRAFT: ManualDraft = { kind: 'term', subject: '', key: '', scope: '', aliasesText: '', effective_on: '', text: '' }
export function createSettingsDrafts() {
  return {
    manual: createDraft(EMPTY_MANUAL_DRAFT),
    exclusions: createDraft({ filter: '', status: 'all' as 'all' | 'included' | 'excluded' }),
    history: createDraft({ filter: '', status: 'all' as 'all' | 'allowed' | 'excluded' | 'ask' }),
  }
}
export type SettingsDrafts = ReturnType<typeof createSettingsDrafts>

export const FOCUS_RING = 'focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[var(--accent)]'
export const BTN_PRIMARY = `mac-btn-primary !h-8 !px-3.5 text-[12.5px] dark:!bg-[#0063cc] dark:hover:!bg-[#0052ad] dark:!text-white ${FOCUS_RING}`
export const BTN_SECONDARY = `mac-btn-secondary !h-8 !px-3 text-[12.5px] ${FOCUS_RING}`
export const BTN_DANGER = `mac-btn-danger !h-8 !px-3 text-[12.5px] dark:!bg-[#c53030] dark:hover:!bg-[#b02626] dark:!text-white ${FOCUS_RING}`
export const BTN_GHOST = `mac-btn-ghost !h-8 !px-2.5 text-[12.5px] ${FOCUS_RING}`
export const BADGE_TONE = {
  neutral: 'bg-[var(--panel)] text-[var(--muted)] border border-[var(--line)]',
  accent: 'bg-[var(--accent-soft)] text-[var(--accent-ink)] border border-[var(--accent-ring)]',
  success: 'bg-[var(--success-bg)] text-[var(--success)] border border-[var(--success-line)]',
  warning: 'bg-[var(--warning-bg)] text-[var(--warning)] border border-[var(--warning-line)]',
  danger: 'bg-[var(--danger-bg)] text-[var(--danger)] border border-[var(--danger-line)]',
} as const
export const MEMORY_KIND_LABELS: Record<string, string> = { term: '术语', rule: '业务口径', verification: '查证依据' }
const JOB_STATUS_LABELS: Record<string, string> = { queued: '排队中', running: '正在学习', processing: '正在整理', paused: '已暂停', failed: '学习未完成', partial: '部分完成', interrupted: '已中断', done: '已完成', completed: '已完成', cancelled: '已停止', stopped: '已停止' }
const JOB_ERROR_LABELS: Record<string, string> = { stopped: '已停止', interrupted: '学习中断', collection_limit: '已达到学习内容采集上限', outcome_unknown: '学习结果待确认', request_failed: '模型请求失败', timeout: '模型响应超时', retry_authorization_changed: '重试已停止，需重新核对授权' }
export const formatLearningJobStatus = (s?: string) => (s && JOB_STATUS_LABELS[s]) || '处理中'
export const formatLearningError = (e: string) => JOB_ERROR_LABELS[e] || (/^[a-z][a-z0-9_.:-]*$/i.test(e) ? '学习任务异常' : e)
export const canResumePausedJob = (job: { paused_by_user?: boolean } | undefined | null, snap: BusinessMemorySnapshot | null) =>
  !job || !snap?.enabled ? false : typeof job.paused_by_user === 'boolean' ? job.paused_by_user : snap.learning_consent !== false && Boolean(snap.learning_paused)

export function deriveLearningState(snap: BusinessMemorySnapshot | null) {
  const sourceJobs = (snap?.sources ?? []).filter((s) =>
    ['queued', 'running', 'processing', 'paused', 'failed', 'partial', 'interrupted'].includes(s.status || s.state || '') ||
    s.partial || s.requires_source_authorization || Boolean(s.error))
  const activeSourceJob =
    sourceJobs.find((s) => ['running', 'processing'].includes(s.status || s.state || '')) ??
    sourceJobs.find((s) => (s.status || s.state) === 'queued') ??
    sourceJobs.find((s) => (s.status || s.state) === 'paused' && canResumePausedJob(s, snap)) ??
    sourceJobs.find((s) => (s.status || s.state) === 'paused')
  const paused = Boolean(activeSourceJob && (snap?.learning_paused || (activeSourceJob.status || activeSourceJob.state) === 'paused'))
  const canResume = paused && canResumePausedJob(activeSourceJob, snap)
  const disabledPause = Boolean(paused && !canResume && !snap?.enabled)
  const progress = snap?.progress ?? (activeSourceJob ? {
    active: true, paused, interrupted: false,
    phase: paused ? (canResume ? '已暂停' : disabledPause ? '业务记忆已停用' : '自动学习已关闭') : formatLearningJobStatus(activeSourceJob.status || activeSourceJob.state),
    message: paused
      ? `${canResume ? '学习已暂停' : disabledPause ? '业务记忆已停用，任务已暂停' : '自动学习已关闭，任务已暂停'}：${activeSourceJob.title}`
      : `${formatLearningJobStatus(activeSourceJob.status || activeSourceJob.state)}：${activeSourceJob.title}`,
    meeting_title: activeSourceJob.title, current: activeSourceJob.review_completed ?? 0,
    total: (activeSourceJob.review_completed ?? 0) + (activeSourceJob.review_pending ?? 0),
  } : null)
  const rows: LearningJobRow[] = snap?.jobs?.length ? snap.jobs : sourceJobs.map((s) => ({
    id: s.meeting_id, meeting_id: s.meeting_id, meeting_title: s.title, status: s.status || s.state,
    state: s.state, paused_by_user: s.paused_by_user, error: s.error || undefined,
    retryable: Boolean(s.error || s.partial || s.requires_source_authorization), partial: s.partial,
  }))
  return { activeSourceJob, canResume, disabledPause, progress, rows }
}

export function getEntrySources(entry: BusinessMemoryEntry, titles?: Map<string, string>): NormalizedMemorySource[] {
  const out: NormalizedMemorySource[] = [], seen = new Set<string>()
  const push = (mid?: string | null, title?: string | null, segId?: string | null, anchor?: string | null) => {
    if (!mid) return
    const k = `${mid}|${segId || ''}|${anchor || ''}`
    if (seen.has(k)) return
    seen.add(k)
    out.push({ meeting_id: mid, title: (title && title.trim()) || titles?.get(mid) || '历史会议', segment_id: segId || undefined, summary_anchor: anchor || undefined })
  }
  for (const s of entry.sources ?? []) push(s.meeting_id, s.title || s.meeting_title, s.segment_id, s.summary_anchor)
  if (!out.length) push(entry.source_meeting_id || entry.meeting_id, entry.source_meeting_title, entry.source_segment_id, entry.source_anchor)
  return out
}

export const normalizeEntryKind = (k?: string): MemoryEntryKind => (k === 'rule' || k === 'verification' ? k : 'term')
export const parseAliasesInput = (raw: string): string[] => Array.from(new Set(raw.split(/[,，、]/).map((s) => s.trim()).filter(Boolean)))
export const createDraftFromEntry = (e: BusinessMemoryEntry): MemoryEditDraft => ({
  id: e.id, version: e.version ?? 1, pinned: Boolean(e.pinned), kind: normalizeEntryKind(e.kind),
  subject: e.subject ?? '', key: e.key ?? '', scope: e.scope ?? '',
  aliasesText: (e.aliases ?? []).join('，'), effective_on: e.effective_on ?? '', text: e.text ?? '',
})

export function getChangedMemoryFields(entry: BusinessMemoryEntry, d: MemoryEditDraft): string[] {
  const out: string[] = [], a0 = parseAliasesInput((entry.aliases ?? []).join(',')), a1 = parseAliasesInput(d.aliasesText)
  if (normalizeEntryKind(entry.kind) !== d.kind) out.push('分类')
  if ((entry.subject ?? '').trim() !== d.subject.trim()) out.push('对象')
  if ((entry.key ?? '').trim() !== d.key.trim()) out.push('名称')
  if ((entry.scope ?? '').trim() !== d.scope.trim()) out.push('适用范围')
  if (a0.length !== a1.length || a0.some((v, i) => v !== a1[i])) out.push('别名')
  if ((entry.effective_on ?? '').trim() !== d.effective_on.trim()) out.push('生效日期')
  if ((entry.text ?? '').trim() !== d.text.trim()) out.push('内容')
  return out
}
export function validateMemoryDraft(d: Pick<MemoryEditDraft, 'subject' | 'key' | 'scope' | 'aliasesText' | 'effective_on' | 'text'>): string | null {
  const s = d.subject.trim(), k = d.key.trim(), t = d.text.trim(), sc = d.scope.trim(), eff = d.effective_on.trim(), aliases = parseAliasesInput(d.aliasesText)
  if (s.length < 2 || s.length > 80) return '项目或对象需 2–80 字。'
  if (k.length < 2 || k.length > 80) return '记忆名称需 2–80 字。'
  if (t.length < 4 || t.length > 400) return '记忆内容需 4–400 字。'
  if (sc.length > 120) return '适用范围不能超过 120 字。'
  if (aliases.length > 6) return '别名最多填写 6 个。'
  if (aliases.some((a) => a.length < 2 || a.length > 80)) return '每个别名需 2–80 字。'
  if (eff && !/^\d{4}-\d{2}-\d{2}$/.test(eff)) return '生效日期格式应为 YYYY-MM-DD。'
  return null
}
export const formatRecipientLine = (identity?: RecipientIdentityInfo | null, fallback?: { label?: string; name?: string; base_url?: string; endpoint?: string } | null) =>
  ({ name: identity?.name || fallback?.label || fallback?.name || '当前已选文字服务', address: identity?.interface || identity?.base_url || identity?.endpoint || fallback?.base_url || fallback?.endpoint || '' })
export const formatHumanAspect = (v?: string) => { const t = (v || '').trim(); return !t || /^[a-z0-9_.:-]+$/i.test(t) ? '' : t }
const ISSUE_SCOPE_LABELS: Record<string, string> = {
  general: '', default: '', global: '', all: '', none: '', unknown: '',
  production: '生产环境', prod: '生产环境', testing: '测试环境', test: '测试环境', qa: '测试环境',
  staging: '预发环境', preprod: '预发环境', uat: '预发环境', dev: '开发环境', development: '开发环境',
  pilot: '试点范围', dr_site: '灾备站', core_network: '核心网',
}
export function formatIssueScopeLabel(scope?: string | null): string {
  const t = (scope || '').trim()
  if (!t) return ''
  const key = t.toLowerCase().replace(/[\s-]+/g, '_')
  if (key in ISSUE_SCOPE_LABELS) return ISSUE_SCOPE_LABELS[key]
  return /^[a-z0-9_.:-]+$/i.test(t) ? '' : t
}

export interface NormalizedTimelineRow {
  rowId: string; version: number; date: string; text: string; ownerNote: string
  status: string; statusLabel: string; sourceInvalidated: boolean; timeTrusted: boolean
  quotes: ContinuitySourceRef[]; origin: string
}

export function resolveTimelineRow(raw: IssueTimelineEntry): NormalizedTimelineRow {
  const r = raw as Record<string, unknown>
  const quotes = (Array.isArray(r.quotes) ? r.quotes : raw.source_refs ?? []) as ContinuitySourceRef[]
  const validQuotes = quotes.filter((q) => !q.source_deleted)
  const rawStatus = String(r.status || raw.validity_status || '')
  const sourceInvalidated = Boolean(raw.source_invalidated) || rawStatus === 'source_invalidated' || (quotes.length > 0 && validQuotes.length === 0)
  const rawDate = String(r.date || raw.occurred_at || raw.effective_from || '')
  return {
    rowId: String(r.version_id || raw.id || raw.fact_id || ''), version: Number(raw.version ?? 1),
    date: rawDate ? rawDate.slice(0, 10) : '日期未核实',
    text: sourceInvalidated ? '该条记录所依赖的原话来源已删除，正文已撤下。' : String(raw.text || raw.value || ''),
    ownerNote: String(raw.owner_note || ''), status: sourceInvalidated ? 'source_invalidated' : rawStatus || 'superseded',
    statusLabel: sourceInvalidated ? '依据失效 · 当前无法确认' : String(r.status_label || raw.validity_label || ''),
    sourceInvalidated, timeTrusted: raw.time_trusted !== false, quotes: validQuotes, origin: String(raw.origin || 'learned'),
  }
}

export function resolveIssueBadge(issue: BusinessMemoryIssueRecord): { label: string; tone: keyof typeof BADGE_TONE } {
  if (issue.source_invalidated || issue.status === 'source_invalidated') return { label: '依据失效 · 当前无法确认', tone: 'warning' }
  if (issue.status === 'active') return { label: issue.status_label || '现行有效', tone: 'success' }
  if (issue.status === 'revoked') return { label: issue.status_label || '已作废', tone: 'danger' }
  if (issue.status === 'suspended' || issue.status === 'conflict') return { label: issue.status_label || '待核实', tone: 'warning' }
  return { label: issue.status_label || '仅历史可核实', tone: 'neutral' }
}

export type CanonicalRecoveryCategory = 'outcome_unknown' | 'completed' | 'not_sent' | 'endpoint_changed' | 'quota_exceeded' | 'missing_source' | 'offline'
export function normalizeRecoveryCategory(cat: MemoryRecoveryItem['category']): CanonicalRecoveryCategory {
  if (cat === 'recipient_changed' || cat === 'endpoint_changed') return 'endpoint_changed'
  if (cat === 'source_missing' || cat === 'missing_source') return 'missing_source'
  if (cat === 'outcome_unknown' || cat === 'completed' || cat === 'not_sent' || cat === 'quota_exceeded' || cat === 'offline') return cat
  return 'not_sent'
}
export function highlightQueryParts(text: string, query: string): ReactNode {
  const q = query.trim()
  if (!q || !text) return text
  const idx = text.toLowerCase().indexOf(q.toLowerCase())
  return idx < 0 ? text : [text.slice(0, idx), text.slice(idx, idx + q.length), text.slice(idx + q.length)]
}
