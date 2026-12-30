import React, { memo, useCallback, useMemo, useSyncExternalStore } from 'react'
import { ChevronRight, Plus, RefreshCw } from 'lucide-react'
import { LazyDetails } from '../../common/LazyDetails'
import { SettingsSwitch } from '../SettingsSwitch'
import { MeetingLearning } from '../../meeting/MeetingLearning'
import { useVirtualWindow } from '../../../hooks/useVirtualWindow'
import { collectCuratedMemoryHotwordSuggestions, extractDraftHotwordCandidates } from '../../../lib/memoryHotwords'
import type { BusinessMemoryEntry, BusinessMemorySnapshot } from '../../../lib/types'
import type { BusinessMemoryCapabilities, MemoryRecoveryItem } from '../../../lib/memoryV31Types'
import {
  BADGE_TONE, BTN_DANGER, BTN_GHOST, BTN_PRIMARY, BTN_SECONDARY, EMPTY_MANUAL_DRAFT, FOCUS_RING,
  canResumePausedJob, formatLearningError, formatLearningJobStatus, normalizeRecoveryCategory, parseAliasesInput,
  type HistoryGrantItem, type LearningJobRow, type ManualDraft, type MemoryApi, type MemoryEntryKind, type SettingsDrafts,
} from './memoryHelpers'
import { HotwordCandidateChips, type HotwordBridgeState } from './MemoryLegacyLibrary'

export const LearningRecordsList = memo(function LearningRecordsList({
  jobs, snap, recipientId, retryMeeting, busy, api, onSelectRetryMeeting,
}: {
  jobs: LearningJobRow[]; snap: BusinessMemorySnapshot | null; recipientId: string
  retryMeeting: string | null; busy: boolean; api: MemoryApi; onSelectRetryMeeting: (mid: string) => void
}) {
  const getKey = useCallback((i: number) => jobs[i]?.id ?? String(i), [jobs])
  const virtual = useVirtualWindow({ count: jobs.length, estimateSize: 56, itemGap: 8, measureVariable: true, getItemKey: getKey, overscan: 6, threshold: 40, resetKey: recipientId, viewportHeightOverride: 320 })
  const visible = virtual.isVirtualized ? jobs.slice(virtual.startIndex, virtual.endIndex) : jobs
  return (
    <div ref={virtual.scrollRef} className={jobs.length > 40 ? 'mt-2.5 max-h-80 overflow-y-auto vera-scroll' : 'mt-2.5'}>
      <div className="flex flex-col">
        {virtual.paddingTop > 0 && <div aria-hidden="true" className="shrink-0" style={{ height: virtual.paddingTop }} />}
        {visible.map((job, offset) => {
          const absIdx = virtual.isVirtualized ? virtual.startIndex + offset : offset, st = job.status || job.state
          const label = st === 'paused' && !canResumePausedJob(job, snap) ? (!snap?.enabled ? '记忆已停用 · 已暂停' : '自动学习已关闭 · 已暂停') : st === 'needs_source_authorization' ? '等待本场授权' : formatLearningJobStatus(st)
          return (
            <div key={job.id} ref={virtual.getItemRef(job.id)} className={`${absIdx < jobs.length - 1 ? 'mb-2 ' : ''}rounded-xl border border-[var(--line)] bg-[var(--surface)] px-3 py-2 flex items-center justify-between gap-2`}>
              <div className="min-w-0">
                <div className="font-medium text-[var(--text)] truncate">{job.meeting_title || '单场学习任务'}</div>
                <div className="text-[11.5px] text-[var(--muted)]">{label}{job.error ? ` · ${formatLearningError(job.error)}` : ''}</div>
              </div>
              {(job.retryable || job.partial) && job.meeting_id && (retryMeeting === job.meeting_id
                ? <MeetingLearning key={`${recipientId}:${job.meeting_id}`} meetingId={job.meeting_id} api={api} />
                : <button type="button" disabled={busy} onClick={() => onSelectRetryMeeting(job.meeting_id!)} className={`h-8 px-2 rounded-[8px] text-[12px] text-[var(--accent-ink)] hover:underline shrink-0 cursor-pointer ${FOCUS_RING}`}>{st === 'needs_source_authorization' ? '核对本场学习授权' : '查看重试范围'}</button>)}
            </div>
          )
        })}
        {virtual.paddingBottom > 0 && <div aria-hidden="true" className="shrink-0" style={{ height: virtual.paddingBottom }} />}
      </div>
    </div>
  )
})

interface PolicyRow { meeting_id: string; title: string; excluded?: boolean; allowed?: boolean }

const VirtualizedMeetingPolicyList = memo(function VirtualizedMeetingPolicyList({
  draftStore, items, options, placeholder, busy, matchStatus, actionLabel, onAction,
}: {
  draftStore: { subscribe: (l: () => void) => () => void; read: () => { filter: string; status: string }; update: (p: { filter?: string; status?: string }) => void }
  items: PolicyRow[]; options: Array<{ value: string; label: string }>; placeholder: string; busy: boolean
  matchStatus: (r: PolicyRow, s: string) => boolean; actionLabel: (r: PolicyRow) => string; onAction: (r: PolicyRow) => Promise<void>
}) {
  const { filter, status } = useSyncExternalStore(draftStore.subscribe, draftStore.read)
  const q = filter.trim().toLowerCase()
  const filtered = useMemo(() => items.filter((r) => matchStatus(r, status) && (!q || r.title.toLowerCase().includes(q))), [items, matchStatus, status, q])
  const virtual = useVirtualWindow({ count: filtered.length, estimateSize: 30, itemGap: 4, overscan: 8, threshold: 40, resetKey: `${status}:${q}`, viewportHeightOverride: 192 })
  const visible = virtual.isVirtualized ? filtered.slice(virtual.startIndex, virtual.endIndex) : filtered
  return (
    <div className="mt-2.5 space-y-2">
      <div className="flex gap-2">
        <select value={status} onChange={(e) => draftStore.update({ status: e.target.value })} className="vera-select">{options.map((o) => <option key={o.value} value={o.value}>{o.label}</option>)}</select>
        <input type="search" value={filter} onChange={(e) => draftStore.update({ filter: e.target.value })} placeholder={placeholder} className="vera-field !py-1.5 flex-1 text-[12.5px]" />
      </div>
      <div ref={virtual.scrollRef} className="max-h-48 overflow-y-auto vera-scroll">
        <div className="flex flex-col">
          {virtual.paddingTop > 0 && <div aria-hidden="true" className="shrink-0" style={{ height: virtual.paddingTop }} />}
          {visible.map((row, i) => {
            const absIdx = virtual.isVirtualized ? virtual.startIndex + i : i
            return (
              <div key={row.meeting_id} className={`${absIdx < filtered.length - 1 ? 'mb-1 ' : ''}flex items-center justify-between gap-2 px-2.5 py-1.5 rounded-lg hover:bg-[var(--panel)] text-[12.5px]`}>
                <span className="truncate text-[var(--text)]">{row.title}</span>
                <button type="button" disabled={busy} onClick={() => void onAction(row)} className={`h-8 px-2 rounded-[8px] text-[12px] text-[var(--accent-ink)] hover:underline shrink-0 cursor-pointer ${FOCUS_RING}`}>{actionLabel(row)}</button>
              </div>
            )
          })}
          {virtual.paddingBottom > 0 && <div aria-hidden="true" className="shrink-0" style={{ height: virtual.paddingBottom }} />}
        </div>
      </div>
    </div>
  )
})

const EXCL_OPTS = [{ value: 'all', label: '全部会议' }, { value: 'included', label: '参与学习' }, { value: 'excluded', label: '已排除' }]
const HIST_OPTS = [{ value: 'all', label: '全部会议' }, { value: 'allowed', label: '已允许' }, { value: 'excluded', label: '已排除' }, { value: 'ask', label: '逐次确认' }]
const matchExcl = (r: PolicyRow, st: string) => (st !== 'included' || !r.excluded) && (st !== 'excluded' || Boolean(r.excluded))
const matchHist = (r: PolicyRow, st: string) => (st !== 'allowed' || Boolean(r.allowed)) && (st !== 'excluded' || Boolean(r.excluded)) && (st !== 'ask' || (!r.allowed && !r.excluded))

const ManualMemoryEntryForm = memo(function ManualMemoryEntryForm({
  draftStore, busy, hotwords, onSubmitEntry,
}: { draftStore: SettingsDrafts['manual']; busy: boolean; hotwords: HotwordBridgeState; onSubmitEntry: (d: ManualDraft) => Promise<boolean> }) {
  const draft = useSyncExternalStore(draftStore.subscribe, draftStore.read)
  const candidates = useMemo(() => draft.subject.trim().length >= 2 || draft.aliasesText.trim().length >= 2
    ? extractDraftHotwordCandidates({ kind: draft.kind, subject: draft.subject, key: draft.key, aliases: parseAliasesInput(draft.aliasesText), text: draft.text }, hotwords.effective)
    : null, [draft, hotwords.effective])
  return (
    <form onSubmit={async (e) => { e.preventDefault(); if (await onSubmitEntry(draft) && draftStore.read() === draft) draftStore.update({ ...EMPTY_MANUAL_DRAFT, kind: draft.kind }) }} className="mt-3 space-y-2.5">
      <div className="grid grid-cols-1 md:grid-cols-3 gap-2.5">
        <select value={draft.kind} onChange={(e) => draftStore.update({ kind: e.target.value as MemoryEntryKind })} className="vera-select"><option value="term">术语</option><option value="rule">业务口径</option><option value="verification">查证依据</option></select>
        <input required minLength={2} maxLength={80} value={draft.subject} onChange={(e) => draftStore.update({ subject: e.target.value })} placeholder="项目或对象" className="vera-field !py-1.5 text-[12.5px]" />
        <input required minLength={2} maxLength={80} value={draft.key} onChange={(e) => draftStore.update({ key: e.target.value })} placeholder="记忆名称" className="vera-field !py-1.5 text-[12.5px]" />
        <input maxLength={120} value={draft.scope} onChange={(e) => draftStore.update({ scope: e.target.value })} placeholder="适用范围（可选）" className="vera-field !py-1.5 text-[12.5px]" />
        <input maxLength={240} value={draft.aliasesText} onChange={(e) => draftStore.update({ aliasesText: e.target.value })} placeholder="别名，逗号分隔" className="vera-field !py-1.5 text-[12.5px]" />
        <input type="date" value={draft.effective_on} onChange={(e) => draftStore.update({ effective_on: e.target.value })} className="vera-field !py-1.5 text-[12.5px]" />
      </div>
      <textarea required minLength={4} maxLength={400} rows={2} value={draft.text} onChange={(e) => draftStore.update({ text: e.target.value })} placeholder="记忆内容（4-400 字）" className="mac-textarea text-[12.5px]" />
      {hotwords.canPromote && <HotwordCandidateChips label="顺手加入常驻热词：" savedSuffix="已在热词" candidates={candidates} remainingSlots={hotwords.remaining} disabled={hotwords.promoting || busy} onPromote={hotwords.onPromote} />}
      <button type="submit" disabled={busy} className={BTN_PRIMARY}>添加记忆</button>
    </form>
  )
})

const CAPABILITY_ROWS: Array<{ key: keyof BusinessMemoryCapabilities; label: string; hint: string }> = [
  { key: 'live_reminder', label: '会中差异提醒', hint: '关闭后立即暂停会中主动提醒，不影响已进行的停发回执。' },
  { key: 'post_meeting_delta', label: '会后变化与专名辅助', hint: '关闭后隐藏会后「与上次相比」，不影响本场纪要正文。' },
  { key: 'local_timeline', label: '本机上次进展与时间线', hint: '可单独关闭会前上次进展展示。' },
  { key: 'ask_evolution', label: 'Ask 演进与跨项目回顾', hint: '关闭后仅保留既有本机与已授权单场问答。' },
  { key: 'pause_new_learning', label: '暂停新会议学习', hint: '仅阻止后续新会议自动学习，保留已有可核实记录。' },
]

export function MemoryAdvancedSection({
  snap, entries, recoveryItems, capabilities, crossMeetingAssist, meetingsList, excludedMeetingCount,
  historyGrants, settingsDrafts, busy, hotwords, actions,
}: {
  snap: BusinessMemorySnapshot | null; entries: BusinessMemoryEntry[]; recoveryItems: MemoryRecoveryItem[]
  capabilities: BusinessMemoryCapabilities; crossMeetingAssist: boolean
  meetingsList: Array<{ meeting_id: string; title: string; excluded?: boolean }>; excludedMeetingCount: number
  historyGrants: HistoryGrantItem[]; settingsDrafts: SettingsDrafts; busy: boolean; hotwords: HotwordBridgeState
  actions: {
    toggleCapability: (k: keyof BusinessMemoryCapabilities, next: boolean) => Promise<void>
    openBackfill: () => void; reload: () => Promise<void>
    toggleExclusion: (mid: string, excluded: boolean) => Promise<void>
    historyGrant: (mid: string, allowed: boolean, excluded?: boolean) => Promise<void>
    saveManual: (d: ManualDraft) => Promise<boolean>
    openRecover: (item: MemoryRecoveryItem, trigger: HTMLElement | null) => void
    directRecover: (item: MemoryRecoveryItem, action: 'resume_unsent' | 'cancel') => Promise<void>
    revokeCrossMeeting: () => Promise<void>; openClearAll: (trigger: HTMLElement | null) => void
  }
}) {
  const unknownCount = recoveryItems.filter((i) => normalizeRecoveryCategory(i.category) === 'outcome_unknown').length
  const curatedHotwords = useMemo(() => collectCuratedMemoryHotwordSuggestions(entries, hotwords.effective, 8), [entries, hotwords.effective])
  const handleExcl = useCallback((r: PolicyRow) => actions.toggleExclusion(r.meeting_id, !r.excluded), [actions])
  const handleHist = useCallback((r: PolicyRow) => actions.historyGrant(r.meeting_id, !r.allowed, Boolean(r.allowed)), [actions])
  const subCard = 'rounded-xl border border-[var(--line)] bg-[var(--surface)] p-3'
  const subSummary = `cursor-pointer font-medium text-[var(--body-ink)] text-[12.5px] ${FOCUS_RING}`

  return (
    <LazyDetails className="rounded-xl border border-[var(--line)] bg-[var(--panel)]/45 p-4 space-y-3 text-[13px]" summaryClassName={`cursor-pointer font-medium text-[var(--text)] select-none ${FOCUS_RING}`}
      summary={<span className="inline-flex flex-wrap items-center gap-2"><span>管理学习范围、常驻热词和数据</span><span className="text-[11.5px] font-normal text-[var(--muted)]">记忆设置与授权管理</span>{unknownCount > 0 && <span className={`rounded-full px-2 py-0.5 text-[11px] font-medium ${BADGE_TONE.warning}`}>{unknownCount} 项结果待核对</span>}</span>}>
      {() => (
        <div className="pt-2 space-y-3">
          {recoveryItems.length > 0 && (
            <div className={`${subCard} space-y-2`}>
              <div className="text-[12.5px] font-semibold text-[var(--text)]">外部整理任务与故障恢复</div>
              {recoveryItems.map((item) => {
                const cat = normalizeRecoveryCategory(item.category)
                const tone: keyof typeof BADGE_TONE = cat === 'outcome_unknown' || cat === 'endpoint_changed' || cat === 'quota_exceeded' ? 'warning' : cat === 'completed' ? 'success' : cat === 'missing_source' ? 'danger' : 'accent'
                return (
                  <div key={item.job_id} className={`rounded-lg border border-[var(--line)] px-3 py-2 flex flex-wrap items-center justify-between gap-2 ${cat === 'outcome_unknown' ? 'bg-[var(--warning-bg)]' : 'bg-[var(--panel)]/45'}`}>
                    <div className="min-w-0 flex-1">
                      <div className="flex flex-wrap items-center gap-2"><span className="font-medium text-[var(--text)] truncate">{item.meeting_title || '单场整理任务'}</span><span className={`rounded-full px-2 py-0.5 text-[11px] font-medium ${BADGE_TONE[tone]}`}>{item.state_label}</span></div>
                      {item.error && <div className="text-[11.5px] text-[var(--muted)] mt-0.5">{formatLearningError(item.error)}</div>}
                    </div>
                    <div className="flex items-center gap-2 shrink-0">
                      {cat === 'outcome_unknown' && <button type="button" disabled={busy} onClick={(e) => actions.openRecover(item, e.currentTarget)} className={BTN_SECONDARY}>核对处理结果</button>}
                      {cat === 'endpoint_changed' && <button type="button" disabled={busy} onClick={(e) => actions.openRecover(item, e.currentTarget)} className={BTN_SECONDARY}>确认新接收方</button>}
                      {(cat === 'not_sent' || cat === 'quota_exceeded' || cat === 'offline') && (item.allowed_actions?.includes('resume_unsent') ? <button type="button" disabled={busy} onClick={() => void actions.directRecover(item, 'resume_unsent')} className={BTN_SECONDARY}>安全续做</button> : item.allowed_actions?.includes('confirm_resend') ? <button type="button" disabled={busy} onClick={(e) => actions.openRecover(item, e.currentTarget)} className={BTN_SECONDARY}>核对后重发</button> : null)}
                      {cat === 'missing_source' && <button type="button" disabled={busy} onClick={() => void actions.directRecover(item, 'cancel')} className={BTN_GHOST}>关闭此任务</button>}
                      {cat === 'completed' && <span className={`rounded-full px-2 py-0.5 text-[11.5px] font-medium ${BADGE_TONE.success}`}>已完成</span>}
                    </div>
                  </div>
                )
              })}
            </div>
          )}
          {crossMeetingAssist && (
            <div className={`${subCard} space-y-2`}>
              <div className="text-[12.5px] font-semibold text-[var(--text)]">子能力范围与单项收缩</div>
              <div className="divide-y divide-[var(--line)]">
                {CAPABILITY_ROWS.map((row) => (
                  <div key={row.key} className="py-2 first:pt-0 last:pb-0 flex items-center justify-between gap-3">
                    <div className="min-w-0"><div className="text-[12.5px] font-medium text-[var(--text)]">{row.label}</div><p className="text-[11.5px] text-[var(--muted)]">{row.hint}</p></div>
                    <SettingsSwitch checked={Boolean(capabilities[row.key])} disabled={busy} ariaLabel={row.label} onChange={(next) => void actions.toggleCapability(row.key, next)} />
                  </div>
                ))}
              </div>
            </div>
          )}
          <div className="flex flex-wrap gap-2">
            <button type="button" disabled={!snap?.enabled || busy} onClick={actions.openBackfill} className={BTN_SECONDARY}>选择往期会议加入学习</button>
            <button type="button" disabled={busy} onClick={() => void actions.reload()} className={BTN_GHOST}><RefreshCw className="w-3.5 h-3.5" />刷新</button>
          </div>
          <LazyDetails className={subCard} summaryClassName={subSummary} summary={`排除学习的会议 (${excludedMeetingCount})`}>{() => <VirtualizedMeetingPolicyList draftStore={settingsDrafts.exclusions as never} items={meetingsList} options={EXCL_OPTS} placeholder="筛选会议名称…" busy={busy} matchStatus={matchExcl} actionLabel={(r) => (r.excluded ? '取消排除' : '排除学习')} onAction={handleExcl} />}</LazyDetails>
          <LazyDetails className={subCard} summaryClassName={subSummary} summary={`往期问答授权范围 (${historyGrants.length})`}>{() => <VirtualizedMeetingPolicyList draftStore={settingsDrafts.history as never} items={historyGrants} options={HIST_OPTS} placeholder="筛选会议…" busy={busy} matchStatus={matchHist} actionLabel={(r) => (r.allowed ? '撤回授权' : '允许往期问答')} onAction={handleHist} />}</LazyDetails>
          <LazyDetails className={subCard} summaryClassName={subSummary} summary="手动添加记忆">{() => <ManualMemoryEntryForm draftStore={settingsDrafts.manual} busy={busy} hotwords={hotwords} onSubmitEntry={actions.saveManual} />}</LazyDetails>
          {hotwords.onOpenSettings && (
            <div id="memory-hotwords-bridge" className={`${subCard} space-y-2.5`}>
              <div className="flex flex-wrap items-center justify-between gap-3">
                <div className="min-w-0 flex-1">
                  <div className="flex items-center gap-2 flex-wrap"><span className="text-[12.5px] font-medium text-[var(--text)]">本机常驻专名热词</span><span className="inline-flex items-center rounded-full border border-[var(--line)] bg-[var(--panel)] px-2 py-0.5 text-[11.5px] font-medium text-[var(--muted)] mono-num">{hotwords.count > 0 ? `已配置 ${hotwords.count} 个` : '未配置'}</span></div>
                  <p className="text-[11.5px] text-[var(--muted)] mt-0.5">独立于业务记忆，仅存本机私有配置；忘掉或清空记忆不会删除手工常驻热词。</p>
                </div>
                <button id="open-custom-hotwords-from-memory" type="button" onClick={hotwords.onOpenSettings} className={BTN_SECONDARY}><span>去语音转写管理</span><ChevronRight className="w-3.5 h-3.5" /></button>
              </div>
              {hotwords.canPromote && hotwords.remaining > 0 && curatedHotwords.length > 0 && (
                <div id="memory-curated-hotword-suggestions" className="pt-2 border-t border-[var(--line)] flex flex-wrap items-center gap-2">
                  <span className="text-[11.5px] text-[var(--muted)]">已精调记忆可加入热词：</span>
                  {curatedHotwords.slice(0, hotwords.remaining).map((item) => <button key={item.term} type="button" disabled={hotwords.promoting || busy} onClick={() => void hotwords.onPromote([item.term])} className={`inline-flex items-center gap-1 h-8 rounded-full border border-[var(--border)] bg-[var(--panel)] px-2.5 text-[12px] font-medium text-[var(--accent-ink)] hover:bg-[var(--accent-soft)] cursor-pointer disabled:opacity-50 ${FOCUS_RING}`}><Plus className="w-3 h-3" /><span>{item.term}</span></button>)}
                  {curatedHotwords.length >= 2 && curatedHotwords.length <= hotwords.remaining && <button id="promote-all-curated-hotwords" type="button" disabled={hotwords.promoting || busy} onClick={() => void hotwords.onPromote(curatedHotwords.map((s) => s.term))} className={`h-8 px-2 text-[12px] font-medium text-[var(--accent-ink)] hover:underline cursor-pointer ${FOCUS_RING}`}>全部加入</button>}
                </div>
              )}
            </div>
          )}
          <div className={`${subCard} flex flex-wrap items-center justify-between gap-3`}>
            <div className="min-w-0"><div className="text-[12.5px] font-medium text-[var(--text)]">撤回授权或清空全部业务记忆</div><p className="text-[11.5px] text-[var(--muted)]">原始会议录音、逐字稿与手工常驻热词保持完整。</p></div>
            <div className="flex items-center gap-2 shrink-0">
              {crossMeetingAssist && <button type="button" disabled={busy} onClick={() => void actions.revokeCrossMeeting()} className={BTN_SECONDARY}>撤回跨会授权</button>}
              <button type="button" disabled={busy} onClick={(e) => actions.openClearAll(e.currentTarget)} className={BTN_DANGER}>清空记忆</button>
            </div>
          </div>
        </div>
      )}
    </LazyDetails>
  )
}
