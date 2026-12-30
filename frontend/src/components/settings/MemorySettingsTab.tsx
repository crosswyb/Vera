import React, { memo, useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { EyeOff, Pause, Pencil, Play, Search, Square, Trash2 } from 'lucide-react'
import { SettingsSwitch } from './SettingsSwitch'
import { LazyDetails } from '../common/LazyDetails'
import type { BusinessMemoryEntry, BusinessMemorySnapshot } from '../../lib/types'
import type {
  BusinessMemoryCapabilities, BusinessMemoryIssueRecord, BusinessMemoryIssuesResponse,
  MemoryCleanupRecord, MemoryCorrectionResponse, MemoryRecoveryItem,
} from '../../lib/memoryV31Types'
import { formatTime } from '../../lib/format'
import { MAX_CUSTOM_HOTWORDS } from './AudioSettingsTab'
import { BusinessMemoryConfirmDialog, type MemoryConfirmMode } from '../dialogs/BusinessMemoryConfirmDialog'
import {
  BADGE_TONE, BTN_DANGER, BTN_GHOST, BTN_PRIMARY, BTN_SECONDARY, FOCUS_RING,
  createDraftFromEntry, createSettingsDrafts, deriveLearningState, formatRecipientLine,
  getChangedMemoryFields, parseAliasesInput, validateMemoryDraft,
  type HistoryGrantItem, type ManualDraft, type MemoryApi, type MemoryEditDraft,
} from './memory/memoryHelpers'
import { IssueTimelineCard } from './memory/IssueTimelineCard'
import { MemoryDialogsModals, type MemoryModalState } from './memory/MemoryDialogsModals'
import { MemoryLegacyLibrary, type HotwordBridgeState } from './memory/MemoryLegacyLibrary'
import { LearningRecordsList, MemoryAdvancedSection } from './memory/MemoryAdvancedSection'

const EMPTY_HOTWORDS: string[] = []
const EMPTY_ENTRIES: BusinessMemoryEntry[] = []

export interface MemorySettingsTabProps {
  api: MemoryApi
  effectiveTheme?: 'light' | 'dark'
  displayShared?: boolean
  onExitDisplayShared?: () => void
  onStartNewMeeting?: () => void
  customHotwords?: string[]
  customHotwordCount?: number
  onPromoteCustomHotwords?: (terms: string[]) => Promise<{ addedCount: number; totalCount: number }>
  onOpenCustomHotwords?: () => void
  onOpenTranscriptSource: (meetingId: string, segmentId: string) => void
  onOpenSummaryRevision: (meetingId: string, anchor?: string) => void
}

function mergeCleanups(lists: Array<MemoryCleanupRecord[] | undefined>): MemoryCleanupRecord[] {
  const map = new Map<string, MemoryCleanupRecord>()
  for (const list of lists) for (const item of list ?? []) {
    const id = String(item.id || item.cleanup_id || item.target_id || '')
    if (!id) continue
    const prev = map.get(id)
    if (!prev || (item.updated_at ?? 0) >= (prev.updated_at ?? 0)) map.set(id, item)
  }
  return Array.from(map.values())
}

const serializeDraftBody = (d: ManualDraft) => ({
  kind: d.kind, subject: d.subject.trim(), key: d.key.trim(), scope: d.scope.trim(),
  aliases: parseAliasesInput(d.aliasesText), effective_on: d.effective_on.trim() || null, text: d.text.trim(),
})

export const MemorySettingsTab = memo(function MemorySettingsTab({
  api, effectiveTheme = 'light', displayShared = false, onExitDisplayShared, onStartNewMeeting,
  customHotwords, customHotwordCount = 0, onPromoteCustomHotwords, onOpenCustomHotwords,
  onOpenTranscriptSource, onOpenSummaryRevision,
}: MemorySettingsTabProps) {
  const [snap, setSnap] = useState<BusinessMemorySnapshot | null>(null)
  const [issuesData, setIssuesData] = useState<BusinessMemoryIssuesResponse | null>(null)
  const [cleanups, setCleanups] = useState<MemoryCleanupRecord[]>([])
  const [historyGrants, setHistoryGrants] = useState<HistoryGrantItem[]>([])
  const [historyRecipient, setHistoryRecipient] = useState<{ id?: string; defaultAllowed?: boolean }>({})
  const [view, setView] = useState<'home' | 'library'>('home')
  const [searchQuery, setSearchQuery] = useState('')
  const [selectedEntryId, setSelectedEntryId] = useState<string | null>(null)
  const [locateKey, setLocateKey] = useState<string | null>(null)
  const [inlineDraft, setInlineDraft] = useState<MemoryEditDraft | null>(null)
  const [inlineError, setInlineError] = useState('')
  const [retryMeeting, setRetryMeeting] = useState<string | null>(null)
  const [confirmMode, setConfirmMode] = useState<MemoryConfirmMode | null>(null)
  const [modal, setModal] = useState<MemoryModalState | null>(null)
  const [optinUi, setOptinUi] = useState<'auto' | 'dismissed' | 'reopened'>('auto')
  const [busy, setBusy] = useState(false), [promotingHotword, setPromotingHotword] = useState(false), [statusMsg, setStatusMsg] = useState('')
  const locateSeqRef = useRef(0), loadSeqRef = useRef(0), issuesSeqRef = useRef(0)
  const searchAbortRef = useRef<AbortController | null>(null), lastIssuesQueryRef = useRef<string | null>(null)
  const mountedRef = useRef(true), displaySharedRef = useRef(Boolean(displayShared)), searchQueryRef = useRef(searchQuery)
  const modalTriggerRef = useRef<HTMLElement | null>(null), apiRef = useRef(api)
  apiRef.current = api; displaySharedRef.current = Boolean(displayShared); searchQueryRef.current = searchQuery
  useEffect(() => { mountedRef.current = true; return () => { mountedRef.current = false; searchAbortRef.current?.abort() } }, [])
  const openModal = useCallback((next: MemoryModalState, trigger: HTMLElement | null = null) => { modalTriggerRef.current = trigger; setModal(next) }, [])
  const closeModal = useCallback(() => { setModal(null); const el = modalTriggerRef.current; modalTriggerRef.current = null; if (el?.isConnected) queueMicrotask(() => el.focus()) }, [])
  const withBusy = useCallback(async <T,>(fn: () => Promise<T>): Promise<T> => { setBusy(true); try { return await fn() } finally { setBusy(false) } }, [])
  const runMut = useCallback(async (fn: () => Promise<void>, err: string) => { setStatusMsg(''); try { await withBusy(fn) } catch (e) { setStatusMsg(e instanceof Error ? e.message : err) } }, [withBusy])
  const postCorr = useCallback((body: Record<string, unknown>) => apiRef.current<MemoryCorrectionResponse>('/live/v2/business-memory/corrections', { method: 'POST', body }), [])

  const loadAll = useCallback(async (qOverride?: string) => {
    if (displaySharedRef.current) return
    searchAbortRef.current?.abort()
    const seq = ++loadSeqRef.current, issSeq = ++issuesSeqRef.current
    const q = (qOverride ?? searchQueryRef.current).trim()
    lastIssuesQueryRef.current = q
    const [bmRes, histRes, issRes, clnRes] = await Promise.allSettled([
      apiRef.current<BusinessMemorySnapshot>('/live/v2/settings/business-memory'),
      apiRef.current<{ recipient?: { recipient_id?: string; id?: string }; meetings?: HistoryGrantItem[]; default_allowed?: boolean }>('/live/v2/settings/memory/history'),
      apiRef.current<BusinessMemoryIssuesResponse>(q ? `/live/v2/settings/business-memory/issues?q=${encodeURIComponent(q)}` : '/live/v2/settings/business-memory/issues'),
      apiRef.current<{ cleanups?: MemoryCleanupRecord[] }>('/live/v2/business-memory/cleanups'),
    ])
    if (!mountedRef.current || displaySharedRef.current || seq !== loadSeqRef.current) return
    if (bmRes.status === 'fulfilled' && bmRes.value && typeof bmRes.value === 'object') setSnap(bmRes.value)
    else if (bmRes.status === 'rejected') setStatusMsg(bmRes.reason instanceof Error ? bmRes.reason.message : '读取记忆失败')
    if (histRes.status === 'fulfilled' && histRes.value) {
      setHistoryGrants(histRes.value.meetings ?? [])
      setHistoryRecipient({ id: histRes.value.recipient?.recipient_id || histRes.value.recipient?.id, defaultAllowed: histRes.value.default_allowed === true })
    }
    const issFresh = issSeq === issuesSeqRef.current && issRes.status === 'fulfilled' && Array.isArray(issRes.value?.groups)
    const issCleanups = issFresh ? issRes.value.cleanups : undefined
    if (issFresh) setIssuesData(issRes.value)
    const apiCleanups = clnRes.status === 'fulfilled' && Array.isArray(clnRes.value?.cleanups) ? clnRes.value.cleanups : undefined
    if (issCleanups || apiCleanups) setCleanups(mergeCleanups([issCleanups, apiCleanups]))
  }, [])
  const loadAllRef = useRef(loadAll); loadAllRef.current = loadAll

  useEffect(() => {
    if (displayShared) {
      searchAbortRef.current?.abort()
      loadSeqRef.current += 1; issuesSeqRef.current += 1; lastIssuesQueryRef.current = null
      return
    }
    void loadAllRef.current()
  }, [displayShared])
  useEffect(() => {
    if (displayShared) return
    const q = searchQuery.trim()
    if (lastIssuesQueryRef.current === q) return
    lastIssuesQueryRef.current = q
    searchAbortRef.current?.abort()
    const ctrl = new AbortController(); searchAbortRef.current = ctrl
    const seq = ++issuesSeqRef.current
    void apiRef.current<BusinessMemoryIssuesResponse>(q ? `/live/v2/settings/business-memory/issues?q=${encodeURIComponent(q)}` : '/live/v2/settings/business-memory/issues', { signal: ctrl.signal })
      .then((res) => { if (mountedRef.current && !displaySharedRef.current && seq === issuesSeqRef.current && !ctrl.signal.aborted && Array.isArray(res?.groups)) { setIssuesData(res); if (Array.isArray(res.cleanups)) setCleanups((p) => mergeCleanups([p, res.cleanups])) } })
      .catch((e) => { if (mountedRef.current && !displaySharedRef.current && seq === issuesSeqRef.current && !ctrl.signal.aborted) setStatusMsg(e instanceof Error ? e.message : '检索业务记忆失败') })
    return () => ctrl.abort()
  }, [searchQuery, displayShared])

  const learning = useMemo(() => deriveLearningState(snap), [snap])
  const isLearningPolling = Boolean(!displayShared && learning.progress?.active && !learning.progress.paused)
  useEffect(() => {
    if (!isLearningPolling) return
    const t = window.setInterval(() => { void loadAllRef.current() }, 3000)
    return () => window.clearInterval(t)
  }, [isLearningPolling])

  const activeCleanups = useMemo(() => cleanups.filter((c) => c.status === 'cleaning'), [cleanups])
  const hasActiveCleaning = Boolean(!displayShared && activeCleanups.length > 0)
  useEffect(() => {
    if (!hasActiveCleaning) return
    let cancelled = false, pollSeq = 0
    let activeCtrl: AbortController | null = null
    const t = window.setInterval(() => {
      if (cancelled) return
      activeCtrl?.abort()
      const ctrl = new AbortController(); activeCtrl = ctrl
      const seq = ++pollSeq
      void apiRef.current<{ cleanups?: MemoryCleanupRecord[] }>('/live/v2/business-memory/cleanups?verify=1', { signal: ctrl.signal })
        .then((res) => { if (!cancelled && mountedRef.current && !displaySharedRef.current && !ctrl.signal.aborted && seq === pollSeq && Array.isArray(res?.cleanups)) setCleanups(res.cleanups) })
        .catch((e) => { if (!cancelled && mountedRef.current && !displaySharedRef.current && !ctrl.signal.aborted && seq === pollSeq) setStatusMsg(e instanceof Error ? e.message : '暂时无法核实清理进度，请稍后重试。') })
    }, 2500)
    return () => { cancelled = true; activeCtrl?.abort(); window.clearInterval(t) }
  }, [hasActiveCleaning])

  const recipientId = snap?.recipient_identity?.recipient_id || issuesData?.recipient_identity?.recipient_id || snap?.recipient?.recipient_id || snap?.recipient?.id || historyRecipient.id || ''
  const settingsDrafts = useMemo(createSettingsDrafts, [recipientId])
  const recipientMismatch = Boolean(snap?.enabled && snap?.recipient_match === false)
  const recipientInfo = formatRecipientLine(issuesData?.recipient_identity ?? snap?.recipient_identity, snap?.recipient)
  const consentMode = issuesData?.consent_mode ?? snap?.consent_mode ?? (snap?.cross_meeting_assist ? 'enabled' : 'legacy')
  const crossMeetingAssist = Boolean(issuesData?.cross_meeting_assist ?? snap?.cross_meeting_assist ?? consentMode === 'enabled')
  const optinDismissed = optinUi !== 'reopened' && Boolean(optinUi === 'dismissed' || snap?.optin_dismissed_keep_old || issuesData?.optin_dismissed_keep_old)
  const capabilities: BusinessMemoryCapabilities = issuesData?.capabilities ?? snap?.capabilities ?? {}
  const entries = snap?.entries ?? EMPTY_ENTRIES, groups = issuesData?.groups ?? [], recoveryItems = issuesData?.recovery_items ?? []
  const meetingsList = useMemo(() => snap?.meetings ?? snap?.sources ?? [], [snap?.meetings, snap?.sources])
  const excludedMeetingCount = useMemo(() => meetingsList.filter((m) => m.excluded).length, [meetingsList])
  const meetingTitleMap = useMemo(() => {
    const map = new Map<string, string>()
    for (const s of snap?.sources ?? []) if (s.meeting_id && s.title) map.set(s.meeting_id, s.title)
    for (const m of snap?.meetings ?? []) if (m.meeting_id && m.title && !map.has(m.meeting_id)) map.set(m.meeting_id, m.title)
    return map
  }, [snap?.sources, snap?.meetings])
  const requestLocate = useCallback((id: string) => { locateSeqRef.current += 1; setLocateKey(`${locateSeqRef.current}:${id}`) }, [])

  const putSettings = useCallback((body: Record<string, unknown>, okMsg: string, errMsg: string, after?: () => void) =>
    runMut(async () => { setSnap(await apiRef.current<BusinessMemorySnapshot>('/live/v2/settings/business-memory', { method: 'PUT', body: { recipient_id: recipientId, ...body } })); after?.(); setStatusMsg(okMsg); await loadAllRef.current() }, errMsg),
  [recipientId, runMut])
  const controlLearning = (action: 'pause' | 'resume' | 'stop') =>
    runMut(async () => { setSnap(await apiRef.current<BusinessMemorySnapshot>('/live/v2/settings/business-memory/learning', { method: 'POST', body: { recipient_id: recipientId, action } })) }, '控制学习任务失败')
  const handleEnableCrossMeeting = () => recipientId
    ? void putSettings({ enabled: true, artifact_contract: 1, cross_meeting_assist: true, keep_legacy_scope: false }, '已启用跨会辅助。', '启用跨会辅助失败', () => setOptinUi('auto'))
    : setStatusMsg('请先在「模型与搜索」中配置并启用文字模型。')
  const handleKeepLegacyScope = () => recipientId
    ? void putSettings({ enabled: Boolean(snap?.enabled), keep_legacy_scope: true, ...(snap?.enabled ? { cross_meeting_assist: false } : {}) }, '已保持原有范围，不影响原有卡片与日常开会。', '保存选择失败', () => setOptinUi('dismissed'))
    : (setOptinUi('dismissed'), setStatusMsg('已沿用原有范围。'))

  const handlePromoteTerms = useCallback(async (terms: string[]) => {
    if (!onPromoteCustomHotwords || promotingHotword || !terms.length) return
    setPromotingHotword(true); setStatusMsg('')
    try {
      const res = await onPromoteCustomHotwords(terms)
      setStatusMsg(res.addedCount > 0 ? `已将${terms.length === 1 ? `「${terms[0]}」` : ` ${res.addedCount} 个专名`}加入本机常驻热词（${res.totalCount} / ${MAX_CUSTOM_HOTWORDS}）。` : '该专名已在常驻热词列表中。')
    } catch (e) { setStatusMsg(e instanceof Error ? e.message : '加入常驻热词失败') } finally { setPromotingHotword(false) }
  }, [onPromoteCustomHotwords, promotingHotword])

  const hotwords: HotwordBridgeState = useMemo(() => {
    const effective = customHotwords ?? EMPTY_HOTWORDS, count = customHotwords ? customHotwords.length : customHotwordCount
    return { effective, count, remaining: Math.max(0, MAX_CUSTOM_HOTWORDS - count), promoting: promotingHotword, canPromote: Boolean(onPromoteCustomHotwords), onPromote: handlePromoteTerms, onOpenSettings: onOpenCustomHotwords }
  }, [customHotwords, customHotwordCount, promotingHotword, onPromoteCustomHotwords, handlePromoteTerms, onOpenCustomHotwords])

  const handleSaveIssueEdit = async (issue: BusinessMemoryIssueRecord, p: { value: string; ownerNote: string; reason: string; targetId?: string; expectedVersion?: number }) => {
    if (busy) return false
    setStatusMsg('')
    try {
      await withBusy(async () => {
        await postCorr({ action: 'edit', target_id: p.targetId || issue.issue_id, issue_id: issue.issue_id, reason: p.reason, ...(p.expectedVersion != null ? { expected_version: p.expectedVersion } : {}), ...(p.value ? { value: p.value } : {}), ...(p.ownerNote ? { owner_note: p.ownerNote } : {}) })
        setStatusMsg('已保存修改（原始引文保持只读）。'); await loadAllRef.current()
      })
      return true
    } catch (e) { setStatusMsg(e instanceof Error ? e.message : '保存修改失败'); return false }
  }
  const handleConfirmForget = (issue: BusinessMemoryIssueRecord) => withBusy(async () => {
    const res = await postCorr({ action: 'forget', issue_id: issue.issue_id, target_id: issue.issue_id })
    setIssuesData((p) => p ? { ...p, groups: p.groups.map((g) => ({ ...g, issues: g.issues.filter((i) => i.issue_id !== issue.issue_id) })).filter((g) => g.issues.length > 0) } : p)
    if (res?.cleanup) setCleanups((p) => mergeCleanups([p, [res.cleanup!]]))
    closeModal(); setStatusMsg(res?.cleanup?.status === 'cleaned' ? '已停止使用并完成受控清理核验；原始会议资料完整保留。' : res?.cleanup?.status === 'cleaning' ? '' : '已停止使用，正在清理派生索引、缓存与旧问答。'); await loadAllRef.current()
  })
  const handleConfirmClearAll = () => withBusy(async () => {
    const clns: MemoryCleanupRecord[] = []
    for (const g of groups) for (const iss of g.issues) { const r = await postCorr({ action: 'forget', issue_id: iss.issue_id, target_id: iss.issue_id }); if (r?.cleanup) clns.push(r.cleanup) }
    for (const ent of entries) if (ent.status !== 'forgotten') await apiRef.current(`/live/v2/settings/business-memory/entries/${encodeURIComponent(ent.id)}/action`, { method: 'POST', body: { action: 'forget', expected_version: ent.version ?? 1 } })
    if (clns.length) setCleanups((p) => mergeCleanups([p, clns]))
    closeModal(); setStatusMsg('已停止使用全部业务记忆并启动受控清理；原始资料与常驻热词已保留。'); await loadAllRef.current()
  })
  const handleRecoverAction = useCallback((item: MemoryRecoveryItem, action: 'mark_completed' | 'confirm_resend' | 'resume_unsent' | 'cancel') => withBusy(async () => {
    await apiRef.current(`/live/v2/settings/business-memory/jobs/${encodeURIComponent(item.job_id)}/recover`, { method: 'POST', body: { action, ...(recipientId ? { recipient_id: recipientId } : {}), ...(action === 'confirm_resend' ? { confirm_resend: true } : {}) } })
    closeModal(); setStatusMsg(action === 'mark_completed' ? '已标记为已完成。' : action === 'cancel' ? '已跳过并取消该任务。' : '已按确认范围恢复处理。'); await loadAllRef.current()
  }), [recipientId, withBusy, closeModal])
  const handleSaveInlineEdit = async (entry: BusinessMemoryEntry, draft: MemoryEditDraft) => {
    if (busy) return
    const vErr = validateMemoryDraft(draft)
    if (vErr) { setInlineError(vErr); return }
    if (!getChangedMemoryFields(entry, draft).length) { setInlineDraft(null); setInlineError(''); return }
    setInlineError(''); setStatusMsg('')
    try { await withBusy(async () => { setSnap(await apiRef.current<BusinessMemorySnapshot>(`/live/v2/settings/business-memory/entries/${encodeURIComponent(draft.id)}`, { method: 'PATCH', body: { ...serializeDraftBody(draft), pinned: draft.pinned, expected_version: draft.version } })); setInlineDraft(null); setStatusMsg('记忆修改已保存，已标记为人工修订。') }) } catch (e) { setInlineError(e instanceof Error ? e.message : '保存修改失败') }
  }
  const handleSaveManualEntry = useCallback(async (draft: ManualDraft): Promise<boolean> => {
    if (busy) return false
    const vErr = validateMemoryDraft(draft)
    if (vErr) { setStatusMsg(vErr); return false }
    setStatusMsg('')
    try { await withBusy(async () => { setSnap(await apiRef.current<BusinessMemorySnapshot>('/live/v2/settings/business-memory/entries', { method: 'POST', body: { ...serializeDraftBody(draft), pinned: true } })); setStatusMsg('记忆条目已保存。') }); return true } catch (e) { setStatusMsg(e instanceof Error ? e.message : '保存记忆条目失败'); return false }
  }, [busy, withBusy])

  const advancedActions = useMemo(() => ({
    toggleCapability: (k: keyof BusinessMemoryCapabilities, next: boolean) => putSettings({ enabled: true, cross_meeting_assist: true, capabilities: { [k]: next } }, '已更新跨会辅助范围。', '更新子能力失败'),
    openBackfill: () => setConfirmMode({ kind: 'backfill' }),
    reload: () => loadAllRef.current(),
    toggleExclusion: (mid: string, excluded: boolean) => runMut(async () => { setSnap(await apiRef.current<BusinessMemorySnapshot>(`/live/v2/settings/business-memory/meetings/${encodeURIComponent(mid)}`, { method: 'PUT', body: { excluded } })); setStatusMsg(excluded ? '已排除本场学习。' : '已取消排除。未发送本场资料，需另行核对学习授权。') }, '更新排除状态失败'),
    historyGrant: (mid: string, allowed: boolean, excluded = false) => runMut(async () => { await apiRef.current(`/live/v2/settings/memory/history/${encodeURIComponent(mid)}`, { method: 'PUT', body: { allowed, excluded, recipient_id: historyRecipient.id || recipientId } }); await loadAllRef.current() }, '更新往期授权失败'),
    saveManual: handleSaveManualEntry,
    openRecover: (item: MemoryRecoveryItem, trig: HTMLElement | null) => openModal({ kind: 'recover_job', item }, trig),
    directRecover: (item: MemoryRecoveryItem, act: 'resume_unsent' | 'cancel') => runMut(() => handleRecoverAction(item, act), '恢复任务失败'),
    revokeCrossMeeting: () => putSettings({ enabled: Boolean(snap?.enabled), cross_meeting_assist: false }, '已撤回跨会辅助授权。', '撤回授权失败', () => setOptinUi('auto')),
    openClearAll: (trig: HTMLElement | null) => openModal({ kind: 'clear_all' }, trig),
  }), [historyRecipient.id, recipientId, snap?.enabled, putSettings, runMut, handleSaveManualEntry, openModal, handleRecoverAction])

  if (displayShared) {
    return (
      <section id="memory-view" data-glass-skip="" className="rounded-[14px] border border-[var(--line)] bg-[var(--raised)] p-8 text-center space-y-3">
        <div className="mx-auto w-10 h-10 rounded-full bg-[var(--panel)] border border-[var(--line)] flex items-center justify-center text-[var(--muted)]"><EyeOff className="w-5 h-5" /></div>
        <h2 className="text-[15.5px] font-semibold text-[var(--text)] tracking-normal">共享展示中，业务记忆已隐藏</h2>
        <p className="text-[13px] text-[var(--muted)] max-w-[440px] mx-auto leading-relaxed">已隐藏项目名称、事项时间线、原有卡片与接收方信息。切回私人视图后可管理业务记忆。</p>
        {onExitDisplayShared && <button type="button" onClick={onExitDisplayShared} className={BTN_PRIMARY}>切回私人视图</button>}
      </section>
    )
  }

  const startInlineEdit = (entry: BusinessMemoryEntry) => {
    if (entry.status === 'forgotten' || entry.status === 'unavailable') return
    setSelectedEntryId(entry.id); if (view !== 'library') requestLocate(entry.id)
    setView('library'); setInlineDraft(createDraftFromEntry(entry)); setInlineError(''); setStatusMsg('')
  }
  const handleEntryAction = (entry: BusinessMemoryEntry, action: 'forget' | 'only_meeting') => runMut(async () => {
    const srcMid = entry.source_meeting_id || entry.meeting_id || entry.sources?.[0]?.meeting_id
    setSnap(await apiRef.current<BusinessMemorySnapshot>(`/live/v2/settings/business-memory/entries/${encodeURIComponent(entry.id)}/action`, { method: 'POST', body: { action, expected_version: entry.version ?? 1, ...(action === 'only_meeting' && srcMid ? { meeting_id: srcMid } : {}) } }))
    if (inlineDraft?.id === entry.id) { setInlineDraft(null); setInlineError('') }
    setStatusMsg(action === 'forget' ? '已忘掉该条记忆。' : '已设为仅来源会议适用。')
  }, '操作失败')
  const handleToggleMaster = (next: boolean) => { if (!snap || busy) return; if (next) setConfirmMode({ kind: 'enable' }); else void putSettings({ enabled: false }, '已停用业务记忆。', '停用失败') }

  const legacyPreview = (
    <div className="space-y-2.5 pt-2">
      {entries.slice(0, 5).map((ent) => (
        <div key={ent.id} className="rounded-lg bg-[var(--surface)] border border-[var(--line)] px-3 py-2 flex items-start justify-between gap-3 text-[12.5px]">
          <div className="min-w-0"><span className="font-medium text-[var(--text)]">{ent.subject} · {ent.key}</span><p className="text-[var(--body-ink)] mt-0.5 line-clamp-2">{ent.text}</p></div>
          <div className="flex items-center gap-2 shrink-0">
            {ent.status !== 'forgotten' && ent.status !== 'unavailable' && <button type="button" onClick={() => startInlineEdit(ent)} className={`h-8 w-8 inline-flex items-center justify-center rounded-lg text-[var(--muted)] hover:text-[var(--accent-ink)] hover:bg-[var(--nav-hover)] cursor-pointer ${FOCUS_RING}`} title="编辑" aria-label={`编辑 ${ent.subject} · ${ent.key}`}><Pencil className="w-3.5 h-3.5" /></button>}
            <button type="button" onClick={() => void handleEntryAction(ent, 'forget')} className={`h-8 w-8 inline-flex items-center justify-center rounded-lg text-[var(--muted)] hover:text-[var(--danger)] hover:bg-[var(--danger-bg)] cursor-pointer ${FOCUS_RING}`} title="忘掉" aria-label={`忘掉 ${ent.subject} · ${ent.key}`}><Trash2 className="w-3.5 h-3.5" /></button>
          </div>
        </div>
      ))}
      <button type="button" onClick={() => { if (selectedEntryId) requestLocate(selectedEntryId); else setLocateKey(null); setView('library') }} className={`w-full h-9 rounded-xl border border-[var(--border)] bg-[var(--surface)] px-4 text-[13px] font-medium text-[var(--accent-ink)] hover:bg-[var(--hover)] transition cursor-pointer ${FOCUS_RING}`}>查看全部记忆（{entries.length} 条） →</button>
    </div>
  )

  const headerBadge = consentMode === 'revoked'
    ? { label: '已撤权停止', tone: BADGE_TONE.danger }
    : recipientMismatch
      ? { label: '待重新授权模型', tone: BADGE_TONE.warning }
      : crossMeetingAssist && snap?.enabled !== false
        ? { label: '已启用跨会辅助', tone: BADGE_TONE.success }
        : { label: '当前沿用原有范围', tone: BADGE_TONE.neutral }

  return (
    <section id="memory-view" data-glass-skip="" className="rounded-[14px] border border-[var(--line)] bg-[var(--raised)] shadow-[0_1px_2px_rgba(15,23,42,0.035)] dark:shadow-[inset_0_1px_0_rgba(255,255,255,0.04)] p-5 space-y-5">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <div className="flex flex-wrap items-center gap-2">
            <h2 className="text-[15.5px] font-semibold text-[var(--text)] tracking-normal">业务记忆</h2>
            <span className={`rounded-full px-2.5 py-0.5 text-[11.5px] font-medium ${headerBadge.tone}`}>{headerBadge.label}</span>
          </div>
          <p className="text-[12.5px] text-[var(--muted)] mt-0.5">{recipientInfo.name !== '当前已选文字服务' ? `当前学习接收模型：${recipientInfo.name}${recipientInfo.address ? ` · ${recipientInfo.address}` : ''}` : '用于检索、核对与纠错；综合理解历史结论请直接使用 Vera 对话。'}</p>
        </div>
        <div className="flex items-center gap-3"><span className="text-[12.5px] font-medium text-[var(--body-ink)]">{recipientMismatch ? '使用记忆（已暂停待授权）' : '使用记忆'}</span><SettingsSwitch checked={Boolean(snap?.enabled)} disabled={!snap || busy} ariaLabel="使用记忆" onChange={handleToggleMaster} /></div>
      </div>

      {view === 'home' && consentMode === 'legacy' && !optinDismissed && (
        <section aria-label="启用跨会辅助说明" className="rounded-[14px] border border-[var(--accent-ring)] bg-[var(--panel)] p-4 space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-2"><h3 className="text-[15px] font-semibold text-[var(--text)] tracking-normal">让 Vera 帮你接上以前的讨论</h3><span className={`rounded-full px-2.5 py-0.5 text-[11.5px] font-medium ${BADGE_TONE.accent}`}>一次性统一选择</span></div>
          <p className="text-[13px] text-[var(--body-ink)] leading-relaxed">在本机整理已允许的会议，显示上次进展和本次变化。需要文字模型协助时，会把本场必要片段、相关事项和条件发给你选定的文字服务。会中可用来核对差异，会后可用来整理变化、核对专名和回答问题。不会因此发送历史会议全文、录音或整本笔记。可随时切到仅本机。</p>
          <div className="rounded-[10px] border border-[var(--line)] bg-[var(--surface)] px-3 py-2 flex flex-wrap items-center justify-between gap-2 text-[12.5px]">
            <span className="text-[var(--body-ink)] break-all">当前文字服务接收方：<strong className="font-medium text-[var(--text)]">{recipientInfo.name}</strong>{recipientInfo.address ? ` · ${recipientInfo.address}` : ''}</span>
            <span className="text-[12px] text-[var(--muted)]">接收方与用途不变时不再重复询问</span>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <button type="button" disabled={busy} onClick={handleEnableCrossMeeting} className={BTN_PRIMARY}>启用跨会辅助</button>
            <button type="button" disabled={busy} onClick={handleKeepLegacyScope} className={BTN_SECONDARY}>沿用原有范围</button>
            <button type="button" onClick={(e) => openModal({ kind: 'recipient_example' }, e.currentTarget)} className={BTN_GHOST}>查看接收方与示例</button>
          </div>
        </section>
      )}

      {view === 'home' && consentMode === 'legacy' && optinDismissed && (
        <div className="rounded-xl border border-[var(--line)] bg-[var(--panel)] px-3.5 py-2.5 flex flex-wrap items-center justify-between gap-2 text-[12.5px]">
          <span className="text-[var(--body-ink)]">当前沿用原有范围（保留原有卡片与本机查看，未开启新增跨会目录与会中核对）。</span>
          <button type="button" onClick={() => setOptinUi('reopened')} className={BTN_SECONDARY}>查看并启用跨会辅助</button>
        </div>
      )}

      {activeCleanups.map((c) => {
        const cid = String(c.id || c.cleanup_id || c.target_id || '')
        return (
          <div key={cid} role="status" className="rounded-xl border border-[var(--warning-line)] bg-[var(--warning-bg)] px-3.5 py-2.5 flex flex-wrap items-center justify-between gap-2 text-[12.5px]">
            <span className="text-[var(--text)]">「{String((c as Record<string, unknown>).label || '已忘掉事项记录')}」已停止使用，正在清理派生索引、缓存与旧问答；未核实清理结果前不报完成。</span>
            <button type="button" disabled={busy} onClick={() => void runMut(async () => {
              const res = await apiRef.current<{ cleanups?: MemoryCleanupRecord[]; has_cleaning?: boolean }>('/live/v2/business-memory/cleanups/verify', { method: 'POST', body: cid ? { cleanup_id: cid } : {} })
              if (Array.isArray(res?.cleanups)) setCleanups(res.cleanups)
              setStatusMsg(res?.has_cleaning ? '仍在清理残留引用，请稍后再次核实。' : '已完成受控清理核验；原有会议录音与逐字稿完整保留。'); await loadAllRef.current()
            }, '核实清理状态失败')} className={BTN_SECONDARY}>核实清理结果</button>
          </div>
        )
      })}

      {consentMode === 'revoked' && activeCleanups.length === 0 && (
        <div role="status" className="rounded-xl border border-[var(--line)] bg-[var(--panel)] px-3.5 py-2.5 flex flex-wrap items-center justify-between gap-2 text-[12.5px]">
          <span className="text-[var(--body-ink)]">已完成受控清理核验；原有会议录音与逐字稿完整保留。</span>
          <button type="button" disabled={busy} onClick={handleEnableCrossMeeting} className={BTN_SECONDARY}>重新启用跨会辅助</button>
        </div>
      )}

      {snap?.artifact_ask_available === false && <p className="text-sm text-[var(--muted)]">当前版本已暂停向模型发送成品记忆，本地卡片未删除。</p>}
      {(recipientMismatch || (snap?.enabled && snap?.artifact_authorized === false)) && (
        <div role="alert" className="rounded-xl border border-amber-500/35 bg-amber-500/10 p-3.5 flex flex-wrap items-center justify-between gap-3 text-[12.5px]">
          <div className="space-y-0.5 min-w-0 flex-1">
            <div className="font-semibold text-[var(--text)]">{recipientMismatch ? '当前文字模型尚未授权使用业务记忆' : '允许当前模型在「问 Vera」中使用已整理记忆？'}</div>
            <p className="text-[var(--body-ink)] leading-relaxed">授权后，相关成品记忆可以直接用于答题；不会因此发送往期原话或补学往期会议{(snap?.reauth_candidate_ids?.length ?? 0) > 0 ? `（含 ${snap?.reauth_candidate_ids?.length} 场可单独核对的往期会议）` : ''}。</p>
          </div>
          <div className="flex items-center gap-2 shrink-0"><button type="button" disabled={busy} onClick={() => handleToggleMaster(false)} className={BTN_SECONDARY}>停用记忆</button><button type="button" disabled={busy} onClick={() => setConfirmMode({ kind: 'enable' })} className={BTN_PRIMARY}>授权当前模型</button></div>
        </div>
      )}

      {statusMsg && <p role="status" className="text-[12.5px] text-[var(--body-ink)]">{statusMsg}</p>}
      {snap?.enabled && snap.learning_paused && !(learning.progress?.active || learning.progress?.interrupted) && <button type="button" className={BTN_SECONDARY} disabled={busy} onClick={() => void controlLearning('resume')}>恢复学习队列</button>}
      {learning.progress && (learning.progress.active || learning.progress.interrupted) && (
        <div className="rounded-xl border border-[var(--line)] bg-[var(--panel)] p-4 space-y-2.5">
          <div className="flex flex-wrap items-center justify-between gap-2 text-[13px]">
            <span className="font-medium text-[var(--text)]">{learning.progress.message || `${learning.progress.phase || '正在学习'}${learning.progress.meeting_title ? ` · ${learning.progress.meeting_title}` : ''}`}</span>
            <div className="flex items-center gap-2">
              {learning.progress.paused ? ((!learning.activeSourceJob || learning.canResume)
                ? <button type="button" disabled={busy} onClick={() => void controlLearning('resume')} className={BTN_PRIMARY}><Play className="w-3 h-3" />恢复学习队列</button>
                : <button type="button" disabled={busy} onClick={() => setConfirmMode({ kind: 'enable', ...(learning.disabledPause ? {} : { futureRecipient: recipientId }) })} className={BTN_PRIMARY}>{learning.disabledPause ? '启用业务记忆' : '开启自动学习'}</button>
              ) : <button type="button" disabled={busy} onClick={() => void controlLearning('pause')} className={BTN_SECONDARY}><Pause className="w-3 h-3" />暂停</button>}
              <button type="button" disabled={busy} onClick={() => void controlLearning('stop')} className={BTN_DANGER}><Square className="w-3 h-3" />立即停止</button>
            </div>
          </div>
          {typeof learning.progress.total === 'number' && learning.progress.total > 0 && <div className="h-1.5 rounded-full bg-[var(--line)] overflow-hidden"><div className="h-full rounded-full bg-[var(--accent)] transition-[width]" style={{ width: `${Math.min(100, Math.round(((learning.progress.current ?? 0) / learning.progress.total) * 100))}%` }} /></div>}
        </div>
      )}

      {view === 'home' ? (
        <div className="space-y-4">
          <div className="relative">
            <Search className="w-4 h-4 text-[var(--muted)] pointer-events-none absolute left-3 top-1/2 -translate-y-1/2" aria-hidden="true" />
            <input id="settings-memory-search" type="search" aria-label="搜索项目、事项、历史版本或原话" value={searchQuery} onChange={(e) => setSearchQuery(e.target.value)} placeholder="搜索项目、事项、历史版本或原话…" className="vera-field !pl-9" />
          </div>

          {groups.length > 0 ? (
            <div className="space-y-4">
              {groups.map((grp) => (
                <div key={grp.initiative_id} className="space-y-2.5">
                  <div className="flex items-center justify-between text-[12.5px] font-semibold text-[var(--muted)] px-1"><span>{grp.initiative}</span><span className="tabular">{grp.issue_count || grp.issues.length} 项</span></div>
                  {grp.issues.map((iss) => (
                    <IssueTimelineCard key={iss.issue_id} issue={iss} searchQuery={searchQuery} busy={busy} canPromoteHotwords={hotwords.canPromote && hotwords.remaining > 0}
                      onOpenTranscriptSource={onOpenTranscriptSource} onSaveEdit={handleSaveIssueEdit}
                      onTogglePin={(item) => runMut(async () => { await apiRef.current('/live/v2/business-memory/corrections', { method: 'POST', body: { action: 'pin', issue_id: item.issue_id, target_id: item.issue_id, pinned: !item.pinned } }); setStatusMsg(item.pinned ? '已取消置顶。' : '已置顶（仅改显示顺序）。'); await loadAllRef.current() }, '更新置顶状态失败')}
                      onRequestRevoke={(item, trig) => openModal({ kind: 'revoke', issue: item }, trig)}
                      onRequestForget={(item, trig) => openModal({ kind: 'forget', issue: item }, trig)}
                      onRequestFixDate={(item, mid, trig) => openModal({ kind: 'fix_date', issue: item, meetingId: mid }, trig)}
                      onPromoteHotword={onPromoteCustomHotwords ? (term) => handlePromoteTerms([term]) : undefined} />
                  ))}
                </div>
              ))}
            </div>
          ) : searchQuery.trim() ? (
            <div className="rounded-xl border border-[var(--line)] bg-[var(--panel)]/60 p-6 text-center space-y-2">
              <div className="text-[14px] font-semibold text-[var(--text)]">{String((issuesData as Record<string, unknown> | null)?.empty_hint || ((issuesData as Record<string, unknown> | null)?.has_pending_background_jobs ? '暂未找到，有些记录还在后台整理' : '没有找到匹配的记录'))}</div>
              <p className="text-[12.5px] text-[var(--muted)]">{(issuesData as Record<string, unknown> | null)?.has_pending_background_jobs ? '近期结束的会议仍在后台核对原话，完成后会自动出现在此处。' : `没有找到包含「${searchQuery.trim()}」的项目、事项或原话。`}</p>
              <button type="button" onClick={() => setSearchQuery('')} className={BTN_SECONDARY}>清除搜索</button>
            </div>
          ) : entries.length === 0 ? (
            <div className="rounded-xl border border-[var(--line)] bg-[var(--panel)]/60 p-6 text-center space-y-2">
              <div className="text-[14px] font-semibold text-[var(--text)]">还没有跨会事项记录</div>
              <p className="text-[12.5px] text-[var(--muted)]">照常开会即可，无需先建项目或手动分类。Vera 会在获准的会议结束后自动整理决定与进度。</p>
              {onStartNewMeeting && <button type="button" onClick={onStartNewMeeting} className={BTN_PRIMARY}>开始新会议</button>}
            </div>
          ) : null}

          {entries.length > 0 && (groups.length > 0
            ? <LazyDetails className="rounded-xl border border-[var(--line)] bg-[var(--panel)]/45 p-4 text-[13px]" summaryClassName={`cursor-pointer font-medium text-[var(--text)] select-none ${FOCUS_RING}`} summary={`其他记录与原有卡片（${entries.length} 条）`}>{() => legacyPreview}</LazyDetails>
            : <div className="rounded-xl border border-[var(--line)] bg-[var(--panel)]/60 p-4 space-y-2"><div className="flex items-center justify-between gap-2"><h3 className="text-[14px] font-semibold text-[var(--text)] tracking-normal">其他记录与原有卡片</h3>{snap?.updated_at && <span className="text-[11.5px] text-[var(--muted)] mono-num">更新于 {formatTime(snap.updated_at)}</span>}</div>{legacyPreview}</div>)}

          {learning.rows.length > 0 && (
            <LazyDetails eager={learning.rows.length <= 20} className="rounded-xl border border-[var(--line)] bg-[var(--panel)]/45 p-3.5 text-[12.5px]" summaryClassName={`cursor-pointer font-medium text-[var(--text)] select-none ${FOCUS_RING}`} summary={`学习记录 (${learning.rows.length})`}>
              {() => <LearningRecordsList jobs={learning.rows} snap={snap} recipientId={recipientId} retryMeeting={retryMeeting} busy={busy} api={api} onSelectRetryMeeting={setRetryMeeting} />}
            </LazyDetails>
          )}

          <MemoryAdvancedSection snap={snap} entries={entries} recoveryItems={recoveryItems} capabilities={capabilities} crossMeetingAssist={crossMeetingAssist}
            meetingsList={meetingsList} excludedMeetingCount={excludedMeetingCount} historyGrants={historyGrants} settingsDrafts={settingsDrafts}
            busy={busy} hotwords={hotwords} actions={advancedActions} />
        </div>
      ) : (
        <MemoryLegacyLibrary entries={entries} sources={snap?.sources} meetingTitleMap={meetingTitleMap} selectedEntryId={selectedEntryId} locateKey={locateKey}
          inlineDraft={inlineDraft} inlineError={inlineError} busy={busy} hotwords={hotwords}
          onBackHome={() => { setInlineDraft(null); setInlineError(''); setView('home') }} onSelectEntry={setSelectedEntryId}
          onRequestLocate={requestLocate} onClearLocate={() => setLocateKey(null)} onStartInlineEdit={startInlineEdit}
          onChangeInlineDraft={(d) => { setInlineDraft(d); if (!d) setInlineError('') }} onClearInlineError={() => setInlineError('')}
          onSaveInlineEdit={handleSaveInlineEdit} onEntryAction={handleEntryAction}
          onOpenTranscriptSource={onOpenTranscriptSource} onOpenSummaryRevision={onOpenSummaryRevision} />
      )}

      <MemoryDialogsModals modal={modal} effectiveTheme={effectiveTheme} api={api} recipientId={recipientId}
        recipientIdentity={issuesData?.recipient_identity ?? snap?.recipient_identity} fallbackRecipient={snap?.recipient} busy={busy} onClose={closeModal}
        onConfirmRevoke={(iss) => withBusy(async () => { await postCorr({ action: 'revoke', issue_id: iss.issue_id, target_id: iss.issue_id }); closeModal(); setStatusMsg('已将当前方案标为作废，历史记录保留可查。'); await loadAllRef.current() })}
        onConfirmForget={handleConfirmForget} onConfirmClearAll={handleConfirmClearAll} onRecoverAction={handleRecoverAction}
        onConfirmFixDate={(mid, val) => withBusy(async () => { const t = val.trim(); await apiRef.current(`/live/v2/meetings/${encodeURIComponent(mid)}/original-date`, { method: 'POST', body: { occurred_at: t || null, time_source: t ? 'user_confirmed' : 'unknown', time_trusted: Boolean(t) } }); closeModal(); setStatusMsg(t ? `已按 ${t} 更新原始会议日期并重算。` : '已保持原始会议日期未核实。'); await loadAllRef.current() })} />

      <BusinessMemoryConfirmDialog key={recipientId} existingHistory={historyRecipient.id === recipientId && historyRecipient.defaultAllowed === true}
        open={confirmMode !== null} mode={confirmMode} snapshot={snap} api={api} effectiveTheme={effectiveTheme} onClose={() => setConfirmMode(null)}
        onUpdated={(nextSnap, msg) => { setSnap(nextSnap); setConfirmMode(null); setStatusMsg(msg || '业务记忆授权已更新。'); void loadAllRef.current() }} />
    </section>
  )
})
