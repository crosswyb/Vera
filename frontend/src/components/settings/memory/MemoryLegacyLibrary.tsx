import React, { memo, useCallback, useMemo, useRef, useState } from 'react'
import { ArrowLeft, Check, Pencil, Plus, RotateCcw } from 'lucide-react'
import { useVirtualWindow } from '../../../hooks/useVirtualWindow'
import { extractDraftHotwordCandidates, type DraftHotwordCandidateResult } from '../../../lib/memoryHotwords'
import type { BusinessMemoryEntry, BusinessMemorySnapshot } from '../../../lib/types'
import {
  BTN_DANGER, BTN_PRIMARY, BTN_SECONDARY, FOCUS_RING, MEMORY_KIND_LABELS,
  createDraftFromEntry, getChangedMemoryFields, getEntrySources, parseAliasesInput, validateMemoryDraft,
  type MemoryEditDraft, type MemoryEntryKind,
} from './memoryHelpers'

const EMPTY_SOURCES: NonNullable<BusinessMemorySnapshot['sources']> = []

const MemorySourceMeetingSelect = memo(function MemorySourceMeetingSelect({
  sources, value, onChange,
}: { sources: NonNullable<BusinessMemorySnapshot['sources']>; value: string; onChange: (mid: string) => void }) {
  return (
    <select value={value} onChange={(e) => onChange(e.target.value)} className="vera-select">
      <option value="">全部来源会议</option>
      {sources.map((s) => <option key={s.meeting_id} value={s.meeting_id}>{s.title}</option>)}
    </select>
  )
})

export function HotwordCandidateChips({ id, label, savedSuffix, candidates, remainingSlots, disabled, onPromote }: {
  id?: string; label: string; savedSuffix: string; candidates: DraftHotwordCandidateResult | null
  remainingSlots: number; disabled: boolean; onPromote: (terms: string[]) => Promise<void>
}) {
  if (!candidates || (!candidates.toAdd.length && !candidates.alreadySaved.length)) return null
  return (
    <div id={id} className="flex flex-wrap items-center gap-2 rounded-lg border border-[var(--line)] bg-[var(--panel)]/45 px-3 py-2 text-[11.5px]">
      {remainingSlots > 0 && candidates.toAdd.length > 0 && (
        <>
          <span className="text-[var(--muted)]">{label}</span>
          {candidates.toAdd.slice(0, remainingSlots).map((term) => (
            <button key={term} type="button" disabled={disabled} onClick={() => void onPromote([term])} className={`inline-flex items-center gap-1 h-8 rounded-full border border-[var(--border)] bg-[var(--surface)] px-2.5 text-[12px] font-medium text-[var(--accent-ink)] hover:bg-[var(--accent-soft)] cursor-pointer disabled:opacity-50 ${FOCUS_RING}`}>
              <Plus className="w-3 h-3" /><span>{term}</span>
            </button>
          ))}
        </>
      )}
      {candidates.alreadySaved.map((term) => (
        <span key={term} className="inline-flex items-center gap-1 rounded-full border border-[var(--line)] bg-[var(--surface)]/75 px-2 py-0.5 text-[11.5px] text-[var(--muted)]">
          <Check className="w-3 h-3 text-[var(--success)]" /><span>{term} {savedSuffix}</span>
        </span>
      ))}
    </div>
  )
}

export interface HotwordBridgeState {
  effective: string[]; count: number; remaining: number; promoting: boolean
  canPromote: boolean; onPromote: (terms: string[]) => Promise<void>; onOpenSettings?: () => void
}

export function MemoryLegacyLibrary({
  entries, sources, meetingTitleMap, selectedEntryId, locateKey, inlineDraft, inlineError, busy, hotwords,
  onBackHome, onSelectEntry, onRequestLocate, onClearLocate, onStartInlineEdit, onChangeInlineDraft,
  onClearInlineError, onSaveInlineEdit, onEntryAction, onOpenTranscriptSource, onOpenSummaryRevision,
}: {
  entries: BusinessMemoryEntry[]; sources?: BusinessMemorySnapshot['sources']; meetingTitleMap: Map<string, string>
  selectedEntryId: string | null; locateKey: string | null; inlineDraft: MemoryEditDraft | null; inlineError: string
  busy: boolean; hotwords: HotwordBridgeState
  onBackHome: () => void; onSelectEntry: (id: string) => void; onRequestLocate: (id: string) => void; onClearLocate: () => void
  onStartInlineEdit: (e: BusinessMemoryEntry) => void; onChangeInlineDraft: (d: MemoryEditDraft | null) => void
  onClearInlineError: () => void; onSaveInlineEdit: (e: BusinessMemoryEntry, d: MemoryEditDraft) => Promise<void>
  onEntryAction: (e: BusinessMemoryEntry, action: 'forget' | 'only_meeting') => Promise<void>
  onOpenTranscriptSource: (mid: string, sid: string) => void; onOpenSummaryRevision: (mid: string, anchor?: string) => void
}) {
  const [dirQuery, setDirQuery] = useState('')
  const [dirMeeting, setDirMeeting] = useState('')
  const scrollRef = useRef<HTMLDivElement | null>(null)
  const listRef = useRef<HTMLDivElement | null>(null)

  const indexed = useMemo(() => entries.map((entry) => {
    const meetingIds = new Set<string>(entry.meeting_id ? [entry.meeting_id] : [])
    for (const s of getEntrySources(entry, meetingTitleMap)) meetingIds.add(s.meeting_id)
    return { entry, meetingIds, hayLower: `${entry.subject} ${entry.key} ${entry.text} ${(entry.aliases || []).join(' ')}`.toLowerCase() }
  }), [entries, meetingTitleMap])

  const filtered = useMemo(() => {
    const q = dirQuery.trim().toLowerCase()
    if (!dirMeeting && !q) return entries
    return indexed.filter((i) => (!dirMeeting || i.meetingIds.has(dirMeeting)) && (!q || i.hayLower.includes(q))).map((i) => i.entry)
  }, [entries, indexed, dirMeeting, dirQuery])

  const selectedIdx = useMemo(() => !filtered.length ? -1 : !selectedEntryId ? 0 : Math.max(0, filtered.findIndex((e) => e.id === selectedEntryId)), [filtered, selectedEntryId])
  const selected = selectedIdx >= 0 ? filtered[selectedIdx] : null
  const selectedSources = useMemo(() => (selected ? getEntrySources(selected, meetingTitleMap) : []), [selected, meetingTitleMap])
  const getKey = useCallback((i: number) => filtered[i]?.id ?? String(i), [filtered])
  const virtual = useVirtualWindow({
    count: filtered.length, estimateSize: 52, itemGap: 4, scrollRef, listRef, measureVariable: true,
    getItemKey: getKey, overscan: 8, threshold: 40, locateIndex: selectedIdx,
    locateKey: filtered.length > 40 ? locateKey : null, resetKey: `${dirQuery}:${dirMeeting}`, viewportHeightOverride: 380,
  })
  const isVisible = useCallback((idx: number, el?: HTMLElement | null) => {
    const sc = scrollRef.current
    if (!sc) return true
    if (el) { const sr = sc.getBoundingClientRect(), br = el.getBoundingClientRect(); if (sr.height > 0 && br.height > 0) return br.top >= sr.top - 1 && br.bottom <= sr.bottom + 1 }
    const top = sc.scrollTop, bottom = top + (sc.clientHeight > 0 ? sc.clientHeight : 380)
    return idx * 56 >= top - 1 && idx * 56 + 52 <= bottom + 1
  }, [])

  const activeDraft = inlineDraft && selected && inlineDraft.id === selected.id ? inlineDraft : null
  const changedFields = activeDraft && selected ? getChangedMemoryFields(selected, activeDraft) : []
  const validationErr = activeDraft ? validateMemoryDraft(activeDraft) : null
  const canEdit = Boolean(selected && selected.status !== 'forgotten' && selected.status !== 'unavailable')
  const hwCandidates = activeDraft
    ? extractDraftHotwordCandidates({ kind: activeDraft.kind, subject: activeDraft.subject, key: activeDraft.key, aliases: parseAliasesInput(activeDraft.aliasesText), text: activeDraft.text }, hotwords.effective, selected)
    : selected && (selected.origin === 'corrected' || selected.origin === 'manual') && canEdit
      ? extractDraftHotwordCandidates({ kind: selected.kind, subject: selected.subject ?? '', key: selected.key ?? '', aliases: selected.aliases ?? [], text: '' }, hotwords.effective)
      : null
  const handleMeetingChange = useCallback((next: string) => { onClearLocate(); setDirMeeting(next) }, [onClearLocate])
  const patchDraft = (patch: Partial<MemoryEditDraft>) => { if (activeDraft) { onClearInlineError(); onChangeInlineDraft({ ...activeDraft, ...patch }) } }

  return (
    <div className="space-y-4">
      <div className="flex items-center justify-between gap-2">
        <button type="button" onClick={onBackHome} className={`inline-flex items-center gap-1 h-8 px-2 rounded-[8px] text-[13px] font-medium text-[var(--accent-ink)] hover:underline cursor-pointer ${FOCUS_RING}`}><ArrowLeft className="w-3.5 h-3.5" />返回记忆首页</button>
        <span className="text-[12px] text-[var(--muted)] tabular">匹配 {filtered.length} / {entries.length} 条</span>
      </div>
      <div className="flex flex-wrap gap-2">
        <input type="search" value={dirQuery} onChange={(e) => { onClearLocate(); setDirQuery(e.target.value) }} placeholder="搜索术语、口径或关键词…" className="vera-field flex-1 min-w-[200px]" />
        <MemorySourceMeetingSelect sources={sources ?? EMPTY_SOURCES} value={dirMeeting} onChange={handleMeetingChange} />
      </div>
      <div className="grid grid-cols-1 md:grid-cols-[260px_minmax(0,1fr)] gap-3 min-h-[300px]">
        <div ref={virtual.scrollRef} className="rounded-xl border border-[var(--line)] bg-[var(--panel)]/45 p-2 max-h-[380px] overflow-y-auto vera-scroll">
          <div ref={listRef} className="flex flex-col">
            {virtual.paddingTop > 0 && <div aria-hidden="true" className="shrink-0" style={{ height: virtual.paddingTop }} />}
            {(virtual.isVirtualized ? filtered.slice(virtual.startIndex, virtual.endIndex) : filtered).map((ent, offset) => {
              const absIdx = virtual.isVirtualized ? virtual.startIndex + offset : offset
              return (
                <button key={ent.id} ref={virtual.getItemRef(ent.id)} type="button"
                  onClick={(e) => { if (inlineDraft && inlineDraft.id !== ent.id) onChangeInlineDraft(null); onSelectEntry(ent.id); if (!isVisible(absIdx, e.currentTarget)) onRequestLocate(ent.id) }}
                  className={`${absIdx < filtered.length - 1 ? 'mb-1 ' : ''}w-full text-left rounded-lg px-2.5 py-2 text-[12.5px] transition cursor-pointer ${FOCUS_RING} ${selected?.id === ent.id ? 'bg-[var(--accent-soft)] text-[var(--accent-ink)] font-medium' : 'hover:bg-[var(--hover)] text-[var(--body-ink)]'}`}>
                  <div className="truncate">{ent.subject} · {ent.key}</div>
                  <div className="text-[11px] text-[var(--muted)] truncate mt-0.5">{ent.text}</div>
                </button>
              )
            })}
            {virtual.paddingBottom > 0 && <div aria-hidden="true" className="shrink-0" style={{ height: virtual.paddingBottom }} />}
          </div>
        </div>
        <div className="rounded-xl border border-[var(--line)] bg-[var(--surface)] p-4">
          {selected ? activeDraft ? (
            <form onSubmit={(e) => { e.preventDefault(); void onSaveInlineEdit(selected, activeDraft) }} onKeyDown={(e) => { if (e.key === 'Escape') { e.preventDefault(); onChangeInlineDraft(null) } else if ((e.metaKey || e.ctrlKey) && e.key === 'Enter') { e.preventDefault(); void onSaveInlineEdit(selected, activeDraft) } }} className="space-y-3">
              <div className="flex flex-wrap items-center justify-between gap-2"><span className="text-[13px] font-semibold text-[var(--text)]">编辑记忆条目</span><span className="text-[11.5px] text-[var(--muted)]">保存后标记为人工修订，保留原有来源依据</span></div>
              <div className="grid grid-cols-1 sm:grid-cols-3 gap-2">
                <label className="space-y-1"><span className="text-[11.5px] text-[var(--muted)]">分类</span><select aria-label="记忆分类" value={activeDraft.kind} onChange={(e) => patchDraft({ kind: e.target.value as MemoryEntryKind })} className="vera-select w-full !h-9 text-[12.5px]"><option value="term">术语</option><option value="rule">业务口径</option><option value="verification">查证依据</option></select></label>
                <label className="space-y-1"><span className="text-[11.5px] text-[var(--muted)]">项目或对象</span><input aria-label="项目或对象" required minLength={2} maxLength={80} value={activeDraft.subject} onChange={(e) => patchDraft({ subject: e.target.value })} className="vera-field w-full !h-9 text-[12.5px]" /></label>
                <label className="space-y-1"><span className="text-[11.5px] text-[var(--muted)]">记忆名称</span><input aria-label="记忆名称" required minLength={2} maxLength={80} value={activeDraft.key} onChange={(e) => patchDraft({ key: e.target.value })} className="vera-field w-full !h-9 text-[12.5px]" /></label>
              </div>
              <label className="block space-y-1"><div className="flex justify-between text-[11.5px] text-[var(--muted)]"><span>记忆内容</span><span className="mono-num">{activeDraft.text.trim().length} / 400</span></div><textarea aria-label="记忆内容" required minLength={4} maxLength={400} rows={4} autoFocus value={activeDraft.text} onChange={(e) => patchDraft({ text: e.target.value })} className="mac-textarea w-full text-[13px]" /></label>
              <div className="grid grid-cols-1 sm:grid-cols-3 gap-2">
                <label className="space-y-1"><span className="text-[11.5px] text-[var(--muted)]">适用范围（可选）</span><input aria-label="适用范围" maxLength={120} value={activeDraft.scope} onChange={(e) => patchDraft({ scope: e.target.value })} className="vera-field w-full !h-9 text-[12.5px]" /></label>
                <label className="space-y-1"><span className="text-[11.5px] text-[var(--muted)]">别名（最多 6 个）</span><input aria-label="别名" maxLength={240} value={activeDraft.aliasesText} onChange={(e) => patchDraft({ aliasesText: e.target.value })} className="vera-field w-full !h-9 text-[12.5px]" /></label>
                <label className="space-y-1"><span className="text-[11.5px] text-[var(--muted)]">生效日期</span><input aria-label="生效日期" type="date" value={activeDraft.effective_on} onChange={(e) => patchDraft({ effective_on: e.target.value })} className="vera-field w-full !h-9 text-[12.5px]" /></label>
              </div>
              <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg bg-[var(--panel)]/65 px-3 py-2 text-[12px]">
                <span className={changedFields.length ? 'text-[var(--accent-ink)] font-medium' : 'text-[var(--muted)]'}>{changedFields.length ? `已修改 ${changedFields.length} 项：${changedFields.join('、')}` : '尚未修改内容'}</span>
                {changedFields.length > 0 && <button type="button" disabled={busy} onClick={() => { onChangeInlineDraft(createDraftFromEntry(selected)); onClearInlineError() }} className={`inline-flex items-center gap-1 h-8 px-2 rounded-[8px] text-[12px] text-[var(--muted)] hover:text-[var(--text)] cursor-pointer ${FOCUS_RING}`}><RotateCcw className="w-3 h-3" />还原改动</button>}
              </div>
              {hotwords.canPromote && <HotwordCandidateChips id="inline-edit-hotword-candidates" label="顺手沉淀到常驻热词：" savedSuffix="已在热词" candidates={hwCandidates} remainingSlots={hotwords.remaining} disabled={hotwords.promoting || busy} onPromote={hotwords.onPromote} />}
              {(inlineError || validationErr) && <p role="alert" className="text-[12px] text-[var(--danger)]">{inlineError || validationErr}</p>}
              <div className="flex flex-wrap items-center gap-2 pt-1">
                <button type="submit" disabled={busy || !changedFields.length || Boolean(validationErr)} className={BTN_PRIMARY}>{busy ? '保存中…' : '保存修改'}</button>
                <button type="button" disabled={busy} onClick={() => onChangeInlineDraft(null)} className={BTN_SECONDARY}>取消</button>
              </div>
            </form>
          ) : (
            <div className="space-y-3">
              <div>
                <div className="flex flex-wrap items-center gap-2 text-[11.5px] text-[var(--muted)]">
                  <span>{MEMORY_KIND_LABELS[selected.kind] || selected.kind}</span>
                  {selected.scope && <span>· {selected.scope}</span>}
                  {selected.origin === 'corrected' && <span className="rounded-full border border-[var(--line)] bg-[var(--panel)] px-2 py-0.5 text-[11px] text-[var(--accent-ink)]">已人工修订</span>}
                  {selected.origin === 'manual' && <span className="rounded-full border border-[var(--line)] bg-[var(--panel)] px-2 py-0.5 text-[11px] text-[var(--body-ink)]">手动录入</span>}
                </div>
                <h3 className="text-[15px] font-semibold text-[var(--text)] mt-0.5 tracking-normal">{selected.subject} · {selected.key}</h3>
              </div>
              <p className="text-[13.5px] text-[var(--body-ink)] leading-relaxed whitespace-pre-wrap">{selected.artifact_notice || selected.text}</p>
              {((selected.aliases?.length ?? 0) > 0 || selected.effective_on) && <div className="flex flex-wrap gap-3 text-[11.5px] text-[var(--muted)]">{(selected.aliases?.length ?? 0) > 0 && <span>别名：{(selected.aliases ?? []).join('、')}</span>}{selected.effective_on && <span className="mono-num">生效日期：{selected.effective_on}</span>}</div>}
              {hotwords.canPromote && <HotwordCandidateChips id="detail-curated-hotword-candidates" label="可加入常驻热词：" savedSuffix="已在常驻热词" candidates={hwCandidates} remainingSlots={hotwords.remaining} disabled={hotwords.promoting || busy} onPromote={hotwords.onPromote} />}
              {selectedSources.length > 0 && (
                <div className="space-y-1.5 text-[12px] pt-2 border-t border-[var(--line)]">
                  {selectedSources.map((src, idx) => (
                    <div key={`${src.meeting_id}-${src.segment_id || src.summary_anchor || idx}`} className="flex flex-wrap items-center gap-3">
                      <span className="text-[var(--muted)]">来源：{src.title}</span>
                      {src.segment_id && <button type="button" onClick={() => onOpenTranscriptSource(src.meeting_id, src.segment_id!)} className={`text-[var(--accent-ink)] hover:underline cursor-pointer ${FOCUS_RING}`}>查看原话</button>}
                      {src.summary_anchor && <button type="button" onClick={() => onOpenSummaryRevision(src.meeting_id, src.summary_anchor)} className={`text-[var(--accent-ink)] hover:underline cursor-pointer ${FOCUS_RING}`}>查看纪要修订</button>}
                    </div>
                  ))}
                </div>
              )}
              <div className="flex flex-wrap gap-2 pt-2">
                {canEdit && <button type="button" disabled={busy} onClick={() => onStartInlineEdit(selected)} className={BTN_SECONDARY}><Pencil className="w-3 h-3" />编辑</button>}
                <button type="button" disabled={busy} onClick={() => void onEntryAction(selected, 'only_meeting')} className={BTN_SECONDARY}>仅来源会议适用</button>
                <button type="button" disabled={busy} onClick={() => void onEntryAction(selected, 'forget')} className={BTN_DANGER}>忘掉这条记忆</button>
              </div>
            </div>
          ) : <p className="text-[13px] text-[var(--muted)]">选择左侧条目查看详情。</p>}
        </div>
      </div>
    </div>
  )
}
