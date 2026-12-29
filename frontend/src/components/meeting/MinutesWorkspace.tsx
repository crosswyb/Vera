import { memo, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore, type ReactNode } from 'react'
import { ChevronDown, ExternalLink, Search, Upload } from 'lucide-react'
import { MinutesBudget } from './MinutesBudget'
import { MinutesReading, type Reading } from './MinutesReading'
import { MinutesDraft, type Draft } from './MinutesDraft'
import { MinuteLocalAttachment } from './MinuteLocalAttachment'
import { VaultMeetingTools } from './VaultMeetingTools'
import { LazyDetails } from '../common/LazyDetails'
import { createDraft } from '../../lib/viewDraft'
import { useVirtualWindow } from '../../hooks/useVirtualWindow'
import { findScrollableAncestor } from '../../lib/scrollAncestor'
import { ApiError } from '../../lib/api'
import { meetingDurationText } from '../../lib/format'
import { postNative } from '../../lib/nativeBridge'
import type { Vault, VaultIndex } from '../../lib/vaultTypes'
import type { LocalApi } from './LocalMeetingMaterials'

const primarySections = {
  focus: '全场重点',
  actions: '全部工作',
  decisions: '决定',
  discussion: '讨论',
  questions: '未决',
  sources: '原话',
  materials: '资料',
} as const

const secondarySections = {
  overview: '概述',
  verification: '查证',
  positions: '各方观点',
  needs: '需求',
  definition: '定义',
  principle: '原则与限制',
  method: '方法与步骤',
} as const

const sections = { ...primarySections, ...secondarySections } as const
type Section = keyof typeof sections

const filters = {
  all: '全部',
  mine: '与我相关',
  initiated: '我发起',
  team: '团队',
  pending_review: '待确认',
  history: '历史',
}

const roleNames: Record<string, string> = {
  assigned: '被指派',
  accepted: '认领',
  lead: '牵头',
  assist: '协助',
  speaker: '发言人',
  assigner: '指派人',
  recipient: '接收方',
  team: '团队',
}

const labels: Record<string, string> = {
  ...roleNames,
  question: '问题',
  limitation: '适用限制',
  evidence: '核验依据',
  quantity: '数量',
  polarity: '肯定或否定',
  condition: '前提',
  scope: '范围',
  reason: '理由',
  rationale: '理由',
  exclusion: '排除',
  due: '期限',
  dueRaw: '原始期限',
  deliverable: '交付物',
  sequence: '执行顺序',
  subject: '主体',
  prior: '原要求',
  response: '回应',
  initiated: '发起人',
  correction: '纠正',
  order: '顺序',
  evidence_date: '证据日期',
  limits: '局限',
  discussion: '讨论',
  definition: '定义',
  principle: '原则',
  method: '方法',
  decision: '决定',
  action: '工作',
  need: '需求',
  position: '观点',
  verification: '查证',
  material: '资料',
  count: '独立出现次数',
  status: '状态',
  support: '支持',
  counter: '反证',
  revision: '修正',
  qualified: '限定',
  changes: '修正',
  repeat: '再次强调',
  reported: '转述',
  direct: '直接陈述',
  contradicts: '反证',
  qualification: '限定',
  quote: '原话',
  previous: '原条件',
  current: '现行要求',
  text: '事实表述',
}

const states: Record<string, string> = {
  ready: '已就绪',
  complete: '已完成',
  completed: '已完成',
  visible: '可查看',
  budget_paused: '预算已暂停',
  cost_paused: '预算已暂停',
  paused_budget: '预算已暂停',
  local_only: '仅有本机资料',
  stated: '已陈述',
  conditional: '附条件',
  superseded: '已被修订',
  disputed: '有分歧',
  outcome_unknown: '送达未确认',
  processing: '处理中',
  done: '已完成',
  pending: '待处理',
  idle: '待生成',
  none: '未生成',
  missing: '未生成',
  disabled: '未启用',
  queued: '已排队',
  running: '整理中',
  building: '整理中',
  failed: '整理未完成',
  partial: '部分完成',
  unknown: '结果待核',
  waiting_response: '送达未确认',
  decided: '已决定',
  assigned: '已指派',
  accepted: '已认领',
  cancelled: '已撤销',
  canceled: '已撤销',
  proposed: '提议待定',
  needs_review: '待核',
  open: '未决',
  active: '当前有效',
  confirmed: '已确认',
  historical: '历史状态',
  draft: '草稿',
  stale: '原文已变更',
}

export interface MinuteSource {
  segment_id: string
  revision?: number
  quote?: string
  start_ms?: number
  relation?: string
  confirmed_speaker?: string
  disputed?: boolean
}

export interface FieldRevisionRecord {
  event_id?: string
  field?: string
  original_value?: unknown
  revised_value?: unknown
  source?: string
  source_label?: string
  original_source_refs?: MinuteSource[]
}

export interface MinuteItem {
  topic?: string
  basis_stale?: boolean
  field_revisions?: Record<string, FieldRevisionRecord>
  requires_rebind?: boolean
  ancestor_options?: { id: string; text: string; scope?: string; deliverable?: string }[]
  local_material_only?: boolean
  document_locator?: { doc_id: string; chunk_id: string }
  display_text?: string
  id: string
  kind: string
  text: string
  status?: string
  mentions?: number
  mention_sources?: MinuteSource[]
  related?: string
  replaces?: string
  possible_predecessors?: string[]
  verified_sources?: { title?: string; url: string; retrieved_at: string }[]
  field_sources?: Record<string, MinuteSource[]>
  variants?: Record<string, { value: string; source_refs: MinuteSource[] }[]>
  variant_decisions?: Record<string, unknown>
  revisions?: { id: string; field: string }[]
  source_refs?: MinuteSource[]
  fields?: Record<string, unknown>
  roles?: Record<string, unknown>
}

const progressLabels = {
  overview: '正在整理正文',
  extract: '1/4 提取发言',
  review: '2/4 复读查漏',
  audit: '3/4 逐项核对',
  threads: '4/4 核对变更与撤回',
}

interface Page {
  mode?: 'draft' | 'verify'
  draft?: Draft
  draft_parts?: { index: number; markdown: string }[]
  title?: string
  reading?: Reading
  progress?: {
    generation: number
    phase?: keyof typeof progressLabels | null
    requests: number
    started_at?: number | null
    correcting?: boolean
  }
  stopped?: boolean
  basis_stale?: boolean
  basis_digest?: string
  editable?: boolean
  stale_summary?: {
    transcript_facts?: number
    verification_cards?: number
  } | null
  generation_issue?: {
    code?: 'minutes_incomplete_slice' | 'minutes_cost_paused' | 'minutes_call_limit_insufficient' | 'minutes_scan_limit'
    message?: string
    phase?: string
    first_span?: number
    last_span?: number
    segment_id?: string
    revision?: number
    start_ms?: number
    end_ms?: number
  }
  read_only?: boolean
  transcript_gaps?: boolean
  file_state?: string
  enabled: boolean
  complete?: boolean
  revision: number
  run?: string
  total: number
  items: MinuteItem[]
  next_cursor?: string | null
  state?: string
  coverage?: Record<string, unknown>
}

interface Note {
  id: string
  text: string
  revision: number
  offset_ms?: number | null
}

interface ExportArtifact {
  draft?: boolean
  reading_version?: number
  id?: string
  vault_id?: string
  kind: string
  path?: string
  previous_path?: string | null
  content?: string
  state: string
  rev?: number
  source_revision?: number
  revision?: number
  edited?: boolean
  message?: string
}

const HAND_EDIT_PREVIEW_MARKER = '\n> 上版有库内编辑，保留在原页，未自动合入。\n'

function isHandEditedPreviewItem(item: ExportArtifact): boolean {
  if (item.state !== 'preview') return false
  return (
    item.edited === true ||
    (typeof item.content === 'string' && item.content.includes(HAND_EDIT_PREVIEW_MARKER))
  )
}

interface SyncedArtifactState {
  needsReadingUpgrade?: boolean
  meetingId: string
  revision: number
  vaultId: string
  artifactId: string
  path: string
}

interface PendingConflictState {
  meetingId: string
  revision: number
  vaultId: string
  kinds: string[]
  receipt: string
  editedPaths: string[]
  targetPaths: string[]
}

interface SyncBannerState {
  tone: 'ok' | 'warn' | 'err'
  text: string
  vaultId?: string
  artifactId?: string
  path?: string
  needsSetup?: boolean
}

type VaultListCompat = Partial<VaultIndex> & { items?: Vault[] }

function errorMessage(e: unknown) {
  return e instanceof Error ? e.message : '此操作未完成，请刷新后重试。'
}

function time(ms: number) {
  const sec = Math.floor(ms / 1000)
  return [Math.floor(sec / 3600), Math.floor(sec / 60) % 60, sec % 60]
    .map((n) => String(n).padStart(2, '0'))
    .join(':')
}

function readable(value: unknown): string {
  if (typeof value === 'number' || typeof value === 'boolean') return String(value)
  if (typeof value === 'string') return states[value] ?? value
  if (Array.isArray(value)) return value.map(readable).filter(Boolean).join('、')
  return ''
}

const editableRoleFields = new Set([
  'assigned',
  'accepted',
  'lead',
  'assist',
  'team',
  'initiated',
  'recipient',
])

function getFactFieldValue(f: MinuteItem, targetField: string, targetSourceIndex = ''): string {
  if (targetField === 'text') return typeof f.text === 'string' ? f.text : ''
  if (targetField === 'status') return typeof f.status === 'string' ? f.status : ''
  if (targetField === 'speaker') {
    if (targetSourceIndex === '') return ''
    const ref = f.source_refs?.[Number(targetSourceIndex)]
    return typeof ref?.confirmed_speaker === 'string' ? ref.confirmed_speaker : ''
  }
  const raw = editableRoleFields.has(targetField) ? f.roles?.[targetField] : f.fields?.[targetField]
  if (typeof raw === 'string') return raw
  if (typeof raw === 'number' || typeof raw === 'boolean') return String(raw)
  if (Array.isArray(raw)) {
    return raw
      .map((v) => (typeof v === 'string' ? v.trim() : typeof v === 'number' ? String(v) : ''))
      .filter(Boolean)
      .join('、')
  }
  return ''
}

function BasisStaleBadge() {
  return (
    <span className="inline-flex items-center rounded-full px-2.5 py-0.5 text-[11.5px] font-medium bg-[var(--warning-bg)] text-[var(--warning)] border border-[var(--warning-line)] shrink-0">
      原话依据已变更 · 待重核
    </span>
  )
}

export const MinutesWorkspace = memo(function MinutesWorkspace({
  api,
  meetingId,
  onLocate,
  native,
  forceReadOnly = false,
  compactHeader = false,
  claimAuditSlot,
  claimAuditBadgeCount = 0,
  claimAuditActive = false,
  onClaimAuditActiveChange,
  onGenerationChanged,
  onReadingVisibleChange,
  onDraftVisibleChange,
  onDraftSaved,
  modelUnavailable = false,
  onTranscript,
  generation,
  onOpenObsidianSettings,
  consumeBootPrefetch,
}: {
  forceReadOnly?: boolean
  compactHeader?: boolean
  claimAuditSlot?: ReactNode
  claimAuditBadgeCount?: number
  claimAuditActive?: boolean
  onClaimAuditActiveChange?: (active: boolean) => void
  api: LocalApi
  meetingId: string
  onLocate: (id: string, revision?: number) => void
  native: boolean
  onGenerationChanged?: () => void
  onReadingVisibleChange?: (visible: boolean) => void
  onDraftVisibleChange?: (visible: boolean) => void
  onDraftSaved?: () => void
  modelUnavailable?: boolean
  onTranscript?: () => void
  generation?: number
  onOpenObsidianSettings?: () => void
  consumeBootPrefetch?: (path: string) => Promise<unknown> | null
}) {
  const base = '/live/v2/meetings/' + encodeURIComponent(meetingId)
  const [section, setSection] = useState<Section>('focus')
  const [showFacts, setShowFacts] = useState(false)
  const [showReview, setShowReview] = useState(false)
  const [deepCheckOpen, setDeepCheckOpen] = useState(Boolean(claimAuditActive))
  const [deepCheckTab, setDeepCheckTab] = useState<'audit' | 'facts' | 'tools'>(
    claimAuditActive ? 'audit' : 'facts',
  )
  const [filter, setFilter] = useState('all')
  const [role, setRole] = useState('')
  const [reload, setReload] = useState(0)
  const [ledgerReload, setLedgerReload] = useState(0)
  const [focusReturnSeq, setFocusReturnSeq] = useState(0)
  const [page, setPage] = useState<Page | null>(null)
  const [ledgerPage, setLedgerPage] = useState<Page | null>(null)
  const [ledgerLoading, setLedgerLoading] = useState(false)
  const [ledgerError, setLedgerError] = useState('')
  const prevSectionRef = useRef<Section>('focus')
  const ledgerForceFreshRef = useRef(false)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const [expanded, setExpanded] = useState(false)
  const [extra, setExtra] = useState<'brief' | 'notes' | 'vault' | null>(null)
  const [syncBusy, setSyncBusy] = useState(false)
  const [syncBanner, setSyncBanner] = useState<SyncBannerState | null>(null)
  const [connectedVault, setConnectedVault] = useState<Vault | null>(null)
  const [vaultHydrated, setVaultHydrated] = useState(false)
  const [syncedArtifact, setSyncedArtifact] = useState<SyncedArtifactState | null>(null)
  const [pendingConflict, setPendingConflict] = useState<PendingConflictState | null>(null)
  const [vaultRefreshSeq, setVaultRefreshSeq] = useState(0)
  const claimAuditSectionRef = useRef<HTMLDivElement | null>(null)
  const seq = useRef(0)
  const ledgerSeq = useRef(0)
  const hydrateSeqRef = useRef(0)
  const syncActionSeqRef = useRef(0)
  const latestPageRef = useRef<{
    meetingId: string
    revision: number | undefined
    hasExportableMinutes: boolean
  }>({
    meetingId,
    revision: page?.revision,
    hasExportableMinutes: Boolean(page?.complete === true || page?.run),
  })
  latestPageRef.current = {
    meetingId,
    revision: page?.revision,
    hasExportableMinutes: Boolean(page?.complete === true || page?.run),
  }
  const pollTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const preserveErrorNextReloadRef = useRef(false)
  const forceFreshNextRef = useRef(false)
  const active = useRef(false)
  const lastPath = useRef('')
  const dispatch = useRef(false)
  const [checking, setChecking] = useState(false)

  const clearPollTimer = () => {
    if (pollTimerRef.current !== null) {
      clearTimeout(pollTimerRef.current)
      pollTimerRef.current = null
    }
  }

  function matchesLatestPage(targetMid: string, targetRevision: number): boolean {
    const cur = latestPageRef.current
    return cur.meetingId === targetMid && cur.revision === targetRevision && cur.hasExportableMinutes
  }

  useEffect(() => {
    active.current = true
    return () => {
      active.current = false
      clearPollTimer()
      ++seq.current
      ++ledgerSeq.current
      ++hydrateSeqRef.current
      ++syncActionSeqRef.current
    }
  }, [])

  // Reset sync state immediately when meetingId changes
  useEffect(() => {
    ++ledgerSeq.current
    ++hydrateSeqRef.current
    ++syncActionSeqRef.current
    setShowFacts(false)
    setShowReview(false)
    setDeepCheckOpen(Boolean(claimAuditActive))
    setDeepCheckTab(claimAuditActive ? 'audit' : 'facts')
    prevSectionRef.current = 'focus'
    setSection('focus')
    setFocusReturnSeq(0)
    setLedgerPage(null)
    setLedgerLoading(false)
    setLedgerError('')
    preserveErrorNextReloadRef.current = false
    setSyncBusy(false)
    setSyncedArtifact(null)
    setPendingConflict(null)
    setSyncBanner(null)
    setVaultHydrated(false)
  }, [meetingId])

  useEffect(() => {
    if (claimAuditActive) {
      setDeepCheckOpen(true)
      setDeepCheckTab('audit')
      claimAuditSectionRef.current?.scrollIntoView?.({ block: 'nearest' })
    }
  }, [claimAuditActive])

  const focusPath = base + '/minutes?section=focus'
  const ledgerQuery = new URLSearchParams({ section })
  if (section === 'actions') {
    ledgerQuery.set('filter', filter)
    if (role) ledgerQuery.set('role', role)
  }
  const ledgerPath = base + '/minutes?' + ledgerQuery.toString()

  // Response-chained single 3,000 ms poll timer (Review #14) on stable focusPath
  useEffect(() => {
    clearPollTimer()
    const id = ++seq.current
    const ctrl = new AbortController()
    const pathChanged = lastPath.current !== focusPath
    const keepError = !pathChanged && preserveErrorNextReloadRef.current
    preserveErrorNextReloadRef.current = false
    if (!keepError) setError('')
    if (pathChanged) {
      setPage(null)
      setExpanded(false)
    }
    lastPath.current = focusPath
    setBusy(false)
    let settled = false
    const forceFresh = forceFreshNextRef.current
    forceFreshNextRef.current = false
    const prefetched = !forceFresh && consumeBootPrefetch ? consumeBootPrefetch(focusPath) : null
    const requestPromise = prefetched
      ? (prefetched as Promise<Page>).catch((err) => {
          const isAbort =
            (err instanceof DOMException || err instanceof Error) && err.name === 'AbortError'
          const isUnauthorized = err instanceof ApiError && err.status === 401
          if ((isAbort || isUnauthorized) && !ctrl.signal.aborted && id === seq.current && active.current) {
            return api<Page>(focusPath, { signal: ctrl.signal })
          }
          throw err
        })
      : api<Page>(focusPath, forceFresh ? { fresh: true, signal: ctrl.signal } : { signal: ctrl.signal })
    requestPromise
      .then((data) => {
        settled = true
        if (id !== seq.current || ctrl.signal.aborted || !active.current) return
        setPage(data)
        setChecking(false)
        const shouldChainPoll =
          !forceReadOnly &&
          !data.read_only &&
          data.enabled !== false &&
          ['queued', 'running', 'building', 'pending'].includes(data.state ?? '')
        if (shouldChainPoll) {
          pollTimerRef.current = setTimeout(() => {
            pollTimerRef.current = null
            if (active.current && id === seq.current && !ctrl.signal.aborted) {
              setReload((x) => x + 1)
            }
          }, 3000)
        }
      })
      .catch((e) => {
        settled = true
        if (!ctrl.signal.aborted && id === seq.current && active.current) {
          clearPollTimer()
          setPage(null)
          setError(errorMessage(e))
        }
      })
    return () => {
      clearPollTimer()
      if (!settled) ctrl.abort()
      ++seq.current
    }
  }, [api, focusPath, reload, focusReturnSeq, forceReadOnly, generation])

  // Clear preserved load-more mismatch banner on section change; returning non-focus -> focus performs conditional ETag revalidation
  useEffect(() => {
    const prev = prevSectionRef.current
    prevSectionRef.current = section
    if (prev !== section) {
      preserveErrorNextReloadRef.current = false
      setError('')
      if (section === 'focus') {
        setFocusReturnSeq((n) => n + 1)
      }
    }
  }, [section])

  // Independent non-focus fact ledger fetch so browsing sections inside「深度核对」never wipes top reading/draft
  useEffect(() => {
    if (section === 'focus') {
      ++ledgerSeq.current
      setLedgerPage(null)
      setLedgerLoading(false)
      setLedgerError('')
      return
    }
    const id = ++ledgerSeq.current
    const ctrl = new AbortController()
    const forceFresh = ledgerForceFreshRef.current
    ledgerForceFreshRef.current = false
    setLedgerPage(null)
    setLedgerLoading(true)
    setLedgerError('')
    let settled = false
    api<Page>(ledgerPath, forceFresh ? { fresh: true, signal: ctrl.signal } : { signal: ctrl.signal })
      .then((data) => {
        settled = true
        if (id !== ledgerSeq.current || ctrl.signal.aborted || !active.current) return
        setLedgerPage(data)
        setLedgerLoading(false)
        // Propagate observed server revision bump immediately so header badge & in-flight sync abort stay accurate
        setPage((prev) =>
          prev && data.revision !== prev.revision
            ? {
                ...prev,
                revision: data.revision,
                complete: data.complete ?? prev.complete,
                basis_stale: data.basis_stale ?? prev.basis_stale,
                state: data.state ?? prev.state,
              }
            : prev,
        )
      })
      .catch((e) => {
        settled = true
        if (!ctrl.signal.aborted && id === ledgerSeq.current && active.current) {
          setLedgerPage(null)
          setLedgerLoading(false)
          setLedgerError(errorMessage(e))
        }
      })
    return () => {
      if (!settled) ctrl.abort()
      ++ledgerSeq.current
    }
  }, [api, section, ledgerPath, reload, ledgerReload, generation])

  // Hydrate connected vault and exported artifact revision on mount & vera-vaults-changed
  // Export eligibility strictly requires an actual generated projection (complete or run), never bare editable=true
  const hasExportableMinutes = Boolean(page?.complete === true || page?.run)
  const canUseObsidian = Boolean(
    native &&
      !forceReadOnly &&
      page?.enabled === true &&
      hasExportableMinutes &&
      !page?.read_only,
  )
  useEffect(() => {
    if (!canUseObsidian) {
      ++hydrateSeqRef.current
      ++syncActionSeqRef.current
      setSyncBusy(false)
      setConnectedVault(null)
      setSyncedArtifact(null)
      setPendingConflict(null)
      setVaultHydrated(false)
      return
    }
    let live = true
    const currentMid = meetingId
    const hydrateId = ++hydrateSeqRef.current
    void (async () => {
      try {
        const [vaultRes, exportRes] = await Promise.all([
          api<VaultListCompat>('/live/v2/vaults', { fresh: true }),
          api<{ items?: ExportArtifact[] }>(base + '/exports', { fresh: true }).catch(() => ({
            items: [] as ExportArtifact[],
          })),
        ])
        if (!live || hydrateId !== hydrateSeqRef.current) return
        const list = vaultRes.vaults ?? vaultRes.items ?? []
        const activeVault = list.find((v) => v.enabled && !v.paused) ?? null
        setConnectedVault(activeVault)
        setVaultHydrated(true)
        if (!activeVault) {
          setSyncedArtifact(null)
          setPendingConflict(null)
          return
        }
        const candidates = (exportRes.items ?? []).filter(
          (item) =>
            item.kind === 'minutes' &&
            !item.draft &&
            Boolean(item.id) &&
            (!item.vault_id || item.vault_id === activeVault.id) &&
            ['written', 'unchanged', 'saved'].includes(item.state),
        )
        const latest = candidates.sort((a, b) => (b.rev ?? 0) - (a.rev ?? 0))[0]
        const exportedRev = latest?.source_revision ?? latest?.revision
        if (latest?.id && typeof exportedRev === 'number') {
          setSyncedArtifact({
            meetingId: currentMid,
            needsReadingUpgrade: latest.reading_version === 0,
            revision: exportedRev,
            vaultId: activeVault.id,
            artifactId: latest.id,
            path: latest.path ?? '',
          })
        } else {
          setSyncedArtifact((prev) =>
            prev && prev.meetingId === currentMid && prev.vaultId === activeVault.id ? prev : null,
          )
        }
      } catch {
        if (live && hydrateId === hydrateSeqRef.current) {
          setVaultHydrated(true)
        }
      }
    })()
    const onVaultsChanged = () => {
      setPendingConflict(null)
      setVaultRefreshSeq((n) => n + 1)
    }
    window.addEventListener('vera-vaults-changed', onVaultsChanged)
    return () => {
      live = false
      window.removeEventListener('vera-vaults-changed', onVaultsChanged)
    }
  }, [api, base, canUseObsidian, meetingId, vaultRefreshSeq])

  // Invalidate pending hand-edit preview receipt if meeting revision advances
  useEffect(() => {
    if (
      pendingConflict &&
      (pendingConflict.meetingId !== meetingId ||
        (page && pendingConflict.revision !== page.revision))
    ) {
      setPendingConflict(null)
    }
  }, [meetingId, page?.revision, pendingConflict])

  // A card may unmount while an edit is in flight. Reuse the same draft and
  // pending flag on return, but never across sections, meetings or revisions.
  const activeLedger = section === 'focus' ? page : ledgerPage
  const activeRevision = activeLedger?.revision ?? page?.revision
  const editorFor = useMemo(() => {
    const drafts = new Map<string, ReturnType<typeof createMinuteEditor>>()
    return (id: string) => {
      let editor = drafts.get(id)
      if (!editor) {
        editor = createMinuteEditor()
        drafts.set(id, editor)
      }
      return editor
    }
  }, [ledgerPath, page?.run, activeRevision, page?.read_only, forceReadOnly])
  const handleCardChange = useCallback(() => {
    forceFreshNextRef.current = true
    setReload((n) => n + 1)
  }, [])
  const items = page?.items ?? []
  const ledgerItems = activeLedger?.items ?? []
  const clipped = section === 'focus' && !expanded
  const displayItems = useMemo(
    () => (clipped ? ledgerItems.slice(0, 2) : ledgerItems),
    [clipped, ledgerItems],
  )
  const getFactItemKey = useCallback(
    (index: number) => displayItems[index]?.id ?? String(index),
    [displayItems],
  )
  const jsdomFallbackViewport =
    typeof document !== 'undefined' && (document.documentElement?.clientHeight ?? 0) === 0
      ? 600
      : undefined
  const factVirtual = useVirtualWindow({
    count: displayItems.length,
    estimateSize: 128,
    overscan: 6,
    threshold: 40,
    measureVariable: true,
    getItemKey: getFactItemKey,
    resetKey: `${meetingId}:${section}:${filter}:${role}:${clipped ? 1 : 0}`,
    viewportHeightOverride: jsdomFallbackViewport,
  })

  const readOnly = forceReadOnly || page?.read_only === true
  const pageState = page?.state ?? ''
  const submitting = ['running', 'building', 'queued', 'pending'].includes(pageState)
  // The page and the meeting header poll independently. Refresh the header
  // once when a run starts or settles, including a terminal poll response.
  const lastRun = useRef<{ meetingId: string; submitting: boolean } | null>(null)
  useEffect(() => {
    if (!pageState || readOnly) return
    const previous = lastRun.current
    lastRun.current = { meetingId, submitting }
    if (previous?.meetingId === meetingId && previous.submitting !== submitting) {
      onGenerationChanged?.()
    }
  }, [meetingId, pageState, readOnly, submitting, onGenerationChanged])

  const showDraft = !!page?.draft && !showReview && !showFacts
  useLayoutEffect(() => {
    if (!showDraft || !onDraftVisibleChange) return
    onDraftVisibleChange(true)
    return () => onDraftVisibleChange(false)
  }, [showDraft, onDraftVisibleChange])
  const showReading = Boolean(!showDraft && page?.enabled && page.reading && !showFacts)
  useLayoutEffect(() => {
    if ((!showReading && !showDraft) || !onReadingVisibleChange) return
    onReadingVisibleChange(true)
    return () => onReadingVisibleChange(false)
  }, [showReading, showDraft, onReadingVisibleChange])

  if (page?.enabled === false) return null
  if (!page && !error) {
    return (
      <p role="status" className="text-[12.5px] text-[var(--muted)] py-2">
        正在读取本机纪要…
      </p>
    )
  }

  async function run(work: () => Promise<unknown>, refresh = true) {
    if (busy) return
    const id = seq.current
    setBusy(true)
    setError('')
    try {
      await work()
      if (active.current && id === seq.current && refresh) {
        forceFreshNextRef.current = true
        setReload((x) => x + 1)
      }
    } catch (e) {
      if (active.current && id === seq.current) setError(errorMessage(e))
    } finally {
      if (active.current && id === seq.current) setBusy(false)
    }
  }

  function loadMore() {
    if (!activeLedger?.next_cursor) return
    const cursor = activeLedger.next_cursor
    const revision = activeLedger.revision
    const digest = activeLedger.basis_digest
    const targetSection = section
    const targetPath = ledgerPath
    const id = seq.current
    const lId = ledgerSeq.current
    void run(async () => {
      const next = await api<Page>(targetPath + '&cursor=' + encodeURIComponent(cursor), { fresh: true })
      if (!active.current || id !== seq.current || (targetSection !== 'focus' && lId !== ledgerSeq.current)) return
      const digestChanged =
        digest !== undefined && next.basis_digest !== undefined && next.basis_digest !== digest
      if (next.revision !== revision || digestChanged) {
        preserveErrorNextReloadRef.current = true
        setReload((x) => x + 1)
        throw new Error('纪要已变化，已重新加载最新内容，未拼接不同版本。')
      }
      if (next.next_cursor === cursor) {
        throw new Error('纪要已变化，请刷新后查看，未拼接不同版本。')
      }
      const merge = (prev: Page | null) =>
        prev &&
        prev.revision === next.revision &&
        (prev.basis_digest === undefined ||
          next.basis_digest === undefined ||
          prev.basis_digest === next.basis_digest)
          ? {
              ...next,
              reading: prev.reading,
              draft: prev.draft,
              items: [...(prev.items ?? []), ...(next.items ?? [])],
            }
          : prev
      if (targetSection === 'focus') setPage(merge)
      else setLedgerPage(merge)
    }, false)
  }

  const basisStale = Boolean(page?.basis_stale || pageState === 'stale')
  const progress = submitting && !readOnly ? page?.progress : undefined
  const stopped = page?.stopped || pageState === 'cancelled'
  const issue = page?.generation_issue?.code ? page.generation_issue : undefined
  const priorFailed = (page?.complete === true || items.length > 0) && ['failed', 'partial'].includes(pageState)
  const paused = issue?.code === 'minutes_cost_paused'
  const span =
    issue && Number.isSafeInteger(issue.first_span) && Number.isSafeInteger(issue.last_span)
      ? '未完成的核对单元：' + issue.first_span + '–' + issue.last_span + '。'
      : ''
  const hasUnknown =
    pageState === 'waiting_response' || pageState === 'unknown' || pageState === 'outcome_unknown'

  async function stopGeneration() {
    if (!progress || dispatch.current || busy) return
    dispatch.current = true
    clearPollTimer()
    const thisView = ++seq.current
    setBusy(true)
    setError('')
    try {
      const result = await api<{ state: string }>(base + '/minutes/runs/cancel', {
        method: 'POST', body: { generation: progress.generation },
      })
      if (!['cancelled', 'outcome_unknown'].includes(result?.state)) throw Error('未能确认停止结果。')
      if (active.current && thisView === seq.current) {
        setPage((prev) => prev && { ...prev, state: result.state, stopped: true, progress: undefined })
      }
    } catch (e) {
      if (active.current && thisView === seq.current) {
        preserveErrorNextReloadRef.current = true
        setError(errorMessage(e) + ' 请核对当前整理状态。')
      }
    } finally {
      dispatch.current = false
      if (active.current && thisView === seq.current) {
        forceFreshNextRef.current = true
        setReload((n) => n + 1)
        setBusy(false)
      }
    }
  }

  async function generate(mode = page?.mode) {
    if (dispatch.current || busy || checking || readOnly || submitting) return
    dispatch.current = true
    setBusy(true)
    setError('')
    const thisView = seq.current
    try {
      const r = await api<{ state?: string }>(base + '/minutes/runs', {
        method: 'POST',
        body: { ...(mode ? { mode } : {}), ...(hasUnknown ? { confirm_resend: true } : {}) },
      })
      if (!r || !['pending', 'queued', 'running'].includes(r.state ?? '')) {
        throw Error('未取得可核对的排队回执。')
      }
      if (active.current && thisView === seq.current) {
        clearPollTimer()
        setPage((prev) => (prev ? { ...prev, mode, state: r.state, stopped: false, progress: undefined, generation_issue: undefined } : prev))
        forceFreshNextRef.current = true
        setReload((n) => n + 1)
      }
    } catch (e) {
      if (active.current && thisView === seq.current) {
        setChecking(true)
        setError(errorMessage(e) + '；请先刷新纪要核对状态，不要重复提交。')
      }
    } finally {
      dispatch.current = false
      if (active.current && thisView === seq.current) setBusy(false)
    }
  }

  function openObsidianSettings() {
    if (onOpenObsidianSettings) {
      onOpenObsidianSettings()
    } else {
      window.location.hash = '#settings/obsidian'
    }
  }

  async function publishWithReceipt(opts: {
    targetMid: string
    targetRevision: number
    vaultId: string
    vaultFolder?: string
    kinds: string[]
    receipt: string
    confirmedHandEdit: boolean
    existingActionId?: number
  }) {
    if (!matchesLatestPage(opts.targetMid, opts.targetRevision)) {
      setPendingConflict(null)
      return
    }
    const reqId = opts.existingActionId ?? ++syncActionSeqRef.current
    ++hydrateSeqRef.current
    setSyncBusy(true)
    setSyncBanner(null)
    try {
      const published = await api<{ items: ExportArtifact[]; complete?: boolean }>(base + '/exports', {
        method: 'POST',
        body: {
          vault_id: opts.vaultId,
          mode: 'publish',
          kinds: opts.kinds,
          receipt: opts.receipt,
        },
      })
      if (
        !active.current ||
        reqId !== syncActionSeqRef.current ||
        latestPageRef.current.meetingId !== opts.targetMid
      ) {
        return
      }
      ++hydrateSeqRef.current
      setPendingConflict(null)
      const primary = published.items.find(
        (i) => i.kind === 'minutes' && i.id && ['written', 'unchanged', 'saved'].includes(i.state),
      )
      if (primary?.id) {
        setSyncedArtifact({
          meetingId: opts.targetMid,
          revision: primary.source_revision ?? opts.targetRevision,
          vaultId: opts.vaultId,
          artifactId: primary.id,
          path: primary.path ?? '',
        })
      }
      if (published.complete === false || !primary) {
        setSyncBanner({
          tone: 'warn',
          text: '部分文件未写入；已写入的文件不会重复覆盖，请稍后重试。',
          vaultId: opts.vaultId,
          artifactId: primary?.id,
          path: primary?.path,
        })
      } else if (opts.confirmedHandEdit || published.items.some((i) => i.edited === true)) {
        setSyncBanner({
          tone: 'ok',
          text: `已保留库内手改原文件，并将新版另存为 ${primary?.path || '新版本'}。`,
          vaultId: opts.vaultId,
          artifactId: primary?.id,
          path: primary?.path,
        })
      } else {
        setSyncBanner({
          tone: 'ok',
          text: `已同步到 Obsidian：${primary?.path || opts.vaultFolder || 'Vera'}`,
          vaultId: opts.vaultId,
          artifactId: primary?.id,
          path: primary?.path,
        })
      }
    } catch (e) {
      if (active.current && reqId === syncActionSeqRef.current) {
        setPendingConflict(null)
        setSyncBanner({ tone: 'err', text: errorMessage(e) })
      }
    } finally {
      if (active.current && reqId === syncActionSeqRef.current) {
        setSyncBusy(false)
      }
    }
  }

  async function startSyncObsidian() {
    if (syncBusy || readOnly || !native || !hasExportableMinutes || !page) return
    const targetMid = meetingId
    const targetRevision = page.revision
    const reqId = ++syncActionSeqRef.current
    ++hydrateSeqRef.current
    setSyncBusy(true)
    setSyncBanner(null)
    setPendingConflict(null)
    try {
      const idx = await api<VaultListCompat>('/live/v2/vaults', { fresh: true })
      if (
        !active.current ||
        reqId !== syncActionSeqRef.current ||
        !matchesLatestPage(targetMid, targetRevision)
      ) {
        return
      }
      const list = idx.vaults ?? idx.items ?? []
      const vault = list.find((v) => v.enabled && !v.paused) ?? null
      setConnectedVault(vault)
      setVaultHydrated(true)
      if (!vault) {
        setSyncedArtifact(null)
        setSyncBanner({
          tone: 'warn',
          text: list.length
            ? '已连接笔记库但尚未启用写入，请先到「设置 → Obsidian」启用。'
            : '尚未连接 Obsidian 笔记库，请先到「设置 → Obsidian」选择笔记库。',
          needsSetup: true,
        })
        return
      }
      const allowed = (vault.outputs ?? []).filter((k) =>
        ['minutes', 'personal', 'verification', 'note', 'transcript', 'audio'].includes(k),
      )
      if (!allowed.includes('minutes')) {
        setSyncBanner({
          tone: 'warn', text: '目标库尚未启用会议纪要，请在 Obsidian 设置中勾选后再同步。', needsSetup: true,
        })
        return
      }
      const kinds = allowed
      const preview = await api<{ items: ExportArtifact[]; receipt?: string }>(base + '/exports', {
        method: 'POST',
        body: { vault_id: vault.id, mode: 'preview', kinds },
      })
      if (
        !active.current ||
        reqId !== syncActionSeqRef.current ||
        !matchesLatestPage(targetMid, targetRevision)
      ) {
        return
      }
      const blockedItem = preview.items.find((i) => i.state === 'blocked')
      if (blockedItem) {
        setSyncBanner({
          tone: 'warn',
          text: blockedItem.message || '检测到库内同名文件冲突，Vera 已停止写入，未覆盖已有内容。',
          path: blockedItem.path,
        })
        return
      }
      const hasPendingWrite = preview.items.some((i) => i.state === 'preview')
      if (
        !hasPendingWrite &&
        preview.items.length > 0 &&
        preview.items.every((i) => i.state === 'unchanged' || i.state === 'empty')
      ) {
        ++hydrateSeqRef.current
        const unchanged = preview.items.find(
          (i) => i.kind === 'minutes' && i.state === 'unchanged' && i.id,
        )
        if (unchanged?.id) {
          setSyncedArtifact({
            meetingId: targetMid,
            revision: unchanged.source_revision ?? targetRevision,
            vaultId: vault.id,
            artifactId: unchanged.id,
            path: unchanged.path ?? '',
          })
          setSyncBanner({
            tone: 'ok',
            text: `本版已是最新（${unchanged.path || '已同步'}），无需重复写入。`,
            vaultId: vault.id,
            artifactId: unchanged.id,
            path: unchanged.path,
          })
          return
        }
        setSyncBanner({ tone: 'warn', text: '当前版本暂无可同步的新内容。' })
        return
      }
      if (!preview.receipt) {
        setSyncBanner({ tone: 'warn', text: '当前版本暂无可同步的新内容。' })
        return
      }

      const editedItems = preview.items.filter(isHandEditedPreviewItem)
      if (editedItems.length > 0) {
        setPendingConflict({
          meetingId: targetMid,
          revision: targetRevision,
          vaultId: vault.id,
          kinds,
          receipt: preview.receipt,
          editedPaths: editedItems
            .map((i) => i.previous_path)
            .filter((p): p is string => Boolean(p)),
          targetPaths: editedItems
            .map((i) => i.path)
            .filter((p): p is string => Boolean(p)),
        })
        return
      }

      await publishWithReceipt({
        targetMid,
        targetRevision,
        vaultId: vault.id,
        vaultFolder: vault.folder,
        kinds,
        receipt: preview.receipt,
        confirmedHandEdit: false,
        existingActionId: reqId,
      })
    } catch (e) {
      if (active.current && reqId === syncActionSeqRef.current) {
        setSyncBanner({ tone: 'err', text: errorMessage(e) })
      }
    } finally {
      if (active.current && reqId === syncActionSeqRef.current) {
        setSyncBusy(false)
      }
    }
  }

  const currentSynced =
    syncedArtifact &&
    syncedArtifact.meetingId === meetingId &&
    (!connectedVault || syncedArtifact.vaultId === connectedVault.id)
      ? syncedArtifact
      : null

  const statusText = showDraft && submitting
    ? page?.mode === 'verify' ? '正在核对原话' : '正在生成新稿'
    : showDraft
    ? page?.draft?.manual ? '已手动修订' : '未经逐条核对'
    : page?.mode === 'draft' && !page.run && pageState === 'failed'
    ? '正文未生成'
    : stopped
    ? (page?.complete ? '已停止整理，展示上一版' : '已停止整理')
    : hasUnknown
    ? '本次送达未确认'
    : issue || priorFailed
      ? paused
        ? '本次整理因预算暂停'
        : '本次整理未完成'
      : submitting && (page?.complete || items.length > 0)
        ? '本轮正在整理，展示上一版'
        : submitting
          ? states[pageState] ?? '整理中'
          : basisStale
            ? '原文已变更'
            : page?.complete
              ? (page.transcript_gaps ? '已整理 · 转写有缺失' : '本版完整')
              : states[pageState] ?? '覆盖待核'

  const statusTone =
    hasUnknown || issue || priorFailed || basisStale || page?.transcript_gaps
      ? 'bg-[var(--warning-bg)] text-[var(--warning)] border-[var(--warning-line)]'
      : page?.complete && !submitting && !stopped
        ? 'bg-[var(--success-bg)] text-[var(--success)] border-[var(--success-line)]'
        : 'bg-[var(--panel)] text-[var(--muted)] border-[var(--line)]'

  const secondaryValue = Object.hasOwn(secondarySections, section) ? section : ''
  const hasOnePageView = Boolean(page?.draft || page?.reading)
  const staleDeltaParts: string[] = []
  if ((page?.stale_summary?.transcript_facts ?? 0) > 0) {
    staleDeltaParts.push(`原话变动 ${page?.stale_summary?.transcript_facts} 处`)
  }
  if ((page?.stale_summary?.verification_cards ?? 0) > 0) {
    staleDeltaParts.push(`查证更新 ${page?.stale_summary?.verification_cards} 条`)
  }
  const staleGentleHint = staleDeltaParts.length > 0
    ? `原话或查证有新变化（${staleDeltaParts.join('，')}），当前纪要仍可直接编辑与导出；需要时可重新生成。`
    : '转写或查证有新变化，当前纪要仍可直接编辑与导出；需要时可重新生成。'
  const showMainFactLedger =
    !showDraft &&
    !showReading &&
    !(page?.mode === 'draft' && !page?.run && !showFacts)
  const activeDeepTab: 'audit' | 'facts' | 'tools' =
    claimAuditSlot && deepCheckTab === 'audit'
      ? 'audit'
      : hasOnePageView && deepCheckTab === 'facts'
        ? 'facts'
        : 'tools'

  const renderFactLedger = (embeddedInDeepCheck: boolean) => (
    <>
      {/* Section navigation: 7 primary capsules + .vera-select dropdown */}
      <div
        aria-label="纪要分区"
        className="px-4 py-2.5 border-b border-[var(--line)] flex flex-wrap items-center justify-between gap-2"
      >
        <div className="flex flex-wrap items-center gap-1">
          {!embeddedInDeepCheck && showFacts && (
            <button
              type="button"
              className="mac-btn-secondary !h-[28px] !px-2.5 text-[12px]"
              onClick={() => {
                setShowFacts(false)
                setSection('focus')
                setExtra(null)
              }}
            >
              返回一页纪要
            </button>
          )}
          {Object.entries(primarySections).map(([key, name]) => (
            <button
              key={key}
              type="button"
              aria-pressed={section === key}
              onClick={() => {
                setSection(key as Section)
                setExtra(null)
              }}
              className={`h-[28px] px-2.5 rounded-lg text-[12.5px] font-medium transition-colors cursor-pointer ${
                section === key
                  ? 'bg-[var(--accent-soft)] text-[var(--accent-ink)]'
                  : 'text-[var(--muted)] hover:text-[var(--text)] hover:bg-[var(--nav-hover)]'
              }`}
            >
              {name}
            </button>
          ))}
        </div>
        <div className="flex items-center gap-2">
          <select
            aria-label="更多纪要分区"
            value={secondaryValue}
            onChange={(e) => {
              if (e.target.value) {
                setSection(e.target.value as Section)
                setExtra(null)
              }
            }}
            className="vera-select !h-[28px] !text-[12px] !min-w-[112px]"
          >
            <option value="">更多视角…</option>
            {Object.entries(secondarySections).map(([key, name]) => (
              <option key={key} value={key}>
                {name}
              </option>
            ))}
          </select>
        </div>
      </div>

      {/* Action filters */}
      {section === 'actions' && (
        <div className="px-5 py-2.5 border-b border-[var(--line)] bg-[var(--panel)]/45 flex flex-wrap items-center gap-3 text-[12.5px]">
          <label className="inline-flex items-center gap-1.5 text-[var(--muted)]">
            显示
            <select
              className="vera-select !h-[28px] !text-[12px]"
              value={filter}
              onChange={(e) => setFilter(e.target.value)}
            >
              {Object.entries(filters).map(([k, v]) => (
                <option key={k} value={k}>
                  {v}
                </option>
              ))}
            </select>
          </label>
          <label className="inline-flex items-center gap-1.5 text-[var(--muted)]">
            角色
            <select
              className="vera-select !h-[28px] !text-[12px]"
              value={role}
              onChange={(e) => setRole(e.target.value)}
            >
              <option value="">全部角色</option>
              {['assigned', 'accepted', 'lead', 'assist'].map((k) => (
                <option key={k} value={k}>
                  {roleNames[k]}
                </option>
              ))}
            </select>
          </label>
        </div>
      )}

      {/* Section heading + list */}
      <div className="px-5 pt-3.5 pb-1 flex items-center justify-between gap-2">
        <h4 className="font-semibold text-[13.5px] text-[var(--text)]">
          {sections[section]}{' '}
          <span className="text-[12px] font-normal text-[var(--muted)] tabular">
            共 {activeLedger?.total ?? ledgerItems.length} 项
          </span>
        </h4>
        {typeof activeLedger?.coverage?.expected === 'number' && (
          <LazyDetails
            className="text-[12px] text-[var(--muted)]"
            summaryClassName="cursor-pointer hover:text-[var(--text)]"
            summary="原文覆盖情况"
          >
            {() => (
              <p className="mt-1">
                共 {readable(activeLedger.coverage?.segments)} 个定稿段，拆为{' '}
                {readable(activeLedger.coverage?.expected)} 个核对单元。已提取{' '}
                {readable(activeLedger.coverage?.extract)}，独立查漏已覆盖{' '}
                {readable(activeLedger.coverage?.review)}。覆盖统计不等同于事实准确率。
              </p>
            )}
          </LazyDetails>
        )}
      </div>

      <div
        ref={factVirtual.scrollRef}
        className={
          displayItems.length > 40
            ? 'divide-y divide-[var(--line)] max-h-[68vh] overflow-y-auto vera-scroll'
            : 'divide-y divide-[var(--line)]'
        }
      >
        {section !== 'focus' && ledgerLoading && (
          <p role="status" className="px-5 py-6 text-[13px] text-[var(--muted)]">
            正在读取{sections[section]}…
          </p>
        )}
        {section !== 'focus' && !ledgerLoading && ledgerError && (
          <div
            role="alert"
            className="px-5 py-3 bg-[var(--danger-bg)] text-[var(--danger)] flex flex-wrap items-center justify-between gap-2 text-[13px]"
          >
            <span>{ledgerError}</span>
            <button
              type="button"
              className="mac-btn-secondary !h-[28px] !px-2.5 text-[12px]"
              onClick={() => {
                ledgerForceFreshRef.current = true
                setLedgerReload((n) => n + 1)
              }}
            >
              刷新纪要
            </button>
          </div>
        )}
        {!(section !== 'focus' && (ledgerLoading || ledgerError)) && !ledgerItems.length && (
          <p className="px-5 py-6 text-[13px] text-[var(--muted)]">
            {activeLedger?.complete ? '本版没有符合条件的条目。' : '尚无可展示的已核对条目。'}
          </p>
        )}
        {factVirtual.paddingTop > 0 && (
          <div aria-hidden="true" className="!border-0" style={{ height: factVirtual.paddingTop }} />
        )}
        {displayItems.slice(factVirtual.startIndex, factVirtual.endIndex).map((f) => (
          <div key={f.id} ref={factVirtual.getItemRef(f.id)}>
            <MinuteCard
              compact={clipped}
              editor={editorFor(f.id)}
              readOnly={readOnly}
              fact={f}
              revision={activeLedger?.revision ?? page?.revision ?? 0}
              api={api}
              base={base}
              onLocate={onLocate}
              onChange={handleCardChange}
            />
          </div>
        ))}
        {factVirtual.paddingBottom > 0 && (
          <div aria-hidden="true" style={{ height: factVirtual.paddingBottom }} />
        )}
      </div>

      {(clipped && ledgerItems.length > 2) || activeLedger?.next_cursor ? (
        <div className="px-5 py-3 border-t border-[var(--line)]">
          {clipped && ledgerItems.length > 2 ? (
            <button
              type="button"
              className="mac-btn-secondary !h-[30px] !px-3 text-[12.5px]"
              onClick={() => setExpanded(true)}
            >
              展开其余 {ledgerItems.length - 2} 项重点
            </button>
          ) : (
            activeLedger?.next_cursor && (
              <button
                type="button"
                className="mac-btn-secondary !h-[30px] !px-3 text-[12.5px]"
                disabled={busy}
                onClick={loadMore}
              >
                加载更多{sections[section]}
              </button>
            )
          )}
        </div>
      ) : null}
    </>
  )

  return (
    <section
      aria-label="纪要工作区"
      data-glass-skip=""
      className="mb-5 rounded-[14px] border border-[var(--line)] bg-[var(--raised)] shadow-[0_1px_2px_rgba(15,23,42,0.035)] dark:shadow-[inset_0_1px_0_rgba(255,255,255,0.04)] overflow-hidden"
    >
      {/* Header bar */}
      <div className={`px-5 ${compactHeader ? 'py-2.5' : 'py-3.5'} border-b border-[var(--line)] flex flex-wrap items-center justify-between gap-3`}>
        <div className="flex flex-wrap items-center gap-2.5 min-w-0">
          {!compactHeader && <h3 className="text-[15px] font-semibold text-[var(--text)]">会议重点与工作</h3>}
          <span
            role="status"
            className={`inline-flex items-center gap-1.5 rounded-full px-2.5 py-0.5 text-[11.5px] font-medium border ${statusTone}`}
          >
            {statusText}
            {!showDraft && page && page.revision > 0 ? ' · 第 ' + page.revision + ' 版' : ''}
          </span>
        </div>

        {!showDraft && !readOnly && native && hasExportableMinutes && page && (
          <div className="flex items-center gap-2 shrink-0">
            {vaultHydrated && !connectedVault ? (
              <button
                type="button"
                className="mac-btn-secondary !h-[30px] !px-3 text-[12.5px]"
                onClick={openObsidianSettings}
              >
                连接 Obsidian
              </button>
            ) : currentSynced && currentSynced.revision === page.revision && !currentSynced.needsReadingUpgrade ? (
              <button
                type="button"
                className="mac-btn-secondary !h-[30px] !px-3 text-[12.5px]"
                onClick={() =>
                  postNative({
                    action: 'openObsidianArtifact',
                    vaultId: currentSynced.vaultId,
                    fileId: currentSynced.artifactId,
                  })
                }
              >
                <span className="w-1.5 h-1.5 rounded-full bg-[var(--success)]" />
                已同步 · 在 Obsidian 打开
                <ExternalLink className="w-3.5 h-3.5 text-[var(--muted)]" />
              </button>
            ) : currentSynced ? (
              <button
                type="button"
                disabled={syncBusy}
                className="mac-btn-primary !h-[30px] !px-3 text-[12.5px]"
                onClick={() => void startSyncObsidian()}
              >
                <Upload className="w-3.5 h-3.5" />
                {syncBusy ? '同步中…' : '同步新版到 Obsidian'}
              </button>
            ) : (
              <button
                type="button"
                disabled={syncBusy}
                className="mac-btn-primary !h-[30px] !px-3 text-[12.5px]"
                onClick={() => void startSyncObsidian()}
              >
                <Upload className="w-3.5 h-3.5" />
                {syncBusy ? '同步中…' : '同步到 Obsidian'}
              </button>
            )}
          </div>
        )}
      </div>

      {progress && (
        <div className="flex flex-wrap items-center justify-between gap-2 px-5 py-2.5 border-b border-[var(--line)] text-[12.5px]">
          <div className="min-w-0">
            <p className="text-[var(--text)] tabular-nums">
              {progress.phase && Object.hasOwn(progressLabels, progress.phase)
                ? progressLabels[progress.phase] : pageState === 'pending' ? '已排队' : '正在准备'}
              {progress.correcting && ' · 纠错中'}
              {' · '}{progress.requests} 次请求
              {progress.started_at != null && ' · 已用 ' + meetingDurationText(Date.now() / 1000 - progress.started_at, true)}
            </p>
            <p className="text-[var(--muted)]">停止后保留已完成的片段，已发出的请求仍可能计费。</p>
          </div>
          <button type="button" className="mac-btn-secondary !h-[28px] !px-3 text-[12px]"
            disabled={busy} onClick={() => void stopGeneration()}>停止整理</button>
        </div>
      )}

      {/* Inline Hand-Edit Conflict Confirmation Bar (CB-5) */}
      {pendingConflict &&
        pendingConflict.meetingId === meetingId &&
        pendingConflict.revision === page?.revision && (
        <div
          role="alert"
          className="px-5 py-3 border-b border-[var(--line)] bg-[var(--warning-bg)] text-[var(--warning)] flex flex-wrap items-center justify-between gap-3 text-[12.5px]"
        >
          <span className="min-w-0 break-all">
            {pendingConflict.editedPaths.length > 0
              ? `检测到笔记库中原文件已有手改内容（${pendingConflict.editedPaths.join('、')}），继续同步将保留原文件并另存为新版本${pendingConflict.targetPaths.length > 0 ? `（${pendingConflict.targetPaths.join('、')}）` : ''}。`
              : `检测到笔记库中已有手改内容，继续同步将保留原文件并另存为新版本${pendingConflict.targetPaths.length > 0 ? `（${pendingConflict.targetPaths.join('、')}）` : ''}。`}
          </span>
          <div className="flex items-center gap-2 shrink-0">
            <button
              type="button"
              disabled={syncBusy}
              className="mac-btn-secondary !h-[28px] !px-3 text-[12px]"
              onClick={() => setPendingConflict(null)}
            >
              取消
            </button>
            <button
              type="button"
              disabled={syncBusy}
              className="mac-btn-primary !h-[28px] !px-3 text-[12px]"
              onClick={() =>
                void publishWithReceipt({
                  targetMid: pendingConflict.meetingId,
                  targetRevision: pendingConflict.revision,
                  vaultId: pendingConflict.vaultId,
                  vaultFolder: connectedVault?.folder,
                  kinds: pendingConflict.kinds,
                  receipt: pendingConflict.receipt,
                  confirmedHandEdit: true,
                })
              }
            >
              确认另存新版
            </button>
          </div>
        </div>
      )}

      {/* Sync feedback banner */}
      {syncBanner && (
        <div
          role={syncBanner.tone === 'err' ? 'alert' : 'status'}
          className={`px-5 py-2.5 border-b border-[var(--line)] flex flex-wrap items-center justify-between gap-2.5 text-[12.5px] ${
            syncBanner.tone === 'err'
              ? 'bg-[var(--danger-bg)] text-[var(--danger)]'
              : syncBanner.tone === 'warn'
                ? 'bg-[var(--warning-bg)] text-[var(--warning)]'
                : 'bg-[var(--success-bg)] text-[var(--success)]'
          }`}
        >
          <span className="min-w-0 break-all">{syncBanner.text}</span>
          <div className="flex items-center gap-2 shrink-0">
            {syncBanner.needsSetup && (
              <button
                type="button"
                className="mac-btn-secondary !h-[26px] !px-2.5 text-[12px]"
                onClick={openObsidianSettings}
              >
                前往 Obsidian 设置
              </button>
            )}
            {syncBanner.vaultId && syncBanner.artifactId && (
              <button
                type="button"
                className="mac-btn-secondary !h-[26px] !px-2.5 text-[12px]"
                onClick={() =>
                  postNative({
                    action: 'openObsidianArtifact',
                    vaultId: syncBanner.vaultId,
                    fileId: syncBanner.artifactId,
                  })
                }
              >
                在 Obsidian 打开
              </button>
            )}
          </div>
        </div>
      )}

      {error && (
        <div
          role="alert"
          className="px-5 py-3 border-b border-[var(--line)] bg-[var(--danger-bg)] text-[var(--danger)] flex flex-wrap items-center justify-between gap-2 text-[13px]"
        >
          <span>{error}</span>
          <button
            type="button"
            className="mac-btn-secondary !h-[28px] !px-2.5 text-[12px]"
            onClick={() => {
              forceFreshNextRef.current = true
              setReload((n) => n + 1)
            }}
          >
            刷新纪要
          </button>
        </div>
      )}

      {page && (
        <>
          {page.draft && !showDraft && (
            <button className="m-3 mac-btn-secondary !h-7" onClick={() => {
              setShowFacts(false)
              setShowReview(false)
              setSection('focus')
            }}>返回纪要正文</button>
          )}
          {showDraft && page.draft && <>
            <MinutesDraft key={base} api={api} base={base} draft={page.draft} native={native}
              readOnly={readOnly} onChange={() => { handleCardChange(); onDraftSaved?.() }} onSettings={openObsidianSettings} />
            <div className="px-5 py-3 border-t border-[var(--line)] text-[13px] space-y-2 text-[var(--body-ink)]">
              {page.transcript_gaps && <p className="text-[var(--warning)]">转写有缺失，仅覆盖已保存的发言。</p>}
              {hasUnknown ? <p>上次送达未确认，再次请求可能重复计费。当前正文已保留。</p>
                : stopped ? <p>已停止本次整理，正文已保留。</p>
                : pageState === 'failed' && <p role="status" className="text-[var(--warning)]">
                  {page.mode === 'verify' ? '部分原话尚未核对，正文可继续使用。' : '这次未生成新稿，已保留原文。'}
                  {issue?.code !== 'minutes_incomplete_slice' && issue?.message}
                </p>}
              <div className="flex items-center flex-wrap gap-3 text-[var(--accent-ink)]">
                {issue?.segment_id ? <button onClick={() => onLocate(issue.segment_id!, issue.revision)}>
                  查看待核原话{typeof issue.start_ms === 'number' && ' · ' + time(issue.start_ms)}
                </button> : onTranscript && <button onClick={onTranscript}>查看原话</button>}
                {page.run && <button onClick={() => setShowReview(true)}>查看核对结果{basisStale ? '（旧版）' : ''}</button>}
                {!readOnly && !modelUnavailable && !submitting && (hasUnknown ?
                  <button disabled={busy || checking} onClick={() => void generate()}>确认可能重复计费，继续{page.mode === 'verify' ? '核对' : '生成'}</button>
                  : <>
                    <button disabled={busy || checking} onClick={() => void generate('verify')}>
                      {page.mode === 'verify' && (pageState === 'failed' || stopped) ? '继续核对未完成部分' : '逐条核对原话'}
                    </button>
                    <button disabled={busy || checking} onClick={() => void generate('draft')}>重新生成正文</button>
                  </>)}
              </div>
              {!readOnly && !submitting && <p className="text-[12px] text-[var(--muted)]">
                {modelUnavailable ? '继续生成或核对前，请先配置文字模型并确认本场授权。' : '逐条核对会使用本场已授权的文字模型，可能产生额外费用。核对结果单独保存。'}
              </p>}
            </div>
          </>}
          {!!page.draft_parts?.length && <details className="px-5 py-3 text-[13px]">
            <summary className="cursor-pointer">查看已整理的 {page.draft_parts.length} 段 · 后续发言可能改变结论</summary>
            {page.draft_parts.map(part => <p className="mt-3 whitespace-pre-wrap break-words" key={part.index}>第 {part.index} 段{'\n'}{part.markdown}</p>)}
          </details>}
          {!showDraft && (readOnly ||
            stopped ||
            page.transcript_gaps ||
            (page.complete &&
              page.file_state &&
              !['saved', 'written', 'ready'].includes(page.file_state)) ||
            issue ||
            priorFailed ||
            (!page.complete && !progress) ||
            hasUnknown ||
            basisStale) && (
            <div className="px-5 py-3.5 border-b border-[var(--line)] bg-[var(--panel)]/55 space-y-2 text-[13px]">
              {readOnly && (
                <p role="status" className="text-[var(--body-ink)]">
                  整理功能已关闭。仍可查看本机保存的事实和原话，不会发起新的生成或修改。
                </p>
              )}
              {page.transcript_gaps && (
                <p role="status" className="text-[var(--warning)]">
                  转写有缺失区间。以下结论仅覆盖已取得的定稿原话。
                </p>
              )}
              {page.complete &&
                page.file_state &&
                !['saved', 'written', 'ready'].includes(page.file_state) && (
                  <p role="status" className="text-[var(--muted)]">
                    纪要可在本机查看，但 03 纪要文件尚未确认保存。
                  </p>
                )}
              {(issue || priorFailed || !page.complete || hasUnknown || basisStale || stopped) && (
                <div className="space-y-2">
                  {issue && (
                    <p role="status" className="text-[var(--body-ink)]">
                      <strong className="text-[var(--text)]">
                        {page.complete
                          ? '这一轮没有生成新纪要，下面保留上次完整版本。'
                          : '这一轮没有生成完整纪要。'}
                      </strong>{' '}
                      {span}
                      {issue.message || (paused ? '本场费用门槛暂未满足。' : '部分原话尚未核对完。')}
                      {paused && !readOnly
                        ? ' 可在「本场生成预算与用量」核对上限、费率及预留；保存不会自行重跑。'
                        : ''}
                    </p>
                  )}
                  {hasUnknown ? (
                    <p className="text-[var(--warning)]">
                      上次请求是否已计费无法确认，再次生成可能重复计费。
                      {page.complete || items.length > 0 ? ' 下面仍是上次完整版本。' : ''}
                    </p>
                  ) : (
                    !issue && !stopped && !progress && (
                      <p className="text-[var(--body-ink)]">
                        {page.mode === 'draft' && !page.run && pageState === 'failed'
                          ? '正文暂未生成。可以先查看已保存的发言。'
                          : priorFailed
                          ? '这一轮没有生成新纪要，下面保留上次完整版本。'
                          : submitting
                            ? '正在整理本场发言，完成前不作为完整纪要。'
                            : basisStale
                              ? staleGentleHint
                              : '本场尚无已核对的完整新纪要；原有纪要仍可在下方查看。'}
                      </p>
                    )
                  )}
                  {issue?.segment_id ? <button className="mac-btn-secondary !h-[30px] mr-2" onClick={() => onLocate(issue.segment_id!, issue.revision)}>
                    查看待核原话{typeof issue.start_ms === 'number' && ' · ' + time(issue.start_ms)}
                  </button> : !page.run && onTranscript && <button className="mac-btn-secondary !h-[30px] mr-2" onClick={onTranscript}>查看原话</button>}
                  {!readOnly && !modelUnavailable && !progress && (
                    <button
                      type="button"
                      className="mac-btn-primary !h-[30px] !px-3 text-[12.5px]"
                      disabled={busy || submitting || checking}
                      onClick={() => void generate()}
                    >
                      {hasUnknown
                        ? '确认可能重复计费，重新生成'
                        : page.mode === 'draft' ? '生成纪要正文'
                        : issue || priorFailed || stopped
                          ? '核对后继续生成'
                          : '生成新版纪要'}
                    </button>
                  )}
                </div>
              )}
            </div>
          )}

          {showDraft || (page.mode === 'draft' && !page.run && !showFacts) ? null : showReading && page.reading ? (
            <MinutesReading
              key={JSON.stringify([base, page.run, page.revision, page.basis_digest, readOnly])}
              reading={page.reading}
              title={page.title}
              api={api}
              base={base}
              vault={canUseObsidian ? connectedVault : null}
              revision={page.revision}
              readOnly={readOnly || !(page.editable ?? hasExportableMinutes) || submitting || syncBusy}
              onLocate={onLocate}
              onChange={handleCardChange}
              onDetails={(target) => {
                setSection(target)
                setDeepCheckOpen(true)
                setDeepCheckTab('facts')
                setExtra(null)
              }}
            />
          ) : showMainFactLedger ? (
            renderFactLedger(false)
          ) : null}

          {/* Collapsible「深度核对」drawer: folds 14-section facts, claim audit, budget, notes & export receipts */}
          <div
            data-testid="minutes-deep-check"
            className="border-t border-[var(--line)] bg-[var(--panel)]/45"
          >
            <button
              type="button"
              aria-expanded={deepCheckOpen}
              onClick={() => {
                const next = !deepCheckOpen
                setDeepCheckOpen(next)
                if (!next && claimAuditActive) {
                  onClaimAuditActiveChange?.(false)
                } else if (next && activeDeepTab === 'audit' && claimAuditSlot && !claimAuditActive) {
                  onClaimAuditActiveChange?.(true)
                }
              }}
              className="w-full px-5 py-3 flex items-center justify-between gap-3 text-left hover:bg-[var(--nav-hover)] transition-colors cursor-pointer"
            >
              <span className="inline-flex items-center gap-2 min-w-0">
                <span className="text-[13px] font-medium text-[var(--text)]">深度核对</span>
                <span className="text-[12px] text-[var(--muted)] truncate">
                  {[
                    claimAuditSlot ? '风险审校' : null,
                    hasOnePageView ? '事实账本与原话' : null,
                    !readOnly ? '笔记、预算与导出回执' : '检索事实',
                  ]
                    .filter(Boolean)
                    .join(' · ')}
                </span>
                {claimAuditBadgeCount > 0 && !deepCheckOpen && (
                  <span className="inline-flex items-center rounded-full px-2 py-0.5 text-[11px] font-medium bg-[var(--danger-bg)] text-[var(--danger)] border border-[var(--danger-line)] mono-num shrink-0">
                    {claimAuditBadgeCount} 项高风险待核
                  </span>
                )}
              </span>
              <span className="inline-flex items-center gap-1 text-[12px] text-[var(--muted)] shrink-0">
                <span>{deepCheckOpen ? '收起' : '展开'}</span>
                <ChevronDown
                  className={`w-3.5 h-3.5 transition-transform duration-150 ${
                    deepCheckOpen ? 'rotate-180' : ''
                  }`}
                />
              </span>
            </button>

            {deepCheckOpen && (
              <div className="border-t border-[var(--line)] bg-[var(--surface)]">
                <div className="px-5 py-2.5 border-b border-[var(--line)] bg-[var(--panel)]/40 flex flex-wrap items-center gap-1.5">
                  {claimAuditSlot && (
                    <button
                      type="button"
                      aria-pressed={activeDeepTab === 'audit'}
                      onClick={() => {
                        setDeepCheckTab('audit')
                        onClaimAuditActiveChange?.(true)
                      }}
                      className={`h-[28px] px-2.5 rounded-lg text-[12.5px] font-medium inline-flex items-center gap-1.5 transition-colors cursor-pointer ${
                        activeDeepTab === 'audit'
                          ? 'bg-[var(--accent-soft)] text-[var(--accent-ink)]'
                          : 'text-[var(--muted)] hover:text-[var(--text)] hover:bg-[var(--nav-hover)]'
                      }`}
                    >
                      <span>风险审校</span>
                      {claimAuditBadgeCount > 0 && (
                        <span className="inline-flex items-center justify-center min-w-[18px] h-[16px] px-1 rounded-full text-[10.5px] font-semibold bg-[var(--danger-bg)] text-[var(--danger)] border border-[var(--danger-line)] mono-num">
                          {claimAuditBadgeCount}
                        </span>
                      )}
                    </button>
                  )}
                  {hasOnePageView && (
                    <button
                      type="button"
                      aria-pressed={activeDeepTab === 'facts'}
                      onClick={() => {
                        setDeepCheckTab('facts')
                        if (claimAuditActive) onClaimAuditActiveChange?.(false)
                      }}
                      className={`h-[28px] px-2.5 rounded-lg text-[12.5px] font-medium transition-colors cursor-pointer ${
                        activeDeepTab === 'facts'
                          ? 'bg-[var(--accent-soft)] text-[var(--accent-ink)]'
                          : 'text-[var(--muted)] hover:text-[var(--text)] hover:bg-[var(--nav-hover)]'
                      }`}
                    >
                      事实账本与原话
                    </button>
                  )}
                  <button
                    type="button"
                    aria-pressed={activeDeepTab === 'tools'}
                    onClick={() => {
                      setDeepCheckTab('tools')
                      if (claimAuditActive) onClaimAuditActiveChange?.(false)
                    }}
                    className={`h-[28px] px-2.5 rounded-lg text-[12.5px] font-medium transition-colors cursor-pointer ${
                      activeDeepTab === 'tools'
                        ? 'bg-[var(--accent-soft)] text-[var(--accent-ink)]'
                        : 'text-[var(--muted)] hover:text-[var(--text)] hover:bg-[var(--nav-hover)]'
                    }`}
                  >
                    笔记、预算与导出回执
                  </button>
                </div>

                {claimAuditSlot && activeDeepTab === 'audit' && (
                  <div ref={claimAuditSectionRef} className="p-5">
                    {claimAuditSlot}
                  </div>
                )}

                {hasOnePageView && activeDeepTab === 'facts' && (
                  <div>
                    {renderFactLedger(true)}
                  </div>
                )}

                {activeDeepTab === 'tools' && (
                  <div className="px-5 py-3.5 space-y-3">
                    <div className="flex flex-wrap items-center gap-2">
                      {!readOnly && (
                        <>
                          <button
                            type="button"
                            aria-expanded={extra === 'brief'}
                            onClick={() => setExtra(extra === 'brief' ? null : 'brief')}
                            className={`mac-btn-secondary !h-[28px] !px-2.5 text-[12px] ${
                              extra === 'brief' ? '!border-[var(--accent)] !text-[var(--accent-ink)]' : ''
                            }`}
                          >
                            个人会议笔记
                          </button>
                          <button
                            type="button"
                            aria-expanded={extra === 'notes'}
                            onClick={() => setExtra(extra === 'notes' ? null : 'notes')}
                            className={`mac-btn-secondary !h-[28px] !px-2.5 text-[12px] ${
                              extra === 'notes' ? '!border-[var(--accent)] !text-[var(--accent-ink)]' : ''
                            }`}
                          >
                            个人手记
                          </button>
                        </>
                      )}
                      <FactSearch key={base + ':' + page.revision} api={api} base={base} onLocate={onLocate} />
                      {!readOnly && <MinutesBudget api={api} base={base} />}
                      {!readOnly && native && (
                        <button
                          type="button"
                          aria-expanded={extra === 'vault'}
                          onClick={() => setExtra(extra === 'vault' ? null : 'vault')}
                          className={`mac-btn-secondary !h-[28px] !px-2.5 text-[12px] ${
                            extra === 'vault' ? '!border-[var(--accent)] !text-[var(--accent-ink)]' : ''
                          }`}
                        >
                          导出回执与跨会关联
                          <ChevronDown
                            className={`w-3.5 h-3.5 transition-transform duration-150 ${
                              extra === 'vault' ? 'rotate-180' : ''
                            }`}
                          />
                        </button>
                      )}
                    </div>

                    {!readOnly && extra === 'brief' && (
                      <div className="pt-2 border-t border-[var(--line)]">
                        <PersonalBrief
                          key={base + ':' + page.revision}
                          api={api}
                          base={base}
                          onLocate={onLocate}
                        />
                      </div>
                    )}
                    {!readOnly && extra === 'notes' && (
                      <div className="pt-2 border-t border-[var(--line)]">
                        <PersonalNotes api={api} base={base} />
                      </div>
                    )}
                    {!readOnly && native && extra === 'vault' && (
                      <div className="pt-2 border-t border-[var(--line)]">
                        <VaultMeetingTools api={api} meetingId={meetingId} />
                      </div>
                    )}
                  </div>
                )}
              </div>
            )}
          </div>
        </>
      )}
    </section>
  )
})

const FactSearch = memo(function FactSearch({
  api,
  base,
  onLocate,
}: {
  api: LocalApi
  base: string
  onLocate: (sid: string, revision?: number) => void
}) {
  const [open, setOpen] = useState(false)
  const [query, setQuery] = useState('')
  const [match, setMatch] = useState<Page | null>(null)
  const [err, setErr] = useState('')
  const [busy, setBusy] = useState(false)
  const seq = useRef(0)
  const pending = useRef<AbortController | null>(null)
  const noopChange = useCallback(() => {}, [])
  const matchItems = match?.items ?? []
  const getMatchKey = useCallback(
    (index: number) => matchItems[index]?.id ?? String(index),
    [matchItems],
  )
  const matchVirtual = useVirtualWindow({
    count: matchItems.length,
    estimateSize: 120,
    overscan: 6,
    threshold: 40,
    measureVariable: true,
    getItemKey: getMatchKey,
    resetKey: `${base}:${query.trim()}:${match?.revision ?? 0}`,
    viewportHeightOverride: 420,
  })

  function clear() {
    ++seq.current
    pending.current?.abort()
    pending.current = null
    setBusy(false)
    setMatch(null)
    setErr('')
  }

  useEffect(
    () => () => {
      ++seq.current
      pending.current?.abort()
    },
    [],
  )

  async function find(more = false) {
    const q = query.trim()
    const cursor = more ? match?.next_cursor : null
    if (!q || busy || (more && !cursor)) return
    pending.current?.abort()
    const abort = new AbortController()
    pending.current = abort
    const key = ++seq.current
    setBusy(true)
    setErr('')
    if (!more) setMatch(null)
    const params = new URLSearchParams({ q })
    if (cursor) params.set('cursor', cursor)
    try {
      const r = await api<Page>(base + '/minutes/search?' + params.toString(), {
        fresh: true,
        signal: abort.signal,
      })
      if (key !== seq.current || abort.signal.aborted) return
      const digestMismatch =
        more &&
        match?.basis_digest !== undefined &&
        r.basis_digest !== undefined &&
        r.basis_digest !== match.basis_digest
      if (
        !r.enabled ||
        !Array.isArray(r.items) ||
        (more && (r.revision !== match?.revision || digestMismatch || r.next_cursor === cursor))
      ) {
        throw new Error('事实或访问权限已变化。请重新查找。')
      }
      const merged = more && match ? [...match.items, ...r.items] : r.items
      if (new Set(merged.map((f) => f.id)).size !== merged.length) {
        throw new Error('结果分页不一致。请重新查找。')
      }
      setMatch({ ...r, items: merged })
    } catch (e) {
      if (key === seq.current && !abort.signal.aborted) {
        setMatch(null)
        setErr(errorMessage(e))
      }
    } finally {
      if (key === seq.current) setBusy(false)
    }
  }

  return (
    <div className="space-y-2 text-[13px]">
      <button
        className="mac-btn-secondary !h-[28px] !px-2.5 text-[12px]"
        type="button"
        aria-expanded={open}
        onClick={() => {
          clear()
          setQuery('')
          setOpen(!open)
        }}
      >
        <Search className="w-3.5 h-3.5" />
        {open ? '关闭事实查找' : '查找全场事实'}
      </button>
      {open && (
        <div className="rounded-xl border border-[var(--line)] bg-[var(--raised)] p-3.5 space-y-2.5">
          <form
            className="flex flex-wrap items-center gap-2"
            onSubmit={(e) => {
              e.preventDefault()
              void find()
            }}
          >
            <label className="flex items-center gap-2 flex-1 min-w-[200px] text-[12.5px] text-[var(--muted)]">
              <span className="shrink-0">事实关键词</span>
              <input
                className="vera-field !h-[32px] flex-1"
                maxLength={200}
                value={query}
                onChange={(e) => {
                  clear()
                  setQuery(e.target.value)
                }}
              />
            </label>
            <button
              type="submit"
              className="mac-btn-primary !h-[32px] !px-3 text-[12.5px]"
              disabled={!query.trim() || busy}
            >
              跨所有分区查找
            </button>
          </form>
          {busy && (
            <p role="status" className="text-[12px] text-[var(--muted)]">
              正在本机查找…
            </p>
          )}
          {err && (
            <p role="alert" className="text-[12.5px] text-[var(--danger)]">
              {err}
            </p>
          )}
          {match && (
            <div className="space-y-2">
              <p role="status" className="text-[12px] text-[var(--muted)]">
                本场事实匹配 {match.total} 项；已显示 {match.items.length} 项。未查询个人手记或笔记库。
              </p>
              <div
                ref={matchVirtual.scrollRef}
                className={
                  matchItems.length > 40
                    ? 'divide-y divide-[var(--line)] rounded-lg border border-[var(--line)] max-h-[420px] overflow-y-auto vera-scroll'
                    : 'divide-y divide-[var(--line)] rounded-lg border border-[var(--line)]'
                }
              >
                {matchVirtual.paddingTop > 0 && (
                  <div aria-hidden="true" className="!border-0" style={{ height: matchVirtual.paddingTop }} />
                )}
                {matchItems.slice(matchVirtual.startIndex, matchVirtual.endIndex).map((f) => (
                  <div key={f.id} ref={matchVirtual.getItemRef(f.id)}>
                    <MinuteCard
                      readOnly
                      fact={f}
                      revision={match.revision}
                      api={api}
                      base={base}
                      onLocate={onLocate}
                      onChange={noopChange}
                    />
                  </div>
                ))}
                {matchVirtual.paddingBottom > 0 && (
                  <div aria-hidden="true" style={{ height: matchVirtual.paddingBottom }} />
                )}
              </div>
              {match.next_cursor && (
                <button
                  type="button"
                  className="mac-btn-secondary !h-[28px] !px-2.5 text-[12px]"
                  disabled={busy}
                  onClick={() => void find(true)}
                >
                  查看更多匹配事实
                </button>
              )}
            </div>
          )}
        </div>
      )}
    </div>
  )
})

function createMinuteEditor() {
  return createDraft({
    edit: false, field: 'condition', sourceIndex: '', value: '',
    message: '', busy: false, lineage: '',
  })
}

const MinuteCard = memo(function MinuteCard({
  fact: f,
  editor: providedEditor,
  readOnly,
  compact = false,
  revision,
  api,
  base,
  onLocate,
  onChange,
}: {
  fact: MinuteItem
  editor?: ReturnType<typeof createMinuteEditor>
  compact?: boolean
  readOnly: boolean
  revision: number
  api: LocalApi
  base: string
  onLocate: (id: string, revision?: number) => void
  onChange: () => void
}) {
  const editor = useMemo(() => providedEditor ?? createMinuteEditor(), [providedEditor])
  const { edit, field, sourceIndex, value, message, busy, lineage } = useSyncExternalStore(
    editor.subscribe, editor.read,
  )
  const refs = f.source_refs ?? []
  const event = f.revisions?.at(-1)?.id ?? ''
  const baseline = getFactFieldValue(f, field, sourceIndex).trim()
  const trimmedValue = value.trim()
  const hasFieldChange = trimmedValue.length > 0 && trimmedValue !== baseline

  async function apply(undo = false) {
    if (
      readOnly ||
      editor.read().busy ||
      (!undo && (!trimmedValue || !hasFieldChange || (field === 'speaker' && sourceIndex === '')))
    ) {
      return
    }
    editor.update({ busy: true, message: '' })
    try {
      const result = await api<{ event_id?: string }>(base + '/minutes/events', {
        method: 'POST',
        body: {
          key: crypto.randomUUID(),
          expected_revision: revision,
          fact_id: f.id,
          action: undo ? 'undo' : 'confirm',
          field,
          value: trimmedValue,
          ...(!undo && field === 'speaker' ? { source_index: Number(sourceIndex) } : {}),
          ...(undo ? { target_event: event } : {}),
        },
      })
      if (result.event_id) {
        editor.update({ edit: false })
        onChange()
      } else {
        editor.update({ message: '修改尚未取得回执，请刷新核对。' })
      }
    } catch (e) {
      editor.update({ message: errorMessage(e) })
    } finally {
      editor.update({ busy: false })
    }
  }

  async function decide(key: string, index?: number) {
    if (readOnly || editor.read().busy) return
    editor.update({ busy: true, message: '' })
    try {
      const out = await api<{ event_id?: string }>(base + '/minutes/events', {
        method: 'POST',
        body: {
          key: crypto.randomUUID(),
          expected_revision: revision,
          fact_id: f.id,
          field: key,
          action: index === undefined ? 'keep_variants' : 'choose_variant',
          ...(index === undefined ? {} : { variant_index: index }),
        },
      })
      if (out.event_id) onChange()
    } catch (e) {
      editor.update({ message: errorMessage(e) })
    } finally {
      editor.update({ busy: false })
    }
  }

  async function rebind() {
    if (
      readOnly ||
      editor.read().busy ||
      !f.requires_rebind ||
      !lineage ||
      (lineage !== 'new' && !f.ancestor_options?.some((o) => o.id === lineage))
    ) {
      return
    }
    editor.update({ busy: true, message: '' })
    try {
      const r = await api<{ event_id: string }>(base + '/minutes/events', {
        method: 'POST',
        body: {
          key: crypto.randomUUID(),
          expected_revision: revision,
          fact_id: f.id,
          action: 'rebind_task',
          field: 'task_lineage',
          value: lineage,
        },
      })
      if (r.event_id) {
        editor.update({ lineage: '' })
        onChange()
      } else {
        editor.update({ message: '没有收到确认回执，请重新核对后再继续。' })
      }
    } catch (e) {
      editor.update({ lineage: '', message: errorMessage(e) })
    } finally {
      editor.update({ busy: false })
    }
  }

  const rawDetails = new Map<string, unknown>()
  for (const [k, v] of [...Object.entries(f.fields ?? {}), ...Object.entries(f.roles ?? {})]) {
    if (labels[k] && readable(v)) rawDetails.set(k, v)
  }
  for (const [k, rev] of Object.entries(f.field_revisions ?? {})) {
    if (k !== 'text' && k !== 'status' && labels[k] && !rawDetails.has(k) && readable(rev.revised_value)) {
      rawDetails.set(k, rev.revised_value)
    }
  }
  const details = Array.from(rawDetails.entries())

  const fieldSourceKeys = Array.from(
    new Set([...Object.keys(f.field_sources ?? {}), ...Object.keys(f.field_revisions ?? {})]),
  ).filter((k) => {
    if (!labels[k]) return false
    const rows = f.field_sources?.[k]
    const rev = f.field_revisions?.[k]
    return (Array.isArray(rows) && rows.length > 0) || Boolean(rev)
  })

  if (f.local_material_only) {
    return (
      <article className="px-5 py-3.5 space-y-1.5">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <p className="text-[13.5px] font-medium text-[var(--text)]">{f.text}</p>
          {f.basis_stale && <BasisStaleBadge />}
        </div>
        {f.document_locator?.doc_id && f.document_locator.chunk_id ? (
          <MinuteLocalAttachment api={api} base={base} locator={f.document_locator} />
        ) : (
          <p className="text-[12.5px] text-[var(--muted)]">此附件已没有可核对的位置。</p>
        )}
      </article>
    )
  }

  const headline = compact ? f.display_text?.trim() : ''
  const wide = (val: string) =>
    Array.from(val).reduce((n, c) => n + (c.codePointAt(0)! <= 0x7f ? 0.5 : 1), 0)

  // Skip compact single-line early exit when f.basis_stale === true so stale warning & details are directly visible (§11.2.3)
  if (!f.basis_stale && headline && headline !== f.text && wide(headline) <= 90) {
    return (
      <article className="px-5 py-3.5 space-y-1.5">
        <p className="text-[13.5px] font-medium text-[var(--text)] whitespace-pre-wrap leading-relaxed">
          {headline}
        </p>
        <LazyDetails
          summary="完整事实、限定与原话"
          summaryClassName="text-[12px] text-[var(--accent-ink)] cursor-pointer"
        >
          {() => (
            <div className="mt-2 rounded-xl border border-[var(--line)] bg-[var(--panel)]/45">
              <MinuteCard
                fact={f}
                editor={editor}
                readOnly={readOnly}
                revision={revision}
                api={api}
                base={base}
                onChange={onChange}
                onLocate={onLocate}
              />
            </div>
          )}
        </LazyDetails>
      </article>
    )
  }

  const statusRev = f.field_revisions?.status
  const textRev = f.field_revisions?.text

  return (
    <article className="px-5 py-3.5 space-y-2">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0 flex-1 space-y-1">
          <p className="whitespace-pre-wrap text-[13.5px] font-medium text-[var(--text)] leading-relaxed">
            {f.text}
          </p>
          {textRev && (
            <p className="text-[12px] text-[var(--muted)]">
              表述经{textRev.source_label || '会后修订'}
              {readable(textRev.original_value)
                ? `（原提取表述：${readable(textRev.original_value)}）`
                : ''}
            </p>
          )}
        </div>
        <div className="flex flex-wrap items-center gap-1.5 shrink-0">
          {f.basis_stale && <BasisStaleBadge />}
          {f.status && states[f.status] && (
            <span className="rounded-full px-2.5 py-0.5 text-[11.5px] font-medium bg-[var(--panel)] text-[var(--muted)] border border-[var(--line)]">
              {states[f.status]}
            </span>
          )}
          {statusRev && (
            <span className="text-[11.5px] text-[var(--muted)]">
              （
              {readable(statusRev.original_value)
                ? `原状态：${readable(statusRev.original_value)} · `
                : ''}
              来源：{statusRev.source_label || '会后修订'}）
            </span>
          )}
        </div>
      </div>

      {compact && wide(f.text) > 90 && (
        <p className="text-[12px] text-[var(--muted)]">
          这条判断较长。为保留条件和否定，已显示完整表述。
        </p>
      )}

      {details.length > 0 && (
        <dl className="flex flex-wrap gap-x-4 gap-y-1 text-[12.5px] text-[var(--body-ink)]">
          {details.map(([k, v], i) => {
            const rev = f.field_revisions?.[k]
            const origText = rev ? readable(rev.original_value) : ''
            return (
              <div key={k + i}>
                <dt className="inline text-[var(--muted)]">{labels[k]}：</dt>
                <dd className="inline">
                  {readable(v)}
                  {rev
                    ? `（${origText ? '原值：' + origText + ' · ' : ''}来源：${rev.source_label || '会后修订'}）`
                    : ''}
                </dd>
              </div>
            )
          })}
        </dl>
      )}

      {f.requires_rebind && (
        <LazyDetails
          className="rounded-xl border border-[var(--warning-line)] bg-[var(--warning-bg)] p-3 text-[12.5px]"
          summaryClassName="font-medium text-[var(--warning)] cursor-pointer"
          summary="任务来源有变动，尚未确认是否延续"
        >
          {() => (
            <>
              <p className="mt-1.5 text-[var(--body-ink)]">
                未确认时不新增待办勾选框。只确认工作沿革，不导入旧勾选或负责人。
              </p>
              {!readOnly && (
                <div className="mt-2 flex flex-wrap items-center gap-2">
                  <label className="inline-flex items-center gap-2">
                    <span>任务沿革</span>
                    <select
                      className="vera-select !h-[30px] !text-[12px]"
                      value={lineage}
                      disabled={busy}
                      onChange={(e) => editor.update({ lineage: e.target.value })}
                    >
                      <option value="">先核对具体工作，再选择</option>
                      {(f.ancestor_options ?? [])
                        .filter((o) => o.id && o.text)
                        .map((o) => (
                          <option key={o.id} value={o.id}>
                            延续：{o.text}
                            {o.scope ? ' · ' + o.scope : ''}
                            {o.deliverable ? ' · 交付：' + o.deliverable : ''}
                          </option>
                        ))}
                      <option value="new">确认为独立新任务，不沿用旧任务</option>
                    </select>
                  </label>
                  <button
                    type="button"
                    className="mac-btn-primary !h-[30px] !px-3 text-[12px]"
                    disabled={busy || !lineage}
                    onClick={() => void rebind()}
                  >
                    确认这项任务的沿革
                  </button>
                </div>
              )}
            </>
          )}
        </LazyDetails>
      )}

      {f.replaces && (
        <p className="text-[12px] text-[var(--muted)]">这是对原有事项的修订；旧结论保留在历史分区。</p>
      )}
      {f.related && (
        <p className="text-[12px] text-[var(--muted)]">
          本场另有相关表述，不代表增加了一个人或一项工作。
        </p>
      )}
      {f.possible_predecessors?.length ? (
        <p className="text-[12px] text-[var(--warning)]">
          有多个可能被更正的既有事项，不能确定是哪一项。
        </p>
      ) : null}

      {!!f.verified_sources?.length && (
        <LazyDetails
          className="text-[12.5px]"
          summaryClassName="cursor-pointer text-[var(--accent-ink)]"
          summary="外部核验来源与日期"
        >
          {() => (
            <div className="mt-1.5 space-y-1 pl-2 text-[var(--body-ink)]">
              {f.verified_sources?.map((src, i) => (
                <div key={i} className="break-all">
                  <p>
                    {src.title || '已核对来源'} · {src.retrieved_at}
                  </p>
                  <p className="text-[12px] text-[var(--muted)]">{src.url}</p>
                </div>
              ))}
            </div>
          )}
        </LazyDetails>
      )}

      {fieldSourceKeys.length > 0 && (
        <LazyDetails
          className="text-[12px]"
          summaryClassName="cursor-pointer text-[var(--muted)] hover:text-[var(--text)]"
          summary="逐字段核对依据"
        >
          {() => (
            <div className="mt-1.5 space-y-2 pl-2">
              {fieldSourceKeys.map((k) => {
                const rev = f.field_revisions?.[k]
                const rows =
                  (Array.isArray(f.field_sources?.[k]) && f.field_sources![k].length > 0
                    ? f.field_sources![k]
                    : rev?.original_source_refs) ?? []
                const currentRaw =
                  k === 'status'
                    ? f.status
                    : k === 'text'
                      ? f.text
                      : (editableRoleFields.has(k) ? f.roles?.[k] : f.fields?.[k]) ?? rev?.revised_value
                const currentText = readable(currentRaw)
                const originalText = rev ? readable(rev.original_value) : ''
                return (
                  <div key={k} className="text-[12.5px] space-y-0.5">
                    <div className="flex flex-wrap items-center gap-2">
                      <strong className="text-[var(--text)]">{labels[k]}</strong>
                      {rev && (
                        <span className="text-[12px] text-[var(--muted)]">
                          {currentText ? `现行值：${currentText} · ` : ''}
                          来源：{rev.source_label || '会后修订'}
                          {originalText ? ` · 原话提取值：${originalText}` : ''}
                        </span>
                      )}
                    </div>
                    {rows.map((r, i) => (
                      <p key={i} className="text-[var(--body-ink)]">
                        {rev ? '原话记录：' : ''}
                        {r.quote}{' '}
                        <button
                          type="button"
                          className="text-[12px] text-[var(--accent-ink)] hover:underline"
                          onClick={() => onLocate(r.segment_id, r.revision)}
                        >
                          查看原话
                        </button>
                      </p>
                    ))}
                  </div>
                )
              })}
            </div>
          )}
        </LazyDetails>
      )}

      {Object.entries(f.variants ?? {})
        .filter(([k, vals]) => ['quantity', 'due', 'polarity'].includes(k) && vals.length > 1)
        .map(([k, vals]) => (
          <details
            key={k}
            className="rounded-xl border border-[var(--warning-line)] bg-[var(--warning-bg)] p-3 text-[12.5px]"
          >
            <summary className="font-medium text-[var(--warning)] cursor-pointer">
              {labels[k]}有不同表述
            </summary>
            <div className="mt-2 space-y-2 text-[var(--body-ink)]">
              {!!f.variant_decisions?.[k] && (
                <p>
                  {f.variant_decisions[k] === 'choose_variant'
                    ? '已人工选择此字段的值。'
                    : '已人工决定保留并列。'}
                </p>
              )}
              <p>可以回到每一条原话选择，也可以保留并列。不会改写原录音、转写或其他事实。</p>
              {vals.map((v, i) => (
                <div key={i} className="flex flex-wrap items-center gap-2">
                  <strong className="text-[var(--text)]">{v.value}</strong>
                  {v.source_refs.map((r, j) => (
                    <button
                      key={j}
                      type="button"
                      className="text-[12px] text-[var(--accent-ink)] hover:underline"
                      onClick={() => onLocate(r.segment_id, r.revision)}
                    >
                      {r.quote}
                    </button>
                  ))}
                  {!readOnly && (
                    <button
                      type="button"
                      className="mac-btn-secondary !h-[26px] !px-2.5 text-[12px]"
                      disabled={busy}
                      onClick={() => void decide(k, i)}
                    >
                      采用「{v.value}」
                    </button>
                  )}
                </div>
              ))}
              {!readOnly && (
                <button
                  type="button"
                  className="mac-btn-secondary !h-[26px] !px-2.5 text-[12px]"
                  disabled={busy}
                  onClick={() => void decide(k)}
                >
                  保留{labels[k]}并列
                </button>
              )}
            </div>
          </details>
        ))}

      {/* Footer metadata & actions */}
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1.5 text-[12px]">
        {typeof f.mentions === 'number' && f.mentions > 0 && (
          <span className="text-[var(--muted)] tabular">
            全场可核实 {f.mentions} 次（不代表个人次数）
          </span>
        )}
        {!!f.mention_sources?.length && (
          <LazyDetails
            className="inline"
            summaryClassName="cursor-pointer text-[var(--muted)] hover:text-[var(--text)]"
            summary="查看计数依据"
          >
            {() => (
              <div className="mt-1 space-y-1 pl-2">
                {f.mention_sources?.map((r, i) => (
                  <p key={i} className="text-[12.5px]">
                    {r.quote}{' '}
                    <button
                      type="button"
                      className="text-[12px] text-[var(--accent-ink)] hover:underline"
                      onClick={() => onLocate(r.segment_id, r.revision)}
                    >
                      定位
                    </button>
                  </p>
                ))}
              </div>
            )}
          </LazyDetails>
        )}
        {!!refs.length && (
          <LazyDetails
            className="w-full"
            summaryClassName="cursor-pointer text-[12px] text-[var(--accent-ink)] font-medium"
            summary={`出处 · ${refs.length} 条`}
          >
            {() => (
              <ul className="mt-2 space-y-2 pl-3">
                {refs.map((r, i) => (
                  <li
                    key={r.segment_id + '-' + i}
                    className="rounded-lg border border-[var(--line)] bg-[var(--panel)]/65 p-2.5 space-y-1"
                  >
                    <blockquote className="text-[12.5px] text-[var(--body-ink)] whitespace-pre-wrap">
                      {r.quote}
                    </blockquote>
                    <div className="flex flex-wrap items-center gap-2 text-[11.5px] text-[var(--muted)]">
                      {r.confirmed_speaker && <span>本条已确认的发言人：{r.confirmed_speaker}</span>}
                      {r.disputed && <span>有转录分歧</span>}
                      {r.relation && labels[r.relation] && <span>{labels[r.relation]}</span>}
                      <button
                        type="button"
                        className="text-[var(--accent-ink)] font-medium hover:underline cursor-pointer tabular"
                        onClick={() => onLocate(r.segment_id, r.revision)}
                      >
                        定位原话{typeof r.start_ms === 'number' ? ' · ' + time(r.start_ms) : ''}
                      </button>
                    </div>
                  </li>
                ))}
              </ul>
            )}
          </LazyDetails>
        )}
        {!readOnly && f.kind !== 'source' && (
          <button
            type="button"
            className="text-[12px] text-[var(--muted)] hover:text-[var(--text)] hover:underline cursor-pointer"
            onClick={() => {
              const next = !edit
              editor.update({ edit: next, message: '', value: next ? getFactFieldValue(f, field, sourceIndex) : '' })
            }}
          >
            {edit ? '跳过确认' : '会后确认或更正'}
          </button>
        )}
        {!readOnly && event && (
          <button
            type="button"
            className="mac-btn-secondary !h-[26px] !px-2.5 text-[12px]"
            disabled={busy}
            onClick={() => void apply(true)}
          >
            撤回本次确认
          </button>
        )}
      </div>

      {!readOnly && edit && (
        <div className="rounded-xl border border-[var(--line)] bg-[var(--panel)]/65 p-3.5 space-y-2.5 text-[12.5px]">
          <p className="text-[var(--muted)]">
            只更正这项事实，不改录音或全场身份。发言人不等于被指派人；没有把握可跳过。
          </p>
          <div className="flex flex-wrap items-center gap-2">
            <label className="inline-flex items-center gap-1.5">
              <span>仅修改此项</span>
              <select
                className="vera-select !h-[32px] !text-[12.5px]"
                value={field}
                onChange={(e) => {
                  const nextField = e.target.value
                  editor.update({ field: nextField, sourceIndex: '', value: getFactFieldValue(f, nextField, '') })
                }}
              >
                {Object.entries({
                  condition: '条件',
                  scope: '范围',
                  text: '事实表述',
                  status: '状态',
                  quantity: '数量',
                  polarity: '肯定或否定',
                  due: '期限',
                  speaker: '某条原话的发言人',
                  assigned: '被指派人',
                  accepted: '认领人',
                  lead: '牵头人',
                  assist: '协助人',
                  team: '团队',
                  initiated: '发起人',
                  recipient: '接收方',
                }).map(([k, v]) => (
                  <option key={k} value={k}>
                    {v}
                  </option>
                ))}
              </select>
            </label>
            {field === 'speaker' && (
              <label className="inline-flex items-center gap-1.5">
                <span>依据的原话</span>
                <select
                  value={sourceIndex}
                  className="vera-select !h-[32px] !text-[12.5px]"
                  onChange={(e) => {
                    const nextIdx = e.target.value
                    const prevDefault = getFactFieldValue(f, 'speaker', sourceIndex)
                    editor.update({
                      sourceIndex: nextIdx,
                      value: !value.trim() || value === prevDefault ? getFactFieldValue(f, 'speaker', nextIdx) : value,
                    })
                  }}
                >
                  <option value="">请明确选择一条原话</option>
                  {f.source_refs?.map((r, i) =>
                    !r.disputed &&
                    ['direct', 'qualified', 'changes', 'repeat'].includes(r.relation ?? 'direct') &&
                    r.quote ? (
                      <option key={i} value={String(i)}>
                        {r.quote}
                      </option>
                    ) : null,
                  )}
                </select>
              </label>
            )}
            {field === 'status' ? (
              <select
                aria-label="确认内容"
                className="vera-select !h-[32px] !text-[12.5px]"
                value={value}
                onChange={(e) => editor.update({ value: e.target.value })}
              >
                <option value="">选择状态</option>
                {[
                  'stated',
                  'proposed',
                  'assigned',
                  'accepted',
                  'conditional',
                  'done',
                  'cancelled',
                  'superseded',
                  'disputed',
                ].map((x) => (
                  <option key={x} value={x}>
                    {states[x]}
                  </option>
                ))}
              </select>
            ) : (
              <input
                className="vera-field !h-[32px] !w-[200px]"
                aria-label="确认内容"
                value={value}
                onChange={(e) => editor.update({ value: e.target.value })}
                placeholder={field === 'speaker' ? '本人或有依据的发言人' : '填写有依据的值'}
              />
            )}
            <span role="status" className="text-[12px] text-[var(--muted)]">
              {hasFieldChange ? '已修改' : '未修改'}
            </span>
            <button
              type="button"
              className="mac-btn-primary !h-[32px] !px-3 text-[12.5px]"
              disabled={
                busy || !trimmedValue || !hasFieldChange || (field === 'speaker' && sourceIndex === '')
              }
              onClick={() => void apply()}
            >
              确认本项
            </button>
          </div>
        </div>
      )}

      {message && (
        <p role="alert" className="text-[12.5px] text-[var(--danger)]">
          {message}
        </p>
      )}
    </article>
  )
})

export function LivePersonalNotes({ api, meetingId }: { api: LocalApi; meetingId: string }) {
  const [open, setOpen] = useState(false)
  return (
    <div className="mb-3 space-y-2">
      <button
        type="button"
        className="mac-btn-secondary !h-[30px] !px-3 text-[12.5px]"
        aria-expanded={open}
        onClick={() => setOpen(!open)}
      >
        写我的手记
      </button>
      {open && (
        <div className="rounded-[14px] border border-[var(--line)] bg-[var(--raised)] p-4">
          <PersonalNotes api={api} base={'/live/v2/meetings/' + encodeURIComponent(meetingId)} />
        </div>
      )}
    </div>
  )
}

const PERSONAL_BRIEF_VIRTUAL_THRESHOLD = 40

const PersonalBriefSectionList = memo(function PersonalBriefSectionList({
  sectionKey,
  items,
  onLocate,
}: {
  sectionKey: string
  items: MinuteItem[]
  onLocate: (sid: string, revision?: number) => void
}) {
  const listRef = useRef<HTMLDivElement | null>(null)
  const [noScrollContainer, setNoScrollContainer] = useState(false)
  const wantsVirtualization = items.length > PERSONAL_BRIEF_VIRTUAL_THRESHOLD
  const getItemKey = useCallback((idx: number) => items[idx]?.id ?? String(idx), [items])
  const virtual = useVirtualWindow({
    count: wantsVirtualization && !noScrollContainer ? items.length : 0,
    estimateSize: 34,
    listRef,
    overscan: 8,
    threshold: PERSONAL_BRIEF_VIRTUAL_THRESHOLD,
    resetKey: `${sectionKey}:${items.length}`,
    resetScroll: false,
    measureVariable: true,
    getItemKey,
  })
  const bindScroll = virtual.scrollRef
  useLayoutEffect(() => {
    if (!wantsVirtualization) {
      setNoScrollContainer(false)
      return
    }
    const target = findScrollableAncestor(listRef.current)
    bindScroll(target)
    setNoScrollContainer(target === null)
  }, [wantsVirtualization, bindScroll])

  return (
    <div ref={listRef} className="flex flex-col">
      {virtual.paddingTop > 0 && (
        <div aria-hidden="true" className="shrink-0" style={{ height: virtual.paddingTop }} />
      )}
      {(virtual.isVirtualized ? items.slice(virtual.startIndex, virtual.endIndex) : items).map(
        (row) => (
          <div
            key={row.id}
            ref={virtual.isVirtualized ? virtual.getItemRef(row.id) : undefined}
            className="text-[13px] py-1 whitespace-pre-wrap text-[var(--body-ink)] flex flex-wrap items-center gap-2"
          >
            <span>
              {row.text}
              {row.status && states[row.status] ? ' · ' + states[row.status] : ''}
            </span>
            {row.basis_stale && <BasisStaleBadge />}
            {row.source_refs?.[0] && (
              <button
                type="button"
                className="text-[12px] text-[var(--accent-ink)] hover:underline"
                onClick={() => onLocate(row.source_refs![0].segment_id, row.source_refs![0].revision)}
              >
                出处
              </button>
            )}
          </div>
        ),
      )}
      {virtual.paddingBottom > 0 && (
        <div aria-hidden="true" className="shrink-0" style={{ height: virtual.paddingBottom }} />
      )}
    </div>
  )
})

function PersonalBrief({
  api,
  base,
  onLocate,
}: {
  api: LocalApi
  base: string
  onLocate: (sid: string, revision?: number) => void
}) {
  const [data, setData] = useState<{
    complete?: boolean
    sections?: Record<string, MinuteItem[]>
  } | null>(null)
  const [err, setErr] = useState('')

  useEffect(() => {
    let live = true
    api<typeof data>(base + '/personal-brief', { fresh: true })
      .then((v) => {
        if (live) setData(v)
      })
      .catch((e) => {
        if (live) setErr(errorMessage(e))
      })
    return () => {
      live = false
    }
  }, [api, base])

  if (err) {
    return (
      <p role="alert" className="text-[12.5px] text-[var(--danger)]">
        {err}
      </p>
    )
  }
  if (!data) {
    return (
      <p role="status" className="text-[12.5px] text-[var(--muted)]">
        正在读取个人会议笔记…
      </p>
    )
  }

  return (
    <div className="space-y-3 text-[13px]">
      <p className="text-[12px] text-[var(--muted)]">
        自动整理的本人工作页，与手工输入的手记分开保存。若本人身份未核实，「与我相关」可能为空；请查「全部工作」。
      </p>
      {!data.complete && <p className="text-[12.5px] text-[var(--warning)]">个人会议笔记尚未完整生成。</p>}
      {Object.entries(data.sections ?? {}).map(([k, items]) => (
        <LazyDetails
          key={k}
          defaultOpen={k === 'focus' || k === 'personal'}
          className="space-y-1.5"
          summaryClassName="text-[13px] font-semibold text-[var(--text)] cursor-pointer"
          summary={`${sections[k as Section] ?? (k === 'personal' ? '与我相关' : '其他')} · ${Array.isArray(items) ? items.length : 0} 项`}
        >
          {() =>
            Array.isArray(items) ? (
              <PersonalBriefSectionList sectionKey={k} items={items} onLocate={onLocate} />
            ) : null
          }
        </LazyDetails>
      ))}
    </div>
  )
}

interface PreparedNote {
  note: Note
  summary: string
}

const PersonalNoteRow = memo(function PersonalNoteRow({
  note,
  summary,
  isOpen,
  isRemoving,
  hasDraft,
  busy,
  itemRef,
  onToggleOpen,
  onEdit,
  onRequestRemove,
  onCancelRemove,
  onConfirmRemove,
}: {
  note: Note
  summary: string
  isOpen: boolean
  isRemoving: boolean
  hasDraft: boolean
  busy: boolean
  itemRef?: (el: HTMLElement | null) => void
  onToggleOpen: (noteId: string, nextOpen: boolean) => void
  onEdit: (note: Note) => void
  onRequestRemove: (noteId: string) => void
  onCancelRemove: () => void
  onConfirmRemove: (note: Note) => void
}) {
  return (
    <div ref={itemRef}>
      <details
        open={isOpen}
        onToggle={(e) => {
          const next = e.currentTarget.open
          if (next !== isOpen) onToggleOpen(note.id, next)
        }}
        className="rounded-lg border border-[var(--line)] bg-[var(--raised)] px-3 py-2"
      >
        <summary
          className="cursor-pointer font-medium text-[var(--text)]"
          onClick={(e) => {
            e.preventDefault()
            onToggleOpen(note.id, !isOpen)
          }}
        >
          {summary}
        </summary>
        {isOpen ? (
          <>
            <p className="mt-1.5 whitespace-pre-wrap text-[var(--body-ink)]">{note.text}</p>
            <div className="mt-2 flex flex-wrap items-center gap-2">
              <button
                type="button"
                className="mac-btn-secondary !h-[26px] !px-2.5 text-[12px]"
                disabled={hasDraft}
                onClick={() => onEdit(note)}
              >
                编辑这条手记
              </button>
              <button
                type="button"
                className="mac-btn-secondary !h-[26px] !px-2.5 text-[12px]"
                disabled={hasDraft || busy}
                onClick={() => onRequestRemove(note.id)}
              >
                删除这条手记…
              </button>
            </div>
            {isRemoving && (
              <div className="mt-2 rounded-lg border border-[var(--danger-line)] bg-[var(--danger-bg)] p-2.5 space-y-2 text-[12px]">
                <p className="text-[var(--danger)]">只删除本机这条手记。库中已写出的副本不会被删除。</p>
                <div className="flex items-center gap-2">
                  <button
                    type="button"
                    className="mac-btn-danger !h-[26px] !px-2.5 text-[12px]"
                    disabled={busy}
                    onClick={() => onConfirmRemove(note)}
                  >
                    确认删除本机手记
                  </button>
                  <button
                    type="button"
                    className="mac-btn-secondary !h-[26px] !px-2.5 text-[12px]"
                    onClick={onCancelRemove}
                  >
                    保留
                  </button>
                </div>
              </div>
            )}
          </>
        ) : null}
      </details>
    </div>
  )
})

const PersonalNotesList = memo(function PersonalNotesList({
  entries,
  openNoteIds,
  hasDraft,
  busy,
  removeId,
  onToggleOpen,
  onEdit,
  onRequestRemove,
  onCancelRemove,
  onConfirmRemove,
}: {
  entries: PreparedNote[]
  openNoteIds: Set<string>
  hasDraft: boolean
  busy: boolean
  removeId: string
  onToggleOpen: (noteId: string, nextOpen: boolean) => void
  onEdit: (note: Note) => void
  onRequestRemove: (noteId: string) => void
  onCancelRemove: () => void
  onConfirmRemove: (note: Note) => void
}) {
  const getItemKey = useCallback((idx: number) => entries[idx].note.id, [entries])
  const virtual = useVirtualWindow({
    count: entries.length,
    estimateSize: 44,
    itemGap: 10,
    threshold: 40,
    overscan: 6,
    measureVariable: true,
    getItemKey,
  })

  if (entries.length === 0) return null

  const visible = virtual.isVirtualized
    ? entries.slice(virtual.startIndex, virtual.endIndex)
    : entries

  const rows = visible.map(({ note: n, summary }) => (
    <PersonalNoteRow
      key={n.id}
      note={n}
      summary={summary}
      isOpen={openNoteIds.has(n.id)}
      isRemoving={removeId === n.id}
      hasDraft={hasDraft}
      busy={busy}
      itemRef={virtual.isVirtualized ? virtual.getItemRef(n.id) : undefined}
      onToggleOpen={onToggleOpen}
      onEdit={onEdit}
      onRequestRemove={onRequestRemove}
      onCancelRemove={onCancelRemove}
      onConfirmRemove={onConfirmRemove}
    />
  ))

  if (virtual.isVirtualized) {
    return (
      <div
        ref={virtual.scrollRef}
        className="max-h-[360px] overflow-y-auto vera-scroll pr-1"
      >
        <div
          className="space-y-2.5"
          style={{ paddingTop: virtual.paddingTop, paddingBottom: virtual.paddingBottom }}
        >
          {rows}
        </div>
      </div>
    )
  }

  return <div className="space-y-2.5">{rows}</div>
})

export function PersonalNotes({ api, base }: { api: LocalApi; base: string }) {
  const [removeId, setRemoveId] = useState('')
  const [openNoteIds, setOpenNoteIds] = useState<Set<string>>(() => new Set())
  const [offset, setOffset] = useState('')
  const [notes, setNotes] = useState<Note[]>([])
  const [draft, setDraft] = useState('')
  const [selected, setSelected] = useState<Note | null>(null)
  const [message, setMessage] = useState('')
  const [busy, setBusy] = useState(false)
  const [refresh, setRefresh] = useState(0)
  const busyRef = useRef(busy)
  busyRef.current = busy
  const removeIdRef = useRef(removeId)
  removeIdRef.current = removeId

  useEffect(() => {
    setOpenNoteIds(new Set())
  }, [base])

  useEffect(() => {
    let live = true
    api<{ notes: Note[] }>(base + '/personal-notes', { fresh: true })
      .then((v) => {
        if (live) setNotes(v.notes)
      })
      .catch((e) => {
        if (live) setMessage(errorMessage(e))
      })
    return () => {
      live = false
    }
  }, [api, base, refresh])

  const preparedNotes = useMemo<PreparedNote[]>(
    () =>
      notes.map((n) => {
        const nl = n.text.indexOf('\n')
        const firstLine = nl === -1 ? n.text : n.text.slice(0, nl)
        return {
          note: n,
          summary: `${n.offset_ms != null ? time(n.offset_ms) + ' · ' : ''}${firstLine}`,
        }
      }),
    [notes],
  )

  async function save() {
    if (!draft.trim() || busy) return
    const stamp = offset.trim()
    if (stamp && !/^\d{1,4}:[0-5]\d:[0-5]\d$/.test(stamp)) {
      setMessage('时间点请写为 时:分:秒，例如 00:12:30。')
      return
    }
    const offset_ms = stamp
      ? stamp.split(':').map(Number).reduce((n, x) => n * 60 + x, 0) * 1000
      : null
    setBusy(true)
    setMessage('')
    try {
      await api(base + '/personal-notes/' + encodeURIComponent(selected?.id ?? crypto.randomUUID()), {
        method: 'PUT',
        body: { text: draft, expected_revision: selected?.revision ?? 0, offset_ms },
      })
      setDraft('')
      setOffset('')
      setSelected(null)
      setRefresh((n) => n + 1)
      setMessage('手记已保存在本机。')
    } catch (e) {
      setMessage(
        e instanceof ApiError && e.status === 409
          ? '此条手记已更新；草稿已保留，请核对后再编辑。'
          : errorMessage(e),
      )
    } finally {
      setBusy(false)
    }
  }

  const remove = useCallback(async (n: Note) => {
    if (busyRef.current || removeIdRef.current !== n.id) return
    setBusy(true)
    setMessage('')
    try {
      await api(base + '/personal-notes/' + encodeURIComponent(n.id), {
        method: 'DELETE',
        body: { expected_revision: n.revision },
      })
      setRemoveId('')
      setOpenNoteIds((prev) => {
        if (!prev.has(n.id)) return prev
        const next = new Set(prev)
        next.delete(n.id)
        return next
      })
      setRefresh((r) => r + 1)
      setMessage('已删除本机手记；不会删除之前已导出的文件或第三方副本。')
    } catch (e) {
      setMessage(
        e instanceof ApiError && e.status === 409
          ? '手记已更改，没有删除。请重新核对。'
          : errorMessage(e),
      )
    } finally {
      setBusy(false)
    }
  }, [api, base])

  const handleToggleNoteOpen = useCallback((noteId: string, nextOpen: boolean) => {
    setOpenNoteIds((prev) => {
      if (prev.has(noteId) === nextOpen) return prev
      const next = new Set(prev)
      if (nextOpen) next.add(noteId)
      else next.delete(noteId)
      return next
    })
  }, [])

  const handleEditNote = useCallback((n: Note) => {
    setSelected(n)
    setDraft(n.text)
    setOffset(n.offset_ms != null ? time(n.offset_ms) : '')
    setMessage('')
  }, [])

  const handleRequestRemove = useCallback((id: string) => {
    setRemoveId(id)
  }, [])

  const handleCancelRemove = useCallback(() => {
    setRemoveId('')
  }, [])

  const hasDraft = Boolean(draft)

  return (
    <div className="space-y-2.5 text-[13px]">
      <p className="text-[12px] text-[var(--muted)]">
        这是你写的手记，默认不导出，也不计入会议原话。
      </p>
      <PersonalNotesList
        entries={preparedNotes}
        openNoteIds={openNoteIds}
        hasDraft={hasDraft}
        busy={busy}
        removeId={removeId}
        onToggleOpen={handleToggleNoteOpen}
        onEdit={handleEditNote}
        onRequestRemove={handleRequestRemove}
        onCancelRemove={handleCancelRemove}
        onConfirmRemove={remove}
      />
      <label className="block space-y-1">
        <span className="text-[12.5px] font-medium text-[var(--body-ink)]">
          {selected ? '编辑手记' : '新手记'}
        </span>
        <textarea
          className="vera-field !h-auto block w-full py-2"
          rows={3}
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
        />
      </label>
      <label className="block space-y-1">
        <span className="text-[12.5px] font-medium text-[var(--body-ink)]">时间点（可选）</span>
        <input
          className="vera-field !h-[32px] max-w-[180px]"
          value={offset}
          onChange={(e) => setOffset(e.target.value)}
          placeholder="00:12:30"
        />
      </label>
      <div className="flex items-center gap-2">
        <button
          type="button"
          className="mac-btn-primary !h-[30px] !px-3 text-[12.5px]"
          disabled={busy || !draft.trim()}
          onClick={() => void save()}
        >
          保存手记
        </button>
        {selected && (
          <button
            type="button"
            className="mac-btn-secondary !h-[30px] !px-3 text-[12.5px]"
            onClick={() => {
              setDraft('')
              setOffset('')
              setSelected(null)
            }}
          >
            取消编辑
          </button>
        )}
      </div>
      {message && (
        <p role="status" className="text-[12.5px] text-[var(--body-ink)]">
          {message}
        </p>
      )}
    </div>
  )
}
