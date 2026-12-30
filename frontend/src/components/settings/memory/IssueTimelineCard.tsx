import React, { useEffect, useRef, useState } from 'react'
import { MoreHorizontal, Pencil, Pin } from 'lucide-react'
import type { BusinessMemoryIssueRecord } from '../../../lib/memoryV31Types'
import {
  BADGE_TONE, BTN_GHOST, BTN_PRIMARY, BTN_SECONDARY, FOCUS_RING,
  formatHumanAspect, formatIssueScopeLabel, highlightQueryParts, resolveIssueBadge, resolveTimelineRow,
} from './memoryHelpers'

const EDIT_REASONS = ['更正文字', '调整归属', '变更决定', '停止使用'] as const
const MENU_ITEM = `w-full text-left h-8 px-2.5 rounded-[8px] text-[12.5px] text-[var(--text)] hover:bg-[var(--nav-hover)] cursor-pointer ${FOCUS_RING}`

function Hl({ text, q }: { text: string; q: string }) {
  const p = highlightQueryParts(text, q)
  return Array.isArray(p) ? <>{p[0]}<mark className="vera-mark">{p[1]}</mark>{p[2]}</> : <>{p}</>
}

export function IssueTimelineCard({
  issue, searchQuery, busy, canPromoteHotwords, onOpenTranscriptSource,
  onSaveEdit, onTogglePin, onRequestRevoke, onRequestForget, onRequestFixDate, onPromoteHotword,
}: {
  issue: BusinessMemoryIssueRecord; searchQuery: string; busy: boolean; canPromoteHotwords: boolean
  onOpenTranscriptSource: (mid: string, sid: string) => void
  onSaveEdit: (issue: BusinessMemoryIssueRecord, p: { value: string; ownerNote: string; reason: string; targetId?: string; expectedVersion?: number }) => Promise<boolean>
  onTogglePin: (issue: BusinessMemoryIssueRecord) => Promise<void>
  onRequestRevoke: (issue: BusinessMemoryIssueRecord, trigger: HTMLElement | null) => void
  onRequestForget: (issue: BusinessMemoryIssueRecord, trigger: HTMLElement | null) => void
  onRequestFixDate: (issue: BusinessMemoryIssueRecord, mid: string, trigger: HTMLElement | null) => void
  onPromoteHotword?: (term: string) => Promise<void>
}) {
  const rows = (issue.timeline ?? []).map(resolveTimelineRow)
  const matchedSet = new Set(issue.matched_version_ids ?? [])
  const hasDeepHit = Boolean(issue.auto_expand_history) || rows.slice(3).some((r) => matchedSet.has(r.rowId))
  const [expanded, setExpanded] = useState(false)
  const [menuOpen, setMenuOpen] = useState(false)
  const [edit, setEdit] = useState<{ value: string; note: string; reason: string; error: string } | null>(null)
  const menuRef = useRef<HTMLDivElement>(null)
  const menuBtnRef = useRef<HTMLButtonElement>(null)

  const isExpanded = expanded || hasDeepHit
  const visibleRows = isExpanded ? rows : rows.slice(0, 3)
  const hiddenCount = Math.max(0, rows.length - 3)
  const badge = resolveIssueBadge(issue)
  const isInvalidated = Boolean(issue.source_invalidated || issue.status === 'source_invalidated')
  const ownerNote = String((issue as Record<string, unknown>).owner_note || '')
  const userEdited = Boolean((issue as Record<string, unknown>).user_edited) || rows.some((r) => r.origin === 'corrected' || r.origin === 'manual')
  const primaryQuote = isInvalidated ? null : (rows.find((r) => !r.sourceInvalidated && r.quotes[0]?.meeting_id && r.quotes[0]?.segment_id)?.quotes[0] ?? null)
  const activeFact = rows.find((r) => r.status === 'active') ?? rows[0]
  const currentDisplay = isInvalidated
    ? '依据来源已删除或失效，已撤下原定案正文，当前无法确认。'
    : issue.current_summary || issue.current_value || activeFact?.text || ''
  const titleText = issue.subject || formatHumanAspect(issue.aspect_key) || '未命名事项'
  const aspectLabel = formatHumanAspect(issue.aspect_key)
  const scopeLabel = formatIssueScopeLabel(issue.scope)

  useEffect(() => {
    if (!menuOpen) return
    const onDocDown = (e: MouseEvent) => { if (menuRef.current && !menuRef.current.contains(e.target as Node)) setMenuOpen(false) }
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') { setMenuOpen(false); menuBtnRef.current?.focus() } }
    document.addEventListener('mousedown', onDocDown); document.addEventListener('keydown', onKey)
    return () => { document.removeEventListener('mousedown', onDocDown); document.removeEventListener('keydown', onKey) }
  }, [menuOpen])

  const origValue = isInvalidated ? '' : currentDisplay
  const valueChanged = Boolean(edit && edit.value.trim() !== origValue.trim())
  const noteChanged = Boolean(edit && edit.note.trim() !== ownerNote.trim())
  const isDirty = Boolean(edit && (valueChanged || noteChanged || edit.reason === '停止使用'))

  const handleEditSubmit = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!edit || busy) return
    if (edit.reason === '停止使用') { setEdit(null); onRequestRevoke(issue, menuBtnRef.current); return }
    if (!valueChanged && !noteChanged) { setEdit(null); return }
    if (!edit.value.trim() && !edit.note.trim()) { setEdit({ ...edit, error: '请填写修订结论或个人补充说明。' }); return }
    const ok = await onSaveEdit(issue, {
      value: valueChanged ? edit.value.trim() : '', ownerNote: edit.note.trim(), reason: edit.reason,
      targetId: activeFact?.rowId || issue.issue_id, expectedVersion: activeFact?.version,
    })
    if (ok) setEdit(null)
  }

  return (
    <article data-issue-card={issue.issue_id} className="rounded-[14px] border border-[var(--line)] bg-[var(--surface)] p-4 space-y-3">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0 flex-1 space-y-1">
          <div className="flex flex-wrap items-center gap-2">
            <h4 className="text-[14px] font-semibold text-[var(--text)] tracking-normal"><Hl text={titleText} q={searchQuery} /></h4>
            {aspectLabel && aspectLabel !== titleText && <span className="text-[12px] text-[var(--muted)]">{aspectLabel}</span>}
            {scopeLabel && <span className={`rounded-full px-2 py-0.5 text-[11.5px] font-medium ${BADGE_TONE.neutral}`}>{scopeLabel}</span>}
            <span className={`rounded-full px-2 py-0.5 text-[11.5px] font-medium ${BADGE_TONE[badge.tone]}`}>{badge.label}</span>
            {issue.pinned && <span className={`rounded-full px-2 py-0.5 text-[11.5px] font-medium ${BADGE_TONE.neutral}`}>已置顶</span>}
            {userEdited && !isInvalidated && <span className={`rounded-full px-2 py-0.5 text-[11.5px] font-medium ${BADGE_TONE.accent}`}>我修改的</span>}
          </div>
          <p className="text-[13.5px] text-[var(--body-ink)] leading-relaxed"><Hl text={currentDisplay} q={searchQuery} /></p>
          {ownerNote && !isInvalidated && <p className="text-[12px] text-[var(--muted)]">个人说明：{ownerNote}</p>}
        </div>

        <div ref={menuRef} className="relative flex items-center gap-2 shrink-0">
          {primaryQuote && <button type="button" onClick={() => onOpenTranscriptSource(primaryQuote.meeting_id!, primaryQuote.segment_id!)} className={BTN_GHOST}>看原话</button>}
          {!isInvalidated && <button type="button" disabled={busy} onClick={() => { setMenuOpen(false); setEdit(edit ? null : { value: origValue, note: ownerNote, reason: EDIT_REASONS[0], error: '' }) }} className={BTN_SECONDARY}><Pencil className="w-3.5 h-3.5" />编辑</button>}
          <button ref={menuBtnRef} type="button" aria-label={`更多操作 ${titleText}`} aria-haspopup="menu" aria-expanded={menuOpen} disabled={busy} onClick={() => setMenuOpen((v) => !v)} className={BTN_GHOST}><MoreHorizontal className="w-4 h-4" />更多</button>
          {menuOpen && (
            <div role="menu" className="absolute right-0 top-[calc(100%+6px)] z-30 min-w-[160px] rounded-[12px] border border-[var(--border)] bg-[var(--raised)] p-1.5 shadow-[0_14px_34px_rgba(15,23,42,0.16)] flex flex-col gap-0.5">
              <button type="button" role="menuitem" onClick={() => { setMenuOpen(false); void onTogglePin(issue) }} className={`${MENU_ITEM} inline-flex items-center gap-2`}><Pin className="w-3.5 h-3.5 text-[var(--muted)]" />{issue.pinned ? '取消置顶' : '置顶'}</button>
              {canPromoteHotwords && onPromoteHotword && issue.subject && <button type="button" role="menuitem" onClick={() => { setMenuOpen(false); void onPromoteHotword(issue.subject!) }} className={MENU_ITEM}>加入常驻热词</button>}
              {issue.status !== 'revoked' && !isInvalidated && <button type="button" role="menuitem" onClick={() => { setMenuOpen(false); onRequestRevoke(issue, menuBtnRef.current) }} className={MENU_ITEM}>标为作废…</button>}
              <button type="button" role="menuitem" onClick={() => { setMenuOpen(false); onRequestForget(issue, menuBtnRef.current) }} className={`w-full text-left h-8 px-2.5 rounded-[8px] text-[12.5px] text-[var(--danger)] hover:bg-[var(--danger-bg)] cursor-pointer ${FOCUS_RING}`}>忘掉这项记忆…</button>
            </div>
          )}
        </div>
      </div>

      {edit && (
        <form onSubmit={handleEditSubmit} onKeyDown={(e) => { if (e.key === 'Escape') { e.preventDefault(); setEdit(null) } }} className="rounded-[12px] border border-[var(--border)] bg-[var(--panel)] p-3.5 space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <span className="text-[13px] font-semibold text-[var(--text)]">原位编辑事项（不改写原始会议引文）</span>
            <span className={`rounded-full px-2 py-0.5 text-[11.5px] font-medium ${isDirty ? BADGE_TONE.accent : BADGE_TONE.neutral}`}>{isDirty ? '内容已改动' : '已预填当前内容'}</span>
          </div>
          <label className="block space-y-1"><span className="text-[12px] font-medium text-[var(--body-ink)]">当前结论</span><textarea aria-label="当前结论" rows={2} value={edit.value} onChange={(e) => setEdit({ ...edit, value: e.target.value, error: '' })} className="mac-textarea text-[13px]" /></label>
          <label className="block space-y-1"><span className="text-[12px] font-medium text-[var(--body-ink)]">个人补充说明（与会议原话分开保存）</span><input aria-label="个人补充说明" value={edit.note} onChange={(e) => setEdit({ ...edit, note: e.target.value, error: '' })} placeholder="选填：个人核实说明，不改写原始引文" className="vera-field !h-9 text-[12.5px]" /></label>
          <div className="flex flex-wrap items-center gap-2">
            <span className="text-[12px] font-medium text-[var(--body-ink)]">修改性质：</span>
            {EDIT_REASONS.map((r) => (
              <button key={r} type="button" aria-pressed={edit.reason === r} onClick={() => setEdit({ ...edit, reason: r })} className={`h-8 px-3 rounded-[8px] border text-[12.5px] font-medium cursor-pointer ${FOCUS_RING} ${edit.reason === r ? 'border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent-ink)]' : 'border-[var(--border)] bg-[var(--surface)] text-[var(--body-ink)]'}`}>{r}</button>
            ))}
          </div>
          {edit.error && <p role="alert" className="text-[12px] text-[var(--danger)]">{edit.error}</p>}
          <div className="flex items-center justify-end gap-2">
            <button type="button" onClick={() => setEdit(null)} className={BTN_SECONDARY}>取消</button>
            <button type="submit" disabled={busy || !isDirty} className={BTN_PRIMARY}>{busy ? '保存中…' : '保存修改'}</button>
          </div>
        </form>
      )}

      {visibleRows.length > 0 && (
        <div className="pt-2 border-t border-[var(--line)] space-y-1.5">
          {visibleRows.map((row) => {
            const isHit = Boolean(searchQuery.trim()) && matchedSet.has(row.rowId)
            const tone: keyof typeof BADGE_TONE = row.sourceInvalidated ? 'warning' : row.status === 'revoked' ? 'danger' : row.status === 'active' ? 'success' : row.status === 'superseded' ? 'neutral' : 'accent'
            const q0 = row.quotes.find((q) => q.meeting_id && q.segment_id), fixMid = row.quotes.find((q) => q.meeting_id)?.meeting_id
            return (
              <div key={row.rowId} data-timeline-row={row.rowId} data-search-hit={isHit ? 'true' : undefined} className={`rounded-[8px] px-2.5 py-1.5 flex flex-wrap items-center gap-2 text-[12.5px] ${isHit ? 'bg-[var(--accent-soft)]/55 border border-[var(--accent-ring)]' : ''}`}>
                <span className="w-[88px] shrink-0 text-[12px] text-[var(--muted)] tabular">{row.date}</span>
                <span className="flex-1 min-w-[180px] text-[var(--body-ink)] leading-snug flex flex-wrap items-center gap-2">
                  <span><Hl text={row.text} q={searchQuery} /></span>
                  {row.statusLabel && <span className={`rounded-full px-2 py-0.5 text-[11px] font-medium ${BADGE_TONE[tone]}`}>{row.statusLabel}</span>}
                  {!row.timeTrusted && !row.sourceInvalidated && fixMid && <button type="button" onClick={(e) => onRequestFixDate(issue, fixMid, e.currentTarget)} className={`h-8 px-2 rounded-[8px] text-[12px] font-medium text-[var(--accent-ink)] hover:bg-[var(--accent-soft)] cursor-pointer ${FOCUS_RING}`}>修正会议日期</button>}
                </span>
                {q0 && !row.sourceInvalidated
                  ? <button type="button" onClick={() => onOpenTranscriptSource(q0.meeting_id!, q0.segment_id!)} className={`h-8 px-2 rounded-[8px] text-[12px] text-[var(--muted)] hover:text-[var(--text)] hover:bg-[var(--nav-hover)] cursor-pointer shrink-0 ${FOCUS_RING}`}>看依据</button>
                  : <span className="text-[12px] text-[var(--muted)] shrink-0">来源已失效</span>}
              </div>
            )
          })}
          {hiddenCount > 0 && <button type="button" onClick={() => setExpanded((v) => !v)} className={`h-8 px-2.5 rounded-[8px] text-[12px] font-medium text-[var(--accent-ink)] hover:bg-[var(--accent-soft)] cursor-pointer ${FOCUS_RING}`}>{isExpanded ? '收起更早记录' : `展开更早的 ${hiddenCount} 条记录`}</button>}
        </div>
      )}
    </article>
  )
}
